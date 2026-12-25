"""Алерты и ручная проверка спреда входа по избранному в funding-tracker."""
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from math import isclose, isfinite
from urllib.parse import urlsplit

import requests

from funding_report import MSK, send_telegram_broadcast

_SCANNER_VARIABLES = ("ENTRY_SCAN_URL", "ENTRY_SCAN_USERNAME", "ENTRY_SCAN_PASSWORD")
_THRESHOLD_PCT = 1.0
_SIZE_USDT = 300


class ScannerConfigError(ValueError):
    """Не заданы или некорректны параметры подключения к сканеру."""


def _scanner_config():
    if not all(os.environ.get(name) for name in _SCANNER_VARIABLES):
        raise ScannerConfigError("Задайте ENTRY_SCAN_URL, ENTRY_SCAN_USERNAME и ENTRY_SCAN_PASSWORD.")
    scanner_url, username, password = (os.environ[name] for name in _SCANNER_VARIABLES)
    scanner_url = scanner_url.rstrip("/")
    try:
        parsed = urlsplit(scanner_url)
    except ValueError:
        raise ScannerConfigError("ENTRY_SCAN_URL должен содержать HTTPS-адрес сканера без пути.") from None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ScannerConfigError("ENTRY_SCAN_URL должен содержать HTTPS-адрес сканера без пути.")
    return scanner_url, username, password


def _next_check(now):
    next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    if 1 <= next_hour.hour < 8:
        return next_hour.replace(hour=8)
    return next_hour


def _json(response):
    response.raise_for_status()
    return response.json()


@contextmanager
def _scanner_session(scanner_url, username, password):
    # Отдельная сессия для каждой проверки: cookie аккаунта владельца
    # не передаётся по редиректам и не разделяется с фоновым алертом.
    with requests.Session() as session:
        login = _json(session.post(
            f"{scanner_url}/api/login", json={"username": username, "password": password},
            timeout=10, allow_redirects=False,
        ))
        if login.get("role") != "owner":
            raise ValueError("Для сканера нужен аккаунт владельца")
        yield session


def _favorite_coins(session, scanner_url):
    favorites = _json(session.get(f"{scanner_url}/api/favorites", timeout=10, allow_redirects=False))["funding"]
    if not isinstance(favorites, list):
        raise ValueError("Некорректный список избранного")
    return sorted({coin for coin in favorites if isinstance(coin, str) and re.fullmatch(r"[A-Z0-9]{1,20}", coin)})


def _coin_spreads(session, scanner_url, coin):
    data = _json(session.get(f"{scanner_url}/api/entry-spreads/{coin}", timeout=90, allow_redirects=False))
    if data["base"] != coin or data["sizeUsdt"] != _SIZE_USDT or not isinstance(data["pairs"], list):
        raise ValueError("Неверные параметры ответа сканера")
    return data["pairs"]


def _best_entry_pairs(pairs):
    """До трёх лучших связок бирж по денежному спреду, без порога алерта."""
    valid = []
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        amount = pair.get("spreadUsdt")
        # Сканер возвращает null при неполном исполнении по стаканам.
        if type(amount) not in (int, float) or not isfinite(amount):
            continue
        if not all(isinstance(pair.get(key), str) and pair[key]
                   for key in ("spotExchange", "quote", "futuresExchange", "futuresSymbol")):
            continue
        valid.append(pair)
    ranked = sorted(valid, key=lambda pair: (
        -pair["spreadUsdt"], pair["spotExchange"], pair["quote"],
        pair["futuresExchange"], pair["futuresSymbol"],
    ))
    # В коротком отчёте котировка и контракт не видны. Как и в алерте,
    # оставляем максимальный спред для каждой отображаемой пары бирж.
    best = []
    seen = set()
    for pair in ranked:
        exchanges = (pair["spotExchange"], pair.get("futuresLabel") or pair["futuresExchange"])
        if exchanges in seen:
            continue
        seen.add(exchanges)
        best.append(pair)
        if len(best) == 3:
            break
    return best


def iter_favorite_entry_spread_reports():
    """Отчёт по каждой избранной монете, не влияющий на состояние алертов."""
    scanner_url, username, password = _scanner_config()
    with _scanner_session(scanner_url, username, password) as session:
        coins = _favorite_coins(session, scanner_url)
        if not coins:
            yield "В избранном вкладки funding пока нет монет."
            return
        # Последовательно, чтобы не умножать параллельные запросы стаканов
        # внутри сканера. Блоки монет затем объединяются в один отчёт.
        for coin in coins:
            header = f"⭐ {coin}"
            try:
                pairs = _best_entry_pairs(_coin_spreads(session, scanner_url, coin))
            except Exception as error:
                print(f"[entry_spread/{coin}] Ошибка ручной проверки ({type(error).__name__})", flush=True)
                yield f"{header}\nНе удалось получить данные сканера."
                continue
            if not pairs:
                yield f"{header}\nНет доступных связок с полным исполнением по стаканам."
                continue
            lines = [header]
            for pair in pairs:
                future = pair.get("futuresLabel") or pair["futuresExchange"]
                lines.append(
                    f"{pair['spotExchange']} → {future}: {pair['spreadUsdt']:+.2f} USDT"
                )
            yield "\n".join(lines)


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
    coins = set(_favorite_coins(session, scanner_url))
    state.intersection_update(key for key in state if key[0] in coins)
    for coin in sorted(coins):
        try:
            pairs = _coin_spreads(session, scanner_url, coin)
        except Exception as error:
            print(f"[entry_spread/{coin}] Сканер недоступен ({type(error).__name__})", flush=True)
            continue

        spreads = {}
        notified = set()
        for pair in pairs:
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
    try:
        scanner_url, username, password = _scanner_config()
    except ScannerConfigError as error:
        print(f"[entry_spread] {error}", flush=True)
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
            with _scanner_session(scanner_url, username, password) as session:
                check_entry_spreads(secrets, state, session, scanner_url)
        except Exception as error:
            print(f"[entry_spread] Ошибка часовой проверки ({type(error).__name__})", flush=True)
