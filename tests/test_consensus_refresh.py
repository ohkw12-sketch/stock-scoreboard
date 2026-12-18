import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from consensus_refresh import refresh_forecast_inputs
from forecast_report_engine import ForecastObservation, KST
from refresh_store import json_write, read_json


class ConsensusRefreshTests(unittest.TestCase):
    def test_kis_recovers_failed_primary_source_with_its_actual_date(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root/'out/forecast_engine/forecast_consensus.json'
            config = {'output_dir': root/'out', 'cache_dir': root/'cache', 'forecast_consensus_file': path}
            prices = pd.DataFrame([{'ticker': '000001', 'name': '대체검증기업', 'date': pd.Timestamp('2026-12-18')}])

            class Client:
                def authenticate(self):
                    return None

                def fetch_estimate(self, ticker):
                    return {'rt_cd': '0', 'output1': {'estdate': '20261217'},
                            'output2': [{'data1': '100', 'data2': '120'}, {}, {'data1': '10', 'data2': '20'}, {}],
                            'output3': [], 'output4': [{'dt': '2026.12E'}, {'dt': '2027.12E'}]}

            with patch('consensus_refresh.fetch_fnguide_consensus', side_effect=TimeoutError), \
                    patch('consensus_refresh.KisConsensusClient.from_environment', return_value=Client()):
                report = refresh_forecast_inputs(prices, config, now=datetime(2026, 12, 18, 18, tzinfo=KST))
            self.assertEqual(report['failureCount'], 0)
            self.assertEqual(report['fallbackVerifiedTickers'], ['000001'])
            rows = read_json(path)
            self.assertEqual(rows[0]['source'], 'KIS Developers 종목추정실적')
            self.assertEqual(rows[0]['latestReportDate'], '2026-12-17')
            self.assertEqual(rows[0]['salesMedianKrw100m'], 100)

    def test_live_fallback_preserves_failed_company_values_and_original_dates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root/'out'
            path = out/'forecast_engine/forecast_consensus.json'
            old = {'ticker': '000002', 'period': '2026FY', 'scope': 'annual',
                   'status': '외부 집계 컨센서스', 'latestReportDate': '2026-12-03',
                   'salesMedianKrw100m': 100, 'operatingProfitMedianKrw100m': 10,
                   'lastVerifiedAt': '2026-12-04T16:00:00+09:00'}
            json_write(path, [old])
            prices = pd.DataFrame([{'ticker': t, 'name': n, 'date': pd.Timestamp('2026-12-18')}
                                   for t, n in [('000001', '정상기업'), ('000002', '실패기업'), ('000003', '미제공기업')]])

            def fetch(ticker, name, **kwargs):
                if ticker == '000002':
                    raise TimeoutError('fixture')
                if ticker == '000003':
                    return [], {'ticker': ticker, 'name': name, 'status': '예상실적 자료 없음'}
                points = [ForecastObservation(ticker=ticker, name=name, broker='FnGuide 집계',
                    report_id='fixture', report_date='2026-12-17', period=f'{year}FY', scope='annual',
                    sales_krw_100m=200, operating_profit_krw_100m=30, source_url='https://kwcomp.fnguide.com/source',
                    extraction_method='FnGuide 공개 집계 컨센서스', confidence=.9, stale=False)
                    for year in (2026, 2027)]
                return points, {'ticker': ticker, 'name': name, 'status': '정상', 'reportDate': '2026-12-17'}

            now = datetime(2026, 12, 18, 18, tzinfo=KST)
            config = {'output_dir': out, 'cache_dir': root/'cache', 'forecast_consensus_file': path}
            with patch('consensus_refresh.fetch_fnguide_consensus', side_effect=fetch), \
                    patch('consensus_refresh.KisConsensusClient.from_environment', return_value=None):
                status = refresh_forecast_inputs(prices, config, now=now)
            rows = read_json(path)
            retained = next(r for r in rows if r['ticker'] == '000002')
            self.assertEqual(retained, old)
            self.assertEqual(status['verifiedTickerCount'], 1)
            self.assertEqual(status['failureCount'], 1)
            self.assertEqual(status['unavailableCount'], 1)
            self.assertEqual(status['sourceAsOfDate'], '2026-12-17')
            self.assertEqual(status['failures'][0]['name'], '실패기업')
            self.assertEqual({r['latestReportDate'] for r in rows if r['ticker']=='000001'}, {'2026-12-17'})
            with patch('consensus_refresh.fetch_fnguide_consensus') as source:
                refresh_forecast_inputs(prices, config, now=now)
                source.assert_not_called()


if __name__ == '__main__':
    unittest.main()
