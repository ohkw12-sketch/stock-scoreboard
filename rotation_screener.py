"""KOSPI+KOSDAQ whole-market scoreboard engine.

The program never writes to data.json or deploys. It emits test data with
a sector-only medium-term rotation board (p11) and internal value sources.
The legacy entry builder remains for historical tests; refresh_all retires public p1.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import json
import math
import random
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
import pandas as pd

from dart_fundamentals import collect_dart_fundamentals
from kis_consensus import KisConsensusClient, collect_kis_consensus
from rotation_rules import build_rotation, evidence_from_sources, improving_financial_watch, select_watch_candidates
from reported_financials import add_four_quarter_metrics
from future_fundamentals import attach_future_fundamentals
from sector_exclusions import (
    attach_listing_metadata,
    finance_holding_masks,
    public_sector_exclusion_mask,
)


ROOT = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
REQUIRED_PRICE_COLUMNS = {
    "date", "ticker", "name", "market", "sector", "open", "high", "low",
    "close", "volume", "value"
}


DEFAULTS = {
    "mode": "live",
    "lookback_business_days": 80,
    "rotation_scan_min_days": 20,
    "rotation_scan_max_days": 40,
    "minimum_sector_members": 3,
    "top_sector_count": 15,
    "top_stock_count": 20,
    "top_entry_count": 20,
    "minimum_daily_turnover": 1_000_000_000,
    "rotation_weights": {
        "rs1": 0.06,
        "rs3": 0.10,
        "rs5": 0.18,
        "turnover_change": 0.30,
        "breadth": 0.20,
        "leader_strength": 0.16,
    },
    "rotation_trend_weights": {"score5": 0.50, "score10": 0.30, "score20": 0.20},
    "rotation_trend_min_score": 58.0,
    "rotation_public_min_score": 55.0,
    "rotation_persistence_top_rank": 20,
    "top_value_count": 15,
    "minimum_value_sector_peers": 2,
    "value_minimum_average_quarterly_sales": 50_000_000_000,
    "value_minimum_average_quarterly_op_margin_pct": 15.0,
    "absolute_value_min_score": 60.0,
    "absolute_value_max_pop": 15.0,
    "selection_minimum_average_quarterly_sales": 50_000_000_000,
    "selection_minimum_average_quarterly_op_margin_pct": 15.0,
    "growth_minimum_average_quarterly_sales": 50_000_000_000,
    "growth_minimum_average_quarterly_op_margin_pct": 0.0,
    "growth_minimum_average_turnover": 1_000_000_000,
    "growth_candidate_count": 50,
    "growth_excluded_tickers": [],
    "market_snapshot_cache_max_days": 7,
    "cache_dir": "cache",
    "output_dir": "test_output",
    "base_data_file": "data.json",
    "primary_source": "pykrx",
    "fallback_sources": ["yfinance", "cache"],
    "cache_max_age_hours": 30,
    "request_retries": 3,
    "request_pause_seconds": 0.35,
    "yfinance_chunk_size": 80,
    "default_cycle_days": 25,
    "sector_overrides_file": "sector_overrides.example.csv",
    "fundamentals_file": "consensus_cache.csv",
    "fundamentals_provider": "auto",
    "consensus_provider": "file",
    "dart_cache_max_age_hours": 24,
    "dart_workers": 2,
    "dart_pause_seconds": 0.20,
    "dart_retry_batch_size": 300,
    "minimum_dart_fundamental_coverage_ratio": 0.65,
    "kis_consensus_batch_size": 250,
    "kis_consensus_priority_count": 120,
    "kis_price_pause_seconds": 0.12,
    "kis_price_retry_attempts": 5,
    "kis_price_retry_pause_seconds": 0.8,
    "kis_consensus_pause_seconds": 0.12,
    "maximum_unclassified_ratio": 0.08,
    "minimum_latest_coverage_ratio": 0.98,
    "price_correction_overlap_days": 5,
    "universe_cache_max_age_hours": 24,
}


def log(message: str) -> None:
    print(f"[{datetime.now(KST):%H:%M:%S}] {message}", flush=True)


def load_config(path: Path | None, mode_override: str | None) -> dict:
    config = dict(DEFAULTS)
    if path:
        with path.open("r", encoding="utf-8") as handle:
            config.update(json.load(handle))
    if mode_override:
        config["mode"] = mode_override
    for key in ("cache_dir", "output_dir", "base_data_file", "sector_overrides_file", "fundamentals_file"):
        candidate = Path(config[key])
        config[key] = candidate if candidate.is_absolute() else ROOT / candidate
    if not 20 <= int(config["rotation_scan_min_days"]) <= int(config["rotation_scan_max_days"]) <= 40:
        raise ValueError("rotation scan range must satisfy 20 <= min <= max <= 40")
    required_weights = {"rs1", "rs3", "rs5", "turnover_change", "breadth", "leader_strength"}
    weights = config.get("rotation_weights", {})
    if set(weights) != required_weights or abs(sum(float(value) for value in weights.values()) - 1.0) > 1e-9:
        raise ValueError("rotation weights must contain all six factors and sum to 1")
    trend_weights = config.get("rotation_trend_weights", {})
    if set(trend_weights) != {"score5", "score10", "score20"} or abs(
        sum(float(value) for value in trend_weights.values()) - 1.0
    ) > 1e-9:
        raise ValueError("rotation trend weights must contain score5/score10/score20 and sum to 1")
    if int(config["minimum_daily_turnover"]) <= 0:
        raise ValueError("minimum daily turnover must be positive")
    for key in ("value_minimum_average_quarterly_sales", "selection_minimum_average_quarterly_sales"):
        if int(config[key]) <= 0:
            raise ValueError(f"{key} must be positive")
    for key in ("value_minimum_average_quarterly_op_margin_pct", "selection_minimum_average_quarterly_op_margin_pct"):
        if not np.isfinite(float(config[key])):
            raise ValueError(f"{key} must be finite")
    if not 0 <= float(config["absolute_value_min_score"]) <= 100:
        raise ValueError("absolute value minimum score must be between 0 and 100")
    if float(config["absolute_value_max_pop"]) <= 0:
        raise ValueError("absolute value maximum P/OP must be positive")
    if int(config["growth_minimum_average_quarterly_sales"]) <= 0:
        raise ValueError("growth minimum average quarterly sales must be positive")
    if not np.isfinite(float(config["growth_minimum_average_quarterly_op_margin_pct"])):
        raise ValueError("growth minimum average quarterly operating margin must be finite")
    if int(config["growth_minimum_average_turnover"]) <= 0:
        raise ValueError("growth minimum average turnover must be positive")
    if int(config["growth_candidate_count"]) <= 0:
        raise ValueError("growth candidate count must be positive")
    return config


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def retry(call: Callable, attempts: int, pause: float, label: str):
    error: Exception | None = None
    for number in range(1, attempts + 1):
        try:
            return call()
        except Exception as exc:  # external libraries expose heterogeneous errors
            error = exc
            log(f"{label} failed ({number}/{attempts}): {exc}")
            if number < attempts:
                time.sleep(pause * number)
    raise RuntimeError(f"{label} failed after {attempts} attempts") from error


def normalize_prices(frame: pd.DataFrame) -> pd.DataFrame:
    renamed = frame.rename(columns={
        "Date": "date", "Open": "open", "High": "high", "Low": "low",
        "Close": "close", "Volume": "volume", "Value": "value",
        "Code": "ticker", "Name": "name", "Market": "market", "Sector": "sector",
    }).copy()
    missing = REQUIRED_PRICE_COLUMNS - set(renamed.columns)
    if missing:
        raise ValueError(f"price data missing columns: {sorted(missing)}")
    renamed["date"] = pd.to_datetime(renamed["date"]).dt.normalize()
    ticker_text = renamed["ticker"].astype(str).str.strip()
    # New KRX common shares and preferred shares can contain letters.
    valid = ticker_text.str.fullmatch(r"\d{1,6}|[0-9A-Z]{6}")
    renamed["ticker"] = ticker_text.where(valid).str.zfill(6)
    for column in ("open", "high", "low", "close", "volume", "value", "market_cap", "shares"):
        if column not in renamed:
            continue
        renamed[column] = pd.to_numeric(renamed[column], errors="coerce")
    renamed["sector"] = renamed["sector"].fillna("미분류").replace("", "미분류")
    renamed = renamed.dropna(subset=["date", "ticker", "close"])
    renamed = renamed[renamed["close"] > 0]
    # Unknown legacy fields remain unknown; do not relabel cached data as live.
    for column in ("price_source", "price_basis", "adjusted_basis", "value_basis", "fetched_at"):
        if column not in renamed:
            renamed[column] = "unknown"
        renamed[column] = renamed[column].fillna("unknown")
    if "adjusted_close" not in renamed:
        renamed["adjusted_close"] = pd.to_numeric(renamed.get("Adj Close", np.nan), errors="coerce")
    else:
        renamed["adjusted_close"] = pd.to_numeric(renamed["adjusted_close"], errors="coerce")
    return renamed.sort_values(["ticker", "date"]).reset_index(drop=True)


def attach_market_snapshot(prices: pd.DataFrame, config: dict) -> tuple[pd.DataFrame, dict]:
    """Attach listed shares and price-date-aligned market cap without changing OHLC data.

    FinanceDataReader's KRX listing is used only for the latest listed-share count.
    Market cap is recomputed with the engine's verified closing price so the price and
    valuation dates cannot silently diverge.
    """
    latest_date = pd.Timestamp(prices["date"].max()).normalize()
    latest = prices.sort_values("date").groupby("ticker").tail(1)[["ticker", "close"]].copy()
    if config.get("mode") == "sample":
        latest["shares"] = latest["ticker"].astype(int).mod(90_000_000).add(10_000_000)
        latest["market_cap"] = latest["close"] * latest["shares"]
        source = "deterministic-sample"
    else:
        cache_path = Path(config["cache_dir"]) / "krx_market_snapshot.csv"
        snapshot = pd.DataFrame()
        errors = []
        try:
            import FinanceDataReader as fdr
            raw = fdr.StockListing("KRX")
            snapshot = raw.rename(columns={"Code": "ticker", "Stocks": "shares"})[["ticker", "shares"]].copy()
            snapshot["ticker"] = snapshot["ticker"].astype(str).str.zfill(6)
            snapshot["shares"] = pd.to_numeric(snapshot["shares"], errors="coerce")
            snapshot["fetched_at"] = datetime.now(KST).isoformat(timespec="seconds")
            snapshot.to_csv(cache_path, index=False, encoding="utf-8-sig")
            source = "KRX listing via FinanceDataReader"
        except Exception as exc:
            errors.append(f"live snapshot: {type(exc).__name__}")
            if cache_path.exists():
                snapshot = pd.read_csv(cache_path, dtype={"ticker": str})
                fetched = pd.to_datetime(snapshot.get("fetched_at"), errors="coerce", utc=True).max()
                if pd.notna(fetched):
                    fetched_local = fetched.tz_convert(KST).tz_localize(None).normalize()
                    now_local = pd.Timestamp.now(tz=KST).tz_localize(None).normalize()
                    age = (now_local - fetched_local).days
                else:
                    age = 999
                if age > int(config.get("market_snapshot_cache_max_days", 7)):
                    snapshot = pd.DataFrame()
                    errors.append(f"share cache age {age} days")
                source = "verified share-count cache"
            else:
                source = None
        if snapshot.empty:
            return prices.copy(), {
                "status": "자료없음", "source": source, "asOfDate": latest_date.strftime("%Y-%m-%d"),
                "coverageRatio": 0.0, "problem": "; ".join(errors) or "상장주식 수 자료 없음",
            }
        snapshot = snapshot[["ticker", "shares"]].drop_duplicates("ticker", keep="last")
        latest = latest.merge(snapshot, on="ticker", how="left")
        latest["market_cap"] = latest["close"] * latest["shares"]
    values = latest[["ticker", "shares", "market_cap"]].drop_duplicates("ticker")
    enriched = prices.drop(columns=["shares", "market_cap"], errors="ignore").merge(values, on="ticker", how="left")
    coverage = float(values["market_cap"].notna().mean()) if len(values) else 0.0
    return enriched, {
        "status": "정상" if coverage >= 0.98 else "부분수집", "source": source,
        "asOfDate": latest_date.strftime("%Y-%m-%d"), "coverageRatio": round(coverage, 4),
        "problem": None if coverage >= 0.98 else f"시가총액 커버리지 {coverage:.2%}",
    }


def _expected_completed_business_day(now: datetime | None = None) -> date:
    """Return the most recent weekday whose Korean close should be available.

    Before 15:40 KST the current session is not treated as complete.  This
    deliberately uses a weekday calendar: exchange holidays can make the
    result conservative, but can never make stale data look newer than it is.
    """
    current = now.astimezone(KST) if now is not None else datetime.now(KST)
    candidate = current.date()
    if (current.hour, current.minute) < (15, 40):
        candidate -= timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def _business_session_lag(price_date: date, now: datetime | None = None) -> int:
    info = completed_session_info(now)
    expected = date.fromisoformat(info["expectedCompletedSession"])
    if price_date >= expected:
        return 0
    if info["calendarStatus"] == "exchange-calendar":
        import exchange_calendars as calendars
        sessions = calendars.get_calendar("XKRX").sessions_in_range(pd.Timestamp(price_date), pd.Timestamp(expected))
        return int(sum(pd.Timestamp(session).date() > price_date for session in sessions))
    return int(np.busday_count(price_date, expected))


def completed_session_info(now: datetime | None = None) -> dict:
    """Use the KRX calendar when installed; explicitly label weekday fallback."""
    expected = _expected_completed_business_day(now)
    try:
        import exchange_calendars as calendars
        calendar = calendars.get_calendar("XKRX")
        session = calendar.date_to_session(pd.Timestamp(expected), direction="previous")
        return {"expectedCompletedSession": session.strftime("%Y-%m-%d"),
                "calendarStatus": "exchange-calendar", "calendarSource": "exchange_calendars:XKRX"}
    except Exception as exc:
        return {"expectedCompletedSession": str(expected), "calendarStatus": "unknown",
                "calendarSource": "weekday-estimate", "calendarProblem": type(exc).__name__}


def align_to_verified_session(prices: pd.DataFrame, config: dict,
                              now: datetime | None = None) -> tuple[pd.DataFrame, dict]:
    """Discard stray later quotes and select the newest whole-market session.

    Free feeds sometimes publish a new date for a handful of securities before
    the complete KRX session is available.  Using the raw maximum date would
    reduce a 2,600-stock universe to those few rows.  A session is accepted only
    when it covers the same configured whole-market threshold used by the audit.
    """
    frame = normalize_prices(prices)
    raw_latest = pd.Timestamp(frame["date"].max()).normalize()
    daily_counts = frame.groupby("date")["ticker"].nunique().sort_index()
    # The user's coverage rule is explicitly day-over-day. A newly listed
    # ticker that exists only on the raw latest date must not enlarge the
    # denominator and make an otherwise >=98% session fail by one stock.
    prior_counts = daily_counts[daily_counts.index < raw_latest].tail(5)
    reference_count = int(prior_counts.max()) if not prior_counts.empty else int(frame["ticker"].nunique())
    minimum_count = math.ceil(reference_count * float(config["minimum_latest_coverage_ratio"]))
    calendar_meta = completed_session_info(now)
    completed_through = pd.Timestamp(calendar_meta["expectedCompletedSession"])
    eligible = daily_counts[(daily_counts >= minimum_count) & (daily_counts.index <= completed_through)]
    if eligible.empty:
        anchor = raw_latest
    else:
        anchor = pd.Timestamp(eligible.index.max()).normalize()
    aligned = frame[frame["date"].le(anchor)].copy()
    ignored_rows = int(frame["date"].gt(anchor).sum())
    ignored_tickers = int(frame.loc[frame["date"].gt(anchor), "ticker"].nunique())
    return aligned, {
        **calendar_meta,
        "rawLatestPriceDate": raw_latest.strftime("%Y-%m-%d"),
        "verifiedSessionDate": anchor.strftime("%Y-%m-%d"),
        "priceBusinessSessionLag": _business_session_lag(anchor.date(), now),
        "ignoredSparseRows": ignored_rows,
        "ignoredSparseTickers": ignored_tickers,
    }


def audit_market_data(prices: pd.DataFrame, config: dict, source: str) -> dict:
    """Audit the last session without treating partial failure as unchanged data."""
    latest = prices["date"].max()
    latest_rows = prices[prices["date"].eq(latest)]
    all_tickers = set(prices["ticker"].unique())
    latest_tickers = set(latest_rows["ticker"].unique())
    missing = sorted(all_tickers - latest_tickers)
    last_identity = prices.sort_values("date").groupby("ticker").tail(1).set_index("ticker")
    missing_stocks = [{
        "ticker": ticker, "name": str(last_identity.loc[ticker, "name"]),
        "market": str(last_identity.loc[ticker, "market"]),
        "sector": str(last_identity.loc[ticker, "sector"]),
        "lastPriceDate": pd.Timestamp(last_identity.loc[ticker, "date"]).strftime("%Y-%m-%d"),
    } for ticker in missing]
    requested = config.get("_requested_universe", [])
    requested_map = {str(item["ticker"]).zfill(6): item for item in requested}
    requested_missing = sorted(set(requested_map) - latest_tickers)
    for ticker in requested_missing:
        if ticker not in missing:
            item = requested_map[ticker]
            missing_stocks.append({"ticker": ticker, "name": item.get("name", ticker),
                                   "market": item.get("market"), "sector": item.get("sector"),
                                   "lastPriceDate": None, "reason": "대상 명단에는 있으나 최신 가격 수집 실패"})
    missing = sorted(set(missing) | set(requested_missing))
    previous_dates = sorted(prices.loc[prices["date"].lt(latest), "date"].unique())
    recent_previous = prices[prices["date"].isin(previous_dates[-5:])] if previous_dates else prices.iloc[0:0]
    previous_reference_count = int(recent_previous.groupby("date")["ticker"].nunique().max()) if len(recent_previous) else len(all_tickers)
    coverage = len(latest_tickers) / max(1, previous_reference_count)
    coverage = min(1.0, coverage)
    unclassified = float(latest_rows["sector"].eq("미분류").mean()) if len(latest_rows) else 1.0
    market_counts = {
        market: int(latest_rows.loc[latest_rows["market"].eq(market), "ticker"].nunique())
        for market in ("KOSPI", "KOSDAQ")
    }
    previous_rows = prices[prices["date"].eq(previous_dates[-1])] if previous_dates else prices.iloc[0:0]
    previous_market_counts = {
        market: int(previous_rows.loc[previous_rows["market"].eq(market), "ticker"].nunique())
        for market in ("KOSPI", "KOSDAQ")
    }
    problems = []
    if coverage < float(config["minimum_latest_coverage_ratio"]):
        problems.append(f"최신 가격 종목 커버리지 {coverage:.2%} (기준 미달)")
    requested_coverage = len(set(requested_map) & latest_tickers) / len(requested_map) if requested_map else None
    if requested_coverage is not None and requested_coverage < float(config["minimum_latest_coverage_ratio"]):
        problems.append(f"요청 대상 명단 대비 가격 커버리지 {requested_coverage:.2%} (기준 미달)")
    if unclassified > float(config["maximum_unclassified_ratio"]):
        problems.append(f"미분류 비율 {unclassified:.2%} (기준 초과)")
    ohlc_invalid = (
        latest_rows[["open", "high", "low", "close", "volume", "value"]].isna().any(axis=1)
        | latest_rows["high"].lt(latest_rows["low"])
        | latest_rows["close"].gt(latest_rows["high"]) | latest_rows["close"].lt(latest_rows["low"])
        | latest_rows["volume"].lt(0) | latest_rows["value"].lt(0)
    )
    # A suspended quote can legitimately have OHLC zero while retaining the
    # last close. It is classified separately rather than treated as a trade.
    suspended = latest_rows[["open", "high", "low", "volume"]].eq(0).all(axis=1)
    invalid_tickers = latest_rows.loc[ohlc_invalid & ~suspended, "ticker"].astype(str).tolist()
    if invalid_tickers:
        problems.append(f"최신 가격 OHLC·거래량 검증 실패 {len(invalid_tickers)}종목")
    session_lag = _business_session_lag(pd.Timestamp(latest).date())
    if config.get("mode") != "sample" and session_lag > 1:
        problems.append(f"가격 기준일이 완료 세션보다 {session_lag}영업일 지연 (1영업일 초과)")
    return {
        "source": source, "checkedAtKST": datetime.now(KST).isoformat(timespec="seconds"),
        "latestPriceDate": pd.Timestamp(latest).strftime("%Y-%m-%d"),
        "historicalTickerCount": len(all_tickers), "latestTickerCount": len(latest_tickers),
        "previousReferenceTickerCount": previous_reference_count,
        "latestCoverageRatio": round(coverage, 4), "marketCounts": market_counts,
        "previousMarketCounts": previous_market_counts,
        "unclassifiedRatio": round(unclassified, 4), "missingTickers": missing,
        "missingStocks": missing_stocks,
        "requestedUniverseCount": len(requested_map) if requested_map else None,
        "requestedCoverageRatio": round(requested_coverage, 4) if requested_coverage is not None else None,
        "requestedMissingTickers": requested_missing,
        "invalidPriceTickers": invalid_tickers, "suspendedTickerCount": int(suspended.sum()),
        "priceBasisCounts": latest_rows.get("price_basis", pd.Series("unknown", index=latest_rows.index)).value_counts().to_dict(),
        "valueBasisCounts": latest_rows.get("value_basis", pd.Series("unknown", index=latest_rows.index)).value_counts().to_dict(),
        "priceBusinessSessionLag": session_lag,
        "qualityStatus": "정상" if not problems else "부분실패",
        "problems": problems,
    }


def read_overrides(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    result: dict[str, str] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(line for line in handle if not line.lstrip().startswith("#")):
            ticker, sector = str(row.get("ticker", "")).zfill(6), str(row.get("sector", "")).strip()
            if ticker.isdigit() and sector:
                result[ticker] = sector
    return result


def canonical_sector(name: str, industry: str, products: str = "") -> str:
    """Promote important rotation themes; otherwise retain the KRX industry."""
    text = " ".join(str(value or "") for value in (name, industry, products))
    rules = [
        ("화장품", ("화장품", "코스메틱")),
        ("2차전지/ESS", ("이차전지", "2차전지", "배터리", "축전지", "전지용 동박")),
        ("반도체", ("반도체", "웨이퍼", "파운드리", "솔더범핑")),
        ("전력기기", ("변압기", "송배전", "배전반", "고압차단기", "전력기기")),
        ("전선", ("전력용전선", "절연선 및 케이블", "초고압선", "통신케이블")),
        ("조선", ("선박 및 보트", "선박건조", "조선기자재", "해양플랜트")),
        ("방산", ("무기 및 총포탄", "방위산업", "방산제품", "정밀유도무기")),
        ("자동차", ("자동차 신품 부품", "자동차용 엔진", "자동차 차체", "완성차")),
        ("바이오/제약", ("의약품 제조업", "의료용 물질", "생물학적 제제", "신약개발")),
        ("인터넷/소프트웨어", ("소프트웨어 개발", "컴퓨터 프로그래밍", "포털 및 기타 인터넷", "게임 소프트웨어")),
        ("엔터/미디어", ("영화, 비디오물", "오디오물 출판", "방송 프로그램", "연예 매니지먼트")),
        ("금융", ("은행 및 저축기관", "보험업", "증권 및 선물 중개", "기타 금융업")),
    ]
    for sector, keywords in rules:
        if any(keyword in text for keyword in keywords):
            return sector
    cleaned = str(industry or "").strip()
    return cleaned if cleaned and cleaned.lower() != "nan" else "미분류"


class MarketDataLoader:
    def __init__(self, config: dict):
        self.config = config
        self.cache_dir: Path = config["cache_dir"]
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.report: dict = {"attempts": [], "unresolved": []}
        self._history: pd.DataFrame | None = None
        self._requested_tickers: set[str] | None = None
        self._history_repair_active = False
        self._replaced_history_tickers: set[str] = set()
        self.refresh_plan: dict = {}

    @property
    def cache_file(self) -> Path:
        return self.cache_dir / "krx_prices.csv.gz"

    @property
    def listing_cache_file(self) -> Path:
        return self.cache_dir / "krx_listing_desc.csv"

    def load(self) -> tuple[pd.DataFrame, str]:
        if self.config["mode"] == "sample":
            frame = generate_sample_market()
            self.report = audit_market_data(frame, self.config, "deterministic-sample")
            return frame, "deterministic-sample"
        sources = [self.config["primary_source"], *self.config["fallback_sources"]]
        seen: set[str] = set()
        errors: list[str] = []
        recovery_frames: list[pd.DataFrame] = []
        try:
            # Old history is useful even when the last session needs updating.
            self._history = self._cache(require_fresh=False)
            recovery_frames.append(self._history)
        except Exception as exc:
            errors.append(f"recovery cache: {exc}")
        for source in sources:
            if source in seen:
                continue
            seen.add(source)
            try:
                if source == "pykrx":
                    frame = self._pykrx()
                    label = "pykrx"
                elif source == "cache":
                    frame = self._cache(require_fresh=True)
                    label = "fresh-cache"
                elif source == "yfinance":
                    frame = self._yfinance()
                    label = "yfinance+FinanceDataReader"
                else:
                    raise ValueError(f"unknown data source: {source}")
                histories = [part[~part["ticker"].isin(self._replaced_history_tickers)] for part in recovery_frames]
                merged = self._merge_recovery(frame, histories)
                collected = merged
                merged, session_meta = align_to_verified_session(merged, self.config)
                report = audit_market_data(merged, self.config, label) | session_meta | {
                    "attempts": list(errors), "refreshPlan": dict(self.refresh_plan),
                    "universeSourceStatus": getattr(self, "universe_status", "unknown"),
                }
                report["freshnessStatus"] = (
                    "completed-session" if report["latestPriceDate"] == report["expectedCompletedSession"]
                    else "older-session-calendar-unverified" if report["calendarStatus"] == "unknown" else "older-session"
                )
                if self.refresh_plan.get("unresolvedHistoryCorrections"):
                    report["qualityStatus"] = "부분실패"
                    report["problems"].append("수정주가 이력 변경을 발견했으나 종목별 전체 이력 복구 미완료")
                recovery_frames.append(frame)
                if (report["qualityStatus"] == "정상" and not report["requestedMissingTickers"]
                        and not report["ignoredSparseRows"]):
                    self.report = report
                    self._save_cache(merged)
                    return merged, label if len(recovery_frames) == 1 else f"{label}+gap-recovery"
                # If a nearly complete session exists, repair its exact missing
                # ticker set rather than downloading a second whole universe.
                target = pd.Timestamp(completed_session_info()["expectedCompletedSession"])
                found = set(collected.loc[collected["date"].eq(target), "ticker"])
                requested = {r["ticker"] for r in self.config.get("_requested_universe", [])}
                if requested and len(found) >= len(requested) * .80:
                    self._requested_tickers = requested - found
                    self._history = collected
                errors.extend(report["problems"])
                log(f"{label} quality incomplete; attempting alternate source")
            except Exception as exc:
                errors.append(f"{source}: {exc}")
                log(f"source unavailable, trying next: {source}")
        if recovery_frames:
            histories = [part[~part["ticker"].isin(self._replaced_history_tickers)] for part in recovery_frames[:-1]]
            merged = self._merge_recovery(recovery_frames[-1], histories)
            merged, session_meta = align_to_verified_session(merged, self.config)
            self.report = audit_market_data(merged, self.config, "partial-recovery") | session_meta | {
                "attempts": errors,
                "refreshPlan": dict(self.refresh_plan),
                "physicalLimitation": "설정된 가격원 재시도 후에도 미완료; 이전 자료는 원래 기준일로 보존",
            }
            if self.refresh_plan.get("unresolvedHistoryCorrections"):
                self.report["qualityStatus"] = "부분실패"
                self.report["problems"].append("수정주가 이력 복구 미완료")
            if self.report["ignoredSparseRows"]:
                self.report["qualityStatus"] = "부분실패"
                self.report["problems"].append("최근 일부 가격만 수집되어 이전 전체시장 세션 유지")
            return merged, "partial-recovery"
        raise RuntimeError("all market data sources failed\n- " + "\n- ".join(errors))

    @staticmethod
    def _merge_recovery(primary: pd.DataFrame, fallbacks: list[pd.DataFrame]) -> pd.DataFrame:
        parts = [primary, *fallbacks]
        merged = pd.concat(parts, ignore_index=True)
        # Primary values win; fallbacks only fill absent ticker/date observations.
        merged = merged.drop_duplicates(["ticker", "date"], keep="first")
        return normalize_prices(merged)

    def _cache(self, require_fresh: bool) -> pd.DataFrame:
        if not self.cache_file.exists():
            raise FileNotFoundError(f"cache not found: {self.cache_file}")
        frame = normalize_prices(pd.read_csv(self.cache_file, dtype={"ticker": str}))
        frame, _ = align_to_verified_session(frame, self.config)
        business_days_old = _business_session_lag(frame["date"].max().date())
        if require_fresh and business_days_old > 1:
            raise RuntimeError(f"cache latest price is {business_days_old} business days old")
        identity_conflicts = frame.groupby("ticker").agg(names=("name", "nunique"), markets=("market", "nunique"))
        if ((identity_conflicts["names"] > 1) | (identity_conflicts["markets"] > 1)).any():
            raise RuntimeError("cached universe contains duplicate ticker identities")
        frame = self._enrich_sectors(frame)
        return frame

    def _enrich_sectors(self, frame: pd.DataFrame) -> pd.DataFrame:
        if not self.listing_cache_file.exists():
            return frame
        listing = pd.read_csv(self.listing_cache_file, dtype={"Code": str})
        if not {"Code", "Name", "Industry"}.issubset(listing.columns):
            raise RuntimeError("KRX description cache has an unexpected schema")
        listing["ticker"] = listing["Code"].astype(str).str.zfill(6)
        if "Products" not in listing.columns:
            listing["Products"] = ""
        listing["classified_sector"] = listing.apply(
            lambda row: canonical_sector(row.get("Name", ""), row.get("Industry", ""), row.get("Products", "")),
            axis=1,
        )
        identity = listing.drop_duplicates("ticker").set_index("ticker")
        sector_map = identity["classified_sector"]
        enriched = frame.copy()
        mapped = enriched["ticker"].map(sector_map)
        enriched["sector"] = mapped.where(mapped.notna() & mapped.ne("미분류"), enriched["sector"])
        enriched["name"] = enriched["ticker"].map(identity["Name"]).fillna(enriched["name"])
        if "Market" in identity.columns:
            enriched["market"] = enriched["ticker"].map(identity["Market"]).fillna(enriched["market"])
        return normalize_prices(enriched)

    def _save_cache(self, frame: pd.DataFrame) -> None:
        frame, _ = align_to_verified_session(frame, self.config)
        report = audit_market_data(frame, self.config, "cache-write-check")
        if report["qualityStatus"] != "정상":
            log("cache not replaced because collection validation is incomplete")
            return
        pending = self.cache_file.with_name(self.cache_file.name + ".pending")
        frame.to_csv(pending, index=False, encoding="utf-8-sig", compression="gzip")
        pending.replace(self.cache_file)

    def _fetch_start(self, end: date) -> date:
        full_start = end - timedelta(days=int(self.config["lookback_business_days"]) * 2)
        if self._history is not None and not self._history.empty and self.config.get("force_full_prices"):
            # Corporate-action restatements must replace every cached observation.
            # Include a small buffer so holidays and provider date boundaries cannot
            # leave the first cached session outside the repair download.
            history_start = pd.Timestamp(self._history["date"].min()).date() - timedelta(days=7)
            start, mode = min(full_start, history_start), "targeted-full-history"
        elif self._history is not None and not self._history.empty:
            last = pd.Timestamp(self._history["date"].max()).date()
            start = max(full_start, last - timedelta(days=int(self.config["price_correction_overlap_days"])))
            mode = "incremental-with-overlap"
        else:
            start, mode = full_start, "initial-full-history"
        self.refresh_plan.update({"mode": mode, "startDate": str(start), "endDate": str(end),
                                  "overlapCalendarDays": int(self.config["price_correction_overlap_days"]),
                                  "targetedFallbackTickers": sorted(self._requested_tickers or [])})
        return start

    def _record_universe(self, listing: pd.DataFrame, status: str) -> None:
        self.config["_requested_universe"] = listing[["ticker", "name", "market", "sector"]].drop_duplicates("ticker").to_dict("records")
        self.universe_status = status

    def _retain_listing_descriptions(self, listing: pd.DataFrame) -> pd.DataFrame:
        """Keep dated descriptions only for the same ticker, company and market."""
        current = listing.copy()
        now = datetime.now(KST).isoformat(timespec="seconds")
        current["DescriptionAsOf"] = now
        current["DescriptionStatus"] = "live"
        if not self.listing_cache_file.exists():
            return current
        previous = pd.read_csv(self.listing_cache_file, dtype={"Code": str})
        keys = ["Code", "Name", "Market"]
        if not set(keys).issubset(previous.columns):
            return current
        previous = previous.drop_duplicates(keys).set_index(keys)
        prior_date = datetime.fromtimestamp(self.listing_cache_file.stat().st_mtime, KST).isoformat(timespec="seconds")
        identities = pd.MultiIndex.from_frame(current[keys])
        retained = pd.Series(False, index=current.index)
        for column in ("Industry", "Products"):
            if column not in current:
                current[column] = ""
            if column not in previous:
                continue
            missing = current[column].fillna("").astype(str).str.strip().eq("")
            old = pd.Series(previous[column].reindex(identities).to_numpy(), index=current.index)
            usable = old.fillna("").astype(str).str.strip().ne("")
            restore = missing & usable
            current.loc[restore, column] = old.loc[restore]
            retained |= restore
        old_dates = previous.get("DescriptionAsOf", pd.Series(prior_date, index=previous.index))
        old_dates = pd.Series(old_dates.reindex(identities).to_numpy(), index=current.index).fillna(prior_date)
        current.loc[retained, "DescriptionAsOf"] = old_dates.loc[retained]
        current.loc[retained, "DescriptionStatus"] = "retained-prior-verified"
        return current

    def _record_listing_description_status(self, listing: pd.DataFrame) -> None:
        retained = listing.get("DescriptionStatus", pd.Series("", index=listing.index)).eq("retained-prior-verified")
        dates = listing.get("DescriptionAsOf", pd.Series("", index=listing.index))
        self.refresh_plan["listingDescriptions"] = {
            "status": "최신 설명 수집 실패·이전 검증값 유지" if retained.any() else "정상",
            "retainedCount": int(retained.sum()),
            "retainedAsOfDates": sorted(set(dates.loc[retained].dropna().astype(str))),
            "policy": "최신 종목 목록을 사용하고 동일 코드·기업명·시장의 설명만 원래 검증일로 보존",
        }

    def _correction_tickers(self, fresh: pd.DataFrame) -> set[str]:
        """Find changed historical scales before concatenating old and new prices."""
        if self._history is None or self._history.empty:
            return set()
        columns = ["ticker", "date", "close", "adjusted_close"]
        old = normalize_prices(self._history)[columns]
        joined = old.merge(normalize_prices(fresh)[columns], on=["ticker", "date"], suffixes=("_old", "_new"))
        close_changed = (joined["close_new"] / joined["close_old"] - 1).abs() > .01
        adjustment_changed = (joined["adjusted_close_new"] / joined["adjusted_close_old"] - 1).abs() > .0001
        return set(joined.loc[close_changed | adjustment_changed, "ticker"])

    def _repair_close_with_kis(self, frame: pd.DataFrame, listing: pd.DataFrame) -> pd.DataFrame:
        """Replace missing or invalid completed-session quotes with KIS raw prices."""
        target = pd.Timestamp(completed_session_info()["expectedCompletedSession"])
        session_rows = frame.loc[frame["date"].eq(target)].copy()
        session_tickers = set(session_rows["ticker"])
        all_tickers = set(listing["ticker"])
        if session_rows.empty:
            invalid_tickers = set()
        else:
            ohlc_invalid = (
                session_rows[["open", "high", "low", "close", "volume", "value"]].isna().any(axis=1)
                | session_rows["high"].lt(session_rows["low"])
                | session_rows["close"].gt(session_rows["high"])
                | session_rows["close"].lt(session_rows["low"])
                | session_rows["volume"].lt(0)
                | session_rows["value"].lt(0)
            )
            suspended = session_rows[["open", "high", "low", "volume"]].eq(0).all(axis=1)
            invalid_tickers = set(session_rows.loc[ohlc_invalid & ~suspended, "ticker"])
        repair_tickers = (all_tickers - session_tickers) | invalid_tickers
        if not repair_tickers:
            return frame
        client = KisConsensusClient.from_environment()
        if client is None:
            return frame
        try:
            client.authenticate()
        except Exception as exc:
            log(f"KIS close recovery unavailable: {type(exc).__name__}")
            return frame
        identity = listing.drop_duplicates("ticker").set_index("ticker")
        recovered = []
        unrecovered = []
        for ticker in sorted(repair_tickers):
            payload, quote = {}, {}
            retry_attempts = max(1, int(self.config.get("kis_price_retry_attempts", 5)))
            retry_pause = max(0.0, float(self.config.get("kis_price_retry_pause_seconds", 0.8)))
            for attempt in range(retry_attempts):
                try:
                    payload = client.fetch_daily_prices(
                        ticker, str(target.date()), str(target.date()), adjusted=False,
                    )
                    quote = next((r for r in payload.get("output2", [])
                                  if r.get("stck_bsop_date") == target.strftime("%Y%m%d")), {})
                    if str(payload.get("rt_cd", "")) == "0" and quote:
                        break
                except Exception:
                    payload, quote = {}, {}
                if attempt + 1 < retry_attempts:
                    time.sleep(retry_pause * (attempt + 1))
            if str(payload.get("rt_cd", "")) != "0" or not quote:
                unrecovered.append(ticker)
                continue
            try:
                def number(key):
                    try:
                        return float(str(quote.get(key) or "").replace(",", ""))
                    except ValueError:
                        return np.nan
                close = number("stck_clpr")
                if not np.isfinite(close) or close <= 0:
                    continue
                open_price, high, low = number("stck_oprc"), number("stck_hgpr"), number("stck_lwpr")
                volume, value = number("acml_vol"), number("acml_tr_pbmn")
                # KIS can retain indicative OHLC values for a no-trade preferred
                # share even though its carried close sits outside that range.
                # Represent the session as suspended/no-trade so the carried close
                # is not mistaken for an invalid traded candle.
                no_trade = not np.isfinite(volume) or volume <= 0
                if no_trade:
                    open_price = high = low = volume = value = 0.0
                item = identity.loc[ticker]
                recovered.append({
                    "date": target, "ticker": ticker, "name": item["name"], "market": item["market"],
                    "sector": item["sector"], "open": 0.0 if no_trade else (open_price if open_price > 0 else close),
                    "high": 0.0 if no_trade else (high if high > 0 else close),
                    "low": 0.0 if no_trade else (low if low > 0 else close),
                    "close": close, "volume": volume if np.isfinite(volume) else 0,
                    "value": value if np.isfinite(value) and value > 0 else close * max(volume, 0),
                    "price_date_verified": True, "adjusted_basis": "unknown",
                    "price_source": "KIS", "price_basis": "unadjusted",
                    "value_basis": "actual" if np.isfinite(value) and value > 0 else "close_times_volume",
                    "fetched_at": datetime.now(KST).isoformat(timespec="seconds"),
                })
            except Exception:
                unrecovered.append(ticker)
                continue
            time.sleep(float(self.config.get("kis_price_pause_seconds", 0.06)))
        if unrecovered:
            log(f"KIS close recovery unresolved after retries: {','.join(unrecovered)}")
        if recovered:
            repaired_tickers = {row["ticker"] for row in recovered}
            retained = frame.loc[
                ~(frame["date"].eq(target) & frame["ticker"].isin(repaired_tickers))
            ]
            log(f"KIS close recovery: {len(recovered)} missing/invalid quotes repaired")
            return normalize_prices(pd.concat([retained, pd.DataFrame(recovered)], ignore_index=True))
        return frame

    def _repair_history_with_kis(
            self, frame: pd.DataFrame, listing: pd.DataFrame, tickers: set[str]
    ) -> tuple[pd.DataFrame, set[str]]:
        """Replace unresolved short listing histories with dated KIS raw/adjusted rows.

        yfinance does not expose every new KRX alphanumeric symbol.  A changed
        adjusted scale therefore needs a second *full-history* provider, not a
        latest-close patch, before the old cache may be discarded.
        """
        if not tickers or self._history is None or self._history.empty:
            return frame, set()
        client = KisConsensusClient.from_environment()
        if client is None:
            return frame, set()
        try:
            client.authenticate()
        except Exception as exc:
            log(f"KIS history recovery unavailable: {type(exc).__name__}")
            return frame, set()

        identity = listing.drop_duplicates("ticker").set_index("ticker")
        target = pd.Timestamp(completed_session_info()["expectedCompletedSession"])
        recovered_tickers: set[str] = set()
        recovered_parts: list[pd.DataFrame] = []

        def number(row: dict, key: str) -> float:
            try:
                return float(str(row.get(key) or "").replace(",", ""))
            except ValueError:
                return np.nan

        def fetch_pages(ticker: str, start: str, end: str, adjusted: bool) -> dict:
            """Collect the complete dated range from KIS's 100-row chart endpoint."""
            start_day = pd.Timestamp(start).normalize()
            cursor = pd.Timestamp(end).normalize()
            rows_by_date: dict[str, dict] = {}
            for _ in range(20):
                payload = client.fetch_daily_prices(
                    ticker, str(start_day.date()), str(cursor.date()), adjusted=adjusted,
                )
                if str(payload.get("rt_cd", "")) != "0":
                    return payload
                page = [row for row in payload.get("output2", []) if row.get("stck_bsop_date")]
                if not page:
                    break
                rows_by_date.update({str(row["stck_bsop_date"]): row for row in page})
                page_days = [pd.to_datetime(str(row["stck_bsop_date"]), format="%Y%m%d") for row in page]
                earliest = min(page_days)
                if earliest <= start_day:
                    break
                next_cursor = earliest - pd.Timedelta(days=1)
                if next_cursor >= cursor:
                    break
                cursor = next_cursor
                time.sleep(float(self.config.get("kis_price_pause_seconds", 0.12)))
            return {"rt_cd": "0", "output2": list(rows_by_date.values())}

        for ticker in sorted(tickers):
            old = normalize_prices(self._history[self._history["ticker"].eq(ticker)])
            if old.empty or ticker not in identity.index:
                continue
            start = pd.Timestamp(old["date"].min()).strftime("%Y-%m-%d")
            end = target.strftime("%Y-%m-%d")
            try:
                raw_payload = fetch_pages(ticker, start, end, adjusted=False)
                time.sleep(float(self.config.get("kis_price_pause_seconds", 0.06)))
                adjusted_payload = fetch_pages(ticker, start, end, adjusted=True)
                if str(raw_payload.get("rt_cd", "")) != "0" or str(adjusted_payload.get("rt_cd", "")) != "0":
                    continue
                raw_by_date = {
                    str(row.get("stck_bsop_date", "")): row
                    for row in raw_payload.get("output2", []) if row.get("stck_bsop_date")
                }
                adjusted_by_date = {
                    str(row.get("stck_bsop_date", "")): row
                    for row in adjusted_payload.get("output2", []) if row.get("stck_bsop_date")
                }
                common_dates = sorted(set(raw_by_date) & set(adjusted_by_date))
                item = identity.loc[ticker]
                rows = []
                for date_text in common_dates:
                    raw_row, adjusted_row = raw_by_date[date_text], adjusted_by_date[date_text]
                    close = number(raw_row, "stck_clpr")
                    adjusted_close = number(adjusted_row, "stck_clpr")
                    if not np.isfinite(close) or close <= 0 or not np.isfinite(adjusted_close) or adjusted_close <= 0:
                        continue
                    open_price = number(raw_row, "stck_oprc")
                    high, low = number(raw_row, "stck_hgpr"), number(raw_row, "stck_lwpr")
                    volume, value = number(raw_row, "acml_vol"), number(raw_row, "acml_tr_pbmn")
                    no_trade = not np.isfinite(volume) or volume <= 0
                    if no_trade:
                        open_price = high = low = volume = value = 0.0
                    rows.append({
                        "date": pd.to_datetime(date_text, format="%Y%m%d"),
                        "ticker": ticker, "name": item["name"], "market": item["market"],
                        "sector": item["sector"],
                        "open": 0.0 if no_trade else (open_price if open_price > 0 else close),
                        "high": 0.0 if no_trade else (high if high > 0 else close),
                        "low": 0.0 if no_trade else (low if low > 0 else close),
                        "close": close, "adjusted_close": adjusted_close,
                        "volume": volume if np.isfinite(volume) else 0.0,
                        "value": value if np.isfinite(value) and value > 0 else close * max(volume, 0.0),
                        "price_date_verified": True, "price_source": "KIS",
                        "price_basis": "unadjusted", "adjusted_basis": "KIS adjusted",
                        "value_basis": "actual" if np.isfinite(value) and value > 0 else "close_times_volume",
                        "fetched_at": datetime.now(KST).isoformat(timespec="seconds"),
                    })
                stock_repair = normalize_prices(pd.DataFrame(rows)) if rows else pd.DataFrame()
                old_dates = set(pd.to_datetime(old["date"]).dt.normalize())
                new_dates = set(pd.to_datetime(stock_repair["date"]).dt.normalize()) if not stock_repair.empty else set()
                if old_dates and old_dates.issubset(new_dates):
                    recovered_parts.append(stock_repair)
                    recovered_tickers.add(ticker)
            except Exception as exc:
                self.refresh_plan.setdefault("kisHistoryFailures", []).append({
                    "ticker": ticker, "error": type(exc).__name__,
                })
            time.sleep(float(self.config.get("kis_price_pause_seconds", 0.06)))

        if not recovered_parts:
            return frame, set()
        retained = frame[~frame["ticker"].isin(recovered_tickers)] if "ticker" in frame else pd.DataFrame()
        repaired = pd.concat([retained, *recovered_parts], ignore_index=True)
        log(f"KIS full-history recovery: {len(recovered_tickers)} tickers repaired")
        return normalize_prices(repaired), recovered_tickers

    def _pykrx(self) -> pd.DataFrame:
        try:
            from pykrx import stock
        except ImportError as exc:
            raise RuntimeError("pykrx is not installed; run setup_windows.bat") from exc

        end = date.fromisoformat(completed_session_info()["expectedCompletedSession"])
        start = self._fetch_start(end)
        trading_dates: list[date] = []
        cursor = end
        empty_streak = 0
        while cursor >= start and len(trading_dates) < int(self.config["lookback_business_days"]):
            if cursor.weekday() >= 5:
                cursor -= timedelta(days=1)
                continue
            day = cursor.strftime("%Y%m%d")
            tickers = retry(
                lambda d=day: stock.get_market_ticker_list(d, market="ALL"),
                int(self.config["request_retries"]), float(self.config["request_pause_seconds"]),
                f"pykrx calendar {day}",
            )
            if tickers:
                trading_dates.append(cursor)
                empty_streak = 0
            else:
                empty_streak += 1
                if not trading_dates and empty_streak >= 7:
                    raise RuntimeError("pykrx anonymous market access is unavailable")
            cursor -= timedelta(days=1)
        trading_dates.reverse()
        if not trading_dates or (self._history is None and len(trading_dates) < 45):
            raise RuntimeError(f"only {len(trading_dates)} trading days found")

        latest = trading_dates[-1].strftime("%Y%m%d")
        universe_parts = []
        for market in ("KOSPI", "KOSDAQ"):
            classification = retry(
                lambda m=market: stock.get_market_sector_classifications(latest, market=m),
                int(self.config["request_retries"]), float(self.config["request_pause_seconds"]),
                f"pykrx sector classification {market}",
            ).reset_index()
            classification.columns = [str(c).strip() for c in classification.columns]
            ticker_col = classification.columns[0]
            sector_col = next((c for c in classification.columns if "업종" in c), None)
            name_col = next((c for c in classification.columns if "종목명" in c), None)
            if not sector_col:
                raise RuntimeError("pykrx sector column not found")
            part = pd.DataFrame({
                "ticker": classification[ticker_col].astype(str).str.zfill(6),
                "sector": classification[sector_col].astype(str),
                "market": market,
            })
            # The classification response already contains names, avoiding thousands
            # of extra one-ticker requests. Keep a library fallback for schema drift.
            if name_col:
                part["name"] = classification[name_col].astype(str).to_numpy()
            else:
                part["name"] = part["ticker"].map(lambda t: stock.get_market_ticker_name(t))
            universe_parts.append(part)
        universe = pd.concat(universe_parts, ignore_index=True).drop_duplicates("ticker")
        self._record_universe(universe, "live-pykrx")

        daily_parts = []
        for number, trading_date in enumerate(trading_dates, 1):
            day = trading_date.strftime("%Y%m%d")
            try:
                daily = retry(
                    lambda d=day: stock.get_market_ohlcv_by_ticker(d, market="ALL"),
                    int(self.config["request_retries"]), float(self.config["request_pause_seconds"]),
                    f"pykrx prices {day}",
                ).reset_index()
            except Exception as exc:
                self.refresh_plan.setdefault("failedDates", []).append({"date": str(trading_date), "error": type(exc).__name__})
                continue
            if daily.empty:
                continue
            daily = daily.rename(columns={
                daily.columns[0]: "ticker", "시가": "open", "고가": "high", "저가": "low",
                "종가": "close", "거래량": "volume", "거래대금": "value",
            })
            daily["date"] = pd.Timestamp(trading_date)
            daily_parts.append(daily[["date", "ticker", "open", "high", "low", "close", "volume", "value"]])
            if number % 10 == 0:
                log(f"pykrx: {number}/{len(trading_dates)} trading days")
            time.sleep(float(self.config["request_pause_seconds"]))
        if not daily_parts:
            raise RuntimeError("pykrx returned no verified price rows")
        prices = pd.concat(daily_parts, ignore_index=True)
        prices["price_source"], prices["price_basis"], prices["value_basis"] = "pykrx", "unadjusted", "actual"
        prices["price_date_verified"] = prices["date"].le(pd.Timestamp(end))
        prices["fetched_at"] = datetime.now(KST).isoformat(timespec="seconds")
        frame = self._enrich_sectors(normalize_prices(prices.merge(universe, on="ticker", how="inner")))
        return frame

    def _yfinance(self) -> pd.DataFrame:
        try:
            import FinanceDataReader as fdr
            import yfinance as yf
        except ImportError as exc:
            raise RuntimeError("fallback packages missing; run setup_windows.bat") from exc
        yf_cache = self.cache_dir / "yfinance"
        yf_cache.mkdir(parents=True, exist_ok=True)
        yf.set_tz_cache_location(str(yf_cache))
        listing_fresh = self.listing_cache_file.exists() and (
            time.time() - self.listing_cache_file.stat().st_mtime
        ) <= float(self.config["universe_cache_max_age_hours"]) * 3600
        if listing_fresh and not self.config.get("refresh_universe"):
            listing = pd.read_csv(self.listing_cache_file, dtype={"Code": str})
            listing_status = "cached-with-fetch-time"
        else:
            try:
                listing = retry(
                    lambda: fdr.StockListing("KRX-DESC"), int(self.config["request_retries"]),
                    float(self.config["request_pause_seconds"]), "KRX descriptive listing",
                )
                if listing.empty or not {"Code", "Name", "Market"}.issubset(listing.columns):
                    raise RuntimeError("KRX listing is empty or has invalid schema")
                listing = self._retain_listing_descriptions(listing)
                listing.to_csv(self.listing_cache_file, index=False, encoding="utf-8-sig")
                listing_status = "live-FinanceDataReader"
            except Exception:
                if not self.listing_cache_file.exists():
                    raise
                listing = pd.read_csv(self.listing_cache_file, dtype={"Code": str})
                listing_status = "stale-fallback-universe-unverified"
        self._record_listing_description_status(listing)
        listing = listing.rename(columns={
            "Code": "ticker", "Symbol": "ticker", "Name": "name", "Market": "market",
        })
        required_listing = {"ticker", "name", "market"}
        if not required_listing.issubset(listing.columns):
            raise RuntimeError(f"KRX listing schema changed: {sorted(listing.columns)}")
        listing["sector"] = listing.apply(
            lambda row: canonical_sector(row.get("name", ""), row.get("Industry", ""), row.get("Products", "")),
            axis=1,
        )
        listing = listing[listing["market"].astype(str).str.startswith(("KOSPI", "KOSDAQ"))].copy()
        listing["market"] = np.where(listing["market"].str.startswith("KOSPI"), "KOSPI", "KOSDAQ")
        listing["ticker"] = listing["ticker"].astype(str).str.strip()
        listing = listing[listing["ticker"].str.fullmatch(r"[0-9A-Z]{6}")].copy()
        listing = listing.drop_duplicates("ticker", keep=False)
        self._record_universe(listing, listing_status)
        listing["yf"] = listing["ticker"] + np.where(listing["market"].eq("KOSPI"), ".KS", ".KQ")
        end = date.fromisoformat(completed_session_info()["expectedCompletedSession"]) + timedelta(days=1)
        start = self._fetch_start(end)
        selected = listing if self._requested_tickers is None else listing[listing["ticker"].isin(self._requested_tickers)]
        chunks = np.array_split(selected, max(1, math.ceil(len(selected) / int(self.config["yfinance_chunk_size"]))))
        parts = []
        for number, chunk in enumerate(chunks, 1):
            symbols = chunk["yf"].tolist()
            if not symbols:
                continue
            try:
                raw = retry(
                    lambda s=symbols: yf.download(s, start=start, end=end, group_by="ticker", auto_adjust=False,
                                                   progress=False, threads=True),
                    int(self.config["request_retries"]), float(self.config["request_pause_seconds"]),
                    f"yfinance chunk {number}",
                )
            except Exception as exc:
                self.refresh_plan.setdefault("failedChunks", []).append({"tickers": chunk["ticker"].tolist(), "error": type(exc).__name__})
                continue
            for _, item in chunk.iterrows():
                try:
                    stock_frame = raw[item["yf"]].copy() if isinstance(raw.columns, pd.MultiIndex) else raw.copy()
                    if stock_frame.empty or "Close" not in stock_frame.columns:
                        continue
                    stock_frame = stock_frame.reset_index()
                    stock_frame["ticker"], stock_frame["name"] = item["ticker"], item["name"]
                    stock_frame["market"], stock_frame["sector"] = item["market"], item.get("sector", "미분류")
                    stock_frame["value"] = pd.to_numeric(stock_frame["Close"], errors="coerce") * pd.to_numeric(stock_frame["Volume"], errors="coerce")
                    stock_frame["price_source"] = "yfinance"
                    stock_frame["price_basis"] = "provider_close_auto_adjust_false"
                    stock_frame["adjusted_basis"] = np.where(
                        pd.to_numeric(stock_frame.get("Adj Close", np.nan), errors="coerce") > 0,
                        "provider_adjusted_close", "unknown")
                    stock_frame["value_basis"] = "close_times_volume"
                    stock_frame["fetched_at"] = datetime.now(KST).isoformat(timespec="seconds")
                    date_column = "Date" if "Date" in stock_frame else "date"
                    stock_frame["price_date_verified"] = pd.to_datetime(stock_frame[date_column]).dt.tz_localize(None).dt.normalize().lt(pd.Timestamp(end))
                    parts.append(stock_frame)
                except (KeyError, TypeError):
                    continue
            log(f"yfinance: {number}/{len(chunks)} chunks")
        if not parts:
            raise RuntimeError("yfinance returned no KRX prices")
        frame = self._enrich_sectors(normalize_prices(pd.concat(parts, ignore_index=True)))
        corrections = self._correction_tickers(frame) if not self._history_repair_active else set()
        if corrections:
            # A split/dividend restatement can change all earlier values. Only
            # those tickers require full backfill, never the whole market.
            prior_selection, prior_force = self._requested_tickers, self.config.get("force_full_prices", False)
            self._requested_tickers, self.config["force_full_prices"] = corrections, True
            self._history_repair_active = True
            try:
                repaired = self._yfinance()
                for ticker in sorted(corrections):
                    stock_repair = repaired[repaired["ticker"].eq(ticker)]
                    old = self._history[self._history["ticker"].eq(ticker)]
                    if (not stock_repair.empty and len(stock_repair) >= min(20, len(old))
                            and stock_repair["date"].min() <= old["date"].min()):
                        frame = pd.concat([frame[~frame["ticker"].eq(ticker)], stock_repair], ignore_index=True)
                        self._replaced_history_tickers.add(ticker)
                    else:
                        self.refresh_plan.setdefault("unresolvedHistoryCorrections", []).append(ticker)
                self.refresh_plan["fullHistoryCorrectionTickers"] = sorted(self._replaced_history_tickers)
            except Exception as exc:
                self.refresh_plan["unresolvedHistoryCorrections"] = sorted(corrections)
                self.refresh_plan["historyCorrectionError"] = type(exc).__name__
            finally:
                self._requested_tickers, self.config["force_full_prices"] = prior_selection, prior_force
                self._history_repair_active = False
            unresolved = set(self.refresh_plan.get("unresolvedHistoryCorrections", []))
            frame, kis_recovered = self._repair_history_with_kis(frame, listing, unresolved)
            if kis_recovered:
                self._replaced_history_tickers.update(kis_recovered)
                unresolved -= kis_recovered
                self.refresh_plan["fullHistoryCorrectionTickers"] = sorted(self._replaced_history_tickers)
                self.refresh_plan["unresolvedHistoryCorrections"] = sorted(unresolved)
        frame = self._repair_close_with_kis(frame, selected)
        return frame


def generate_sample_market() -> pd.DataFrame:
    """Create deterministic, structurally realistic data for offline tests."""
    rng = np.random.default_rng(20260828)
    dates = pd.bdate_range(end="2026-08-27", periods=85)
    profiles = {
        "전력기기": (0.0028, 23, "diffusion"), "반도체": (0.0020, 31, "leader"),
        "화장품": (0.0024, 18, "diffusion"), "2차전지/ESS": (0.0015, 34, "rebound"),
        "조선": (0.0012, 38, "pullback"), "방산": (0.0008, 27, "late"),
        "바이오": (-0.0004, 15, "exit"), "자동차": (-0.0008, 40, "ended"),
    }
    rows: list[dict] = []
    ticker_number = 1000
    market_base = rng.normal(0.0004, 0.008, len(dates))
    for sector_idx, (sector, (alpha, start_ago, style)) in enumerate(profiles.items()):
        for member in range(8):
            ticker_number += 1
            ticker = str(ticker_number).zfill(6)
            name = f"{sector.replace('/', '')}샘플{member + 1}"
            price = 15000 + sector_idx * 3500 + member * 700
            start_index = len(dates) - start_ago
            leader_bonus = 0.008 if style == "leader" and member < 2 else 0.0
            for index, trading_date in enumerate(dates):
                active = index >= start_index
                daily_alpha = alpha + leader_bonus if active else -0.0001
                if active and style == "pullback" and index >= len(dates) - 4:
                    daily_alpha -= 0.010
                if active and style == "rebound" and len(dates) - 9 <= index < len(dates) - 4:
                    daily_alpha -= 0.008
                if active and style == "rebound" and index >= len(dates) - 4:
                    daily_alpha += 0.012
                if active and style == "late" and index >= len(dates) - 5:
                    daily_alpha -= 0.004
                if active and style == "exit" and index >= len(dates) - 5:
                    daily_alpha -= 0.020
                if active and style == "ended" and index >= len(dates) - 12:
                    daily_alpha -= 0.012
                breadth_noise = rng.normal(0, 0.004 if style == "diffusion" else 0.009)
                ret = market_base[index] + daily_alpha + breadth_noise
                open_price = price * (1 + rng.normal(0, 0.003))
                close_price = max(1000, price * (1 + ret))
                high = max(open_price, close_price) * (1 + abs(rng.normal(0, 0.004)))
                low = min(open_price, close_price) * (1 - abs(rng.normal(0, 0.004)))
                volume = int((250_000 + member * 25_000) * (1.7 if active else 1.0) * rng.lognormal(0, 0.25))
                rows.append({
                    "date": trading_date, "ticker": ticker, "name": name,
                    "market": "KOSPI" if member < 4 else "KOSDAQ", "sector": sector,
                    "open": round(open_price), "high": round(high), "low": round(low),
                    "close": round(close_price), "volume": volume,
                    "value": round(close_price * volume),
                })
                price = close_price
    return normalize_prices(pd.DataFrame(rows))


def rank_percentile(series: pd.Series) -> pd.Series:
    if len(series) <= 1:
        return pd.Series(0.5, index=series.index)
    return series.rank(pct=True).fillna(0.5)


def symmetric_rank(series: pd.Series) -> pd.Series:
    """Map valid values symmetrically to 0..1 while leaving missing values neutral."""
    valid_count = int(series.notna().sum())
    if valid_count <= 1:
        return pd.Series(0.5, index=series.index)
    return ((series.rank(method="average") - 1) / (valid_count - 1)).fillna(0.5)


def bounded(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return float(max(low, min(high, value)))


def absolute_multiple_score(series: pd.Series, cheap: float = 3.0, expensive: float = 20.0) -> pd.Series:
    """Score positive valuation multiples against fixed absolute anchors."""
    values = pd.to_numeric(series, errors="coerce")
    scores = ((expensive - values) / (expensive - cheap) * 100).clip(0, 100)
    return scores.where(values > 0, 0).fillna(0)


def relative_discount_score(series: pd.Series) -> pd.Series:
    """Map sector premium/discount to 0..100; parity is neutral at 50."""
    values = pd.to_numeric(series, errors="coerce")
    return (50 - values / 2).clip(0, 100).fillna(0)


def trailing_return(group: pd.DataFrame, days: int) -> float:
    if len(group) <= days or group["close"].iloc[-days - 1] <= 0:
        return np.nan
    return float(group["close"].iloc[-1] / group["close"].iloc[-days - 1] - 1)


def build_daily_features(prices: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    work = prices.copy()
    by_ticker = work.groupby("ticker", group_keys=False)
    work["prev_close"] = by_ticker["close"].shift(1)
    work["ret1"] = work.groupby("ticker")["close"].pct_change()
    work["ret3"] = work.groupby("ticker")["close"].pct_change(3)
    work["ret5"] = work.groupby("ticker")["close"].pct_change(5)
    work["ma5"] = by_ticker["close"].transform(lambda s: s.rolling(5).mean())
    work["ma20"] = by_ticker["close"].transform(lambda s: s.rolling(20).mean())
    work["volume_ma20"] = by_ticker["volume"].transform(lambda s: s.rolling(20).mean())
    work["volume_ratio"] = work["volume"] / work["volume_ma20"]
    true_range = pd.concat([
        work["high"] - work["low"],
        (work["high"] - work["prev_close"]).abs(),
        (work["low"] - work["prev_close"]).abs(),
    ], axis=1).max(axis=1)
    work["atr14"] = true_range.groupby(work["ticker"]).transform(lambda s: s.rolling(14).mean())
    work["high20_prev"] = by_ticker["high"].transform(lambda s: s.shift(1).rolling(20).max())
    market = work.groupby("date").agg(market_ret1=("ret1", "mean")).sort_index()
    market["market_index"] = (1 + market["market_ret1"].fillna(0)).cumprod()
    market["market_ret3"] = market["market_index"].pct_change(3)
    market["market_ret5"] = market["market_index"].pct_change(5)

    sector_daily = work.groupby(["date", "sector"]).agg(
        ret1=("ret1", "mean"), ret3=("ret3", "mean"), ret5=("ret5", "mean"),
        breadth=("ret1", lambda values: float((values > 0).mean())),
        turnover=("value", "sum"), members=("ticker", "nunique"),
        leader_ret5=("ret5", lambda values: float(values.nlargest(max(1, math.ceil(len(values) * 0.2))).mean())),
    ).reset_index().merge(market.reset_index(), on="date", how="left")
    for horizon in (1, 3, 5):
        sector_daily[f"rs{horizon}"] = sector_daily[f"ret{horizon}"] - sector_daily[f"market_ret{horizon}"]
    sector_daily["leader_strength"] = sector_daily["leader_ret5"] - sector_daily["market_ret5"]
    sector_daily["turnover_ma3"] = sector_daily.groupby("sector")["turnover"].transform(lambda s: s.rolling(3).mean())
    sector_daily["turnover_prev10"] = sector_daily.groupby("sector")["turnover"].transform(lambda s: s.shift(3).rolling(10).mean())
    sector_daily["turnover_change"] = sector_daily["turnover_ma3"] / sector_daily["turnover_prev10"] - 1
    return work, sector_daily


def composite_history(sector_daily: pd.DataFrame, weights: dict[str, float] | None = None) -> pd.DataFrame:
    history = sector_daily.copy()
    weights = weights or DEFAULTS["rotation_weights"]
    history["composite"] = sum(
        history.groupby("date")[column].transform(rank_percentile) * float(weights[column])
        for column in ("rs1", "rs3", "rs5", "turnover_change", "breadth", "leader_strength")
    )
    return history


def episode_lengths(group: pd.DataFrame, include_open: bool = False) -> list[int]:
    active = (group["composite"] >= 0.58) & (group["rs5"] > 0)
    lengths: list[int] = []
    current = 0
    for flag in active.fillna(False):
        if flag:
            current += 1
        elif current:
            lengths.append(current)
            current = 0
    if current and include_open:
        lengths.append(current)
    return lengths


def infer_start(group: pd.DataFrame, min_days: int, max_days: int) -> pd.Timestamp:
    group = group.sort_values("date").reset_index(drop=True)
    if len(group) < min_days:
        raise ValueError(f"at least {min_days} trading days are required to infer rotation start")
    window = group.tail(max_days + 6).copy()
    signal = (window["composite"] >= 0.58) & (window["rs3"] > 0) & (
        (window["breadth"] >= 0.52) | (window["leader_strength"] >= 0.025)
    )
    sustained = signal & signal.shift(-1, fill_value=False)
    # The active cycle starts at the latest sustained re-entry after a quiet day,
    # not at the first strong reading anywhere in the observation window.
    onsets = sustained & ~signal.shift(1, fill_value=False)
    candidates = window.loc[onsets, "date"]
    if not candidates.empty:
        start = candidates.iloc[-1]
    else:
        eligible = window.tail(max_days)
        positive = eligible[eligible["rs5"].fillna(-1) > 0]
        start = positive["date"].iloc[0] if not positive.empty else eligible["date"].iloc[-min(min_days, len(eligible))]
    # min_days is the required evidence length, not a minimum age for a cycle.
    # A valid cycle may have started yesterday inside a 20-40 day observation window.
    earliest = group["date"].iloc[max(0, len(group) - max_days)]
    latest = group["date"].iloc[-1]
    return min(max(start, earliest), latest)


def classify_stage(latest: pd.Series, previous: pd.Series, elapsed: int, cycle: int, drawdown: float) -> tuple[str, str]:
    position = elapsed / max(cycle, 1)
    weakening = latest["rs3"] < -0.012 or latest["composite"] < 0.35
    if position < 0.40 and weakening and latest["rs5"] < -0.02:
        return "X조기이탈", "조기 이탈"
    if (position >= 1.0 and weakening) or (latest["rs5"] < -0.035 and latest["breadth"] < 0.35):
        return "X종료", "종료"
    if latest["rs1"] > 0 and latest["rs3"] > 0 and previous["rs3"] <= 0:
        return "⑤재반등", "재반등"
    if latest["rs1"] < 0 and latest["rs5"] > 0 and drawdown >= 0.025:
        return "④눌림", "눌림"
    if position >= 0.82 or drawdown >= 0.10:
        return "⑥후반", "후반"
    if position <= 0.22:
        return "①초기", "초기"
    if latest["breadth"] >= 0.58 and latest["turnover_change"] > 0:
        return "②확산", "확산"
    return "③주도", "주도"


def rotation_rows(stock_data: pd.DataFrame, sector_results: pd.DataFrame, limit: int,
                   sector_cap: int | None = 4,
                   minimum_daily_turnover: int = 1_000_000_000,
                   eligible_tickers: set[str] | None = None) -> list[dict]:
    latest_date = stock_data["date"].max()
    current = stock_data[stock_data["date"].eq(latest_date)].copy()
    sector_map = sector_results.set_index("name")
    current = current[current["sector"].isin(sector_results["name"])].copy()
    current["sector_ret3"] = current["sector"].map(sector_map["raw_ret3"])
    current["sector_ret5"] = current["sector"].map(sector_map["raw_ret5"])
    current["stock_excess3"] = current["ret3"] - current["sector_ret3"]
    current["stock_excess5"] = current["ret5"] - current["sector_ret5"]
    current["sector_rotation_score"] = current["sector"].map(sector_map["score"])
    current["overheated"] = (current["ret1"] > 0.10) | (current["ret3"] > 0.15) | (current["ret5"] > 0.25)
    current["stock_score"] = (
        current["sector_rotation_score"].fillna(0) +
        current["stock_excess3"].fillna(0).clip(-0.08, 0.08) * 120 -
        current["overheated"].astype(int) * 32
    )
    current = current[current["ret5"].notna() & (current["value"] >= minimum_daily_turnover)]
    if eligible_tickers is not None:
        current = current[current["ticker"].isin(eligible_tickers)]
    current = current.sort_values(["stock_score", "value"], ascending=False)
    # Avoid allowing one hot theme to occupy the entire candidate board.
    if sector_cap is not None:
        current = current[current.groupby("sector").cumcount() < sector_cap]
    current = current.head(limit)
    rows = []
    for rank, item in enumerate(current.itertuples(), 1):
        sector = sector_map.loc[item.sector]
        excess = float(item.stock_excess3 or 0)
        relation = "선행" if excess >= 0.015 else "후행" if excess <= -0.015 else "동행"
        overheated = bool(item.overheated)
        stage = sector["stage"]
        signal = {
            "①초기": "순환 초기", "②확산": "확산 진행", "③주도": "주도 지속",
            "④눌림": "순환 눌림", "⑤재반등": "순환 재반등", "⑥후반": "순환 후반",
            "X조기이탈": "순환 조기이탈", "X종료": "순환 종료",
        }[stage]
        marks = ["UP"] if relation == "선행" else ["OLD"] if relation == "후행" else []
        if float(sector["riskGauge"]) >= 70 or overheated:
            marks.append("RISK")
        market_state = f"{sector['rotationType']} · {stage}"
        rows.append({
            "rank": rank, "name": item.name, "ticker": item.ticker, "sector": item.sector,
            "relation": relation, "sectorLeadLag": relation,
            "stockRs3Pct": round(float(item.stock_excess3) * 100, 2),
            "stockRs5Pct": round(float(item.stock_excess5) * 100, 2),
            "opGrowth": "미산출", "value": "가격·수급 기준", "sectorMedian": f"섹터 RS5 {sector['rs5Pct']:+.2f}%p",
            "premium": relation, "marketState": market_state,
            "marketDetail": f"3일 {float(item.ret3) * 100:+.2f}% · 5일 {float(item.ret5) * 100:+.2f}%",
            "change": "엔진 신규", "changeUntil": (latest_date + pd.offsets.BDay(5)).strftime("%Y-%m-%d"),
            "marks": marks, "signal": signal,
            "entryFit": sector.get("entryFit", "관찰"), "overheated": overheated,
            "stockEntryScore": round(float(item.stock_score), 1),
            "priceDate": latest_date.strftime("%Y-%m-%d"), "currentPrice": float(item.close),
            "reason": f"순환 단계 {stage} · 섹터 대비 {relation}; 3일 초과수익 {excess * 100:+.2f}%p",
        })
    return rows


def generate_sample_fundamentals(prices: pd.DataFrame) -> pd.DataFrame:
    latest = prices.sort_values("date").groupby("ticker").tail(1)
    rows = []
    for number, item in enumerate(latest.itertuples(), 1):
        seed = int(item.ticker) * 17
        sales_previous = float(100_000_000_000 + (seed % 500) * 1_000_000_000)
        sales_growth = float(10 + seed % 55)
        sales_current = sales_previous * (1 + sales_growth / 100)
        turnaround = number % 9 == 0
        op_previous = -5_000_000_000.0 if turnaround else sales_previous * (0.04 + (seed % 7) / 100)
        op_growth = 999.0 if turnaround else float(-5 + seed % 80)
        op_current = sales_current * (0.07 + (seed % 9) / 100) if turnaround else op_previous * (1 + op_growth / 100)
        future_sales_growth = float(8 + seed % 37)
        future_op_growth = float(15 + seed % 90)
        future_turnaround = number % 11 == 0
        consensus_prior_op = -float(40 + seed % 90) if future_turnaround else float(100 + seed % 800)
        consensus_forward_op = float(60 + seed % 250) if future_turnaround else consensus_prior_op * (1 + future_op_growth / 100)
        consensus_next_op = consensus_forward_op * (1.15 + (seed % 10) / 100)
        quarterly_sales = sales_current / 2
        quarterly_op = op_current / 2
        rows.append({
            "ticker": item.ticker, "name": item.name, "sector": item.sector,
            "as_of": "2026-08-27", "sales_q3_growth": 8 + seed % 37,
            "sales_q4_growth": 6 + seed % 41, "sales_1y_growth": sales_growth,
            "op_1y_growth": op_growth, "sales_current": sales_current, "sales_previous": sales_previous,
            "op_current": op_current, "op_previous": op_previous,
            "sales_quarter_current": quarterly_sales, "sales_quarter_previous": sales_previous / 2,
            "op_quarter_current": quarterly_op, "op_quarter_previous": op_previous / 2,
            "normalized_sales_q3": quarterly_sales * .88, "normalized_sales_q4": quarterly_sales * .94,
            "normalized_sales_q1": quarterly_sales * .97, "normalized_sales_q2": quarterly_sales,
            "normalized_op_q3": quarterly_op * .82, "normalized_op_q4": quarterly_op * .90,
            "normalized_op_q1": quarterly_op * .95, "normalized_op_q2": quarterly_op,
            "normalized_ttm_sales": quarterly_sales * 3.79,
            "normalized_ttm_op": quarterly_op * 3.67,
            "normalized_quarter_count": 4, "normalization_as_of": "2026-06-30",
            "quarter_as_of": "2026-06-30",
            "sales_growth_basis": "증가율", "op_growth_basis": "흑자전환" if turnaround else "증가율",
            "report_code": "11012", "fs_div": "CFS",
            "forward_pe": 7 + (seed % 310) / 10,
            "forward_eps": 500 + seed % 7000, "estimate_period": "2027.12E",
            "consensus_sales_1y_growth": future_sales_growth,
            "consensus_op_1y_growth": future_op_growth,
            "consensus_prior_sales": float(500 + seed % 1200),
            "consensus_prior_op": consensus_prior_op,
            "consensus_forward_sales": float(500 + seed % 1200) * (1 + future_sales_growth / 100),
            "consensus_forward_op": consensus_forward_op,
            "consensus_sales_2026": sales_current * 2 / 100_000_000,
            "consensus_op_2026": op_current * 2 / 100_000_000,
            "consensus_sales_2027": sales_current * 2 * (1 + future_sales_growth / 100) / 100_000_000,
            "consensus_op_2027": max(op_current * 2 * (1 + future_op_growth / 100), 5_000_000_000) / 100_000_000,
            "consensus_next_sales": float(500 + seed % 1200) * (1 + future_sales_growth / 100) * 1.08,
            "consensus_next_op": consensus_next_op,
            "future_op_basis": "흑자전환" if future_turnaround else "증가율",
            "prior_period": "2026.12", "next_estimate_period": "2028.12E",
            "consensus_as_of": "2026-08-27",
            "consensus_change_1d": ((seed % 9) - 3) / 10,
            "consensus_change_5d": ((seed % 19) - 5) / 10,
            "consensus_change_20d": ((seed % 31) - 8) / 10,
            "analyst_count": 2 + seed % 15, "source": "deterministic-sample", "status": "정상",
        })
    return pd.DataFrame(rows)


def merge_fundamental_sources(dart: pd.DataFrame, consensus: pd.DataFrame,
                              dart_status: dict, consensus_status: dict) -> tuple[pd.DataFrame, dict]:
    """Keep DART reported growth as the base and add KIS fields without excluding missing rows."""
    if dart.empty:
        fallback = consensus.copy()
        return fallback, {
            "status": consensus_status.get("status", "부분실패"),
            "source": consensus_status.get("source"),
            "asOfDate": consensus_status.get("asOfDate"),
            "consensusAsOfDate": consensus_status.get("asOfDate"),
            "problem": "DART 기본 성장률 없음; KIS 제공 종목만 임시 사용",
            "dart": dart_status, "consensus": consensus_status,
        }
    merged = dart.copy()
    annual_columns = sorted(
        {f'{kind}_{year}' for kind in ('sales', 'op') for year in (datetime.now(KST).year, datetime.now(KST).year+1, 2026, 2027)}
        | {column for column in consensus.columns if column.startswith(('sales_', 'op_'))
           and column.rsplit('_', 1)[-1].isdigit()}
    )
    if not consensus.empty:
        consensus = consensus.copy()
        for column in (
            "estimate_period", "prior_period", "next_estimate_period", "prior_sales", "prior_op",
            "forward_sales", "forward_op", "next_sales", "next_op", "future_op_basis", "forward_eps",
            *annual_columns, "amount_unit",
            "as_of_precision", "provider_date_raw", "fetched_at", "status", "source",
        ):
            if column not in consensus:
                consensus[column] = np.nan
        supplement = consensus[[
            "ticker", "as_of", "estimate_period", "prior_period", "next_estimate_period",
            "sales_1y_growth", "op_1y_growth", "prior_sales", "prior_op",
            "forward_sales", "forward_op", "next_sales", "next_op", "future_op_basis",
            *annual_columns, "amount_unit",
            "forward_pe", "forward_eps",
            "consensus_change_1d", "consensus_change_5d", "consensus_change_20d",
            "analyst_count",
            "as_of_precision", "provider_date_raw", "fetched_at", "status", "source",
        ]].copy().rename(columns={
            "as_of": "consensus_as_of",
            "sales_1y_growth": "consensus_sales_1y_growth",
            "op_1y_growth": "consensus_op_1y_growth",
            "prior_sales": "consensus_prior_sales",
            "prior_op": "consensus_prior_op",
            "forward_sales": "consensus_forward_sales",
            "forward_op": "consensus_forward_op",
            "next_sales": "consensus_next_sales",
            "next_op": "consensus_next_op",
            **{column: f'consensus_{column}' for column in annual_columns},
            "forward_pe": "kis_forward_pe",
            "analyst_count": "kis_analyst_count",
            "as_of_precision": "consensus_as_of_precision",
            "provider_date_raw": "consensus_provider_date_raw",
            "fetched_at": "consensus_fetched_at", "status": "consensus_status", "source": "consensus_source",
        })
        # Reusing an already enriched frame must not produce _x/_y fields or
        # retain stale provider metadata under the current consensus date.
        merged = merged.drop(columns=[column for column in supplement if column != "ticker"],
                             errors="ignore").merge(supplement, on="ticker", how="left")
        merged["forward_pe"] = merged["kis_forward_pe"]
        merged["analyst_count"] = merged["kis_analyst_count"]
        merged["consensus_growth_delta"] = (
            merged["consensus_op_1y_growth"] - merged["op_1y_growth"]
        )
    else:
        for column in (
            "consensus_as_of", "estimate_period", "prior_period", "next_estimate_period",
            "consensus_sales_1y_growth", "consensus_op_1y_growth", "consensus_prior_sales",
            "consensus_prior_op", "consensus_forward_sales", "consensus_forward_op",
            "consensus_next_sales", "consensus_next_op", "future_op_basis", "forward_eps",
            *(f'consensus_{column}' for column in annual_columns),
            "consensus_growth_delta", "consensus_change_1d", "consensus_change_5d",
            "consensus_change_20d",
        ):
            merged[column] = np.nan
    merged["source"] = np.where(
        merged["consensus_op_1y_growth"].notna(),
        "OpenDART 공시실적 + KIS Developers 컨센서스", "OpenDART 공시실적",
    )
    dart_ok = dart_status.get("status") == "정상"
    consensus_ok = consensus_status.get("status") in {"정상", "부분수집", "캐시유지"}
    return merged, {
        "status": "정상" if dart_ok and consensus_ok else "부분수집",
        "source": "OpenDART 기본 성장률 + KIS 컨센서스 보정",
        "asOfDate": dart_status.get("asOfDate"),
        "consensusAsOfDate": consensus_status.get("asOfDate"),
        "requested": dart_status.get("requested"),
        "collected": dart_status.get("collected", len(dart)),
        "coverageRatio": dart_status.get("coverageRatio"),
        "consensusCoverage": int(consensus["ticker"].nunique()) if not consensus.empty else 0,
        "problem": None if dart_ok and consensus_ok else "DART 또는 KIS가 목표 커버리지에 미달",
        "dart": dart_status, "consensus": consensus_status,
    }


def load_fundamentals(prices: pd.DataFrame, config: dict) -> tuple[pd.DataFrame, dict]:
    required = {"ticker", "as_of", "sales_1y_growth", "op_1y_growth", "forward_pe",
                "consensus_change_1d", "consensus_change_5d", "consensus_change_20d", "analyst_count"}
    if config["mode"] == "sample":
        frame = generate_sample_fundamentals(prices)
        return frame, {"status": "정상", "source": "deterministic-sample", "asOfDate": "2026-08-27"}
    provider = str(config.get("fundamentals_provider", "auto")).lower()
    dart_frame, dart_status = pd.DataFrame(), {
        "status": "자료없음", "source": "OpenDART", "asOfDate": None, "problem": "DART 미설정",
    }
    dart_available = provider == "dart" or (provider == "auto" and bool(__import__("os").getenv("DART_API_KEY")))
    if provider == "auto" and __import__("os").name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as handle:
                winreg.QueryValueEx(handle, "DART_API_KEY")
            dart_available = True
        except OSError:
            pass
    if dart_available:
        dart_frame, dart_status = collect_dart_fundamentals(prices, config)
    if str(config.get("consensus_provider", "file")).lower() == "kis":
        consensus_frame, consensus_status = collect_kis_consensus(prices, config)
        return merge_fundamental_sources(dart_frame, consensus_frame, dart_status, consensus_status)
    if not dart_frame.empty:
        return dart_frame, dart_status
    path: Path = config["fundamentals_file"]
    if not path.exists():
        return pd.DataFrame(), {"status": "자료없음", "source": None, "asOfDate": None,
                                "problem": "컨센서스 공급원/API 또는 최신 consensus_cache.csv가 없음"}
    frame = pd.read_csv(path, dtype={"ticker": str})
    missing = required - set(frame.columns)
    if missing:
        return pd.DataFrame(), {"status": "부분실패", "source": str(path), "asOfDate": None,
                                "problem": f"컨센서스 파일 필수 열 누락: {sorted(missing)}"}
    frame["ticker"] = frame["ticker"].str.zfill(6)
    frame["as_of"] = pd.to_datetime(frame["as_of"], errors="coerce")
    frame = frame.sort_values("as_of").drop_duplicates("ticker", keep="last")
    latest = frame["as_of"].max()
    stale_days = (pd.Timestamp.now().normalize() - latest).days if pd.notna(latest) else 999
    status = "정상" if stale_days <= 7 else "오래된자료"
    return frame, {"status": status, "source": str(path),
                   "asOfDate": latest.strftime("%Y-%m-%d") if pd.notna(latest) else None,
                   "problem": None if status == "정상" else f"컨센서스 기준일이 {stale_days}일 경과"}


def _build_current_value_board(data: pd.DataFrame, config: dict, status: dict) -> dict:
    """Rank value from the current-year forecast or a seasonality-only fallback."""
    data = attach_future_fundamentals(data)
    data["normalized_complete"] = data["value_fundamental_complete"].fillna(False).astype(bool)
    data["normalized_op"] = pd.to_numeric(data["value_fundamental_op"], errors="coerce")
    data["normalized_sales"] = pd.to_numeric(data["value_fundamental_sales"], errors="coerce")
    data["average_quarterly_sales"] = pd.to_numeric(
        data["value_fundamental_average_quarterly_sales"], errors="coerce",
    )
    data["average_quarterly_op_margin_pct"] = pd.to_numeric(
        data["value_fundamental_opm_pct"], errors="coerce",
    )
    data["normalization_adjustment_pct"] = pd.to_numeric(
        data["value_fundamental_adjustment_pct"], errors="coerce",
    )
    data["normalized_pop"] = data["market_cap"].div(data["normalized_op"].where(data["normalized_op"] > 0))
    minimum_average_quarterly_sales = int(config.get(
        "value_minimum_average_quarterly_sales", 50_000_000_000,
    ))
    minimum_average_quarterly_op_margin = float(config.get(
        "value_minimum_average_quarterly_op_margin_pct", 15.0,
    ))
    sales_qualified = (
        data["normalized_complete"]
        & data["average_quarterly_sales"].ge(minimum_average_quarterly_sales)
    )
    margin_qualified = (
        data["normalized_complete"]
        & data["average_quarterly_op_margin_pct"].ge(minimum_average_quarterly_op_margin)
    )
    valid_multiple = (
        data["normalized_pop"].replace([np.inf, -np.inf], np.nan).notna()
        & data["normalized_pop"].between(0.1, 300)
    )
    public_sector_excluded = public_sector_exclusion_mask(data)
    data["public_sector_excluded"] = public_sector_excluded
    valid = sales_qualified & margin_qualified & valid_multiple & ~public_sector_excluded
    minimum_peers = int(config.get("minimum_value_sector_peers", 2))
    stats = data[valid].groupby("sector")["normalized_pop"].agg(["median", "count"])
    data["sector_normalized_pop"] = data["sector"].map(stats["median"] if not stats.empty else {})
    data["normalized_peer_count"] = data["sector"].map(stats["count"] if not stats.empty else {}).fillna(0)
    sparse = data["normalized_peer_count"] < minimum_peers
    data.loc[sparse, "sector_normalized_pop"] = np.nan
    data["normalized_premium_pct"] = (data["normalized_pop"].div(data["sector_normalized_pop"]) - 1) * 100

    data["normalization_quality"] = pd.to_numeric(
        data["value_fundamental_quality"], errors="coerce",
    ).fillna(0).clip(0, 100)
    broad_sector = data["normalized_peer_count"] >= 5
    forecast_source = data["value_fundamental_forecast_available"].fillna(False).astype(bool)
    data["confidence"] = np.select(
        [data["normalized_complete"] & broad_sector & forecast_source,
         data["normalized_complete"] & broad_sector,
         data["normalized_complete"]],
        ["A", "B", "C"], default="D",
    )
    candidates = data[valid & data["sector_normalized_pop"].notna()].copy()
    candidates["absolute_value_score"] = absolute_multiple_score(candidates["normalized_pop"])
    candidates["sector_value_score"] = relative_discount_score(candidates["normalized_premium_pct"])
    candidates["value_score_before_confidence"] = (
        candidates["absolute_value_score"] * 0.35
        + candidates["sector_value_score"] * 0.35
        + candidates["normalization_quality"] * 0.30
    )
    # Missing consensus/guidance is not a penalty.  The source grade is shown
    # for audit, while a complete seasonal estimate receives the same weight.
    candidates["confidence_multiplier"] = 1.0
    finance_like, holding_like = finance_holding_masks(candidates)
    candidates["structure_multiplier"] = np.select(
        [finance_like, holding_like], [0.75, 0.80], default=1.00,
    )
    candidates["structure_warning"] = np.select(
        [finance_like, holding_like], ["금융업 P/OP 비교제한", "지주·연결실적 검토"], default="",
    )
    candidates["value_score"] = (
        candidates["value_score_before_confidence"]
        * candidates["confidence_multiplier"]
        * candidates["structure_multiplier"]
    )
    extreme_multiple = candidates["normalized_pop"] < 1
    candidates.loc[extreme_multiple, "value_score"] = candidates.loc[extreme_multiple, "value_score"].clip(upper=69)
    candidates.loc[extreme_multiple & candidates["structure_warning"].eq(""), "structure_warning"] = "1배 미만 배수 검증필요"
    ranked = candidates.sort_values(
        ["value_score", "normalized_premium_pct", "normalized_pop"],
        ascending=[False, True, True], na_position="last",
    ).copy()
    ranked["type_rank"] = np.arange(1, len(ranked) + 1)
    ranked["normalized_value_rank"] = ranked["normalized_premium_pct"].rank(
        method="min", ascending=True, na_option="keep",
    )
    selected = ranked.head(int(config["top_value_count"]))

    # The public split board also needs a genuinely absolute lens.  It keeps
    # the same financial prerequisites and structural cautions, but it does
    # not require sector peers and it never uses a sector median in scoring.
    absolute_candidates = data[valid].copy()
    absolute_candidates["absolute_value_score"] = absolute_multiple_score(
        absolute_candidates["normalized_pop"],
    )
    absolute_candidates["sector_value_score"] = np.nan
    absolute_candidates["value_score_before_confidence"] = (
        absolute_candidates["absolute_value_score"] * (35.0 / 65.0)
        + absolute_candidates["normalization_quality"] * (30.0 / 65.0)
    )
    absolute_candidates["confidence_multiplier"] = 1.0
    absolute_finance_like, absolute_holding_like = finance_holding_masks(absolute_candidates)
    absolute_candidates["structure_multiplier"] = np.select(
        [absolute_finance_like, absolute_holding_like], [0.75, 0.80], default=1.00,
    )
    absolute_candidates["structure_warning"] = np.select(
        [absolute_finance_like, absolute_holding_like],
        ["금융업 P/OP 비교제한", "지주·연결실적 검토"],
        default="",
    )
    absolute_candidates["value_score"] = (
        absolute_candidates["value_score_before_confidence"]
        * absolute_candidates["structure_multiplier"]
    )
    absolute_extreme = absolute_candidates["normalized_pop"] < 1
    absolute_candidates.loc[absolute_extreme, "value_score"] = absolute_candidates.loc[
        absolute_extreme, "value_score"
    ].clip(upper=69)
    absolute_candidates.loc[
        absolute_extreme & absolute_candidates["structure_warning"].eq(""),
        "structure_warning",
    ] = "1배 미만 배수 검증필요"
    absolute_minimum_score = float(config.get("absolute_value_min_score", 60.0))
    absolute_maximum_pop = float(config.get("absolute_value_max_pop", 15.0))
    absolute_candidates["absolute_eligible"] = (
        ~absolute_finance_like
        & ~absolute_holding_like
        & absolute_candidates["value_score"].ge(absolute_minimum_score)
        & absolute_candidates["normalized_pop"].le(absolute_maximum_pop)
    )
    absolute_ranked = absolute_candidates[absolute_candidates["absolute_eligible"]].sort_values(
        ["value_score", "normalized_pop"], ascending=[False, True], na_position="last",
    ).copy()
    absolute_ranked["type_rank"] = np.arange(1, len(absolute_ranked) + 1)

    def rounded(value):
        try:
            return round(float(value), 1) if np.isfinite(float(value)) else None
        except (TypeError, ValueError):
            return None

    def make_row(item, *, absolute=False):
        period_label = getattr(item, 'value_fundamental_period', None)
        period_label = period_label if isinstance(period_label, str) and period_label else f'{int(item.value_fundamental_year)}E'
        if absolute:
            normalized_result = (
                f"{period_label} 절대 P/OP {item.normalized_pop:.1f}배"
            )
        else:
            premium_label = "할인" if item.normalized_premium_pct < 0 else "프리미엄"
            normalized_result = (
                f"{period_label} 가치 {int(item.normalized_value_rank)}위"
                f"({abs(item.normalized_premium_pct):.1f}% {premium_label})"
            )
        return {
            "rank": int(item.type_rank), "typeRank": int(item.type_rank),
            "ticker": item.ticker, "name": item.name, "sector": item.sector,
            "valueScore": rounded(item.value_score),
            "normalizedPOP": rounded(item.normalized_pop),
            "sectorNormalizedPOP": None if absolute else rounded(item.sector_normalized_pop),
            "normalizedPremiumPct": None if absolute else rounded(item.normalized_premium_pct),
            "normalizationAdjustmentPct": rounded(item.normalization_adjustment_pct),
            "confidence": item.confidence,
            "normalizationSourceBadge": item.value_fundamental_source,
            "normalizedPeriod": str(item.value_fundamental_source_date)[:10]
            if pd.notna(item.value_fundamental_source_date) else None,
            "normalizedQuarterCount": 4,
            "normalizedPeerCount": int(item.normalized_peer_count),
            "normalizationQuality": rounded(item.normalization_quality),
            "averageQuarterlySales": rounded(item.average_quarterly_sales),
            "averageQuarterlyOperatingMarginPct": rounded(item.average_quarterly_op_margin_pct),
            "projectedAnnualSales": rounded(item.normalized_sales),
            "projectedAnnualOperatingProfit": rounded(item.normalized_op),
            "projectedOperatingMarginPct": rounded(item.average_quarterly_op_margin_pct),
            "fundamentalSource": item.value_fundamental_source,
            "fundamentalSourceDate": str(item.value_fundamental_source_date)[:10]
            if pd.notna(item.value_fundamental_source_date) else None,
            "fundamentalSourceUrl": item.value_fundamental_source_url
            if pd.notna(item.value_fundamental_source_url) else None,
            "fundamentalYear": int(item.value_fundamental_year),
            'fundamentalPeriod': getattr(item, 'value_fundamental_period', None),
            'forecastMethod': getattr(item, 'value_fundamental_forecast_method', None),
            'forecastMode': getattr(item, 'value_fundamental_forecast_mode', None),
            "seasonalityFallback": bool(item.value_fundamental_seasonality_used),
            "priorYearRole": item.value_fundamental_prior_year_role,
            "normalizedResult": normalized_result,
            "absoluteValueScore": rounded(item.absolute_value_score),
            "sectorValueScore": None if absolute else rounded(item.sector_value_score),
            "valueScoreBeforeConfidence": rounded(item.value_score_before_confidence),
            "confidenceMultiplier": round(float(item.confidence_multiplier), 2),
            "structureMultiplier": round(float(item.structure_multiplier), 2),
            "structureWarning": item.structure_warning,
            "valueMode": "absolute" if absolute else "sector-relative",
            "priceDate": str(item.price_date)[:10] if pd.notna(item.price_date) else None,
        }

    rows = [make_row(item) for item in selected.itertuples(index=False)]
    all_rows = [make_row(item) for item in ranked.itertuples(index=False)]
    absolute_rows = [
        make_row(item, absolute=True) for item in absolute_ranked.itertuples(index=False)
    ]
    score_map = {row["ticker"]: row["valueScore"] for row in all_rows}
    eligibility = [{
        "ticker": item.ticker, "name": item.name, "sector": item.sector,
        "eligible": item.ticker in score_map, "score": score_map.get(item.ticker),
        "priceDate": str(item.price_date)[:10] if pd.notna(item.price_date) else None,
        "reason": "가치 조건 통과" if item.ticker in score_map else (
            "가격·시가총액 없음" if not np.isfinite(item.market_cap) else
            "건설·바이오/제약 제외 업종" if item.public_sector_excluded else
            "향후 4분기 전망 불충분" if not item.normalized_complete else
            f"향후 4분기 분기평균 매출액 {minimum_average_quarterly_sales / 100_000_000:,.0f}억원 미만"
            if item.average_quarterly_sales < minimum_average_quarterly_sales else
            f"향후 4분기 예상 영업이익률 {minimum_average_quarterly_op_margin:g}% 미만"
            if item.average_quarterly_op_margin_pct < minimum_average_quarterly_op_margin else
            "당해연도 예상 영업이익 양수 아님/없음" if not np.isfinite(item.normalized_op) or item.normalized_op <= 0 else
            "비교 가능한 섹터 종목 부족" if not np.isfinite(item.sector_normalized_pop) else
            "가치 배수 허용 범위 밖"),
    } for item in data.itertuples(index=False)]
    candidate_count = int(len(ranked))
    price_dates = pd.to_datetime(data["price_date"], errors="coerce").dropna()
    price_basis = price_dates.max().strftime("%Y-%m-%d") if not price_dates.empty else None
    price_basis_text = f" · 가격 기준 {price_basis}" if price_basis else ""
    sales_floor_eok = minimum_average_quarterly_sales / 100_000_000
    forecast_count = int(data["value_fundamental_forecast_available"].fillna(False).sum())
    seasonal_count = int(data["value_fundamental_seasonality_used"].fillna(False).sum())
    fundamental_year = int(data["value_fundamental_year"].dropna().iloc[0])
    return {
        "status": (
            f"향후 4분기 분기평균 매출 {sales_floor_eok:,.0f}억원 이상 · "
            f"예상 영업이익률 {minimum_average_quarterly_op_margin:g}% 이상 · "
            f"미래가치 후보 {candidate_count}개 중 상위 {len(rows)}개{price_basis_text}"
        ),
        "method": (
            "최신 확정분기 다음 4분기 전망으로 기간을 이동하며 분기 전망 합산 또는 연간 전망 기간가중 추정을 구분 · "
            "최근 실제 4분기는 성장 비교 분모로만 사용 · 절대 저평가 35% + 섹터 상대 저평가 35% + "
            "최신 연속분기 이익품질 30% · 선조건·점수 비중 유지"
        ),
        "rows": rows,
        "_allRows": all_rows, "_absoluteRows": absolute_rows, "_eligibility": eligibility,
        "_meta": {"asOfDate": price_basis, "engineVersion": "future-value-2.0", "forwardEstimateUsed": True},
        "events": [{
            "name": "가치 엔진", "date": datetime.now(KST).strftime("%Y-%m-%d"),
            "event": (
                f"향후 4분기 전망 기준 분기평균 매출 {sales_floor_eok:,.0f}억원·영업이익률 "
                f"{minimum_average_quarterly_op_margin:g}% 선조건을 통과한 기업만 가치평가"
            ),
            "tone": "정보", "impact": "공식 가이던스·컨센서스 우선, 미제공 종목은 상반기 실제와 계절성으로 평가",
        }],
        "dataStatus": status | {
            "valueUniverseCount": len(data), "valueCandidateCount": candidate_count,
            "absoluteValueCandidateCount": len(absolute_rows),
            "absoluteValueMinimumScore": absolute_minimum_score,
            "absoluteValueMaximumPOP": absolute_maximum_pop,
            "absoluteValueExcludedFinanceHoldingCount": int(
                (absolute_finance_like | absolute_holding_like).sum()
            ),
            "publicSectorExcludedCount": int(public_sector_excluded.sum()),
            "minimumAverageQuarterlySales": minimum_average_quarterly_sales,
            "minimumAverageQuarterlyOperatingMarginPct": minimum_average_quarterly_op_margin,
            "averageQuarterlySalesQualifiedCount": int(sales_qualified.sum()),
            "averageQuarterlyOperatingMarginQualifiedCount": int(margin_qualified.sum()),
            "financialPrerequisiteQualifiedCount": int((sales_qualified & margin_qualified).sum()),
            "directQ2Count": int(data["direct_q2"].sum()),
            "normalizedCompleteCount": int(data["normalized_complete"].sum()),
            "forecastFundamentalCount": forecast_count,
            "seasonalityFallbackCount": seasonal_count,
            "fundamentalYear": fundamental_year,
            "priorYearAbsoluteValuesUsed": False,
            "priorYearSeasonalityOnly": True,
            "forwardEstimateUsed": True,
        },
    }


def build_value_board(fundamentals: pd.DataFrame, config: dict, status: dict,
                      prices: pd.DataFrame | None = None) -> dict:
    """Build current-year value rankings; growth evidence remains separate.

    The newest current-year consensus or official guidance supplies annual sales
    and profit.  If neither is available, verified Q1/Q2 results are extended
    with prior-year seasonality ratios only.
    """
    if fundamentals.empty:
        return {"status": f"가치 엔진 미갱신: {status.get('problem', '자료 없음')}",
                "rows": [], "_allRows": [], "_eligibility": [], "dataStatus": status}
    data = attach_listing_metadata(fundamentals, config)
    numeric_columns = (
        "sales_1y_growth", "op_1y_growth", "sales_current", "sales_previous", "op_current", "op_previous",
        "sales_quarter_current", "sales_quarter_previous", "op_quarter_current", "op_quarter_previous",
        "normalized_sales_q3", "normalized_sales_q4", "normalized_sales_q1", "normalized_sales_q2",
        "normalized_op_q3", "normalized_op_q4", "normalized_op_q1", "normalized_op_q2",
        "normalized_ttm_sales", "normalized_ttm_op", "normalized_quarter_count",
    )
    for column in numeric_columns:
        if column not in data:
            data[column] = np.nan
        data[column] = pd.to_numeric(data[column], errors="coerce")
    for column in ("quarter_as_of", "normalization_as_of"):
        if column not in data:
            data[column] = np.nan
    data["ticker"] = data["ticker"].astype(str).str.zfill(6)

    if prices is not None and not prices.empty:
        latest = prices.copy()
        latest["ticker"] = latest["ticker"].astype(str).str.zfill(6)
        latest = latest.sort_values("date").groupby("ticker").tail(1)
        keep = [column for column in ("ticker", "date", "close", "market_cap", "shares") if column in latest]
        latest = latest[keep].rename(columns={"date": "price_date", "close": "current_price"})
        data = data.merge(latest, on="ticker", how="left")
    else:
        data["price_date"], data["current_price"], data["market_cap"], data["shares"] = np.nan, np.nan, np.nan, np.nan
    for column in ("current_price", "market_cap", "shares"):
        if column not in data:
            data[column] = np.nan
        data[column] = pd.to_numeric(data[column], errors="coerce")

    data["direct_q2"] = data["sales_quarter_current"].notna() & data["op_quarter_current"].notna()
    if "quarter_value_verified" in data:
        quarter_verified = data["quarter_value_verified"].astype(str).str.lower().isin(["true", "1", "1.0"])
        data["direct_q2"] &= quarter_verified
    reports = data.get("report_code", pd.Series("11012", index=data.index)).astype(str)
    # Keep the historical half-year proxy where applicable; Q3/annual
    # cumulative totals cannot be divided by two and called a quarter.
    fallback_divisor = pd.Series(2.0, index=data.index)
    fallback_divisor.loc[reports.eq("11013")] = 1.0
    fallback_divisor.loc[reports.isin(["11014", "11011"])] = np.nan
    data["q2_sales"] = data["sales_quarter_current"].where(data["direct_q2"], data["sales_current"] / fallback_divisor)
    data["q2_op"] = data["op_quarter_current"].where(data["direct_q2"], data["op_current"] / fallback_divisor)
    data["q2_sales_previous"] = data["sales_quarter_previous"].where(
        data["sales_quarter_previous"].notna(), data["sales_previous"] / 2,
    )
    data["q2_op_previous"] = data["op_quarter_previous"].where(
        data["op_quarter_previous"].notna(), data["op_previous"] / 2,
    )
    data["q1_sales"] = data["sales_current"] - data["q2_sales"]
    data["q1_op"] = data["op_current"] - data["q2_op"]
    data["q2_margin"] = data["q2_op"].div(data["q2_sales"].replace(0, np.nan)) * 100
    data["q2_sales_growth"] = (data["q2_sales"].div(data["q2_sales_previous"].replace(0, np.nan)) - 1) * 100
    data["q2_op_growth"] = (data["q2_op"].div(data["q2_op_previous"].where(data["q2_op_previous"] > 0)) - 1) * 100

    # The value board stops at verified current/normalized profit.
    result = _build_current_value_board(data, config, status)
    if prices is not None and not prices.empty:
        accounted = {row["ticker"] for row in result["_eligibility"]}
        missing_financials = prices.sort_values("date").groupby("ticker").tail(1)
        for item in missing_financials[~missing_financials["ticker"].isin(accounted)].itertuples():
            result["_eligibility"].append({"ticker": item.ticker, "name": getattr(item, "name", item.ticker),
                                           "sector": getattr(item, "sector", None), "eligible": False,
                                           "score": None, "reason": "재무 원자료 없음",
                                           "priceDate": str(item.date)[:10]})
    return result

def entry_fundamental_scores(fundamentals: pd.DataFrame, candidate_tickers: set[str]) -> dict[str, dict]:
    """Score reported business quality for rotation candidates without forecasts."""
    if fundamentals.empty or not candidate_tickers:
        return {ticker: {"score": 0.0, "basis": "재무자료 없음"} for ticker in candidate_tickers}
    data = fundamentals.copy().drop_duplicates("ticker", keep="last")
    data = data[data["ticker"].isin(candidate_tickers)].copy()
    for column in ("sales_1y_growth", "op_1y_growth", "sales_current", "op_current", "op_previous"):
        data[column] = pd.to_numeric(data.get(column), errors="coerce")

    def percentile(values: pd.Series) -> pd.Series:
        numeric = pd.to_numeric(values, errors="coerce")
        return numeric.rank(pct=True).mul(100).where(numeric.notna(), 0.0)

    profitable = (data["sales_current"] > 0) & (data["op_current"] > 0)
    margin = data["op_current"].div(data["sales_current"].where(data["sales_current"] > 0))
    margin_score = percentile(margin.where(profitable).clip(-0.20, 0.40))
    sales_score = percentile(data["sales_1y_growth"].clip(-50, 150))
    continuing_profit = profitable & (data["op_previous"] > 0)
    op_score = percentile(data["op_1y_growth"].where(continuing_profit).clip(-100, 300))
    op_score = op_score.where(~(profitable & (data["op_previous"] <= 0)), 100.0)
    op_score = op_score.where(profitable, 0.0)

    quarter_columns = [f"normalized_op_q{quarter}" for quarter in (3, 4, 1, 2)]
    if all(column in data for column in quarter_columns):
        quarters = data[quarter_columns].apply(pd.to_numeric, errors="coerce")
        quality_score = quarters.gt(0).sum(axis=1).div(4).mul(70)
        quality_score += quarters.notna().sum(axis=1).div(4).mul(30)
    else:
        quality_score = profitable.astype(float).mul(50)
    data["entry_fundamental_score"] = (
        margin_score * 0.35 + op_score * 0.30 + sales_score * 0.20 + quality_score * 0.15
    ).clip(0, 100)
    data["entry_fundamental_basis"] = np.where(
        profitable, "영업이익률·영업이익성장·매출성장·분기흑자", "적자 또는 불완전 재무",
    )
    scores = {
        row.ticker: {"score": round(float(row.entry_fundamental_score), 1),
                     "basis": row.entry_fundamental_basis}
        for row in data.itertuples()
    }
    for ticker in candidate_tickers:
        scores.setdefault(ticker, {"score": 0.0, "basis": "재무자료 없음"})
    return scores


def reported_financial_prerequisites(fundamentals: pd.DataFrame, minimum_average_sales: float,
                                     minimum_average_margin_pct: float) -> dict[str, dict]:
    """Evaluate the shared four-quarter hard filter without changing project scores."""
    if fundamentals.empty:
        return {}
    data = fundamentals.copy().drop_duplicates("ticker", keep="last")
    data["ticker"] = data["ticker"].astype(str).str.zfill(6)
    data = add_four_quarter_metrics(data)
    data["financial_prerequisite_eligible"] = (
        data["reported_four_quarter_complete"]
        & data["average_quarterly_sales"].ge(minimum_average_sales)
        & data["average_quarterly_op_margin_pct"].ge(minimum_average_margin_pct)
    )
    return {
        item.ticker: {
            "eligible": bool(item.financial_prerequisite_eligible),
            "complete": bool(item.reported_four_quarter_complete),
            "averageQuarterlySales": (
                float(item.average_quarterly_sales) if np.isfinite(item.average_quarterly_sales) else None
            ),
            "averageQuarterlyOperatingMarginPct": (
                float(item.average_quarterly_op_margin_pct)
                if np.isfinite(item.average_quarterly_op_margin_pct) else None
            ),
        }
        for item in data.itertuples(index=False)
    }


def build_entry_board(prices: pd.DataFrame, all_sectors: list[dict], fundamentals: pd.DataFrame,
                      config: dict) -> dict:
    """Select only immediately actionable or near-entry stocks from the entire universe."""
    stock_data, _ = build_daily_features(prices)
    latest_date = stock_data["date"].max()
    current = stock_data[stock_data["date"].eq(latest_date)].copy()
    latest_universe = current[["ticker", "name", "sector"]].copy()
    sectors = pd.DataFrame(all_sectors).set_index("name")
    current = current[current["sector"].isin(sectors.index)].copy()
    for field in ("stage", "rotationType", "riskGauge", "score", "raw_ret3", "raw_ret5"):
        current[f"sector_{field}"] = current["sector"].map(sectors[field])
    minimum_daily_turnover = int(config["minimum_daily_turnover"])
    minimum_average_sales = float(config.get("selection_minimum_average_quarterly_sales", 50_000_000_000))
    minimum_average_margin = float(config.get("selection_minimum_average_quarterly_op_margin_pct", 15.0))
    financial_profiles = reported_financial_prerequisites(
        fundamentals, minimum_average_sales, minimum_average_margin,
    )
    financial_eligible_tickers = {
        ticker for ticker, profile in financial_profiles.items() if profile["eligible"]
    }
    rotation_pool = rotation_rows(
        stock_data, pd.DataFrame(all_sectors), int(prices["ticker"].nunique()), sector_cap=None,
        minimum_daily_turnover=minimum_daily_turnover,
        eligible_tickers=financial_eligible_tickers,
    )
    rotation_map = {row["ticker"]: float(row["stockEntryScore"]) for row in rotation_pool}
    current["rotation_raw_score"] = current["ticker"].map(rotation_map)
    current["rotation_score"] = current["rotation_raw_score"].rank(pct=True).mul(100).fillna(0)
    fundamental_map_for_entry = entry_fundamental_scores(fundamentals, set(rotation_map))
    current["fundamental_score"] = current["ticker"].map(
        {ticker: value["score"] for ticker, value in fundamental_map_for_entry.items()}
    ).fillna(0)
    current["fundamental_basis"] = current["ticker"].map(
        {ticker: value["basis"] for ticker, value in fundamental_map_for_entry.items()}
    ).fillna("재무자료 없음")
    current["financial_eligible"] = current["ticker"].map(
        {ticker: value["eligible"] for ticker, value in financial_profiles.items()}
    ).fillna(False)
    current["average_quarterly_sales"] = current["ticker"].map(
        {ticker: value["averageQuarterlySales"] for ticker, value in financial_profiles.items()}
    )
    current["average_quarterly_op_margin_pct"] = current["ticker"].map(
        {ticker: value["averageQuarterlyOperatingMarginPct"] for ticker, value in financial_profiles.items()}
    )
    current["excess3"] = current["ret3"] - current["sector_raw_ret3"]
    current["overheated"] = (current["ret1"] > .10) | (current["ret3"] > .15) | (current["ret5"] > .25)
    current["zone_low"] = np.minimum(current["ma5"], current["ma20"]) - current["atr14"] * .25
    current["zone_high"] = np.maximum(current["ma5"], current["ma20"]) + current["atr14"] * .35
    current["distance"] = np.where(
        current["close"] < current["zone_low"], current["zone_low"] / current["close"] - 1,
        np.where(current["close"] > current["zone_high"], current["close"] / current["zone_high"] - 1, 0),
    )
    current["trend_ok"] = (current["ma5"] >= current["ma20"] * .98) & (current["close"] >= current["ma20"] * .96)
    current["confirm"] = (current["ret1"] > 0) & (current["close"] >= current["ma5"]) & (current["volume_ratio"] >= .85)
    allowed = ~current["sector_stage"].isin(["⑥후반", "X조기이탈", "X종료"])
    liquid = current["value"] >= minimum_daily_turnover
    in_rotation_pool = current["rotation_raw_score"].notna()
    valid = (
        current["financial_eligible"] & in_rotation_pool & allowed & liquid
        & current["trend_ok"] & ~current["overheated"] & current["ret5"].notna()
    )
    current["entryState"] = ""
    inside = current["distance"].eq(0)
    current.loc[valid & inside & current["confirm"], "entryState"] = "진입가능"
    current.loc[valid & current["entryState"].eq("") & (current["distance"] <= .03), "entryState"] = "곧진입"
    eligibility_map = {item.ticker: {
        "ticker": item.ticker, "name": item.name, "sector": item.sector,
        "eligible": bool(item.entryState), "entryState": item.entryState or None,
        "priceDate": latest_date.strftime("%Y-%m-%d"),
        "reason": "진입 조건 통과" if item.entryState else (
            "확정 4개 분기 재무 없음" if item.ticker not in financial_profiles or not financial_profiles[item.ticker]["complete"] else
            f"4분기 평균 매출액 {minimum_average_sales / 100_000_000:,.0f}억원 미만"
            if item.average_quarterly_sales < minimum_average_sales else
            f"분기 영업이익률 4개 평균 {minimum_average_margin:g}% 미만"
            if item.average_quarterly_op_margin_pct < minimum_average_margin else
            "순환 후보 조건 미충족" if pd.isna(item.rotation_raw_score) else
            "과열" if item.overheated else "거래대금 부족" if item.value < minimum_daily_turnover else
            "추세 조건 미충족" if not item.trend_ok else "진입 거리·순환 단계·가격 이력 조건 미충족"),
    } for item in current.itertuples()}
    for item in latest_universe.itertuples():
        eligibility_map.setdefault(item.ticker, {"ticker": item.ticker, "name": item.name, "sector": item.sector,
                                               "eligible": False, "score": None, "reason": "섹터 분석 조건 미충족",
                                               "priceDate": latest_date.strftime("%Y-%m-%d")})
    current = current[current["entryState"].ne("")].copy()
    current["entry_score"] = current["rotation_score"] * 0.50 + current["fundamental_score"] * 0.50
    current["entry_priority"] = current["entryState"].map({"진입가능": 0, "곧진입": 1})
    current = current.sort_values(["entry_score", "entry_priority", "value"], ascending=[False, True, False])
    fundamental_map = fundamentals.set_index("ticker") if not fundamentals.empty else pd.DataFrame()
    rows = []
    for rank, item in enumerate(current.itertuples(), 1):
        relation = "선행" if item.excess3 >= .015 else "후행" if item.excess3 <= -.015 else "동행"
        if item.sector_stage == "⑤재반등":
            signal = "재반등 진입"
        elif item.sector_stage == "④눌림":
            signal = "눌림 반등" if item.confirm else "진입가격 접근 중"
        elif pd.notna(item.high20_prev) and item.close >= item.high20_prev * .98:
            signal = "돌파 후 지지"
        else:
            signal = "1차 분할진입" if item.entryState == "진입가능" else "진입가격 접근 중"
        invalidation = min(item.zone_low, item.ma20) - item.atr14 * .7
        stop_pct = (invalidation / item.close - 1) * 100
        growth = consensus = value_text = "자료없음"
        consensus_date = None
        if not fundamentals.empty and item.ticker in fundamental_map.index:
            f = fundamental_map.loc[item.ticker]
            op_growth = pd.to_numeric(f.get("op_1y_growth"), errors="coerce")
            if pd.notna(op_growth) and np.isfinite(float(op_growth)):
                growth_basis = str(f.get("op_growth_basis", ""))
                if growth_basis == "흑자전환" or float(op_growth) >= 900:
                    growth = "흑자전환"
                elif growth_basis == "적자전환" or float(op_growth) <= -900:
                    growth = "적자전환"
                else:
                    growth = f"{float(op_growth):+.1f}%"
            revision_20d = pd.to_numeric(f.get("consensus_change_20d"), errors="coerce")
            consensus_as_of = f.get("consensus_as_of")
            has_consensus = pd.notna(consensus_as_of)
            if pd.notna(revision_20d) and np.isfinite(float(revision_20d)):
                consensus = f"20일 {float(revision_20d):+.1f}%"
            elif has_consensus:
                consensus = "변경이력 없음"
            forward_pe = pd.to_numeric(f.get("forward_pe"), errors="coerce")
            sector_values = pd.to_numeric(
                fundamentals.loc[fundamentals["sector"].eq(item.sector), "forward_pe"], errors="coerce"
            ).replace([np.inf, -np.inf], np.nan).dropna()
            sector_median = float(sector_values.median()) if not sector_values.empty else np.nan
            if pd.notna(forward_pe) and np.isfinite(float(forward_pe)):
                peer_text = f"{sector_median:.1f}배" if np.isfinite(sector_median) else "자료없음"
                value_text = f"예상PER {float(forward_pe):.1f}배 / 섹터 {peer_text}"
            consensus_date = str(consensus_as_of)[:10] if has_consensus else None
        rows.append({
            "rank": rank, "ticker": item.ticker, "name": item.name, "sector": item.sector,
            "entryState": item.entryState, "signal": signal, "currentPrice": int(round(item.close)),
            "entryZone": f"{int(round(item.zone_low)):,}~{int(round(item.zone_high)):,}원",
            "confirmation": "당일 상승·5일선 회복·거래량 20일 평균 85% 이상",
            "invalidationPrice": int(round(invalidation)), "stopPct": round(float(stop_pct), 1),
            "relation": relation, "marketState": f"{item.sector_rotationType} · {item.sector_stage}",
            "growth1Y": growth, "consensus": consensus, "consensusDate": consensus_date,
            "valueMultiple": value_text, "entryScore": round(float(item.entry_score), 1),
            "rotationScore": round(float(item.rotation_score), 1),
            "fundamentalScore": round(float(item.fundamental_score), 1),
            "fundamentalBasis": item.fundamental_basis,
            "averageQuarterlySales": round(float(item.average_quarterly_sales), 1),
            "averageQuarterlyOperatingMarginPct": round(float(item.average_quarterly_op_margin_pct), 1),
            "priceDate": latest_date.strftime("%Y-%m-%d"),
            "reason": (
                f"순환 50% {float(item.rotation_score):.1f}점 · "
                f"펀더멘털 50% {float(item.fundamental_score):.1f}점 · {item.fundamental_basis}"
            ),
        })
    all_rows = rows
    shown, sector_counts = [], {}
    for row in all_rows:
        eligibility_map[row["ticker"]]["score"] = row["entryScore"]
        count = sector_counts.get(row["sector"], 0)
        if count < 4 and len(shown) < int(config["top_entry_count"]):
            shown.append(row | {"rank": len(shown) + 1})
            sector_counts[row["sector"]] = count + 1
    for record in eligibility_map.values():
        record.setdefault("score", None)
    return {"status": (
                f"4분기 평균 매출 {minimum_average_sales / 100_000_000:,.0f}억원·"
                f"분기 영업이익률 평균 {minimum_average_margin:g}% 선조건 후 "
                f"전체 {prices['ticker'].nunique():,}종목에서 진입가능/곧진입만 선별 · 기준일 {latest_date:%Y-%m-%d}"
            ),
            "rows": shown, "_allRows": all_rows, "_eligibility": list(eligibility_map.values()),
            "_meta": {"asOfDate": latest_date.strftime("%Y-%m-%d"), "engineVersion": "entry-1.1"},
            "selectionRule": (
                f"확정 4분기 평균 매출 {minimum_average_sales / 100_000_000:,.0f}억원 이상 및 "
                f"분기별 영업이익률 단순평균 {minimum_average_margin:g}% 이상을 선조건으로 적용, "
                "순환 후보군에서 순환점수 50% + 펀더멘털점수 50%로 순위, "
                f"일 거래대금 {minimum_daily_turnover / 100_000_000:.0f}억원 이상, "
                "과열·후반·종료 제외, 추세 유지, 진입구간 안 또는 3% 이내"
            )}


def run_engine(prices: pd.DataFrame, config: dict, source_name: str,
               fundamentals: pd.DataFrame | None = None) -> dict:
    """Build a sector-only rotation board from persistent 5/10/20-day trends."""
    overrides = read_overrides(config["sector_overrides_file"])
    if overrides:
        prices["sector"] = prices.apply(lambda row: overrides.get(row["ticker"], row["sector"]), axis=1)
    stock_data, sector_daily = build_daily_features(prices)
    history = composite_history(sector_daily, config["rotation_weights"])
    latest_date = history["date"].max()
    eligible = history.groupby("sector")["members"].max()
    eligible = eligible[eligible >= int(config["minimum_sector_members"])].index
    history = history[history["sector"].isin(eligible)].copy()

    history["dailyRank"] = history.groupby("date")["composite"].rank(
        method="min", ascending=False,
    )
    top_rank = int(config.get("rotation_persistence_top_rank", 20))
    history["topRankFlag"] = history["dailyRank"].le(top_rank).astype(int)
    history["score5"] = history.groupby("sector")["composite"].transform(
        lambda values: values.rolling(5, min_periods=3).mean(),
    )
    history["score10"] = history.groupby("sector")["composite"].transform(
        lambda values: values.rolling(10, min_periods=5).mean(),
    )
    history["score20"] = history.groupby("sector")["composite"].transform(
        lambda values: values.rolling(20, min_periods=10).mean(),
    )
    history["top20Days10"] = history.groupby("sector")["topRankFlag"].transform(
        lambda values: values.rolling(10, min_periods=1).sum(),
    )
    trend_weights = config["rotation_trend_weights"]
    history["trendBaseScore"] = 100 * (
        history["score5"] * float(trend_weights["score5"])
        + history["score10"] * float(trend_weights["score10"])
        + history["score20"] * float(trend_weights["score20"])
    )
    history["persistenceAdjustment"] = np.select(
        [history["top20Days10"].ge(7), history["top20Days10"].le(3)],
        [5.0, -5.0],
        default=0.0,
    )
    history["trendScore"] = (
        history["trendBaseScore"] + history["persistenceAdjustment"]
    ).clip(0, 100)

    trend_threshold = float(config.get("rotation_trend_min_score", 58.0))
    results = []
    for sector, group in history.groupby("sector"):
        group = group.sort_values("date").reset_index(drop=True)
        latest = group.iloc[-1]
        previous = group.iloc[-2] if len(group) > 1 else latest
        start = infer_start(
            group, int(config["rotation_scan_min_days"]), int(config["rotation_scan_max_days"]),
        )
        elapsed = int((group["date"] >= start).sum())
        completed = [
            length for length in episode_lengths(group.iloc[:-1], include_open=False) if length >= 3
        ]
        avg_cycle = (
            int(round(float(np.median(completed))))
            if len(completed) >= 2 else int(config["default_cycle_days"])
        )
        avg_cycle = max(10, min(40, avg_cycle))
        sector_prices = stock_data[
            (stock_data["sector"].eq(sector)) & (stock_data["date"] >= start)
        ]
        sector_curve = sector_prices.groupby("date")["close"].mean()
        drawdown = (
            float(1 - sector_curve.iloc[-1] / sector_curve.max())
            if not sector_curve.empty else 0.0
        )
        stage, short_stage = classify_stage(latest, previous, elapsed, avg_cycle, drawdown)
        leader_led = latest["leader_strength"] >= 0.025 and latest["breadth"] < 0.58
        diffusion = latest["breadth"] >= 0.58 and latest["turnover_change"] > -0.05
        rotation_type = (
            "확산형+선도주" if leader_led and diffusion
            else "선도주 견인형" if leader_led
            else "확산형" if diffusion
            else "혼합/관찰"
        )
        concentration_risk = 18 if leader_led else 4
        risk = bounded(
            min(35, elapsed / max(avg_cycle, 1) * 35)
            + min(30, drawdown * 250)
            + concentration_risk
            + (18 if latest["rs3"] < 0 else 0)
        )
        position = bounded(elapsed / max(avg_cycle, 1) * 100)
        recent_trend = group["trendScore"].dropna()
        confirmed = (
            len(recent_trend) >= 2
            and bool(recent_trend.tail(2).ge(trend_threshold).all())
            and bool(group["rs5"].tail(2).gt(0).all())
        )
        weakening = (
            len(recent_trend) >= 4
            and bool(recent_trend.tail(4).diff().dropna().lt(0).all())
        )
        breadth_falling = latest["breadth"] < previous["breadth"]
        if latest["rs5"] <= 0 and breadth_falling:
            trend_state = "이탈검토"
        elif weakening:
            trend_state = "추세약화"
        elif confirmed and int(latest["top20Days10"]) >= 7:
            trend_state = "추세유지"
        elif confirmed:
            trend_state = "추세확인"
        elif float(latest["composite"] * 100) >= trend_threshold:
            trend_state = "신규포착"
        else:
            trend_state = "관찰"

        if trend_state in {"추세확인", "추세유지"} and stage in {"②확산", "③주도"}:
            entry_fit = "추세확인"
        elif trend_state == "신규포착":
            entry_fit = "확인대기"
        elif trend_state == "추세약화":
            entry_fit = "추세약화"
        elif trend_state == "이탈검토" or stage in {"X조기이탈", "X종료"}:
            entry_fit = "이탈검토"
        elif stage == "⑥후반":
            entry_fit = "추격주의"
        else:
            entry_fit = "관찰"

        slope3 = (
            float(recent_trend.iloc[-1] - recent_trend.iloc[-4])
            if len(recent_trend) >= 4 else 0.0
        )
        results.append({
            "name": sector,
            "stage": stage,
            "stageLabel": short_stage,
            "rotationType": rotation_type,
            "score": round(float(latest["trendScore"]), 1),
            "trendScore": round(float(latest["trendScore"]), 1),
            "todayScore": round(float(latest["composite"] * 100), 1),
            "score5": round(float(latest["score5"] * 100), 1),
            "score10": round(float(latest["score10"] * 100), 1),
            "score20": round(float(latest["score20"] * 100), 1),
            "trendSlope3": round(slope3, 1),
            "top20Days10": int(latest["top20Days10"]),
            "persistenceAdjustment": round(float(latest["persistenceAdjustment"]), 1),
            "trendState": trend_state,
            "entryScore": round(float(latest["trendScore"]), 1),
            "entryFit": entry_fit,
            "rs1Pct": round(float(latest["rs1"] * 100), 2),
            "rs3Pct": round(float(latest["rs3"] * 100), 2),
            "rs5Pct": round(float(latest["rs5"] * 100), 2),
            "turnoverChangePct": round(float(latest["turnover_change"] * 100), 1),
            "advanceRatioPct": round(float(latest["breadth"] * 100), 1),
            "leaderStrengthPct": round(float(latest["leader_strength"] * 100), 2),
            "rotationStartDate": pd.Timestamp(start).strftime("%Y-%m-%d"),
            "averageCycleDays": avg_cycle,
            "elapsedBusinessDays": elapsed,
            "positionPct": round(position, 1),
            "riskGauge": round(risk, 1),
            "memberCount": int(latest["members"]),
            "drawdownPct": round(drawdown * 100, 2),
            "raw_ret3": float(latest["ret3"]),
            "raw_ret5": float(latest["ret5"]),
        })

    sector_results = pd.DataFrame(results).sort_values(
        ["trendScore", "top20Days10", "rs5Pct"],
        ascending=False,
    ).reset_index(drop=True)
    sector_results["rank"] = np.arange(1, len(sector_results) + 1)
    public_minimum = float(config.get("rotation_public_min_score", 55.0))
    public_sector_excluded = public_sector_exclusion_mask(
        sector_results.rename(columns={"name": "sector"})
    )
    public = sector_results[
        sector_results["trendScore"].ge(public_minimum)
        & sector_results["rs5Pct"].gt(0)
        & ~sector_results["trendState"].eq("이탈검토")
        & ~sector_results["stage"].isin(["X조기이탈", "X종료"])
        & ~public_sector_excluded
    ].head(10).copy()
    public["rank"] = np.arange(1, len(public) + 1)
    public_sectors = public.drop(columns=["raw_ret3", "raw_ret5"]).to_dict("records")
    stage_counts = public["stage"].value_counts().to_dict()
    status = (
        f"전체시장 섹터 추세: KOSPI+KOSDAQ {prices['ticker'].nunique():,}종목, "
        f"{len(sector_results):,}개 섹터 분석. 기준일 {latest_date:%Y-%m-%d}. "
        "종목을 추천하지 않고 5·10·20일 순환 강도와 최근 10일 지속성만 표시합니다."
    )
    result = {
        "status": status,
        "projectType": "rotation-sector-trend",
        "ruleVersion": "rotation-sector-trend-4.0",
        "engine": {
            "version": "4.0.0",
            "generatedAtKST": datetime.now(KST).isoformat(timespec="seconds"),
            "asOfDate": latest_date.strftime("%Y-%m-%d"),
            "source": source_name,
            "universe": ["KOSPI", "KOSDAQ"],
            "stockCount": int(prices["ticker"].nunique()),
            "sectorCount": int(len(sector_results)),
            "lookbackTradingDays": int(prices["date"].nunique()),
            "trendWeights": trend_weights,
            "trendMinimumScore": trend_threshold,
            "publicMinimumScore": public_minimum,
            "persistenceWindowTradingDays": 10,
            "persistenceTopRank": top_rank,
            "startDateScanBusinessDays": [
                int(config["rotation_scan_min_days"]),
                int(config["rotation_scan_max_days"]),
            ],
        },
        "sectors": public_sectors,
        "rows": [],
        "watchCandidates": [],
        "events": [{
            "name": "전체시장 섹터 추세 엔진",
            "date": latest_date.strftime("%Y-%m-%d"),
            "event": (
                f"{prices['ticker'].nunique():,}종목을 이용해 섹터별 5·10·20일 순환 강도와 "
                "최근 10일 상위권 지속성을 계산"
            ),
            "tone": "정보",
            "impact": "종목 추천 없이 섹터 추세와 과열·약화 상태만 표시",
        }],
        "stageCounts": stage_counts,
    }
    result["_allSectors"] = sector_results.to_dict("records")
    result["_legacyEntryRows"] = []
    result["_allRows"] = []
    result["_eligibility"] = []
    result["_meta"] = {
        "asOfDate": latest_date.strftime("%Y-%m-%d"),
        "engineVersion": "rotation-sector-trend-4.0",
    }
    return result


def write_outputs(p1: dict, p11: dict, p2: dict, report: dict, config: dict) -> tuple[Path, Path, Path]:
    output_dir: Path = config["output_dir"]
    output_dir.mkdir(parents=True, exist_ok=True)
    p11_path = output_dir / "p11.test.json"
    data_path = output_dir / "data.test.json"
    report_path = output_dir / "collection_report.test.json"
    def public(value):
        if isinstance(value, dict):
            return {key: public(item) for key, item in value.items() if not key.startswith("_")}
        if isinstance(value, list):
            return [public(item) for item in value]
        return value
    full_candidates = {"schemaVersion": 1, "generatedAtKST": datetime.now(KST).isoformat(timespec="seconds"),
                       "asOfDate": report.get("latestPriceDate"), "sections": {}}
    for key, section in (("p1", p1), ("p11", p11), ("p2", p2)):
        full_candidates["sections"][key] = {"rows": section.get("_allRows", []),
                                             "eligibility": section.get("_eligibility", []),
                                             "meta": section.get("_meta", {}),
                                             "sectors": section.get("_allSectors", [])}
    (output_dir / "full_candidates.json").write_text(json.dumps(full_candidates, ensure_ascii=False, indent=2), encoding="utf-8")
    public_p11 = public(p11)
    p11_path.write_text(json.dumps({"p11": public_p11}, ensure_ascii=False, indent=2), encoding="utf-8")
    base_path: Path = config["base_data_file"]
    if base_path.exists():
        board = json.loads(base_path.read_text(encoding="utf-8-sig"))
    else:
        board = {"meta": {"title": "주식 허브 테스트"}}
    board.setdefault("meta", {})
    board["meta"]["updatedKST"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    board["meta"]["masterBasis"] = f"{report.get('latestPriceDate', '기준일 미확인')} KRX 마감 전체시장 엔진"
    board["meta"]["note"] = "순환은 진입 최소조건 통과 종목만 표시합니다. 전체시장 순환 강도는 별도 상위 10개입니다."
    board["meta"]["sourceSummary"] = (
        f"가격 {report.get('source', '자료원 미확인')} · 커버리지 {float(report.get('latestCoverageRatio', 0)):.2%} · "
        f"컨센서스 {report.get('fundamentals', {}).get('status', '상태 미확인')}"
    )
    board["p1"], board["p11"] = {"retired": True, "rows": [], "status": "순환으로 통합"}, public_p11
    if p2.get("rows"):
        board["p2"] = public(p2)
    else:
        retained = board.get("p2", {"rows": []})
        previous_status = retained.get("status", "기존 검증값")
        retained["status"] = f"{p2.get('status', '가치 엔진 미갱신')} · 기존 검증값 유지: {previous_status}"
        retained["dataStatus"] = p2.get("dataStatus", {})
        board["p2"] = retained
    board.pop("p12", None)
    data_path.write_text(json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    missing_path = output_dir / "missing_stocks.test.json"
    missing_path.write_text(json.dumps({"asOfDate": report.get("latestPriceDate"),
                                        "stocks": report.get("missingStocks", [])},
                                       ensure_ascii=False, indent=2), encoding="utf-8")
    return p11_path, data_path, report_path


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="KOSPI+KOSDAQ whole-market rotation screener")
    parser.add_argument("--config", type=Path, help="JSON configuration file")
    parser.add_argument("--mode", choices=["live", "sample"], help="override configuration mode")
    return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config, args.mode)
        base_path: Path = config["base_data_file"]
        before = sha256(base_path) if base_path.exists() else None
        log(f"mode={config['mode']}; loading KOSPI+KOSDAQ market data")
        loader = MarketDataLoader(config)
        prices, source = loader.load()
        prices, market_snapshot_status = attach_market_snapshot(prices, config)
        log(f"loaded {prices['ticker'].nunique():,} stocks, {prices['date'].nunique()} trading days from {source}")
        fundamentals, fundamental_status = load_fundamentals(prices, config)
        p11 = run_engine(prices, config, source, fundamentals)
        p1 = build_entry_board(prices, p11["_allSectors"], fundamentals, config)
        p2 = build_value_board(fundamentals, config, fundamental_status, prices)
        report = dict(loader.report)
        report["fundamentals"] = fundamental_status
        report["marketSnapshot"] = market_snapshot_status
        report["recoveryPolicy"] = [
            "누락 종목만 재시도", "대체 가격원 사용", "1영업일 이내 캐시로 빈칸만 보완",
            "미분류 재매핑", "실패 영역은 기준일과 실패 사유 표시", "다음 실행에서 자동 재시도",
        ]
        p11_path, data_path, report_path = write_outputs(p1, p11, p2, report, config)
        after = sha256(base_path) if base_path.exists() else None
        if before != after:
            raise RuntimeError("safety check failed: base data.json changed")
        log(f"p11 output: {p11_path}")
        log(f"board test output: {data_path}")
        log(f"collection report: {report_path}")
        log("safety check: original data.json unchanged")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
