"""Offline checks for economical collection and untruncated candidate exports."""
import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from rotation_screener import (
    MarketDataLoader, audit_market_data, completed_session_info, load_config,
    normalize_prices, generate_sample_market, generate_sample_fundamentals,
    attach_market_snapshot, run_engine, build_entry_board, build_value_board, write_outputs,
    merge_fundamental_sources,
)


class MarketRefreshTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = load_config(None, "sample")
        self.config["value_minimum_average_quarterly_sales"] = 1
        self.config["value_minimum_average_quarterly_op_margin_pct"] = -100
        self.config["selection_minimum_average_quarterly_sales"] = 1
        self.config["selection_minimum_average_quarterly_op_margin_pct"] = -100
        self.config["cache_dir"] = Path(self.temp.name) / "cache"
        self.config["output_dir"] = Path(self.temp.name) / "out"
        self.config["base_data_file"] = Path(self.temp.name) / "no-board.json"
        self.loader = MarketDataLoader(self.config)

    def test_incremental_history_is_not_refetched(self):
        history = generate_sample_market()
        self.loader._history = history
        self.assertEqual(self.loader._fetch_start(date(2026, 8, 31)), date(2026, 8, 22))
        self.assertEqual(self.loader.refresh_plan["mode"], "incremental-with-overlap")
        self.config["force_full_prices"] = True
        repair_start = self.loader._fetch_start(date(2026, 8, 31))
        self.assertLessEqual(repair_start, history["date"].min().date())
        self.assertEqual(self.loader.refresh_plan["mode"], "targeted-full-history")

    def test_exact_requested_universe_detects_never_collected_stock(self):
        prices = generate_sample_market()
        self.config["_requested_universe"] = (
            prices[["ticker", "name", "market", "sector"]].drop_duplicates("ticker").to_dict("records")
            + [{"ticker": "999999", "name": "누락신규상장", "market": "KOSDAQ", "sector": "기타"}]
        )
        report = audit_market_data(prices, self.config, "fixture")
        self.assertEqual(report["requestedMissingTickers"], ["999999"])
        self.assertEqual(report["missingStocks"][-1]["name"], "누락신규상장")
        self.assertIsNone(report["missingStocks"][-1]["lastPriceDate"])

    def test_legacy_values_do_not_claim_verified_adjustment_or_turnover(self):
        frame = normalize_prices(generate_sample_market())
        self.assertEqual(set(frame.price_basis), {"unknown"})
        self.assertEqual(set(frame.adjusted_basis), {"unknown"})
        self.assertEqual(set(frame.value_basis), {"unknown"})

    def test_correction_overlap_detects_adjusted_history_scale_change(self):
        history = generate_sample_market()
        history["adjusted_close"] = history["close"].astype(float)
        self.loader._history = history
        fresh = history[history["date"].eq(history["date"].max())].copy()
        ticker = fresh.iloc[0].ticker
        fresh.loc[fresh["ticker"].eq(ticker), "adjusted_close"] *= .5
        self.assertEqual(self.loader._correction_tickers(fresh), {ticker})

    def test_primary_correction_wins_and_missing_history_is_preserved(self):
        history = generate_sample_market()
        fresh = history.tail(1).copy()
        fresh["close"] *= 1.01
        merged = self.loader._merge_recovery(fresh, [history])
        self.assertEqual(len(merged), len(history))
        matching = merged[(merged.ticker == fresh.iloc[0].ticker) & (merged.date == fresh.iloc[0].date)]
        self.assertEqual(matching.iloc[0].close, fresh.iloc[0].close)

    def test_partial_collection_cannot_replace_good_cache(self):
        prices = generate_sample_market()
        self.loader._save_cache(prices)
        previous = self.loader.cache_file.read_bytes()
        broken = prices.copy()
        broken["sector"] = "미분류"
        self.loader._save_cache(broken)
        self.assertEqual(previous, self.loader.cache_file.read_bytes())

    def test_blank_listing_descriptions_keep_dated_matching_identity_only(self):
        previous = pd.DataFrame([
            {"Code": "000001", "Name": "검증기업", "Market": "KOSPI", "Industry": "기계 제조업",
             "Products": "산업기계", "DescriptionAsOf": "2026-12-08T12:36:51+09:00"},
            {"Code": "000002", "Name": "이전기업", "Market": "KOSDAQ", "Industry": "화학 제조업",
             "Products": "화학제품", "DescriptionAsOf": "2026-12-08T12:36:51+09:00"},
        ])
        previous.to_csv(self.loader.listing_cache_file, index=False)
        current = pd.DataFrame([
            {"Code": "000001", "Name": "검증기업", "Market": "KOSPI", "Industry": None, "Products": ""},
            {"Code": "000002", "Name": "다른기업", "Market": "KOSDAQ", "Industry": None, "Products": ""},
            {"Code": "000003", "Name": "신규기업", "Market": "KOSPI", "Industry": "전자 제조업", "Products": "센서"},
        ])
        merged = self.loader._retain_listing_descriptions(current)
        self.assertEqual(merged.loc[0, "Industry"], "기계 제조업")
        self.assertEqual(merged.loc[0, "Products"], "산업기계")
        self.assertEqual(merged.loc[0, "DescriptionAsOf"], "2026-12-08T12:36:51+09:00")
        self.assertTrue(pd.isna(merged.loc[1, "Industry"]))
        self.assertEqual(merged.loc[2, "Industry"], "전자 제조업")
        self.loader._record_listing_description_status(merged)
        status = self.loader.refresh_plan["listingDescriptions"]
        self.assertEqual(status["retainedCount"], 1)
        self.assertEqual(status["retainedAsOfDates"], ["2026-12-08T12:36:51+09:00"])

    def test_calendar_failure_is_explicit(self):
        with patch.dict(sys.modules, {"exchange_calendars": None}):
            result = completed_session_info(datetime.fromisoformat("2026-09-07T12:00:00+09:00"))
        self.assertEqual(result["calendarStatus"], "unknown")
        self.assertEqual(result["expectedCompletedSession"], "2026-09-04")
        with patch.dict(sys.modules, {"exchange_calendars": None}):
            after_close = completed_session_info(datetime.fromisoformat("2026-09-07T15:40:00+09:00"))
        self.assertEqual(after_close["expectedCompletedSession"], "2026-09-07")

    def test_one_missing_ticker_uses_targeted_fallback_and_keeps_history(self):
        prices = generate_sample_market()
        latest_date = prices["date"].max()
        latest = prices[prices["date"].eq(latest_date)].copy()
        historical = prices[prices["date"].lt(latest_date)].copy()
        missing = latest.iloc[-1].ticker
        universe = latest[["ticker", "name", "market", "sector"]]
        self.config.update(mode="live", primary_source="pykrx", fallback_sources=["yfinance"])

        def primary():
            self.loader._record_universe(universe, "fixture")
            return latest[~latest["ticker"].eq(missing)]

        def fallback():
            self.assertEqual(self.loader._requested_tickers, {missing})
            return latest[latest["ticker"].eq(missing)]

        info = {"expectedCompletedSession": "2026-08-27", "calendarStatus": "unknown", "calendarSource": "fixture"}
        with patch.object(self.loader, "_cache", return_value=historical), \
                patch.object(self.loader, "_pykrx", side_effect=primary), \
                patch.object(self.loader, "_yfinance", side_effect=fallback), \
                patch("rotation_screener.completed_session_info", return_value=info):
            merged, source = self.loader.load()
        self.assertEqual(len(merged), len(prices))
        self.assertEqual(self.loader.report["requestedMissingTickers"], [])
        self.assertIn("yfinance", source)

    def test_invalid_latest_ohlc_is_reported(self):
        prices = generate_sample_market()
        prices.loc[prices.index[-1], "high"] = 1
        report = audit_market_data(prices, self.config, "fixture")
        self.assertEqual(report["qualityStatus"], "부분실패")
        self.assertEqual(len(report["invalidPriceTickers"]), 1)

    def test_kis_zero_volume_recovery_is_classified_as_no_trade(self):
        target = pd.Timestamp("2026-09-11")
        frame = pd.DataFrame(columns=[
            "date", "ticker", "name", "market", "sector",
            "open", "high", "low", "close", "volume", "value",
        ])
        listing = pd.DataFrame([{
            "ticker": "000325", "name": "노루홀딩스우", "market": "KOSPI", "sector": "지주회사",
        }])

        class Client:
            def __init__(self):
                self.calls = 0

            def authenticate(self):
                return None

            def fetch_daily_prices(self, *_args, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"rt_cd": "1", "msg1": "일시적 제한", "output2": []}
                return {"rt_cd": "0", "output2": [{
                    "stck_bsop_date": "20260911", "stck_clpr": "27600",
                    "stck_oprc": "27800", "stck_hgpr": "27800", "stck_lwpr": "27800",
                    "acml_vol": "0", "acml_tr_pbmn": "0",
                }]}

        info = {"expectedCompletedSession": "2026-09-11"}
        client = Client()
        self.config["kis_price_retry_pause_seconds"] = 0
        with patch("rotation_screener.KisConsensusClient.from_environment", return_value=client), \
                patch("rotation_screener.completed_session_info", return_value=info):
            repaired = self.loader._repair_close_with_kis(frame, listing)
        row = repaired.loc[(repaired["ticker"].eq("000325")) & repaired["date"].eq(target)].iloc[0]
        self.assertEqual(row["close"], 27600)
        self.assertEqual(row[["open", "high", "low", "volume", "value"]].tolist(), [0, 0, 0, 0, 0])
        self.config["_requested_universe"] = listing.to_dict("records")
        report = audit_market_data(repaired, self.config, "fixture")
        self.assertEqual(report["qualityStatus"], "정상")
        self.assertEqual(report["suspendedTickerCount"], 1)
        self.assertEqual(client.calls, 2)

    def test_kis_recovery_replaces_invalid_latest_ohlc(self):
        target = pd.Timestamp("2026-09-11")
        frame = pd.DataFrame([{
            "date": target, "ticker": "000001", "name": "검증종목",
            "market": "KOSPI", "sector": "검증", "open": 1000,
            "high": 900, "low": 800, "close": 1100, "volume": 10, "value": 11000,
        }])
        listing = pd.DataFrame([{
            "ticker": "000001", "name": "검증종목", "market": "KOSPI", "sector": "검증",
        }])

        class Client:
            def authenticate(self):
                return None

            def fetch_daily_prices(self, *_args, **_kwargs):
                return {"rt_cd": "0", "output2": [{
                    "stck_bsop_date": "20260911", "stck_clpr": "1100",
                    "stck_oprc": "1000", "stck_hgpr": "1200", "stck_lwpr": "900",
                    "acml_vol": "10", "acml_tr_pbmn": "11000",
                }]}

        info = {"expectedCompletedSession": "2026-09-11"}
        with patch("rotation_screener.KisConsensusClient.from_environment", return_value=Client()), \
                patch("rotation_screener.completed_session_info", return_value=info):
            repaired = self.loader._repair_close_with_kis(frame, listing)
        rows = repaired.loc[repaired["ticker"].eq("000001") & repaired["date"].eq(target)]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.iloc[0][["open", "high", "low", "close"]].tolist(), [1000, 1200, 900, 1100])
        self.config["_requested_universe"] = listing.to_dict("records")
        report = audit_market_data(repaired, self.config, "fixture")
        self.assertEqual(report["qualityStatus"], "정상")
        self.assertEqual(report["invalidPriceTickers"], [])

    def test_kis_full_history_recovery_keeps_raw_and_adjusted_prices_separate(self):
        ticker = "0158S0"
        dates = pd.to_datetime(["2026-10-20", "2026-10-21"])
        self.loader._history = pd.DataFrame([
            {"date": day, "ticker": ticker, "name": "엘리스", "market": "KOSDAQ",
             "sector": "소프트웨어", "open": 1000, "high": 1100, "low": 900,
             "close": 1000, "adjusted_close": 500, "volume": 10, "value": 10000}
            for day in dates
        ])
        listing = pd.DataFrame([{
            "ticker": ticker, "name": "엘리스", "market": "KOSDAQ", "sector": "소프트웨어",
        }])

        class Client:
            def authenticate(self):
                return None

            def fetch_daily_prices(self, _ticker, _start, _end, adjusted=True):
                closes = ["500", "550"] if adjusted else ["1000", "1100"]
                return {"rt_cd": "0", "output2": [
                    {"stck_bsop_date": day.strftime("%Y%m%d"), "stck_clpr": close,
                     "stck_oprc": close, "stck_hgpr": close, "stck_lwpr": close,
                     "acml_vol": "10", "acml_tr_pbmn": str(int(close) * 10)}
                    for day, close in zip(dates, closes)
                ]}

        info = {"expectedCompletedSession": "2026-10-21"}
        with patch("rotation_screener.KisConsensusClient.from_environment", return_value=Client()), \
                patch("rotation_screener.completed_session_info", return_value=info), \
                patch("rotation_screener.time.sleep"):
            repaired, recovered = self.loader._repair_history_with_kis(
                pd.DataFrame(), listing, {ticker}
            )
        self.assertEqual(recovered, {ticker})
        self.assertEqual(repaired["close"].tolist(), [1000, 1100])
        self.assertEqual(repaired["adjusted_close"].tolist(), [500, 550])
        self.assertEqual(set(repaired["adjusted_basis"]), {"KIS adjusted"})

    def test_kis_full_history_recovery_pages_beyond_endpoint_limit(self):
        ticker = "000300"
        old_dates = pd.to_datetime(["2026-01-02", "2026-06-01"])
        self.loader._history = pd.DataFrame([
            {"date": day, "ticker": ticker, "name": "DH오토웨어", "market": "KOSPI",
             "sector": "자동차부품", "open": 1000, "high": 1100, "low": 900,
             "close": 1000, "adjusted_close": 500, "volume": 10, "value": 10000}
            for day in old_dates
        ])
        listing = pd.DataFrame([{
            "ticker": ticker, "name": "DH오토웨어", "market": "KOSPI", "sector": "자동차부품",
        }])

        class Client:
            def __init__(self):
                self.calls = []

            def authenticate(self):
                return None

            def fetch_daily_prices(self, _ticker, _start, end, adjusted=True):
                self.calls.append((end, adjusted))
                recent = pd.Timestamp(end) >= pd.Timestamp("2026-06-01")
                day = old_dates[1] if recent else old_dates[0]
                close = "550" if adjusted and recent else "500" if adjusted else "1100" if recent else "1000"
                return {"rt_cd": "0", "output2": [{
                    "stck_bsop_date": day.strftime("%Y%m%d"), "stck_clpr": close,
                    "stck_oprc": close, "stck_hgpr": close, "stck_lwpr": close,
                    "acml_vol": "10", "acml_tr_pbmn": str(int(close) * 10),
                }]}

        info = {"expectedCompletedSession": "2026-06-01"}
        client = Client()
        with patch("rotation_screener.KisConsensusClient.from_environment", return_value=client), \
                patch("rotation_screener.completed_session_info", return_value=info), \
                patch("rotation_screener.time.sleep"):
            repaired, recovered = self.loader._repair_history_with_kis(
                pd.DataFrame(), listing, {ticker}
            )
        self.assertEqual(recovered, {ticker})
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(repaired["date"].tolist(), old_dates.tolist())
        self.assertEqual(repaired["close"].tolist(), [1000, 1100])
        self.assertEqual(repaired["adjusted_close"].tolist(), [500, 550])

    def test_q3_cumulative_without_forecast_cannot_become_seasonal_estimate(self):
        prices, _ = attach_market_snapshot(generate_sample_market(), self.config)
        fundamentals = generate_sample_fundamentals(prices)
        fundamentals['report_code'] = '11014'
        fundamentals['quarter_value_verified'] = False
        for column in [
            *(f'normalized_sales_q{quarter}' for quarter in (3, 4, 1, 2)),
            *(f'normalized_op_q{quarter}' for quarter in (3, 4, 1, 2)),
        ]:
            fundamentals[column] = None
        fundamentals['normalized_quarter_count'] = 0
        for column in ('consensus_sales_2026', 'consensus_op_2026',
                       'consensus_sales_2027', 'consensus_op_2027'):
            fundamentals[column] = None
        result = build_value_board(fundamentals, self.config, {'status': '정상'}, prices)
        self.assertEqual(result['rows'], [])
        self.assertTrue(all(not r['eligible'] for r in result['_eligibility']))

    def test_provider_consensus_date_precision_is_preserved(self):
        prices = generate_sample_market()
        dart = generate_sample_fundamentals(prices)
        consensus = dart.copy()
        consensus['as_of_precision'] = 'month'
        consensus['provider_date_raw'] = '2026.08'
        merged, _ = merge_fundamental_sources(dart, consensus, {'status': '정상'}, {'status': '정상'})
        self.assertEqual(set(merged['consensus_as_of_precision']), {'month'})
        self.assertEqual(set(merged['consensus_provider_date_raw']), {'2026.08'})

    def test_full_candidates_exist_before_display_caps_and_stay_private(self):
        prices, _ = attach_market_snapshot(generate_sample_market(), self.config)
        fundamentals = generate_sample_fundamentals(prices)
        self.config.update(top_stock_count=2, top_entry_count=2, top_value_count=2)
        p11 = run_engine(prices, self.config, "fixture", fundamentals)
        p1 = build_entry_board(prices, p11["_allSectors"], fundamentals, self.config)
        p2 = build_value_board(fundamentals, self.config, {"status": "정상"}, prices)
        for section in (p1, p2):
            self.assertLessEqual(len(section["rows"]), 2)
            self.assertGreater(len(section["_allRows"]), 2)
            self.assertEqual(len(section["_eligibility"]), prices.ticker.nunique())
            self.assertTrue(all("score" in row for row in section["_eligibility"]))
        self.assertEqual(p11["projectType"], "rotation-sector-trend")
        self.assertEqual(p11["rows"], [])
        self.assertEqual(p11["_allRows"], [])
        self.assertEqual(p11["_eligibility"], [])
        _, board_path, _ = write_outputs(p1, p11, p2, {"latestPriceDate": "2026-08-27"}, self.config)
        board = json.loads(board_path.read_text(encoding="utf-8"))
        self.assertNotIn("_allRows", board["p1"])
        self.assertNotIn("_allRows", board["p2"])
        self.assertNotIn("_allRows", board["p11"])
        exported = json.loads((self.config["output_dir"] / "full_candidates.json").read_text(encoding="utf-8"))
        self.assertGreater(len(exported["sections"]["p1"]["rows"]), 2)
        self.assertGreater(len(exported["sections"]["p2"]["rows"]), 2)


if __name__ == "__main__":
    unittest.main()
