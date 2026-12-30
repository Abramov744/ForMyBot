import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
import sheets_sync
import sltp_alerts


class AsterCloseTests(unittest.TestCase):
    def setUp(self):
        self.secrets = {"user": "test-user", "signer": "test-signer", "signer_private_key": "test-key"}

    def test_signed_history_uses_v3(self):
        response = Mock()
        response.json.return_value = []
        with patch.object(sltp_alerts, "_aster_sign", return_value="test-signature") as sign, \
                patch.object(sltp_alerts.requests, "get", return_value=response) as get:
            sltp_alerts._aster_history(self.secrets, "userTrades", "ARIAUSDT", 100, 200, 1000)
            url = get.call_args.args[0]
            self.assertEqual(urlsplit(url).path, "/fapi/v3/userTrades")
            query, signature = urlsplit(url).query.rsplit("&signature=", 1)
            self.assertEqual(signature, "test-signature")
            sign.assert_called_once_with(query, "test-key")
            params = parse_qs(query)
            self.assertEqual(params["symbol"], ["ARIAUSDT"])
            self.assertEqual(params["startTime"], ["100"])
            self.assertEqual(params["endTime"], ["200"])
            self.assertNotIn("timestamp", params)

    def test_error_does_not_expose_signed_url(self):
        response = requests.Response()
        response.status_code = 401
        response.url = "https://example.com?signature=hidden-test-signature"
        with patch.object(sltp_alerts, "_aster_sign", return_value="test-signature"), \
                patch.object(sltp_alerts.requests, "get", return_value=response):
            with self.assertRaisesRegex(RuntimeError, r"Aster v3/allOrders: HTTP 401") as cm:
                sltp_alerts._aster_close_reason(self.secrets, "ARIAUSDT")
        self.assertNotIn("signature", str(cm.exception))

    def test_vwap_only_short_closing_fills_and_no_duplicates(self):
        def fill(id, qty, price, side="BUY", position="SHORT", time=150):
            return {"id": id, "symbol": "ARIAUSDT", "qty": str(qty), "price": str(price),
                    "side": side, "positionSide": position, "time": time}
        first = fill(1, 2, 0.1)
        data = [first, fill(2, 3, 0.2, position="BOTH"), first,
                fill(3, 100, 2, position="LONG"), fill(4, 100, 2, side="SELL"),
                fill(5, 100, 2, time=99)]
        with patch.object(sltp_alerts, "_aster_history", return_value=data) as history:
            price = sltp_alerts._aster_close_price(self.secrets, "ARIAUSDT", start_ms=100, end_ms=200)
            self.assertAlmostEqual(price, 0.16)
            history.assert_called_once_with(self.secrets, "userTrades", "ARIAUSDT", 100, 200, 1000)
            self.assertIsNone(sltp_alerts._aster_close_price(
                self.secrets, "ARIAUSDT", start_ms=100, end_ms=200, latest_after_ms=151))

    def test_full_page_is_not_treated_as_complete_history(self):
        with patch.object(sltp_alerts, "_aster_history", return_value=[{}] * 1000):
            with self.assertRaisesRegex(RuntimeError, "лимит истории"):
                sltp_alerts._aster_close_price(self.secrets, "ARIAUSDT")

    def test_reason_uses_latest_short_close_not_old_stop(self):
        stop = {"status": "FILLED", "side": "BUY", "positionSide": "SHORT",
                "origType": "STOP_MARKET", "avgPrice": "0.12", "updateTime": 100}
        manual = dict(stop, origType="MARKET", updateTime=200)
        long = dict(stop, positionSide="LONG", updateTime=300)
        with patch.object(sltp_alerts, "_aster_history", return_value=[stop, long]) as history:
            self.assertEqual(sltp_alerts._aster_close_reason(self.secrets, "ARIAUSDT"), ("SL", 0.12))
            self.assertEqual(history.call_args.args[1], "allOrders")
            history.return_value = [stop, manual, long]
            self.assertIsNone(sltp_alerts._aster_close_reason(self.secrets, "ARIAUSDT"))


class AsterRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tz = timezone(timedelta(hours=3))
        self.now = datetime(2026, 12, 31, 1, tzinfo=self.tz)
        self.closed = self.now - timedelta(minutes=20)
        self.opened = self.now - timedelta(days=30)

    def serial(self, dt):
        return (dt.replace(tzinfo=None) - datetime(1899, 12, 30)).total_seconds() / 86400

    def row(self, coin="ARIA", status="done", close=None, price=None, opened=None, exchange="aster"):
        row = [""] * 30
        row[0], row[1], row[2], row[4], row[13], row[29] = (
            coin, status, self.serial(opened or self.opened),
            self.serial(close or self.closed), exchange, price)
        return row

    def run_recovery(self, rows, open_symbols=(), *, formula="", current=None, result=0.123456789):
        ws = Mock()
        ws.spreadsheet.fetch_sheet_metadata.return_value = {"properties": {"timeZone": "Europe/Minsk"}}
        ws.get.side_effect = [rows, [current or rows[0]]]
        ws.acell.side_effect = [SimpleNamespace(value=formula), SimpleNamespace(value=round(result, 8) if result else None)]
        fetch_price = Mock(return_value=result)
        with patch.object(sheets_sync, "_open_worksheet", return_value=ws):
            sheets_sync.recover_aster_close_prices(
                set(open_symbols), fetch_price, now_ms=int(self.now.timestamp() * 1000),
                lookback_minutes=360)
        return ws, fetch_price

    def test_recovers_old_close_at_saved_timestamp_only_ae(self):
        ws, fetch_price = self.run_recovery([self.row()])
        close_ms = int(self.closed.timestamp() * 1000)
        fetch_price.assert_called_once_with("ARIAUSDT", close_ms - 6 * 3600000, close_ms)
        ws.batch_update.assert_called_once_with([{"range": "AE8", "values": [[0.12345679]]}])
        self.assertEqual(ws.acell.call_args.args, ("AE8",))

    def test_skips_existing_active_open_old_or_ambiguous(self):
        cases = [
            ([self.row(price=0.12)], ()),
            ([self.row(status="active")], ()),
            ([self.row()], ("ARIAUSDT",)),
            ([self.row(close=self.now - timedelta(days=2))], ()),
            ([self.row(), self.row(price=0.12)], ()),
            ([self.row(exchange="gate")], ()),
        ]
        for rows, open_symbols in cases:
            with self.subTest(rows=rows, open_symbols=open_symbols):
                ws, fetch = self.run_recovery(rows, open_symbols)
                fetch.assert_not_called()
                ws.batch_update.assert_not_called()

    def test_preserves_formula_or_manually_changed_value(self):
        ws, _ = self.run_recovery([self.row()], formula='=""')
        ws.batch_update.assert_not_called()
        ws, _ = self.run_recovery([self.row()], current=self.row(price=0.12))
        ws.batch_update.assert_not_called()

    def test_missing_trade_leaves_price_blank(self):
        ws, _ = self.run_recovery([self.row()], result=None)
        ws.batch_update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
