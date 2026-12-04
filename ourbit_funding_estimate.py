#!/usr/bin/env python3
"""Резервная ОЦЕНКА funding OurBit по публичной истории и Google Sheet.

У OurBit пока нет подтверждённого API-key метода для чтения выплат/открытых
позиций. Поэтому для строки сделки с OurBit в столбце O считаем выплаты
USDT-M самостоятельно: объём берём из W (объём спот-неги, предполагая
хедж 1:1), ставки и время settlement — из публичной истории OurBit, fair
price — из публичных fair-price свечей. Результат является оценкой, а не
подтверждённым списанием/зачислением с аккаунта.

Публичные пути взяты из официальной коллекции OurBit Postman:
https://github.com/ourbitdevelop/ourbit-api-postman
Формула и знак выплаты подтверждены справкой OurBit о Funding Rate Mechanism.
"""

import json
import math
import os
import time
from bisect import bisect_right
from datetime import datetime, timedelta, timezone

import gspread
import requests


_OURBIT_FUTURES_BASE_URL_OVERRIDE = os.environ.get("OURBIT_FUTURES_BASE_URL", "").strip().rstrip("/")
# The official OurBit V3 Postman environment sets api_url to api.ourbit.com.
# The V1 contract collection leaves api_url blank and hard-codes
# contract.ourbit.com for some endpoints. Try the documented API host first,
# then the legacy contract host; deployments can override this with the env var.
OURBIT_FUTURES_BASE_URLS = tuple(dict.fromkeys(
    [_OURBIT_FUTURES_BASE_URL_OVERRIDE]
    if _OURBIT_FUTURES_BASE_URL_OVERRIDE
    else ["https://api.ourbit.com", "https://contract.ourbit.com"]
))
_SHEET_FIRST_ROW = 8
_PAGE_SIZE = 20  # значение из официального примера OurBit Postman
_MAX_HISTORY_PAGES = 500
_KLINE_INTERVAL = "Min15"
_KLINE_INTERVAL_MS = 15 * 60 * 1000
_MAX_KLINES_PER_REQUEST = 900
_MSK = timezone(timedelta(hours=3))

# Диапазон B:W — смещения колонок от B.
_COL_COIN = 0       # B
_COL_STATUS = 1     # C
_COL_OPEN_TIME = 2  # D
_COL_CLOSE_TIME = 4 # F
_COL_EXCHANGE2 = 13 # O
_COL_SPOT_QTY = 21  # W
_COL_SPOT_ENTRY_PRICE = 22  # X
_COL_FUTURES_ENTRY_PRICE = 23  # Y


def _proxies() -> dict | None:
    proxy = (
        os.environ.get("OURBIT_PROXY")
        or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    )
    if not proxy:
        return None
    if not proxy.startswith(("http://", "https://")):
        proxy = f"http://{proxy}"
    return {"http": proxy, "https": proxy}


def _get_json(path: str, params: dict) -> dict:
    errors = []
    response = None
    for base_url in OURBIT_FUTURES_BASE_URLS:
        try:
            response = requests.get(
                f"{base_url}{path}", params=params,
                timeout=30, proxies=_proxies(),
            )
            # A path missing on one API host may be available on the other.
            if response.status_code in (404, 405) and base_url != OURBIT_FUTURES_BASE_URLS[-1]:
                errors.append(f"{base_url}: HTTP {response.status_code}")
                continue
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            errors.append(f"{base_url}: {type(exc).__name__}: {exc}")
            if base_url == OURBIT_FUTURES_BASE_URLS[-1]:
                raise RuntimeError(
                    f"OurBit {path}: все API-хосты недоступны ({'; '.join(errors)})"
                ) from None
    if response is None:
        raise RuntimeError(f"OurBit {path}: API-хосты не вернули ответ ({'; '.join(errors)})")
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"OurBit {path}: неожиданный формат ответа")
    if data.get("success") is False:
        raise RuntimeError(f"OurBit {path}: {data.get('message') or data.get('msg') or 'success=false'}")
    code = data.get("code")
    if code not in (None, 0, "0", 200, "200"):
        raise RuntimeError(f"OurBit {path}: code={code}, {data.get('message') or data.get('msg') or ''}")
    return data


def _normalize_ms(value) -> int:
    timestamp = int(float(value))
    return timestamp * 1000 if timestamp < 10**12 else timestamp


def fetch_funding_rates(symbol: str, start_ms: int, end_ms: int) -> list[dict]:
    """История завершённых settlement, публичный contract/funding_rate/history."""
    endpoint = "/api/v1/contract/funding_rate/history"
    collected: list[dict] = []
    for page in range(1, _MAX_HISTORY_PAGES + 1):
        payload = _get_json(endpoint, {
            "symbol": symbol, "page_num": page, "page_size": _PAGE_SIZE,
        })
        body = payload.get("data") or {}
        if isinstance(body, list):
            items = body
            total_pages = None
        elif isinstance(body, dict):
            if "resultList" not in body and "list" not in body:
                raise RuntimeError(f"OurBit funding history {symbol}: неизвестная схема ответа")
            items = body.get("resultList", body.get("list", [])) or []
            total_pages = body.get("totalPage", body.get("total_page"))
        else:
            raise RuntimeError(f"OurBit funding history {symbol}: нет списка записей")
        if not isinstance(items, list):
            raise RuntimeError(f"OurBit funding history {symbol}: некорректный resultList")

        page_times = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_time = item.get("settleTime", item.get("settle_time", item.get("fundingTime")))
            raw_rate = item.get("fundingRate", item.get("funding_rate"))
            if raw_time is None or raw_rate is None:
                continue
            timestamp = _normalize_ms(raw_time)
            page_times.append(timestamp)
            if start_ms - 15_000 <= timestamp < end_ms + 15_000:
                collected.append({
                    "symbol": item.get("symbol", symbol),
                    "time_ms": timestamp,
                    "rate": float(raw_rate),
                    "interval_hours": float(item.get("collectCycle", item.get("collect_cycle")) or 8),
                })

        if items and not page_times:
            raise RuntimeError(f"OurBit funding history {symbol}: поля ставки/settlement не распознаны")

        newest = max(page_times) if page_times else None
        if total_pages is not None and page >= int(total_pages):
            break
        if newest is not None and newest < start_ms - 15_000:
            break
        if not items or len(items) < _PAGE_SIZE:
            break
    else:
        raise RuntimeError(f"OurBit funding history {symbol}: превышен лимит страниц")

    # Защита от повторов на границе страниц.
    unique = {item["time_ms"]: item for item in collected}
    return sorted(unique.values(), key=lambda item: item["time_ms"])


def _parse_klines(payload: dict) -> list[tuple[int, float]]:
    body = payload.get("data")
    if isinstance(body, dict):
        times = body.get("time", body.get("times", []))
        opens = body.get("open", body.get("opens", []))
        closes = body.get("close", body.get("closes", []))
        if not isinstance(times, list):
            times = [times]
        if not isinstance(opens, list):
            opens = [opens]
        if not isinstance(closes, list):
            closes = [closes]
        prices = opens if opens else closes
        return [(_normalize_ms(t), float(p)) for t, p in zip(times, prices) if t is not None and p not in (None, "")]

    if isinstance(body, list):
        rows = []
        for item in body:
            if isinstance(item, dict):
                timestamp = item.get("time", item.get("timestamp", item.get("openTime")))
                price = item.get("open", item.get("fairPrice", item.get("close")))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                timestamp, price = item[0], item[1]
            else:
                continue
            if timestamp is not None and price not in (None, ""):
                rows.append((_normalize_ms(timestamp), float(price)))
        return rows
    return []


def fetch_fair_prices(symbol: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    """Fair-price K-lines, разбитые на окна, чтобы не упираться в лимит баров."""
    endpoint = f"/api/v1/contract/kline/fair_price/{symbol}"
    chunk_ms = (_MAX_KLINES_PER_REQUEST - 1) * _KLINE_INTERVAL_MS
    cursor = (start_ms // _KLINE_INTERVAL_MS) * _KLINE_INTERVAL_MS
    prices: dict[int, float] = {}
    while cursor < end_ms:
        chunk_end = min(cursor + chunk_ms, end_ms)
        payload = _get_json(endpoint, {
            "interval": _KLINE_INTERVAL, "start": cursor, "end": chunk_end,
        })
        rows = _parse_klines(payload)
        if payload.get("data") and not rows:
            raise RuntimeError(f"OurBit fair-price kline {symbol}: не распознаны свечи")
        for timestamp, price in rows:
            if math.isfinite(price) and price > 0:
                prices[timestamp] = price
        cursor = chunk_end + _KLINE_INTERVAL_MS
    return sorted(prices.items())


def _price_at_settlement(points: list[tuple[int, float]], timestamp_ms: int) -> float:
    """Берёт fair price ближайшей 15-минутной свечи к времени settlement."""
    if not points:
        raise RuntimeError("OurBit fair-price kline не вернула свечи")
    times = [point[0] for point in points]
    index = bisect_right(times, timestamp_ms) - 1
    candidates = []
    if index >= 0:
        candidates.append(points[index])
    if index + 1 < len(points):
        candidates.append(points[index + 1])
    if not candidates:
        raise RuntimeError("нет свечи рядом со временем funding")
    nearest_time, price = min(candidates, key=lambda point: abs(point[0] - timestamp_ms))
    if abs(nearest_time - timestamp_ms) > _KLINE_INTERVAL_MS:
        raise RuntimeError(f"нет fair-price свечи в пределах 15 минут от {timestamp_ms}")
    return price


def estimate_short_funding(
    symbol: str, qty: float, open_time_ms: int, close_time_ms: int | None,
    start_ms: int, end_ms: int,
) -> list[dict]:
    """Оценка выплат USDT-M шорта по публичным ставкам и fair price.

    Положительная ставка даёт доход шорту, отрицательная — расход. OurBit
    предупреждает, что сделки за ±15 секунд от settlement могут быть учтены
    или не учтены; этот допуск оставляем в расчёте.
    """
    qty = float(qty)
    if not math.isfinite(qty) or qty <= 0:
        raise ValueError("объём спот-неги в W должен быть положительным")
    if not symbol.upper().endswith("_USDT"):
        raise ValueError(f"резервный расчёт поддерживает только USDT-M, символ: {symbol}")

    effective_start = max(start_ms, open_time_ms - 15_000)
    effective_end = min(end_ms, (close_time_ms + 15_000) if close_time_ms is not None else end_ms)
    if effective_start >= effective_end:
        return []
    rates = fetch_funding_rates(symbol, effective_start, effective_end)
    rates = [
        rate for rate in rates
        if start_ms <= rate["time_ms"] < end_ms
        if open_time_ms - 15_000 <= rate["time_ms"]
        and (close_time_ms is None or rate["time_ms"] <= close_time_ms + 15_000)
    ]
    if not rates:
        return []

    prices = fetch_fair_prices(
        symbol,
        min(rate["time_ms"] for rate in rates) - _KLINE_INTERVAL_MS,
        max(rate["time_ms"] for rate in rates) + _KLINE_INTERVAL_MS,
    )
    asset = symbol.rsplit("_", 1)[-1]
    records = []
    for rate in rates:
        fair_price = _price_at_settlement(prices, rate["time_ms"])
        records.append({
            "symbol": symbol,
            "funding": qty * fair_price * rate["rate"],
            "asset": asset,
            "time_ms": rate["time_ms"],
            "time": rate["time_ms"],
            "rate": rate["rate"],
            "interval_hours": rate["interval_hours"],
            "estimated": True,
        })
    return records


def _parse_sheet_time(value) -> int | None:
    """Дата Sheets в UNFORMATTED_VALUE — serial; строка тоже поддержана."""
    if value in (None, ""):
        return None
    try:
        serial = float(value)
    except (TypeError, ValueError):
        serial = None
    if serial is not None and math.isfinite(serial):
        # Google Sheets serial — локальное время таблицы; проект использует МСК.
        naive = datetime(1899, 12, 30) + timedelta(days=serial)
        return int(naive.replace(tzinfo=_MSK).timestamp() * 1000)
    text = str(value).strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d.%m.%Y %H:%M:%S",
                "%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=_MSK).timestamp() * 1000)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_MSK)
        return int(parsed.timestamp() * 1000)
    except ValueError:
        return None


def _read_sheet_rows() -> list[list]:
    sheet_id = os.environ.get("GOOGLE_SHEET_ID")
    credentials = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not sheet_id or not credentials:
        raise RuntimeError("не настроены GOOGLE_SHEET_ID/GOOGLE_SERVICE_ACCOUNT_JSON")
    client = gspread.service_account_from_dict(json.loads(credentials))
    spreadsheet = client.open_by_key(sheet_id)
    tab_name = os.environ.get("GOOGLE_SHEET_TAB", "").strip()
    worksheet = spreadsheet.worksheet(tab_name) if tab_name else spreadsheet.get_worksheet(0)
    last_error = None
    for attempt in range(3):
        try:
            return worksheet.get(
                f"B{_SHEET_FIRST_ROW}:Y", value_render_option="UNFORMATTED_VALUE",
            )
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2)
    raise last_error


def _sheet_positions(open_only: bool, start_ms: int, end_ms: int) -> list[dict]:
    rows = _read_sheet_rows()
    positions = []
    for offset, row in enumerate(rows):
        if len(row) <= _COL_EXCHANGE2:
            continue
        coin = str(row[_COL_COIN]).strip() if len(row) > _COL_COIN else ""
        status = str(row[_COL_STATUS]).strip().lower() if len(row) > _COL_STATUS else ""
        exchange = str(row[_COL_EXCHANGE2]).strip().lower()
        if (not coin or exchange != "ourbit" or status not in ("active", "done")
                or (open_only and status != "active")):
            continue
        base = coin.split("(", 1)[0].strip().upper()
        symbol = f"{base}_USDT"
        row_number = _SHEET_FIRST_ROW + offset
        open_time_ms = _parse_sheet_time(row[_COL_OPEN_TIME] if len(row) > _COL_OPEN_TIME else None)
        if open_time_ms is None:
            raise ValueError(f"OurBit: не удалось прочитать время открытия D{row_number}")
        qty_raw = row[_COL_SPOT_QTY] if len(row) > _COL_SPOT_QTY else None
        try:
            qty = float(qty_raw)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            raise ValueError(f"OurBit: укажите объём хеджируемого спота в W{row_number}")

        def optional_price(column: int, column_name: str) -> float | None:
            raw_price = row[column] if len(row) > column else None
            if raw_price in (None, ""):
                return None
            try:
                price = float(raw_price)
            except (TypeError, ValueError):
                raise ValueError(
                    f"OurBit: некорректная цена в {column_name}{row_number}"
                ) from None
            if not math.isfinite(price) or price <= 0:
                raise ValueError(
                    f"OurBit: некорректная цена в {column_name}{row_number}"
                )
            return price

        close_time_ms = None
        if status == "done":
            close_time_ms = _parse_sheet_time(row[_COL_CLOSE_TIME] if len(row) > _COL_CLOSE_TIME else None)
            if close_time_ms is None:
                raise ValueError(f"OurBit: не удалось прочитать время закрытия F{row_number}")
        positions.append({
            "row_number": row_number, "coin": coin, "symbol": symbol,
            "qty": qty, "open_time_ms": open_time_ms,
            "close_time_ms": close_time_ms,
            "spot_entry_price": optional_price(_COL_SPOT_ENTRY_PRICE, "X"),
            "futures_entry_price": optional_price(_COL_FUTURES_ENTRY_PRICE, "Y"),
        })
    return positions


def fetch_sheet_estimates(start_ms: int, end_ms: int, open_only: bool = False) -> list[dict]:
    """Возвращает расчётные записи для строк OurBit за заданный период."""
    positions = _sheet_positions(open_only, start_ms, end_ms)
    result = []
    for position in positions:
        records = estimate_short_funding(
            position["symbol"], position["qty"], position["open_time_ms"],
            position["close_time_ms"], start_ms, end_ms,
        )
        for record in records:
            record["sheet_row"] = position["row_number"]
        result.extend(records)
    return result


def fetch_open_sheet_positions() -> list[dict]:
    """Возвращает активные позиции OurBit, введённые вручную в Google Sheet."""
    now_ms = int(time.time() * 1000)
    return _sheet_positions(
        open_only=True,
        start_ms=now_ms - 180 * 24 * 60 * 60 * 1000,
        end_ms=now_ms,
    )


def fetch_latest_settled_rate(symbol: str) -> dict | None:
    """Последняя завершённая ставка; это не прогноз следующего начисления."""
    now_ms = int(time.time() * 1000)
    records = fetch_funding_rates(
        symbol, now_ms - 7 * 24 * 60 * 60 * 1000, now_ms,
    )
    return records[-1] if records else None


def fetch_open_position_estimates(lookback_days: int = 180) -> tuple[list[dict], list[dict]]:
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - lookback_days * 24 * 60 * 60 * 1000
    positions = _sheet_positions(True, start_ms, now_ms)
    result = []
    for position in positions:
        records = estimate_short_funding(
            position["symbol"], position["qty"], position["open_time_ms"],
            None, start_ms, now_ms,
        )
        for record in records:
            record.update({
                "sheet_row": position["row_number"],
                "qty": position["qty"],
                "open_time_ms": position["open_time_ms"],
            })
        result.extend(records)
    return result, positions
