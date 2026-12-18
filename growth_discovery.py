"""Evidence-led growth discovery. No generated future profits or fair prices.

All scores are screening heuristics, not calibrated probabilities. The event ledger
retains old evidence, while corrections and validity are checked on each live run.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from bs4 import BeautifulSoup

from dart_fundamentals import _api_key, _request_bytes, _request_json
from future_fundamentals import attach_future_fundamentals
from sector_exclusions import attach_listing_metadata, public_sector_exclusion_mask

KST = timezone(timedelta(hours=9))
EVENT_NAMES = re.compile(r'단일판매|공급계약|신규시설투자|영업.*전망|장래사업|기업설명회|투자판단')
DISCLOSURE_PARSER_VERSION = 'dart-growth-v4'
GROWTH_SCORE_WEIGHTS = {
    'eventScale': .20,
    'salesPersistence': .15,
    'profitConversion': .10,
    'marginAcceleration': .15,
    'industryIndicator': .10,
    'capacitySignal': .05,
    'revenueVisibility': .10,
    'evidenceConfidence': .05,
    'marketConfirmation': .05,
    'financialSafety': .05,
}


def number(value):
    try:
        n = float(str(value).replace(',', '').replace('%', '').strip())
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def day(value):
    match = re.search(r'(20\d{2})[.\-/년 ]*([01]?\d)[.\-/월 ]*([0-3]?\d)', str(value or ''))
    if not match:
        return None
    try:
        return datetime(*map(int, match.groups())).date().isoformat()
    except ValueError:
        return None


def fingerprint(*parts):
    text = '|'.join(re.sub(r'\s+', '', str(p or '')).lower() for p in parts)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]


def json_write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    tmp.replace(path)


def read_json(path, default):
    path = Path(path)
    return json.loads(path.read_text('utf-8-sig')) if path.exists() else copy.deepcopy(default)


def cached_source_status(previous, now, available, reason='명시적 원자료 재사용'):
    """Reading a cache is not a new verification of the source."""
    result = dict(previous, cacheReadAt=now.isoformat(timespec='seconds'), cacheReason=reason,
                  networkRequests=0, reused=True)
    result['sourceStatus'] = previous.get('status', '미수집')
    if not available:
        result.update(status='미수집', problem='재사용할 검증 원자료 없음')
    elif previous.get('status') in {'정상', '캐시유지'}:
        result['status'] = '캐시유지'
    return result


def document_fields(markup):
    soup = BeautifulSoup(markup, 'html.parser')
    for element in soup(['script', 'style']):
        element.decompose()
    rows = []
    for tr in soup.find_all('tr'):
        cells = [re.sub(r'\s+', ' ', c.get_text(' ', strip=True)) for c in tr.find_all(['td', 'th'], recursive=False)]
        if len(cells) >= 2:
            rows.append(cells)
    return rows, soup.get_text(' ', strip=True)


def parse_disclosure(item, markup, checked_at):
    """Structured primary-source contracts; titles/IR schedules alone are not evidence."""
    rows, text = document_fields(markup)
    def field(pattern):
        matches = [r[-1] for r in rows if any(re.search(pattern, c) for c in r[:-1])]
        return matches[-1] if matches else None
    title = item['report_nm'].strip()
    receipt = item['rcept_no']
    published = day(item['rcept_dt'])
    correction = '정정' in title
    original = day(field(r'정정관련.*제출일|정정대상.*제출일|최초.*공시일'))
    event = {
        'ticker': str(item['stock_code']).zfill(6), 'title': title,
        'source': 'DART', 'sourceType': '공시', 'receipt': receipt,
        'url': f'https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt}',
        'firstPublished': original or published, 'publishedAt': published, 'originalPublished': original,
        'lastVerified': checked_at, 'fetchedAt': checked_at, 'correction': correction,
        'status': '검토필요', 'polarity': 'neutral', 'factType': '공시사실',
        'materiality': 0.0, 'kind': '기타', 'activeUntil': None,
    }
    if '단일판매' in title or '공급계약' in title:
        subject = field(r'판매.*공급계약\s*내용|체결계약명')
        customer = field(r'^\s*\d*\.?\s*계약상대방$')
        signed = day(field(r'계약\(수주\)일자|계약.*체결일'))
        start, end = day(field(r'^시작일$')), day(field(r'^종료일$'))
        amount = number(field(r'계약금액.*원|계약금액.*총액|확정\s*계약금액'))
        ratio = number(field(r'매출액\s*대비'))
        if amount is None:
            amount = number(field(r'^계약금액$|^계약금액\(원\)$'))
        revenue = number(field(r'^최근\s*매출액'))
        if ratio is None and amount is not None and revenue and revenue > 0:
            ratio = amount / revenue * 100
        event.update(kind='수주', subject=subject, customer=customer, signedAt=signed,
                     startAt=start, activeUntil=end, amount=amount, revenueRatio=ratio,
                     region=field(r'판매.*공급지역'),
                     recurring='해당' == field(r'동종계약\s*이행여부'))
        # Amendments share the first-publication date; transaction date and subject
        # separate multiple contracts on the same day without counting republications.
        event['eventId'] = fingerprint(event['ticker'], '수주', signed or original or published, subject, customer)
        if '해지' in title or '취소' in title:
            event.update(status='무효', polarity='negative')
        elif subject and signed and end and amount is not None and amount > 0:
            event.update(status='유효' if end >= checked_at[:10] else '상태확인필요', polarity='positive')
            years = max(1.0, (pd.Timestamp(end) - pd.Timestamp(start or signed)).days / 365.25)
            annual_size = (ratio or 0) / years
            event['materiality'] = round(min(100, 25 + 18 * math.log1p(max(0, annual_size))), 2)
            event['sizePerYearProxy'] = round(annual_size, 2)  # scale proxy, NOT a revenue forecast
        event['excerpt'] = ' · '.join(str(x) for x in (subject, customer, end) if x)[:500]
    elif '신규시설투자' in title:
        start = day(field(r'^시작일$'))
        end = day(field(r'^종료일$'))
        purpose = field(r'투자목적')
        amount = number(field(r'투자금액.*원|^투자금액$'))
        ratio = number(field(r'자기자본.*대비'))
        usable = bool(purpose and end and amount is not None and amount > 0)
        event.update(
            kind='증설',
            subject=purpose,
            startAt=start,
            activeUntil=end,
            amount=amount,
            equityRatio=ratio,
            status='유효' if usable else '검토필요',
            polarity='neutral',
            factType='생산능력변화',
            capacityStage=(
                '가동·매출연결 확인' if usable and end < checked_at[:10]
                else '증설 진행' if usable else '원문 검토'
            ),
            excerpt=(purpose or '')[:500],
        )
        # Capex alone does not prove demand. It can confirm another earnings
        # expectation, but it cannot create a growth candidate by itself.
        event['eventId'] = fingerprint(event['ticker'], '증설', original or published, purpose)
    else:
        event['eventId'] = fingerprint(event['ticker'], title, original or published)
        event['kind'] = 'IR' if '기업설명회' in title else '전망·사업'
        event['excerpt'] = text[:500]
    return event


def merge_events(events):
    groups = {}
    for event in sorted(events, key=lambda e: (e.get('publishedAt', ''), e.get('receipt', ''))):
        key = event['eventId']
        prior = groups.get(key)
        if prior:
            first = min(prior['firstPublished'], event['firstPublished'])
            refs = sorted({r for r in prior.get('receipts', [prior.get('receipt')]) + [event.get('receipt')] if r})
            merged = dict(event, firstPublished=first, receipts=refs)
            # A contract correction is not automatically fresh positive evidence.
            # If the corrected filing reduces the amount, or delays completion
            # without increasing the amount, retain it as active counter-evidence.
            # This comparison uses the original and corrected DART facts for the
            # same eventId, so separate later contracts are not affected.
            if event.get('correction') and event.get('kind') == '수주':
                prior_amount = prior.get('amount')
                current_amount = event.get('amount')
                amount_reduced = (
                    isinstance(prior_amount, (int, float))
                    and isinstance(current_amount, (int, float))
                    and current_amount < prior_amount
                )
                amount_increased = (
                    isinstance(prior_amount, (int, float))
                    and isinstance(current_amount, (int, float))
                    and current_amount > prior_amount
                )
                prior_end = day(prior.get('activeUntil'))
                current_end = day(event.get('activeUntil'))
                completion_delayed = (
                    prior_end is not None and current_end is not None
                    and current_end > prior_end
                )
                if amount_reduced or (completion_delayed and not amount_increased):
                    reasons = []
                    if amount_reduced:
                        reasons.append('계약금액 감소')
                    if completion_delayed:
                        reasons.append('계약 종료일 연기')
                    merged.update(
                        polarity='negative', status='유효', factType='계약정정위험',
                        correctionRiskReason=' · '.join(reasons),
                        previousAmount=prior_amount,
                        previousActiveUntil=prior.get('activeUntil'),
                    )
            groups[key] = merged
        else:
            groups[key] = dict(event, receipts=[event['receipt']] if event.get('receipt') else [])
    # If a correction/cancellation cannot be matched confidently, quarantine
    # potentially related contracts instead of continuing to count stale positives.
    for event in list(groups.values()):
        if not event.get('correction') and event.get('polarity') != 'negative':
            continue
        for prior in groups.values():
            if prior is event or prior['ticker'] != event['ticker'] or prior['kind'] != event['kind']:
                continue
            same_subject = prior.get('subject') and prior.get('subject') == event.get('subject')
            same_customer = (not prior.get('customer') or not event.get('customer')
                             or prior.get('customer') == event.get('customer'))
            original_link = event.get('originalPublished') == prior.get('firstPublished')
            if same_subject and prior['publishedAt'] <= event['publishedAt']:
                if original_link or (same_customer and (prior.get('signedAt') == event.get('signedAt') or not event.get('signedAt'))):
                    prior['status'] = '정정관계확인필요'
    # A supplied original-source link can identify the same business event across
    # a filing, IR document and news article. Cancellation of that event wins over
    # an older positive republication, without treating other contracts as void.
    first_dates = {}
    for event in groups.values():
        key = event.get('independentEventId', event['eventId'])
        first_dates[key] = min(first_dates.get(key, event['firstPublished']), event['firstPublished'])
    negatives = {}
    for event in groups.values():
        if event.get('polarity') == 'negative':
            key = event.get('independentEventId', event['eventId'])
            negatives[key] = max(negatives.get(key, ''), event.get('publishedAt', ''))
    for event in groups.values():
        key = event.get('independentEventId', event['eventId'])
        event['firstPublished'] = first_dates[key]
        if event.get('polarity') == 'positive' and negatives.get(key, '') >= event.get('publishedAt', ''):
            event['status'] = '무효'
    return list(groups.values())


def collect_disclosures(config, universe, now=None, *, reuse=False):
    now = now or datetime.now(KST)
    checked = now.isoformat(timespec='seconds')
    cache = Path(config['cache_dir']) / 'growth'
    ledger_path = cache / 'event_ledger.json'
    status_path = cache / 'collection_status.json'
    prior = read_json(ledger_path, [])
    old_status = read_json(status_path, {'source': 'OpenDART 공시 원문', 'status': '미수집'})
    universe = {str(t).zfill(6) for t in universe}
    if reuse:
        return prior, cached_source_status(old_status, now, ledger_path.exists())
    cache.mkdir(parents=True, exist_ok=True)
    status = {'source': 'OpenDART 공시 원문', 'checkedAt': checked, 'status': '정상',
              'requestedTickers': len(universe), 'requestedTickerSet': sorted(universe),
              'universeVersion': fingerprint(*sorted(universe)),
              'failures': [], 'documentsFailed': [], 'reviewOnlyCount': 0,
              'documentsDownloaded': 0, 'documentsReparsed': 0, 'parsedCacheHits': 0}
    key = _api_key()
    if not key:
        status.update(status='설정필요', problem='DART_API_KEY 없음', completedTickers=0,
                      missingTickers=sorted(universe), checkedAt=old_status.get('checkedAt'), attemptedAt=checked)
        return prior, status
    list_cache = cache / 'disclosure_index.json'
    previous_index = read_json(list_cache, {'items': [], 'scannedThrough': None})
    history_start = now.date() - timedelta(days=int(config.get('growth_history_days', 400)))
    covered = set(previous_index.get('historyCoveredTickers', []))
    # Legacy indexes did not record their requested universe: migrate with one
    # market-wide history scan rather than claiming their old coverage was known.
    initial = not previous_index.get('coverageVersion')
    new_tickers = universe - covered
    start = history_start
    if not initial and previous_index.get('scannedThrough'):
        start = max(start, pd.Timestamp(previous_index['scannedThrough']).date() - timedelta(days=7))
    items = list(previous_index.get('items', []))
    market_by_ticker = dict(previous_index.get('marketByTicker', {}))
    market_by_ticker.update({r['stock_code']: r['corp_cls'] for r in items if r.get('corp_cls') in {'Y', 'K'}})
    market_by_ticker.update(config.get('growth_market_by_ticker', {}))

    def scan(begin, finish, cls=None, ticker=None, corp_code=None):
        cursor = begin
        success = True
        while cursor <= finish:
            end = min(finish, cursor + timedelta(days=75))
            page = 1
            while True:
                params = {'crtfc_key': key, 'bgn_de': cursor.strftime('%Y%m%d'),
                          'end_de': end.strftime('%Y%m%d'), 'pblntf_ty': 'I',
                          'page_count': '100', 'page_no': str(page), 'last_reprt_at': 'N'}
                params.update({'corp_code': corp_code} if corp_code else {'corp_cls': cls})
                try:
                    payload = _request_json('list.json', params, 3, 0.18)
                    if payload.get('status') == '013':
                        break
                    if payload.get('status') != '000':
                        raise RuntimeError('DART status ' + str(payload.get('status')))
                    found = [r for r in payload.get('list', []) if r.get('stock_code') in universe
                             and (ticker is None or r.get('stock_code') == ticker)
                             and EVENT_NAMES.search(r.get('report_nm', ''))]
                    items.extend(found)
                    market_by_ticker.update({r['stock_code']: r.get('corp_cls', cls) for r in found
                                             if r.get('corp_cls', cls) in {'Y', 'K'}})
                    if page >= int(payload.get('total_page', 1)):
                        break
                    page += 1
                except Exception as exc:
                    status['failures'].append({'period': [str(cursor), str(end)], 'market': cls,
                                              'ticker': ticker, 'page': page, 'error': type(exc).__name__})
                    success = False
                    break
            cursor = end + timedelta(days=1)
        return success

    market_success = {cls: scan(start, now.date(), cls=cls) for cls in ('Y', 'K')}
    failed_scope = {t for t in universe if not market_success.get(market_by_ticker.get(t), all(market_success.values()))}
    if initial:
        covered.update(universe - failed_scope)
    elif new_tickers:
        corp_path = Path(config['cache_dir']) / 'dart_corp_codes.csv'
        corp_frame = pd.read_csv(corp_path, dtype=str) if corp_path.exists() else pd.DataFrame()
        corp_codes = dict(zip(corp_frame.get('ticker', []), corp_frame.get('corp_code', [])))
        for ticker in sorted(new_tickers):
            corp_code = corp_codes.get(ticker)
            if not corp_code:
                status['failures'].append({'ticker': ticker, 'period': [str(history_start), str(start)],
                                          'error': 'DART 법인코드 매핑 없음; 신규 종목 과거 공시 미검증'})
                failed_scope.add(ticker)
            elif scan(history_start, start - timedelta(days=1), ticker=ticker, corp_code=corp_code):
                covered.add(ticker)
            else:
                failed_scope.add(ticker)
    status['backfillTickers'] = sorted(new_tickers)
    for failure in status['failures']:
        if failure.get('ticker'):
            failed_scope.add(failure['ticker'])
    items = list({r['rcept_no']: r for r in items}.values())
    through = str(now.date()) if all(market_success.values()) else previous_index.get('scannedThrough')
    json_write(list_cache, {'items': items, 'scannedThrough': through, 'coverageVersion': 1,
                           'historyCoveredTickers': sorted(covered), 'marketByTicker': market_by_ticker,
                           'historyStart': str(history_start), 'universeVersion': status['universeVersion']})
    # Review-only IR schedules are indexed, but never counted as positive facts.
    relevant_items = [r for r in items if r.get('stock_code') in universe]
    selected = [r for r in relevant_items if re.search('단일판매|공급계약|신규시설투자', r['report_nm'])]
    status['reviewOnlyCount'] = len(relevant_items) - len(selected)
    docs = cache / 'documents'
    docs.mkdir(exist_ok=True)
    parsed_dir = cache / 'parsed_documents'
    parsed_dir.mkdir(exist_ok=True)
    prior_fetched = {receipt: e.get('fetchedAt') for e in prior
                     for receipt in e.get('receipts', [e.get('receipt')]) if receipt}
    def fetch(item):
        path = docs / (item['rcept_no'] + '.html')
        downloaded = not path.exists()
        if not downloaded:
            markup = path.read_text('utf-8')
        else:
            last = None
            for attempt in range(3):
                try:
                    payload = _request_bytes('document.xml', {'crtfc_key': key, 'rcept_no': item['rcept_no']})
                    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                        markup = '\n'.join(archive.read(n).decode('utf-8', errors='replace') for n in archive.namelist() if n.lower().endswith(('.xml', '.html')))
                    path.write_text(markup, 'utf-8')
                    break
                except Exception as exc:
                    last = exc
                    time.sleep(0.4 * (attempt + 1))
            else:
                raise RuntimeError(type(last).__name__)
            time.sleep(0.15)
        raw_hash = hashlib.sha256(markup.encode('utf-8')).hexdigest()
        parsed_path = parsed_dir / (item['rcept_no'] + '.json')
        saved = read_json(parsed_path, {})
        item_hash = fingerprint(item['report_nm'], item['rcept_dt'], item['stock_code'])
        hit = (saved.get('rawHash') == raw_hash and saved.get('parserVersion') == DISCLOSURE_PARSER_VERSION
               and saved.get('itemHash') == item_hash)
        if hit:
            parsed_event = saved['event']
        else:
            parsed_event = parse_disclosure(item, markup, checked)
            parsed_event['fetchedAt'] = (checked if downloaded else
                                        saved.get('event', {}).get('fetchedAt') or prior_fetched.get(item['rcept_no']))
            parsed_event['parsedAt'] = checked
            json_write(parsed_path, dict(rawHash=raw_hash, parserVersion=DISCLOSURE_PARSER_VERSION,
                                         itemHash=item_hash, event=parsed_event))
        return parsed_event, downloaded, hit
    parsed = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {pool.submit(fetch, r): r for r in selected}
        for idx, future in enumerate(as_completed(tasks), 1):
            item = tasks[future]
            try:
                parsed_event, downloaded, hit = future.result()
                parsed.append(parsed_event)
                status['documentsDownloaded'] += int(downloaded)
                status['parsedCacheHits'] += int(hit)
                status['documentsReparsed'] += int(not hit)
            except Exception as exc:
                status['documentsFailed'].append({'ticker': item['stock_code'], 'receipt': item['rcept_no'],
                                                  'correction': '정정' in item['report_nm'] or '해지' in item['report_nm'] or '취소' in item['report_nm'],
                                                  'error': type(exc).__name__})
            if idx % 200 == 0:
                print(f'Growth documents: {idx}/{len(selected)}', flush=True)
    # Failed correction retrieval makes the related company's old evidence unsafe.
    failed_tickers = {x['ticker'] for x in status['documentsFailed']}
    unsafe_tickers = failed_scope | {x['ticker'] for x in status['documentsFailed'] if x['correction']}
    # Reparsed receipts replace old representations even after a parser upgrade.
    parsed_receipts = {e['receipt'] for e in parsed}
    events = merge_events([e for e in prior if e.get('receipt') not in parsed_receipts] + parsed)
    for e in events:
        if e['ticker'] in unsafe_tickers:
            e['previousVerifiedStatus'] = e.get('previousVerifiedStatus', e['status'])
            e['status'] = '상태확인필요'
            e['verificationIssue'] = '관련 정정 원문 또는 해당 공시 검색 범위 수집 미완료'
        elif e.get('activeUntil') and e['activeUntil'] < str(now.date()) and e['status'] == '유효':
            e['status'] = '상태확인필요'
        elif e['status'] == '유효' and e['ticker'] in universe:
            e['lastVerified'] = checked
            e.pop('verificationIssue', None)
    status.update(indexedReports=len(relevant_items), retainedIndexReports=len(items),
                  parsedDocuments=len(parsed), ledgerCount=len(events),
                  evidenceTickers=len({e['ticker'] for e in events if e['status'] == '유효' and e['polarity'] == 'positive'}),
                  historyStart=str(history_start), incrementalStart=str(start), scannedThrough=through,
                  completedTickers=len(universe - failed_scope - failed_tickers - (universe - covered)),
                  completedTickerSet=sorted(universe - failed_scope - failed_tickers - (universe - covered)),
                  missingTickers=sorted(failed_scope | failed_tickers | (universe - covered)))
    if status['failures'] or status['documentsFailed']:
        status['status'] = '부분수집'
    json_write(ledger_path, events)
    json_write(status_path, status)
    return events, status


def credential(name):
    return os.environ.get(name) or (os.name == 'nt' and _windows_credential(name)) or None


def _windows_credential(name):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except OSError:
        return None


def collect_news_hints(config, names, now=None, *, reuse=False):
    """Discovery queue only. Search snippets are not verified business evidence."""
    now = now or datetime.now(KST)
    checked = now.isoformat(timespec='seconds')
    cache = Path(config['cache_dir']) / 'growth'
    queue_path, status_path = cache / 'news_queue.json', cache / 'news_status.json'
    state_path = cache / 'news_search_state.json'
    prior = read_json(queue_path, [])
    previous_status = read_json(status_path, {'status': '미수집', 'source': 'NAVER 뉴스'})
    if reuse:
        return prior, cached_source_status(previous_status, now, queue_path.exists())
    key, secret = credential('NAVER_CLIENT_ID'), credential('NAVER_CLIENT_SECRET')
    if not key or not secret:
        return prior, {'status': '설정필요', 'source': 'NAVER 뉴스', 'checkedAt': previous_status.get('checkedAt'),
                       'attemptedAt': checked, 'hints': len(prior),
                       'problem': '뉴스 검색 키 미설정; 기존 검증대기 큐 보존, 신규 뉴스 근거 없음'}
    state = read_json(state_path, {})
    cache_hours = float(config.get('growth_news_cache_hours', 12))
    max_pages = max(1, min(10, int(config.get('growth_news_max_pages', 3))))
    page_size = 100
    queue = {}
    def add(row, entity=None):
        url = row.get('originallink') or row.get('link') or row.get('canonicalUrl') or ''
        parsed_url = urllib.parse.urlsplit(url)
        # Preserve meaningful query parameters (many publishers identify articles
        # there), but remove tracking tags. Prefer publisher URL over Naver mirror.
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parsed_url.query, keep_blank_values=True)
                 if not k.lower().startswith('utm_')]
        canonical = urllib.parse.urlunsplit((parsed_url.scheme.lower(), parsed_url.netloc.lower(),
                                            parsed_url.path, urllib.parse.urlencode(sorted(query)), ''))
        identity = fingerprint(canonical) if canonical else fingerprint(row.get('title'), row.get('pubDate'))
        old = queue.get(identity, {})
        entities = set(old.get('entities', [])) | set(row.get('entities', []))
        if row.get('entity'):
            entities.add(row['entity'])
        if entity:
            entities.add(entity)
        merged = dict(old)
        merged.update(row)
        merged.update(hintId=identity, canonicalUrl=canonical, entities=sorted(entities))
        merged['status'] = old.get('status', row.get('status', '원문검증대기'))
        merged['firstSeenAt'] = old.get('firstSeenAt', row.get('firstSeenAt', checked))
        merged['lastSeenAt'] = checked if entity else row.get('lastSeenAt', checked)
        queue[identity] = merged
    for row in prior:
        add(row)
    failures, attempted, skipped = [], 0, 0
    for name in sorted(set(names)):
        previous = state.get(name, {})
        last = pd.to_datetime(previous.get('checkedAt'), errors='coerce', utc=True)
        if pd.notna(last) and (now - last.to_pydatetime()).total_seconds() < cache_hours * 3600:
            skipped += 1
            continue
        attempted += 1
        cutoff = pd.to_datetime(previous.get('newestPublishedAt'), errors='coerce', utc=True)
        pending_newest = pd.to_datetime(previous.get('pendingNewestPublishedAt'), errors='coerce', utc=True)
        newest = max(value for value in (cutoff, pending_newest) if pd.notna(value)) if pd.notna(cutoff) or pd.notna(pending_newest) else None
        complete = False
        resume = int(previous.get('nextSearchStart', 1))
        # While completing a bounded earlier batch, also inspect the head so new
        # articles are not missed. Overlap one page after a restart for insertions.
        starts = [1] if resume > 1 and max_pages > 1 else []
        first_start = max(1, resume - page_size) if resume > 1 and max_pages >= 3 else resume
        starts += list(range(first_start, first_start + (max_pages - len(starts)) * page_size, page_size))
        starts = sorted(set(starts))
        last_start = 1
        try:
            for search_start in starts:
                if search_start > 1000:
                    break
                last_start = search_start
                query = urllib.parse.urlencode({'query': f'{name} 수주 성장 해외', 'sort': 'date',
                                                'display': page_size, 'start': search_start})
                request = urllib.request.Request('https://openapi.naver.com/v1/search/news.json?' + query,
                                                headers={'X-Naver-Client-Id': key, 'X-Naver-Client-Secret': secret})
                result = None
                for attempt in range(3):
                    try:
                        with urllib.request.urlopen(request, timeout=15) as response:
                            result = json.load(response)
                        break
                    except Exception:
                        if attempt == 2:
                            raise
                        time.sleep(.3 * (attempt + 1))
                rows = result.get('items', [])
                if not isinstance(rows, list):
                    raise ValueError('News items unavailable')
                reached_prior = False
                for row in rows:
                    published = pd.to_datetime(row.get('pubDate'), errors='coerce', utc=True)
                    if pd.notna(published):
                        if pd.isna(newest) or published > newest:
                            newest = published
                        if pd.notna(cutoff) and published < cutoff:
                            reached_prior = True
                    add(dict(row, entity=name, status='원문검증대기'), name)
                if len(rows) < page_size or reached_prior:
                    complete = True
                    break
            if complete:
                state[name] = {'checkedAt': checked, 'newestPublishedAt': newest.isoformat() if pd.notna(newest) else None,
                               'historyGap': previous.get('historyGap')}
            else:
                # Never advance the watermark across an unexamined result range.
                state[name] = dict(previous, nextSearchStart=last_start + page_size,
                                   pendingNewestPublishedAt=newest.isoformat() if pd.notna(newest) else None)
                if last_start + page_size > 1000:
                    # The provider exposes only a bounded result range. Keep the
                    # explicit history gap but move subsequent checks to new news.
                    state[name] = dict(checkedAt=checked,
                                       newestPublishedAt=newest.isoformat() if pd.notna(newest) else None,
                                       historyGap='검색 API 과거 결과 범위 한도; 이보다 오래된 뉴스 미확인')
                failures.append({'name': name, 'error': '검색 페이지 한도 도달; 이전 수집 지점 연결 미완료'})
        except Exception as exc:
            failures.append({'name': name, 'error': type(exc).__name__})
    hints = sorted(queue.values(), key=lambda row: row['hintId'])
    history_gaps = [{'name': name, 'reason': state.get(name, {}).get('historyGap')}
                    for name in sorted(set(names)) if state.get(name, {}).get('historyGap')]
    status = {'status': '부분수집' if failures or history_gaps else '정상' if attempted else '캐시유지',
              'source': 'NAVER 뉴스', 'checkedAt': checked if attempted else previous_status.get('checkedAt'),
              'cacheReadAt': checked, 'hints': len(hints), 'failures': failures,
              'attemptedNames': attempted, 'cachedNames': skipped, 'requestedNames': len(set(names)),
              'historyGaps': history_gaps,
              'scope': '검색 결과 발견 큐; 원문 사실 검증 전에는 성장 근거로 가산하지 않음'}
    json_write(queue_path, hints)
    json_write(state_path, state)
    json_write(status_path, status)
    return hints, status


def confidence(events):
    positives = {e.get('independentEventId', e['eventId']): e for e in events if e['status'] == '유효' and e['polarity'] == 'positive'}
    negatives = {e.get('independentEventId', e['eventId']) for e in events if e['polarity'] == 'negative'}
    n = len(positives)
    sources = len({e.get('sourceType') for e in positives.values()})
    score = max(0, min(100, 100 * n / (n + 3) + max(0, sources - 1) * 3 - len(negatives) * 12))
    return {'evidenceCount': n, 'counterEvidenceCount': len(negatives), 'sourceTypeCount': sources,
            'score': round(score, 1), 'label': '높음' if score >= 65 else '보통' if score >= 40 else '초기'}


class PriceResponse:
    def __init__(self, prices):
        frame = prices.copy().sort_values(['ticker', 'date'])
        if 'Adj Close' in frame:
            adjusted = pd.to_numeric(frame['Adj Close'], errors='coerce')
            frame['close'] = adjusted.where(adjusted.gt(0), frame['close'])
            frame['_adjusted'] = adjusted.gt(0)
            self.adjusted = True
        else:
            self.adjusted = bool(frame.get('adjusted', pd.Series(False)).fillna(False).all())
            frame['_adjusted'] = frame.get('adjusted', False)
        frame['date'] = pd.to_datetime(frame['date']).dt.normalize()
        frame['ret'] = frame.groupby('ticker')['close'].pct_change(fill_method=None)
        self.groups = {k: g.set_index('date') for k, g in frame.groupby('ticker')}
        self.market = frame.groupby('date')['ret'].median().fillna(0)
        self.sectors = frame.groupby(['sector', 'date'])['ret'].median()
        self.latest = frame['date'].max()

    def evaluate(self, ticker, sector, event, adverse=False):
        g = self.groups.get(ticker)
        result = {'label': '판정 불가', 'eventId': event['eventId'], 'basis': '수정가격 기반 상대반응' if self.adjusted else '수정 여부 미확인 가격', 'sourceDate': str(self.latest.date())}
        if g is None or g.index.max() != self.latest:
            return result
        published = pd.Timestamp(event['firstPublished'])
        before = g[g.index < published]
        after = g[g.index >= published]
        if len(before) < 21 or len(after) < 2:
            return result
        window = g.loc[before.index[-21]:]
        if not window['_adjusted'].fillna(False).all():
            result['basis'] = '관찰 구간 수정주가 누락'
            return result
        if window['ret'].abs().gt(.35).any():
            result['basis'] = '기업행동 또는 비정상 가격변동 확인 필요'
            return result
        base = float(before.close.iloc[-1])
        own = (float(after.close.iloc[-1]) / base - 1) * 100
        pre = (base / float(before.close.iloc[-21]) - 1) * 100
        market = (np.prod(1 + self.market.reindex(after.index).fillna(0)) - 1) * 100
        sr = self.sectors.loc[sector] if sector in self.sectors.index.get_level_values(0) else self.market
        sector_ret = (np.prod(1 + sr.reindex(after.index).fillna(0)) - 1) * 100
        peak = (float(after.close.max()) / base - 1) * 100
        residual = own - sector_ret
        result.update(returnPct=round(own, 2), pre20Pct=round(pre, 2), marketExcessPct=round(own-market, 2),
                      sectorExcessPct=round(residual, 2), peakReturnPct=round(peak, 2), observationDays=len(after))
        # Price thresholds are disclosed heuristics. Never infer an intrinsic-value %.
        if not self.adjusted or adverse or (peak >= 25 and own < peak / 2):
            return result
        if pre >= 25 or own >= 35 or residual >= 25:
            result['label'] = '큰 가격 반응'
        elif own <= 10 and residual <= 5 and pre < 15:
            result['label'] = '미반영 가능'
        else:
            result['label'] = '일부 가격 반응'
        return result


def _score(value, lower, upper):
    if value is None or upper <= lower:
        return 0.0
    return max(0.0, min(100.0, (value - lower) / (upper - lower) * 100))


def _reported_quarters(row):
    report = str(row.get('report_code', '11012'))
    current_sales, previous_sales = number(row.get('sales_current')), number(row.get('sales_previous'))
    current_op, previous_op = number(row.get('op_current')), number(row.get('op_previous'))
    verified = str(row.get('quarter_value_verified', '')).lower() in {'true', '1', '1.0'}
    q2_sales = number(row.get('sales_quarter_current')) if verified else None
    q2_previous = number(row.get('sales_quarter_previous')) if verified else None
    q2_op = number(row.get('op_quarter_current')) if verified else None
    q2_op_previous = number(row.get('op_quarter_previous')) if verified else None
    divisor = 1 if report == '11013' else 2 if report == '11012' else None
    if q2_sales is None and divisor and current_sales is not None:
        q2_sales = current_sales / divisor
    if q2_previous is None and divisor and previous_sales is not None:
        q2_previous = previous_sales / divisor
    if q2_op is None and divisor and current_op is not None:
        q2_op = current_op / divisor
    if q2_op_previous is None and divisor and previous_op is not None:
        q2_op_previous = previous_op / divisor
    q1_sales = current_sales - q2_sales if report == '11012' and current_sales is not None and q2_sales is not None else None
    q1_previous = previous_sales - q2_previous if report == '11012' and previous_sales is not None and q2_previous is not None else None
    q1_op = current_op - q2_op if report == '11012' and current_op is not None and q2_op is not None else None
    return {
        'q1Sales': q1_sales, 'q1SalesPrevious': q1_previous,
        'q2Sales': q2_sales, 'q2SalesPrevious': q2_previous,
        'q1Op': q1_op, 'q2Op': q2_op, 'q2OpPrevious': q2_op_previous,
    }


def fundamental_profile(row):
    if not row.get('value_fundamental_year'):
        enriched = attach_future_fundamentals(pd.DataFrame([dict(row)]))
        row = enriched.iloc[0].to_dict() if not enriched.empty else dict(row)
    sales = number(row.get('value_fundamental_sales'))
    op = number(row.get('value_fundamental_op'))
    margin = number(row.get('value_fundamental_opm_pct'))
    forecast_growth = number(row.get('value_fundamental_next_sales_growth_pct'))
    # Legacy half-year fixtures remain readable; production rows carry dated
    # latest/previous quarter fields from attach_future_fundamentals.
    rolling = 'value_fundamental_latest_period' in row
    q1_sales = number(row.get('value_fundamental_previous_sales' if rolling else 'value_fundamental_q1_sales'))
    q2_sales = number(row.get('value_fundamental_latest_sales' if rolling else 'value_fundamental_q2_sales'))
    q1_op = number(row.get('value_fundamental_previous_op' if rolling else 'value_fundamental_q1_op'))
    q2_op = number(row.get('value_fundamental_latest_op' if rolling else 'value_fundamental_q2_op'))
    previous_period = row.get('value_fundamental_previous_period') if rolling else f"{row.get('value_fundamental_year')}Q1"
    latest_period = row.get('value_fundamental_latest_period') if rolling else f"{row.get('value_fundamental_year')}Q2"
    comparison_basis = f'{previous_period}→{latest_period}' if previous_period and latest_period else '동일연도 연속 분기 비교 대기'
    sequential_growth = ((q2_sales / q1_sales - 1) * 100
                         if q1_sales is not None and q1_sales > 0 and q2_sales is not None else None)
    growth = forecast_growth
    if growth is not None:
        persistence = .85 * _score(growth, -20, 80) + 15 * int(growth > 0)
    else:
        # A sequential quarter change is not comparable with 27E/26E growth.
        # Keep missing forward growth neutral and disclose the quarterly trend separately.
        persistence = 50
    available = [value for value in (q1_op, q2_op) if value is not None]
    margin_score = None if margin is None else max(0, min(100, 50 + margin * 2))
    positive_quarters = 100 * sum(value > 0 for value in available) / len(available) if available else 50
    q1_margin = q1_op / q1_sales * 100 if q1_op is not None and q1_sales and q1_sales > 0 else None
    q2_margin = q2_op / q2_sales * 100 if q2_op is not None and q2_sales and q2_sales > 0 else None
    margin_change = (
        q2_margin - q1_margin
        if q1_margin is not None and q2_margin is not None else None
    )
    # Compare the newest consecutive verified current-year quarters. Prior-year
    # absolute profit remains excluded from this score.
    margin_acceleration = (
        max(0, min(100, 50 + margin_change * 8
                       + 15 * int(q1_op is not None and q1_op <= 0 < q2_op)))
        if margin_change is not None else 50
    )
    quality = None if margin_score is None else .65 * margin_score + .35 * positive_quarters
    safety = 50 + 25 * int(op is not None and op > 0)
    if available:
        safety += 25 * int(all(value > 0 for value in available))
    complete = bool(row.get('value_fundamental_complete'))
    source = row.get('value_fundamental_source')
    year = number(row.get('value_fundamental_year'))
    rolling_period = row.get('value_fundamental_period')
    baseline_period = row.get('value_fundamental_baseline_period')
    growth_basis = (f"향후 4분기 {rolling_period} / 최근 4분기 {baseline_period} 매출"
                    if rolling_period and forecast_growth is not None else
                    f"{int(year) + 1}E/{int(year)}E 매출" if forecast_growth is not None and year
                    else f"{comparison_basis} 매출")
    def original_margin(quarter):
        revenue = number(row.get(f'value_fundamental_q{quarter}_sales'))
        profit = number(row.get(f'value_fundamental_q{quarter}_op'))
        return round(profit / revenue * 100, 1) if profit is not None and revenue and revenue > 0 else None
    def date_text(value):
        return str(value) if value is not None and pd.notna(value) else None
    return {'growthRate': round(growth, 1) if growth is not None else None,
            'growthBasis': growth_basis,
            'growthComparable': forecast_growth is not None,
            'fundamentalPeriod': rolling_period,
            'growthBaselinePeriod': baseline_period,
            'forecastMethod': row.get('value_fundamental_forecast_method'),
            'forecastMode': row.get('value_fundamental_forecast_mode'),
            'quarterlyGrowthRate': (
                round(sequential_growth, 1) if sequential_growth is not None else None
            ),
            'quarterlyGrowthBasis': f"{comparison_basis} 매출",
            'reportedQuarterComparisonBasis': comparison_basis,
            'previousReportedQuarter': previous_period,
            'latestReportedQuarter': latest_period,
            'reportedFinancialAsOf': date_text(row.get('value_fundamental_reported_as_of')),
            'forecastSourceDate': date_text(row.get('value_fundamental_source_date')),
            'forecastVerifiedAt': date_text(row.get('value_fundamental_verified_at') or row.get('consensus_fetched_at')),
            'currentYearForecastDate': date_text(row.get(f'forecast_date_{int(year)}')) if year else None,
            'nextYearForecastDate': date_text(row.get(f'forecast_date_{int(year)+1}')) if year else None,
            'previousOperatingMarginPct': round(q1_margin, 1) if q1_margin is not None else None,
            'latestOperatingMarginPct': round(q2_margin, 1) if q2_margin is not None else None,
            'q1OperatingMarginPct': original_margin(1),
            'q2OperatingMarginPct': original_margin(2),
            'operatingMarginChangePp': round(margin_change, 1) if margin_change is not None else None,
            'operatingMarginAcceleration': (
                '개선' if margin_change is not None and margin_change > 0
                else '둔화' if margin_change is not None and margin_change < 0
                else '유지' if margin_change == 0 else '자료없음'
            ),
            'fundamentalScore': round(quality, 1) if quality is not None else None,
            'fundamentalBasis': f'향후 1년 예상 영업이익률·{comparison_basis} 실제 흑자; 재무건전성 종합점수 아님',
            'quarterlySales': round(q2_sales, 0) if q2_sales is not None else None,
            'reportedFourQuarterComplete': complete,
            'futureFundamentalComplete': complete,
            'averageQuarterlySales': number(row.get('value_fundamental_average_quarterly_sales')),
            'averageQuarterlyOperatingMarginPct': margin,
            'fundamentalSource': source,
            'fundamentalYear': int(year) if year is not None else None,
            'seasonalityFallback': bool(row.get('value_fundamental_seasonality_used')),
            '_salesPersistenceScore': max(0, min(100, persistence)),
            '_profitConversionScore': quality or 0,
            '_marginAccelerationScore': margin_acceleration,
            '_financialSafetyScore': max(0, min(100, safety)),
            '_q1SalesGrowth': None, '_q2SalesGrowth': sequential_growth}


def revenue_visibility(events, today):
    """Score contract visibility from annualized scale, not the full headline amount."""
    scores = []
    for event in events:
        score = 30
        score += 25 * int(
            event.get('activeUntil') is not None and event['activeUntil'] >= str(today)
        )
        annualized_ratio = number(event.get('sizePerYearProxy'))
        if annualized_ratio is not None:
            score += 25 * _score(annualized_ratio, 0, 30) / 100
        score += 10 * int(bool(event.get('recurring')))
        score += 10 * int(
            event.get('startAt') is not None and event['startAt'] <= str(today)
        )
        scores.append(min(100, score))
    # Additional contracts help, but repeated filings cannot dominate the score.
    return min(100, (max(scores) if scores else 0) + min(10, max(0, len(events) - 1) * 3))


def underreaction_score(label):
    return {'미반영 가능': 100, '일부 가격 반응': 60, '판정 불가': 20, '큰 가격 반응': 0}.get(label, 20)


def independent_evidence(events):
    """Return one representative per underlying business event."""
    grouped = {}
    for event in sorted(events, key=lambda row: (
        row.get('firstPublished', ''), row.get('publishedAt', ''), row.get('eventId', ''),
    )):
        key = event.get('independentEventId') or event.get('eventId')
        previous = grouped.get(key)
        if previous is None or number(event.get('materiality') or 0) >= number(previous.get('materiality') or 0):
            merged = dict(event)
            if previous:
                merged['firstPublished'] = min(
                    previous.get('firstPublished', merged.get('firstPublished', '')),
                    merged.get('firstPublished', previous.get('firstPublished', '')),
                )
                merged['sourceTypes'] = sorted(set(
                    previous.get('sourceTypes', [previous.get('sourceType')])
                    + merged.get('sourceTypes', [merged.get('sourceType')])
                ) - {None})
            grouped[key] = merged
        elif previous:
            previous['sourceTypes'] = sorted(set(
                previous.get('sourceTypes', [previous.get('sourceType')])
                + event.get('sourceTypes', [event.get('sourceType')])
            ) - {None})
    return list(grouped.values())


def industry_indicator_profile(ticker, sector_events, sector_links, today):
    matched = []
    for event in sector_events or []:
        if ticker not in (sector_links or {}).get(event.get('eventId'), set()):
            continue
        if event.get('status') != '유효' or event.get('publishedAt', '') > str(today):
            continue
        age = (today - pd.Timestamp(event['firstPublished']).date()).days
        if age <= 90:
            matched.append(event)
    if not matched:
        return 50.0, [], '적용 가능한 공식 월별 산업지표 없음'
    latest_period = max(str(event.get('period') or '') for event in matched)
    latest = [event for event in matched if str(event.get('period') or '') == latest_period]
    selected = max(latest, key=lambda event: abs(number(event.get('growthRate')) or 0))
    growth = number(selected.get('growthRate'))
    score = max(0, min(100, 50 + (growth or 0) * 1.5))
    summary = (
        f"{selected.get('period') or selected.get('publishedAt')} "
        f"{selected.get('product') or selected.get('sector')} "
        f"{growth:+.1f}%"
    )
    return round(score, 1), latest, summary


def capacity_profile(events, today):
    recent = []
    for event in events:
        if event.get('kind') not in {'증설', '생산능력'} or event.get('publishedAt', '') > str(today):
            continue
        age = (today - pd.Timestamp(event.get('firstPublished')).date()).days
        end = pd.to_datetime(event.get('activeUntil'), errors='coerce')
        completed_days = (pd.Timestamp(today) - end).days if pd.notna(end) else None
        if age <= 730 and (completed_days is None or completed_days <= 180):
            recent.append(event)
    if not recent:
        return 50.0, [], '확인된 생산능력 변화 없음'
    selected = max(recent, key=lambda event: (
        event.get('publishedAt', ''), number(event.get('equityRatio')) or 0,
    ))
    ratio = number(selected.get('equityRatio'))
    progress = selected.get('status') == '유효'
    score = 50 + 10 * int(progress) + min(25, max(0, ratio or 0) * .5)
    summary = (
        f"{selected.get('capacityStage') or '증설 확인'} · "
        f"{selected.get('subject') or '시설투자'}"
        + (f" · 자기자본 대비 {ratio:.1f}%" if ratio is not None else '')
        + " · 매출 연결 별도 확인"
    )
    return round(max(0, min(100, score)), 1), [selected], summary


def price_volume_profiles(prices):
    """Current price/volume is confirmation only; it never creates a candidate."""
    profiles = {}
    if prices.empty or not {'ticker', 'date', 'close'}.issubset(prices.columns):
        return profiles
    raw = []
    for ticker, group in prices.sort_values('date').groupby('ticker'):
        close = pd.to_numeric(group['close'], errors='coerce')
        valid = close.notna() & close.gt(0)
        group, close = group.loc[valid], close.loc[valid]
        if close.empty:
            continue
        current = float(close.iloc[-1])
        ret20 = (current / float(close.iloc[-21]) - 1) * 100 if len(close) >= 21 else None
        prior_high = float(close.iloc[-21:-1].max()) if len(close) >= 21 else None
        breakout = bool(prior_high is not None and current > prior_high)
        volume_multiple = None
        if 'volume' in group and len(group) >= 25:
            volume = pd.to_numeric(group['volume'], errors='coerce')
            baseline = float(volume.iloc[-25:-5].mean())
            volume_multiple = float(volume.tail(5).mean()) / baseline if baseline > 0 else None
        raw.append({
            'ticker': str(ticker).zfill(6),
            'sector': str(group.iloc[-1].get('sector') or '미분류'),
            'return20Pct': ret20,
            'volumeMultiple5': volume_multiple,
            'breakout20': breakout,
        })
    sector_returns = {}
    for row in raw:
        if row['return20Pct'] is not None:
            sector_returns.setdefault(row['sector'], []).append(row['return20Pct'])
    medians = {sector: float(np.median(values)) for sector, values in sector_returns.items()}
    for row in raw:
        relative = (
            row['return20Pct'] - medians.get(row['sector'], row['return20Pct'])
            if row['return20Pct'] is not None else None
        )
        score = 50
        if relative is not None:
            score += max(-20, min(20, relative * 1.5))
        if row['volumeMultiple5'] is not None:
            score += 15 if row['volumeMultiple5'] >= 2 else 8 if row['volumeMultiple5'] >= 1.3 else 0
        score += 15 * int(row['breakout20'])
        row.update(
            relativeStrength20Pct=round(relative, 2) if relative is not None else None,
            volumeMultiple5=round(row['volumeMultiple5'], 2) if row['volumeMultiple5'] is not None else None,
            priceVolumeScore=round(max(0, min(100, score)), 1),
        )
        profiles[row['ticker']] = row
    return profiles


def investor_flow_profile(signal, average_turnover):
    if not signal:
        return {'available': False, 'score': None, 'label': '수급자료 없음',
                'summary': '외국인·기관 수급자료 없음'}
    foreign5 = number(signal.get('foreignNet5')) or 0
    institution5 = number(signal.get('institutionNet5')) or 0
    foreign20 = number(signal.get('foreignNet20')) or 0
    institution20 = number(signal.get('institutionNet20')) or 0
    total5, total20 = foreign5 + institution5, foreign20 + institution20
    ratio20 = (
        total20 / (average_turnover * 20) * 100
        if average_turnover is not None and average_turnover > 0 else None
    )
    score = 50
    score += 10 if total5 > 0 else -10 if total5 < 0 else 0
    score += 15 if total20 > 0 else -15 if total20 < 0 else 0
    score += 5 * int(foreign20 > 0) + 5 * int(institution20 > 0)
    if ratio20 is not None:
        score += max(-15, min(15, ratio20 * 3))
    sustained = total5 > 0 and total20 > 0
    label = '지속 순매수' if sustained else '순매수 전환' if total5 > 0 else '순매도' if total20 < 0 else '혼조'
    summary = (
        f"외국인·기관 합계 5일 {_eok(total5)} · 20일 {_eok(total20)} · {label}"
    )
    return {
        'available': True,
        'score': round(max(0, min(100, score)), 1),
        'label': label,
        'summary': summary,
        'foreignNet5': foreign5,
        'institutionNet5': institution5,
        'foreignNet20': foreign20,
        'institutionNet20': institution20,
        'netFlowToTurnover20Pct': round(ratio20, 2) if ratio20 is not None else None,
        'asOfDate': signal.get('asOfDate'),
    }


def market_confirmation(price_profile, flow_profile):
    price_score = number((price_profile or {}).get('priceVolumeScore'))
    flow_score = number((flow_profile or {}).get('score')) if flow_profile.get('available') else None
    if price_score is None and flow_score is None:
        score = 50.0
    elif flow_score is None:
        score = price_score
    elif price_score is None:
        score = flow_score
    else:
        # Flow and price/volume describe one market expectation, so the result
        # is one capped component rather than two additive bonuses.
        score = .60 * flow_score + .40 * price_score
    pieces = [flow_profile.get('summary')] if flow_profile.get('available') else []
    if price_profile:
        relative = price_profile.get('relativeStrength20Pct')
        volume = price_profile.get('volumeMultiple5')
        pieces.append(
            f"업종대비 20일 {relative:+.1f}%p" if relative is not None else "20일 상대강도 자료 부족"
        )
        if volume is not None:
            pieces.append(f"최근 5일 거래량 {volume:.2f}배")
        pieces.append('20일 고점 돌파' if price_profile.get('breakout20') else '20일 고점 미돌파')
    return round(max(0, min(100, score)), 1), ' · '.join(pieces) or '시장 확인자료 없음'


def _eok(value):
    amount = number(value)
    return None if amount is None else f'{amount / 100_000_000:,.0f}억원'


def _pct(value):
    rate = number(value)
    if rate is None:
        return None
    return f'{rate:+,.1f}'.rstrip('0').rstrip('.') + '%'


def evidence_contents(events, limit=3):
    """Summarize what each underlying source actually says, without forecasting."""
    summaries = []
    ordered = sorted(events, key=lambda event: (-number(event.get('materiality') or 0),
                                                  event.get('publishedAt', ''), event.get('eventId', '')))
    for event in ordered:
        kind = str(event.get('kind') or '확인 근거')
        subject = event.get('subject') or event.get('product') or event.get('estimatePeriod')
        if kind == '수주':
            contract = str(subject or '공급').strip()
            contract = re.sub(r'\s*(?:계약\s*)?체결(?:의\s*건)?$', '', contract).strip() or '공급'
            content = f"{contract}{'을' if contract.endswith('계약') else ' 계약을'} 체결했습니다"
            if event.get('amount') is not None:
                content += f". 계약금액은 {_eok(event['amount'])}"
            if number(event.get('revenueRatio')) is not None:
                content += f"으로 최근 매출의 {_pct(event['revenueRatio']).lstrip('+')}"
            if number(event.get('sizePerYearProxy')) is not None:
                content += (
                    f", 계약기간 기준 연환산 {_pct(event['sizePerYearProxy']).lstrip('+')}"
                )
            if event.get('activeUntil'):
                content += f"이며 계약은 {event['activeUntil']}까지 진행됩니다"
            content += '.'
        elif kind in {'컨센서스', '가이던스·컨센서스'}:
            period = event.get('estimatePeriod') or '향후 실적'
            facts = []
            if number(event.get('salesGrowth')) is not None:
                facts.append(f"매출 {_pct(event['salesGrowth'])}")
            if event.get('opTurnaround'):
                facts.append('영업이익 흑자전환')
            elif number(event.get('opGrowth')) is not None:
                facts.append(f"영업이익 {_pct(event['opGrowth'])}")
            prefix = '회사 공식 가이던스를 기준으로 외부 추정치는' if event.get('guidanceUsed') else '외부 추정치는'
            if event.get('growthBaselinePeriod'):
                prefix = f"{event.get('estimateMethod') or '향후 4분기 전망'} 기준으로 최근 4분기 {event['growthBaselinePeriod']} 대비"
            content = f"{prefix} {period}에 {'·'.join(facts) or '실적 성장'}을 예상합니다."
        elif kind in {'증설', '생산능력'}:
            content = (
                f"{event.get('subject') or '시설투자'} · "
                f"{event.get('capacityStage') or '진행상태 확인 필요'}"
            )
            if number(event.get('equityRatio')) is not None:
                content += f" · 자기자본 대비 {event['equityRatio']:.1f}%"
            content += '. 매출 연결은 별도 확인이 필요합니다.'
        elif number(event.get('growthRate')) is not None:
            product = event.get('product') or event.get('sector') or '해당 품목'
            period = event.get('period') or event.get('publishedAt') or '최근 기간'
            content = f"공식 통계에서 {period} {product} 지표가 전년 대비 {_pct(event['growthRate'])} 변했습니다."
        else:
            excerpt = str(event.get('excerpt') or subject or '원문에서 성장 관련 사실을 확인했습니다').strip()
            content = excerpt if excerpt.endswith(('.', '다', '요')) else excerpt + '.'
        source = event.get('source') or event.get('sourceType') or '공개 원문'
        published = event.get('firstPublished') or event.get('publishedAt') or ''
        summaries.append({
            'kind': kind,
            'content': str(content)[:320],
            'source': f'{source} · {published}'.strip(' ·'),
            'url': event.get('url'),
        })
        if len(summaries) >= limit:
            break
    return summaries


def financial_summary(profile, average_turnover):
    parts = []
    year = profile.get('fundamentalYear') or datetime.now(KST).year
    basis = f"향후 4분기 {profile['fundamentalPeriod']}" if profile.get('fundamentalPeriod') else f'{year}E'
    if profile.get('priceAsOf'):
        parts.append(f"주가 {profile['priceAsOf']}")
    if profile.get('averageQuarterlySales') is not None:
        parts.append(f"{basis} 분기평균 매출 {_eok(profile['averageQuarterlySales'])}")
    if profile.get('averageQuarterlyOperatingMarginPct') is not None:
        parts.append(f"{basis} 영업이익률 {profile['averageQuarterlyOperatingMarginPct']:.1f}%")
    if profile.get('forecastMethod'):
        parts.append(profile['forecastMethod'])
    if profile.get('operatingMarginChangePp') is not None:
        parts.append(
            f"{profile['reportedQuarterComparisonBasis']} 영업이익률 {profile['previousOperatingMarginPct']:.1f}%→"
            f"{profile['latestOperatingMarginPct']:.1f}% "
            f"({profile['operatingMarginChangePp']:+.1f}%p)"
        )
    if profile.get('fundamentalSource'):
        parts.append(str(profile['fundamentalSource']))
    if profile.get('reportedFinancialAsOf'):
        parts.append(f"확정실적 {profile['reportedFinancialAsOf']}")
    if profile.get('forecastSourceDate'):
        parts.append(f"전망 기준 {profile['forecastSourceDate']}")
    if profile.get('forecastVerifiedAt'):
        parts.append(f"전망 확인 {str(profile['forecastVerifiedAt'])[:10]}")
    if average_turnover is not None:
        parts.append(f"20일 평균 거래대금 {_eok(average_turnover)}")
    if profile.get('growthRate') is not None:
        parts.append(
            f"매출 성장 {profile['growthRate']:+g}% ({profile.get('growthBasis', '기준 미확인')})"
        )
    elif profile.get('quarterlyGrowthRate') is not None:
        parts.append(
            f"분기 흐름 {profile['quarterlyGrowthRate']:+g}% "
            f"({profile.get('quarterlyGrowthBasis', '최신 분기')}; 순위 성장률 미사용)"
        )
    return ' · '.join(parts)


def market_restriction(stock):
    """Use exchange restriction fields when the price source supplies them."""
    for key in ('is_management', 'is_suspended', 'is_delisting', 'management_issue', 'trading_halt'):
        value = stock.get(key)
        if value is not None and not pd.isna(value) and str(value).strip().lower() in {'1', 'true', 'yes', 'y', '해당'}:
            return key
    status = ' '.join(str(stock.get(key, '')) for key in ('trading_status', 'market_warning', 'listing_status'))
    return status if re.search(r'관리종목|거래정지|상장폐지', status) else None


def build_growth_board(prices, fundamentals, events, source_status, now=None,
                       sector_events=None, sector_links=None, investor_flows=None, config=None):
    now = now or datetime.now(KST)
    today = now.date()
    config = config or {}
    minimum_average_quarterly_sales = float(config.get(
        'growth_minimum_average_quarterly_sales',
        config.get('selection_minimum_average_quarterly_sales', 0),
    ))
    minimum_average_quarterly_margin = float(config.get(
        'growth_minimum_average_quarterly_op_margin_pct', 0,
    ))
    minimum_average_turnover = float(config.get('growth_minimum_average_turnover', 0))
    candidate_limit = int(config.get('growth_candidate_count', 50))
    excluded_tickers = {str(value).zfill(6) for value in config.get('growth_excluded_tickers', [])}
    risk_excluded = set()
    prices = attach_listing_metadata(prices, config)
    public_sector_excluded = set(
        prices.loc[public_sector_exclusion_mask(prices), 'ticker'].astype(str).str.zfill(6)
    )
    latest = prices.sort_values('date').groupby('ticker').tail(1).set_index('ticker')
    if 'value' in prices:
        turnover20 = prices.sort_values('date').groupby('ticker').tail(20).groupby('ticker')['value'].mean()
    else:
        turnover20 = pd.Series(dtype=float)
    fundamentals = attach_future_fundamentals(fundamentals, current_year=today.year)
    financials = {str(r['ticker']).zfill(6): r for r in fundamentals.to_dict('records')}
    response = PriceResponse(prices)
    price_profiles = price_volume_profiles(prices)
    investor_flows = investor_flows or {}
    grouped = {}
    for event in merge_events(events):
        if pd.Timestamp(event['firstPublished']).date() > today:
            continue
        if event.get('activeUntil') and event['activeUntil'] < str(today) and event['status'] == '유효':
            event = dict(event, status='상태확인필요')
        grouped.setdefault(event['ticker'], []).append(event)
    candidates, audited = [], []
    for ticker, evidence in grouped.items():
        if ticker not in latest.index:
            continue
        stock = latest.loc[ticker]
        restriction = market_restriction(stock)
        if ticker in excluded_tickers or ticker in public_sector_excluded or restriction:
            risk_excluded.add(ticker)
            continue
        corroboration_kinds = {'증설', '생산능력', '자본배분'}
        positives = [
            e for e in evidence
            if e['polarity'] == 'positive'
            and e['status'] == '유효'
            and e.get('kind') not in corroboration_kinds
        ]
        eligible, reactions = [], []
        recent_negative = any(e['polarity'] == 'negative' and (today - pd.Timestamp(e['publishedAt']).date()).days <= 90 for e in evidence)
        for event in positives:
            reaction = response.evaluate(ticker, stock['sector'], event, recent_negative)
            reactions.append(reaction)
            age = (today - pd.Timestamp(event['firstPublished']).date()).days
            if age <= 90 or reaction['label'] in {'미반영 가능', '일부 가격 반응'}:
                eligible.append(event)
        if not eligible:
            continue
        eligible = independent_evidence(eligible)
        profile = fundamental_profile(financials.get(ticker, {}))
        profile['priceAsOf'] = str(pd.Timestamp(stock['date']).date())
        average_turnover = number(turnover20.get(ticker))
        if minimum_average_quarterly_sales and (
            not profile.get('futureFundamentalComplete')
            or profile.get('averageQuarterlySales') is None
            or profile['averageQuarterlySales'] < minimum_average_quarterly_sales
        ):
            continue
        if minimum_average_quarterly_margin and (
            not profile.get('futureFundamentalComplete')
            or profile.get('averageQuarterlyOperatingMarginPct') is None
            or profile['averageQuarterlyOperatingMarginPct'] < minimum_average_quarterly_margin
        ):
            continue
        if minimum_average_turnover and (average_turnover is None or average_turnover < minimum_average_turnover):
            continue
        industry_score, industry_events, industry_summary = industry_indicator_profile(
            ticker, sector_events, sector_links, today,
        )
        capacity_score, capacity_events, capacity_summary = capacity_profile(evidence, today)
        recent_negatives = [
            e for e in evidence
            if e['polarity'] == 'negative'
            and (today - pd.Timestamp(e['publishedAt']).date()).days <= 90
        ]
        confidence_events = independent_evidence(eligible + industry_events) + recent_negatives
        conf = confidence(confidence_events)
        flow_profile = investor_flow_profile(investor_flows.get(ticker), average_turnover)
        price_profile = price_profiles.get(ticker, {})
        confirmation_score, confirmation_summary = market_confirmation(
            price_profile, flow_profile,
        )
        anchor = max(eligible, key=lambda e: e.get('materiality', 0))
        reaction = next(r for r in reactions if r['eventId'] == anchor['eventId'])
        materiality = max(e.get('materiality', 0) for e in eligible)
        margin_acceleration_score = profile.pop('_marginAccelerationScore')
        margin_change = profile.get('operatingMarginChangePp')
        margin_summary = (
            f"{profile['reportedQuarterComparisonBasis']} 영업이익률 {profile['previousOperatingMarginPct']:.1f}%→"
            f"{profile['latestOperatingMarginPct']:.1f}% ({margin_change:+.1f}%p)"
            if margin_change is not None else "최신 연속 분기 영업이익률 자료 없음"
        )
        leading_indicator_score = (
            .50 * margin_acceleration_score
            + .35 * industry_score
            + .15 * capacity_score
        )
        display_evidence = independent_evidence(eligible + industry_events + capacity_events)
        components = {
            'eventScale': materiality,
            'salesPersistence': profile.pop('_salesPersistenceScore'),
            'profitConversion': profile.pop('_profitConversionScore'),
            'marginAcceleration': margin_acceleration_score,
            'industryIndicator': industry_score,
            'capacitySignal': capacity_score,
            'revenueVisibility': revenue_visibility(eligible, today),
            'evidenceConfidence': conf['score'],
            'marketConfirmation': confirmation_score,
            'financialSafety': max(
                0, profile.pop('_financialSafetyScore') - len(recent_negatives) * 20
            ),
        }
        total = sum(GROWTH_SCORE_WEIGHTS[key] * value for key, value in components.items())
        result = dict(
            ticker=ticker,
            name=stock['name'],
            sector=stock['sector'],
            **profile,
            confidence=conf['label'],
            evidenceCount=conf['evidenceCount'],
            confidenceScore=conf['score'],
            expectationClusterCount=len(eligible),
            priceReflection=reaction['label'],
            score=round(total, 2),
            averageTurnover20=round(average_turnover, 0) if average_turnover is not None else None,
            financialSummary=financial_summary(profile, average_turnover),
            leadingIndicatorScore=round(leading_indicator_score, 1),
            leadingIndicatorSummary=' · '.join(
                [margin_summary, industry_summary, capacity_summary]
            ),
            marketConfirmationScore=confirmation_score,
            marketConfirmationSummary=confirmation_summary,
            industryIndicatorSummary=industry_summary,
            capacitySignalSummary=capacity_summary,
            investorFlow=flow_profile,
            priceVolumeConfirmation=price_profile,
            evidenceContents=evidence_contents(display_evidence),
            scoreComponents={key: round(value, 1) for key, value in components.items()},
            stage='초기 포착' if conf['evidenceCount'] == 1 else '근거 확대',
            firstPublished=min(e['firstPublished'] for e in eligible),
            lastVerified=max(e['lastVerified'] for e in eligible),
            sourceDate=str(response.latest.date()),
            oldEvidenceCount=sum(
                (today - pd.Timestamp(e['firstPublished']).date()).days > 90
                for e in eligible
            ),
        )
        candidates.append(result)
        audited.append(dict(
            result,
            events=display_evidence,
            priceResponses=reactions,
            counterEvidence=[
                e for e in evidence if e['polarity'] == 'negative'
            ],
        ))
    candidates.sort(key=lambda r: (-r['score'], r['ticker']))
    pre_cut_count = len(candidates)
    # The value-growth intersection must see every eligible company.  The
    # source's display cap is not a financial-selection gate.
    audited.sort(key=lambda r: (-r['score'], r['ticker']))
    candidates = candidates[:candidate_limit]
    sectors = []
    for name in sorted({r['sector'] for r in candidates}):
        members = [r for r in candidates if r['sector'] == name]
        # Multiple independently contracted firms = common demand signal, not
        # proof that every sector constituent is growing.
        if len(members) < 3 or name == '미분류':
            continue
        selected = members[:3]
        member_ids = {r['ticker'] for r in members}
        sector_conf = confidence([e for a in audited if a['ticker'] in member_ids for e in a['events'] + a['counterEvidence']])
        sector_evidence = [e for a in audited if a['ticker'] in member_ids for e in a['events']]
        count = sector_conf['evidenceCount']
        sectors.append({'sector': name, 'confidence': sector_conf['label'], 'confidenceScore': sector_conf['score'],
                        'evidenceCount': count, 'growthCompanyCount': len(members),
                        'score': round(sum(r['score'] for r in selected)/len(selected), 2), 'stocks': selected,
                        'evidenceContents': evidence_contents(sector_evidence),
                        'basis': '동일 섹터 복수 기업의 유효 수주 근거; 수출통계 검증과 구별'})
    # Independent sector path: an official industry statistic plus verified
    # product exposure and realized growth in multiple constituent companies.
    # It does not require those companies to have a large-contract disclosure.
    for evidence in sector_events or []:
        if evidence['status'] != '유효' or evidence['publishedAt'] > str(today):
            continue
        name = evidence['sector']
        existing = next((s for s in sectors if s['sector']==name), None)
        if evidence['polarity']=='negative':
            if existing:
                existing['score'] = round(existing['score'] * .75, 2)
                existing['confidenceScore'] = max(0, existing['confidenceScore']-12)
                existing['confidence'] = '높음' if existing['confidenceScore']>=65 else '보통' if existing['confidenceScore']>=40 else '초기'
            continue
        if (today-pd.Timestamp(evidence['firstPublished']).date()).days>90:
            # No fabricated price-underreaction test for unavailable sector history.
            continue
        members = []
        for ticker in (sector_links or {}).get(evidence['eventId'], set()):
            if ticker not in latest.index or latest.loc[ticker]['sector']!=name:
                continue
            stock = latest.loc[ticker]
            if pd.Timestamp(stock['date']) != response.latest:
                continue
            restriction = market_restriction(stock)
            if ticker in excluded_tickers or ticker in public_sector_excluded or restriction:
                risk_excluded.add(ticker)
                continue
            profile = fundamental_profile(financials.get(ticker, {}))
            if profile['growthRate'] is None or profile['growthRate']<=0:
                continue
            average_turnover = number(turnover20.get(ticker))
            if minimum_average_quarterly_sales and (
                not profile.get('futureFundamentalComplete')
                or profile.get('averageQuarterlySales') is None
                or profile['averageQuarterlySales'] < minimum_average_quarterly_sales
            ):
                continue
            if minimum_average_quarterly_margin and (
                not profile.get('futureFundamentalComplete')
                or profile.get('averageQuarterlyOperatingMarginPct') is None
                or profile['averageQuarterlyOperatingMarginPct'] < minimum_average_quarterly_margin
            ):
                continue
            if minimum_average_turnover and (average_turnover is None or average_turnover < minimum_average_turnover):
                continue
            persistence = profile.pop('_salesPersistenceScore')
            quality = profile.pop('_profitConversionScore')
            margin_acceleration = profile.pop('_marginAccelerationScore')
            safety = profile.pop('_financialSafetyScore')
            profile.pop('_q1SalesGrowth', None)
            profile.pop('_q2SalesGrowth', None)
            member_score = (
                .35 * persistence + .25 * quality
                + .25 * margin_acceleration + .15 * safety
            )
            members.append(dict(ticker=ticker,name=stock['name'],sector=name,**profile,score=round(member_score,2),
                                averageTurnover20=round(average_turnover, 0) if average_turnover is not None else None,
                                exposureBasis='상장사 제품 정보 일치 + 실제 매출 성장; 기업별 수출액 미확인'))
        if len(members)<3:
            continue
        members.sort(key=lambda r:(-r['score'],r['ticker']))
        selected = members[:3]
        # Statistic = one independent event, even when it links to many stocks.
        linked_events = [e for a in audited if a['ticker'] in {r['ticker'] for r in members}
                         for e in a['events']]
        conf = confidence([evidence] + linked_events)
        score = .55*evidence['materiality'] + .45*sum(r['score'] for r in selected)/3
        row = dict(sector=name, confidence=conf['label'],confidenceScore=conf['score'],
                   evidenceCount=conf['evidenceCount'],growthCompanyCount=len(members),score=round(score,2),
                   stocks=selected,basis='공식 품목 수출 증가 + 제품 연결 + 복수 기업 실제 매출 성장',
                   evidenceContents=evidence_contents([evidence] + linked_events),
                   exportGrowth=evidence['growthRate'],exportPeriod=evidence['period'],sourceUrl=evidence['url'])
        if existing:
            row['score'] = max(row['score'], existing['score'])
            sectors.remove(existing)
        sectors.append(row)
    sectors.sort(key=lambda r: (-r['score'], r['sector']))
    sector_rows = [dict(r, rank=i+1) for i, r in enumerate(sectors[:5])]
    stock_rows = [dict(r, rank=i+1) for i, r in enumerate(candidates[:10])]
    status = f"성장 섹터 {len(sector_rows)}개 · 개별 성장 {len(stock_rows)}개 · 전체 {len(latest):,}종목 평가 · 가격 {response.latest:%Y-%m-%d}"
    return {'status': status, 'sectors': sector_rows, 'rows': stock_rows,
        'dataStatus': dict(source_status, candidateCount=pre_cut_count, evaluatedTickers=len(latest),
                               sourceDisplayCandidateCount=len(candidates),
                               preSelectionLimitApplied=False,
                               preCutCandidateCount=pre_cut_count,
                               minimumAverageQuarterlySales=minimum_average_quarterly_sales,
                               minimumAverageQuarterlyOperatingMarginPct=minimum_average_quarterly_margin,
                               minimumAverageTurnover=minimum_average_turnover,
                               candidateLimit=candidate_limit,
                               marketRiskExcludedCount=len(risk_excluded),
                               marketRiskFieldsAvailable=any(column in prices for column in (
                                   'is_management', 'is_suspended', 'is_delisting', 'management_issue',
                                   'trading_halt', 'trading_status', 'market_warning', 'listing_status')),
                               investorFlowCoverageCount=sum(
                                   bool(r.get('investorFlow', {}).get('available'))
                                   for r in candidates
                               ),
                               signalStructure='예상실적·근거 → 실적·산업 선행검증 → 수급·주가 확인',
                               oldEvidenceUsed=sum(r['oldEvidenceCount'] for r in candidates)),
            'methodVersion': 'growth-evidence-v6', 'updatedKST': now.strftime('%Y-%m-%d %H:%M'),
            'notice': (f'향후 4분기 전망의 분기평균 매출 {minimum_average_quarterly_sales / 100_000_000:,.0f}억원·'
                       f'예상 영업이익률 {minimum_average_quarterly_margin:g}%·'
                       f'20일 평균 거래대금 {minimum_average_turnover / 100_000_000:,.0f}억원 이상을 '
                       '선조건으로 적용해 통과한 모든 후보를 가치성장 결합에 사용합니다. '
                       '분기 전망이 부족하면 필요한 연간 전망의 기간가중 추정을 표시하고, 필수 전망 자체가 없으면 제외합니다. '
                       '최근 4분기 확정실적은 성장 비교 분모로만 사용합니다. '
                       '예상실적·공시근거 60%, 최신 연속분기 이익률 가속·공식 월별 산업지표·생산능력 변화 30%, '
                       '외국인·기관 수급과 가격·거래량의 단일 시장확인 요인 5%, 재무안전 5%로 계산합니다. '
                       '새 보조자료가 없다는 이유만으로 감점하지 않으며 같은 사업사건의 기사·공시·시장반응은 '
                       '하나의 기대요인으로 묶습니다.'),
            '_audit': audited}
