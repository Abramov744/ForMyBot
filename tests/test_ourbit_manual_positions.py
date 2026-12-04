import os
import time
import unittest
from unittest.mock import patch

import funding_alerts
import funding_chart
import funding_report
import ourbit_funding_estimate


class OurbitManualPositionTests(unittest.TestCase):
    def setUp(self):
        self.position = {
            "row_number": 120,
            "coin": "BTC",
            "symbol": "BTC_USDT",
            "qty": 0.25,
            "open_time_ms": 1_767_000_000_000,
            "close_time_ms": None,
            "spot_entry_price": 64000,
            "futures_entry_price": 65000,
        }

    def test_open_position_is_kept_when_no_settlement_exists(self):
        with (
            patch.object(ourbit_funding_estimate, "_sheet_positions", return_value=[self.position]),
            patch.object(ourbit_funding_estimate, "estimate_short_funding", return_value=[]),
        ):
            records, positions = ourbit_funding_estimate.fetch_open_position_estimates()

        self.assertEqual(records, [])
        self.assertEqual(positions[0]["row_number"], 120)

    def test_manual_position_reads_prices_from_sheet(self):
        row = [""] * 24
        row[0] = "BTC"
        row[1] = "active"
        row[2] = 46200
        row[13] = "OurBit"
        row[21] = 0.25
        row[22] = 64000
        row[23] = 65000
        with patch.object(ourbit_funding_estimate, "_read_sheet_rows", return_value=[row]):
            positions = ourbit_funding_estimate.fetch_open_sheet_positions()

        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["spot_entry_price"], 64000)
        self.assertEqual(positions[0]["futures_entry_price"], 65000)

    def test_open_positions_report_includes_manual_position_details(self):
        record = {
            "symbol": "BTC_USDT",
            "funding": 1.25,
            "asset": "USDT",
            "sheet_row": 120,
            "qty": 0.25,
            "open_time_ms": self.position["open_time_ms"],
        }

        report = funding_report.build_open_positions_report(
            {"ourbit": ([record], None, [self.position])},
        )

        self.assertIn("OurBit (оценка)", report)
        self.assertIn("BTC_USDT: +1.2500", report)
        self.assertIn("Позиция из строки 120: объём 0.25", report)

    def test_positions_chart_accepts_sheet_metadata(self):
        record = {
            "symbol": "BTC_USDT",
            "funding": 1.25,
            "asset": "USDT",
            "rate": 0.001,
            "time_ms": int(time.time() * 1000),
            "interval_hours": 8,
        }

        series = funding_chart._collect_series({
            "ourbit": ([record], None, [self.position]),
        })

        self.assertIn(("ourbit", "BTC_USDT"), series)

    def test_rates_report_labels_latest_settlement_as_historical(self):
        settled = {
            "rate": 0.001,
            "interval_hours": 8,
            "time_ms": 1_767_000_000_000,
        }
        with (
            patch.object(funding_alerts, "get_open_positions", return_value=({"ourbit": ["BTC_USDT"]}, set())),
            patch.object(ourbit_funding_estimate, "fetch_open_sheet_positions", return_value=[self.position]),
            patch.object(ourbit_funding_estimate, "fetch_latest_settled_rate", return_value=settled),
        ):
            report = funding_alerts.build_predicted_rates_report({})

        self.assertIn("объём 0.25", report)
        self.assertIn("строка 120", report)
        self.assertIn("Цена входа шорта: 65000", report)
        self.assertIn("Цена входа спота: 64000", report)
        self.assertIn("Последняя завершённая ставка: +0.1000%", report)
        self.assertIn("Это историческая ставка, не прогноз", report)

    def test_sheet_positions_are_excluded_from_background_alerts(self):
        with (
            patch.dict(os.environ, {
                "GOOGLE_SHEET_ID": "test-sheet",
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
            }),
            patch.object(
                ourbit_funding_estimate, "fetch_open_sheet_positions",
                return_value=[self.position],
            ) as fetch_positions,
        ):
            background_positions, background_failures = funding_alerts.get_open_positions({})
            report_positions, report_failures = funding_alerts.get_open_positions(
                {}, include_sheet_positions=True,
            )

        self.assertNotIn("ourbit", background_positions)
        self.assertFalse(background_failures)
        self.assertEqual(report_positions["ourbit"], ["BTC_USDT"])
        self.assertFalse(report_failures)
        fetch_positions.assert_called_once()


if __name__ == "__main__":
    unittest.main()
