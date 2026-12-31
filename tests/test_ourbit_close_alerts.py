import unittest
from unittest.mock import patch

import close_spread


class OurBitCloseAlertsTests(unittest.TestCase):
    def setUp(self):
        self.secrets = {"telegram_token": "test-token", "telegram_chat_ids": ["test-chat"]}
        self.pairs = {("ourbit", "TEST"): [(42, "ourbit", 1000, 0.21, 200)]}

    def _report(self, *, bid=0.21, ask=0.20, contracts=100, threshold=0.0):
        with patch.object(close_spread, "read_active_sheet_pairs", return_value=self.pairs), \
                patch.object(close_spread, "_spot_bids", return_value=[(bid, 1000)]) as spot, \
                patch.object(close_spread, "_short_asks", return_value=[(ask, contracts)]) as short, \
                patch.object(close_spread, "_short_book_unit", return_value=10) as unit:
            report = close_spread.build_close_spread_report(self.secrets, min_spread=threshold)
            if self.pairs:
                spot.assert_called_once_with("ourbit", "TEST")
                short.assert_called_once_with("ourbit", "TEST_USDT")
                unit.assert_called_once_with("ourbit", "TEST_USDT")
            else:
                spot.assert_not_called()
                short.assert_not_called()
            return report

    def test_active_row_alert_uses_contract_size_and_labels_table_source(self):
        report = self._report()
        self.assertEqual(len(report), 1)
        self.assertIn("позиция указана в таблице", report[0])
        self.assertIn("+5.00%", report[0])
        self.assertIn("+10.00 USDT", report[0])

    def test_negative_spread_is_manual_only(self):
        self.assertEqual(self._report(bid=0.19), [])
        self.assertIn("-5.00%", self._report(bid=0.19, threshold=None)[0])

    def test_partial_depth_does_not_trigger_full_position_alert(self):
        self.assertEqual(self._report(contracts=60), [])
        self.assertIn("Недостаточно глубины", self._report(contracts=60, threshold=None)[0])

    def test_inactive_row_does_not_trigger_alert(self):
        self.pairs = {}
        self.assertEqual(self._report(), [])

    def test_broadcast_includes_table_source(self):
        report = self._report()
        with patch.object(close_spread, "build_close_spread_report", return_value=report), \
                patch.object(close_spread, "send_telegram_broadcast") as send:
            close_spread.check_close_spread_alerts(self.secrets)
            send.assert_called_once()
            self.assertIn("позиция указана в таблице", send.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
