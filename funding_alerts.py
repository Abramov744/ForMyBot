#!/usr/bin/env python3
"""
Алерты об отрицательном ПРОГНОЗНОМ funding rate по открытым позициям.

Идея: каждые ALERT_CHECK_INTERVAL_MINUTES минут (по умолчанию 60) для
каждой подключённой биржи запрашивается список сейчас открытых позиций
(переиспользует fetch_*_open_symbols из funding_report.py — то же самое,
что уже используется для /positions), а затем для каждого символа —
ПРОГНОЗНАЯ ставка на СЛЕДУЮЩУЮ выплату funding (публичные, не требующие
подписи эндпоинты бирж). Если ставка отрицательная — по вашей стратегии
(шорт на фьючерсах + лонг на споте, доход только с шорта) это означает,
что следующую выплату вы заплатите, а не получите — бот присылает алерт
в Telegram ДО момента списания.

Отрицательная ставка не превращается в поток одинаковых сообщений: алерт
шлётся только на "переходе" из неотрицательной ставки в отрицательную
(edge-triggered per (биржа, символ)). Как только ставка возвращается
к неотрицательной — состояние сбрасывается и следующий уход в минус
снова пришлёт алерт. Состояние хранится в памяти процесса, поэтому
переживает только пока жив процесс (перезапуск на Railway — состояние
обнуляется, возможен один лишний алерт сразу после деплоя, если ставка
в этот момент уже отрицательная — это осознанный компромисс ради простоты).

ВАЖНО про источники прогнозной ставки — не все биржи одинаково честны:
  - Aster, Bybit — эндпоинт отдаёт именно ставку, которая будет
    применена к СЛЕДУЮЩЕЙ выплате (подтверждено документацией/полем
    nextFundingTime/nextSettleTime рядом с этим же значением).
  - Gate — есть отдельное поле funding_rate_indicative именно для этого
    (funding_rate — это уже применённая, историческая ставка).
  - Lighter — публичный эндпоинт funding-rates не документирует явно,
    прогноз это или последняя расчётная ставка; используется как есть,
    это лучшее, что доступно публично.

Те же get_open_positions()/get_predicted_rate() используются и для
build_predicted_rates_report() — отчёта по запросу для команды /rates в
Telegram-боте (см. bot_poll.py), не только для фонового цикла алертов.

ГОДОВАЯ СТАВКА (APR) — периодичность выплат сильно различается по биржам
(1ч/4ч/8ч в зависимости от биржи и даже конкретного символа), поэтому
сравнивать сами ставки "за выплату" между биржами напрямую нельзя — нужно
привести к общему знаменателю. get_predicted_rate() возвращает интервал
выплат вместе со ставкой (третий элемент кортежа), и annualize() считает
APR = ставка_за_выплату × (24 / интервал_в_часах) × 365. Источник интервала
у каждой биржи свой (см. комментарии над каждым _fetch_*_predicted_rate):
  - Bybit, Gate — отдают интервал прямо в том же ответе, что и саму
    ставку (fundingIntervalHour / collectCycle / funding_interval) —
    ничего дополнительно запрашивать не нужно.
  - Aster — интервал не в premiumIndex, а в отдельном публичном (без
    подписи) эндпоинте /fapi/v1/fundingInfo, который отдаёт его только для
    символов с НЕстандартным интервалом (документированное поведение
    Binance-совместимых API) — для всех остальных подразумевается дефолт
    8ч. Список кэшируется в памяти процесса на ASTER_FUNDING_INTERVALS_
    CACHE_TTL_S, чтобы не дёргать лишний раз при каждом символе.
  - Lighter — единственная биржа, где funding зафиксирован протоколом на
    уровне "раз в час" для вообще всех рынков (не варьируется по символам,
    задокументировано в docs.lighter.xyz/perpetual-futures/funding) —
    поэтому просто константа, без похода в API за этим значением.
Для Aster/Bybit/Gate, если по какой-то причине поле интервала не
пришло в ответе, используется задокументированный дефолт биржи (8ч почти
везде) — это единственное разумное поведение при отсутствии данных, но
из-за этого APR в таком случае может быть немного неточным именно для
символов с нестандартным интервалом; такое расхождение проявится только
если сама биржа перестанет отдавать это поле.
"""

import os
import time
from datetime import datetime, timezone, timedelta
from math import isfinite
from urllib.parse import quote

import requests

import aster_interval_history
from balances import _gate_futures_account_raw, _aster_signed_get
from liquidation_alerts import (
    _bybit_liquidation_positions,
    _aster_liquidation_positions,
    _kucoin_liquidation_positions,
    _gate_liquidation_positions,
    _lighter_liquidation_positions,
    _dydx_liquidation_positions,
    _htx_liquidation_positions,
    _xt_liquidation_positions,
)
from sheets_sync import read_active_sheet_pairs
from funding_report import (
    OURBIT_FUTURES_BASE_URL,
    _get_ourbit_proxies,
    MSK,
    load_secrets,
    send_telegram_broadcast,
    fetch_aster_open_symbols,
    fetch_bybit_open_symbols,
    fetch_lighter_open_symbols,
    fetch_lighter_markets,
    fetch_lighter_mark_prices,
    fetch_gate_open_symbols,
    fetch_kucoin_open_symbols,
    fetch_dydx_open_symbols,
    fetch_htx_open_symbols,
    xt_open_times,
    HTX_BASE_URL,
    _cached_raw_positions,
    _aster_positions_raw,
    _lighter_positions_raw,
    _lighter_user_stats_raw,
    _gate_positions_raw,
    _htx_positions_raw,
    _htx_cross_account_raw,
    _dydx_subaccount_raw,
    _dydx_market_info,
    _dydx_mark_price,
    DYDX_INDEXER_BASE_URL,
    _get_proxies,
    _get_gate_proxies,
    _get_kucoin_proxies,
    _get_dydx_proxies,
    _get_htx_proxies,
)

ALERT_CHECK_INTERVAL_MINUTES = float(os.environ.get("ALERT_CHECK_INTERVAL_MINUTES", "60"))
# Порог в ДОЛЯХ (не в процентах): 0.0 -> алерт при любой ставке < 0
FUNDING_ALERT_THRESHOLD = float(os.environ.get("FUNDING_ALERT_THRESHOLD", "0.0"))

EXCHANGE_LABELS = {
    "aster": "Aster", "bybit": "Bybit", "lighter": "Lighter",
"gate": "Gate", "kucoin": "KuCoin", "dydx": "dYdX",
    "htx": "HTX", "xt": "XT.COM", "ourbit": "OurBit · позиции указаны в таблице",
}

# Дефолтный интервал выплат (часы), используется только если биржа не
# отдала его явно в ответе — см. докстринг модуля, раздел "ГОДОВАЯ СТАВКА".
ASTER_DEFAULT_FUNDING_INTERVAL_HOURS = 8.0
BYBIT_DEFAULT_FUNDING_INTERVAL_HOURS = 8.0
GATE_DEFAULT_FUNDING_INTERVAL_HOURS = 8.0
# KuCoin отдаёт granularity (интервал) в каждом ответе — используется как
# дефолт только если поле неожиданно отсутствует (не должно происходить по
# документации, но остальные биржи в этом файле тоже на этот случай имеют
# дефолт, см. остальные константы выше).
KUCOIN_DEFAULT_FUNDING_INTERVAL_HOURS = 8.0
# HTX — стандартный 8-часовой цикл расчёта (00:00/08:00/16:00 по Сингапуру,
# GMT+8), подтверждено офиц. docs (раздел FAQ "Settlement"). Публичный
# эндпоинт swap_funding_rate интервал явно не отдаёт, поэтому дефолт
# используется всегда (не как запасной вариант, как у остальных бирж выше).
HTX_DEFAULT_FUNDING_INTERVAL_HOURS = 8.0
# У Lighter funding зафиксирован протоколом на "раз в час" для всех рынков
# без исключений — не запрашивается через API, см. докстринг модуля.
LIGHTER_FUNDING_INTERVAL_HOURS = 1.0


# ── Список сейчас открытых позиций по всем подключённым биржам ───────────────

def get_open_positions(secrets: dict) -> tuple[dict, set]:
    """
    ({"aster": ["BTCUSDT", ...], "bybit": [...], ...}, {биржи_с_ошибкой_запроса})
    — только подключённые биржи.

    ВТОРОЙ элемент — множество бирж, у которых запрос списка открытых
    позиций В ЭТОМ ВЫЗОВЕ завершился ошибкой (транзиентный сбой сети/прокси/
    временная ошибка API) — раньше это никак не отличалось от "открытых
    позиций на бирже действительно нет" (биржа просто не попадала в
    result). На практике это привело к реальному багу: sltp_alerts.py
    сравнивает список открытых позиций с предыдущим проходом, чтобы
    обнаружить закрытие — один разовый сетевой сбой на, скажем, Gate
    заставлял результат выглядеть как "на Gate открытых позиций теперь 0",
    что sltp_alerts.py читал как "ВСЕ открытые на Gate позиции только что
    закрылись" — ложный алерт о закрытии в Telegram И ложная запись даты
    закрытия в Google Sheet для позиции, которая на самом деле всё ещё
    открыта (см. историю бага — реальный случай с Gate BTW_USDT). Теперь
    вызывающий код (см. sltp_alerts.check_closed_positions) может явно
    пропустить сравнение для биржи, чьё текущее состояние на самом деле
    неизвестно, а не спутать это с "позиций нет".
    """
    result: dict = {}
    failed: set = set()

    if "user" in secrets:
        try:
            symbols = fetch_aster_open_symbols(
                secrets["user"], secrets["signer"], secrets["signer_private_key"],
            )
            result["aster"] = sorted(symbols)
        except Exception as e:
            print(f"[alerts/aster] Не удалось получить открытые позиции: {e}")
            failed.add("aster")

    if "bybit_api_key" in secrets:
        try:
            open_times = fetch_bybit_open_symbols(secrets["bybit_api_key"], secrets["bybit_api_secret"])
            result["bybit"] = sorted(open_times.keys())
        except Exception as e:
            print(f"[alerts/bybit] Не удалось получить открытые позиции: {e}")
            failed.add("bybit")

    if "lighter_account_index" in secrets:
        try:
            symbols = fetch_lighter_open_symbols(secrets["lighter_account_index"], secrets["lighter_auth_token"])
            result["lighter"] = sorted(symbols)
        except Exception as e:
            print(f"[alerts/lighter] Не удалось получить открытые позиции: {e}")
            failed.add("lighter")

    if "gate_api_key" in secrets:
        try:
            symbols = fetch_gate_open_symbols(secrets["gate_api_key"], secrets["gate_api_secret"])
            result["gate"] = sorted(symbols)
        except Exception as e:
            print(f"[alerts/gate] Не удалось получить открытые позиции: {e}")
            failed.add("gate")

    if "kucoin_api_key" in secrets:
        try:
            open_times = fetch_kucoin_open_symbols(
                secrets["kucoin_api_key"], secrets["kucoin_api_secret"], secrets["kucoin_api_passphrase"],
            )
            result["kucoin"] = sorted(open_times.keys())
        except Exception as e:
            print(f"[alerts/kucoin] Не удалось получить открытые позиции: {e}")
            failed.add("kucoin")

    # dYdX — попадает в список открытых позиций (значит участвует в
    # sltp_alerts.check_closed_positions, детекции закрытия), но НЕ в
    # _PREDICTED_RATE_FETCHERS ниже — get_predicted_rate() для dydx кидает
    # ValueError на каждый символ (см. её докстринг), что здесь и везде, где
    # она используется, аккуратно ловится и просто пропускает символ без
    # алерта по ставке funding — см. README про текущий охват интеграции.
    if "dydx_address" in secrets:
        try:
            symbols = fetch_dydx_open_symbols(secrets["dydx_address"], secrets["dydx_subaccount_number"])
            result["dydx"] = sorted(symbols)
        except Exception as e:
            print(f"[alerts/dydx] Не удалось получить открытые позиции: {e}")
            failed.add("dydx")

    if "htx_api_key" in secrets:
        try:
            open_times = fetch_htx_open_symbols(secrets["htx_api_key"], secrets["htx_api_secret"])
            result["htx"] = sorted(open_times.keys())
        except Exception as e:
            print(f"[alerts/htx] Не удалось получить открытые позиции: {e}")
            failed.add("htx")

    if "xt_api_key" in secrets:
        try:
            result["xt"] = sorted(xt_open_times(secrets))
        except Exception as error:
            print(f"[alerts/xt] Не удалось получить открытые шорты: {error}")
            failed.add("xt")

    return result, failed


# ── Прогнозная ставка на следующую выплату — публичные эндпоинты бирж ────────

_aster_funding_intervals_cache: dict = {}
_aster_funding_intervals_cache_ts: float = 0.0
# Сами интервалы у биржи меняются крайне редко (это не рыночные данные,
# а конфигурация символа), поэтому кэш держим долго — час.
ASTER_FUNDING_INTERVALS_CACHE_TTL_S = 3600


def _fetch_aster_funding_intervals() -> dict:
    """
    symbol -> fundingIntervalHours, ТОЛЬКО для символов с нестандартным
    интервалом (см. докстринг модуля) — публичный эндпоинт без подписи.
    Для символа, которого нет в результате, действует дефолт 8ч
    (ASTER_DEFAULT_FUNDING_INTERVAL_HOURS) — это задокументированное
    поведение Binance-совместимого API, не догадка.
    """
    global _aster_funding_intervals_cache, _aster_funding_intervals_cache_ts
    now = time.time()
    if _aster_funding_intervals_cache and now - _aster_funding_intervals_cache_ts <= ASTER_FUNDING_INTERVALS_CACHE_TTL_S:
        return _aster_funding_intervals_cache

    resp = requests.get("https://fapi.asterdex.com/fapi/v1/fundingInfo", timeout=15)
    resp.raise_for_status()
    data = resp.json()
    _aster_funding_intervals_cache = {
        item["symbol"]: float(item["fundingIntervalHours"])
        for item in data
        if item.get("symbol") and item.get("fundingIntervalHours") is not None
    }
    _aster_funding_intervals_cache_ts = now
    return _aster_funding_intervals_cache


def _fetch_aster_predicted_rate(symbol: str) -> tuple[float, int | None, float]:
    resp = requests.get(
        "https://fapi.asterdex.com/fapi/v3/premiumIndex",
        params={"symbol": symbol}, timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        data = data[0] if data else {}
    next_ms = int(data["nextFundingTime"]) if data.get("nextFundingTime") else None

    try:
        interval_hours = _fetch_aster_funding_intervals().get(
            symbol, ASTER_DEFAULT_FUNDING_INTERVAL_HOURS,
        )
    except Exception as e:
        print(f"[rates/aster] Не удалось получить fundingInfo, беру дефолт {ASTER_DEFAULT_FUNDING_INTERVAL_HOURS:g}ч: {e}")
        interval_hours = ASTER_DEFAULT_FUNDING_INTERVAL_HOURS

    return float(data["lastFundingRate"]), next_ms, interval_hours


def _fetch_bybit_predicted_rate(symbol: str) -> tuple[float, int | None, float]:
    proxies = _get_proxies()
    resp = requests.get(
        "https://api.bybit.com/v5/market/tickers",
        params={"category": "linear", "symbol": symbol}, timeout=15, proxies=proxies,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("retCode", 0) != 0:
        raise RuntimeError(f"Bybit tickers error {data.get('retCode')}: {data.get('retMsg')}")
    items = data.get("result", {}).get("list", [])
    if not items:
        raise RuntimeError(f"Bybit: нет данных тикера по {symbol}")
    item = items[0]
    next_ms = int(item["nextFundingTime"]) if item.get("nextFundingTime") else None
    # fundingIntervalHour — прямо в тикере (см. докстринг модуля), в тех же
    # единицах (часах), что нам и нужно, без похода в instruments-info.
    interval_hours = (
        float(item["fundingIntervalHour"])
        if item.get("fundingIntervalHour")
        else BYBIT_DEFAULT_FUNDING_INTERVAL_HOURS
    )
    return float(item["fundingRate"]), next_ms, interval_hours


def _fetch_gate_predicted_rate(symbol: str, settle: str = "usdt") -> tuple[float, int | None, float]:
    proxies = _get_gate_proxies()
    resp = requests.get(
        f"https://api.gateio.ws/api/v4/futures/{settle}/contracts/{symbol}",
        timeout=15, proxies=proxies,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("label"):
        raise RuntimeError(f"Gate contract error {data.get('label')}: {data.get('message')}")
    rate = data.get("funding_rate_indicative")
    if rate in (None, ""):
        rate = data.get("funding_rate")
    next_apply = data.get("funding_next_apply")
    next_ms = int(next_apply) * 1000 if next_apply else None
    # funding_interval — в СЕКУНДАХ (см. докстринг модуля), переводим в часы.
    funding_interval_s = data.get("funding_interval")
    interval_hours = (
        float(funding_interval_s) / 3600.0 if funding_interval_s else GATE_DEFAULT_FUNDING_INTERVAL_HOURS
    )
    return float(rate), next_ms, interval_hours


_lighter_markets_cache: dict = {}
_lighter_markets_cache_ts: float = 0.0
LIGHTER_MARKETS_CACHE_TTL_S = 300


def _lighter_symbol_to_market_id(symbol: str) -> int | None:
    global _lighter_markets_cache, _lighter_markets_cache_ts
    now = time.time()
    if not _lighter_markets_cache or now - _lighter_markets_cache_ts > LIGHTER_MARKETS_CACHE_TTL_S:
        _lighter_markets_cache = fetch_lighter_markets()
        _lighter_markets_cache_ts = now
    for market_id, sym in _lighter_markets_cache.items():
        if sym == symbol:
            return market_id
    return None


def _fetch_lighter_predicted_rate(symbol: str) -> tuple[float, int | None, float]:
    market_id = _lighter_symbol_to_market_id(symbol)
    resp = requests.get("https://mainnet.zklighter.elliot.ai/api/v1/funding-rates", timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code", 200) != 200:
        raise RuntimeError(f"Lighter funding-rates error: {data}")
    for item in data.get("funding_rates", []):
        if item.get("exchange") == "lighter" and (
            item.get("market_id") == market_id or item.get("symbol") == symbol
        ):
            return float(item["rate"]) / 8.0, None, LIGHTER_FUNDING_INTERVAL_HOURS
    raise RuntimeError(f"Lighter: ставка по {symbol} не найдена в ответе funding-rates")


def _fetch_kucoin_predicted_rate(symbol: str) -> tuple[float, int | None, float]:
    """
    GET /api/v1/funding-rate/{symbol}/current — публичный (без ключей)
    эндпоинт KuCoin Futures. Поля ответа (value/fundingTime/granularity)
    подтверждены офиц. SDK ccxt (kucoin.py,
    futuresPublicGetFundingRateSymbolCurrent). granularity — интервал в МС
    (не фиксирован на 8ч, как у остальных бирж выше, КуCoin документирует
    право менять его по символу — используется как есть, без округления к
    ближайшему "стандартному" значению).
    """
    resp = requests.get(
        f"https://api-futures.kucoin.com/api/v1/funding-rate/{symbol}/current",
        timeout=15, proxies=_get_kucoin_proxies(),
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != "200000":
        raise RuntimeError(f"KuCoin funding-rate/current error {data.get('code')}: {data.get('msg')}")
    d = data.get("data") or {}
    next_ms = int(d["fundingTime"]) if d.get("fundingTime") else None
    granularity_ms = d.get("granularity")
    interval_hours = float(granularity_ms) / 3_600_000.0 if granularity_ms else KUCOIN_DEFAULT_FUNDING_INTERVAL_HOURS
    return float(d["value"]), next_ms, interval_hours


def _fetch_htx_predicted_rate(symbol: str) -> tuple[float, int | None, float]:
    """
    GET /linear-swap-api/v1/swap_funding_rate — ПУБЛИЧНЫЙ эндпоинт HTX (без
    подписи), не затронутый миграцией на v5 (см. докстринг блока HTX в
    funding_report.py — миграция касалась только приватных интерфейсов).

    funding_rate (не estimated_rate!) — уже зафиксированная ставка на
    БЛИЖАЙШУЮ выплату (funding_time -> next_funding_time), та же семантика
    "ставка за следующую выплату", что и у остальных бирж в этом файле.
    estimated_rate — отдельная, непрерывно обновляемая оценка ТЕКУЩЕГО
    периода (обновляется раз в минуту) — не то, что нужно здесь.
    """
    resp = requests.get(
        f"{HTX_BASE_URL}/linear-swap-api/v1/swap_funding_rate",
        params={"contract_code": symbol}, timeout=15, proxies=_get_htx_proxies(),
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "ok":
        raise RuntimeError(f"HTX swap_funding_rate error: {data}")
    d = data.get("data") or {}
    next_ms = int(d["next_funding_time"]) if d.get("next_funding_time") else None
    return float(d["funding_rate"]), next_ms, HTX_DEFAULT_FUNDING_INTERVAL_HOURS


def _fetch_ourbit_predicted_rate(symbol: str) -> tuple[float, int, float]:
    # Публичный эндпоинт сканера для интервала и времени расчёта также
    # возвращает ставку текущего цикла и не требует API-ключа.
    response = requests.get(
        f"{OURBIT_FUTURES_BASE_URL}/api/v1/contract/funding_rate/{quote(symbol, safe='')}",
        proxies=_get_ourbit_proxies(), timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("success") is False:
        raise ValueError(f"OurBit API: {payload.get('code')}")
    data = payload["data"]
    rate = float(data["fundingRate"])
    interval_hours = float(data["collectCycle"])
    next_ms = int(data["nextSettleTime"])
    if not isfinite(rate) or not isfinite(interval_hours) or interval_hours <= 0 or next_ms <= 0:
        raise ValueError("OurBit вернула некорректные данные о funding")
    return rate, next_ms, interval_hours


from xt_exchange import fetch_predicted_rate as _fetch_xt_predicted_rate


_PREDICTED_RATE_FETCHERS = {
    "xt": _fetch_xt_predicted_rate,
    "aster": _fetch_aster_predicted_rate,
    "bybit": _fetch_bybit_predicted_rate,
    "gate": _fetch_gate_predicted_rate,
    "lighter": _fetch_lighter_predicted_rate,
    "kucoin": _fetch_kucoin_predicted_rate,
    "htx": _fetch_htx_predicted_rate,
    "ourbit": _fetch_ourbit_predicted_rate,
    # "dydx" добавлен НИЖЕ в файле (_fetch_dydx_predicted_rate определена
    # значительно позже, рядом с остальными dYdX-функциями — см. её
    # регистрацию сразу после определения, иначе NameError при импорте).
}


def get_predicted_rate(exchange: str, symbol: str) -> tuple[float, int | None, float]:
    """
    (rate_as_fraction, next_funding_time_ms_or_None, funding_interval_hours).
    Кидает исключение при ошибке.
    """
    fetcher = _PREDICTED_RATE_FETCHERS.get(exchange)
    if fetcher is None:
        raise ValueError(f"Неизвестная биржа: {exchange}")
    return fetcher(symbol)


def annualize(rate: float, interval_hours: float) -> float:
    """
    Ставка "за выплату" -> ставка годовых, в ПРОЦЕНТАХ (не долях).
    Периодичность выплат разная по биржам и символам (1ч/4ч/8ч), поэтому
    сравнивать ставки за выплату между собой напрямую нельзя — см. раздел
    "ГОДОВАЯ СТАВКА" в докстринге модуля.
    """
    if not interval_hours or interval_hours <= 0:
        return float("nan")
    payments_per_year = (24.0 / interval_hours) * 365.0
    return rate * payments_per_year * 100.0


# ── Проверка и отправка алертов ───────────────────────────────────────────────

def _fmt_next_time(next_ms: int | None) -> str:
    if not next_ms:
        return "время неизвестно"
    dt_msk = datetime.fromtimestamp(next_ms / 1000, tz=timezone.utc).astimezone(MSK)
    return dt_msk.strftime("%Y-%m-%d %H:%M МСК")


def _get_funding_positions(secrets: dict) -> tuple[dict, set, dict]:
    """Дополняет позиции для мониторинга funding активными строками OurBit."""
    positions, failed = get_open_positions(secrets)
    if not (os.environ.get("GOOGLE_SHEET_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")):
        return positions, failed, {}

    try:
        ourbit_rows = {f"{coin}_USDT": rows for (exchange, coin), rows in read_active_sheet_pairs().items()
                       if exchange == "ourbit" and coin}
    except Exception as error:
        print(f"[funding/ourbit] Не удалось прочитать активные строки ({type(error).__name__})", flush=True)
        return positions, failed | {"ourbit"}, {}
    if ourbit_rows:
        positions = {**positions, "ourbit": sorted(ourbit_rows)}
    return positions, failed, ourbit_rows


def check_funding_alerts(secrets: dict, state: dict) -> None:
    """
    Один проход проверки: обновляет state на месте, шлёт алерты в Telegram
    при переходе ставки по (exchange, symbol) из неотрицательной в отрицательную.
    """
    token = secrets["telegram_token"]
    chat_ids = secrets["telegram_chat_ids"]

    open_positions, failed_exchanges, _ = _get_funding_positions(secrets)
    seen_keys = set()

    for exchange, symbols in open_positions.items():
        for symbol in symbols:
            key = (exchange, symbol)
            seen_keys.add(key)
            try:
                rate, next_ms, interval_hours = get_predicted_rate(exchange, symbol)
            except Exception as e:
                print(f"[alerts/{exchange}/{symbol}] Ошибка получения прогнозной ставки: {e}")
                continue

            # Побочный эффект: копим историю ФАКТИЧЕСКИ действующего интервала
            # funding по Aster (см. aster_interval_history.py про то, зачем) —
            # этот цикл и так уже раз в ALERT_CHECK_INTERVAL_MINUTES получает
            # актуальный interval_hours для каждого открытого символа, лишних
            # запросов к бирже это не добавляет.
            if exchange == "aster":
                aster_interval_history.record_observation(symbol, interval_hours)

            was_negative = state.get(key, False)
            is_negative = rate < FUNDING_ALERT_THRESHOLD

            if is_negative and not was_negative:
                label = EXCHANGE_LABELS.get(exchange, exchange)
                text = (
                    f"⚠️ Отрицательный прогнозный фандинг по открытой позиции\n"
                    f"{label} {symbol}: {rate * 100:+.4f}% на следующую выплату "
                    f"({_fmt_next_time(next_ms)})\n"
                    f"По вашей схеме (шорт на фьючерсах) эту выплату вы заплатите, а не получите."
                )
                send_telegram_broadcast(token, chat_ids, text)
                print(f"[alerts] Отправлен алерт: {exchange} {symbol} {rate:+.6f}")

            state[key] = is_negative

    # Позиции, которые за это время закрылись, больше не отслеживаем —
    # иначе при повторном открытии той же пары состояние "уже алертили"
    # может ложно сохраниться из прошлого раза. НО: для бирж, чей запрос
    # списка позиций в этом проходе завершился ошибкой (failed_exchanges),
    # их символы просто отсутствуют в seen_keys — не потому что реально
    # закрылись, а потому что мы не знаем их текущее состояние (см.
    # докстринг get_open_positions про историю этого бага) — не удаляем их
    # state, иначе временный сбой сбрасывает edge-trigger память и может
    # породить лишний повторный алерт по уже известной отрицательной ставке.
    for key in list(state.keys()):
        if key not in seen_keys and key[0] not in failed_exchanges:
            del state[key]


def alert_loop(secrets: dict | None = None) -> None:
    """Бесконечный цикл проверки раз в ALERT_CHECK_INTERVAL_MINUTES минут."""
    if secrets is None:
        secrets = load_secrets()
    state: dict = {}
    interval_s = max(60.0, ALERT_CHECK_INTERVAL_MINUTES * 60)
    print(f"[alerts] Запущен цикл проверки фандинга каждые {ALERT_CHECK_INTERVAL_MINUTES:.0f} мин.", flush=True)

    while True:
        try:
            check_funding_alerts(secrets, state)
        except Exception as e:
            print(f"[alerts] Ошибка цикла проверки: {e}", flush=True)
        time.sleep(interval_s)


# ── Отчёт по запросу: прогнозная ставка для команды /rates в Telegram ────────

def _lighter_margin_base(secrets: dict) -> float:
    """
    Поддерживаемая маржа счёта Lighter — тот же смысл (весь реальный
    капитал счёта, НЕ считая floating PnL), что и у Gate, см.
    margin_alerts.py. Берётся из официального WebSocket-канала
    user_stats/{account_index}, который отдаёт агрегированное collateral
    для расчёта margin usage, включая isolated margin.
    """
    stats = _cached_raw_positions("lighter:user_stats", lambda: _lighter_user_stats_raw(
        secrets["lighter_account_index"], secrets["lighter_auth_token"],
    ))
    return float(stats.get("collateral", 0) or 0)


def _lighter_margin_pnl_positions(secrets: dict) -> list:
    """
    Для Lighter — entry/mark как и в liquidation_alerts.
    _lighter_liquidation_positions, но ДОПОЛНИТЕЛЬНО unrealized_pnl — как
    и Gate, Lighter отдаёт долларовый PnL позиции ПРЯМО в ответе (поле
    unrealized_pnl, тот же самый, что уже используется в balances.
    fetch_lighter_balance), не нужно вычислять через qty*price_diff, как
    для Gate.
    """
    markets = fetch_lighter_markets()
    mark_prices = fetch_lighter_mark_prices()
    positions = _cached_raw_positions("lighter", lambda: _lighter_positions_raw(
        secrets["lighter_account_index"], secrets["lighter_auth_token"],
    ))
    out = []
    for pos in positions:
        size = float(pos.get("position", pos.get("size", pos.get("position_size", 0))) or 0)
        if size == 0:
            continue
        sign = pos.get("sign")
        is_short = (int(sign) < 0) if sign is not None else (size < 0)
        if not is_short:
            continue  # у бота только шорты (см. CLAUDE.md)
        entry = None
        for key in ("avg_entry_price", "entry_price", "avgEntryPrice", "entryPrice"):
            if pos.get(key) not in (None, ""):
                entry = float(pos[key])
                break
        if entry is None:
            continue
        market_id = pos.get("market_id", pos.get("market_index"))
        symbol = markets.get(market_id, f"MARKET_{market_id}")
        mark = mark_prices.get(symbol)
        if mark is None:
            continue
        out.append({
            "symbol": symbol, "entry_price": entry, "mark_price": mark,
            "pnl_dollar": float(pos.get("unrealized_pnl", 0) or 0),
        })
    return out


def _gate_margin_base(secrets: dict, settle: str = "usdt") -> float:
    """
    Поддерживаемая маржа фьючерсного счёта Gate — та же формула, что и в
    margin_alerts.py (см. её докстринг): margin_base = total (уже сам
    сумма position_margin+order_margin+available, не зависит от
    unrealised_pnl) — ПОДТВЕРЖДЕНО по офиц. докам Gate API v4. Отдельный
    сырой фетчер _gate_futures_account_raw переиспользуется через импорт.
    """
    data = _gate_futures_account_raw(secrets["gate_api_key"], secrets["gate_api_secret"], settle)
    return float(data.get("total", 0) or 0)


def _gate_margin_pnl_positions(secrets: dict, settle: str = "usdt") -> list:
    """
    Для Gate — entry/mark как и в _gate_liquidation_positions, но
    ДОПОЛНИТЕЛЬНО unrealised_pnl — Gate, в отличие от Gate, отдаёт
    долларовый PnL позиции ПРЯМО в ответе positions (поле unrealised_pnl,
    подтверждено офиц. докам), поэтому не нужно домножать qty на разницу
    цен самостоятельно — проще и надёжнее, чем для Gate.
    """
    items = _cached_raw_positions(f"gate:{settle}", lambda: _gate_positions_raw(
        secrets["gate_api_key"], secrets["gate_api_secret"], settle,
    ))
    out = []
    for p in items:
        size = float(p.get("size", 0) or 0)
        if size >= 0:
            continue  # у бота только шорты (см. CLAUDE.md)
        entry, mark = p.get("entry_price"), p.get("mark_price")
        if not entry or not mark:
            continue
        out.append({
            "symbol": p["contract"],
            "entry_price": float(entry),
            "mark_price": float(mark),
            "pnl_dollar": float(p.get("unrealised_pnl", 0) or 0),
        })
    return out


# dYdX заряжает funding КАЖДЫЙ ЧАС, в начале часа ("funding-tick epoch",
# ПОДТВЕРЖДЕНО офиц. docs.dydx.xyz/concepts/trading/funding: "We charge
# funding rates every hour on our platform... calculated at the end of
# each hour"). Интервал зафиксирован протоколом на 1ч для всех рынков без
# исключений — тот же случай, что уже есть у Lighter (см.
# LIGHTER_FUNDING_INTERVAL_HOURS выше), не запрашивается через API.
DYDX_FUNDING_INTERVAL_HOURS = 1.0


def _dydx_next_funding_time_ms(now_ms: int) -> int:
    """Следующая целая граница часа по UTC — момент, когда применится
    nextFundingRate (см. докстринг DYDX_FUNDING_INTERVAL_HOURS выше)."""
    dt = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    next_hour = dt.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return int(next_hour.timestamp() * 1000)


def _fetch_dydx_predicted_rate(symbol: str) -> tuple[float, int | None, float]:
    """
    nextFundingRate рынка — ставка, которая применится на СЛЕДУЮЩЕЙ
    (а не уже прошедшей) часовой выплате (ПОДТВЕРЖДЕНО живым запросом к
    Indexer: для ETH-USD на момент проверки nextFundingRate=
    "0.0000185952380952381" — значение того же порядка, что и ожидаемая
    часовая, а не 8-часовая, ставка). Уже доля за ОДНУ выплату (1ч), как и
    у остальных бирж этого модуля — доп. пересчёта не требуется.
    """
    info = _dydx_market_info(symbol)
    if info.get("nextFundingRate") in (None, ""):
        raise RuntimeError(f"dYdX perpetualMarkets: нет nextFundingRate для {symbol}: {info}")
    now_ms = int(time.time() * 1000)
    return float(info["nextFundingRate"]), _dydx_next_funding_time_ms(now_ms), DYDX_FUNDING_INTERVAL_HOURS


_PREDICTED_RATE_FETCHERS["dydx"] = _fetch_dydx_predicted_rate


def _dydx_margin_base(secrets: dict) -> float:
    """
    margin_base = equity (саб-аккаунт dYdX) — та же формула и то же
    отличие от Gate/Lighter (equity УЖЕ включает floating PnL), что
    описано в margin_alerts.py и README, раздел «dYdX v4».
    """
    subaccount = _cached_raw_positions("dydx", lambda: _dydx_subaccount_raw(
        secrets["dydx_address"], secrets["dydx_subaccount_number"],
    ))
    return float(subaccount.get("equity", 0) or 0)


def _dydx_margin_pnl_positions(secrets: dict) -> list:
    """
    Для dYdX — entry прямо в ответе позиции, unrealizedPnl тоже (как у
    Gate/Lighter — доллаpовый PnL не нужно вычислять самостоятельно).
    mark — отдельный запрос _dydx_mark_price (oraclePrice рынка, в ответе
    позиции его нет).
    """
    subaccount = _cached_raw_positions("dydx", lambda: _dydx_subaccount_raw(
        secrets["dydx_address"], secrets["dydx_subaccount_number"],
    ))
    out = []
    for market, pos in subaccount.get("openPerpetualPositions", {}).items():
        if pos.get("side") != "SHORT" or not pos.get("entryPrice"):
            continue
        try:
            mark = _dydx_mark_price(market)
        except Exception as e:
            print(f"[rates/dydx] Не удалось получить текущую цену {market}: {e}")
            continue
        out.append({
            "symbol": market,
            "entry_price": float(pos["entryPrice"]),
            "mark_price": mark,
            "pnl_dollar": float(pos.get("unrealizedPnl", 0) or 0),
        })
    return out


def _htx_margin_base(secrets: dict) -> float:
    """
    Та же формула, что и в margin_alerts._htx_margin_snapshot: margin_base
    = equity - profit_unreal на каждую валюту счёта (equity у HTX уже
    включает floating PnL, готового "статического" поля нет — см.
    докстринг margin_alerts.py/README про миграцию на v5). Суммируется по
    всем валютам (на практике почти всегда только USDT).
    """
    account = _cached_raw_positions("htx:account", lambda: _htx_cross_account_raw(
        secrets["htx_api_key"], secrets["htx_api_secret"],
    ))
    return sum(
        float(d.get("equity", 0) or 0) - float(d.get("profit_unreal", 0) or 0)
        for d in account.get("details", [])
    )


def _htx_margin_pnl_positions(secrets: dict) -> list:
    """
    entry/liq/mark — тот же сырой ответ позиций, что и в
    liquidation_alerts._htx_liquidation_positions (та же кэшированная
    "htx" через _cached_raw_positions, доп. запроса нет), profit_unreal —
    готовый долларовый PnL позиции прямо в том же ответе (как у Gate/
    Lighter/dYdX — не нужно домножать на contract_size, как у Gate).
    """
    items = _cached_raw_positions("htx", lambda: _htx_positions_raw(
        secrets["htx_api_key"], secrets["htx_api_secret"],
    ))
    out = []
    for p in items:
        if p.get("direction") != "sell" or float(p.get("volume", 0) or 0) <= 0:
            continue
        entry, mark = p.get("open_avg_price"), p.get("mark_price")
        if not entry or not mark:
            continue
        out.append({
            "symbol": p["contract_code"],
            "entry_price": float(entry),
            "mark_price": float(mark),
            "pnl_dollar": float(p.get("profit_unreal", 0) or 0),
        })
    return out


def _aster_margin_base(secrets: dict) -> float:
    """
    Поддерживаемая маржа фьючерсного счёта Aster — GET /fapi/v3/balance,
    поле "balance" (кошелёк), которое, в отличие от equity у HTX/dYdX, УЖЕ
    НЕ включает floating PnL (см. docstring balances.fetch_aster_balance —
    там PnL явно ДОБАВЛЯЕТСЯ отдельным запросом поверх "balance", именно
    потому что без него баланс не совпадал с реальным при открытых
    позициях). Поэтому, в отличие от HTX (margin_base = equity -
    profit_unreal), здесь ничего вычитать не нужно — тот же смысл
    margin_base, что у Gate/Lighter (весь реальный капитал счёта, без
    учёта нереализованного PnL), просто у Aster это уже готовое поле.
    Суммируется по всем валютам счёта (на практике почти всегда только
    USDT) — переиспользуется тот же сырой фетчер (_aster_signed_get), что
    и в balances.py, через импорт, не копируется.
    """
    wallet = _cached_raw_positions("aster:balance", lambda: _aster_signed_get(
        "/fapi/v3/balance", secrets["user"], secrets["signer"], secrets["signer_private_key"],
    ))
    return sum(float(a.get("balance", 0) or 0) for a in wallet if a.get("asset") == "USDT")


def _aster_margin_pnl_positions(secrets: dict) -> list:
    """
    entry/mark — тот же сырой ответ позиций, что и в
    liquidation_alerts._aster_liquidation_positions (та же кэшированная
    "aster" через _cached_raw_positions, доп. запроса нет), unRealizedProfit
    — готовый долларовый PnL позиции прямо в том же ответе (как у Gate/
    Lighter/dYdX/HTX — не нужно домножать на contract_size, как у Gate;
    поле подтверждено в balances.fetch_aster_balance на том же эндпоинте).
    """
    items = _cached_raw_positions("aster", lambda: _aster_positions_raw(
        secrets["user"], secrets["signer"], secrets["signer_private_key"],
    ))
    out = []
    for p in items:
        amt = float(p.get("positionAmt", 0) or 0)
        if amt >= 0:
            continue
        entry, mark = p.get("entryPrice"), p.get("markPrice")
        if not entry or not mark:
            continue
        out.append({
            "symbol": p["symbol"],
            "entry_price": float(entry),
            "mark_price": float(mark),
            "pnl_dollar": float(p.get("unRealizedProfit", 0) or 0),
        })
    return out


# Цена входа/текущая/ЛИКВИДАЦИИ для всех семи бирж — те же position-
# фетчеры, что уже написаны и проверены для liquidation_alerts.py
# (переиспользуются через импорт, не копируются заново). Нужны даже для
# Gate/Lighter/dYdX (которые дальше используют _MARGIN_PNL_FETCHERS
# для PnL/% от маржи) — оттуда liq_price не приходит, а цену ликвидации в
# скобках теперь показываем для всех (явная просьба пользователя — вместо
# цены входа). Для dYdX liq_price не поле ответа API, а вычисляется по
# официальной формуле (см. liquidation_alerts._dydx_liquidation_positions).
_PRICE_FETCHERS = {
    "bybit": _bybit_liquidation_positions,
    "aster": _aster_liquidation_positions,
    "gate": _gate_liquidation_positions,
    "kucoin": _kucoin_liquidation_positions,
    "lighter": _lighter_liquidation_positions,
    "dydx": _dydx_liquidation_positions,
    "htx": _htx_liquidation_positions,
    "xt": _xt_liquidation_positions,
}

# Биржи, для которых /rates показывает % от поддерживаемой МАРЖИ СЧЁТА
# вместо % от цены входа (отдельные fetcher-функции для каждой биржи). Каждая запись —
# (pnl_positions_fetcher, margin_base_fetcher); структура рассчитана на
# дальнейшее расширение на другие биржи без переделки build_predicted_
# rates_report.
def _xt_margin_base(secrets: dict) -> float:
    from xt_exchange import credentials_from_secrets, usdt_wallet_margin

    return usdt_wallet_margin(credentials_from_secrets(secrets))


def _xt_margin_pnl_positions(secrets: dict) -> list:
    from funding_report import xt_open_shorts
    from xt_exchange import fetch_contract_sizes, position_pnl

    positions = xt_open_shorts(secrets)
    sizes = fetch_contract_sizes() if positions else {}
    result = []
    for position in positions:
        symbol = position["symbol"]
        size = sizes.get(symbol.lower())
        if size is None:
            continue
        result.append({
            "symbol": symbol.upper(),
            "entry_price": float(position["entryPrice"]),
            "mark_price": float(position["markPrice"]),
            "pnl_dollar": position_pnl(position, size),
        })
    return result


_MARGIN_PNL_FETCHERS = {
    "xt": (_xt_margin_pnl_positions, _xt_margin_base),
    "gate": (_gate_margin_pnl_positions, _gate_margin_base),
    "lighter": (_lighter_margin_pnl_positions, _lighter_margin_base),
    "dydx": (_dydx_margin_pnl_positions, _dydx_margin_base),
    "htx": (_htx_margin_pnl_positions, _htx_margin_base),
    "aster": (_aster_margin_pnl_positions, _aster_margin_base),
}


def _fetch_ourbit_mark_prices(symbols) -> dict:
    response = requests.get(
        f"{OURBIT_FUTURES_BASE_URL}/api/v1/contract/ticker",
        proxies=_get_ourbit_proxies(), timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("success") is False:
        raise ValueError(f"OurBit API: {payload.get('code')}")
    tickers = payload["data"]
    if isinstance(tickers, dict):
        tickers = [tickers]
    prices = {}
    for ticker in tickers:
        symbol = ticker.get("symbol")
        if symbol not in symbols:
            continue
        try:
            price = float(ticker["fairPrice"])
        except (KeyError, TypeError, ValueError):
            continue
        if isfinite(price) and price > 0:
            prices[symbol] = price
    return prices


def _format_ourbit_pnl(rows, mark) -> str:
    if mark is None:
        return "\n   ⚠️ P&L шорта: текущая расчётная цена недоступна."
    lines = []
    for number, _, qty_cell, entry_cell, margin_cell in rows:
        label = f"P&L шорта (строка {number})" if len(rows) > 1 else "P&L шорта"
        try:
            qty, entry = float(qty_cell), float(entry_cell)
            if not all(isfinite(value) and value > 0 for value in (qty, entry)):
                raise ValueError
        except (TypeError, ValueError):
            lines.append(f"⚠️ {label}: нужны объём в W и цена входа в Y. Текущая цена: {mark:g}.")
            continue
        pnl = (entry - mark) * qty
        marker = "🟢" if pnl > 0 else "🔴" if pnl < 0 else "⚪"
        try:
            margin = float(margin_cell)
            if not isfinite(margin) or margin <= 0:
                raise ValueError
            margin_note = f" ({pnl / margin * 100:+.1f}% от маржи)"
            # Ориентир исчерпания маржи без требований биржи к поддерживающей марже.
            liquidation_price = entry + margin / qty
            liquidation_note = f" (ликвидация ≈ {liquidation_price:g})"
        except (TypeError, ValueError):
            margin_note = " (для процента нужна положительная маржа в I)"
            liquidation_note = " (ориентир ликвидации недоступен)"
        lines.append(
            f"{marker} {label}: {pnl:+.2f} USDT{margin_note} "
            f"— цена: {mark:g}{liquidation_note}"
        )
    return "".join(f"\n   {line}" for line in lines)


def build_predicted_rates_report(secrets: dict) -> str:
    """
    В отличие от build_open_positions_report в funding_report.py (это уже
    НАЧИСЛЕННЫЙ funding с момента открытия позиции), здесь — чего ждать на
    СЛЕДУЮЩУЮ выплату. Переиспользует get_open_positions()/get_predicted_rate()
    — те же функции, что и check_funding_alerts(), поэтому если логика
    получения прогнозной ставки когда-нибудь изменится (например, уточнится
    источник для Lighter, см. докстринг модуля), эта команда останется
    согласована с алертами автоматически, а не разъедется как отдельная
    копия того же самого.

    Дополнительно к ставке — ТЕКУЩАЯ (mark/fair) цена актива и PnL, знак —
    от лица P&L шорта, а не голого движения цены (согласовано с
    пользователем явно): цена ВЫШЕ входа — минус и 🔴 (убыток по шорту),
    цена НИЖЕ входа — плюс и 🟢. В скобках рядом с ценой — ЦЕНА ЛИКВИДАЦИИ
    (явная просьба пользователя заменить ею цену входа, которая показывалась
    там раньше), для всех семи подключённых бирж, через те же position-фетчеры, что
    проверены для liquidation_alerts.py (_PRICE_FETCHERS ниже — нужны даже
    для Gate/Lighter, у которых margin-pnl-фетчеры возвращают PnL, но
    не цену ликвидации).

    Для Gate, Lighter, dYdX, HTX и Aster (явная просьба пользователя
    — отдельные реализации для каждой поддерживаемой биржи) это НЕ %
    от цены входа, а % от ПОДДЕРЖИВАЕМОЙ МАРЖИ счёта — см.
    _MARGIN_PNL_FETCHERS ниже: при плече небольшое движение цены может
    быть значительным процентом от маржи, и голый "% от цены" этого не
    отражает. Для Bybit/KuCoin — по-прежнему % от цены входа, через те же
    position-фетчеры, что уже написаны и проверены для liquidation_alerts.py
    (см. _PRICE_FETCHERS ниже) — переиспользуются через импорт, не
    копируются заново.
    """
    lines = ["🔮 Прогнозная ставка funding по открытым позициям (на следующую выплату)"]
    open_positions, failed_exchanges, ourbit_rows = _get_funding_positions(secrets)

    if failed_exchanges:
        labels = ", ".join(EXCHANGE_LABELS.get(ex, ex) for ex in sorted(failed_exchanges))
        lines.append(f"⚠️ Не удалось получить список открытых позиций: {labels} — по ним данных в отчёте нет (это не значит, что там нет позиций).")

    if not any(open_positions.values()):
        lines.append("")
        lines.append("Сейчас нет ни одной открытой позиции ни на одной подключённой бирже (либо не удалось получить данные — см. предупреждение выше).")
        return "\n".join(lines)

    ourbit_marks = {}
    if ourbit_rows:
        try:
            ourbit_marks = _fetch_ourbit_mark_prices(ourbit_rows)
        except Exception as error:
            print(f"[rates/ourbit] Не удалось получить расчётные цены ({type(error).__name__})", flush=True)

    any_rate = False
    for exchange, symbols in open_positions.items():
        if not symbols:
            continue
        label = EXCHANGE_LABELS.get(exchange, exchange)
        lines.append("")
        lines.append(f"── {label} ──")

        # Цена входа/текущая — одним запросом на всю биржу (не по одному на
        # символ), тот же список позиций, что уже пришлось бы получать
        # отдельно; ошибка здесь не должна ронять сами ставки ниже — просто
        # строки останутся без цены. Для Gate/Lighter — отдельная ветка:
        # вместо % от цены показываем % от маржи счёта (явная просьба
        # пользователя, см. _MARGIN_PNL_FETCHERS).
        prices_by_symbol = {}
        margin_base = None
        liq_by_symbol = {}
        if exchange in _MARGIN_PNL_FETCHERS:
            pnl_fetcher, margin_base_fetcher = _MARGIN_PNL_FETCHERS[exchange]
            try:
                margin_base = margin_base_fetcher(secrets)
            except Exception as e:
                print(f"[rates/{exchange}] Не удалось получить маржу счёта: {e}")
            try:
                prices_by_symbol = {p["symbol"]: p for p in pnl_fetcher(secrets)}
            except Exception as e:
                print(f"[rates/{exchange}] Не удалось получить цены входа/текущую: {e}")
            # Цены ликвидации в ответе margin-pnl-фетчеров нет (см. их
            # докстринги) — отдельный запрос через тот же _PRICE_FETCHERS,
            # что и для остальных бирж (явная просьба пользователя — цена
            # ликвидации в скобках вместо цены входа, для всех семи подключённых бирж).
            liq_fetcher = _PRICE_FETCHERS.get(exchange)
            if liq_fetcher:
                try:
                    liq_by_symbol = {p["symbol"]: p.get("liq_price") for p in liq_fetcher(secrets)}
                except Exception as e:
                    print(f"[rates/{exchange}] Не удалось получить цену ликвидации: {e}")
        else:
            price_fetcher = _PRICE_FETCHERS.get(exchange)
            if price_fetcher:
                try:
                    prices_by_symbol = {
                        p["symbol"]: p for p in price_fetcher(secrets)
                    }
                except Exception as e:
                    print(f"[rates/{exchange}] Не удалось получить цены входа/текущую: {e}")

        rows = []    # (rate, symbol, next_ms, interval_hours) — успешно полученные ставки
        errors = []  # (symbol, текст_ошибки)
        for symbol in symbols:
            try:
                rate, next_ms, interval_hours = get_predicted_rate(exchange, symbol)
                rows.append((rate, symbol, next_ms, interval_hours))
                any_rate = True
            except Exception as e:
                errors.append((symbol, str(e)))

        # Сначала самые отрицательные (то, что заплатите) — так самое
        # срочное сразу видно вверху секции, а не теряется среди строк.
        # Показываем ОБА значения — ставку за конкретную выплату (сколько
        # спишут/начислят в ближайший раз) и приведённую к году (APR), т.к.
        # периодичность выплат разная по биржам/символам (1ч/4ч/8ч) и сами
        # ставки "за выплату" между собой напрямую не сравнить — см.
        # annualize() и докстринг модуля.
        def _price_part_for(symbol: str) -> str:
            """
            Строка "\\n   emoji PnL/Цена: ..." для символа, или "" если
            данных нет — общая для успешных ставок (rows) и символов без
            ставки (errors, например dYdX, см. ниже): отсутствие
            прогнозной ставки funding не должно скрывать уже полученные
            PnL/% от маржи — это отдельные, независимые друг от друга
            данные.
            """
            if exchange == "ourbit":
                return _format_ourbit_pnl(ourbit_rows[symbol], ourbit_marks.get(symbol))
            info = prices_by_symbol.get(symbol)
            if not info or not info.get("entry_price"):
                return ""
            entry, mark = info["entry_price"], info["mark_price"]
            pnl_dollar = info.get("pnl_dollar")
            if exchange == "xt" and pnl_dollar is not None and not (
                margin_base is not None and isfinite(margin_base) and margin_base > 0
            ):
                emoji = "🟢" if pnl_dollar >= 0 else "🔴"
                liq = liq_by_symbol.get(symbol)
                liq_part = f" (ликвидация {liq:g})" if liq is not None else ""
                return f"\n   {emoji} PnL: {pnl_dollar:+.2f} USDT (маржа недоступна) — цена: {mark:g}{liq_part}"

            if exchange in _MARGIN_PNL_FETCHERS and pnl_dollar is not None and margin_base:
                # % от поддерживаемой маржи счёта, а не от цены входа —
                # явная просьба пользователя: при плече небольшое
                # движение цены — это куда больший % от маржи, и голый
                # "% от цены" этого не показывает. Знак уже учтён в
                # pnl_dollar (см. _gate_margin_pnl_positions/
                # _gate_margin_pnl_positions/_dydx_margin_pnl_positions).
                margin_pct = pnl_dollar / margin_base * 100
                price_emoji = "🟢" if margin_pct >= 0 else "🔴"
                # Цена ликвидации в скобках вместо цены входа — явная
                # просьба пользователя; пусто, если для символа не
                # нашлось валидной цены ликвидации (см. докстринги
                # liquidation_alerts._*_liquidation_positions про когда
                # так бывает, например кросс-маржа, или README про dYdX,
                # где её нет вообще ни для одного символа).
                liq = liq_by_symbol.get(symbol)
                liq_part = f" (ликвидация {liq:g})" if liq is not None else ""
                return (
                    f"\n   {price_emoji} PnL: {pnl_dollar:+.2f} ({margin_pct:+.1f}% от маржи) "
                    f"— цена: {mark:g}{liq_part}"
                )
            # У бота везде только ШОРТЫ (см. CLAUDE.md) — рост цены от
            # входа это убыток по позиции, а не прибыль, поэтому знак
            # зеркалим относительно голого "цена выросла/упала": цена
            # ВЫШЕ входа -> процент со знаком МИНУС и 🔴 (минус для
            # шорта), цена НИЖЕ входа -> ПЛЮС и 🟢. Согласовано с
            # пользователем явно. Также fallback для Gate/Lighter/
            # dYdX, если не удалось получить маржу счёта (см. выше) —
            # лучше показать % от цены, чем вообще ничего. Сам процент
            # по-прежнему считается от цены входа (не менялось), но цена
            # входа В СКОБКАХ заменена на цену ликвидации (явная просьба
            # пользователя) — liq_price уже есть в info из
            # _PRICE_FETCHERS, доп. запрос не нужен.
            pnl_pct = (entry - mark) / entry * 100
            price_emoji = "🟢" if pnl_pct >= 0 else "🔴"
            liq = info.get("liq_price")
            liq_part = f", ликвидация {liq:g}" if liq is not None else ""
            return f"\n   {price_emoji} Цена: {mark:g} ({pnl_pct:+.1f}% от входа{liq_part})"

        # Сначала самые отрицательные (то, что заплатите) — так самое
        # срочное сразу видно вверху секции, а не теряется среди строк.
        # Показываем ОБА значения — ставку за конкретную выплату (сколько
        # спишут/начислят в ближайший раз) и приведённую к году (APR), т.к.
        # периодичность выплат разная по биржам/символам (1ч/4ч/8ч) и сами
        # ставки "за выплату" между собой напрямую не сравнить — см.
        # annualize() и докстринг модуля.
        for rate, symbol, next_ms, interval_hours in sorted(rows, key=lambda x: x[0]):
            emoji = "🟢" if rate >= 0 else "🔴"
            apr = annualize(rate, interval_hours)
            lines.append(
                f"{emoji} {symbol}: {rate * 100:+.4f}% за выплату "
                f"(годовых {apr:+.1f}%) — {_fmt_next_time(next_ms)}, "
                f"funding раз в {interval_hours:g}ч{_price_part_for(symbol)}"
            )

        for symbol, err in errors:
            # Отсутствие прогнозной ставки (например, dYdX — Indexer её не
            # отдаёт, см. README) не означает отсутствие PnL/% от маржи —
            # показываем их здесь же, если есть, а не прячем просто потому,
            # что ставки нет.
            lines.append(f"⚠️ {symbol}: не удалось получить ставку ({err}){_price_part_for(symbol)}")

    if not any_rate:
        lines.append("")
        lines.append("Не удалось получить прогнозную ставку ни по одной позиции.")

    return "\n".join(lines)


if __name__ == "__main__":
    alert_loop()
