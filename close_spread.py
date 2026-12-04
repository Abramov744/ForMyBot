"""Оценка закрытия арбитражных пар по публичным стаканам."""
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from math import isfinite

import requests
from gspread.utils import ValueRenderOption

from entry_price import _base_asset, _fetch_gate_contract_multiplier, _fetch_htx_contract_size
from funding_report import (
    BINGX_BASE_URL, DYDX_INDEXER_BASE_URL, HTX_BASE_URL, LIGHTER_BASE_URL,
    OURBIT_BASE_URL, _get_bingx_proxies, _get_dydx_proxies, _get_gate_proxies,
    _get_htx_proxies, _get_kucoin_proxies, _get_ourbit_proxies, _get_proxies,
    MSK, fetch_lighter_markets, send_telegram_broadcast,
)
from sheets_sync import (
    _COL_COIN, _COL_EXCHANGE2, _COL_STATUS, _FIRST_DATA_ROW,
    _extract_coin_base, _open_worksheet, _with_sheets_retry,
)
from short_position_tracker import _OPEN_SHORTS_FETCHERS

_COL_SPOT_EXCHANGE = 11  # M, считая от B
_COL_COIN_QTY = 21  # W, считая от B
_ALERT_THRESHOLD_PCT = 0.0
_OURBIT_FUTURES_URL = "https://futures.ourbit.com"


def _get(url, params=None, proxies=None):
    response = requests.get(url, params=params, proxies=proxies, timeout=10)
    response.raise_for_status()
    return response.json()


def _bybit_book(symbol, category, side):
    data = _get("https://api.bybit.com/v5/market/orderbook", {
        "category": category, "symbol": symbol, "limit": 200,
    }, _get_proxies())
    return data["result"][side]


def _gate_book(symbol, futures, side):
    path, param = ("futures/usdt/order_book", "contract") if futures else ("spot/order_book", "currency_pair")
    data = _get(f"https://api.gateio.ws/api/v4/{path}", {param: symbol, "limit": 100}, _get_gate_proxies())
    if futures:
        return [(level["p"], level["s"]) for level in data[side]]
    return data[side]


def _spot_bids(exchange, coin):
    if exchange == "bybit":
        return _bybit_book(f"{coin}USDT", "spot", "b")
    if exchange == "gate":
        return _gate_book(f"{coin}_USDT", False, "bids")
    if exchange == "kucoin":
        return _get("https://api.kucoin.com/api/v3/market/orderbook/level2_100",
                    {"symbol": f"{coin}-USDT"}, _get_kucoin_proxies())["data"]["bids"]
    if exchange == "htx":
        return _get("https://api.huobi.pro/market/depth",
                    {"symbol": f"{coin.lower()}usdt", "type": "step0"}, _get_htx_proxies())["tick"]["bids"]
    if exchange == "bingx":
        return _get(f"{BINGX_BASE_URL}/openApi/spot/v1/market/depth",
                    {"symbol": f"{coin}-USDT", "limit": 100}, _get_bingx_proxies())["data"]["bids"]
    if exchange == "ourbit":
        return _get(f"{OURBIT_BASE_URL}/api/v3/depth",
                    {"symbol": f"{coin}USDT", "limit": 100}, _get_ourbit_proxies())["bids"]
    raise ValueError(f"Для спот-площадки {exchange} нет адаптера стакана")


def _short_asks(exchange, symbol):
    if exchange == "ourbit":
        book = _get(f"{_OURBIT_FUTURES_URL}/api/v1/contract/depth/{symbol}",
                    {"limit": 100}, _get_ourbit_proxies())
        return book["data"]["asks"]
    if exchange == "aster":
        return _get("https://fapi.asterdex.com/fapi/v1/depth",
                    {"symbol": symbol, "limit": 1000})["asks"]
    if exchange == "bybit":
        return _bybit_book(symbol, "linear", "a")
    if exchange == "gate":
        return _gate_book(symbol, True, "asks")
    if exchange == "kucoin":
        return _get("https://api-futures.kucoin.com/api/v1/level2/snapshot",
                    {"symbol": symbol}, _get_kucoin_proxies())["data"]["asks"]
    if exchange == "htx":
        return _get(f"{HTX_BASE_URL}/linear-swap-ex/market/depth",
                    {"contract_code": symbol, "type": "step0"}, _get_htx_proxies())["tick"]["asks"]
    if exchange == "dydx":
        data = _get(f"{DYDX_INDEXER_BASE_URL}/v4/orderbooks/perpetualMarket/{symbol}",
                    proxies=_get_dydx_proxies())
        return [(level["price"], level["size"]) for level in data["asks"]]
    if exchange == "lighter":
        market_id = next((key for key, ticker in fetch_lighter_markets().items() if ticker == symbol), None)
        if market_id is None:
            raise ValueError(f"Рынок Lighter {symbol} не найден")
        data = _get(f"{LIGHTER_BASE_URL}/api/v1/orderBookOrders", {"market_id": market_id, "limit": 100})
        return [(level["price"], level["remaining_base_amount"]) for level in data["asks"]]
    raise ValueError(f"Для биржи шорта {exchange} нет адаптера стакана")


def _short_book_unit(exchange, symbol):
    """Количество монет в единице объёма фьючерсного стакана."""
    if exchange == "gate":
        multiplier = _fetch_gate_contract_multiplier(symbol, strict=True)
    elif exchange == "htx":
        multiplier = _fetch_htx_contract_size(symbol, strict=True)
    elif exchange == "ourbit":
        data = _get(f"{_OURBIT_FUTURES_URL}/api/v1/contract/detail", proxies=_get_ourbit_proxies())
        contract = next((item for item in data["data"] if item.get("symbol") == symbol), None)
        if contract is None:
            raise ValueError(f"Контракт OurBit {symbol} не найден")
        multiplier = float(contract["contractSize"])
    elif exchange == "kucoin":
        contract = _get(f"https://api-futures.kucoin.com/api/v1/contracts/{symbol}",
                        proxies=_get_kucoin_proxies())["data"]
        if contract["isInverse"] or contract["quoteCurrency"] not in ("USDT", "USDC"):
            raise ValueError("Для расчёта нужен линейный контракт с котировкой USDT или USDC")
        multiplier = float(contract["multiplier"])
    else:
        return 1.0
    if not isfinite(multiplier) or multiplier <= 0:
        raise ValueError("Некорректный множитель контракта")
    return multiplier


def _sorted_levels(levels, *, selling):
    parsed = [(float(price), float(size)) for price, size, *_ in levels]
    if any(not isfinite(price) or price <= 0 or not isfinite(size) or size < 0 for price, size in parsed):
        raise ValueError("некорректные уровни стакана")
    return sorted(parsed, key=lambda level: level[0], reverse=selling)


def _vwap(levels, qty):
    remaining = qty
    value = 0.0
    for price, size in levels:
        filled = min(remaining, size)
        value += filled * price
        remaining -= filled
        if remaining <= qty * 1e-12:
            return value / (qty - remaining)
    raise ValueError(f"недостаточно глубины ({qty - remaining:g} из {qty:g})")


def _spread_at_100_usdt(bids, asks, position_qty, coins_per_unit):
    """Выкуп шорта на 100 USDT и продажа того же числа монет на споте."""
    remaining = 100.0
    coin_qty = 0.0
    for price, size in asks:
        take = min(size * coins_per_unit, position_qty - coin_qty, remaining / price)
        coin_qty += take
        remaining -= take * price
        if remaining <= 1e-9:
            break
    else:
        raise ValueError("не хватает объёма позиции или глубины шорта на 100 USDT")
    return _vwap(bids, coin_qty) * coin_qty - 100.0


def _active_pairs():
    worksheet = _with_sheets_retry(_open_worksheet)
    rows = _with_sheets_retry(worksheet.get, f"B{_FIRST_DATA_ROW}:W",
                             value_render_option=ValueRenderOption.unformatted)
    pairs = defaultdict(list)
    for number, row in enumerate(rows, _FIRST_DATA_ROW):
        fields = row + [None] * (_COL_COIN_QTY + 1 - len(row))
        coin, status, spot, future, qty = (fields[index] for index in (
            _COL_COIN, _COL_STATUS, _COL_SPOT_EXCHANGE, _COL_EXCHANGE2, _COL_COIN_QTY,
        ))
        if coin and str(status).strip().lower() == "active":
            exchange = str(future or "").strip().lower()
            if exchange in ("aurbit", "orbit"):
                exchange = "ourbit"
            key = (exchange, _extract_coin_base(str(coin)))
            pairs[key].append((number, str(spot or "").strip().lower().removesuffix(" spot"), qty))
    return pairs


def build_close_spread_report(secrets, *, min_spread=None):
    pairs = _active_pairs()
    lines = []
    alerts = []
    pending = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        markets = {
            exchange: pool.submit(fetch, secrets)
            for exchange, (fetch, key) in _OPEN_SHORTS_FETCHERS.items()
            if key in secrets
        }
        matched = set()
        positions_to_price = []
        for exchange, future in markets.items():
            try:
                shorts = future.result()
            except Exception as error:
                print(f"[close_spread/{exchange}] Ошибка получения шортов ({type(error).__name__})", flush=True)
                lines.append(f"{exchange} — биржа не вернула список открытых шортов.")
                continue
            shorts_by_coin = defaultdict(list)
            for short in shorts:
                shorts_by_coin[_base_asset(exchange, short["symbol"])].append(short)
            for coin, positions in sorted(shorts_by_coin.items()):
                key = (exchange, coin)
                matched.add(key)
                label = f"{coin} · {exchange}"
                rows = pairs.get(key, [])
                if len(positions) != 1 or len(rows) != 1:
                    lines.append(f"{label} — нужна одна открытая позиция и одна активная строка (найдено {len(positions)} и {len(rows)}).")
                    continue
                positions_to_price.append((exchange, coin, positions[0]["symbol"], rows[0]))

        # Для OurBit открытый шорт определяется по статусу строки, поэтому
        # показываем оценку в ручном отчёте без фоновой рассылки.
        for (exchange, coin), rows in pairs.items():
            if exchange != "ourbit":
                continue
            matched.add((exchange, coin))
            if min_spread is None:
                positions_to_price.extend((exchange, coin, f"{coin}_USDT", row) for row in rows)

        for exchange, coin, symbol, (number, spot, qty_cell) in positions_to_price:
            label = f"{coin} · {spot or '?'} / {exchange} · строка {number}"
            if exchange == "ourbit":
                label += " · позиция указана в таблице"
            if not spot or "," in spot or "/" in spot:
                lines.append(f"{label} — укажите одну спот-биржу в M.")
                continue
            try:
                qty = float(qty_cell)
                if not isfinite(qty) or qty <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                lines.append(f"{label} — в W нужен положительный объём в монетах.")
                continue
            pending.append((
                label, qty,
                pool.submit(_spot_bids, spot, coin),
                pool.submit(_short_asks, exchange, symbol),
                pool.submit(_short_book_unit, exchange, symbol),
            ))

        for label, qty, bids, asks, book_unit in pending:
            try:
                coins_per_unit = book_unit.result()
            except Exception as error:
                print(f"[close_spread] {label} / множитель контракта: {type(error).__name__}", flush=True)
                lines.append(f"{label} — не удалось перевести объём W в единицы стакана шорта.")
                continue
            try:
                spot_levels = _sorted_levels(bids.result(), selling=True)
                short_levels = _sorted_levels(asks.result(), selling=False)
            except Exception as error:
                print(f"[close_spread] {label} / стаканы: {type(error).__name__}", flush=True)
                lines.append(f"{label} — не удалось получить стаканы для расчёта.")
                continue

            details = [label, f"Объём W: {qty:g} монет"]
            try:
                sell = _vwap(spot_levels, qty)
                buy = _vwap(short_levels, qty / coins_per_unit)
            except ValueError as error:
                print(f"[close_spread] {label} / полный объём: {error}", flush=True)
                if min_spread is not None:
                    continue
                details.append("Недостаточно глубины для закрытия всего объёма W.")
            else:
                spread = (sell / buy - 1) * 100
                if min_spread is not None and spread < min_spread:
                    continue
                spread_marker = "🟢" if spread > 0 else "🔴" if spread < 0 else "⚪"
                spot_value = qty * sell
                short_value = qty * buy
                details.extend((
                    f"Спот продать: {sell:.8g} · {spot_value:.2f} USDT",
                    f"Шорт выкупить: {buy:.8g} · {short_value:.2f} USDT",
                    f"{spread_marker} Спред: {spread:+.2f}% · Разница сумм: {spot_value - short_value:+.2f} USDT",
                ))

            try:
                partial_spread = _spread_at_100_usdt(spot_levels, short_levels, qty, coins_per_unit)
            except ValueError:
                details.append("Спред на 100 USDT: недостаточно объёма позиции или глубины стакана.")
            else:
                marker = "🟢" if round(partial_spread, 2) > 0 else "🔴" if round(partial_spread, 2) < 0 else "⚪"
                details.append(f"{marker} Спред на 100 USDT: {partial_spread:+.2f} USD")
            (lines if min_spread is None else alerts).append("\n".join(details))
    for (exchange, coin), rows in pairs.items():
        if (exchange, coin) not in matched:
            for number, _, _ in rows:
                lines.append(f"{coin} · {exchange or '?'} · строка {number} — открытый шорт не подтверждён.")
    return lines if min_spread is None else alerts


def _next_close_spread_check(now):
    """Следующий часовой запуск в интервале 07:00–23:00 МСК включительно."""
    next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return next_hour.replace(hour=max(7, next_hour.hour))


def check_close_spread_alerts(secrets):
    for report in build_close_spread_report(secrets, min_spread=_ALERT_THRESHOLD_PCT):
        send_telegram_broadcast(
            secrets["telegram_token"], secrets["telegram_chat_ids"],
            f"🔔 Спред закрытия от {_ALERT_THRESHOLD_PCT:g}% · без комиссий\n\n{report}",
        )


def close_spread_alert_loop(secrets):
    print(f"[close_spread] Проверка каждый час с 07:00 до 23:00 МСК, порог {_ALERT_THRESHOLD_PCT:g}%.", flush=True)
    while True:
        now = datetime.now(MSK)
        scheduled = _next_close_spread_check(now)
        time.sleep((scheduled - now).total_seconds())
        # После паузы процесса не догоняем пропущенные часовые проверки.
        if not timedelta(0) <= datetime.now(MSK) - scheduled < timedelta(minutes=1):
            continue
        try:
            check_close_spread_alerts(secrets)
        except Exception as error:
            print(f"[close_spread] Ошибка фоновой проверки ({type(error).__name__})", flush=True)
