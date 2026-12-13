"""Алерты о спреде входа по избранному в funding-tracker."""
import os
import re
import time
from datetime import datetime, timedelta
from math import isclose, isfinite
from urllib.parse import urlsplit

import requests

from funding_report import MSK, send_telegram_broadcast

_SCANNER_VARIABLES = ("ENTRY_SCAN_URL", "ENTRY_SCAN_USERNAME", "ENTRY_SCAN_PASSWORD")
_THRESHOLD_PCT = 1.0


def _next_check(now):
    next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    if 1 <= next_hour.hour < 8:
        return next_hour.replace(hour=8)
    return next_hour


def _json(response):
    response.raise_for_status()
    return response.json()


def check_entry_spreads(secrets, state, session, scanner_url):
    favorites = _json(session.get(f"{scanner_url}/api/favorites", timeout=10, allow_redirects=False))["funding"]
    coins = {coin for coin in favorites if isinstance(coin, str) and re.fullmatch(r"[A-Z0-9]{1,20}", coin)}
    state.intersection_update(key for key in state if key[0] in coins)
    for coin in sorted(coins):
        try:
            data = _json(session.get(f"{scanner_url}/api/entry-spreads/{coin}", timeout=90, allow_redirects=False))
            if data["base"] != coin or data["sizeUsdt"] != 300:
                raise ValueError("Неверные параметры ответа сканера")
        except Exception as error:
            print(f"[entry_spread/{coin}] Сканер недоступен ({type(error).__name__})", flush=True)
            continue

        for pair in data["pairs"]:
            key = (coin, pair["spotExchange"], pair["quote"], pair["futuresExchange"], pair["futuresSymbol"])
            spread = pair["spreadPct"]
            if spread is None or not isfinite(spread) or spread < _THRESHOLD_PCT or isclose(
                spread, _THRESHOLD_PCT, rel_tol=0, abs_tol=1e-10
            ):
                state.discard(key)
                continue
            if key in state:
                continue
            rate = pair.get("fundingRate")
            rate_note = f"\nПрогноз funding: {rate:+.4%} за выплату" if rate is not None else ""
            quote = pair["quote"]
            send_telegram_broadcast(
                secrets["telegram_token"], secrets["telegram_chat_ids"],
                f"🔔 {coin} · спред входа {spread:+.2f}% ({pair['spreadUsdt']:+.2f} USDT)\n"
                f"Спот: купить на 300 USDT · {pair['spotExchange']} ({quote}) · "
                f"{pair['spotPrice']:.8g}\n"
                f"Фьючерс: открыть шорт · {pair.get('futuresLabel') or pair['futuresExchange']} "
                f"{pair['futuresSymbol']} · {pair['futuresPrice']:.8g}\n"
                f"Объём обеих ног: {pair['quantity']:.8g} {coin} · без комиссий{rate_note}",
            )
            state.add(key)


def entry_spread_alert_loop(secrets):
    scanner_url, username, password = (os.environ[name] for name in _SCANNER_VARIABLES)
    scanner_url = scanner_url.rstrip("/")
    parsed = urlsplit(scanner_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        print("[entry_spread] ENTRY_SCAN_URL должен содержать HTTPS-адрес сканера без пути.", flush=True)
        return

    print("[entry_spread] Почасовая проверка с 08:00 до 00:00 МСК, 300 USDT, спред строго выше 1%.", flush=True)
    state = set()
    while True:
        now = datetime.now(MSK)
        scheduled = _next_check(now)
        time.sleep((scheduled - now).total_seconds())
        if not timedelta(0) <= datetime.now(MSK) - scheduled < timedelta(minutes=1):
            continue
        try:
            with requests.Session() as session:
                login = _json(session.post(
                    f"{scanner_url}/api/login", json={"username": username, "password": password},
                    timeout=10, allow_redirects=False,
                ))
                if login.get("role") != "owner":
                    raise ValueError("Для сканера нужен аккаунт владельца")
                check_entry_spreads(secrets, state, session, scanner_url)
        except Exception as error:
            print(f"[entry_spread] Ошибка часовой проверки ({type(error).__name__})", flush=True)
