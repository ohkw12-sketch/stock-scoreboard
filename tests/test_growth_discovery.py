import copy
import json
import unittest
from datetime import datetime

import pandas as pd

from growth_discovery import (KST, PriceResponse, build_growth_board, confidence,
                              fundamental_profile, merge_events, parse_disclosure)

NOW = datetime(2026, 9, 5, 9, tzinfo=KST)


def event(ticker='000001', identity='a', published='2026-04-01', **changes):
    e = dict(ticker=ticker, eventId=identity, receipt=identity, kind='수주', subject='장비공급',
             signedAt=published, firstPublished=published, publishedAt=published, source='DART',
             sourceType='공시', status='유효', polarity='positive', activeUntil='2027-06-30',
             materiality=70, lastVerified='2026-09-05T09:00:00+09:00')
    e.update(changes)
    return e


def prices(count=6):
    dates = pd.bdate_range('2026-01-01', '2026-09-04')
    return pd.DataFrame([dict(ticker=f'{i:06d}', name=f'종목{i}', sector=f'산업{i//3}', date=d,
                              close=100.0, high=101, low=99, open=100, adjusted=True)
                         for i in range(1,count+1) for d in dates])


def fundamentals(count=1, quarterly_sales=40_000_000_000):
    return pd.DataFrame([
        dict(ticker=f'{i:06d}', report_code='11013', sales_current=quarterly_sales,
             sales_previous=quarterly_sales / 2, op_current=quarterly_sales * .2,
             op_previous=quarterly_sales * .1, as_of='2026-03-31',
             normalized_sales_q3=quarterly_sales, normalized_sales_q4=quarterly_sales,
             normalized_sales_q1=quarterly_sales, normalized_sales_q2=quarterly_sales,
             normalized_op_q3=quarterly_sales * .2, normalized_op_q4=quarterly_sales * .2,
             normalized_op_q1=quarterly_sales * .2, normalized_op_q2=quarterly_sales * .2,
             normalized_quarter_count=4,
             consensus_sales_2026=quarterly_sales * 4 / 100_000_000,
             consensus_op_2026=quarterly_sales * 4 * .2 / 100_000_000,
             consensus_sales_2027=quarterly_sales * 4 * 1.2 / 100_000_000,
             consensus_op_2027=quarterly_sales * 4 * .25 / 100_000_000)
        for i in range(1, count + 1)
    ])


class GrowthTest(unittest.TestCase):
    def test_no_positive_evidence_means_no_candidates(self):
        board = build_growth_board(prices(), pd.DataFrame(), [], {}, NOW)
        self.assertEqual(board['rows'], [])
        self.assertEqual(board['sectors'], [])

    def test_public_growth_excludes_construction_and_bio_by_official_industry(self):
        p = prices(3)
        p.loc[p.ticker.eq('000001'), ['sector', 'listing_industry']] = ['반도체', '의약품 제조업']
        p.loc[p.ticker.eq('000002'), ['sector', 'listing_industry']] = ['산업재', '종합 건설업']
        p.loc[p.ticker.eq('000003'), ['sector', 'listing_industry']] = ['반도체', '전자부품 제조업']
        events = [event(ticker=f'{i:06d}', identity=str(i), published='2026-09-03') for i in range(1, 4)]
        board = build_growth_board(p, pd.DataFrame(), events, {}, NOW)
        self.assertEqual([row['ticker'] for row in board['rows']], ['000003'])

    def test_old_unreacted_event_survives(self):
        board = build_growth_board(prices(), pd.DataFrame(), [event()], {}, NOW)
        self.assertEqual(len(board['rows']),1)
        self.assertEqual(board['rows'][0]['oldEvidenceCount'],1)
        self.assertEqual(board['rows'][0]['priceReflection'],'미반영 가능')

    def test_old_unknown_price_adjustments_do_not_claim_underreaction(self):
        p = prices().drop(columns='adjusted')
        board = build_growth_board(p, pd.DataFrame(), [event()], {}, NOW)
        self.assertEqual(board['rows'], [])

    def test_recent_single_evidence_can_enter_with_unknown_price(self):
        p = prices().drop(columns='adjusted')
        board = build_growth_board(p, pd.DataFrame(), [event(published='2026-09-03')], {}, NOW)
        self.assertEqual(len(board['rows']),1)
        self.assertEqual(board['rows'][0]['confidence'],'초기')

    def test_expired_contract_not_counted(self):
        board = build_growth_board(prices(), pd.DataFrame(), [event(activeUntil='2026-08-01')], {}, NOW)
        self.assertEqual(board['rows'], [])

    def test_cancelled_event_not_counted(self):
        board = build_growth_board(prices(), pd.DataFrame(), [event(status='무효',polarity='negative')], {}, NOW)
        self.assertEqual(board['rows'], [])

    def test_future_information_not_used(self):
        board = build_growth_board(prices(), pd.DataFrame(), [event(published='2026-09-07')], {}, NOW)
        self.assertEqual(board['rows'], [])

    def test_republication_not_extra_evidence(self):
        a = event()
        b = event(receipt='b',publishedAt='2026-09-01',correction=True)
        merged = merge_events([a,b])
        self.assertEqual(len(merged),1)
        self.assertEqual(merged[0]['firstPublished'],'2026-04-01')
        self.assertEqual(confidence(merged)['evidenceCount'],1)

    def test_adverse_contract_correction_becomes_counter_evidence(self):
        original = event(amount=100, activeUntil='2026-12-30')
        correction = event(
            receipt='b', publishedAt='2026-09-01', correction=True,
            amount=90, activeUntil='2027-01-30',
        )
        merged = merge_events([original, correction])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['polarity'], 'negative')
        self.assertEqual(merged[0]['status'], '유효')
        self.assertEqual(merged[0]['factType'], '계약정정위험')
        self.assertEqual(merged[0]['previousAmount'], 100)
        self.assertEqual(merged[0]['previousActiveUntil'], '2026-12-30')
        self.assertIn('계약금액 감소', merged[0]['correctionRiskReason'])
        self.assertIn('계약 종료일 연기', merged[0]['correctionRiskReason'])
        self.assertEqual(confidence(merged)['evidenceCount'], 0)

    def test_contract_delay_with_higher_amount_remains_positive(self):
        original = event(amount=100, activeUntil='2026-12-30')
        correction = event(
            receipt='b', publishedAt='2026-09-01', correction=True,
            amount=110, activeUntil='2027-01-30',
        )
        merged = merge_events([original, correction])
        self.assertEqual(merged[0]['polarity'], 'positive')

    def test_confidence_increases_with_independent_information(self):
        self.assertGreater(confidence([event(),event(identity='b')])['score'],confidence([event()])['score'])

    def test_counter_evidence_lowers_confidence(self):
        p = [event(), event(identity='b')]
        self.assertLess(confidence(p+[event(identity='c',polarity='negative',status='무효')])['score'],confidence(p)['score'])

    def test_confidence_does_not_depend_on_age(self):
        self.assertEqual(confidence([event()])['score'],confidence([event(published='2026-09-01')])['score'])

    def test_ir_schedule_alone_is_not_growth_evidence(self):
        item=dict(report_nm='기업설명회(IR)개최',rcept_no='1',rcept_dt='20260901',stock_code='000001')
        parsed=parse_disclosure(item,'<table><tr><td>목적</td><td>기업설명</td></tr></table>',NOW.isoformat())
        self.assertEqual(parsed['polarity'],'neutral')
        self.assertEqual(parsed['status'],'검토필요')

    def test_contract_parser_size_duration(self):
        pairs=[('1. 판매ㆍ공급계약 내용','신규장비'),('확정 계약금액','1,000,000'),
               ('최근 매출액(원)','2,000,000'),('매출액 대비(%)','50'),
               ('3. 계약상대방','고객사'),('시작일','2026-01-01'),('종료일','2028-12-31'),
               ('8. 계약(수주)일자','2026-01-01')]
        html='<table>'+''.join(f'<tr><td>{k}</td><td>{v}</td></tr>' for k,v in pairs)+'</table>'
        item=dict(report_nm='단일판매ㆍ공급계약체결',rcept_no='1',rcept_dt='20260102',stock_code='000001')
        p=parse_disclosure(item,html,NOW.isoformat())
        self.assertEqual(p['status'],'유효')
        self.assertEqual(p['revenueRatio'],50)
        self.assertLess(p['sizePerYearProxy'],20)
        self.assertEqual(p['firstPublished'],'2026-01-02')

    def test_loss_making_company_not_automatically_excluded(self):
        f=pd.DataFrame([dict(ticker='000001',sales_current=200,sales_previous=100,op_current=-5,as_of='2026-06-30')])
        b=build_growth_board(prices(),f,[event()],{},NOW)
        self.assertIsNone(b['rows'][0]['growthRate'])
        self.assertEqual(len(b['rows']),1)

    def test_growth_uses_sales_not_turnaround_999(self):
        p=fundamental_profile(dict(consensus_sales_2026=100,consensus_sales_2027=120,
                                   consensus_op_2026=10,consensus_op_2027=15,
                                   normalized_sales_q1=20,normalized_sales_q2=30,
                                   normalized_op_q1=2,normalized_op_q2=3,op_1y_growth=999))
        self.assertAlmostEqual(p['growthRate'],20)

    def test_sector_requires_multiple_linked_companies(self):
        p=prices(18)
        es=[event(ticker=f'{i:06d}',identity=str(i)) for i in range(1,19)]
        b=build_growth_board(p,pd.DataFrame(),es,{},NOW)
        self.assertEqual(len(b['rows']),10)
        self.assertEqual(len(b['sectors']),5)
        self.assertTrue(all(len(s['stocks'])==3 for s in b['sectors']))
        json.dumps(b,allow_nan=False)

    def test_adjustment_jump_blocks_underreaction(self):
        p=prices()
        p.loc[p.ticker.eq('000001') & p.date.ge('2026-05-01'),'close']=50
        r=PriceResponse(p).evaluate('000001','산업0',event())
        self.assertEqual(r['label'],'판정 불가')

    def test_peak_then_reversal_requires_review(self):
        p=prices()
        ix=p.index[p.ticker.eq('000001') & p.date.eq('2026-06-01')][0]
        p.loc[ix,'close']=130
        r=PriceResponse(p).evaluate('000001','산업0',event())
        self.assertEqual(r['label'],'판정 불가')

    def test_growth_hard_filters_apply_sales_turnover_and_market_restrictions(self):
        p = prices(4)
        p['value'] = 2_000_000_000
        p.loc[p.ticker.eq('000002'), 'value'] = 500_000_000
        p.loc[p.ticker.eq('000004'), 'is_suspended'] = True
        f = fundamentals(4)
        f.loc[f.ticker.eq('000003'), 'consensus_sales_2026'] = 800
        events = [event(ticker=f'{i:06d}', identity=str(i)) for i in range(1, 5)]
        config = {'selection_minimum_average_quarterly_sales': 30_000_000_000,
                  'selection_minimum_average_quarterly_op_margin_pct': 15,
                  'growth_minimum_average_turnover': 1_000_000_000,
                  'growth_candidate_count': 50}
        board = build_growth_board(p, f, events, {}, NOW, config=config)
        self.assertEqual([row['ticker'] for row in board['rows']], ['000001'])
        self.assertEqual(board['dataStatus']['marketRiskExcludedCount'], 1)
        self.assertIn('2026E 분기평균 매출 400억원', board['rows'][0]['financialSummary'])
        self.assertIn('2026E 영업이익률 20.0%', board['rows'][0]['financialSummary'])
        self.assertIn('20일 평균 거래대금 20억원', board['rows'][0]['financialSummary'])

    def test_growth_keeps_all_internal_candidates_and_caps_display_only(self):
        p = prices(60)
        events = [event(ticker=f'{i:06d}', identity=str(i)) for i in range(1, 61)]
        board = build_growth_board(p, pd.DataFrame(), events, {}, NOW,
                                   config={'growth_candidate_count': 50})
        self.assertEqual(board['dataStatus']['preCutCandidateCount'], 60)
        self.assertEqual(board['dataStatus']['candidateCount'], 60)
        self.assertEqual(board['dataStatus']['sourceDisplayCandidateCount'], 50)
        self.assertFalse(board['dataStatus']['preSelectionLimitApplied'])
        self.assertEqual(len(board['_audit']), 60)
        self.assertEqual(len(board['rows']), 10)
        self.assertEqual(set(board['rows'][0]['scoreComponents']), {
            'eventScale', 'salesPersistence', 'profitConversion', 'marginAcceleration',
            'industryIndicator', 'capacitySignal', 'revenueVisibility',
            'evidenceConfidence', 'marketConfirmation', 'financialSafety',
        })
        self.assertEqual(board['rows'][0]['evidenceContents'][0]['source'], 'DART · 2026-04-01')
        self.assertIn('장비공급 계약을 체결했습니다', board['rows'][0]['evidenceContents'][0]['content'])

    def test_current_year_margin_acceleration_is_explicit(self):
        profile = fundamental_profile({
            'value_fundamental_year': 2026,
            'value_fundamental_complete': True,
            'value_fundamental_sales': 400,
            'value_fundamental_op': 40,
            'value_fundamental_opm_pct': 10,
            'value_fundamental_next_sales_growth_pct': 20,
            'value_fundamental_q1_sales': 100,
            'value_fundamental_q2_sales': 100,
            'value_fundamental_q1_op': 5,
            'value_fundamental_q2_op': 15,
            'value_fundamental_average_quarterly_sales': 100,
        })
        self.assertEqual(profile['q1OperatingMarginPct'], 5)
        self.assertEqual(profile['q2OperatingMarginPct'], 15)
        self.assertEqual(profile['operatingMarginChangePp'], 10)
        self.assertEqual(profile['operatingMarginAcceleration'], '개선')
        self.assertGreater(profile['_marginAccelerationScore'], 50)

    def test_latest_q2_q3_margin_pair_drives_acceleration(self):
        profile = fundamental_profile({
            'value_fundamental_year': 2026, 'value_fundamental_complete': True,
            'value_fundamental_opm_pct': 15, 'value_fundamental_op': 60,
            'value_fundamental_previous_period': '2026Q2', 'value_fundamental_latest_period': '2026Q3',
            'value_fundamental_previous_sales': 100, 'value_fundamental_latest_sales': 150,
            'value_fundamental_previous_op': 20, 'value_fundamental_latest_op': 15,
            'value_fundamental_q1_sales': 100, 'value_fundamental_q2_sales': 100,
            'value_fundamental_q1_op': 5, 'value_fundamental_q2_op': 20,
            'value_fundamental_reported_as_of': '2026-09-30',
        })
        self.assertEqual(profile['quarterlyGrowthRate'], 50)
        self.assertEqual(profile['reportedQuarterComparisonBasis'], '2026Q2→2026Q3')
        self.assertEqual(profile['operatingMarginChangePp'], -10)
        self.assertEqual(profile['operatingMarginAcceleration'], '둔화')
        self.assertEqual(profile['q1OperatingMarginPct'], 5)
        self.assertEqual(profile['latestOperatingMarginPct'], 10)
        self.assertEqual(profile['reportedFinancialAsOf'], '2026-09-30')

    def test_industry_indicator_requires_explicit_product_link(self):
        indicator = {
            'eventId': 'trade-1', 'ticker': '@산업0', 'sector': '산업0',
            'product': '반도체', 'kind': '수출통계', 'source': '산업통상부',
            'sourceType': '산업통계', 'status': '유효', 'polarity': 'positive',
            'firstPublished': '2026-08-01', 'publishedAt': '2026-08-01',
            'lastVerified': '2026-09-05T09:00:00+09:00',
            'materiality': 20, 'growthRate': 20, 'period': '2026-08',
            'url': 'https://example.com/trade',
        }
        linked = build_growth_board(
            prices(), pd.DataFrame(), [event()], {}, NOW,
            sector_events=[indicator], sector_links={'trade-1': {'000001'}},
        )
        unlinked = build_growth_board(
            prices(), pd.DataFrame(), [event()], {}, NOW,
            sector_events=[indicator], sector_links={'trade-1': set()},
        )
        self.assertGreater(linked['rows'][0]['scoreComponents']['industryIndicator'], 50)
        self.assertEqual(unlinked['rows'][0]['scoreComponents']['industryIndicator'], 50)
        self.assertIn('2026-08 반도체 +20.0%', linked['rows'][0]['leadingIndicatorSummary'])

    def test_capacity_is_confirmation_and_never_creates_candidate_alone(self):
        capacity = event(
            identity='capacity', kind='생산능력', polarity='positive', status='유효',
            subject='신공장', equityRatio=30, capacityStage='증설 진행',
            activeUntil='2027-12-31',
        )
        alone = build_growth_board(prices(), pd.DataFrame(), [capacity], {}, NOW)
        together = build_growth_board(
            prices(), pd.DataFrame(), [event(), capacity], {}, NOW,
        )
        self.assertEqual(alone['rows'], [])
        self.assertGreater(together['rows'][0]['scoreComponents']['capacitySignal'], 50)
        self.assertEqual(together['rows'][0]['expectationClusterCount'], 1)
        self.assertIn('매출 연결 별도 확인', together['rows'][0]['capacitySignalSummary'])

    def test_flow_and_price_volume_share_one_capped_market_component(self):
        p = prices()
        p['volume'] = 1000
        flows = {
            '000001': {
                'asOfDate': '2026-09-04',
                'foreignNet5': 500000000,
                'institutionNet5': 500000000,
                'foreignNet20': 1500000000,
                'institutionNet20': 1500000000,
            },
        }
        board = build_growth_board(
            p, pd.DataFrame(), [event()], {}, NOW, investor_flows=flows,
        )
        row = board['rows'][0]
        self.assertTrue(row['investorFlow']['available'])
        self.assertGreater(row['scoreComponents']['marketConfirmation'], 50)
        self.assertNotIn('investorFlow', row['scoreComponents'])
        self.assertNotIn('priceVolume', row['scoreComponents'])


if __name__ == '__main__':
    unittest.main()
