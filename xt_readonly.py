"""Проверка чтения сделки XT: python -m xt_readonly CTUSDT."""
import argparse
import hashlib
import hmac
import os
import re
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
        raise RuntimeError(f"XT API code={code!r}")
    return payload["result"]


def fetch_spot_fills(symbol, credentials):
    return _get(_SPOT, "/v4/trade", {"symbol": symbol, "bizType": "SPOT", "limit": 20}, credentials)["items"]


def fetch_open_shorts(symbol, credentials):
    positions = _get(_FUTURES, "/future/user/v1/position/list", credentials=credentials)
    return [p for p in positions if p["symbol"].lower() == symbol
            and p["positionSide"].upper() == "SHORT" and Decimal(p["positionSize"]) != 0]


def fetch_contract_size(symbol):
    contracts = _get(_FUTURES, "/future/market/v1/public/symbol/list")
    for item in contracts:
        if item["symbol"].lower() == symbol and item["contractType"] == "PERPETUAL":
            size = Decimal(item["contractSize"])
            if size.is_finite() and size > 0:
                return size
    raise ValueError(f"Не найден размер линейного перпетуала {symbol}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    args = parser.parse_args()
    base = args.symbol.strip().upper().replace("/", "").replace("_", "")
    if not re.fullmatch(r"[A-Z0-9]+USDT", base):
        parser.error("укажите USDT-пару, например CTUSDT")
    symbol = f"{base[:-4].lower()}_usdt"
    credentials = tuple(os.environ.get(name, "").strip() for name in ("XT_API_KEY", "XT_API_SECRET"))
    if not all(credentials):
        parser.error("задайте XT_API_KEY и XT_API_SECRET в переменных среды")

    ok = True
    try:
        shorts = fetch_open_shorts(symbol, credentials)
        print(f"XT {symbol}: открытых шортов — {len(shorts)}")
        if shorts:
            unit = fetch_contract_size(symbol)
            for position in shorts:
                size = abs(Decimal(position["positionSize"]))
                print(f"Шорт: {size} контрактов = {size * unit} монет, вход {position['entryPrice']}")
    except Exception as error:
        print(f"XT {symbol}: чтение фьючерсов не удалось ({error})")
        ok = False

    try:
        fills = fetch_spot_fills(symbol, credentials)
        buys = [trade for trade in fills if trade["orderSide"].upper() == "BUY"]
        print(f"XT {symbol}: покупок среди последних {len(fills)} исполнений — {len(buys)}")
        for trade in buys[:3]:
            print(f"Спот: {trade['quantity']} монет по {trade['price']} USDT")
    except Exception as error:
        print(f"XT {symbol}: чтение спота не удалось ({error})")
        ok = False

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
