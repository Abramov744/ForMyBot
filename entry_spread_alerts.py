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


def _send_coin_alert(secrets, coin, spreads):
    lines = [f"🔔 {coin} · спред входа на 300 USDT"]
    for (spot, short), amount in sorted(spreads.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"{spot} → {short}: {amount:+.2f} USDT")
    text = "\n".join(lines)
    token, chat_ids = secrets["telegram_token"], secrets["telegram_chat_ids"]
    if len(text.encode("utf-16-le")) // 2 <= 4096:
        send_telegram_broadcast(token, chat_ids, text)
        return
    # Telegram ограничивает длину текста. Один файл сохраняет все строки
    # для монеты в одном уведомлении даже при большом числе пар.
    for chat_id in chat_ids:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendDocument",
                data={"chat_id": chat_id, "caption": lines[0]},
                files={"document": (f"{coin}-spreads.txt", text.encode("utf-8"), "text/plain")},
                timeout=30,
            )
            response.raise_for_status()
        except requests.RequestException as error:
            print(f"[entry_spread/{coin}] Не удалось отправить список ({type(error).__name__})", flush=True)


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

        spreads = {}
        notified = set()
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
            amount = pair["spreadUsdt"]
            if amount is None or not isfinite(amount):
                continue
            exchanges = (pair["spotExchange"], pair.get("futuresLabel") or pair["futuresExchange"])
            spreads[exchanges] = max(spreads.get(exchanges, amount), amount)
            notified.add(key)
        if spreads:
            _send_coin_alert(secrets, coin, spreads)
            state.update(notified)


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
