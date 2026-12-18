"""Rebuild every numeric board without publishing or changing the user's holdings."""
import argparse
import copy
import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from growth_discovery import KST, build_growth_board, collect_disclosures, collect_news_hints, number
from growth_sources import (collect_investor_flows, collect_trade_evidence,
                            consensus_evidence, product_exposure)
from growth_documents import collect_verified_documents
from youtube_content import collect_youtube_content
from refresh_store import (json_write, read_json, run_lock, snapshot_files, public_fields, digest,
                           store_verified_frames, load_verified_frames)
from recommendation_performance import empty_ledger, evaluate
from recommendation_continuity import attach_recommendation_history
from save_ticker_news import refresh_or_retain as refresh_saveticker_news, validate_board as validate_saveticker_board
from performance_prices import collect_performance_prices
from board_contract import load_contract
from value_growth import build_value_growth_board
from forecast_integration import integrate_from_files
from consensus_refresh import refresh_forecast_inputs
from future_fundamentals import attach_future_fundamentals
from rotation_screener import (MarketDataLoader, attach_market_snapshot, build_entry_board,
                              build_value_board, load_config, load_fundamentals, run_engine, write_outputs)


def refresh_holdings(previous, prices, fundamentals):
    result = copy.deepcopy(previous)
    latest = prices.sort_values('date').groupby('ticker').tail(1)
    names = {r['name']: r for r in latest.to_dict('records')}
    financials = {r['ticker']: r for r in fundamentals.to_dict('records')}
    price_date = prices.date.max().strftime('%Y-%m-%d')
    valuation = latest[['ticker', 'market_cap']].merge(
        fundamentals[['ticker', 'sector', 'normalized_ttm_op']], on='ticker', how='inner')
    valuation['pop'] = valuation.market_cap / valuation.normalized_ttm_op.where(valuation.normalized_ttm_op > 0)
    medians = valuation[valuation['pop'].between(.1, 300)].groupby('sector')['pop'].median()
    values, costs, updated, missing = {}, 0.0, 0, []
    for row in result.get('rows', []):
        stock = names.get(row['name'])
        if not stock or pd.Timestamp(stock['date']).strftime('%Y-%m-%d') != price_date:
            missing.append(row['name'])
            row['special'] = f"가격 갱신 실패 · 이전 기준 {row.get('basis', '미확인')}"
            continue
        # Quantities and average purchase costs remain exactly as entered by user.
        quantity, avg = number(row.get('qty')), number(row.get('avg'))
        close = float(stock['close'])
        if quantity is None or avg is None or avg <= 0:
            missing.append(row['name'])
            continue
        old = {k: row.get(k) for k in ('judgment', 'action', 'fairRange', 'valuePosition', 'basis')}
        row.setdefault('previousAssessment', old)
        # Presentation judgments are user-owned display fields. Restore and preserve them;
        # only objective prices, returns, dates and ratios are refreshed automatically.
        locked = row.get('previousAssessment') or old
        judgment = locked.get('judgment', row.get('judgment'))
        action = locked.get('action', row.get('action'))
        fair_range = locked.get('fairRange', row.get('fairRange'))
        f = financials.get(stock['ticker'], {})
        op, prev_op = number(f.get('op_current')), number(f.get('op_previous'))
        if op is not None and prev_op is not None and prev_op > 0 and op >= 0:
            op_text = f'{(op/prev_op-1)*100:+.1f}% 실제'
        elif op is not None and prev_op is not None:
            op_text = '흑자전환' if op > 0 >= prev_op else '적자' if op < 0 else '비교불가'
        else:
            op_text = '자료없음'
        history = prices[prices.ticker.eq(stock['ticker'])].sort_values('date')
        recent = history.tail(63)
        high = float(recent.high.max())
        drawdown = (close/high-1)*100 if high > 0 else None
        ttm, cap = number(f.get('normalized_ttm_op')), number(stock.get('market_cap'))
        pop = cap/ttm if ttm and ttm > 0 and cap else None
        sector = f.get('sector')
        median = number(medians.get(sector))
        premium = (pop/median-1)*100 if pop and median and median > 0 else None
        value_text = f'{abs(premium):.1f}% ' + ('할인' if premium < 0 else '프리미엄') if premium is not None else '산출불가'
        row.update(ticker=stock['ticker'], close=close, ret=f'{(close/avg-1)*100:+.2f}%',
                   drawdown3m=f'{drawdown:.2f}%' if drawdown is not None else '자료없음',
                   opGrowth=op_text, valuePosition=value_text, fairRange=fair_range,
                   judgment=judgment, action=action,
                   special=f"실적 {str(f.get('as_of', '미수집'))[:10]} · 종가 {close:,.0f}원",
                   basis=f'{price_date} 검증 종가', priceChange='가격·공시 수치 재계산')
        values[row['name']] = close * quantity
        costs += avg * quantity
        updated += 1
    total = sum(values.values())
    # Preserve the user's existing exposure taxonomy, recompute weights only.
    sector_map = {'SK하이닉스':'메모리', '코리아써키트':'PCB·기판·광학', 'LG이노텍':'PCB·기판·광학',
                  '대덕전자':'PCB·기판·광학', '테스':'반도체 장비', '피에스케이':'반도체 장비',
                  '일진전기':'전력기기', 'HD현대일렉트릭':'전력기기', '엠앤씨솔루션':'방산',
                  '삼성전자':'메모리', '삼성전기':'PCB·기판·광학', '한화오션':'조선',
                  '티에스이':'반도체 장비', '유니트론텍':'반도체 유통'}
    exposure = result.setdefault('exposure', {})
    sectors = exposure.setdefault('sectors', [])
    for sector_name in sorted({sector_map.get(n, '기타') for n in values}):
        if not any(entry['name'] == sector_name for entry in sectors):
            sectors.append({'name': sector_name})
    for entry in exposure.get('sectors', []):
        weight = sum(v for n,v in values.items() if sector_map.get(n, '기타') == entry['name']) / total * 100 if total else 0
        entry.update(weight=f'{weight:.1f}%', status='과밀' if weight >= 30 else '부족' if weight == 0 else '적정')
    axes = {'AI 직접': {'메모리','PCB·기판·광학','반도체 장비'}, 'AI 인프라': {'전력기기'},
            'Physical AI': {'로봇·자동화'}, '비AI 산업': {'방산','조선','자동차·소비재','반도체 유통','기타'}}
    for entry in exposure.get('topAxes', []):
        weight = sum(v for n,v in values.items() if sector_map.get(n, '기타') in axes.get(entry['name'],set())) / total * 100 if total else 0
        entry.update(weight=f'{weight:.1f}%', status='과밀' if weight >= 50 else '부족' if weight == 0 else '적정')
    exposure['basis'] = f'{price_date} 검증 종가 × 기존 보유수량' + (' · 일부 누락' if missing else '')
    result['valuationBasis'] = f'보유수량·평균매입가 유지 · {price_date} 종가 · 총매입 {costs:,.0f}원 · 총평가 {total:,.0f}원'
    result['status'] = f'보유 {updated}/{len(result.get("rows", []))}종목 가격·공시 재평가 · 실거래·보유수량 변경 없음'
    result['events'] = []
    if 'assessments' in result:
        held = {row['ticker'] for row in result['rows']}
        result['assessments'] = [item for item in result['assessments'] if item['ticker'] in held]
    result['refreshStatus'] = {'priceDate': price_date, 'updated': updated, 'missing': missing,
                               'assessment': '기존 주관적 목표가 대신 검증된 수치로 재평가; 매매 지시 아님'}
    return result


def refresh_youtube_prices(source, prices):
    """Never replace historical speaker statements with invented fresh summaries."""
    result = copy.deepcopy(source)
    latest = prices.sort_values('date').groupby('ticker').tail(1)
    by_name = {r['name']: r for r in latest.to_dict('records')}
    price_date = prices.date.max().strftime('%Y-%m-%d')
    count = 0
    for row in result.get('recommendations', []):
        stock = by_name.get(row[1])
        if stock and pd.Timestamp(stock['date']).strftime('%Y-%m-%d') == price_date:
            row[6] = f'{float(stock["close"]):,.0f}원 · {price_date} 종가 / 발언 내용은 원래 날짜 기준'
            count += 1
    result['meta']['priceBasis'] = f'일치 종목 {count}개 가격 {price_date} 갱신 · 영상 발언은 기존 공개일 기준'
    result['meta']['priceUpdatedKST'] = datetime.now(KST).strftime('%Y-%m-%d %H:%M')
    result.setdefault('refreshStatus', {})['prices'] = {'status': '가격갱신', 'priceCount': count}
    return result


def isolated_section(name, build, previous, states, context):
    try:
        result = build()
        if not isinstance(result, dict):
            raise RuntimeError('평가 결과 형식 오류')
        raw_status = result.get('dataStatus', {})
        raw_status = raw_status.get('status', '') if isinstance(raw_status, dict) else ''
        if result.get('status') in ('실패', '자료없음', '수집실패') or raw_status in ('실패', '자료없음', '수집실패'):
            raise RuntimeError('필수 원자료를 확보하지 못했습니다.')
        states[name] = {'status': '계산완료', **context}
        result['refreshState'] = states[name]
        return result
    except Exception as exc:
        states[name] = {'status': '실패·이전유지', 'error': type(exc).__name__ + ': 원자료 또는 계산 검증 실패',
                        'attemptedAt': context['generatedAt']}
        result = copy.deepcopy(previous.get(name, {}))
        result['refreshState'] = {**result.get('refreshState', {}), **states[name]}
        return result


def attach_forecast_status(report, status):
    """Merge source verification metadata without weakening reported-financial checks."""
    fundamentals = report.setdefault('fundamentals', {})
    fundamentals['forecastIntegration'] = status
    if status.get('status') != '정상':
        return
    base = dict(fundamentals.get('consensus') or {})
    fresh = sorted(set(base.get('freshTickers', [])) | set(status.get('freshTickers', [])))
    verified = dict(base.get('verifiedAtByTicker', {}))
    verified.update(status.get('verifiedAtByTicker', {}))
    source_dates = [value for value in (base.get('asOfDate'), status.get('asOfDate')) if value]
    base.update(status='정상', source='KIS + 증권사 리포트·FnGuide + 회사 공식 가이던스',
                asOfDate=max(source_dates, default=None), freshTickers=fresh,
                verifiedAtByTicker=verified, problem=None,
                forecastIntegratedTickers=status.get('integratedTickers', 0),
                guidancePreferredTickers=status.get('guidancePreferredTickers', 0))
    fundamentals['consensus'] = base
    fundamentals['consensusAsOfDate'] = base.get('asOfDate')
    if status.get('totalConsensusCoverage') is not None:
        fundamentals['consensusCoverage'] = status['totalConsensusCoverage']


def attach_value_source_status(board, report):
    """Expose retained-source dates without changing scores or price cutoffs."""
    section = board['p2']
    notes = []
    description_status = report.get('refreshPlan', {}).get('listingDescriptions', {})
    if description_status:
        section.setdefault('dataStatus', {})['listingDescriptions'] = description_status
        if description_status.get('retainedCount'):
            dates = ', '.join(sorted({value[:10] for value in description_status.get('retainedAsOfDates', [])}))
            notes.append(f'업종·제품 설명의 최신 조회가 실패하여 {dates} 검증값을 원래 날짜로 유지했습니다.')
    fundamentals = report.get('fundamentals', {})
    refresh = fundamentals.get('forecastRefresh', {})
    if refresh:
        refresh.setdefault('unsupportedCount', len(refresh.get('unsupported', [])))
        section.setdefault('dataStatus', {})['forecastRefresh'] = {
            key: refresh.get(key) for key in ('status', 'generatedAt', 'priceDate', 'requestedUniverseCount',
                'attempted', 'verifiedTickerCount', 'verifiedTodayTickerCount', 'newlySelectedTickerCount', 'sourceAsOfDate',
                'unavailableCount', 'failureCount', 'deferredCount', 'cachedCheckCount',
                'reuseStatus', 'newRequestsThisRun', 'unavailableUniverseCount', 'failureUniverseCount', 'unsupportedCount')
        }
        verified_day = str(refresh.get('generatedAt') or '')[:10] or '확인일 미상'
        notes.append(f"컨센서스 {verified_day} 원문 {refresh.get('verifiedTodayTickerCount', refresh.get('verifiedTickerCount', 0))}종목 확인 · "
                     f"공급자 기준일 {refresh.get('sourceAsOfDate') or '추가확보 없음'} · "
                     f"미제공 {refresh.get('unavailableUniverseCount', refresh.get('unavailableCount', 0))}종목 · "
                     f"호출/판독실패 {refresh.get('failureUniverseCount', refresh.get('failureCount', 0))}종목 · "
                     f"공급자 코드 미지원 {refresh.get('unsupportedCount', 0)}종목.")
    consensus = fundamentals.get('consensus', {})
    if (consensus.get('attempted', 0) and not consensus.get('collected', 0) and consensus.get('cachedCoverage', 0)
            and not (refresh.get('verifiedTodayTickerCount') or refresh.get('verifiedTickerCount'))):
        as_of = consensus.get('asOfDate')
        section.setdefault('dataStatus', {})['consensusRefresh'] = {
            'status': '최신값 미확보·이전 검증값 유지', 'asOfDate': as_of,
            'attempted': consensus['attempted'], 'collected': 0,
        }
        notes.append(f'컨센서스 최신값은 추가 확보하지 못해 {as_of} 검증치를 유지했습니다.')
    for note in notes:
        if note not in section.get('notice', ''):
            section['notice'] = (section.get('notice', '') + ' ' + note).strip()


def rebuild(args, config):
    out = config['output_dir']
    out.mkdir(parents=True, exist_ok=True)
    previous = read_json(config['base_data_file'], {})
    generated = datetime.now(KST).isoformat(timespec='seconds')
    if args.reuse_snapshot:
        prices, fundamentals, report = load_verified_frames(out, config['cache_dir'])
    else:
        config['lookback_business_days'] = max(280, config.get('lookback_business_days', 80))
        if args.full_refresh:
            config.update(refresh_universe=True, dart_cache_max_age_hours=0,
                          market_snapshot_cache_max_days=0, force_refresh=True)
        loader = MarketDataLoader(config)
        prices, source = loader.load()
        prices, snapshot_status = attach_market_snapshot(prices, config)
        fundamentals, fundamental_status = load_fundamentals(prices, config)
        report = dict(loader.report, fundamentals=fundamental_status, marketSnapshot=snapshot_status, engineSource=source)
        if report.get('qualityStatus') != '정상':
            json_write(out/'failed_collection_report.json', report)
            raise RuntimeError('전체시장 가격 검증 실패 · 이전 검증 원자료와 게시 자료를 보존했습니다.')
        required_financials = {
            'ticker', 'sector', 'normalized_ttm_op', 'normalized_quarter_count',
            *(f'normalized_sales_q{quarter}' for quarter in (3, 4, 1, 2)),
            *(f'normalized_op_q{quarter}' for quarter in (3, 4, 1, 2)),
        }
        financial_failed = (fundamentals.empty or not required_financials.issubset(fundamentals.columns)
                            or fundamental_status.get('status') in ('실패', '자료없음', '수집실패'))
        if financial_failed:
            _, retained, retained_report = load_verified_frames(out, config['cache_dir'])
            fundamentals = retained
            report['fundamentals'] = dict(retained_report['fundamentals'],
                retentionStatus='최신 수집 실패·원래 기준일 유지', failedAttemptAt=generated)
    if report.get('qualityStatus') != '정상':
        raise RuntimeError('Whole-market price validation incomplete; live data not overwritten')
    if prices.empty or str(pd.to_datetime(prices.date).max().date()) != report.get('latestPriceDate'):
        raise RuntimeError('가격 파일과 검증 보고서 기준일이 다릅니다.')
    report['runMode'] = '저장자료 재계산' if args.reuse_snapshot else '증분 수집'
    report['attemptedAt'] = generated
    if config.get('mode') == 'live' and not args.reuse_evidence:
        report.setdefault('fundamentals', {})['forecastRefresh'] = refresh_forecast_inputs(prices, config)
    fundamentals, forecast_status = integrate_from_files(
        fundamentals,
        config.get('forecast_consensus_file', 'test_output/forecast_engine/forecast_consensus.json'),
        config.get('guidance_file', 'test_output/guidance.json'),
    )
    fundamentals = attach_future_fundamentals(fundamentals)
    rolling_audit = [{
        'ticker': row['ticker'], 'name': row.get('name'),
        'status': '정상' if row.get('value_fundamental_complete') else '필수 전망 부족·선정 제외',
        'targetPeriod': row.get('value_fundamental_period'),
        'baselinePeriod': row.get('value_fundamental_baseline_period'),
        'method': row.get('value_fundamental_forecast_method'),
        'sourceDate': row.get('value_fundamental_source_date'),
        'verifiedAt': row.get('value_fundamental_verified_at'),
    } for row in fundamentals.to_dict('records')]
    json_write(out/'rolling-fundamental-audit.json', rolling_audit)
    report.setdefault('fundamentals', {})['rollingEvaluation'] = {
        'requestedCount': len(fundamentals),
        'availableCount': int(fundamentals['value_fundamental_complete'].sum()),
        'annualWeightedEstimateCount': int(fundamentals['value_fundamental_forecast_mode'].eq('annual_weighted_estimate').sum()),
        'policy': '최신 확정분기 다음 4분기 전망 / 최근 4분기 확정실적',
    }
    attach_forecast_status(report, forecast_status)
    manifest = store_verified_frames(out, config['cache_dir'], prices, fundamentals, report, generated)
    engine_version = digest({name: (Path(__file__).parent/name).read_text('utf-8') for name in (
        'rotation_screener.py', 'rotation_rules.py', 'growth_discovery.py', 'reported_financials.py',
        'dart_fundamentals.py', 'kis_consensus.py',
        'growth_sources.py', 'growth_documents.py', 'forecast_integration.py', 'future_fundamentals.py',
        'consensus_refresh.py', 'rolling_fundamentals.py',
        'value_growth.py',
        'combined_recommendations.py', 'performance_feedback.py')})[:16]
    context = {'generatedAt': generated, 'snapshotId': manifest['snapshotId'],
               'sourceCutoff': report['latestPriceDate'], 'mode': report['runMode'], 'engineVersion': engine_version}
    context['runId'] = digest(context)[:24]
    states = {}
    p11 = isolated_section('p11', lambda: run_engine(
        prices, config, report.get('engineSource', 'verified-snapshot'), fundamentals,
    ),
                           previous, states, context)
    p1 = {'retired': True, 'rows': [], 'status': '순환으로 통합'}
    states['p1'] = dict(context, status='통합 종료')
    source_previous = {}
    value_source = isolated_section(
        'valueSource', lambda: build_value_board(fundamentals, config, report['fundamentals'], prices),
        source_previous, states, context,
    )
    collection = {}
    growth_candidates = []
    def growth_section():
        nonlocal collection, growth_candidates
        events, collection = collect_disclosures(config, set(prices.ticker), reuse=args.reuse_evidence)
        _, collection['news'] = collect_news_hints(config, sorted(set(prices['name'])), reuse=args.reuse_evidence)
        sector_events, collection['industryStatistics'] = collect_trade_evidence(config, reuse=args.reuse_evidence)
        investor_flows, collection['investorFlows'] = collect_investor_flows(
            config, prices, reuse=args.reuse_evidence,
        )
        documents, collection['verifiedDocuments'] = collect_verified_documents(config, set(prices.ticker), reuse=args.reuse_evidence)
        collection['ir'] = collection['verifiedDocuments']
        consensus_status = report['fundamentals'].get('consensus', {})
        forecasts = consensus_evidence(fundamentals, consensus_status)
        events = list(events) + forecasts + documents
        collection['consensus'] = {'status': consensus_status.get('status', '미수집'),
                                  'asOfDate': consensus_status.get('asOfDate'),
                                  'evidenceCount': sum(e['status'] == '유효' for e in forecasts)}
        listing_path = config['cache_dir']/'krx_listing_desc.csv'
        listing = pd.read_csv(listing_path, dtype={'Code': str}) if listing_path.exists() else pd.DataFrame()
        links = {e['eventId']: product_exposure(listing, e) for e in sector_events}
        result = build_growth_board(
            prices, fundamentals, events, collection,
            sector_events=sector_events,
            sector_links=links,
            investor_flows=investor_flows,
            config=config,
        )
        growth_candidates = result.pop('_audit')
        json_write(out/'growth_audit.test.json', growth_candidates)
        portable_events = [{k: v for k, v in event.items() if not (
            event.get('sourceType') in ('뉴스', 'IR') and k in ('excerpt', 'verifiedBy'))} for event in events]
        json_write(out/'evidence_snapshot.json', {'events': portable_events, 'sectors': sector_events, 'collection': collection})
        evidence_manifest = snapshot_files(config['cache_dir']/'snapshots', {'evidence': out/'evidence_snapshot.json'},
            {'sourceCutoff': report['latestPriceDate'], 'firstStoredAt': generated})
        context['evidenceSnapshotId'] = evidence_manifest['snapshotId']
        return result
    growth_source = isolated_section('growthSource', growth_section, source_previous, states, context)
    def value_growth_section():
        if states['valueSource']['status'] != '계산완료' or states['growthSource']['status'] != '계산완료':
            raise RuntimeError('가치 또는 성장 원본 계산 실패로 가치성장 계산을 보류했습니다.')
        issue_input = read_json(config['cache_dir']/'issue-input.json', {})
        source_review = issue_input.get('sourceReview', {})
        if not source_review.get('candidateRiskHolds'):
            source_review = issue_input.get('coverage', {}).get('sourceReview', {})
        risk_holds = source_review.get('candidateRiskHolds', [])
        return build_value_growth_board(
            value_source, growth_source, growth_candidates, fundamentals, prices, p11,
            risk_holds=risk_holds,
        )
    p2 = isolated_section('p2', value_growth_section, previous, states, context)
    json_write(out/'value_source.test.json', public_fields(value_source))
    json_write(out/'growth_source.test.json', public_fields(growth_source))
    _, board_path, _ = write_outputs(p1, p11, p2, report, config)
    board = read_json(board_path)
    board['p2'] = public_fields(p2)
    board.pop('growth', None)
    board['p3'] = isolated_section('p3', lambda: refresh_holdings(previous.get('p3', {}), prices, fundamentals),
                                   previous, states, context)
    evidence_checked = str(collection.get('checkedAt') or collection.get('cacheReadAt') or '')[:10]
    board['meta']['sourceSummary'] = (
        f"가격 {report['latestPriceDate']} · 재무공시 "
        f"{report['fundamentals'].get('asOfDate') or '미확인'} · 성장근거 "
        f"{evidence_checked or '확인일 미상'} · 컨센서스 "
        f"{report['fundamentals'].get('consensusAsOfDate') or '공급일 미확인'} · {report['runMode']}"
    )
    board['meta']['uiContractVersion'] = load_contract()['version']
    board['meta']['audit'] = {'checkedAtKST': datetime.now(KST).strftime('%Y-%m-%d %H:%M'), 'sourceDate': report['latestPriceDate'],
                            'summary': report['runMode'] + ' · 구역별 검증 · 보유수량·평단 보존'}
    board['meta']['nextTradingDay'] = '거래소 개장일 확인 후 확정'
    board['meta']['runId'] = context['runId']
    board['meta']['refreshState'] = context
    board['meta']['note'] = (
        '순환은 종목 추천 없이 5·10·20일 섹터 추세만 표시합니다. 가치성장은 시장 관심·성장과 '
        '절대 저평가·성장을 분리하며, 종합추천은 가치성장·추세확인 섹터·비과열 교집합입니다.'
    )
    section_dir = out / 'sections'
    youtube_path = config['base_data_file'].parent/'youtube-market.json'
    if youtube_path.exists():
        youtube = refresh_youtube_prices(json.loads(youtube_path.read_text('utf-8-sig')), prices)
        # Morning captions, summaries and their verification dates remain intact.
        json_write(out/'youtube-market.test.json', public_fields(youtube))
    saveticker_path = config['base_data_file'].parent/'saveticker-market.json'
    previous_saveticker = read_json(saveticker_path)
    if args.reuse_evidence and previous_saveticker:
        saveticker = previous_saveticker
    else:
        saveticker = refresh_saveticker_news(previous_saveticker, datetime.now(KST))
    validate_saveticker_board(saveticker)
    json_write(out/'saveticker-market.test.json', public_fields(saveticker))
    report['saveticker'] = saveticker.get('collection', {})
    report['growth'] = collection
    report['holdings'] = board['p3'].get('refreshStatus', {})
    ledger = read_json(config['base_data_file'].parent/'recommendation-history.json', empty_ledger())
    performance_prices, performance_price_status = collect_performance_prices(ledger, prices, config, reuse=args.reuse_snapshot)
    performance = evaluate(ledger, performance_prices, generated_at=generated, cost_bps=config.get('performance_cost_bps', 0))
    performance['priceCollection'] = performance_price_status
    from performance_feedback import rank_recent
    combined = rank_recent(board, performance, source_date=report['latestPriceDate'],
                           generated_at=generated, snapshot_id=manifest['snapshotId'])
    combined['refreshState'] = dict(context, status='계산완료')
    combined['runId'] = context['runId']
    board, combined = attach_recommendation_history(
        board, combined, ledger, trading_sessions=list(pd.to_datetime(prices['date']).dt.date),
    )
    attach_value_source_status(board, report)
    # Reuse this full run for the morning/afternoon issue stage.
    from issue_spread import refresh as refresh_issues
    refresh_issues(board=board, slot=getattr(args, 'issue_slot', None) or ('08:00' if datetime.now(KST).hour < 12 else '15:00'))
    json_write(board_path, public_fields(board))
    for section in ('p1', 'p11', 'p2', 'p3', 'meta'):
        json_write(section_dir / f'{section}.test.json', public_fields(board[section]))
    states['combined'] = combined['refreshState']
    json_write(out/'combined_audit.test.json', combined)
    json_write(out/'combined-recommendations.test.json', combined)
    performance['feedback'] = combined['feedback']
    if (config['cache_dir']/'performance_prices.pkl.gz').exists():
        perf_snapshot = snapshot_files(config['cache_dir']/'snapshots',
            {'performancePrices': config['cache_dir']/'performance_prices.pkl.gz'},
            {'sourceCutoff': performance.get('priceDate'), 'firstStoredAt': generated})
        performance['priceSnapshotId'] = perf_snapshot['snapshotId']
    json_write(out/'recommendation-performance.test.json', performance)
    report['sectionStates'] = states
    report['performancePrices'] = performance_price_status
    report['snapshotId'] = manifest['snapshotId']
    if states['growthSource']['status'] == '계산완료':
        report['evidenceSnapshotId'] = context.get('evidenceSnapshotId')
    json_write(out/'collection_report.test.json', report)
    json_write(out/'refresh-status.test.json', {'runId': context['runId'], 'attemptedAt': generated,
        'sourceDate': report['latestPriceDate'], 'sections': states})
    # Independent research uses the same verified inputs, never changes legacy
    # rankings or portfolio inputs, and cannot block their validated refresh.
    try:
        from refresh_scenarios import refresh as refresh_scenarios
        refresh_scenarios(config['base_data_file'].parent, output_dir=out,
                          cache_dir=config['cache_dir'], old_board=board)
    except Exception as exc:
        json_write(out/'scenario-refresh-status.json', {'status': '실패·이전유지',
            'attemptedAt': generated, 'priceDate': report['latestPriceDate'], 'error': str(exc)})
    print(json.dumps({'priceDate':report['latestPriceDate'], 'valueGrowthCount':len(p2.get('rows',[])),
                      'valueSourceCount':len(value_source.get('_allRows', [])),
                      'growthSourceCount':len(growth_candidates),
                      'combinedCount': len(combined.get('rows', [])), 'sections': states}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--issue-slot', choices=['08:00', '15:00'], help='지연된 전체 실행에도 원래 예약 단계 유지')
    parser.add_argument('--config', type=Path, default=Path('config.kis.example.json'))
    parser.add_argument('--reuse-snapshot', action='store_true', help='저장된 가격·재무만 재사용')
    parser.add_argument('--reuse-evidence', action='store_true', help='외부 근거 수집을 하지 않음')
    parser.add_argument('--full-refresh', action='store_true', help='정기 전체 재확인; 기본은 증분 수집')
    args = parser.parse_args()
    from issue_spread import trading_day
    if not trading_day(datetime.now(KST)):
        return
    config = load_config(args.config, None)
    with run_lock(config['cache_dir']):
        rebuild(args, config)


if __name__ == '__main__':
    main()
