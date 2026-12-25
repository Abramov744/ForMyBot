import os
import unittest
from unittest.mock import Mock, patch

import bot_poll
import entry_spread_alerts as spreads


ENV = {
    "ENTRY_SCAN_URL": "https://scanner.example/",
    "ENTRY_SCAN_USERNAME": "test-owner",
    "ENTRY_SCAN_PASSWORD": "fake-password",
}


def pair(spot, amount, *, quote="USDT", future="gate", symbol="AAA_USDT", pct=0):
    return {
        "spotExchange": spot,
        "quote": quote,
        "futuresExchange": future,
        "futuresSymbol": symbol,
        "futuresLabel": future.upper(),
        "spreadUsdt": amount,
        "spreadPct": pct,
    }


def response(payload):
    result = Mock()
    result.json.return_value = payload
    return result


class FavoritesCheckTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, ENV, clear=True).start()
        self.session = patch.object(spreads.requests, "Session").start().return_value.__enter__.return_value
        self.session.post.return_value = response({"role": "owner"})

    def test_best_three_by_usdt_and_full_execution(self):
        rows = [
            pair("lowest", -2, pct=100),
            pair("second", 0.5, pct=10),
            pair("best", 3, pct=1),
            pair("third", 0, pct=0),
            pair("incomplete", None),
            pair("nan", float("nan")),
            pair("infinite", float("inf")),
            pair("not_a_number", "99"),
            pair("bool", True),
            {},
        ]
        best = spreads._best_entry_pairs(rows)
        self.assertEqual([row["spotExchange"] for row in best], ["best", "second", "third"])
        self.assertEqual(spreads._best_entry_pairs([rows[0]])[0]["spreadUsdt"], -2)

    def test_repeated_exchange_routes_keep_best_and_deterministic_ties(self):
        rows = [
            pair("bybit", 5, quote="USDT"),
            pair("bybit", 6, quote="USDC"),
            pair("bybit", 6, quote="USD"),
            pair("ourbit", 3),
            pair("kucoin", 2),
            pair("gate", 1),
        ]
        best = spreads._best_entry_pairs(rows)
        self.assertEqual([row["spotExchange"] for row in best], ["bybit", "ourbit", "kucoin"])
        self.assertEqual(best[0]["quote"], "USD")
        self.assertEqual(best[0]["spreadUsdt"], 6)

    def test_manual_check_fetches_current_favorites_and_continues_after_error(self):
        self.session.get.side_effect = [
            response({"funding": ["CCC", "AAA", "BBB", "AAA", "invalid/coin"]}),
            response({"base": "AAA", "sizeUsdt": 300, "pairs": [
                pair("ourbit", -0.5),
                pair("bybit", 0.2),
                pair("kucoin", 1.3, quote="USDC", symbol="AAAUSDT", future="aster"),
                pair("incomplete", None),
                pair("fourth", -1),
            ]}),
            TimeoutError(),
            response({"base": "CCC", "sizeUsdt": 300, "pairs": [pair("ourbit", None)]}),
        ]
        reports = list(spreads.iter_favorite_entry_spread_reports())
        self.assertEqual(len(reports), 3)
        self.assertIn("AAA", reports[0])
        self.assertEqual(reports[0].splitlines()[1:], [
            "kucoin → ASTER: +1.30 USDT",
            "bybit → GATE: +0.20 USDT",
            "ourbit → GATE: -0.50 USDT",
        ])
        self.assertIn("BBB", reports[1])
        self.assertIn("Не удалось", reports[1])
        self.assertIn("CCC", reports[2])
        self.assertIn("Нет доступных связок", reports[2])
        self.session.post.assert_called_once_with(
            "https://scanner.example/api/login",
            json={"username": ENV["ENTRY_SCAN_USERNAME"], "password": ENV["ENTRY_SCAN_PASSWORD"]},
            timeout=10, allow_redirects=False,
        )
        self.assertEqual([c.args[0] for c in self.session.get.call_args_list], [
            "https://scanner.example/api/favorites",
            "https://scanner.example/api/entry-spreads/AAA",
            "https://scanner.example/api/entry-spreads/BBB",
            "https://scanner.example/api/entry-spreads/CCC",
        ])
        self.assertTrue(all(c.kwargs["allow_redirects"] is False for c in self.session.get.call_args_list))

    def test_empty_favorites(self):
        self.session.get.return_value = response({"funding": []})
        reports = list(spreads.iter_favorite_entry_spread_reports())
        self.assertEqual(len(reports), 1)
        self.assertIn("нет монет", reports[0])
        self.session.get.assert_called_once()

    def test_wrong_volume_rejected(self):
        self.session.get.side_effect = [
            response({"funding": ["AAA"]}),
            response({"base": "AAA", "sizeUsdt": 100, "pairs": [pair("gate", 6)]}),
        ]
        self.assertIn("Не удалось", list(spreads.iter_favorite_entry_spread_reports())[0])

    def test_owner_required(self):
        self.session.post.return_value = response({"role": "guest"})
        with self.assertRaises(ValueError):
            list(spreads.iter_favorite_entry_spread_reports())
        self.session.get.assert_not_called()

    def test_invalid_configuration(self):
        for value in ("http://scanner.example", "https://scanner.example/path", ""):
            with self.subTest(value=value), patch.dict(os.environ, {"ENTRY_SCAN_URL": value}):
                with self.assertRaises(spreads.ScannerConfigError):
                    list(spreads.iter_favorite_entry_spread_reports())
        self.session.post.assert_not_called()

    def test_automatic_alert_threshold_and_deduplication_unchanged(self):
        rows = [pair("bybit", 3, pct=1), pair("ourbit", 6, pct=2)]
        state = set()
        with patch.object(spreads, "_send_coin_alert") as send_alert:
            for _ in range(2):
                self.session.get.side_effect = [
                    response({"funding": ["AAA"]}),
                    response({"base": "AAA", "sizeUsdt": 300, "pairs": rows}),
                ]
                spreads.check_entry_spreads({}, state, self.session, "https://scanner.example")
            send_alert.assert_called_once_with({}, "AAA", {("ourbit", "GATE"): 6})


class TelegramFavoritesTests(unittest.TestCase):
    def test_menu_and_authorized_commands(self):
        texts = [button["text"] for row in bot_poll.build_main_menu_keyboard()["keyboard"] for button in row]
        self.assertIn("⭐ Проверить избранное", texts)
        secrets = {"telegram_token": "fake-token"}
        with patch.object(bot_poll, "send_favorite_entry_spreads_report") as send_report:
            for text in (bot_poll.BUTTON_FAVORITES, "Проверить избранное", "/favorites", "/favorites@MyBot"):
                bot_poll.handle_message(secrets, {"chat": {"id": 1}, "text": text}, {"1"})
            self.assertEqual(send_report.call_count, 4)
            send_report.assert_called_with(secrets, "1")
            bot_poll.handle_message(secrets, {"chat": {"id": 2}, "text": "/favorites"}, {"1"})
            self.assertEqual(send_report.call_count, 4)

    def test_one_report_only_sent_to_requesting_chat(self):
        with patch.object(bot_poll, "iter_favorite_entry_spread_reports", return_value=iter(["⭐ AAA\nourbit → Aster: +3.33 USDT", "⭐ BBB\ngate → Bybit: -0.10 USDT"])), \
                patch.object(bot_poll, "send_message") as send:
            bot_poll.send_favorite_entry_spreads_report({"telegram_token": "fake-token"}, "1")
        send.assert_called_once_with(
            "fake-token", "1",
            "Спред входа на 300 USDT (до комиссий)\n\n"
            "⭐ AAA\nourbit → Aster: +3.33 USDT\n\n⭐ BBB\ngate → Bybit: -0.10 USDT",
        )

    def test_long_report_sent_as_one_document_without_losing_coins(self):
        blocks = [f"⭐ COIN{i}\nourbit → Aster: +3.33 USDT" for i in range(150)]
        with patch.object(bot_poll, "iter_favorite_entry_spread_reports", return_value=iter(blocks)), \
                patch.object(bot_poll, "send_message") as send, \
                patch.object(bot_poll.requests, "post") as post:
            bot_poll.send_favorite_entry_spreads_report({"telegram_token": "fake-token"}, "1")
        send.assert_not_called()
        post.assert_called_once()
        self.assertTrue(post.call_args.args[0].endswith("/sendDocument"))
        self.assertEqual(post.call_args.kwargs["data"]["chat_id"], "1")
        report = post.call_args.kwargs["files"]["document"][1].decode("utf-8")
        self.assertEqual(report.split("\n\n")[1:], blocks)


if __name__ == "__main__":
    unittest.main()
