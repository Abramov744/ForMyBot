"""Дневная оценка funding OurBit по сделкам из Google Sheets."""
import os
from collections import defaultdict
from datetime import datetime, timedelta
from math import isfinite

import requests
from gspread.utils import ValueRenderOption

from funding_report import MSK, OURBIT_FUTURES_BASE_URL, _get_ourbit_proxies
from sheets_sync import (
    _COL_COIN, _COL_COIN_QTY, _COL_EXCHANGE2, _COL_SHORT_ENTRY_PRICE,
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


def estimate_daily_funding(start_ms, end_ms):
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
        try:
            opened = _sheet_time_ms(row[2])  # D — открытие
            closed = _sheet_time_ms(row[4]) if status == "done" else end_ms  # F — закрытие
            if max(opened, start_ms) >= min(closed, end_ms):
                continue
            qty = float(row[_COL_COIN_QTY])
            entry = float(row[_COL_SHORT_ENTRY_PRICE])
            notional = qty * entry
            if not all(isfinite(value) and value > 0 for value in (qty, entry, notional)):
                raise ValueError
        except (IndexError, TypeError, ValueError, OverflowError):
            warnings.append(f"OurBit, строка {number} ({coin}): проверьте даты D/F, объём W и цену входа Y.")
            continue
        positions[f"{coin}_USDT"].append((opened, closed, notional))

    records = []
    successful = False
    for symbol, trades in positions.items():
        try:
            rates = _settlement_rates(symbol, start_ms, end_ms)
        except Exception as error:
            print(f"[report/ourbit/{symbol}] Ошибка истории funding ({type(error).__name__})", flush=True)
            warnings.append(f"OurBit, {symbol}: история ставок недоступна.")
            continue
        successful = True
        income = sum(
            notional * rate
            for opened, closed, notional in trades
            for timestamp, rate in rates.items()
            if opened <= timestamp < closed
        )
        records.append({"symbol": symbol, "income": income, "asset": "USDT"})
    return records if successful else None, warnings
