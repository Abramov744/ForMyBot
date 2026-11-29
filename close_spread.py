"""Оценка закрытия арбитражных пар по публичным стаканам."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from math import isfinite

import requests
from gspread.utils import ValueRenderOption

from balances import (
    fetch_bingx_spot_balance, fetch_bybit_spot_available, fetch_gate_spot_balance,
    fetch_htx_spot_balance, fetch_kucoin_spot_balance, fetch_ourbit_spot_balance,
)

from entry_price import _base_asset, _fetch_gate_contract_multiplier, _fetch_htx_contract_size
from funding_report import (
    BINGX_BASE_URL, DYDX_INDEXER_BASE_URL, HTX_BASE_URL, LIGHTER_BASE_URL,
    OURBIT_BASE_URL, _get_bingx_proxies, _get_dydx_proxies, _get_gate_proxies,
    _get_htx_proxies, _get_kucoin_proxies, _get_ourbit_proxies, _get_proxies,
    fetch_lighter_markets,
)
from sheets_sync import (
    _COL_COIN, _COL_EXCHANGE2, _COL_STATUS, _FIRST_DATA_ROW,
    _extract_coin_base, _open_worksheet, _with_sheets_retry,
)
from short_position_tracker import _OPEN_SHORTS_FETCHERS

_COL_SPOT_EXCHANGE = 11  # M, считая от B
_SPOT_BALANCE_FETCHERS = {
    "gate": fetch_gate_spot_balance,
    "kucoin": fetch_kucoin_spot_balance,
    "htx": fetch_htx_spot_balance,
    "bingx": fetch_bingx_spot_balance,
    "ourbit": fetch_ourbit_spot_balance,
}


def _spot_available(exchange, secrets):
    api_key = secrets[f"{exchange}_api_key"]
    api_secret = secrets[f"{exchange}_api_secret"]
    if exchange == "bybit":
        return fetch_bybit_spot_available(api_key, api_secret)
    args = (api_key, api_secret)
    if exchange == "kucoin":
        args += (secrets["kucoin_api_passphrase"],)
    return _SPOT_BALANCE_FETCHERS[exchange](*args, available_only=True)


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
        return _get("https://api.kucoin.com/api/v1/market/orderbook/level2_100",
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
    if exchange == "aster":
        return _get("https://fapi.asterdex.com/fapi/v3/depth",
                    {"symbol": symbol, "limit": 100})["asks"]
    if exchange == "bybit":
        return _bybit_book(symbol, "linear", "a")
    if exchange == "gate":
        return _gate_book(symbol, True, "asks")
    if exchange == "kucoin":
        return _get("https://api-futures.kucoin.com/api/v1/level2/depth100",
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


def _short_coin_qty(exchange, short):
    """Переводит объём линейного шорта из контрактов в монеты."""
    if "book_qty" not in short:
        return short["qty"]
    symbol = short["symbol"]
    if exchange == "gate":
        multiplier = _fetch_gate_contract_multiplier(symbol, strict=True)
    elif exchange == "htx":
        multiplier = _fetch_htx_contract_size(symbol, strict=True)
    elif exchange == "kucoin":
        contract = _get(f"https://api-futures.kucoin.com/api/v1/contracts/{symbol}",
                        proxies=_get_kucoin_proxies())["data"]
        if contract["isInverse"] or contract["quoteCurrency"] not in ("USDT", "USDC"):
            raise ValueError("Для расчёта нужен линейный контракт с котировкой USDT или USDC")
        multiplier = float(contract["multiplier"])
    else:
        raise ValueError("Неизвестная единица объёма шорта")
    if not isfinite(multiplier) or multiplier <= 0:
        raise ValueError("Некорректный множитель контракта")
    return short["book_qty"] * multiplier


def _vwap(levels, qty, *, selling):
    if not isfinite(qty) or qty <= 0:
        raise ValueError("нужен положительный объём закрытия")
    parsed = [(float(price), float(size)) for price, size, *_ in levels]
    if any(not isfinite(price) or price <= 0 or not isfinite(size) or size < 0 for price, size in parsed):
        raise ValueError("некорректные уровни стакана")
    remaining = qty
    value = 0.0
    for price, size in sorted(parsed, key=lambda level: level[0], reverse=selling):
        filled = min(remaining, size)
        value += filled * price
        remaining -= filled
        if remaining <= qty * 1e-12:
            return value / (qty - remaining)
    raise ValueError(f"недостаточно глубины ({qty - remaining:g} из {qty:g})")


def _active_pairs():
    worksheet = _with_sheets_retry(_open_worksheet)
    rows = _with_sheets_retry(worksheet.get, f"B{_FIRST_DATA_ROW}:O",
                             value_render_option=ValueRenderOption.unformatted)
    pairs = defaultdict(list)
    for number, row in enumerate(rows, _FIRST_DATA_ROW):
        fields = row + [None] * (_COL_EXCHANGE2 + 1 - len(row))
        coin, status, spot, future = (fields[index] for index in (
            _COL_COIN, _COL_STATUS, _COL_SPOT_EXCHANGE, _COL_EXCHANGE2,
        ))
        if coin and str(status).strip().lower() == "active":
            key = (str(future or "").strip().lower(), _extract_coin_base(str(coin)))
            pairs[key].append((number, str(spot or "").strip().lower().removesuffix(" spot")))
    return pairs


def build_close_spread_report(secrets):
    pairs = _active_pairs()
    spot_pairs = defaultdict(int)
    for (_, coin), rows in pairs.items():
        for _, spot in rows:
            spot_pairs[spot, coin] += 1
    lines = []
    pending = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        spot_balances = {}
        markets = {
            exchange: pool.submit(fetch, secrets)
            for exchange, (fetch, key) in _OPEN_SHORTS_FETCHERS.items()
            if key in secrets
        }
        matched = set()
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
                number, spot = rows[0]
                label = f"{coin} · {spot or '?'} / {exchange} · строка {number}"
                if not spot or "," in spot or "/" in spot:
                    lines.append(f"{label} — укажите одну спот-биржу в M.")
                    continue
                if spot != "bybit" and spot not in _SPOT_BALANCE_FETCHERS:
                    lines.append(f"{label} — для площадки недоступен баланс спота.")
                    continue
                if spot_pairs[spot, coin] > 1:
                    lines.append(f"{label} — один баланс спота указан в нескольких активных строках.")
                    continue
                if spot not in spot_balances:
                    spot_balances[spot] = pool.submit(_spot_available, spot, secrets)
                short = positions[0]
                pending.append((
                    label, coin, short, spot_balances[spot],
                    pool.submit(_spot_bids, spot, coin),
                    pool.submit(_short_asks, exchange, short["symbol"]),
                    pool.submit(_short_coin_qty, exchange, short),
                ))

        for label, coin, short, balance, bids, asks, coin_qty in pending:
            try:
                spot_qty = balance.result().get(coin, 0.0)
                if not isfinite(spot_qty) or spot_qty < 0:
                    raise ValueError("Некорректный остаток спота")
            except Exception as error:
                print(f"[close_spread] {label} / баланс спота: {type(error).__name__}", flush=True)
                lines.append(f"{label} — не удалось получить доступный баланс спота.")
                continue
            if spot_qty == 0:
                lines.append(f"{label} — нет доступного остатка спота.")
                continue
            prices = []
            for leg, book, qty, selling in (
                ("спот", bids, spot_qty, True),
                ("шорт", asks, short.get("book_qty", short["qty"]), False),
            ):
                try:
                    levels = book.result()
                except Exception as error:
                    print(f"[close_spread] {label} / {leg}: {type(error).__name__}", flush=True)
                    lines.append(f"{label} — {leg}: стакан недоступен.")
                    break
                try:
                    prices.append(_vwap(levels, qty, selling=selling))
                except (TypeError, ValueError) as error:
                    print(f"[close_spread] {label} / {leg}: {error}", flush=True)
                    lines.append(f"{label} — {leg}: нет расчёта на полный объём по доступной глубине.")
                    break
            if len(prices) == 2:
                sell, buy = prices
                spread = (sell / buy - 1) * 100
                spread_marker = "🟢" if spread > 0 else "🔴" if spread < 0 else "⚪"
                try:
                    short_qty = coin_qty.result()
                    cash_difference = spot_qty * sell - short_qty * buy
                    amount = f"{cash_difference:+.2f} USDT"
                except Exception as error:
                    print(f"[close_spread] {label} / объём шорта: {type(error).__name__}", flush=True)
                    amount = "сумма недоступна: не удалось перевести контракты в монеты"
                lines.append(
                    f"{label}\nСпот продать: {spot_qty:g} @ {sell:.8g} · шорт выкупить: "
                    f"{short.get('book_qty', short['qty']):g} "
                    f"{'контр.' if 'book_qty' in short else 'монет'} @ {buy:.8g}\n"
                    f"{spread_marker} Спред: {spread:+.2f}% · Разница сумм: {amount}"
                )
    for (exchange, coin), rows in pairs.items():
        if (exchange, coin) not in matched:
            for number, _ in rows:
                lines.append(f"{coin} · {exchange or '?'} · строка {number} — открытый шорт не подтверждён.")
    return lines
