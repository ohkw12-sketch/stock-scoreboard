import unittest
from datetime import date

import pandas as pd

from forecast_integration import integrate_forecasts


def forecast(ticker, year, sales, op, status="유효 컨센서스", day="2026-09-10"):
    return {"ticker": ticker, "period": f"{year}FY", "scope": "annual", "status": status,
            "salesMedianKrw100m": sales, "operatingProfitMedianKrw100m": op,
            "latestReportDate": day, "estimates": [{"reportDate": day,
                "sourceUrl": "https://example.com/report.pdf"}]}


def guidance(ticker, year, sales, op, basis="consolidated", day="2026-02-01"):
    item = lambda value: {"low": value * 1e8, "high": value * 1e8, "mid": value * 1e8}
    return {"ticker": ticker, "period": str(year), "basis": basis, "active": True,
            "fetch_status": "정상", "published_at": day,
            "source_url": "https://dart.fss.or.kr/example", "sales": item(sales),
            "operating_profit": item(op)}


class ForecastIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.base = pd.DataFrame([{"ticker": "123456", "name": "샘플", "op_1y_growth": 3.0,
            "consensus_change_20d": 7.0, "consensus_fetched_at": "2026-09-01T12:00:00+09:00",
            "consensus_as_of_precision": "day", "consensus_source": "KIS"}])

    def test_forecast_pair_builds_next_year_growth(self):
        frame, status = integrate_forecasts(self.base, [forecast("123456", 2026, 100, 10),
            forecast("123456", 2027, 120, 15)], [], today=date(2026, 9, 21), fetched_at="2026-09-21T18:00:00+09:00")
        row = frame.iloc[0]
        self.assertAlmostEqual(row.consensus_sales_1y_growth, 20)
        self.assertAlmostEqual(row.consensus_op_1y_growth, 50)
        self.assertEqual(row.estimate_period, "2027.12E")
        self.assertEqual(row.revision_consensus_change_20d, 7.0)
        self.assertEqual(row.revision_consensus_source, "KIS")
        self.assertEqual(row.forecast_source_2026, "증권사 리포트")
        self.assertEqual(row.forecast_date_2026, "2026-09-10")
        self.assertTrue(bool(row.forecast_consensus_used_2026))
        self.assertEqual(status["integratedTickers"], 1)

    def test_consensus_wins_and_guidance_remains_reference(self):
        rows = [forecast("123456", 2026, 100, 10), forecast("123456", 2027, 120, 15)]
        frame, status = integrate_forecasts(self.base, rows, [guidance("123456", 2026, 110, 11)],
                                             today=date(2026, 9, 21))
        row = frame.iloc[0]
        self.assertEqual(row.consensus_prior_sales, 100)
        self.assertEqual(row.consensus_forward_sales, 120)
        self.assertFalse(bool(row.guidance_used))
        self.assertEqual(status["guidancePreferredTickers"], 0)
        self.assertEqual(status["consensusPreferredTickers"], 1)

    def test_same_day_guidance_replaces_consensus(self):
        rows = [forecast("123456", 2026, 100, 10), forecast("123456", 2027, 120, 15)]
        frame, status = integrate_forecasts(
            self.base, rows, [guidance("123456", 2026, 110, 11, day="2026-09-10")],
            today=date(2026, 9, 21))
        row = frame.iloc[0]
        self.assertEqual(row.consensus_prior_sales, 110)
        self.assertEqual(row.consensus_forward_sales, 120)
        self.assertTrue(bool(row.guidance_used))
        self.assertTrue(bool(row.forecast_guidance_used_2026))
        self.assertEqual(status["guidancePreferredTickers"], 1)
        self.assertEqual(status["consensusPreferredTickers"], 1)

    def test_newer_consensus_keeps_guidance_for_missing_metric(self):
        rows = [forecast("123456", 2026, None, 10), forecast("123456", 2027, 120, 15)]
        frame, status = integrate_forecasts(
            self.base, rows, [guidance("123456", 2026, 110, 11)],
            today=date(2026, 9, 21))
        row = frame.iloc[0]
        self.assertEqual(row.consensus_prior_sales, 110)
        self.assertEqual(row.consensus_prior_op, 10)
        self.assertTrue(bool(row.guidance_used))
        self.assertEqual(status["guidancePreferredTickers"], 1)
        self.assertEqual(status["consensusPreferredTickers"], 1)

    def test_older_available_consensus_is_used_without_weighting(self):
        rows = [forecast("123456", 2026, 100, 10, day="2026-02-01"),
                forecast("123456", 2027, 120, 15, day="2026-02-01")]
        frame, status = integrate_forecasts(self.base, rows, [], today=date(2026, 9, 21))
        row = frame.iloc[0]
        self.assertEqual(row.consensus_prior_sales, 100)
        self.assertEqual(row.consensus_confidence_factor, 1.0)
        self.assertEqual(status["integratedTickers"], 1)

    def test_cached_point_keeps_original_verification_time(self):
        rows = [forecast('123456', year, 100, 10, day='2026-12-03') for year in (2026, 2027)]
        for row in rows:
            row['lastVerifiedAt'] = '2026-12-04T16:00:00+09:00'
        frame, status = integrate_forecasts(self.base, rows, [], today=date(2026, 12, 18),
                                           fetched_at='2026-12-18T18:00:00+09:00')
        self.assertEqual(frame.iloc[0].consensus_as_of, '2026-12-03')
        self.assertEqual(frame.iloc[0].consensus_fetched_at, '2026-12-04T16:00:00+09:00')
        self.assertEqual(status['verifiedAtByTicker']['123456'], '2026-12-04T16:00:00+09:00')

    def test_year_rollover_uses_current_and_next_year_columns(self):
        rows = [forecast('123456', 2027, 100, 10, day='2027-01-02'),
                forecast('123456', 2028, 120, 15, day='2027-01-02')]
        frame, _ = integrate_forecasts(self.base, rows, [], today=date(2027, 1, 3))
        self.assertEqual(frame.iloc[0].consensus_sales_2028, 120)
        self.assertEqual(frame.iloc[0].forecast_date_2028, '2027-01-02')

    def test_older_fallback_cannot_replace_newer_primary_provider_value(self):
        base = self.base.copy()
        base['consensus_as_of'] = '2026-12-17'
        base['consensus_fetched_at'] = '2026-12-18T18:00:00+09:00'
        for year in (2026, 2027):
            base[f'consensus_sales_{year}'] = 200
            base[f'consensus_op_{year}'] = 20
        rows = [forecast('123456', year, 100, 10, day='2026-12-03') for year in (2026, 2027)]
        frame, _ = integrate_forecasts(base, rows, [], today=date(2026, 12, 18))
        self.assertEqual(frame.iloc[0].consensus_prior_sales, 200)
        self.assertEqual(frame.iloc[0].forecast_date_2026, '2026-12-17')

    def test_latest_consensus_row_is_selected_without_weighting(self):
        rows = [forecast("123456", 2026, 80, 8, day="2026-02-01"),
                forecast("123456", 2026, 100, 10, day="2026-08-01"),
                forecast("123456", 2027, 120, 15, day="2026-08-01")]
        frame, status = integrate_forecasts(self.base, rows, [], today=date(2026, 9, 21))
        self.assertEqual(frame.iloc[0].consensus_prior_sales, 100)
        self.assertEqual(frame.iloc[0].consensus_confidence_factor, 1.0)

    def test_newer_guidance_replaces_consensus(self):
        rows = [forecast("123456", 2026, 100, 10, day="2026-05-01"),
                forecast("123456", 2027, 120, 15, day="2026-05-01")]
        frame, status = integrate_forecasts(
            self.base, rows, [guidance("123456", 2026, 115, 12, day="2026-08-01")],
            today=date(2026, 9, 21))
        row = frame.iloc[0]
        self.assertEqual(row.consensus_prior_sales, 115)
        self.assertEqual(row.consensus_prior_op, 12)
        self.assertTrue(bool(row.guidance_used))
        self.assertEqual(status["guidancePreferredTickers"], 1)

    def test_latest_guidance_row_is_selected(self):
        rows = [forecast("123456", 2026, 100, 10, day="2026-05-01"),
                forecast("123456", 2027, 120, 15, day="2026-05-01")]
        guidance_rows = [guidance("123456", 2026, 108, 11, day="2026-06-01"),
                         guidance("123456", 2026, 118, 13, day="2026-08-01")]
        frame, _ = integrate_forecasts(self.base, rows, guidance_rows, today=date(2026, 9, 21))
        self.assertEqual(frame.iloc[0].consensus_prior_sales, 118)
        self.assertEqual(frame.iloc[0].consensus_prior_op, 13)

    def test_separate_guidance_and_disagreement_do_not_drive_growth(self):
        rows = [forecast("123456", 2026, 100, 10),
                forecast("123456", 2027, 120, 15, status="불일치 검토")]
        frame, status = integrate_forecasts(self.base, rows, [guidance("123456", 2026, 110, 11, "separate")],
                                             today=date(2026, 9, 21))
        self.assertTrue(pd.isna(frame.iloc[0].get("consensus_sales_1y_growth")))
        self.assertEqual(status["rejectedDisagreementPoints"], 1)

    def test_loss_to_profit_is_explicit_without_fake_growth_rate(self):
        frame, _ = integrate_forecasts(self.base, [forecast("123456", 2026, 100, -5),
            forecast("123456", 2027, 130, 7)], [], today=date(2026, 9, 21))
        row = frame.iloc[0]
        self.assertTrue(bool(row.consensus_op_turnaround))
        self.assertTrue(pd.isna(row.consensus_op_1y_growth))


if __name__ == "__main__":
    unittest.main()
