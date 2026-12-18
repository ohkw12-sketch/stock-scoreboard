"""Incrementally verify public annual forecasts before value-growth calculation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
import re
import threading

import pandas as pd

from forecast_report_engine import (KST, ForecastObservation, SourceRateLimited, aggregate_consensus,
                                    fetch_fnguide_consensus, fnguide_consensus_url)
from kis_consensus import KisConsensusClient, parse_estimate_payload, ESTIMATE_URL
from refresh_store import json_write, read_json


def refresh_forecast_inputs(prices, config, *, now=None):
    """Keep failures separate from successful rechecks and retain original dates."""
    now = now or datetime.now(KST)
    out = Path(config['output_dir'])
    path = Path(config.get('forecast_consensus_file', out/'forecast_engine/forecast_consensus.json'))
    previous = read_json(path, [])
    previous_report = read_json(path.with_name('run_report.json'), {})
    old_verified = previous_report.get('generatedAtKST') or previous_report.get('generatedAt')
    points = {}
    for original in previous:
        row = dict(original)
        row.setdefault('lastVerifiedAt', old_verified)
        points[(str(row.get('ticker', '')).zfill(6), row.get('period'))] = row
    state_path = Path(config['cache_dir'])/'forecast_refresh_state.json'
    state = read_json(state_path, {'byTicker': {}})
    checks = state.get('byTicker', {})
    latest = prices.sort_values('date').groupby('ticker').tail(1)
    universe = {str(r['ticker']).zfill(6): str(r['name']) for r in latest.to_dict('records')}
    targets = []
    unsupported = []
    retry_tickers = set(config.get('forecast_retry_tickers', []))
    for ticker, name in sorted(universe.items()):
        if not re.fullmatch(r'\d{6}', ticker):
            unsupported.append({'ticker': ticker, 'name': name, 'reason': '공급자 6자리 숫자 코드만 지원'})
            continue
        due = pd.to_datetime(checks.get(ticker, {}).get('nextCheckAt'), errors='coerce', utc=True)
        if config.get('force_refresh') or ticker in retry_tickers or pd.isna(due) or due <= pd.Timestamp(now):
            targets.append(ticker)
    stamp = now.isoformat(timespec='seconds')
    aborted = threading.Event()

    def fetch(ticker):
        if aborted.is_set():
            return [], {'ticker': ticker, 'name': universe[ticker], 'status': '호출제한·재시도 대기', 'deferred': True}
        try:
            rows, audit = fetch_fnguide_consensus(
                ticker, universe[ticker], as_of=now.date(), freshness_days=370,
                timeout=int(config.get('forecast_refresh_timeout_seconds', 20)),
            )
            return rows, audit
        except SourceRateLimited:
            aborted.set()
            return [], {'ticker': ticker, 'name': universe[ticker], 'status': '호출제한·이전값 유지', 'failed': True}
        except Exception as exc:
            return [], {'ticker': ticker, 'name': universe[ticker],
                        'status': f'수집실패·{type(exc).__name__}', 'failed': True}

    audits, observations, verified, failed, unavailable = [], [], [], [], []
    workers = max(1, min(int(config.get('forecast_refresh_workers', 4)), 6))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        jobs = {executor.submit(fetch, ticker): ticker for ticker in targets}
        for done, future in enumerate(as_completed(jobs), 1):
            ticker = jobs[future]
            items, audit = future.result()
            audit.update(checkedAt=stamp, sourceUrl=fnguide_consensus_url(ticker))
            audits.append(audit)
            if audit.get('deferred'):
                continue
            if audit.get('failed'):
                failed.append(audit)
                hours = float(config.get('forecast_failure_retry_hours', .25))
            elif items:
                verified.append(ticker)
                observations.extend(items)
                hours = float(config.get('forecast_refresh_hours', 24))
            else:
                unavailable.append(audit)
                # A malformed response must be retried sooner than a known
                # no-coverage ticker. Both remain auditable, never "unchanged".
                hours = 24 if '없음' in audit.get('status', '') else .25
            checks[ticker] = {'status': audit['status'], 'lastAttemptAt': stamp,
                              'nextCheckAt': (now + timedelta(hours=hours)).isoformat(),
                              'sourceDate': audit.get('reportDate')}
            if items:
                checks[ticker]['lastVerifiedAt'] = stamp
            if done % 200 == 0:
                print(f'Forecast verification: {done}/{len(targets)}', flush=True)
    parse_failures = [row for row in unavailable if '확인 실패' in row.get('status', '')]
    retry_failures = failed + parse_failures
    fallback_verified, fallback_attempts = [], []
    if retry_failures and config.get('forecast_kis_fallback', True):
        client = KisConsensusClient.from_environment()
        try:
            if client:
                client.authenticate()
        except Exception:
            client = None
        for audit in retry_failures:
            ticker = audit['ticker']
            attempt = {'ticker': ticker, 'name': universe[ticker], 'source': 'KIS Developers'}
            try:
                if client is None:
                    raise RuntimeError('KIS authentication unavailable')
                row = parse_estimate_payload(client.fetch_estimate(ticker), ticker)
                if not row or row.get('as_of_precision') != 'day' or row['as_of'] > now.date().isoformat():
                    raise ValueError('dated annual forecast unavailable')
                recovered = []
                for year in (now.year, now.year+1):
                    sales = row.get(f'sales_{year}')
                    op = row.get(f'op_{year}')
                    if pd.notna(sales) and pd.notna(op) and sales > 0:
                        recovered.append(ForecastObservation(ticker=ticker, name=universe[ticker],
                            broker='KIS 집계', report_id=f'kis-{ticker}-{row["as_of"]}',
                            report_date=row['as_of'], period=f'{year}FY', scope='annual',
                            sales_krw_100m=float(sales), operating_profit_krw_100m=float(op),
                            source_url=f'{ESTIMATE_URL}?SHT_CD={ticker}',
                            extraction_method='KIS Developers 종목추정실적', confidence=.9, stale=False))
                if not recovered:
                    raise ValueError('annual amounts unavailable')
                observations.extend(recovered)
                verified.append(ticker)
                fallback_verified.append(ticker)
                audit['fallbackResolved'] = True
                checks[ticker].update(status='KIS 대체 원문 확인', lastVerifiedAt=stamp,
                    sourceDate=row['as_of'], nextCheckAt=(now+timedelta(hours=24)).isoformat())
                attempt.update(status='정상', sourceDate=row['as_of'])
            except Exception as exc:
                attempt.update(status=f'실패·{type(exc).__name__}')
            fallback_attempts.append(attempt)
    fresh = aggregate_consensus(observations, as_of=now.date())
    for row in fresh:
        if all(item.get('broker') == 'KIS 집계' for item in row.get('estimates', [])):
            row.update(status='외부 집계 컨센서스', source='KIS Developers 종목추정실적')
    selected_fresh = set()
    for row in fresh:
        key = (row['ticker'], row['period'])
        old = points.get(key)
        row.update(lastVerifiedAt=stamp, fetchStatus='정상')
        if old is None or (row.get('latestReportDate') or '') >= (old.get('latestReportDate') or ''):
            points[key] = row
            selected_fresh.add(row['ticker'])
    merged = sorted(points.values(), key=lambda row: (str(row.get('ticker')), str(row.get('period'))))
    json_write(path, merged)
    json_write(state_path, {'byTicker': checks})
    json_write(path.with_name('incremental_observations.json'), [asdict(row) for row in observations])
    json_write(path.with_name('incremental_source_audit.json'), audits)
    if audits:
        json_write(out/'forecast_refresh_runs'/f'{now:%Y%m%dT%H%M%S%f}.json',
                   {'checkedAt': stamp, 'audit': audits, 'observations': [asdict(row) for row in observations]})
    verified_today = [ticker for ticker in universe
                      if str(checks.get(ticker, {}).get('lastVerifiedAt') or '')[:10] == now.date().isoformat()]
    date_values = [checks[ticker].get('sourceDate') for ticker in verified_today if checks[ticker].get('sourceDate')]
    deferred = [row for row in audits if row.get('deferred')]
    # Missing provider coverage is not the same as a transport/parser failure.
    unresolved = [row for row in retry_failures if not row.get('fallbackResolved')]
    by_ticker_points = {}
    for row in merged:
        by_ticker_points.setdefault(str(row.get('ticker', '')).zfill(6), []).append(row)
    universe_audit = []
    for ticker, name in sorted(universe.items()):
        check = checks.get(ticker, {})
        status = str(check.get('status') or ('미지원 코드' if not re.fullmatch(r'\d{6}', ticker) else '재시도 대기'))
        source_failed = any(token in status for token in ('수집실패', '확인 실패', '호출제한'))
        universe_audit.append({'ticker': ticker, 'name': name, 'status': status,
            'sourceFailure': source_failed, 'lastAttemptAt': check.get('lastAttemptAt'),
            'lastVerifiedAt': check.get('lastVerifiedAt'), 'sourceDate': check.get('sourceDate'),
            'retainedForecastDates': sorted({r['latestReportDate'] for r in by_ticker_points.get(ticker, [])
                                             if r.get('latestReportDate')}),
            'sourceUrl': fnguide_consensus_url(ticker) if re.fullmatch(r'\d{6}', ticker) else None})
    universe_failures = [row for row in universe_audit if row['sourceFailure']]
    unavailable_universe = [row for row in universe_audit if not row['sourceFailure']
                           and any(token in row['status'] for token in ('없음', '미제공'))]
    json_write(out/'forecast-universe-audit.json', universe_audit)
    report = {
        'status': '부분실패·검증값 보존' if universe_failures or deferred else '정상',
        'generatedAt': stamp, 'priceDate': str(pd.to_datetime(prices.date).max().date()),
        'source': 'FnGuide 공개 집계·기존 검증 증권사 원문',
        'requestedUniverseCount': len(universe), 'attempted': len(audits)-len(deferred),
        'newRequestsThisRun': len(audits)-len(deferred),
        'verifiedTickerCount': len(verified), 'newlySelectedTickerCount': len(selected_fresh),
        'verifiedTodayTickerCount': len(verified_today),
        'unavailableUniverseCount': len(unavailable_universe), 'failureUniverseCount': len(universe_failures),
        'unsupportedCount': len(unsupported),
        'newlySelectedTickers': sorted(selected_fresh), 'sourceAsOfDate': max(date_values, default=None),
        'cachedCheckCount': len(universe)-len(targets)-len(unsupported),
        'unavailableCount': len(unavailable)-len(parse_failures), 'failureCount': len(unresolved),
        'deferredCount': len(deferred), 'unsupported': unsupported,
        'failures': unresolved, 'unavailable': unavailable,
        'fallbackAttempted': len(fallback_attempts), 'fallbackVerifiedTickers': fallback_verified,
        'fallbackAttempts': fallback_attempts,
        'reuseStatus': '유효기간 내 원문 검증결과 재사용' if not targets else None,
        'policy': '실제 원문 기준일·확인일 분리; 실패 종목은 원래 날짜와 이전값 보존; 같은 기간 최신 원문 우선',
    }
    json_write(out/'forecast-refresh-report.json', report)
    return report
