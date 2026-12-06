"""Оценка funding OurBit по сделкам из Google Sheets."""
import os
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from math import isfinite
from urllib.parse import quote

import requests
from gspread.utils import ValueRenderOption

from funding_report import MSK, OURBIT_FUTURES_BASE_URL, _get_ourbit_proxies
from sheets_sync import (
    _COL_COIN, _COL_COIN_QTY, _COL_EXCHANGE2,
    _COL_STATUS, _FIRST_DATA_ROW, _extract_coin_base, _open_worksheet, _with_sheets_retry,
)


def _sheet_time_ms(value):
    """Преобразует дату Sheets или вручную введённую дату по МСК."""
    if isinstance(value, (int, float)):
        dt = datetime(1899, 12, 30) + timedelta(days=value)
    else:
        text = str(value or "").strip()
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M",
                        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            else:
                raise ValueError("не распознана дата сделки") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MSK)
    return round(dt.timestamp() * 1000)


def _settlement_rates(symbol, start_ms, end_ms):
    rates = {}
    page = 1
    oldest_seen = None
    while True:
        response = requests.get(
            f"{OURBIT_FUTURES_BASE_URL}/api/v1/contract/funding_rate/history",
            params={"symbol": symbol, "page_num": page, "page_size": 100},
            timeout=10, proxies=_get_ourbit_proxies(),
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("success") is False:
            raise ValueError(f"OurBit API: {payload.get('code')}")
        data = payload["data"]
        items = data["resultList"]
        if not items:
            break
        timestamps = []
        for item in items:
            timestamp = int(item["settleTime"])
            timestamps.append(timestamp)
            if start_ms <= timestamp < end_ms:
                rate = float(item["fundingRate"])
                if not isfinite(rate):
                    raise ValueError("некорректная ставка funding")
                rates[timestamp] = rate
        oldest = min(timestamps)
        if oldest <= start_ms or page >= int(data.get("totalPage") or page + (len(items) >= 100)):
            break
        if oldest_seen is not None and oldest >= oldest_seen:
            raise ValueError("OurBit повторила страницу истории")
        oldest_seen = oldest
        page += 1
    return rates


_FAIR_PRICE_INTERVAL_MS = 15 * 60 * 1000


def _settlement_prices(symbol, timestamps):
    """Цена открытия 15-минутной fair-price свечи на момент выплаты."""
    if not timestamps:
        return {}
    interval = _FAIR_PRICE_INTERVAL_MS
    cursor = min(timestamps) // interval * interval
    last = max(timestamps)
    points = {}
    while cursor <= last:
        end = min(cursor + 899 * interval, last)
        response = requests.get(
            f"{OURBIT_FUTURES_BASE_URL}/api/v1/contract/kline/fair_price/{quote(symbol, safe='')}",
            params={"interval": "Min15", "start": cursor // 1000, "end": (end + interval) // 1000},
            timeout=10, proxies=_get_ourbit_proxies(),
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("success") is False:
            raise ValueError(f"OurBit fair price API: {payload.get('code')}")
        data = payload["data"]
        for timestamp, raw_price in zip(data["time"], data["open"]):
            timestamp, price = int(timestamp), float(raw_price)
            if isfinite(price) and price > 0:
                points[timestamp * 1000 if timestamp < 10**12 else timestamp] = price
        cursor = end + interval

    timed = sorted(points)
    prices = {}
    for timestamp in timestamps:
        index = bisect_right(timed, timestamp) - 1
        if index >= 0 and timestamp - timed[index] < interval:
            prices[timestamp] = points[timed[index]]
    return prices


def estimate_daily_funding(start_ms, end_ms):
    return _estimate_from_sheet(end_ms, start_ms=start_ms)


def estimate_open_funding(end_ms):
    return _estimate_from_sheet(end_ms)


def estimate_calendar_funding(start_ms, end_ms):
    """Пересчитывает отдельные начисления для календарных графиков."""
    positions, warnings = _estimate_from_sheet(end_ms, start_ms=start_ms, include_settlements=True)
    records = [
        {"symbol": position["symbol"], "time_ms": timestamp, "income": income, "asset": "USDT"}
        for position in positions or []
        for timestamp, _, _, _, income in position["settlements"]
    ]
    return records, warnings


def _estimate_from_sheet(end_ms, *, start_ms=None, include_settlements=False):
    """Возвращает записи оценки и предупреждения по неполным данным."""
    if not (os.environ.get("GOOGLE_SHEET_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")):
        return None, []
    try:
        worksheet = _with_sheets_retry(_open_worksheet)
        rows = _with_sheets_retry(worksheet.get, f"B{_FIRST_DATA_ROW}:Y",
                                  value_render_option=ValueRenderOption.unformatted)
    except Exception as error:
        print(f"[report/ourbit] Ошибка чтения таблицы ({type(error).__name__})", flush=True)
        return None, ["OurBit: не удалось прочитать таблицу сделок."]

    records, warnings = estimate_funding_by_row(
        rows, end_ms, start_ms=start_ms, include_settlements=include_settlements,
    )
    return list(records.values()) or None, warnings


def estimate_funding_by_row(rows, end_ms, *, start_ms=None, include_closed=False, include_settlements=False):
    """Считает funding по строкам за указанный период или с открытия."""
    positions = defaultdict(list)
    warnings = []
    for number, row in enumerate(rows, _FIRST_DATA_ROW):
        if len(row) <= _COL_EXCHANGE2:
            continue
        exchange = str(row[_COL_EXCHANGE2]).strip().lower()
        status = str(row[_COL_STATUS]).strip().lower()
        coin = _extract_coin_base(str(row[_COL_COIN] or ""))
        if exchange not in ("ourbit", "aurbit", "orbit") or status not in ("active", "done") or not coin:
            continue
        if start_ms is None and not include_closed and status != "active":
            continue
        try:
            opened = _sheet_time_ms(row[2])  # D — открытие
            closed = _sheet_time_ms(row[4]) if status == "done" else end_ms  # F — закрытие
            accrual_start = opened if start_ms is None else max(opened, start_ms)
            accrual_end = min(closed, end_ms)
            if accrual_start >= accrual_end:
                continue
            qty = float(row[_COL_COIN_QTY])
            if not isfinite(qty) or qty <= 0:
                raise ValueError
        except (IndexError, TypeError, ValueError, OverflowError):
            warnings.append(f"OurBit, строка {number} ({coin}): проверьте даты D/F и объём W.")
            continue
        positions[f"{coin}_USDT"].append((number, accrual_start, accrual_end, qty))

    records = {}
    for symbol, trades in positions.items():
        try:
            rates = _settlement_rates(symbol, min(trade[1] for trade in trades), max(trade[2] for trade in trades))
        except Exception as error:
            print(f"[funding/ourbit/{symbol}] Ошибка истории funding ({type(error).__name__})", flush=True)
            warnings.append(f"OurBit, {symbol}: история ставок недоступна.")
            continue
        timestamps = {timestamp for timestamp in rates if rates[timestamp]
                      and any(opened <= timestamp < closed for _, opened, closed, _ in trades)}
        try:
            prices = _settlement_prices(symbol, timestamps)
        except Exception as error:
            print(f"[funding/ourbit/{symbol}] Ошибка истории fair price ({type(error).__name__})", flush=True)
            prices = {}
        for number, opened, closed, qty in trades:
            settlements = [timestamp for timestamp in timestamps if opened <= timestamp < closed]
            if any(timestamp not in prices for timestamp in settlements):
                warnings.append(f"OurBit, строка {number} ({symbol}): нет расчётной цены на момент начисления.")
                continue
            income = sum(qty * prices[timestamp] * rates[timestamp] for timestamp in settlements)
            record = {"symbol": symbol, "income": income, "asset": "USDT"}
            if start_ms is None:
                record["funding_rates"] = [(timestamp, rate) for timestamp, rate in sorted(rates.items())
                                           if opened <= timestamp < closed]
            if include_closed or include_settlements:
                record["opened_ms"] = opened
                record["settlements"] = [
                    (timestamp, rate, prices.get(timestamp), qty, qty * prices[timestamp] * rate if rate else 0.0)
                    for timestamp, rate in sorted(rates.items()) if opened <= timestamp < closed
                ]
            records[number] = record
    return records, warnings
