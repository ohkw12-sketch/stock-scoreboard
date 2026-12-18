import json
import unittest
from datetime import date, datetime

import pandas as pd

from forecast_integration import integrate_forecasts
from future_fundamentals import attach_future_fundamentals
from growth_sources import consensus_evidence
from rolling_fundamentals import apply_rolling_basis
from forecast_report_engine import KST


UNIT = 100_000_000


def point(period, sales, op, day='2026-12-17'):
    return dict(period=period, sales=sales, op=op, date=day, url='https://example.com/forecast',
                source='검증 원문', verified_at=day+'T18:00:00+09:00')


def base(periods=('2025Q4','2026Q1','2026Q2','2026Q3')):
    row = dict(ticker='000001', normalization_periods=','.join(periods),
               normalization_as_of=str(pd.Period(periods[-1], 'Q').end_time.date()),
               normalized_quarter_count=4)
    for period, sales in zip(periods, (80,100,120,140)):
        q = pd.Period(period, 'Q').quarter
        row[f'normalized_sales_q{q}'] = sales*UNIT
        row[f'normalized_op_q{q}'] = sales*.1*UNIT
    row['forecast_periods'] = json.dumps([point('2026FY',600,120),point('2027FY',800,160)])
    return row


class RollingFundamentalsTests(unittest.TestCase):
    def test_q3_rolls_valuation_and_growth_to_matching_four_quarter_windows(self):
        row = apply_rolling_basis(base(), today=date(2026,12,18))
        self.assertEqual(row['value_fundamental_period'], '2026Q4~2027Q3')
        self.assertEqual(row['value_fundamental_baseline_period'], '2025Q4~2026Q3')
        self.assertAlmostEqual(row['value_fundamental_sales']/UNIT,750)
        self.assertAlmostEqual(row['value_fundamental_op']/UNIT,150)
        self.assertAlmostEqual(row['value_fundamental_next_sales_growth_pct'],(750/440-1)*100)
        self.assertEqual(row['value_fundamental_forecast_mode'],'annual_weighted_estimate')
        self.assertIn('25%',row['value_fundamental_forecast_method'])
        self.assertEqual(len(row['value_fundamental_missing_quarter_forecasts'].split(',')),4)

    def test_four_explicit_quarter_forecasts_take_precedence_without_annual_splitting(self):
        row=base(); points=json.loads(row['forecast_periods'])
        points += [point(p,200,50) for p in ('2026Q4','2027Q1','2027Q2','2027Q3')]
        row['forecast_periods']=json.dumps(points)
        result=apply_rolling_basis(row,today=date(2026,12,18))
        self.assertEqual(result['value_fundamental_sales'],800*UNIT)
        self.assertEqual(result['value_fundamental_op'],200*UNIT)
        self.assertEqual(result['value_fundamental_forecast_mode'],'quarter_consensus')

    def test_partial_quarter_set_is_not_silently_completed_with_invented_quarters(self):
        row=base(); points=json.loads(row['forecast_periods'])+[point('2026Q4',999,99)]
        row['forecast_periods']=json.dumps(points)
        result=apply_rolling_basis(row,today=date(2026,12,18))
        self.assertEqual(result['value_fundamental_sales'],750*UNIT)
        self.assertEqual(result['value_fundamental_forecast_mode'],'annual_weighted_estimate')

    def test_missing_required_year_never_relabels_calendar_year_as_ntm(self):
        row=base(); row.update(forecast_periods=json.dumps([point('2026FY',600,120)]),
                               value_fundamental_complete=True,value_fundamental_sales=600*UNIT)
        result=apply_rolling_basis(row,today=date(2026,12,18))
        self.assertFalse(result['value_fundamental_complete'])
        self.assertIsNone(result['value_fundamental_sales'])
        self.assertIsNone(result['value_fundamental_next_sales_growth_pct'])

    def test_q4_uses_the_next_calendar_year_exactly(self):
        row=base(('2026Q1','2026Q2','2026Q3','2026Q4'))
        row['forecast_periods']=json.dumps([point('2027FY',800,160,'2027-01-20')])
        result=apply_rolling_basis(row,today=date(2027,2,10))
        self.assertEqual(result['value_fundamental_period'],'2027Q1~2027Q4')
        self.assertEqual(result['value_fundamental_sales'],800*UNIT)
        self.assertEqual(result['value_fundamental_forecast_mode'],'annual_consensus')

    def test_q1_moves_all_windows_across_the_year_boundary(self):
        row=base(('2026Q2','2026Q3','2026Q4','2027Q1'))
        row['forecast_periods']=json.dumps([point('2027FY',800,160,'2027-05-10'),
                                          point('2028FY',1000,200,'2027-05-10')])
        result=apply_rolling_basis(row,today=date(2027,5,20))
        self.assertEqual(result['value_fundamental_period'],'2027Q2~2028Q1')
        self.assertEqual(result['value_fundamental_baseline_period'],'2026Q2~2027Q1')
        self.assertEqual(result['value_fundamental_previous_period'],'2026Q4')
        self.assertEqual(result['value_fundamental_latest_period'],'2027Q1')
        self.assertEqual(result['value_fundamental_sales'],850*UNIT)

    def test_future_publication_and_missing_ttm_never_create_growth(self):
        row=base(); row['normalization_periods']='2026Q1,2026Q2,2026Q3'
        result=apply_rolling_basis(row,today=date(2026,12,18))
        self.assertTrue(result['value_fundamental_complete'])
        self.assertIsNone(result['value_fundamental_next_sales_growth_pct'])
        row['forecast_periods']=json.dumps([point('2026FY',600,120),point('2027FY',800,160,'2026-12-19')])
        self.assertFalse(apply_rolling_basis(row,today=date(2026,12,18))['value_fundamental_complete'])

    def test_production_integration_and_evidence_use_the_rolling_growth_not_annual_growth(self):
        raw=base(); raw.pop('forecast_periods')
        rows=[]
        for year,sales,op in ((2026,600,120),(2027,800,160)):
            rows.append(dict(ticker='000001',period=f'{year}FY',scope='annual',status='외부 집계 컨센서스',
                salesMedianKrw100m=sales,operatingProfitMedianKrw100m=op,latestReportDate='2026-12-17',
                lastVerifiedAt='2026-12-18T10:00:00+09:00',estimates=[{'sourceUrl':'https://example.com/forecast'}]))
        frame,status=integrate_forecasts(pd.DataFrame([raw]),rows,[],today=date(2026,12,18))
        frame=attach_future_fundamentals(frame,current_year=2026)
        events=consensus_evidence(frame,status,datetime(2026,12,18,18,tzinfo=KST))
        self.assertEqual(len(events),1)
        self.assertAlmostEqual(events[0]['salesGrowth'],(750/440-1)*100)
        self.assertEqual(events[0]['estimatePeriod'],'2026Q4~2027Q3')
        self.assertEqual(events[0]['growthBaselinePeriod'],'2025Q4~2026Q3')
        self.assertEqual(events[0]['firstPublished'],'2026-12-17')


if __name__=='__main__':
    unittest.main()
