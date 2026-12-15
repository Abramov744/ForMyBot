"""Чтение спотовых и фьючерсных данных XT.COM."""
import hashlib
import hmac
import time
from decimal import Decimal
from urllib.parse import urlencode

import requests

_SPOT = "https://sapi.xt.com"
_FUTURES = "https://fapi.xt.com"


def _get(host, path, params=None, credentials=None):
    query = sorted((params or {}).items())
    headers = {}
    if credentials is not None:
        key, secret = credentials
        timestamp = str(time.time_ns() // 1_000_000)
        fields = {"xt-validate-appkey": key, "xt-validate-timestamp": timestamp}
        parts = [path]
        if host == _SPOT:
            fields.update({"xt-validate-algorithms": "HmacSHA256", "xt-validate-recvwindow": "5000"})
            parts.insert(0, "GET")
        if query:
            parts.append("&".join(f"{name}={value}" for name, value in query) if host == _SPOT else urlencode(query))
        prefix = "&".join(f"{name}={value}" for name, value in sorted(fields.items()))
        signature = hmac.new(secret.encode(), "#".join([prefix, *parts]).encode(), hashlib.sha256)
        headers = {**fields, "xt-validate-signature": signature.hexdigest()}

    response = requests.get(host + path, params=query, headers=headers, timeout=15, allow_redirects=False)
    response.raise_for_status()
    payload = response.json()
    code = payload.get("rc" if host == _SPOT else "returnCode")
    if str(code) != "0":
        raise RuntimeError(f"XT {path}: API code={code!r}")
    return payload["result"]


def fetch_positions(credentials):
    return _get(_FUTURES, "/future/user/v1/position/list", credentials=credentials)


def fetch_contract_sizes():
    contracts = _get(_FUTURES, "/future/market/v1/public/symbol/list")
    sizes = {item["symbol"].lower(): Decimal(item["contractSize"])
             for item in contracts if item["contractType"] == "PERPETUAL"}
    return {symbol: size for symbol, size in sizes.items() if size.is_finite() and size > 0}


def fetch_contract_size(symbol):
    return fetch_contract_sizes()[symbol.lower()]


def credentials_from_secrets(secrets):
    return secrets["xt_api_key"], secrets["xt_api_secret"]


def fetch_spot_trades(credentials, symbol, start_ms, end_ms, side):
    def get_window(start, end):
        data = _get(_SPOT, "/v4/trade", {
            "symbol": symbol, "bizType": "SPOT", "startTime": start, "endTime": end - 1, "limit": 100,
        }, credentials)
        return data, "time"
    return [{"price": float(trade["price"]), "qty": float(trade["quantity"]), "side": side}
            for trade in _window_records(get_window, start_ms, end_ms)
            if trade["orderSide"].lower() == side]


def _window_records(fetch, start_ms, end_ms):
    if start_ms >= end_ms:
        return []
    data, time_field = fetch(start_ms, end_ms)
    if data["hasNext"]:
        if end_ms - start_ms == 1:
            raise RuntimeError("XT вернула неполную историю за одну миллисекунду")
        middle = (start_ms + end_ms) // 2
        # Если сервер игнорирует границы запроса, разбивать дальше небезопасно.
        if not data["items"] or any(not start_ms <= int(item[time_field]) < end_ms for item in data["items"]):
            raise RuntimeError("XT не применила границы периода")
        return _window_records(fetch, start_ms, middle) + _window_records(fetch, middle, end_ms)
    return [item for item in data["items"] if start_ms <= int(item[time_field]) < end_ms]


def fetch_funding(credentials, start_ms, end_ms, symbol=None):
    def get_window(start, end):
        params = {"startTime": start, "endTime": end - 1, "limit": 100}
        if symbol is not None:
            params["symbol"] = symbol.lower()
        data = _get(_FUTURES, "/future/user/v1/balance/funding-rate-list", params, credentials)
        return data, "createdTime"
    return [{"symbol": item["symbol"].upper(), "income": float(item["cast"]),
             "asset": item["coin"].upper(), "time_ms": int(item["createdTime"]),
             "side": item["positionSide"].upper()}
            for item in _window_records(get_window, start_ms, end_ms)]


def fetch_predicted_rate(symbol):
    data = _get(_FUTURES, "/future/market/v1/public/q/funding-rate", {"symbol": symbol.lower()})
    return float(data["fundingRate"]), int(data["nextCollectionTime"]), float(data["collectionInternal"])


def fetch_rate_history(symbol, start_ms, end_ms):
    if start_ms >= end_ms:
        return []
    params = {"symbol": symbol.lower(), "limit": 200}
    points = {}
    oldest_seen = None
    while True:
        data = _get(_FUTURES, "/future/market/v1/public/q/funding-rate-record", params)
        items = data["items"]
        if not items:
            break

        oldest = min(items, key=lambda item: int(item["createdTime"]))
        oldest_ms = int(oldest["createdTime"])
        if oldest_seen is not None and oldest_ms >= oldest_seen:
            print(f"[XT/chart] История ставок {symbol} повторяет предыдущую страницу.", flush=True)
            break
        for item in items:
            timestamp = int(item["createdTime"])
            interval_seconds = float(item.get("collectionInternal") or 0)
            if start_ms <= timestamp < end_ms and interval_seconds > 0:
                points[timestamp] = (float(item["fundingRate"]), interval_seconds / 3600)

        if oldest_ms <= start_ms or not data.get("hasNext"):
            break
        cursor = oldest.get("id")
        if cursor is None:
            print(f"[XT/chart] Для {symbol} отсутствует ID следующей страницы.", flush=True)
            break
        params = {**params, "id": cursor}
        oldest_seen = oldest_ms

    return [(timestamp, *points[timestamp]) for timestamp in sorted(points)]


def fetch_closed_positions(credentials, start_ms, end_ms, symbol=None):
    def get_window(start, end):
        params = {"startTime": start, "endTime": end - 1, "limit": 100}
        if symbol is not None:
            params["symbol"] = symbol.lower()
        return _get(_FUTURES, "/future/trade/v1/position/list-history", params, credentials), "closeTime"
    return _window_records(get_window, start_ms, end_ms)


def fetch_funding_symbols(credentials, start_ms, end_ms):
    positions = fetch_positions(credentials) + fetch_closed_positions(credentials, start_ms, end_ms)
    return {item["symbol"].lower() for item in positions if item["symbol"].lower().endswith("_usdt")}


def fetch_spot_wallet(credentials):
    data = _get(_SPOT, "/v4/balances", credentials=credentials)
    return {item["currency"].upper(): float(item["totalAmount"]) for item in data["assets"]
            if float(item["totalAmount"]) > 0}


def fetch_spot_prices():
    data = _get(_SPOT, "/v4/public/ticker/24h")
    return {item["s"].split("_")[0].upper(): float(item["c"])
            for item in data if item["s"].lower().endswith("_usdt")}


def fetch_futures_wallet(credentials):
    return _get(_FUTURES, "/future/user/v1/balance/list", credentials=credentials)


def usdt_wallet_margin(credentials):
    return sum(float(item["walletBalance"]) for item in fetch_futures_wallet(credentials)
               if item["coin"].upper() == "USDT")


def position_pnl(position, contract_size):
    quantity = abs(float(position["positionSize"])) * float(contract_size)
    direction = -1 if position["positionSide"].upper() == "SHORT" else 1
    return (float(position["markPrice"]) - float(position["entryPrice"])) * quantity * direction


def fetch_liquidation_prices(credentials):
    data = _get(_FUTURES, "/future/user/v1/position/break-list", credentials=credentials)
    return {(item["symbol"].upper(), item["positionSide"].upper()): float(item["breakPrice"])
            for item in data}


def fetch_close_price(credentials, symbol, since_ms):
    history = fetch_closed_positions(credentials, since_ms, time.time_ns() // 1_000_000 + 1, symbol)
    rows = [item for item in history if item["symbol"].upper() == symbol.upper()
            and item["positionSide"].upper() == "SHORT"]
    return float(max(rows, key=lambda item: int(item["closeTime"]))["closePrice"]) if rows else None


def fetch_book(symbol, *, futures):
    if futures:
        data = _get(_FUTURES, "/future/market/v1/public/q/depth",
                    {"symbol": symbol.lower(), "level": 50})
        return data["a"]
    return _get(_SPOT, "/v4/public/depth", {"symbol": symbol.lower(), "limit": 100})["bids"]
