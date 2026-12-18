"""Join broker forecasts and official company guidance to reported fundamentals.

The selected current/next-year values retain their source, date and URL so the
value-growth board can use the newest verified forecast without losing audit
provenance.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import re
from pathlib import Path

import numpy as np
import pandas as pd


KST = timezone(timedelta(hours=9))
USABLE_STATUSES = {"유효 컨센서스", "참고 컨센서스", "개별 추정치", "외부 집계 컨센서스"}


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _read(path, default):
    path = Path(path)
    return json.loads(path.read_text("utf-8-sig")) if path.exists() else default


def _period_year(value):
    match = re.fullmatch(r"(20\d{2})(?:FY)?", str(value or ""))
    return int(match.group(1)) if match else None


def _source_url(row):
    estimates = row.get("estimates") or []
    estimates = sorted(estimates, key=lambda item: item.get("reportDate") or "", reverse=True)
    return next((item.get("sourceUrl") for item in estimates
                 if str(item.get("sourceUrl") or "").startswith("https://")), None)


def _date_value(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return date.min


def _forecast_point(row):
    return {
        "sales": _number(row.get("salesMedianKrw100m")),
        "op": _number(row.get("operatingProfitMedianKrw100m")),
        "date": row.get("latestReportDate"),
        "url": _source_url(row),
        "status": row.get("status"),
        "confidence": 1.0,
        "source": row.get('source') or ("FnGuide 공개 집계" if row.get("status") == "외부 집계 컨센서스" else "증권사 리포트"),
        "guidance": False, "guidance_selected": False, "consensus_selected": True,
        "verified_at": row.get('lastVerifiedAt') or row.get('verifiedAt'),
        "fetch_status": row.get('fetchStatus') or '이전 검증값',
    }


def _guidance_point(row):
    def eok(item):
        value = _number((item or {}).get("mid"))
        return value / 100_000_000 if value is not None else None
    return {
        "sales": eok(row.get("sales")), "op": eok(row.get("operating_profit")),
        "date": row.get("published_at"), "url": row.get("source_url"),
        "status": "회사 공식 가이던스", "confidence": 1.0,
        "source": "회사 공식 가이던스", "guidance": True,
        "guidance_selected": True, "consensus_selected": False,
        "verified_at": row.get('verified_at') or row.get('fetched_at') or row.get('collected_at'),
        "fetch_status": row.get('fetch_status'),
    }


def _overlay(base, official):
    if not base:
        result = dict(official)
        result.update(guidance_available=True, guidance_selected=True,
                      guidance_date=official.get("date"), guidance_url=official.get("url"),
                      selection_reason="외부 전망 없음 · 공식 가이던스 사용")
        return result

    # Choose the newest disclosed value for each metric.  Guidance wins on the
    # same date because it is the company's direct disclosure.
    result = dict(base)
    guidance_selected = False
    consensus_selected = False
    official_is_newer = _date_value(official.get("date")) >= _date_value(base.get("date"))
    selected_dates = []
    selected_verifications = []
    for key in ("sales", "op"):
        if official.get(key) is not None and (base.get(key) is None or official_is_newer):
            result[key] = official[key]
            guidance_selected = True
            selected_dates.append(official.get("date"))
            selected_verifications.append(official.get('verified_at'))
        elif base.get(key) is not None:
            consensus_selected = True
            selected_dates.append(base.get("date"))
            selected_verifications.append(base.get('verified_at'))
    result.update(guidance=guidance_selected, guidance_available=True,
                  guidance_selected=guidance_selected,
                  consensus_selected=consensus_selected,
                  guidance_date=official.get("date"), guidance_url=official.get("url"),
                  guidance_basis="consolidated")
    if guidance_selected and consensus_selected:
        result["source"] = base.get("source", "외부 전망") + " + 회사 공식 가이던스 보충"
        result["status"] = f"{base.get('status')} + 회사 공식 가이던스"
        result["selection_reason"] = "항목별 최신 발표값 사용"
    elif guidance_selected:
        result["source"] = "회사 공식 가이던스"
        result["status"] = "회사 공식 가이던스"
        result["url"] = official.get("url")
        result["selection_reason"] = "컨센서스보다 최신인 회사 공식 가이던스 사용"
    else:
        result["selection_reason"] = "가이던스보다 최신인 컨센서스 사용"
    result["date"] = max(filter(None, selected_dates), default=None)
    result['verified_at'] = max(filter(None, selected_verifications), default=None)
    return result


def integrate_forecasts(fundamentals: pd.DataFrame, forecast_rows: list[dict],
                        guidance_rows: list[dict], *, today: date | None = None,
                        fetched_at: str | None = None) -> tuple[pd.DataFrame, dict]:
    """Return an enriched copy and an auditable integration status.

    Only annual current/next-year pairs produce growth evidence.  Disagreement
    rows are retained in the collector audit but are never admitted here.
    For each metric, the newest value between the latest broker consensus and
    consolidated annual guidance is selected without score weighting.
    """
    today = today or datetime.now(KST).date()
    fetched_at = fetched_at or datetime.now(KST).isoformat(timespec="seconds")
    current_year, next_year = today.year, today.year + 1
    annual, rejected = {}, []
    for raw in forecast_rows or []:
        year = _period_year(raw.get("period"))
        if raw.get("scope") != "annual" or year not in (current_year, next_year):
            continue
        ticker = str(raw.get("ticker") or "").zfill(6)
        if not re.fullmatch(r"\d{6}", ticker) or raw.get("status") not in USABLE_STATUSES:
            rejected.append({"ticker": ticker, "period": raw.get("period"), "status": raw.get("status")})
            continue
        point = _forecast_point(raw)
        if _date_value(point.get('date')) == date.min or _date_value(point.get('date')) > today:
            rejected.append({'ticker': ticker, 'period': raw.get('period'), 'status': '기준일 미확인 또는 미래'})
            continue
        key = (ticker, year)
        if key not in annual or _date_value(point.get("date")) >= _date_value(annual[key].get("date")):
            annual[key] = point

    # A fallback file must not replace a more recently published KIS value.
    # Dates are provider publication dates; fetch time is never a substitute.
    for raw in fundamentals.to_dict('records'):
        ticker = str(raw.get('ticker') or '').zfill(6)
        for year in (current_year, next_year):
            sales, op = _number(raw.get(f'consensus_sales_{year}')), _number(raw.get(f'consensus_op_{year}'))
            day = raw.get(f'forecast_date_{year}')
            if _date_value(day) == date.min:
                day = raw.get('consensus_as_of')
            if sales is None or sales <= 0 or op is None or not date.min < _date_value(day) <= today:
                continue
            key = (ticker, year)
            if key not in annual or _date_value(day) > _date_value(annual[key].get('date')):
                annual[key] = {'sales': sales, 'op': op, 'date': str(day),
                    'url': raw.get(f'forecast_source_url_{year}') or raw.get('consensus_source_url'),
                    'source': raw.get(f'forecast_source_{year}') or raw.get('consensus_source') or 'KIS',
                    'status': raw.get(f'forecast_status_{year}') or raw.get('consensus_status') or '이전 검증값',
                    'guidance': False, 'guidance_selected': False, 'consensus_selected': True,
                    'verified_at': raw.get(f'forecast_verified_at_{year}') or raw.get('consensus_fetched_at')}

    official = {}
    for raw in guidance_rows or []:
        year = _period_year(raw.get("period"))
        ticker = str(raw.get("ticker") or "").zfill(6)
        if (year not in (current_year, next_year) or raw.get("basis") != "consolidated"
                or raw.get("active") is not True or raw.get("fetch_status") != "정상"
                or not re.fullmatch(r"\d{6}", ticker)):
            continue
        point = _guidance_point(raw)
        if _date_value(point.get('date')) == date.min or _date_value(point.get('date')) > today:
            rejected.append({'ticker': ticker, 'period': raw.get('period'), 'status': '가이던스 기준일 미확인 또는 미래'})
            continue
        key = (ticker, year)
        if key not in official or _date_value(point.get("date")) >= _date_value(official[key].get("date")):
            official[key] = point

    for key, point in official.items():
        annual[key] = _overlay(annual.get(key), point)

    # Keep annual and individual-quarter provenance for the rolling 12 months.
    # This includes the previous calendar year during the reporting-year rollover.
    rolling_points = {}
    for raw in forecast_rows or []:
        period = str(raw.get('period') or '')
        if (not re.fullmatch(r'20\d{2}(?:FY|Q[1-4])', period)
                or raw.get('status') not in USABLE_STATUSES):
            continue
        point = _forecast_point(raw)
        if not date.min < _date_value(point.get('date')) <= today:
            continue
        ticker = str(raw.get('ticker') or '').zfill(6)
        key = (ticker, period)
        if key not in rolling_points or _date_value(point['date']) >= _date_value(rolling_points[key]['date']):
            rolling_points[key] = dict(point, period=period, verified_at=point.get('verified_at') or fetched_at)
    for raw in fundamentals.to_dict('records'):
        ticker = str(raw.get('ticker') or '').zfill(6)
        for year in (current_year - 1, current_year, next_year):
            point = {
                'sales': _number(raw.get(f'consensus_sales_{year}')),
                'op': _number(raw.get(f'consensus_op_{year}')),
                'date': raw.get(f'forecast_date_{year}') or raw.get('consensus_as_of'),
                'url': raw.get(f'forecast_source_url_{year}') or raw.get('consensus_source_url'),
                'source': raw.get(f'forecast_source_{year}') or raw.get('consensus_source') or 'KIS',
                'verified_at': raw.get(f'forecast_verified_at_{year}') or raw.get('consensus_fetched_at'),
                'period': f'{year}FY',
            }
            key = (ticker, point['period'])
            if (point['sales'] is not None and point['op'] is not None
                    and date.min < _date_value(point['date']) <= today
                    and (key not in rolling_points or _date_value(point['date']) > _date_value(rolling_points[key]['date']))):
                rolling_points[key] = point
    for raw in guidance_rows or []:
        period = str(raw.get('period') or '')
        period = period + 'FY' if re.fullmatch(r'20\d{2}', period) else period
        if (not re.fullmatch(r'20\d{2}(?:FY|Q[1-4])', period) or raw.get('basis') != 'consolidated'
                or raw.get('active') is not True or raw.get('fetch_status') != '정상'):
            continue
        point = _guidance_point(raw)
        if not date.min < _date_value(point.get('date')) <= today:
            continue
        key = (str(raw.get('ticker') or '').zfill(6), period)
        rolling_points[key] = dict(_overlay(rolling_points.get(key), point), period=period)
    by_ticker = {}
    for (ticker, _period), point in rolling_points.items():
        by_ticker.setdefault(ticker, []).append(point)

    frame = fundamentals.copy()
    if frame.empty or "ticker" not in frame:
        return frame, {"status": "자료없음", "integratedTickers": 0,
                       "problem": "확정 실적 기본 프레임 없음"}
    frame["ticker"] = frame["ticker"].astype(str).str.zfill(6)
    frame['forecast_periods'] = frame['ticker'].map(
        lambda ticker: json.dumps(by_ticker.get(ticker, []), ensure_ascii=False, default=str))
    frame['forecast_basis_as_of'] = today.isoformat()
    # Preserve KIS revision observations for the rotation engine.  The report
    # consensus replaces forecast levels only and has no revision time series.
    for target, source in {
        "revision_consensus_fetched_at": "consensus_fetched_at",
        "revision_consensus_as_of_precision": "consensus_as_of_precision",
        "revision_consensus_change_20d": "consensus_change_20d",
        "revision_consensus_source": "consensus_source",
    }.items():
        if target not in frame:
            frame[target] = frame[source] if source in frame else None
    columns = {
        "consensus_as_of": None, "consensus_as_of_precision": None,
        "consensus_provider_date_raw": None, "consensus_fetched_at": None,
        "estimate_period": None, "prior_period": None, "next_estimate_period": None,
        "consensus_prior_sales": np.nan, "consensus_prior_op": np.nan,
        "consensus_forward_sales": np.nan, "consensus_forward_op": np.nan,
        "consensus_sales_1y_growth": np.nan, "consensus_op_1y_growth": np.nan,
        "consensus_sales_2026": np.nan, "consensus_op_2026": np.nan,
        "consensus_sales_2027": np.nan, "consensus_op_2027": np.nan,
        "consensus_source": None, "consensus_source_url": None,
        "consensus_estimate_status": None, "consensus_confidence_factor": np.nan,
        "consensus_status": None, "consensus_change_1d": np.nan,
        "consensus_change_5d": np.nan, "consensus_change_20d": np.nan,
        "consensus_op_turnaround": False, "guidance_used": False,
        "guidance_source_url": None,
    }
    for year in (current_year, next_year):
        columns.update({
            f'consensus_sales_{year}': np.nan, f'consensus_op_{year}': np.nan,
            f"forecast_source_{year}": None,
            f"forecast_date_{year}": None,
            f"forecast_source_url_{year}": None,
            f"forecast_status_{year}": None,
            f"forecast_guidance_used_{year}": False,
            f"forecast_consensus_used_{year}": False,
            f'forecast_verified_at_{year}': None,
        })
    for column, default in columns.items():
        if column not in frame:
            frame[column] = default
    for column in {
        "consensus_as_of", "consensus_as_of_precision", "consensus_provider_date_raw",
        "consensus_fetched_at", "estimate_period", "prior_period", "next_estimate_period",
        "consensus_source", "consensus_source_url", "consensus_estimate_status",
        "consensus_status", "guidance_source_url",
        *(f"forecast_source_{year}" for year in (current_year, next_year)),
        *(f"forecast_date_{year}" for year in (current_year, next_year)),
        *(f"forecast_source_url_{year}" for year in (current_year, next_year)),
        *(f"forecast_status_{year}" for year in (current_year, next_year)),
        *(f"forecast_verified_at_{year}" for year in (current_year, next_year)),
    }:
        frame[column] = frame[column].astype(object)

    integrated, guidance_used, consensus_used, annual_available = [], [], [], set()
    verified = {}
    for ticker in frame["ticker"]:
        current, forward = annual.get((ticker, current_year)), annual.get((ticker, next_year))
        mask = frame["ticker"].eq(ticker)
        for year, point in ((current_year, current), (next_year, forward)):
            if not point:
                continue
            annual_available.add(ticker)
            frame.loc[mask, f"consensus_sales_{year}"] = point.get("sales")
            frame.loc[mask, f"consensus_op_{year}"] = point.get("op")
            frame.loc[mask, f"forecast_source_{year}"] = point.get("source")
            frame.loc[mask, f"forecast_date_{year}"] = point.get("date")
            frame.loc[mask, f"forecast_source_url_{year}"] = point.get("url")
            frame.loc[mask, f"forecast_status_{year}"] = point.get("status")
            frame.loc[mask, f"forecast_guidance_used_{year}"] = bool(point.get("guidance_selected"))
            frame.loc[mask, f"forecast_consensus_used_{year}"] = bool(point.get("consensus_selected"))
            frame.loc[mask, f'forecast_verified_at_{year}'] = point.get('verified_at') or fetched_at
        if not current or not forward:
            continue
        current_sales, next_sales = current.get("sales"), forward.get("sales")
        current_op, next_op = current.get("op"), forward.get("op")
        if current_sales is None or current_sales <= 0 or next_sales is None or next_op is None:
            continue
        sales_growth = (next_sales / current_sales - 1) * 100
        op_turnaround = current_op is not None and current_op <= 0 < next_op
        op_growth = ((next_op / current_op - 1) * 100
                     if current_op is not None and current_op > 0 else None)
        latest = max(filter(None, (current.get("date"), forward.get("date"))), default=None)
        used_guidance = bool(current.get("guidance") or forward.get("guidance"))
        used_consensus = bool(
            current.get("consensus_selected") or forward.get("consensus_selected")
        )
        if used_guidance and used_consensus:
            source = "회사 공식 가이던스 + 증권사 전망"
        elif used_guidance:
            source = "회사 공식 가이던스"
        else:
            source = "증권사 리포트·공개 집계 컨센서스"
        source_url = forward.get("url") or current.get("url")
        guidance_url = forward.get("guidance_url") or current.get("guidance_url")
        estimate_status = f"{current.get('status')} / {forward.get('status')}"
        confidence = 1.0
        selected_verified_at = max(filter(None, (current.get('verified_at'), forward.get('verified_at'))), default=fetched_at)
        updates = {
            "consensus_as_of": latest, "consensus_as_of_precision": "day",
            "consensus_provider_date_raw": latest, "consensus_fetched_at": selected_verified_at,
            "estimate_period": f"{next_year}.12E", "prior_period": f"{current_year}.12",
            "next_estimate_period": None, "consensus_prior_sales": current_sales,
            "consensus_prior_op": current_op, "consensus_forward_sales": next_sales,
            "consensus_forward_op": next_op, "consensus_sales_1y_growth": sales_growth,
            "consensus_op_1y_growth": op_growth, "consensus_source": source,
            "consensus_source_url": source_url, "consensus_estimate_status": estimate_status,
            "consensus_confidence_factor": confidence, "consensus_status": "정상",
            "consensus_change_1d": np.nan, "consensus_change_5d": np.nan,
            "consensus_change_20d": np.nan, "consensus_op_turnaround": op_turnaround,
            "guidance_used": used_guidance, "guidance_source_url": guidance_url,
        }
        for column, value in updates.items():
            frame.loc[mask, column] = value
        integrated.append(ticker)
        verified[ticker] = selected_verified_at
        if used_guidance:
            guidance_used.append(ticker)
        if used_consensus:
            consensus_used.append(ticker)

    for ticker, points in by_ticker.items():
        point_checks = [p['verified_at'] for p in points if p.get('verified_at')]
        if point_checks:
            verified[ticker] = max(point_checks)
    dates = [point.get("date") for point in annual.values() if point.get("date")]
    return frame, {
        "status": "정상", "source": "증권사 리포트·FnGuide 공개 집계 + 회사 공식 가이던스",
        "asOfDate": max(dates, default=None), "currentYear": current_year, "nextYear": next_year,
        "annualForecastTickers": len(annual_available), "integratedTickers": len(set(integrated)),
        "guidancePreferredTickers": len(set(guidance_used)),
        "consensusPreferredTickers": len(set(consensus_used)),
        "totalConsensusCoverage": int(frame.loc[frame['consensus_as_of'].notna(), 'ticker'].nunique()),
        "rejectedDisagreementPoints": len(rejected),
        "rejected": rejected,
        "freshTickers": sorted(verified), "verifiedAtByTicker": verified,
        'rollingForecastTickerCount': len(by_ticker),
        "policy": "같은 종목·기간·항목에서 최신 컨센서스와 회사 공식 가이던스 중 발표일이 더 최신인 값을 사용; 같은 날이면 가이던스 우선; 날짜·증권사 수 점수·가중치 없음",
    }


def integrate_from_files(fundamentals: pd.DataFrame, forecast_path, guidance_path,
                         *, today: date | None = None) -> tuple[pd.DataFrame, dict]:
    forecast_rows = _read(forecast_path, [])
    guidance = _read(guidance_path, {})
    guidance_rows = guidance.get("rows", []) if isinstance(guidance, dict) else []
    report = _read(Path(forecast_path).with_name("run_report.json"), {})
    fetched_at = report.get("generatedAtKST") or report.get("generatedAt") or report.get("generated_at")
    return integrate_forecasts(fundamentals, forecast_rows, guidance_rows,
                               today=today, fetched_at=fetched_at)
