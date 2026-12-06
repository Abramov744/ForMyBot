"""Архив оценочных начислений OurBit для календаря Telegram."""
import os
from datetime import datetime
from math import isfinite

import gspread
from gspread.utils import ValueRenderOption

from funding_report import MSK
from ourbit_daily_funding import estimate_calendar_funding
from sheets_sync import _open_worksheet, _with_sheets_retry

_TAB = "OurBit"
_HEADER = [
    "Начисление (МСК)", "Контракт", "Открытие позиции (МСК)", "Объём (монеты)",
    "Ставка (доля)", "Fair price", "Funding (оценка, USDT)", "Начисление (мс)", "Открытие (мс)",
]


def _archive_rows(worksheet):
    rows = _with_sheets_retry(worksheet.get, "A:I", value_render_option=ValueRenderOption.unformatted)
    if rows and rows[0] != _HEADER:
        raise ValueError(f"Вкладка {_TAB} имеет другой формат")
    return rows


def _msk(timestamp):
    return datetime.fromtimestamp(timestamp / 1000, tz=MSK).isoformat(sep=" ", timespec="seconds")


def save_funding_history(spreadsheet, positions):
    """Обновляет начисления известных сделок и сохраняет ранее записанную историю."""
    try:
        worksheet = _with_sheets_retry(spreadsheet.worksheet, _TAB)
    except gspread.WorksheetNotFound:
        try:
            worksheet = spreadsheet.add_worksheet(title=_TAB, rows=1000, cols=len(_HEADER))
        except gspread.APIError:
            worksheet = _with_sheets_retry(spreadsheet.worksheet, _TAB)

    previous = _archive_rows(worksheet)
    refreshed = {(record["symbol"], record["opened_ms"]) for record in positions.values()}
    entries = {}
    for row in previous[1:]:
        symbol, opened, timestamp = row[1], int(row[8]), int(row[7])
        if (symbol, opened) not in refreshed:
            entries[(symbol, opened, timestamp)] = row

    for record in positions.values():
        symbol, opened = record["symbol"], record["opened_ms"]
        for timestamp, rate, price, qty, income in record["settlements"]:
            key = (symbol, opened, timestamp)
            if key in entries:
                entries[key][3] += qty
                entries[key][6] += income
                continue
            entries[key] = [_msk(timestamp), symbol, _msk(opened), qty, rate,
                            price if price is not None else "", income, timestamp, opened]

    values = [_HEADER]
    for key in sorted(entries, key=lambda key: (key[2], key[0], key[1])):
        row = entries[key]
        row[6] = round(row[6], 10)
        values.append(row)
    if values == previous:
        return
    size = max(len(values), len(previous))
    if size > worksheet.row_count:
        _with_sheets_retry(worksheet.resize, rows=size)
    values.extend([[""] * len(_HEADER) for _ in range(size - len(values))])
    _with_sheets_retry(worksheet.update, values, range_name=f"A1:I{size}", raw=True)


def load_calendar_funding(start_ms, end_ms):
    if not (os.environ.get("GOOGLE_SHEET_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")):
        return None, []
    try:
        main_sheet = _with_sheets_retry(_open_worksheet)
        worksheet = _with_sheets_retry(main_sheet.spreadsheet.worksheet, _TAB)
        rows = _archive_rows(worksheet)
        records = []
        for row in rows[1:]:
            timestamp = int(row[7])
            if start_ms <= timestamp < end_ms:
                income = float(row[6])
                if not isfinite(income):
                    raise ValueError("Некорректная сумма funding")
                records.append({"symbol": row[1], "time_ms": timestamp, "income": income, "asset": "USDT"})
        if records:
            return records, []
    except gspread.WorksheetNotFound:
        print("[calendar/ourbit] Вкладка истории ещё не создана.", flush=True)
    except Exception as error:
        print(f"[calendar/ourbit] Ошибка чтения истории ({type(error).__name__}): {error}", flush=True)

    # Вкладка может ещё не заполниться или оказаться недоступной.
    # Для отчёта восстанавливаем начисления из тех же источников, что и P.
    records, warnings = estimate_calendar_funding(start_ms, end_ms)
    if records:
        return records, ["ℹ️ OurBit: оценка пересчитана по истории ставок и fair price за выбранный период.",
                         *(f"⚠️ {warning}" for warning in warnings)]
    if warnings:
        return None, [f"⚠️ {warning}" for warning in warnings]
    return None, []
