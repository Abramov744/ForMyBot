#!/usr/bin/env python3
"""Регистрация спотовых покупок OurBit в таблице по User Data Stream.

В приватных обновлениях ордера OurBit передаёт символ, накопленный объём
исполнения и среднюю цену. Эти значения записываются в колонки B/D/M/O/W/X,
которые уже использует оценка funding OurBit.
"""

import json
import math
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import unquote, urlsplit

import gspread
import requests
import websocket

from entry_price import _base_asset
from funding_report import MSK, OURBIT_BASE_URL, _get_ourbit_proxies
from sheets_sync import (
    _FIRST_DATA_ROW,
    _open_worksheet,
    _with_sheets_retry,
)


_WS_URL = "wss://wbs.ourbit.com/ws?listenKey={}"
_USER_DATA_STREAM_URL = f"{OURBIT_BASE_URL}/api/v3/userDataStream"
_PRIVATE_ORDERS_CHANNEL = "spot@private.orders.v3.api"
_KEEPALIVE_INTERVAL_S = 30 * 60
_RECONNECT_DELAY_S = 30
_OURBIT_SPOT_LABEL = "OurBit spot"

# Offsets in B:X.
_COL_COIN = 0
_COL_OPEN_TIME = 2
_COL_SPOT_EXCHANGE = 11
_COL_FUTURES_EXCHANGE = 13
_COL_SPOT_QTY = 21
_COL_SPOT_PRICE = 22


def _websocket_proxy_options() -> dict:
    """Преобразует HTTP(S)_PROXY/OURBIT_PROXY для websocket-client.

    websocket-client подключается к HTTP-прокси методом CONNECT. HTTPS-прокси
    через эту схему библиотекой не поддерживаются — тогда остаётся прямое
    соединение, как при отсутствии прокси.
    """
    proxies = _get_ourbit_proxies()
    proxy_url = (proxies or {}).get("https") or (proxies or {}).get("http")
    if not proxy_url:
        return {}
    try:
        parsed = urlsplit(proxy_url)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            return {}
        options = {
            "http_proxy_host": parsed.hostname,
            "http_proxy_port": parsed.port or 80,
            "proxy_type": "http",
        }
        if parsed.username is not None:
            options["http_proxy_auth"] = (
                unquote(parsed.username), unquote(parsed.password or ""),
            )
        return options
    except ValueError:
        return {}


def _stream_request(method: str, api_key: str, listen_key: str | None = None) -> dict:
    """Эндпоинты User Data Stream используют заголовок API-ключа без подписи.
    Не включать API-ключ и listenKey в журнал."""
    params = {"listenKey": listen_key} if listen_key else None
    try:
        response = requests.request(
            method,
            _USER_DATA_STREAM_URL,
            headers={"X-OURBIT-APIKEY": api_key},
            params=params,
            timeout=20,
            proxies=_get_ourbit_proxies(),
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"сетевой сбой ({type(exc).__name__})") from None

    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok:
        code = data.get("code") if isinstance(data, dict) else None
        raise RuntimeError(f"HTTP {response.status_code}, code={code or 'unknown'}")
    if isinstance(data, dict) and data.get("code") not in (None, 0, "0", 200, "200"):
        raise RuntimeError(f"code={data.get('code')}")
    if not isinstance(data, dict):
        raise RuntimeError("неожиданный формат ответа")
    return data


def _create_listen_key(api_key: str) -> str:
    data = _stream_request("POST", api_key)
    listen_key = data.get("listenKey")
    if not isinstance(listen_key, str) or not listen_key:
        raise RuntimeError("OurBit не вернула listenKey")
    return listen_key


def _parse_sheet_time(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        serial = float(value)
    except (TypeError, ValueError):
        serial = None
    if serial is not None and math.isfinite(serial):
        local_time = datetime(1899, 12, 30) + timedelta(days=serial)
        return int(local_time.replace(tzinfo=MSK).timestamp() * 1000)
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=MSK).timestamp() * 1000)
        except ValueError:
            continue
    return None


def _format_msk_time(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=MSK).strftime("%Y-%m-%d %H:%M:%S")


def _positive_float(source: dict, *keys: str) -> float | None:
    for key in keys:
        value = source.get(key)
        if value in (None, ""):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number > 0:
            return number
    return None


def _order_is_buy(order: dict) -> bool:
    side = str(order.get("S", "")).strip().upper()
    return side in ("1", "BUY")


def _order_has_fill(order: dict, qty: float) -> bool:
    status = str(order.get("s", "")).strip().upper()
    try:
        status = str(int(float(status)))
    except (TypeError, ValueError):
        pass
    # OurBit private order stream: 2=filled, 3=partially filled,
    # 5=partially filled then remainder canceled. String statuses are also
    # accepted for the stop-limit variant described in the official docs.
    return status in {
        "2", "3", "5", "FILLED", "PARTIALLY_FILLED",
        "PARTIALLY_CANCELED", "EXECUTED", "PARTIAL_CANCELED",
    } and qty > 0


def _find_existing_order_row(rows: list, base: str, created_ms: int) -> int | None:
    """Находит строку предыдущего частичного исполнения того же ордера.

    OurBit передаёт неизменное время создания ордера. Используем его для
    обновления накопленного объёма в той же строке, без новой колонки ID.
    """
    for offset, row in enumerate(rows):
        if len(row) <= _COL_FUTURES_EXCHANGE:
            continue
        coin = str(row[_COL_COIN] if len(row) > _COL_COIN else "").split("(", 1)[0].strip()
        spot_exchange = str(row[_COL_SPOT_EXCHANGE] if len(row) > _COL_SPOT_EXCHANGE else "").strip().lower()
        futures_exchange = str(row[_COL_FUTURES_EXCHANGE] if len(row) > _COL_FUTURES_EXCHANGE else "").strip().lower()
        existing_time = _parse_sheet_time(row[_COL_OPEN_TIME] if len(row) > _COL_OPEN_TIME else None)
        if (
            _base_asset("ourbit", coin) == base
            and spot_exchange == _OURBIT_SPOT_LABEL.lower()
            and futures_exchange == "ourbit"
            and existing_time is not None
            and abs(existing_time - created_ms) <= 1500
        ):
            return _FIRST_DATA_ROW + offset
    return None


def record_buy_order(symbol: str, order: dict, event_time_ms: int) -> int | None:
    """Create or update a table row from a filled OurBit spot BUY order."""
    if not _order_is_buy(order):
        return None

    qty = _positive_float(order, "cv", "executedQty")
    status = str(order.get("s", "")).strip().upper()
    try:
        status = str(int(float(status)))
    except (TypeError, ValueError):
        pass
    if qty is None and status in ("2", "FILLED", "EXECUTED"):
        qty = _positive_float(order, "v", "origQty")
    if qty is None or not _order_has_fill(order, qty):
        return None

    avg_price = _positive_float(order, "ap", "avgPrice")
    quote_qty = _positive_float(order, "ca", "cummulativeQuoteQty")
    if avg_price is None and quote_qty is not None:
        avg_price = quote_qty / qty
    if avg_price is None:
        avg_price = _positive_float(order, "p", "price")
    if avg_price is None:
        print(f"[ourbit_spot_tracker] {symbol}: OurBit не передала цену исполнения; строка не создана.", flush=True)
        return None

    base = _base_asset("ourbit", symbol)
    if not base:
        return None
    # O — постоянное время создания ордера; event time используем, если O нет.
    created_ms = _positive_float(order, "O", "createTime") or event_time_ms
    created_ms = int(created_ms)

    ws = _open_worksheet()
    rows = _with_sheets_retry(
        ws.get, f"B{_FIRST_DATA_ROW}:X", value_render_option="UNFORMATTED_VALUE",
    )
    row_number = _find_existing_order_row(rows, base, created_ms)
    if row_number is None:
        last_used_offset = -1
        for offset, row in enumerate(rows):
            if len(row) > _COL_COIN and str(row[_COL_COIN]).strip():
                last_used_offset = offset
        row_number = _FIRST_DATA_ROW + last_used_offset + 1
        updates = [
            {"range": f"B{row_number}", "values": [[f"{base}(spot/perp)"]] },
            {"range": f"D{row_number}", "values": [[_format_msk_time(created_ms)]]},
            {"range": f"M{row_number}", "values": [[_OURBIT_SPOT_LABEL]]},
            {"range": f"O{row_number}", "values": [["ourbit"]]},
        ]
    else:
        updates = []

    updates.extend([
        {"range": f"W{row_number}", "values": [[round(qty, 8)]]},
        {"range": f"X{row_number}", "values": [[round(avg_price, 8)]]},
    ])
    _with_sheets_retry(
        ws.batch_update,
        updates,
        value_input_option=gspread.utils.ValueInputOption.user_entered,
    )
    print(
        f"[ourbit_spot_tracker] OurBit spot BUY {symbol}: строка {row_number}, "
        f"исполнено {qty:g} по средней цене {avg_price:g}.",
        flush=True,
    )
    return row_number


def _event_handler(message: str) -> None:
    try:
        payload = json.loads(message)
    except (TypeError, ValueError):
        return
    if not isinstance(payload, dict) or payload.get("c") != _PRIVATE_ORDERS_CHANNEL:
        return
    order = payload.get("d")
    symbol = str(payload.get("s") or "").strip().upper()
    if not isinstance(order, dict) or not symbol:
        return
    event_time = _positive_float(payload, "t") or time.time() * 1000
    try:
        record_buy_order(symbol, order, int(event_time))
    except Exception as exc:
        # Временная ошибка Google Sheets не должна обрывать WebSocket.
        print(f"[ourbit_spot_tracker] Не удалось записать сделку ({type(exc).__name__}).", flush=True)


def _keepalive_loop(api_key: str, listen_key: str, stop: threading.Event) -> None:
    while not stop.wait(_KEEPALIVE_INTERVAL_S):
        try:
            _stream_request("PUT", api_key, listen_key)
        except Exception as exc:
            print(f"[ourbit_spot_tracker] Не удалось продлить listenKey ({type(exc).__name__}).", flush=True)


def ourbit_spot_check_loop(secrets: dict) -> None:
    """Поддерживает приватное соединение OurBit и записывает покупки."""
    api_key = str(secrets.get("ourbit_api_key") or "").strip()
    if not api_key:
        print("[ourbit_spot_tracker] OURBIT_API_KEY не задан — поток сделок отключён.", flush=True)
        return

    print("[ourbit_spot_tracker] Запущен поток отслеживания спотовых покупок OurBit.", flush=True)
    while True:
        listen_key = None
        stop_keepalive = threading.Event()
        keepalive_thread = None
        try:
            listen_key = _create_listen_key(api_key)
            keepalive_thread = threading.Thread(
                target=_keepalive_loop,
                args=(api_key, listen_key, stop_keepalive),
                daemon=True,
                name="ourbit-user-stream-keepalive",
            )
            keepalive_thread.start()

            def on_open(app):
                app.send(json.dumps({
                    "method": "SUBSCRIPTION",
                    "params": [_PRIVATE_ORDERS_CHANNEL],
                    "id": 1,
                }))

            def on_message(_app, message):
                _event_handler(message)

            def on_error(_app, error):
                if error:
                    print(f"[ourbit_spot_tracker] WebSocket прерван ({type(error).__name__}).", flush=True)

            app = websocket.WebSocketApp(
                _WS_URL.format(listen_key),
                on_open=on_open,
                on_message=on_message,
                on_error=on_error,
            )
            app.run_forever(
                ping_interval=25, ping_timeout=10,
                **_websocket_proxy_options(),
            )
        except Exception as exc:
            detail = f": {exc}" if isinstance(exc, RuntimeError) else ""
            print(f"[ourbit_spot_tracker] Ошибка подключения ({type(exc).__name__}{detail}).", flush=True)
        finally:
            stop_keepalive.set()
            if keepalive_thread:
                keepalive_thread.join(timeout=2)
            if listen_key:
                try:
                    _stream_request("DELETE", api_key, listen_key)
                except Exception:
                    pass
        time.sleep(_RECONNECT_DELAY_S)
