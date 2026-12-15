#!/usr/bin/env python3
"""
График годовой ставки funding (APR) по всем открытым сейчас позициям —
дополнение к текстовому отчёту по кнопке "📈 Открытые позиции"
(см. bot_poll.py: send_open_positions_report()).

ЧТО НА ГРАФИКЕ:
  - Одна линия на каждую открытую сейчас позицию (пара биржа+символ);
    цвет линии — свой у КАЖДОЙ позиции, а не общий на всю биржу: первая
    (по алфавиту символа) позиция на бирже получает "базовый" цвет этой
    биржи (EXCHANGE_COLORS, как и раньше — не меняет уже привычную
    ассоциацию цвета с биржей для частого случая одной позиции), а
    вторая и далее позиции на ТОЙ ЖЕ бирже — следующий цвет из общего
    пула EXTRA_SERIES_COLORS (см. его докстринг), чтобы несколько
    одновременно открытых позиций на одной бирже (например, две на
    Lighter) не сливались в одну линию на графике.
  - По оси X — время (UTC), от даты открытия САМОЙ РАННЕЙ из всех сейчас
    открытых позиций (на любой бирже) до текущего момента. Линия каждой
    отдельной позиции начинается со своего собственного момента открытия
    (если он позже глобального начала графика) — до этого момента для
    неё просто нет данных, разрыв в линии, а не нулевая/придуманная ставка.
  - По оси Y — ГОДОВАЯ ставка funding (APR, %), а не "ставка за одну
    выплату" — периодичность выплат разная по биржам и даже по символам
    (1ч/4ч/8ч), поэтому сырые ставки за выплату между собой не сравнить
    напрямую. Приведение к годовым — funding_alerts.annualize(), та же
    функция, что и в отчёте по кнопке "🔮 Ставка финансирования".
  - Сетка по оси X — шаг GRID_STEP_HOURS часов (по умолчанию 4): реальная
    история ставок funding "проецируется" на эту сетку методом step-hold
    (в каждой точке сетки берётся последняя РЕАЛЬНО применённая на этот
    момент ставка) — так позиции с разной периодичностью выплат оказываются
    на одной сравнимой шкале, а не дёргаются каждая в свои моменты времени.

ИСТОЧНИК ДАННЫХ — фактически ПРИМЕНЁННЫЕ (не прогнозные) ставки funding:
  - Bybit, Lighter, dYdX — берутся из уже полученных для текстовой части
    отчёта записей fetch_all_time_open_positions() (funding_report.py), без
    дополнительных запросов к бирже: у Bybit в записи транзакции уже есть
    поле feeRate (реальная применённая ставка по конкретному начислению —
    но со знаком списания по счёту, а не рыночной ставки, знак
    переворачивается в _bybit_series_from_records, см. её докстринг),
    у Lighter — поле rate (см. WebSocket-схему PositionFunding в докстринге
    funding_report.fetch_lighter — тот же REST-эндпоинт отдаёт эти же поля),
    у dYdX — тоже поле rate (GET /v4/fundingPayments, см. докстринг
    funding_report.fetch_dydx) — чистая рыночная ставка, как у Lighter, знак
    тоже не переворачивается.
  - Aster, Gate — их записи о начислениях (income / funding_records /
    account_book) содержат только СУММУ в валюте, не сам процент ставки,
    поэтому для них отдельно (но так же без каких-либо ключей — это
    публичные рыночные данные) запрашивается история ставок funding по
    бирже в целом.

Построение графика — best-effort: если для какой-то отдельной позиции не
удалось получить историю ставок, эта позиция просто не попадает на график
(остальные строятся как обычно), а если не получилось построить график
целиком (нет вообще ни одной серии) — build_positions_apr_chart() вернёт
None, и вызывающий код (bot_poll.py) не станет прикладывать график к отчёту,
но текстовая часть отчёта к этому моменту уже отправлена.

── Второй набор графиков: прибыль за ПЕРИОД (кнопка "📅 Календарь" → неделя/
месяц/год/произвольный диапазон, см. bot_poll.send_period_report) ──────────

В отличие от графика APR выше (одна линия на каждую ОТКРЫТУЮ СЕЙЧАС
позицию, ставка в % годовых), здесь — сколько денег реально заработано/
потеряно по дням за произвольный ЗАВЕРШЁННЫЙ период, в USDT, БЕЗ разбивки
по биржам (согласовано с пользователем явно — общая картина важнее, чем
то, какая биржа сколько дала). Два PNG:
  - build_period_profit_bar_chart — столбец на каждый календарный день
    периода (зелёный/красный — тот же смысл, что и эмодзи 🟢/🔴 в
    текстовых отчётах), включая дни с нулевым результатом (не пропускаются
    — иначе разрывы в реальной активности выглядели бы как сжатая шкала
    времени, а не как "в этот день ничего не было");
  - build_period_profit_cumulative_chart — линия нарастающего итога.
Данные берёт daily_totals_msk() из уже полученных для текстовой части
отчёта records (funding_report.fetch_all_windowed) — повторных запросов к
биржам не делает. Сложение разных "активов" в одну сумму (без конвертации)
имеет смысл только потому, что на практике в этом боте всегда один
расчётный актив — USDT (см. CLAUDE.md про стратегию).
"""

import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

import matplotlib
matplotlib.use("Agg")  # без дисплея — рендерим сразу в файл
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.patheffects as pe

import aster_interval_history
from funding_report import MSK, _get_gate_proxies, CONTINUOUS_FUNDING_GAP_HOURS
from funding_alerts import (
    get_predicted_rate,
    annualize,
    ASTER_DEFAULT_FUNDING_INTERVAL_HOURS,
    BYBIT_DEFAULT_FUNDING_INTERVAL_HOURS,
    GATE_DEFAULT_FUNDING_INTERVAL_HOURS,
    LIGHTER_FUNDING_INTERVAL_HOURS,
    DYDX_FUNDING_INTERVAL_HOURS,
)

EXCHANGE_LABELS = {
    "aster": "Aster", "bybit": "Bybit", "lighter": "Lighter",
"gate": "Gate", "dydx": "dYdX", "ourbit": "OurBit", "xt": "XT.COM",
}
# Кислотная неоновая палитра — тёмный фон + свечение линий, см. build_positions_apr_chart.
# Базовый цвет биржи — используется для ПЕРВОЙ (по алфавиту символа) открытой
# позиции на этой бирже; вторая и далее позиции на той же бирже берут цвет из
# EXTRA_SERIES_COLORS ниже (см. его докстринг).
EXCHANGE_COLORS = {
    "aster":   "#00f0ff",  # кислотный циан
    "bybit":   "#faff00",  # кислотный жёлтый
    "lighter": "#ff00e6",  # кислотный маджента
    "gate":    "#ff3d3d",  # кислотный красный
    # dYdX сознательно НЕ добавлен сюда — все 8 имеющихся цветов (5 выше +
    # EXTRA_SERIES_COLORS) подобраны и проверены скриптом dataviz-скилла на
    # различимость между собой (см. комментарий выше), добавлять девятый
    # "на глаз" без повторного прогона валидатора — риск плохо различимой
    # пары цветов на графике. EXCHANGE_COLORS.get(exchange, "#999999") уже
    # даёт рабочий нейтральный fallback — им dYdX и пользуется сейчас.
}

# Пул цветов для ВТОРОЙ и последующих одновременно открытых позиций на ОДНОЙ
# и той же бирже (см. build_positions_apr_chart) — без него несколько позиций
# на одной бирже рисовались бы одним и тем же EXCHANGE_COLORS-цветом и визуально
# сливались бы в одну линию (реальный случай — две позиции на Lighter сразу).
# Цвета подобраны и проверены скриптом dataviz-скилла
# (scripts/validate_palette.js, --mode dark --surface "#0a0a0a" --pairs all)
# на различимость: все 8 цветов (5 из EXCHANGE_COLORS + эти 3) проходят порог
# ΔE>=15 между любой парой при обычном зрении ("Normal-vision floor" — то, что
# действительно важно для читаемости). Не проходит только общий порог
# "яркость для тёмной темы" (ожидаемо — это стилизованная неоновая палитра на
# чёрном фоне, а не обычный дашборд) и CVD-пара зелёный/жёлтый из ИСХОДНЫХ
# пяти цветов (унаследованная особенность, не новая — легенда с прямой
# подписью "Биржа: СИМВОЛ" у каждой линии и так обязательна по правилам
# скила для такого случая, и она уже есть).
EXTRA_SERIES_COLORS = [
    "#ff9500",  # неоновый оранжевый
    "#6a82ff",  # неоновый синий
    "#8a2be2",  # неоновый фиолетовый
]

# Оформление графика: тёмный фон + светящиеся линии.
CHART_BG_COLOR = "#0a0a0a"
CHART_FG_COLOR = "#dcdcdc"
CHART_GRID_COLOR = "#2a2a2a"

# Шаг сетки по оси X — см. докстринг модуля, раздел "ЧТО НА ГРАФИКЕ".
GRID_STEP_HOURS = 4

# Выше этого числа точек сетки подписи по оси X переключаются на
# автоматическое прореживание (matplotlib AutoDateLocator) — иначе на
# длинных позициях (недели-месяцы) подписи каждые 4 часа превращаются в
# нечитаемое месиво. Сами ДАННЫЕ при этом всё равно считаются на полной
# 4-часовой сетке (см. _build_grid) — прореживаются только подписи осей,
# не сама точность графика.
MAX_TICKS_AT_FULL_RESOLUTION = 60

# График в любом случае не заглядывает дальше этого числа дней назад, даже
# если самая ранняя из открытых позиций старше — на практике связки редко
# висят открытыми дольше месяца, а чем длиннее график, тем менее читаема
# 4-часовая детализация на нём (см. MAX_TICKS_AT_FULL_RESOLUTION). Позиции
# старше этого порога просто не показывают свою историю целиком — график
# начинается с даты открытия САМОЙ РАННЕЙ позиции, но не раньше, чем
# MAX_CHART_LOOKBACK_DAYS дней назад.
MAX_CHART_LOOKBACK_DAYS = 30


# ── Публичная история ставок funding — Aster, Gate ─────────────────────
# (без ключей: это рыночные данные биржи, не привязанные к аккаунту)

def _fetch_aster_rate_history(symbol: str, start_ms: int, end_ms: int) -> list:
    """
    [(fundingTime_ms, rate), ...] по возрастанию времени — публичный
    GET /fapi/v1/fundingRate, пагинация как в funding_report.fetch_aster()
    (лимит 1000 записей за раз, при усечении сдвигаем startTime на время
    последней полученной записи + 1мс).
    """
    all_points: list = []
    limit = 1000
    cur_start = start_ms
    while cur_start < end_ms:
        resp = requests.get(
            "https://fapi.asterdex.com/fapi/v1/fundingRate",
            params={"symbol": symbol, "startTime": cur_start, "endTime": end_ms, "limit": limit},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data:
            break
        for item in data:
            all_points.append((int(item["fundingTime"]), float(item["fundingRate"])))
        if len(data) < limit:
            break
        cur_start = int(data[-1]["fundingTime"]) + 1
    return all_points


def _fetch_gate_rate_history(symbol: str, start_ms: int, end_ms: int, settle: str = "usdt") -> list:
    """
    [(time_ms, rate), ...] — публичный GET /futures/{settle}/funding_rate.
    Поля ответа по документации Gate API v4 (модель FundingRateRecord) —
    "r" (ставка) и "t" (unix-время в секундах). Не проверено вживую (у
    сессии Claude нет доступа к api.gateio.ws) — если формат вдруг другой,
    записи просто пропускаются (не роняют остальной график), как уже было
    с неподтверждённый множитель контракта — см. funding-bot-handoff.md.
    """
    proxies = _get_gate_proxies()
    resp = requests.get(
        f"https://api.gateio.ws/api/v4/futures/{settle}/funding_rate",
        params={"contract": symbol, "limit": 1000, "from": start_ms // 1000, "to": end_ms // 1000},
        timeout=15, proxies=proxies,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("label"):
        raise RuntimeError(f"Gate funding_rate error {data.get('label')}: {data.get('message')}")

    all_points: list = []
    skipped = 0
    for item in data if isinstance(data, list) else []:
        t_raw, r_raw = item.get("t"), item.get("r")
        if t_raw is None or r_raw is None:
            skipped += 1
            continue
        all_points.append((int(float(t_raw)) * 1000, float(r_raw)))

    if skipped and not all_points:
        print(
            f"[chart/gate] Ни одной записи не распозналось в ответе funding_rate "
            f"для {symbol} — формат полей отличается от ожидаемого 'r'/'t'."
        )
    return all_points


# ── Реальные ставки из уже полученных записей — Bybit, Lighter ───────────────

def _bybit_series_from_records(records: list) -> dict:
    """symbol -> [(transactionTime_ms, rate), ...] из поля feeRate записей
    транзакций (уже получены для текстовой части отчёта, см. докстринг модуля).

    ЗНАК: в истории транзакций (/v5/account/transaction-log, type=SETTLEMENT)
    Bybit указывает feeRate со знаком списания по счёту (минус — когда по
    этому начислению аккаунт заплатил), а не со знаком рыночной ставки
    funding, в отличие от остальных бирж в этом модуле (Aster/Gate/
    Lighter — там сохраняется знак самой рыночной ставки: рынок в плюсе —
    лонги платят шортам, независимо от того, на какой вы стороне). Из-за
    этого при построении графика знак Bybit оказывался зеркальным
    относительно остальных бирж — переворачиваем здесь же, один раз, чтобы
    все серии на графике были в одной системе координат."""
    by_symbol: dict = defaultdict(list)
    for r in records:
        sym, t, rate = r.get("symbol"), r.get("transactionTime"), r.get("feeRate")
        if sym is None or t is None or rate in (None, ""):
            continue
        by_symbol[sym].append((int(t), -float(rate)))
    for points in by_symbol.values():
        points.sort()
    return by_symbol


def _lighter_series_from_records(records: list) -> dict:
    """symbol -> [(timestamp_ms, rate), ...] из поля rate записей
    positionFunding (уже получены для текстовой части отчёта)."""
    by_symbol: dict = defaultdict(list)
    for r in records:
        sym, t, rate = r.get("symbol"), r.get("timestamp"), r.get("rate")
        if sym is None or t is None or rate in (None, ""):
            continue
        by_symbol[sym].append((int(float(t)) * 1000, float(rate)))
    for points in by_symbol.values():
        points.sort()
    return by_symbol


def _dydx_series_from_records(records: list) -> dict:
    """symbol -> [(time_ms, rate), ...] из поля rate записей fundingPayments
    (funding_report.fetch_dydx уже прокидывает его в каждую запись) — та же
    чистая рыночная ставка, что у Lighter, знак переворачивать не нужно
    (см. докстринг fetch_dydx)."""
    by_symbol: dict = defaultdict(list)
    for r in records:
        sym, t, rate = r.get("symbol"), r.get("time_ms"), r.get("rate")
        if sym is None or t is None or rate in (None, ""):
            continue
        by_symbol[sym].append((int(t), float(rate)))
    for points in by_symbol.values():
        points.sort()
    return by_symbol


# ── Сбор всех серий (биржа, символ) -> [(time_ms, rate, interval_hours)] ─────

def _collect_series(open_results: dict) -> dict:
    """
    open_results — результат funding_report.fetch_all_time_open_positions(),
    переданный вызывающим кодом (bot_poll.py), а не запрошенный заново —
    он уже понадобился для текстовой части отчёта, повторный запрос ко всем
    биржам удвоил бы время построения отчёта без всякой пользы.

    Возвращает {(exchange, symbol): [(time_ms, rate, interval_hours), ...]}
    отсортированные по времени. Биржи/символы, для которых не удалось
    получить ни одной точки, просто отсутствуют в результате.

    История дальше MAX_CHART_LOOKBACK_DAYS дней назад не собирается вовсе
    (не только не показывается, а даже не запрашивается лишним запросом к
    бирже для Aster/Gate) — см. докстринг константы.
    """
    series: dict = {}
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - MAX_CHART_LOOKBACK_DAYS * 24 * 60 * 60 * 1000

    for exchange, (records, error) in open_results.items():
        if error or not records:
            continue

        if exchange == "bybit":
            for symbol, points in _bybit_series_from_records(records).items():
                points = [(t, r) for t, r in points if t >= cutoff_ms]
                if not points:
                    continue
                try:
                    _, _, interval_hours = get_predicted_rate("bybit", symbol)
                except Exception as e:
                    print(f"[chart/bybit] интервал для {symbol}: беру дефолт, {e}")
                    interval_hours = BYBIT_DEFAULT_FUNDING_INTERVAL_HOURS
                series[("bybit", symbol)] = [(t, r, interval_hours) for t, r in points]

        elif exchange == "lighter":
            for symbol, points in _lighter_series_from_records(records).items():
                points = [(t, r) for t, r in points if t >= cutoff_ms]
                if points:
                    series[("lighter", symbol)] = [(t, r, LIGHTER_FUNDING_INTERVAL_HOURS) for t, r in points]

        elif exchange == "dydx":
            for symbol, points in _dydx_series_from_records(records).items():
                points = [(t, r) for t, r in points if t >= cutoff_ms]
                if points:
                    series[("dydx", symbol)] = [(t, r, DYDX_FUNDING_INTERVAL_HOURS) for t, r in points]

        elif exchange == "xt":
            from xt_exchange import fetch_rate_history

            first = {}
            for record in records:
                symbol, timestamp = record["symbol"], record["time_ms"]
                first[symbol] = min(first.get(symbol, timestamp), timestamp)
            for symbol, timestamp in first.items():
                try:
                    points = fetch_rate_history(symbol, max(timestamp - 60_000, cutoff_ms), now_ms)
                except Exception as error:
                    print(f"[chart/xt] История ставок {symbol} недоступна: {error}")
                    continue
                if points:
                    series[(exchange, symbol)] = sorted(points)

        elif exchange == "ourbit":
            by_symbol = defaultdict(dict)
            for record in records:
                by_symbol[record["symbol"]].update(record.get("funding_rates", []))
            for symbol, rates in by_symbol.items():
                points = sorted((t, rate) for t, rate in rates.items() if t >= cutoff_ms)
                if not points:
                    continue
                try:
                    _, _, interval_hours = get_predicted_rate(exchange, symbol)
                except Exception as error:
                    if len(points) < 2:
                        print(f"[chart/ourbit] Интервал funding недоступен для {symbol}: {type(error).__name__}")
                        continue
                    interval_hours = (points[-1][0] - points[-2][0]) / 3_600_000
                series[(exchange, symbol)] = [(t, rate, interval_hours) for t, rate in points]

        elif exchange in ("aster", "gate"):
            time_field = {"aster": "time", "gate": "time"}[exchange]
            time_in_seconds = exchange == "gate"

            by_symbol_times: dict = defaultdict(list)
            for r in records:
                sym, raw_t = r.get("symbol"), r.get(time_field)
                if not sym or raw_t is None:
                    continue
                t_ms = int(float(raw_t)) * (1000 if time_in_seconds else 1)
                by_symbol_times[sym].append(t_ms)

            # Для Aster интервал начисления по символу иногда временно
            # сокращается биржей (см. aster_interval_history.py) — историю
            # ФАКТИЧЕСКИ наблюдённых интервалов грузим один раз на всю
            # биржу (не на каждый символ по отдельности), она нужна ниже
            # для точки в точку, а не только "текущий" интервал разом на
            # всю историю символа (так график не "плывёт" задним числом
            # после того как интервал у биржи вернётся к дефолту).
            aster_intervals_by_symbol = aster_interval_history.load_history() if exchange == "aster" else {}

            for symbol, times in by_symbol_times.items():
                # max(), не min() — не запрашиваем историю раньше cutoff_ms,
                # даже если позиция открыта раньше (см. MAX_CHART_LOOKBACK_DAYS)
                start_ms = max(min(times), cutoff_ms)
                try:
                    if exchange == "aster":
                        raw_points = _fetch_aster_rate_history(symbol, start_ms, now_ms)
                        hist = aster_intervals_by_symbol.get(symbol, [])
                        points = [
                            (t, r, aster_interval_history.interval_at(hist, t, ASTER_DEFAULT_FUNDING_INTERVAL_HOURS))
                            for t, r in raw_points
                        ]
                    else:  # gate
                        raw_points = _fetch_gate_rate_history(symbol, start_ms, now_ms)
                        try:
                            _, _, interval_hours = get_predicted_rate("gate", symbol)
                        except Exception as e:
                            print(f"[chart/gate] интервал для {symbol}: беру дефолт, {e}")
                            interval_hours = GATE_DEFAULT_FUNDING_INTERVAL_HOURS
                        points = [(t, r, interval_hours) for t, r in raw_points]
                except Exception as e:
                    print(f"[chart/{exchange}] Не удалось получить историю ставок {symbol}: {e}")
                    continue

                if points:
                    series[(exchange, symbol)] = sorted(points)

    return series


# ── 4-часовая сетка и проекция реальных точек на неё (step-hold) ─────────────

def _build_grid(start_ms: int, end_ms: int, step_hours: int = GRID_STEP_HOURS) -> list:
    step_ms = step_hours * 60 * 60 * 1000
    aligned_start = (start_ms // step_ms) * step_ms  # выравниваем по границе шага в UTC
    grid = list(range(aligned_start, end_ms, step_ms))
    if not grid or grid[-1] < end_ms:
        grid.append(end_ms)
    return grid


def _step_hold_on_grid(points: list, grid: list) -> list:
    """
    Для каждой точки сетки — последняя РЕАЛЬНО применённая точка (time,
    rate, interval_hours) на этот момент или раньше, либо None, если такой
    точки ещё не было (позиция на этот момент ещё не существовала).
    points должны быть отсортированы по времени по возрастанию.

    Значение "держится" вперёд только до CONTINUOUS_FUNDING_GAP_HOURS часов
    от своего момента — тот же порог и то же обоснование, что и в
    funding_report._trim_to_continuous_run (funding у перпетуалов идёт не
    реже раза в 8ч, поэтому более длинный разрыв — надёжный признак, что
    позиции в этот промежуток уже не было). Без этой границы одна закравшаяся
    в данные старая/ошибочная запись (см. handoff про Bybit createdTime,
    который не всегда сбрасывается при переоткрытии позиции) "протянула" бы
    линию плоской вперёд вплоть до самого графика — эта граница не даёт
    визуально исказить график, даже если выше по цепочке (funding_report.py)
    в данные всё же просочится что-то лишнее.
    """
    max_hold_ms = CONTINUOUS_FUNDING_GAP_HOURS * 60 * 60 * 1000
    result: list = []
    j, n = 0, len(points)
    last = None
    for gt in grid:
        while j < n and points[j][0] <= gt:
            last = points[j]
            j += 1
        if last is not None and gt - last[0] > max_hold_ms:
            result.append(None)
        else:
            result.append(last)
    return result


# ── Построение и сохранение PNG ───────────────────────────────────────────────

def build_positions_apr_chart(open_results: dict) -> str | None:
    """
    Строит график годовой ставки (APR) по всем открытым сейчас позициям и
    сохраняет его в /tmp. Возвращает путь к PNG-файлу, либо None, если не
    набралось ни одной серии данных (тогда вызывающий код просто не
    прикладывает график к отчёту — текстовая часть при этом не страдает).
    """
    series = _collect_series(open_results)
    if not series:
        return None

    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - MAX_CHART_LOOKBACK_DAYS * 24 * 60 * 60 * 1000
    # _collect_series уже не собирает точки старше cutoff_ms, так что это
    # избыточная подстраховка (на случай если сюда когда-нибудь передадут
    # серии в обход _collect_series) — дешёвая и ничего не меняет в обычном случае.
    earliest_ms = max(min(points[0][0] for points in series.values()), cutoff_ms)
    grid = _build_grid(earliest_ms, now_ms)

    # Цвет на каждую позицию, а не на всю биржу (см. докстринг модуля и
    # EXTRA_SERIES_COLORS) — первая по алфавиту символа позиция на бирже
    # берёт базовый цвет биржи, вторая и далее — следующий свободный цвет
    # из общего пула. Порядок фиксированный (отсортированные ключи), чтобы
    # один и тот же конкретный символ при повторной отрисовке с тем же
    # набором открытых позиций получал тот же цвет.
    symbols_by_exchange: dict = defaultdict(list)
    for exchange, symbol in sorted(series.keys()):
        symbols_by_exchange[exchange].append(symbol)
    color_by_key = {}
    extra_idx = 0
    for exchange, symbols in symbols_by_exchange.items():
        base_color = EXCHANGE_COLORS.get(exchange, "#999999")
        for i, symbol in enumerate(symbols):
            if i == 0:
                color_by_key[(exchange, symbol)] = base_color
            elif extra_idx < len(EXTRA_SERIES_COLORS):
                color_by_key[(exchange, symbol)] = EXTRA_SERIES_COLORS[extra_idx]
                extra_idx += 1
            else:
                # Пул дополнительных цветов исчерпан (очень много одновременных
                # позиций на одной бирже сразу, на практике не ожидается) —
                # лучше повторно использовать базовый цвет биржи, чем остаться
                # без линии вовсе.
                color_by_key[(exchange, symbol)] = base_color

    # Тёмная неоновая тема: тёмный фон, кислотные линии со свечением
    # (несколько всё более тонких и ярких полупрозрачных слоёв поверх
    # базовой линии + лёгкий контурный path_effect) — чисто визуальное
    # оформление, логика графика (сетка/step-hold/аннуализация) не меняется.
    fig, ax = plt.subplots(figsize=(11, 6), dpi=150)
    fig.patch.set_facecolor(CHART_BG_COLOR)
    ax.set_facecolor(CHART_BG_COLOR)

    for (exchange, symbol), points in sorted(series.items()):
        # Один недавний settlement XT может попасть между отметками сетки.
        # Добавляем фактические точки XT, чтобы ряд не исчез при проекции.
        plot_grid = sorted(set(grid) | {point[0] for point in points}) if exchange == "xt" else grid
        held = _step_hold_on_grid(points, plot_grid)
        xs, ys = [], []
        for gt, held_point in zip(plot_grid, held):
            if held_point is None:
                continue  # позиции ещё не было на этот момент — разрыв линии, не ноль
            _, rate, interval_hours = held_point
            xs.append(datetime.fromtimestamp(gt / 1000, tz=timezone.utc))
            ys.append(annualize(rate, interval_hours))
        if not xs:
            continue

        color = color_by_key[(exchange, symbol)]
        label = f"{EXCHANGE_LABELS.get(exchange, exchange)}: {symbol}"
        # Слои свечения (широкие, полупрозрачные, снизу) + основная яркая линия сверху.
        for lw, alpha in [(6, 0.10), (4, 0.18), (2.4, 0.35)]:
            ax.plot(xs, ys, color=color, linewidth=lw, alpha=alpha, solid_capstyle="round")
        ax.plot(
            xs, ys, color=color, linewidth=1.4, marker="o", markersize=2.2, label=label,
            path_effects=[pe.Stroke(linewidth=2.2, foreground=color, alpha=0.5), pe.Normal()],
        )

    ax.set_title("Годовая ставка funding (APR) по открытым позициям", color=CHART_FG_COLOR)
    ax.set_xlabel("Время (UTC)", color=CHART_FG_COLOR)
    ax.set_ylabel("APR, %", color=CHART_FG_COLOR)
    ax.axhline(0, color="#666666", linewidth=0.8, linestyle="--")
    ax.grid(True, color=CHART_GRID_COLOR, alpha=0.5)
    ax.tick_params(colors=CHART_FG_COLOR)
    for spine in ax.spines.values():
        spine.set_color(CHART_GRID_COLOR)

    if len(grid) <= MAX_TICKS_AT_FULL_RESOLUTION:
        ax.xaxis.set_major_locator(mdates.HourLocator(interval=GRID_STEP_HOURS))
    else:
        # Длинная позиция — подписи каждые 4ч были бы нечитаемы, прореживаем
        # автоматически. Сами данные всё равно на полной 4-часовой сетке.
        ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=12))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m %H:%M"))
    fig.autofmt_xdate(rotation=45)

    legend = ax.legend(loc="upper left", fontsize=8, ncol=2, facecolor=CHART_BG_COLOR, edgecolor=CHART_GRID_COLOR)
    for text in legend.get_texts():
        text.set_color(CHART_FG_COLOR)
    fig.tight_layout()

    path = f"/tmp/positions_apr_chart_{int(time.time())}.png"
    fig.savefig(path, facecolor=CHART_BG_COLOR)
    plt.close(fig)
    return path


# ── Прибыль за период (неделя/месяц/год/диапазон) — bot_poll.send_period_report ─

# Поля записи (сумма начисления, время начисления, единица времени) по
# каждой бирже — те же самые поля, что уже используются в других местах
# этого проекта: income_field — как в funding_report._section_lines,
# time_field/time_unit — как в _collect_series/_bybit_series_from_records/
# _lighter_series_from_records выше (там же и обоснование каждого поля).
_PERIOD_INCOME_FIELDS = {
    "aster":   ("income",  "time",             "ms"),
    "bybit":   ("funding", "transactionTime",  "ms"),
    "lighter": ("change",  "timestamp",        "s"),
    "gate":    ("change",  "time",             "s"),
    "kucoin":  ("funding", "timePoint",        "ms"),
    "ourbit": ("income", "time_ms", "ms"),
    "xt": ("income", "time_ms", "ms"),
}

PROFIT_COLOR = "#39ff14"      # прибыльный день / рост накопительного итога — цвет "плюс", не привязан к конкретной бирже (просто переиспользован кислотный зелёный из EXCHANGE_COLORS)
LOSS_COLOR = "#ff3d3d"        # убыточный день — цвет "минус" (переиспользован кислотный красный из EXCHANGE_COLORS)
CUMULATIVE_COLOR = "#ffd24d"  # накопительный итог — отдельный акцентный цвет, намеренно НЕ из EXCHANGE_COLORS (это не биржа, а общий итог)


def daily_totals_msk(results: dict, start_ms: int, end_ms: int) -> dict:
    """
    {date (МСК): суммарная прибыль за этот день по ВСЕМ биржам и активам
    вместе} — БЕЗ разбивки по биржам (согласовано с пользователем явно).

    results — тот же {"aster": (records, error), ...}, что уже получен
    funding_report.fetch_all_windowed() для текстовой части отчёта
    (send_period_report в bot_poll.py) — повторных запросов к биржам не
    делает.

    КАЖДЫЙ календарный день периода [start_ms, end_ms) присутствует в
    результате, даже если начислений в этот день не было (0.0) — иначе на
    графике реальные "пустые" промежутки (например, позиция была закрыта)
    выглядели бы как сжатая шкала времени без каких-либо признаков разрыва,
    а не как "в этот день дохода не было".
    """
    day_start = datetime.fromtimestamp(start_ms / 1000, tz=MSK).date()
    day_end = datetime.fromtimestamp((end_ms - 1) / 1000, tz=MSK).date()
    daily: dict = {}
    d = day_start
    while d <= day_end:
        daily[d] = 0.0
        d += timedelta(days=1)

    for exchange, (income_field, time_field, time_unit) in _PERIOD_INCOME_FIELDS.items():
        records, error = results.get(exchange, (None, None))
        if error or not records:
            continue
        for r in records:
            raw_t = r.get(time_field)
            income = r.get(income_field)
            if raw_t is None or income in (None, ""):
                continue
            try:
                t_ms = int(float(raw_t)) * (1000 if time_unit == "s" else 1)
                day = datetime.fromtimestamp(t_ms / 1000, tz=MSK).date()
                daily[day] = daily.get(day, 0.0) + float(income)
            except (TypeError, ValueError):
                continue

    return daily


def _period_chart_xaxis(ax, days: list) -> None:
    """Общая настройка оси X для обоих графиков прибыли за период —
    дневная сетка на коротких периодах, автопрореживание на длинных (тот
    же приём, что и MAX_TICKS_AT_FULL_RESOLUTION у графика APR)."""
    if len(days) <= 31:
        interval = max(1, len(days) // 15 or 1)
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=interval))
    else:
        ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=15))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))


def build_period_profit_bar_chart(daily_totals: dict) -> str | None:
    """Столбец прибыли на каждый календарный день периода (зелёный/красный,
    см. PROFIT_COLOR/LOSS_COLOR). None, если daily_totals пуст (нет ни
    одного дня — вызывающий код тогда просто не прикладывает картинку)."""
    if not daily_totals:
        return None
    days = sorted(daily_totals.keys())
    values = [daily_totals[d] for d in days]
    xs = [datetime(d.year, d.month, d.day) for d in days]
    colors = [PROFIT_COLOR if v >= 0 else LOSS_COLOR for v in values]

    fig, ax = plt.subplots(figsize=(11, 5), dpi=150)
    fig.patch.set_facecolor(CHART_BG_COLOR)
    ax.set_facecolor(CHART_BG_COLOR)

    ax.bar(xs, values, color=colors, width=0.8)

    ax.set_title("Прибыль по дням (все биржи вместе)", color=CHART_FG_COLOR)
    ax.set_xlabel("Дата (МСК)", color=CHART_FG_COLOR)
    ax.set_ylabel("USDT", color=CHART_FG_COLOR)
    ax.axhline(0, color="#666666", linewidth=0.8)
    ax.grid(True, color=CHART_GRID_COLOR, alpha=0.5, axis="y")
    ax.tick_params(colors=CHART_FG_COLOR)
    for spine in ax.spines.values():
        spine.set_color(CHART_GRID_COLOR)

    _period_chart_xaxis(ax, days)
    fig.autofmt_xdate(rotation=45)
    fig.tight_layout()

    path = f"/tmp/period_profit_bar_{int(time.time())}.png"
    fig.savefig(path, facecolor=CHART_BG_COLOR)
    plt.close(fig)
    return path


def build_period_profit_cumulative_chart(daily_totals: dict) -> str | None:
    """Линия нарастающего итога прибыли за период (см. CUMULATIVE_COLOR).
    None, если daily_totals пуст."""
    if not daily_totals:
        return None
    days = sorted(daily_totals.keys())
    xs = [datetime(d.year, d.month, d.day) for d in days]
    cum: list[float] = []
    running = 0.0
    for d in days:
        running += daily_totals[d]
        cum.append(running)

    fig, ax = plt.subplots(figsize=(11, 5), dpi=150)
    fig.patch.set_facecolor(CHART_BG_COLOR)
    ax.set_facecolor(CHART_BG_COLOR)

    for lw, alpha in [(6, 0.10), (4, 0.18), (2.4, 0.35)]:
        ax.plot(xs, cum, color=CUMULATIVE_COLOR, linewidth=lw, alpha=alpha, solid_capstyle="round")
    ax.plot(
        xs, cum, color=CUMULATIVE_COLOR, linewidth=1.6, marker="o", markersize=3,
        path_effects=[pe.Stroke(linewidth=2.4, foreground=CUMULATIVE_COLOR, alpha=0.5), pe.Normal()],
    )

    ax.set_title("Накопительная прибыль за период (все биржи вместе)", color=CHART_FG_COLOR)
    ax.set_xlabel("Дата (МСК)", color=CHART_FG_COLOR)
    ax.set_ylabel("USDT, нарастающим итогом", color=CHART_FG_COLOR)
    ax.axhline(0, color="#666666", linewidth=0.8, linestyle="--")
    ax.grid(True, color=CHART_GRID_COLOR, alpha=0.5)
    ax.tick_params(colors=CHART_FG_COLOR)
    for spine in ax.spines.values():
        spine.set_color(CHART_GRID_COLOR)

    _period_chart_xaxis(ax, days)
    fig.autofmt_xdate(rotation=45)
    fig.tight_layout()

    path = f"/tmp/period_profit_cumulative_{int(time.time())}.png"
    fig.savefig(path, facecolor=CHART_BG_COLOR)
    plt.close(fig)
    return path


def build_apr_history_chart(history: list[dict]) -> str | None:
    """Строит историю зафиксированного ежедневного APR из Google Sheets."""
    if not history:
        return None
    ordered = sorted(history, key=lambda item: item["date_msk"])
    xs = [
        datetime(item["date_msk"].year, item["date_msk"].month, item["date_msk"].day)
        for item in ordered
    ]
    values = [float(item["apr_percent"]) for item in ordered]

    fig, ax = plt.subplots(figsize=(11, 5), dpi=150)
    fig.patch.set_facecolor(CHART_BG_COLOR)
    ax.set_facecolor(CHART_BG_COLOR)
    color = "#00f0a0"
    for lw, alpha in [(6, 0.10), (4, 0.18), (2.4, 0.35)]:
        ax.plot(xs, values, color=color, linewidth=lw, alpha=alpha, solid_capstyle="round")
    ax.plot(
        xs, values, color=color, linewidth=1.7, marker="o", markersize=4,
        path_effects=[pe.Stroke(linewidth=2.4, foreground=color, alpha=0.5), pe.Normal()],
    )
    ax.set_title("История APR по дням", color=CHART_FG_COLOR)
    ax.set_xlabel("Дата (МСК)", color=CHART_FG_COLOR)
    ax.set_ylabel("APR, % годовых", color=CHART_FG_COLOR)
    ax.axhline(0, color="#666666", linewidth=0.8, linestyle="--")
    ax.grid(True, color=CHART_GRID_COLOR, alpha=0.5)
    ax.tick_params(colors=CHART_FG_COLOR)
    for spine in ax.spines.values():
        spine.set_color(CHART_GRID_COLOR)
    if len(xs) <= 31:
        interval = max(1, len(xs) // 15 or 1)
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=interval))
    else:
        ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=15))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    fig.autofmt_xdate(rotation=45)
    fig.tight_layout()

    path = f"/tmp/apr_history_{int(time.time())}.png"
    fig.savefig(path, facecolor=CHART_BG_COLOR)
    plt.close(fig)
    return path
