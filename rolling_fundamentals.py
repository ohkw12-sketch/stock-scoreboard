"""Align valuation and growth to the four quarters after the latest reported one."""
from __future__ import annotations

from collections import Counter
from datetime import date
import json
import math

import pandas as pd

from reported_financials import reported_quarter_series


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _label(periods):
    return f'{periods[0]}~{periods[-1]}' if periods else None


def apply_rolling_basis(raw, *, today):
    """Use dated quarter forecasts, or an explicitly labeled annual interpolation.

    Annual interpolation weights annual forecasts by the number of target
    quarters in each fiscal year. It never creates individual quarter figures.
    Missing inputs leave the rolling basis unavailable; calendar-year amounts
    are never silently relabeled as an NTM total.
    """
    actual = [q for q in reported_quarter_series(raw)
              if date.fromisoformat(q['asOf']) <= today]
    latest = actual[-1] if actual else None
    previous = actual[-2] if len(actual) > 1 else None
    if previous and pd.Period(previous['period'], 'Q') + 1 != pd.Period(latest['period'], 'Q'):
        previous = None
    target = ([str(pd.Period(latest['period'], 'Q') + i) for i in range(1, 5)] if latest else [])
    trailing = ([str(pd.Period(latest['period'], 'Q') - i) for i in (3, 2, 1, 0)] if latest else [])
    actual_by_period = {q['period']: q for q in actual}
    complete_ttm = bool(trailing) and all(p in actual_by_period for p in trailing)
    ttm_sales = sum(actual_by_period[p]['sales'] for p in trailing) if complete_ttm else None
    ttm_op = sum(actual_by_period[p]['op'] for p in trailing) if complete_ttm else None
    points = raw.get('forecast_periods') or '[]'
    points = json.loads(points) if isinstance(points, str) else points
    valid = {}
    for point in points:
        published = _day(point.get('date'))
        sales, op = _number(point.get('sales')), _number(point.get('op'))
        if (not published or published > today or sales is None or sales <= 0 or op is None
                or not str(point.get('url') or '').startswith('https://')):
            continue
        if latest and published < date.fromisoformat(latest['asOf']):
            continue
        period = point['period']
        if period not in valid or str(point['date']) >= str(valid[period]['date']):
            valid[period] = point
    missing = [p for p in target if p not in valid]
    selected, weights = [], {}
    sales = op = None
    mode, method = 'unavailable', '향후 4분기 전망 자료 부족'
    if target and not missing:
        selected = [valid[p] for p in target]
        sales = sum(p['sales'] for p in selected) * 100_000_000
        op = sum(p['op'] for p in selected) * 100_000_000
        mode, method = 'quarter_consensus', '향후 4분기 원문 전망 합산'
    elif target:
        year_counts = Counter(pd.Period(p, 'Q').year for p in target)
        if all(f'{year}FY' in valid for year in year_counts):
            selected = [valid[f'{year}FY'] for year in sorted(year_counts)]
            weights = {f'{year}FY': count / 4 for year, count in sorted(year_counts.items())}
            sales = sum(valid[p]['sales'] * w for p, w in weights.items()) * 100_000_000
            op = sum(valid[p]['op'] * w for p, w in weights.items()) * 100_000_000
            mode = 'annual_consensus' if len(weights) == 1 else 'annual_weighted_estimate'
            method = ('대상 4분기와 일치하는 연간 원문 전망' if len(weights) == 1 else
                      '연간 전망 기간가중 추정 (' + ' + '.join(f'{p}×{w:.0%}' for p, w in weights.items()) + ')')
    complete = sales is not None and sales > 0 and op is not None
    dates = [p['date'] for p in selected if p.get('date')]
    verified = [p['verified_at'] for p in selected if p.get('verified_at')]
    source_urls = sorted({p['url'] for p in selected if p.get('url')})
    sources = sorted({p['source'] for p in selected if p.get('source')})
    sales_growth = (sales / ttm_sales - 1) * 100 if complete and ttm_sales and ttm_sales > 0 else None
    op_growth = (op / ttm_op - 1) * 100 if complete and ttm_op and ttm_op > 0 else None
    raw.update({
        'value_fundamental_basis': 'rolling_four_quarters',
        'value_fundamental_complete': complete,
        'value_fundamental_sales': sales, 'value_fundamental_op': op,
        'value_fundamental_opm_pct': op / sales * 100 if complete else None,
        'value_fundamental_average_quarterly_sales': sales / 4 if complete else None,
        'value_fundamental_forecast_available': complete,
        'value_fundamental_seasonality_used': False,
        'value_fundamental_prior_year_role': '최근 4분기 성장 비교 분모에만 사용; 가치금액은 향후 4분기 전망',
        'value_fundamental_period': _label(target),
        'value_fundamental_baseline_period': _label(trailing),
        'value_fundamental_forecast_method': method,
        'value_fundamental_forecast_mode': mode,
        'value_fundamental_annual_weights': json.dumps(weights, ensure_ascii=False),
        'value_fundamental_missing_quarter_forecasts': ','.join(missing),
        'value_fundamental_ttm_sales': ttm_sales, 'value_fundamental_ttm_op': ttm_op,
        'value_fundamental_next_sales_growth_pct': sales_growth,
        'value_fundamental_next_op_growth_pct': op_growth,
        'value_fundamental_op_turnaround': bool(complete and ttm_op is not None and ttm_op <= 0 < op),
        'value_fundamental_source': ' + '.join(sources) if sources else '원문 전망 미확보',
        'value_fundamental_source_date': max(dates, default=None),
        'value_fundamental_verified_at': max(verified, default=None),
        'value_fundamental_source_url': source_urls[0] if source_urls else None,
        'value_fundamental_source_urls': json.dumps(source_urls, ensure_ascii=False),
        'value_fundamental_actual_periods': ','.join(q['period'] for q in actual),
        'value_fundamental_previous_period': previous['period'] if previous else None,
        'value_fundamental_latest_period': latest['period'] if latest else None,
        'value_fundamental_previous_sales': previous['sales'] if previous else None,
        'value_fundamental_previous_op': previous['op'] if previous else None,
        'value_fundamental_latest_sales': latest['sales'] if latest else None,
        'value_fundamental_latest_op': latest['op'] if latest else None,
        'value_fundamental_reported_as_of': latest['asOf'] if latest else None,
        'value_fundamental_adjustment_pct': (op / ttm_op - 1) * 100 if complete and ttm_op and ttm_op > 0 else None,
    })
    return raw
