#!/usr/bin/env python3
"""
Автозаполнение суммарного funding по ОТКРЫТЫМ СЕЙЧАС позициям в столбец P
таблицы "Учет арбитража фандинга" (Google Sheet) — вместо ручного ввода.

Формат таблицы — реальный, как есть у пользователя, этим скриптом не
создаётся и не меняется:
  B — монета (человекочитаемое имя, может содержать пометки вроде
      "(spot/perp)", "(пул)" — берётся текст ДО первой открывающей скобки)
  C — статус позиции, формула вида
      `=IF(ISBLANK(D),,IF(AND(...),"done","active"))`. Читается как ГОТОВОЕ
      вычисленное значение через Sheets API (эта формула здесь не
      воспроизводится и не пересчитывается) — так поведение остаётся
      согласованным, если пользователь когда-нибудь поправит саму формулу.
  O — Биржа 2 ("SHORT"-нога сделки — именно по ней начисляется funding,
      её и заполняет этот скрипт).
  P — Прибыль по Бирже 2. Именно сюда для АКТИВНЫХ (открытых) позиций
      пользователь сейчас вручную вписывает суммарный funding с момента
      открытия — это и автоматизирует скрипт. Для строк со статусом
      "done" P не трогается — там уже финальное значение сделки.

Для Gate берёт накопленный funding текущего шорта из поля pnl_fund
ответа /positions. Граница позиции по пробелам в истории начислений
может отбросить часть funding даже у непрерывно открытого шорта.

Сопоставление строки таблицы ↔ открытой позиции на бирже — по (биржа,
базовый актив), а не по свободному тексту из B напрямую: текст в B — это
то, что человек напечатал руками ("ZRO( (spot/perp)", "CC (пул)" и т.п.),
а не биржевой символ. Базовый актив из символа биржи (например, "ZROUSDT"
на Bybit или "ZRO_USDT" на Gate) извлекается уже существующей
entry_price._base_asset — тем же кодом, что и автоподбор цен в
калькуляторе, логика не дублируется заново.

Автоматизация работает ТОЛЬКО для строк, где Биржа 2 — одна из 6,
поддерживаемых ботом (Aster/Bybit/Lighter/Gate/KuCoin). У остальных
бирж, которые встречаются в старых строках таблицы (paradex, edgex, apex,
hyper и т.п.), бот не имеет API-доступа — такие строки скрипт просто
пропускает, не трогая ячейку (как и было при ручном вводе).

KuCoin — не совсем "как остальные": её funding-история требует ОБЯЗАТЕЛЬНО
указать символ на уровне запроса к бирже (см. funding_report.fetch_kucoin)
— здесь это не проблема, символ уже известен из совпадения строки таблицы с
открытой позицией, тем же способом, что и для Bybit (точное время
открытия, см. _EXACT_TIME_EXCHANGES).

Если совпадение по (биржа, базовый актив) неоднозначно — сейчас на бирже
нет ни одной открытой позиции с таким активом, или подошло больше одной —
ячейка тоже НЕ трогается и это печатается в лог: лучше оставить как есть
для ручной проверки, чем один раз молча угадать неправильно в финансовой
таблице.

Переменные окружения (плюс обычные ASTER_*/BYBIT_*/LIGHTER_*/GATE_*/
KUCOIN_* из funding_report.load_secrets() — они тоже нужны, скрипт дёргает
те же fetch_*):
  GOOGLE_SHEET_ID              — id таблицы (из её URL, между /d/ и /edit)
  GOOGLE_SERVICE_ACCOUNT_JSON  — JSON-ключ сервисного аккаунта целиком,
                                  одной строкой (секрет со значением, не
                                  путь к файлу)
  GOOGLE_SHEET_TAB             — опционально, имя вкладки; по умолчанию
                                  берётся первая (единственная) вкладка
  SHEET_SYNC_INTERVAL_MINUTES  — как часто синхронизировать в фоновом
                                  цикле (см. sheet_sync_loop), по
                                  умолчанию 60

Для бирж без готовой суммы funding по позиции расчёт идёт через
calculator.fetch_funding_history()/calculator.sum_by_asset() — ровно те же
функции, что вызывает веб-калькулятор (app.py:/api/calculate) для поля
"funding_income_total", когда там выбрана конкретная монета. Это
сознательный выбор: рассчитывать funding как-то иначе (даже эквивалентным
на вид кодом) означало бы второе место, независимо считающее ту же
метрику, — оно рано или поздно разойдётся с калькулятором при следующем
фиксе логики в одном месте, но не в другом (ровно так уже разъезжались
бот и калькулятор до PR с фиксом обрезки по времени открытия — см.
хендофф). Здесь этого не происходит: fetch_funding_history() с указанным
symbol сам вызывает внутри тот же _trim_to_current_open_position(), что и
калькулятор в вебе, — код в буквальном смысле один и тот же, а не
переписанный заново.

Единственное, что делает этот скрипт САМ (а не просто вызывает
calculator.py) — подбирает НАЧАЛО периода для fetch_funding_history():
- Bybit отдают точное время открытия позиции — используется оно
  (fetch_bybit_open_symbols); без этого пришлось
  бы гонять недельные окна вглубь всех 180 дней просто чтобы тут же
  обрезать почти всё обратно внутри fetch_funding_history.
- Для Aster/Lighter берётся тот же
  OPEN_POSITIONS_LOOKBACK_DAYS-lookback (180 дней), что уже используют и
  бот, и калькулятор в аналогичной ситуации — это не отдельное решение, а
  переиспользование той же константы.
"""

import json
import math
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from gspread.utils import ValueRenderOption

from calculator import fetch_funding_history, sum_by_asset
from entry_price import _base_asset
from funding_report import (
    OPEN_POSITIONS_LOOKBACK_DAYS,
    fetch_aster_open_symbols,
    fetch_bybit_open_symbols,
    _cached_raw_positions,
    _gate_positions_raw,
    fetch_kucoin_open_symbols,
    fetch_lighter_open_symbols,
    fetch_dydx_open_symbols,
    fetch_dydx_net_funding,
    fetch_htx_open_symbols,
    load_secrets,
)

# Биржи с точным временем открытия позиции (используется как старт периода
# напрямую) — те же, что и в calculator._trim_to_current_open_position.
# dYdX — тоже точное время (createdAt), см. там же. HTX — после перехода
# на новый /v5/ API (см. докстринг funding_report.fetch_htx_open_symbols
# про миграцию) тоже отдаёт точное время (created_time); под старым API
# отдавала только приближённое — была в _CONTINUOUS_EXCHANGES ниже.
_EXACT_TIME_EXCHANGES = ("bybit", "kucoin", "dydx", "htx")
# Биржи без точного времени — старт периода берётся по OPEN_POSITIONS_LOOKBACK_DAYS.
_CONTINUOUS_EXCHANGES = ("aster", "lighter")
SUPPORTED_EXCHANGES = _EXACT_TIME_EXCHANGES + _CONTINUOUS_EXCHANGES + ("gate", "xt")

# Данные начинаются с этой строки (см. структуру таблицы: строки 1-7 —
# инструкции/заголовки/шапка). Верхняя граница диапазона не задаётся —
# читаем "до конца листа" (открытый диапазон в A1-нотации), чтобы не
# привязываться к текущему числу строк и не обрезать будущие новые сделки.
_FIRST_DATA_ROW = 8

# Смещения столбцов внутри читаемого диапазона B{row}:O{row} (0 = B, ...).
_COL_COIN = 0        # B — монета
_COL_STATUS = 1      # C — статус (active/done/пусто)
_COL_SHORT_MARGIN = 7  # I — маржа шорта OurBit
_COL_SPOT_EXCHANGE = 11  # M — спот-биржа
_COL_COIN_QTY = 21  # W — объём спота в монетах
_COL_SHORT_ENTRY_PRICE = 23  # Y — цена входа в шорт
_COL_EXCHANGE2 = 13  # O — Биржа 2

# Ячейка, откуда берётся "снимок" текущего времени при закрытии позиции —
# по всей видимости живая формула вроде =NOW(), которую пользователь при
# ручном закрытии сделки копирует в F как статичное значение (см.
# докстринг record_position_close). Сам скрипт её не создаёт и не меняет.
_CLOSE_TIMESTAMP_CELL = "F6"


def _extract_coin_base(label: str) -> str:
    """'ZRO( (spot/perp)' -> 'ZRO', 'CC (пул)' -> 'CC', 'COAI' -> 'COAI'."""
    return re.split(r"\(", label)[0].strip().upper()


def _open_worksheet():
    """Общий хелпер подключения к листу — переиспользуется и sync_once(),
    и record_position_close(), чтобы не дублировать одни и те же 4 строки."""
    sheet_id = os.environ["GOOGLE_SHEET_ID"]
    creds_info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
    tab_name = os.environ.get("GOOGLE_SHEET_TAB")

    gc = gspread.service_account_from_dict(creds_info)
    sh = gc.open_by_key(sheet_id)
    return sh.worksheet(tab_name) if tab_name else sh.get_worksheet(0)


# Google Sheets API изредка отдаёт транзиентные 5xx ("The service is
# currently unavailable" и т.п. — не наша ошибка, инфраструктурный всплеск
# на стороне Google) — ПОДТВЕРЖДЕНО реальным случаем: 503 ровно в момент
# записи даты закрытия позиции в F (см. record_position_close) стоил
# записи навсегда, потому что эта функция вызывается РОВНО ОДИН РАЗ, в
# момент обнаружения закрытия позиции (sltp_alerts.py) — в отличие от
# sync_once() (пересчитывает всё заново каждый час и сам себя чинит),
# здесь второго шанса без ретрая нет вообще.
_SHEETS_RETRY_ATTEMPTS = 3
_SHEETS_RETRY_DELAY_S = 3.0


def _with_sheets_retry(fn, *args, **kwargs):
    """Вызывает fn(*args, **kwargs), повторяя до _SHEETS_RETRY_ATTEMPTS раз с
    паузой _SHEETS_RETRY_DELAY_S секунд при любом исключении — короткого
    всплеска обычно достаточно, чтобы транзиентная ошибка Google прошла
    сама. Последняя попытка падает как есть (наружу), чтобы вызывающий код
    (уже существующие try/except в sync_once/record_position_close/
    sltp_alerts.py) увидел настоящую причину, если все попытки исчерпаны."""
    last_error = None
    for attempt in range(1, _SHEETS_RETRY_ATTEMPTS + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last_error = e
            if attempt < _SHEETS_RETRY_ATTEMPTS:
                print(
                    f"[sheets_sync] Попытка {attempt}/{_SHEETS_RETRY_ATTEMPTS} обращения к "
                    f"Google Sheets не удалась ({e}), повтор через {_SHEETS_RETRY_DELAY_S:.0f}с…",
                    flush=True,
                )
                time.sleep(_SHEETS_RETRY_DELAY_S)
    raise last_error


def read_active_sheet_pairs():
    """Активные строки, сгруппированные по бирже шорта и монете."""
    worksheet = _with_sheets_retry(_open_worksheet)
    rows = _with_sheets_retry(worksheet.get, f"B{_FIRST_DATA_ROW}:Y",
                             value_render_option=ValueRenderOption.unformatted)
    pairs = defaultdict(list)
    for number, row in enumerate(rows, _FIRST_DATA_ROW):
        fields = row + [None] * (_COL_SHORT_ENTRY_PRICE + 1 - len(row))
        coin, status, spot, future, qty, short_entry, short_margin = (fields[index] for index in (
            _COL_COIN, _COL_STATUS, _COL_SPOT_EXCHANGE, _COL_EXCHANGE2, _COL_COIN_QTY, _COL_SHORT_ENTRY_PRICE, _COL_SHORT_MARGIN,
        ))
        if coin and str(status).strip().lower() == "active":
            exchange = str(future or "").strip().lower()
            if exchange in ("aurbit", "orbit"):
                exchange = "ourbit"
            exchange = "xt" if exchange == "xt.com" else exchange
            key = (exchange, _extract_coin_base(str(coin)))
            pairs[key].append((number, str(spot or "").strip().lower().removesuffix(" spot"), qty, short_entry, short_margin))
    return pairs


def build_open_symbol_index(secrets: dict) -> dict:
    """
    {exchange: {symbol: open_time_ms}} для Bybit (точное время),
    {exchange: {symbol: None}} для Aster/Lighter (точного времени нет).
    Для Gate значением служит позиционный pnl_fund, а ключами — только шорты.
    Единая форма (всегда dict symbol->значение) — чтобы дальше по коду не
    ветвиться на dict/set. Биржи без настроенных секретов просто
    отсутствуют в результате (как и everywhere else в проекте).
    """
    index: dict = {}

    if "user" in secrets:
        try:
            symbols = fetch_aster_open_symbols(
                secrets["user"], secrets["signer"], secrets["signer_private_key"],
            )
            index["aster"] = {s: None for s in symbols}
        except Exception as e:
            print(f"[sheets_sync/aster] Не удалось получить открытые позиции: {e}", flush=True)

    if "bybit_api_key" in secrets:
        try:
            index["bybit"] = fetch_bybit_open_symbols(secrets["bybit_api_key"], secrets["bybit_api_secret"])
        except Exception as e:
            print(f"[sheets_sync/bybit] Не удалось получить открытые позиции: {e}", flush=True)

    if "lighter_account_index" in secrets:
        try:
            symbols = fetch_lighter_open_symbols(secrets["lighter_account_index"], secrets["lighter_auth_token"])
            index["lighter"] = {s: None for s in symbols}
        except Exception as e:
            print(f"[sheets_sync/lighter] Не удалось получить открытые позиции: {e}", flush=True)

    if "gate_api_key" in secrets:
        try:
            positions = _cached_raw_positions("gate:usdt", lambda: _gate_positions_raw(
                secrets["gate_api_key"], secrets["gate_api_secret"],
            ))
            index["gate"] = {
                position["contract"]: position.get("pnl_fund")
                for position in positions
                if float(position.get("size", 0) or 0) < 0
                and position.get("mode") != "dual_long"
            }
        except Exception as e:
            print(f"[sheets_sync/gate] Не удалось получить открытые позиции: {e}", flush=True)

    if "kucoin_api_key" in secrets:
        try:
            symbols = fetch_kucoin_open_symbols(
                secrets["kucoin_api_key"], secrets["kucoin_api_secret"], secrets["kucoin_api_passphrase"],
            )
            index["kucoin"] = symbols
            # Побочным эффектом (без лишних запросов к бирже — symbols уже
            # получены выше) копим реестр всех когда-либо виденных открытыми
            # символов KuCoin — он нужен funding_report.fetch_all_windowed()
            # для /report и /calendar, см. докстринг kucoin_symbol_history.py
            # про то, зачем. Локальный import (не в начале файла) — иначе
            # цикл импортов: kucoin_symbol_history.py сам импортирует
            # _with_sheets_retry из этого файла.
            import kucoin_symbol_history
            for symbol in symbols:
                kucoin_symbol_history.record_observation(symbol)
        except Exception as e:
            print(f"[sheets_sync/kucoin] Не удалось получить открытые позиции: {e}", flush=True)

    if "dydx_address" in secrets:
        try:
            index["dydx"] = fetch_dydx_open_symbols(secrets["dydx_address"], secrets["dydx_subaccount_number"])
        except Exception as e:
            print(f"[sheets_sync/dydx] Не удалось получить открытые позиции: {e}", flush=True)

    if "htx_api_key" in secrets:
        try:
            # fetch_htx_open_symbols уже отдаёт {symbol: open_time_ms} —
            # как и у Bybit/dYdX (см. _EXACT_TIME_EXCHANGES выше),
            # доп. обёртка не нужна.
            index["htx"] = fetch_htx_open_symbols(secrets["htx_api_key"], secrets["htx_api_secret"])
        except Exception as e:
            print(f"[sheets_sync/htx] Не удалось получить открытые позиции: {e}", flush=True)

    if "xt_api_key" in secrets:
        from funding_report import xt_open_times

        try:
            index["xt"] = xt_open_times(secrets)
        except Exception as error:
            print(f"[sheets_sync/xt] Не удалось получить открытые шорты: {error}", flush=True)

    return index


def match_symbol(exchange: str, coin_base: str, open_symbol_index: dict) -> tuple[str | None, str]:
    """
    Ищет среди ОТКРЫТЫХ СЕЙЧАС позиций на бирже ровно один символ с таким
    базовым активом. Возвращает (native_symbol_или_None, причина_для_лога).
    """
    symbols_on_exchange = open_symbol_index.get(exchange, {})
    matches = [sym for sym in symbols_on_exchange if _base_asset(exchange, sym) == coin_base]
    if exchange == "xt" and not matches:
        # В ручной строке B может быть символ контракта, а не только монета.
        ticker = re.sub(r"[\s_/-]+", "", coin_base)
        matches = [sym for sym in symbols_on_exchange if sym.replace("_", "") == ticker]
    if len(matches) == 1:
        return matches[0], "ok"
    if len(matches) == 0:
        return None, "сейчас нет открытой позиции с таким активом на этой бирже"
    return None, f"неоднозначно — подошло несколько символов: {matches}"


def compute_funding_total(secrets: dict, exchange: str, symbol: str, open_time_ms: int | None) -> float:
    """
    Собственно расчёт — целиком через calculator.py (см. докстринг модуля):
    fetch_funding_history() сам обрезает записи до текущей открытой позиции
    (calculator._trim_to_current_open_position), sum_by_asset() суммирует
    ровно так же, как и funding_income_total в /api/calculate. Этот скрипт
    только выбирает старт периода, чтобы не тянуть лишнее.

    ИСКЛЮЧЕНИЕ — dYdX: вместо ручного суммирования записей fundingPayments
    используется готовое поле netFunding прямо с позиции (см. докстринг
    funding_report.fetch_dydx_net_funding) — реальный случай: ручная сумма
    в этой ячейке показывала $3.19, а в интерфейсе dYdX та же позиция
    показывала $2.23. netFunding — то самое число, которое использует
    официальный интерфейс (тот же Indexer), поэтому расхождение с ним
    устранено переходом на этот источник, а не попыткой угадать причину
    разницы в ручном подсчёте.
    """
    if exchange == "dydx":
        net_funding = fetch_dydx_net_funding(secrets["dydx_address"], secrets["dydx_subaccount_number"])
        return net_funding.get(symbol, 0.0)

    now_ms = int(time.time() * 1000)
    if exchange in _EXACT_TIME_EXCHANGES and open_time_ms is not None:
        start_ms = open_time_ms
    else:
        start_ms = now_ms - OPEN_POSITIONS_LOOKBACK_DAYS * 24 * 60 * 60 * 1000

    records = fetch_funding_history(secrets, exchange, start_ms, now_ms, symbol=symbol)
    return sum(sum_by_asset(records, exchange).values())


def sync_once(secrets: dict) -> None:
    # Импорт здесь: оценка OurBit переиспользует чтение и индексы Sheets.
    from ourbit_daily_funding import estimate_funding_by_row
    from ourbit_funding_history import save_funding_history

    ws = _with_sheets_retry(_open_worksheet)

    open_symbol_index = build_open_symbol_index(secrets)

    rows = _with_sheets_retry(ws.get, f"B{_FIRST_DATA_ROW}:Y",
                             value_render_option=ValueRenderOption.unformatted)
    ourbit_records, ourbit_warnings = estimate_funding_by_row(rows, int(time.time() * 1000), include_closed=True)
    updates = [{"range": f"P{number}", "values": [[round(record["income"], 4)]]}
               for number, record in ourbit_records.items()
               if str(rows[number - _FIRST_DATA_ROW][_COL_STATUS]).strip().lower() == "active"]
    for warning in ourbit_warnings:
        print(f"[sheets_sync/ourbit] {warning}", flush=True)
    skipped = []
    for offset, row in enumerate(rows):
        row_number = _FIRST_DATA_ROW + offset

        coin = str(row[_COL_COIN]).strip() if len(row) > _COL_COIN and row[_COL_COIN] else ""
        if not coin:
            continue  # пустая строка-заготовка без данных — не трогаем

        status = str(row[_COL_STATUS]).strip().lower() if len(row) > _COL_STATUS and row[_COL_STATUS] else ""
        if status != "active":
            continue  # закрытые позиции не трогаем — там уже финальное значение

        exchange_raw = (
            str(row[_COL_EXCHANGE2]).strip().lower()
            if len(row) > _COL_EXCHANGE2 and row[_COL_EXCHANGE2] else ""
        )
        exchange_raw = "xt" if exchange_raw == "xt.com" else exchange_raw
        if exchange_raw in ("ourbit", "aurbit", "orbit"):
            continue  # Публичная оценка OurBit уже рассчитана по строке выше.
        if exchange_raw not in SUPPORTED_EXCHANGES:
            skipped.append((row_number, coin, exchange_raw, "биржа не поддерживается ботом"))
            continue

        if exchange_raw == "xt" and exchange_raw not in open_symbol_index:
            reason = ("не удалось получить список открытых шортов XT"
                      if "xt_api_key" in secrets else "ключ XT не настроен")
            skipped.append((row_number, coin, exchange_raw, reason))
            continue
        coin_base = _extract_coin_base(coin)
        symbol, reason = match_symbol(exchange_raw, coin_base, open_symbol_index)
        if symbol is None:
            skipped.append((row_number, coin, exchange_raw, reason))
            continue

        try:
            position_data = open_symbol_index[exchange_raw][symbol]
            if exchange_raw == "gate":
                if position_data in (None, ""):
                    raise ValueError("Gate не вернула pnl_fund открытого шорта")
                value = float(position_data)
                if not math.isfinite(value):
                    raise ValueError("Gate вернула некорректное значение pnl_fund")
            elif exchange_raw == "xt":
                from funding_report import fetch_xt_open_funding
                from ourbit_daily_funding import _sheet_time_ms

                try:
                    opened = position_data or _sheet_time_ms(row[2])
                except (IndexError, TypeError, ValueError, OverflowError) as error:
                    raise ValueError(f"не удалось прочитать время открытия из D{row_number}") from error
                records = fetch_xt_open_funding(secrets, symbol, opened, int(time.time() * 1000), opened)
                value = sum(record["income"] for record in records)
            else:
                value = compute_funding_total(secrets, exchange_raw, symbol, position_data)
        except Exception as e:
            skipped.append((row_number, coin, exchange_raw, f"ошибка расчёта funding: {e}"))
            continue

        updates.append({"range": f"P{row_number}", "values": [[round(value, 4)]]})

    if updates:
        _with_sheets_retry(ws.batch_update, updates)  # raw=True по умолчанию — числа пишутся как есть, не как формулы

    if not ourbit_warnings:
        try:
            save_funding_history(ws.spreadsheet, ourbit_records)
        except Exception as error:
            print(f"[sheets_sync/ourbit] Ошибка записи архива ({type(error).__name__})", flush=True)

    print(f"[sheets_sync] Обновлено ячеек P: {len(updates)}.", flush=True)
    for row_number, coin, exchange_raw, reason in skipped:
        print(f"[sheets_sync] Пропущена строка {row_number} ({coin!r}, биржа={exchange_raw!r}): {reason}", flush=True)


_COL_SPOT_CLOSE_PRICE = "AD"     # AD — цена закрытия на споте
_COL_FUTURES_CLOSE_PRICE = "AE"  # AE — цена закрытия фьючерса


def record_position_close(
    exchange: str, symbol: str,
    spot_close_price: float | None = None,
    futures_close_price: float | None = None,
) -> bool:
    """
    Записывает данные закрытия позиции в соответствующую строку — вызывается
    из sltp_alerts.py сразу при обнаружении закрытия (независимо от причины
    — SL/TP/вручную), а не по расписанию, как sync_once():
      - столбец F — дата закрытия (всегда, если удалось прочитать F6);
      - столбец AD — цена закрытия на споте (только если spot_close_price
        передан — не удалось найти продажу на споте в окне поиска, ничего
        не пишем, а не угадываем);
      - столбец AE — цена закрытия фьючерса (аналогично, только если
        futures_close_price передан).
    Каждый столбец пишется независимо — отсутствие одной цены (например,
    биржа не поддерживает поиск причины/цены закрытия фьючерса, см.
    sltp_alerts._CLOSE_PRICE_FETCHERS) не должно блокировать запись
    остальных.

    ЧТО ИМЕННО ПИШЕТСЯ В F: не "текущее время выполнения скрипта", а
    значение ячейки _CLOSE_TIMESTAMP_CELL (F6) на этот момент — по всей
    видимости живая формула вроде =ТДАТА() (подтверждено пользователем),
    которую он при ручном закрытии сделки в таблице копирует в F как
    статичный "снимок" времени, а не как формулу/ссылку. Здесь делается
    ровно то же самое, только автоматически.

    Читается и пишется НЕФОРМАТИРОВАННОЕ (числовое, serial-date) значение
    для F, а не отображаемая строка (value_render_option="UNFORMATTED_VALUE")
    — так в F{row} попадает настоящее числовое представление даты/времени
    (в уже отформатированную как дата ячейку столбца F), а не текстовая
    строка, которую Google Sheets не распознает как дату и не учтёт в
    формулах вроде статуса в колонке C.

    Строка ищется тем же способом (биржа + базовый актив), что и в
    sync_once() для колонки P, но НЕ через build_open_symbol_index() —
    закрывшаяся позиция уже не входит в список открытых на бирже, поэтому
    ищем среди строк со статусом "active" в самой таблице напрямую.

    Возвращает True, если хотя бы одна ячейка успешно записана и прошла
    read-back проверку (см. ниже), False — если подходящая строка не
    нашлась/неоднозначна, Google Sheets не подключены, или писать оказалось
    нечего (все три значения пустые/не прошли проверку).
    """
    if not (os.environ.get("GOOGLE_SHEET_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")):
        return False  # Google Sheets не подключены — тихо ничего не делаем

    ws = _with_sheets_retry(_open_worksheet)
    target_base = _base_asset(exchange, symbol)

    rows = _with_sheets_retry(ws.get, f"B{_FIRST_DATA_ROW}:O")
    matches = []
    for offset, row in enumerate(rows):
        row_number = _FIRST_DATA_ROW + offset
        coin = row[_COL_COIN].strip() if len(row) > _COL_COIN and row[_COL_COIN] else ""
        if not coin:
            continue
        status = row[_COL_STATUS].strip().lower() if len(row) > _COL_STATUS and row[_COL_STATUS] else ""
        if status != "active":
            continue
        exchange_raw = row[_COL_EXCHANGE2].strip().lower() if len(row) > _COL_EXCHANGE2 and row[_COL_EXCHANGE2] else ""
        if {"xt.com": "xt"}.get(exchange_raw, exchange_raw) != exchange:
            continue
        if _extract_coin_base(coin) == target_base:
            matches.append(row_number)

    if len(matches) != 1:
        reason = "нет подходящей активной строки" if not matches else f"неоднозначно — подошло несколько строк: {matches}"
        print(f"[sheets_sync] Не удалось записать данные закрытия {exchange}/{symbol}: {reason}", flush=True)
        return False

    row_number = matches[0]

    # close_time_value должно быть непустым числом (серийная дата) — F6 у
    # пользователя это =ТДАТА(), она никогда не бывает None. Но пустая
    # СТРОКА "" (например, если F6 когда-нибудь станет условной формулой) —
    # тоже "нечего писать", просто не ловится проверкой "is None": строка
    # реального бага (12.09.2026) — API отчитался об успехе, а F осталась
    # пустой на глаз у пользователя, причина так и не установлена железно,
    # поэтому здесь и добавлена read-back проверка ниже, а не просто догадка.
    close_time_value = _with_sheets_retry(
        ws.acell, _CLOSE_TIMESTAMP_CELL, value_render_option="UNFORMATTED_VALUE",
    ).value

    updates = []
    if close_time_value is None or close_time_value == "":
        print(f"[sheets_sync] Ячейка {_CLOSE_TIMESTAMP_CELL} пуста (значение: {close_time_value!r}) — "
              f"F{row_number} для {exchange}/{symbol} не трогаю.", flush=True)
    else:
        updates.append({"range": f"F{row_number}", "values": [[close_time_value]]})
    if spot_close_price is not None:
        updates.append({"range": f"{_COL_SPOT_CLOSE_PRICE}{row_number}", "values": [[round(spot_close_price, 8)]]})
    if futures_close_price is not None:
        updates.append({"range": f"{_COL_FUTURES_CLOSE_PRICE}{row_number}", "values": [[round(futures_close_price, 8)]]})

    if not updates:
        print(f"[sheets_sync] Для {exchange}/{symbol} нечего записывать в строку {row_number} "
              f"(нет ни даты закрытия, ни цен).", flush=True)
        return False

    # Снимок (range, value) ДО вызова batch_update — gspread.Worksheet.
    # batch_update мутирует каждый элемент updates на месте, заменяя "range"
    # с голой метки ("F103") на абсолютизированную ("'Лист'!F103") перед
    # отправкой в API (см. gspread/worksheet.py). Если читать range из
    # updates ПОСЛЕ этого вызова (как было раньше) — ws.acell() получает
    # уже абсолютизированную строку, а не голую метку, и падает с
    # IncorrectCellLabel на каждой из 3 попыток (не транзиентно, retry не
    # помогает) — реальный случай, из-за которого запись в F103/AE103
    # ошибочно считалась неудавшейся 11.10.2026, хотя сам batch_update
    # скорее всего прошёл успешно.
    pending = [(u["range"], u["values"][0][0]) for u in updates]
    print(f"[sheets_sync] Пишу в строку {row_number} для {exchange}/{symbol}: {pending}.", flush=True)
    _with_sheets_retry(ws.batch_update, updates)

    # Читаем обратно то, что реально оказалось в каждой ячейке — Sheets API
    # в редких случаях может отчитаться об успехе, ничего фактически не
    # применив (защищённый диапазон, неожиданный формат ответа и т.п.), и
    # тогда лучше честно сообщить об ошибке, чем один раз соврать про
    # "записано" в финансовой таблице (см. CLAUDE.md). Реальный случай
    # именно с этим для F — 12.09.2026.
    any_ok = False
    for rng, expected in pending:
        written_value = _with_sheets_retry(ws.acell, rng, value_render_option="UNFORMATTED_VALUE").value
        if written_value != expected:
            print(f"[sheets_sync] После записи в {rng} для {exchange}/{symbol} значение при чтении "
                  f"({written_value!r}) не совпадает с записанным ({expected!r}) — считаю эту запись неудавшейся.",
                  flush=True)
        else:
            any_ok = True

    if any_ok:
        print(f"[sheets_sync] Записаны данные закрытия в строку {row_number} для {exchange}/{symbol}.", flush=True)
    return any_ok


def recover_aster_close_prices(open_symbols, fetch_price, *, now_ms: int,
                               lookback_minutes: float) -> None:
    """Заполнить только пустую AE у недавно закрытого шорта Aster.

    F — сохранённый снимок времени закрытия, а не время повторной попытки.
    Не трогаем F/AD, активные, старые, неоднозначные строки и введённые цены.
    """
    ws = _with_sheets_retry(_open_worksheet)
    metadata = _with_sheets_retry(ws.spreadsheet.fetch_sheet_metadata,
                                  params={"fields": "properties(timeZone)"})
    sheet_tz = ZoneInfo(metadata["properties"]["timeZone"])
    epoch = datetime(1899, 12, 30)

    def serial_ms(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return None
        return int((epoch + timedelta(days=value)).replace(tzinfo=sheet_tz).timestamp() * 1000)

    def parse(row):
        # Диапазон B:AE: B=0, C=1, D=2, F=4, O=13, AE=29.
        fields = list(row) + [None] * max(0, 30 - len(row))
        return (_extract_coin_base(str(fields[0] or "")),
                str(fields[1] or "").strip().lower(),
                serial_ms(fields[2]), serial_ms(fields[4]),
                str(fields[13] or "").strip().lower(), fields[29])

    rows = _with_sheets_retry(ws.get, f"B{_FIRST_DATA_ROW}:AE",
                              value_render_option=ValueRenderOption.unformatted)
    aster_rows = [(i, parsed) for i, row in enumerate(rows, _FIRST_DATA_ROW)
                  if (parsed := parse(row))[0] and parsed[4] == "aster"]
    for row_number, snapshot in aster_rows:
        coin, status, opened_ms, closed_ms, _, existing = snapshot
        symbol = f"{coin}USDT"
        if (status != "done" or existing not in (None, "") or symbol in open_symbols
                or opened_ms is None or closed_ms is None or opened_ms >= closed_ms
                or not now_ms - 86_400_000 <= closed_ms <= now_ms):
            continue
        start_ms = max(opened_ms, closed_ms - int(lookback_minutes * 60 * 1000))
        # У другого шорта на этой монете не должно быть пересечения с
        # окном поиска: иначе сделки нельзя уверенно отнести к этой строке.
        if any(other_num != row_number and other[0] == coin
               and (other[2] is None or other[2] <= closed_ms)
               and (other[3] is None or other[3] >= start_ms)
               for other_num, other in aster_rows):
            print(f"[sheets_sync] Восстановление AE{row_number} для aster/{symbol}: неоднозначное окно.", flush=True)
            continue
        try:
            price = fetch_price(symbol, start_ms, closed_ms)
            if price is None or not math.isfinite(price) or price <= 0:
                print(f"[sheets_sync] Восстановление AE{row_number} для aster/{symbol}: нет достоверной цены.", flush=True)
                continue
            # Строка могла измениться после запросов к бирже. Сверяем
            # исходные поля и проверяем даже формулу, возвращающую пустоту.
            current = _with_sheets_retry(ws.get, f"B{row_number}:AE{row_number}",
                                         value_render_option=ValueRenderOption.unformatted)
            cell = f"AE{row_number}"
            if not current or parse(current[0]) != snapshot:
                continue
            if _with_sheets_retry(ws.acell, cell, value_render_option="FORMULA").value not in (None, ""):
                continue
            value = round(price, 8)
            _with_sheets_retry(ws.batch_update, [{"range": cell, "values": [[value]]}])
            written = _with_sheets_retry(ws.acell, cell, value_render_option="UNFORMATTED_VALUE").value
            if written != value:
                print(f"[sheets_sync] Восстановление {cell} для aster/{symbol}: проверка записи не прошла.", flush=True)
                continue
            print(f"[sheets_sync] Восстановлена цена закрытия фьючерса aster/{symbol}: {cell}={value}.", flush=True)
        except Exception as exc:
            # Тип исключения достаточно информативен, не выводим подписанный URL.
            print(f"[sheets_sync] Восстановление AE{row_number} для aster/{symbol} не удалось ({type(exc).__name__}).", flush=True)


SHEET_SYNC_INTERVAL_MINUTES = float(os.environ.get("SHEET_SYNC_INTERVAL_MINUTES", "60"))


def sheet_sync_loop(secrets: dict) -> None:
    """
    Бесконечный цикл: раз в SHEET_SYNC_INTERVAL_MINUTES минут выполняет
    sync_once(). Запускается фоновым потоком из app.py — тем же паттерном,
    что и funding_alerts.alert_loop (ошибка на одной итерации не должна
    останавливать цикл целиком, следующая попытка — через тот же интервал).
    """
    interval_s = max(60.0, SHEET_SYNC_INTERVAL_MINUTES * 60)
    print(f"[sheets_sync] Запущен цикл синхронизации с Google Sheet каждые "
          f"{SHEET_SYNC_INTERVAL_MINUTES:.0f} мин.", flush=True)
    while True:
        try:
            sync_once(secrets)
        except Exception as e:
            print(f"[sheets_sync] Ошибка цикла синхронизации: {e}", flush=True)
        time.sleep(interval_s)


def main():
    """Разовый запуск из командной строки — для ручной проверки/отладки."""
    secrets = load_secrets()
    sync_once(secrets)


if __name__ == "__main__":
    main()
