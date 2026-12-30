#!/usr/bin/env python3
"""
Алерт о закрытии открытой фьючерсной позиции — независимо от причины
(вручную, по стоп-лоссу, по тейк-профиту, по ликвидации) шлётся всегда;
дополнительно, где это можно определить надёжно, уточняется сама причина
(SL/TP). В отличие от funding_alerts.py — тот про ставку funding, этот про
сам факт закрытия позиции. Дополнительно, при каждом обнаруженном закрытии,
в Google Sheet (см. sheets_sync.record_position_close) записывается:
  - столбец F — дата закрытия, тот же "снимок времени" из ячейки F6, что
    пользователь копирует туда вручную при закрытии сделки;
  - столбец AE — СРЕДНЕВЗВЕШЕННАЯ (VWAP) цена закрытия ФЬЮЧЕРСА по всем
    исполнениям в окне CLOSE_PRICE_LOOKBACK_MINUTES, а не последнее из них
    — пользователь подтвердил, что иногда закрывает позицию ЧАСТЯМИ, растя-
    нутыми по времени (все 7 подключённых бирж поддерживаются, см. _CLOSE_PRICE_FETCHERS,
    включая Lighter — _lighter_close_price);
  - столбец AD — СРЕДНЕВЗВЕШЕННАЯ цена закрытия на СПОТЕ, все продажи того
    же актива в том же окне по всем подключённым спот-биржам сразу
    (симметрично поиску покупки при открытии позиции, см. entry_price.
    _search_spot_exit).
Каждая из трёх записей — независимая попытка: отсутствие цены на одной
бирже (не нашлась продажа/не удалось определить цену закрытия фьючерса) не
блокирует запись остальных двух.

КАК РАБОТАЕТ: каждые SLTP_CHECK_INTERVAL_MINUTES минут (по умолчанию 2 —
заметно чаще, чем funding-алерты, т.к. тут речь о реальном закрытии
позиции, а не о ставке, которая просто накапливается) сверяем список сейчас
открытых позиций (funding_alerts.get_open_positions — та же функция, что
уже используется для остальных алертов и для команды /positions) с тем,
что было на предыдущей итерации. Если символ на бирже был открыт, а теперь
пропал — позиция закрылась, и это САМО ПО СЕБЕ уже повод для алерта на
любой из семи подключённых бирж (сравнение списков открытых позиций работает одинаково
надёжно везде — тут не нужно лезть в историю ордеров конкретной биржи).

ВАЖНО: биржа, у которой запрос списка позиций в конкретном проходе
завершился ошибкой (временный сбой сети/прокси/API), НЕ участвует в
сравнении в этом проходе — это не то же самое, что "открытых позиций на
ней нет" (см. get_open_positions в funding_alerts.py и докстринг
check_closed_positions ниже). Раньше эти два случая не различались, из-за
чего единичный сетевой сбой на одной бирже выглядел как одновременное
закрытие ВСЕХ открытых на ней позиций — ложный алерт в Telegram и ложная
запись даты закрытия в Google Sheet для всё ещё открытой связки (реальный
реальный случай с некорректным ответом API).

УТОЧНЕНИЕ ПРИЧИНЫ (SL/TP) — не одинаковое для всех бирж, и это осознанно:
  - Bybit — надёжно: GET /v5/execution/list отдаёт поле stopOrderType прямо
    в каждом исполнении ("StopLoss"/"TakeProfit"/"PartialStopLoss"/
    "PartialTakeProfit") — прямой, официально задокументированный сигнал,
    ничего вычислять/угадывать не нужно.
  - Aster — надёжно: GET /fapi/v3/allOrders (Binance-совместимый API)
    отдаёт origType ("STOP_MARKET"/"STOP"/"TAKE_PROFIT_MARKET"/
    "TAKE_PROFIT") для исполненного ордера — тоже прямой сигнал.
  - dYdX — надёжно: GET /v4/orders?status=FILLED отдаёт поле type
    ("STOP_MARKET"/"STOP_LIMIT"/"TAKE_PROFIT"/"TAKE_PROFIT_MARKET",
    ПОДТВЕРЖДЕНО офиц. docs.dydx.xyz/types/order_type) — тоже прямой
    сигнал, цена закрытия (AE) при этом отдельно берётся из /v4/fills
    (там есть явное поле side — надёжнее, чем цена условного ордера).
  - HTX — надёжно: GET /v5/algo/order/history отдаёт state="effective"
    (условный ордер реально сработал) и actual_price (фактическая цена
    срабатывания) прямо в ответе — тоже прямой сигнал, не угадывание.
    Параметр "type" у этого эндпоинта ОБЯЗАТЕЛЬНЫЙ (нет значения "все
    типы сразу"), поэтому запрашивается отдельно type="sl" и type="tp"
    (см. _htx_close_reason). Цена закрытия (AE) — отдельно, через
    GET /v5/trade/order/details (явное поле side, тот же принцип, что у
    Bybit/Aster/dYdX). Офиц. страница документации algo/order/history
    указывает "Signature verification: No", что похоже на ту же
    неточность документации HTX, что уже встречалась (mark_price в
    /v5/trade/position/opens, см. README) — запрос всё равно
    подписывается по общей v5-схеме.
  - Gate, Lighter — причина НЕ уточняется в этой версии (см. историю
    решения ниже), но сам факт закрытия по-прежнему алертится — просто без
    пометки SL/TP:
      * Gate — есть price_triggered_orders со статусом finished, но внутри
        одной finished-записи нет прямого поля "это был TP" / "это был SL"
        — различить можно только косвенно (сравнением цены закрытия с ценой
        входа), а входа у уже закрытой позиции мы не знаем без отдельного
        кэширования на каждой итерации, чего в этой версии нет.
      * Lighter — история СДЕЛОК аккаунта теперь есть (GET /api/v1/trades,
        см. _lighter_close_price ниже — используется для AE), но в ней нет
        поля типа ордера (ORDER_TYPE_STOP_LOSS/ORDER_TYPE_TAKE_PROFIT, такое
        значение есть в SDK только при СОЗДАНИИ ордера, не в исполненной
        сделке) — саму причину (SL/TP) отсюда всё равно не определить.
    Если реально словите SL/TP на одной из этих трёх бирж и захотите видеть
    пометку и там — пришлите, что произошло (биржа/символ/время/цена
    закрытия), тогда можно будет прицельно доработать именно уточнение
    причины, не трогая сам факт алерта — он уже работает для всех подключённых бирж.
"""

import math
import os
import time
import urllib.parse
from datetime import datetime, timezone

import requests

from funding_report import (
    _get_proxies, _bybit_sign, _aster_sign, _gate_sign,
    _get_gate_proxies, _get_dydx_proxies, DYDX_INDEXER_BASE_URL,
    LIGHTER_BASE_URL, fetch_lighter_markets, _cached_raw_positions, _lighter_positions_raw,
    _htx_signed_get, fetch_aster_open_symbols,
    load_secrets, send_telegram_broadcast,
)
from funding_alerts import get_open_positions, EXCHANGE_LABELS
from entry_price import _base_asset, _search_spot_exit
from sheets_sync import record_position_close, recover_aster_close_prices

SLTP_CHECK_INTERVAL_MINUTES = float(os.environ.get("SLTP_CHECK_INTERVAL_MINUTES", "2"))

# Насколько глубоко ищем историю ордеров назад от текущего момента при
# обнаружении закрытия — с запасом относительно интервала проверки: позиция
# могла закрыться сразу ПОСЛЕ предыдущей проверки, а не прямо перед текущей.
# Используется для уточнения причины (SL/TP) — там нужен только ПОСЛЕДНИЙ
# исполненный ордер, окно не обязано быть широким.
SLTP_LOOKBACK_MINUTES = max(15.0, SLTP_CHECK_INTERVAL_MINUTES * 3)

# Отдельное, более широкое окно — специально для цены закрытия (AD/AE, см.
# _CLOSE_PRICE_FETCHERS и _search_spot_exit ниже): пользователь подтвердил,
# что иногда закрывает позицию ЧАСТЯМИ, растянутыми по времени — цена
# закрытия должна быть средневзвешенной (VWAP) по ВСЕМ филлам в этом окне,
# а не последним филлом. SLTP_LOOKBACK_MINUTES для этого маловат (рассчитан
# на "разница между двумя проверками", а не "сколько может растянуться
# ручное частичное закрытие").
CLOSE_PRICE_LOOKBACK_MINUTES = float(os.environ.get("CLOSE_PRICE_LOOKBACK_MINUTES", "360"))  # 6 часов


# ── Bybit: /v5/execution/list, поле stopOrderType ────────────────────────────

def _bybit_close_reason(secrets: dict, symbol: str) -> tuple | None:
    """
    (kind, price) где kind — "SL" или "TP", price — цена исполнения (может
    быть None), либо None, если условный ордер не нашёлся в окне поиска
    (значит закрытие было обычным/ручным/ликвидацией, либо случилось раньше
    окна — в обоих случаях лучше промолчать, чем гадать).
    """
    proxies = _get_proxies()
    api_key = secrets["bybit_api_key"].strip()
    api_secret = secrets["bybit_api_secret"].strip()
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(SLTP_LOOKBACK_MINUTES * 60 * 1000)
    recv_window = "5000"
    timestamp = str(now_ms)
    params_list = [
        ("category", "linear"), ("symbol", symbol),
        ("startTime", str(start_ms)), ("endTime", str(now_ms)), ("limit", "50"),
    ]
    query_string = urllib.parse.urlencode(params_list)
    sig = _bybit_sign(api_key, api_secret, timestamp, recv_window, query_string)
    headers = {
        "X-BAPI-API-KEY": api_key, "X-BAPI-SIGN": sig,
        "X-BAPI-TIMESTAMP": timestamp, "X-BAPI-RECV-WINDOW": recv_window,
    }
    resp = requests.get(
        f"https://api.bybit.com/v5/execution/list?{query_string}",
        headers=headers, timeout=15, proxies=proxies,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("retCode", 0) != 0:
        raise RuntimeError(f"Bybit execution/list error {data.get('retCode')}: {data.get('retMsg')}")

    items = data.get("result", {}).get("list", [])
    # Bybit отдаёт исполнения от новых к старым — берём первое совпадение.
    for item in items:
        stop_type = item.get("stopOrderType", "UNKNOWN")
        price = float(item["execPrice"]) if item.get("execPrice") else None
        if stop_type in ("StopLoss", "PartialStopLoss"):
            return ("SL", price)
        if stop_type in ("TakeProfit", "PartialTakeProfit"):
            return ("TP", price)
    return None


# ── Aster: /fapi/v3/allOrders, поле origType ──────────────────────────────────

def _aster_history(secrets: dict, endpoint: str, symbol: str,
                   start_ms: int, end_ms: int, limit: int) -> list:
    """История собственного аккаунта через V3 с EIP-712, как positionRisk/income."""
    params = {
        "symbol": symbol, "startTime": str(start_ms), "endTime": str(end_ms),
        "limit": str(limit), "nonce": str(int(time.time() * 1_000_000)),
        "user": secrets["user"], "signer": secrets["signer"],
    }
    query = urllib.parse.urlencode(params)
    sig = _aster_sign(query, secrets["signer_private_key"])
    # requests включает подписанный URL в исключение HTTPError. Не печатаем
    # его вместе с адресами и подписью в логах.
    try:
        resp = requests.get(
            f"https://fapi.asterdex.com/fapi/v3/{endpoint}?{query}&signature={sig}",
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        status = exc.response.status_code if exc.response is not None else "нет ответа"
        raise RuntimeError(f"Aster v3/{endpoint}: HTTP {status}") from None
    if not isinstance(data, list):
        code = data.get("code") if isinstance(data, dict) else None
        raise RuntimeError(f"Aster v3/{endpoint}: неожиданный ответ (code={code if isinstance(code, int) else 'unknown'})")
    return data


def _aster_is_short_close(item: dict) -> bool:
    # BUY закрывает шорт; BUY для LONG в hedge mode — открытие лонга.
    return item.get("side") == "BUY" and item.get("positionSide") in ("SHORT", "BOTH")


def _aster_close_reason(secrets: dict, symbol: str) -> tuple | None:
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(SLTP_LOOKBACK_MINUTES * 60 * 1000)
    data = _aster_history(secrets, "allOrders", symbol, start_ms, now_ms, 50)
    # Только последний исполненный ордер закрытия, не более ранний SL/TP.
    for order in sorted(data, key=lambda o: -int(o.get("updateTime", 0))):
        if order.get("status") != "FILLED" or not _aster_is_short_close(order):
            continue
        orig_type = order.get("origType") or order.get("type") or ""
        price = float(order["avgPrice"]) if order.get("avgPrice") else None
        if orig_type in ("STOP_MARKET", "STOP"):
            return ("SL", price)
        if orig_type in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"):
            return ("TP", price)
        return None
    return None


# ── dYdX: GET /v4/orders, поле type ("STOP_MARKET"/"TAKE_PROFIT_MARKET"/...) ──

def _dydx_close_reason(secrets: dict, symbol: str) -> tuple | None:
    """
    (kind, price) — как и у Bybit/Aster, прямой официально задокументированный
    сигнал: GET /v4/orders?status=FILLED отдаёт поле type (ПОДТВЕРЖДЕНО офиц.
    docs.dydx.xyz/types/order_type) со значениями STOP_MARKET/STOP_LIMIT (SL)
    и TAKE_PROFIT/TAKE_PROFIT_MARKET (TP). price — цена САМОГО ОРДЕРА (лимитная
    цена условного ордера, не фактическая цена исполнения — Indexer её здесь
    не отдаёт отдельно, в отличие от Bybit/Aster, поэтому может чуть
    отличаться от реальной цены филла; для фактической VWAP-цены закрытия
    используется отдельный _dydx_close_price через /v4/fills). Публичный
    эндпоинт, без подписи — как и весь остальной dYdX в этом проекте.
    """
    resp = requests.get(
        f"{DYDX_INDEXER_BASE_URL}/v4/orders",
        params={
            "address": secrets["dydx_address"], "subaccountNumber": secrets["dydx_subaccount_number"],
            "ticker": symbol, "status": "FILLED", "limit": "20",
        },
        timeout=15, proxies=_get_dydx_proxies(),
    )
    resp.raise_for_status()
    orders = resp.json()
    if isinstance(orders, dict):
        raise RuntimeError(f"dYdX orders error: {orders}")

    # От новых к старым по времени последнего обновления — берём первое совпадение.
    for order in sorted(orders, key=lambda o: o.get("updatedAt") or "", reverse=True):
        order_type = order.get("type", "")
        price = float(order["price"]) if order.get("price") else None
        if order_type in ("STOP_MARKET", "STOP_LIMIT"):
            return ("SL", price)
        if order_type in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET"):
            return ("TP", price)
    return None


# ── HTX: GET /v5/algo/order/history, параметры type=sl/type=tp ───────────────

def _htx_close_reason(secrets: dict, symbol: str) -> tuple | None:
    """
    (kind, price) — как у Bybit/Aster/dYdX: прямой сигнал типа условного
    ордера, не косвенное угадывание по цене (в отличие от Gate, см.
    докстринг модуля). GET /v5/algo/order/history отдаёт state="effective"
    (условный ордер реально сработал, а не просто стоял/отменился) и
    actual_price (фактическая цена срабатывания) ПРЯМО в ответе — но
    параметр "type" у этого эндпоинта ОБЯЗАТЕЛЬНЫЙ (tp/sl/tpsl/trigger/
    trailing_stop, нет значения "все типы сразу"), поэтому запрашивается
    ДВА раза — отдельно type="sl" и type="tp" — и берётся самый недавний
    (по actual_time) сработавший ордер из обоих ответов. side фильтруется
    как "buy" (закрытие шорта).

    ОГОВОРКА (как и у dYdX, см. докстринг _dydx_close_reason): официальная
    страница документации этого эндпоинта указывает "Signature
    verification: No", хотя это явно приватный эндпоинт аккаунта (Interface
    permission: Read, в ответе собственные algo_id/relation_order_id) —
    похоже на ту же неточность документации HTX, что уже встречалась с
    mark_price (см. README/liquidation_alerts.py) — запрос всё равно
    подписывается по общей схеме v5 (funding_report._htx_signed_get), это
    не должно мешать, даже если подпись на самом деле не проверяется.
    """
    api_key, api_secret = secrets["htx_api_key"], secrets["htx_api_secret"]
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(SLTP_LOOKBACK_MINUTES * 60 * 1000)

    candidates = []  # (actual_time_ms, kind, price)
    for kind, type_param in (("SL", "sl"), ("TP", "tp")):
        try:
            data = _htx_signed_get("/v5/algo/order/history", {
                "contract_code": symbol, "type": type_param, "states": "effective",
                "start_time": str(start_ms), "end_time": str(now_ms), "limit": "20",
            }, api_key, api_secret)
        except Exception as e:
            print(f"[sltp/htx/{symbol}] Не удалось получить историю {type_param}-ордеров: {e}")
            continue
        for item in data.get("data") or []:
            if item.get("side") != "buy" or not item.get("actual_price") or not item.get("actual_time"):
                continue
            candidates.append((int(item["actual_time"]), kind, float(item["actual_price"])))

    if not candidates:
        return None
    candidates.sort(key=lambda c: c[0], reverse=True)
    _, kind, price = candidates[0]
    return (kind, price)


# Только биржи, где сигнал SL/TP задокументирован прямо и однозначно —
# см. докстринг модуля про Gate/Lighter.
_CLOSE_REASON_FETCHERS = {
    "bybit": _bybit_close_reason,
    "aster": _aster_close_reason,
    "dydx": _dydx_close_reason,
    "htx": _htx_close_reason,
}


def _vwap(qty_price_pairs) -> float | None:
    """Средневзвешенная по объёму цена по списку (qty, price) — общий
    хелпер для всех _*_close_price ниже и переиспользуется по той же логике,
    что уже в entry_price._search_spot_trade (там же VWAP по спот-сделкам)."""
    pairs = list(qty_price_pairs)
    total_qty = sum(qty for qty, _ in pairs)
    if total_qty <= 0:
        return None
    return sum(qty * price for qty, price in pairs) / total_qty


# ── Цена закрытия фьючерса (столбец AE в Google Sheet) ───────────────────────
#
# Отдельные функции от _*_close_reason выше, а не переиспользование уже
# полученного там списка исполнений — тот же паттерн, что уже используется в
# кодовой базе для "свой (но однострочный, не более) вызов того же
# эндпоинта под конкретную задачу" (см. докстринг short_position_tracker.py
# про entry_price._*_position_entry). Цена нужна ВСЕГДА при закрытии
# (независимо от причины — SL/TP/вручную), а _*_close_reason возвращает
# None целиком, если это не SL/TP — тогда бы цена терялась вместе с
# причиной.
#
# СРЕДНЕВЗВЕШЕННАЯ (VWAP), не последний филл — пользователь подтвердил, что
# иногда закрывает позицию частями. Окно поиска — CLOSE_PRICE_LOOKBACK_MINUTES
# (шире, чем у _*_close_reason выше, см. её докстринг).
#
# СТОРОНА ИСПОЛНЕНИЯ (закрытие шорта = покупка, в отличие от входа в шорт —
# продажи) фильтруется, только там, где для этого есть НАДЁЖНОЕ явное поле:
#   - Bybit — поле side ("Buy"/"Sell") прямо в каждой записи execution/list,
#     задокументировано официально.
#   - Aster — side и positionSide в /fapi/v3/userTrades; считаем только
#     BUY для SHORT/BOTH, по цене и объёму каждого исполнения.
#   - Gate — НЕ фильтруется: у Gate сторона сделки — числовой код 1-4
#     (открытие/закрытие лонга/шорта), однозначного маппинга кодов 2/4 в
#     официальной документации не нашлось; у Gate в ответе my_trades нет
#     явного поля стороны (см. докстринг _gate_close_price). Поэтому для
#     этих двух бирж окно поиска НЕ расширено так же сильно, как для
#     Bybit/Aster — усредняются ВСЕ найденные за это время сделки по
#     символу, с осознанным риском случайно захватить сделку открытия
#     позиции, если окно всё же дотянется до неё (при обычном использовании
#     бота — маловероятно: одна связка на символ, открыта-подержана-
#     закрыта, без повторной торговли тем же символом в узком окне).

def _bybit_close_price(secrets: dict, symbol: str) -> float | None:
    proxies = _get_proxies()
    api_key = secrets["bybit_api_key"].strip()
    api_secret = secrets["bybit_api_secret"].strip()
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(CLOSE_PRICE_LOOKBACK_MINUTES * 60 * 1000)
    recv_window = "5000"
    timestamp = str(now_ms)
    params_list = [
        ("category", "linear"), ("symbol", symbol),
        ("startTime", str(start_ms)), ("endTime", str(now_ms)), ("limit", "100"),
    ]
    query_string = urllib.parse.urlencode(params_list)
    sig = _bybit_sign(api_key, api_secret, timestamp, recv_window, query_string)
    headers = {
        "X-BAPI-API-KEY": api_key, "X-BAPI-SIGN": sig,
        "X-BAPI-TIMESTAMP": timestamp, "X-BAPI-RECV-WINDOW": recv_window,
    }
    resp = requests.get(
        f"https://api.bybit.com/v5/execution/list?{query_string}",
        headers=headers, timeout=15, proxies=proxies,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("retCode", 0) != 0:
        raise RuntimeError(f"Bybit execution/list error {data.get('retCode')}: {data.get('retMsg')}")
    items = data.get("result", {}).get("list", [])
    closes = [i for i in items if i.get("side") == "Buy" and i.get("execPrice") and i.get("execQty")]
    return _vwap([(float(i["execQty"]), float(i["execPrice"])) for i in closes])


def _aster_close_price(secrets: dict, symbol: str, *, start_ms: int | None = None,
                       end_ms: int | None = None, latest_after_ms: int | None = None) -> float | None:
    """VWAP по фактическим исполнениям V3: в том числе частично исполненным ордерам."""
    if end_ms is None:
        end_ms = int(time.time() * 1000)
    if start_ms is None:
        start_ms = end_ms - int(CLOSE_PRICE_LOOKBACK_MINUTES * 60 * 1000)
    if start_ms > end_ms:
        return None
    limit = 1000
    data = _aster_history(secrets, "userTrades", symbol, start_ms, end_ms, limit)
    if len(data) >= limit:
        # Нельзя молча усреднять усечённый список исполнений.
        raise RuntimeError("Aster v3/userTrades: лимит истории исчерпан")
    pairs = []
    latest = 0
    seen = set()
    for trade in data:
        if trade.get("symbol") != symbol or not _aster_is_short_close(trade):
            continue
        traded_ms = int(trade["time"])
        if not start_ms <= traded_ms <= end_ms or trade["id"] in seen:
            continue
        qty, price = float(trade["qty"]), float(trade["price"])
        if not (math.isfinite(qty) and math.isfinite(price) and qty > 0 and price > 0):
            raise RuntimeError("Aster v3/userTrades: некорректное исполнение")
        seen.add(trade["id"])
        pairs.append((qty, price))
        latest = max(latest, traded_ms)
    if latest_after_ms is not None and latest < latest_after_ms:
        return None
    return _vwap(pairs)


def _retry_aster_close_prices(secrets: dict) -> None:
    """Повторяем пропущенную запись после сбоя, включая перезапуск бота."""
    if not (os.environ.get("GOOGLE_SHEET_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")):
        return
    open_symbols = fetch_aster_open_symbols(
        secrets["user"], secrets["signer"], secrets["signer_private_key"],
    )

    def price_at_close(symbol, start_ms, end_ms):
        return _aster_close_price(
            secrets, symbol, start_ms=start_ms, end_ms=end_ms,
            latest_after_ms=end_ms - int(SLTP_LOOKBACK_MINUTES * 60 * 1000),
        )

    recover_aster_close_prices(
        open_symbols, price_at_close, now_ms=int(time.time() * 1000),
        lookback_minutes=CLOSE_PRICE_LOOKBACK_MINUTES,
    )


def _gate_close_price(secrets: dict, symbol: str, settle: str = "usdt") -> float | None:
    """
    GET /api/v4/futures/{settle}/my_trades — история исполненных сделок по
    контракту. Путь/параметры и поля ответа (price, size, create_time_ms)
    ПОДТВЕРЖДЕНЫ по офиц. SDK ccxt (ccxt/gate.py: приватный futures-
    эндпоинт '{settle}/my_trades') и по WebSocket-схеме Gate для того же
    потока сделок (та же модель полей). Явного поля стороны нет (size —
    это объём сделки, не подписанное изменение позиции, как у объекта
    позиции в других местах этого кода, — соответственно, "минус = шорт"
    здесь применять нельзя без риска ошибиться), поэтому сторону НЕ
    фильтруем — см. докстринг раздела выше.
    """
    base_url = "https://api.gateio.ws"
    url_path = f"/api/v4/futures/{settle}/my_trades"
    proxies = _get_gate_proxies()
    api_key = secrets["gate_api_key"].strip()
    api_secret = secrets["gate_api_secret"].strip()
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(SLTP_LOOKBACK_MINUTES * 60 * 1000)
    params_list = [
        ("contract", symbol), ("from", str(start_ms // 1000)),
        ("to", str(now_ms // 1000)), ("limit", "50"),
    ]
    query_string = urllib.parse.urlencode(params_list)
    sig, timestamp = _gate_sign(api_secret, "GET", url_path, query_string)
    headers = {"KEY": api_key, "Timestamp": timestamp, "SIGN": sig, "Accept": "application/json"}
    resp = requests.get(f"{base_url}{url_path}?{query_string}", headers=headers, timeout=15, proxies=proxies)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("label"):
        raise RuntimeError(f"Gate my_trades error {data.get('label')}: {data.get('message')}")
    trades = [t for t in (data if isinstance(data, list) else []) if t.get("price") and t.get("size")]
    return _vwap([(abs(float(t["size"])), float(t["price"])) for t in trades])


def _dydx_close_price(secrets: dict, symbol: str) -> float | None:
    """
    GET /v4/fills — явное поле side ("BUY"/"SELL", ПОДТВЕРЖДЕНО живым
    запросом к Indexer) прямо в каждом исполнении, та же надёжная
    ситуация, что у Bybit/Aster (не как у Gate, где сторону не
    фильтруем, см. докстринг раздела выше) — закрытие шорта = покупка,
    фильтруем side == "BUY".

    В отличие от fundingPayments (только afterOrAt, нижняя граница),
    у /v4/fills наоборот — только createdBeforeOrAt (верхняя граница),
    нижней границы в API нет вовсе: идём по страницам (новые сначала,
    тот же порядок, что и везде в Indexer) от текущего момента, пока не
    встретим страницу с записью старше начала окна — фильтрация по
    нижней границе окна сделана здесь же, на стороне бота.

    ВАЖНО: параметр "page" передаётся ТОЛЬКО начиная со второй страницы
    (page=1) — см. тот же реальный случай и докстринг funding_report.
    fetch_dydx: сервер отвергает буквальное "page=0" как невалидное.

    ВАЖНО #2 (реальный случай, 19.10.2026, прод): сервер стал отвергать
    запрос с параметром "market" без параметра "marketType" ошибкой
    валидации "marketType must be provided if market is provided" (400
    Bad Request) — ПОДТВЕРЖДЕНО живым запросом к Indexer; судя по всему,
    это изменение в валидаторе API dYdX (раньше marketType не был
    обязателен), не ошибка в этом коде. "PERPETUAL" — единственный
    релевантный тип рынка для этого бота (он торгует только перпетуалами),
    других значений marketType (например "SPOT") здесь не бывает.
    """
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(CLOSE_PRICE_LOOKBACK_MINUTES * 60 * 1000)
    before_or_at = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    trades = []
    page = 0
    while True:
        params = {
            "address": secrets["dydx_address"], "subaccountNumber": secrets["dydx_subaccount_number"],
            "market": symbol, "marketType": "PERPETUAL",
            "createdBeforeOrAt": before_or_at, "limit": "100",
        }
        if page > 0:
            params["page"] = str(page)
        resp = requests.get(
            f"{DYDX_INDEXER_BASE_URL}/v4/fills",
            params=params, timeout=15, proxies=_get_dydx_proxies(),
        )
        resp.raise_for_status()
        data = resp.json()
        fills = data.get("fills", [])
        if not fills:
            break

        reached_start = False
        for f in fills:
            t_ms = int(datetime.fromisoformat(f["createdAt"].replace("Z", "+00:00")).timestamp() * 1000)
            if t_ms < start_ms:
                reached_start = True
                continue
            if f.get("side") == "BUY" and f.get("price") and f.get("size"):
                trades.append((float(f["size"]), float(f["price"])))

        if reached_start or len(fills) < 100:
            break
        page += 1

    return _vwap(trades)


def _lighter_close_price(secrets: dict, symbol: str, position_side: str | None = None) -> float | None:
    """
    GET /api/v1/trades — ПОДТВЕРЖДЕНО офиц. документацией apidocs.lighter.xyz
    (reference/trades: "Get trades for lighter accounts... auth is required
    for master accounts") — реальный документированный эндпоинт именно для
    сделок АККАУНТА (а не только публичной ленты рынка, которую раньше и
    искали и не находили — см. прежний комментарий в истории коммитов и
    докстринг модуля про Lighter в _CLOSE_REASON_FETCHERS). НЕ проверено на
    реальном ответе API (нет доступа к аккаунту из этой среды разработки) —
    поля взяты из офиц. OpenAPI-схемы этого эндпоинта, сверить с реальным
    закрытием после деплоя всё равно стоит.

    У сделки нет отдельного поля "сторона нашего аккаунта" — есть
    ask_account_id/bid_account_id (кто продавец/покупатель) на КАЖДУЮ
    сделку целиком (это рынок с ограничением цены, а не биржа в роли
    контрагента). Закрытие шорта — это покупка, поэтому берём только
    сделки, где bid_account_id == наш account_index (мы были покупателем);
    сделки, где мы ask (продавец), — это открытие шорта или закрытие лонга,
    не относятся к нашему случаю (бот только шортит фьючерсы).

    Курсорная пагинация (next_cursor, НЕ offset/page, как у page=0 на dYdX)
    — идём от новых к старым (sort_dir=desc), пока не наберём достаточно
    старых записей (вышли за начало окна) или курсор не закончится.
    """
    markets = fetch_lighter_markets()
    market_id = next((mid for mid, sym in markets.items() if sym == symbol), None)
    if market_id is None:
        raise RuntimeError(f"Lighter: рынок для символа {symbol} не найден в orderBookDetails")

    if position_side not in ("long", "short"):
        print(f"[sltp/lighter/{symbol}] Неизвестна сторона закрываемой позиции; цену не записываю.")
        return None

    account_index = int(secrets["lighter_account_index"])
    headers = {"authorization": secrets["lighter_auth_token"].strip()}
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(CLOSE_PRICE_LOOKBACK_MINUTES * 60 * 1000)

    trades = []
    cursor = None
    while True:
        params: dict = {
            "market_id": str(market_id), "account_index": str(account_index),
            "sort_by": "timestamp", "sort_dir": "desc", "limit": "100",
        }
        if cursor:
            params["cursor"] = cursor
        resp = requests.get(
            f"{LIGHTER_BASE_URL}/api/v1/trades", params=params, headers=headers, timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code", 200) != 200:
            raise RuntimeError(f"Lighter trades error: {data}")

        page = data.get("trades", [])
        if not page:
            break

        reached_start = False
        for t in page:
            raw_timestamp = int(t["timestamp"])
            t_ms = raw_timestamp if raw_timestamp >= 10**12 else raw_timestamp * 1000
            if t_ms < start_ms:
                reached_start = True
                continue
            account_is_buyer = str(t.get("bid_account_id")) == str(account_index)
            account_is_seller = str(t.get("ask_account_id")) == str(account_index)
            # Закрытие лонга — продажа (наш ask); закрытие шорта — покупка (наш bid).
            closing_fill = account_is_seller if position_side == "long" else account_is_buyer
            if closing_fill and t.get("price") and t.get("size"):
                trades.append((float(t["size"]), float(t["price"])))

        cursor = data.get("next_cursor")
        if reached_start or not cursor:
            break

    return _vwap(trades)


def _htx_close_price(secrets: dict, symbol: str) -> float | None:
    """
    GET /v5/trade/order/details ("Get Execution Details") — исполнения
    (match results) по контракту за период: side, trade_price,
    trade_volume ПРЯМО в ответе, тот же принцип, что у Bybit/Aster
    (фильтр по стороне исполнения, а не угадывание, см. докстринг раздела
    выше). closes — side == "buy" (закрытие шорта).

    Заголовок страницы документации — "(last 3 days)", но Value Range у
    start_time/end_time в той же таблице указывает "Last 90 days" — то же
    расхождение внутри документации HTX, что уже встречалось (mark_price,
    Signature verification у algo/order/history) — не влияет на практике:
    CLOSE_PRICE_LOOKBACK_MINUTES (по умолчанию 6ч) укладывается в любую
    из двух трактовок.
    """
    api_key, api_secret = secrets["htx_api_key"], secrets["htx_api_secret"]
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(CLOSE_PRICE_LOOKBACK_MINUTES * 60 * 1000)
    data = _htx_signed_get("/v5/trade/order/details", {
        "contract_code": symbol, "start_time": str(start_ms), "end_time": str(now_ms), "limit": "100",
    }, api_key, api_secret)
    closes = [
        f for f in (data.get("data") or [])
        if f.get("side") == "buy" and f.get("trade_price") and f.get("trade_volume")
    ]
    return _vwap([(float(f["trade_volume"]), float(f["trade_price"])) for f in closes])


# Lighter: причина (SL/TP) НЕ уточняется — _CLOSE_REASON_FETCHERS выше (см.
# докстринг модуля) всё ещё не нашла надёжного прямого сигнала типа ордера.
# Цена закрытия (AE) при этом теперь берётся — _lighter_close_price выше,
# через GET /api/v1/trades (найден после реального случая: закрытие позиции
# ANSEM не записало AE, потому что раньше Lighter был вовсе не включён в
# этот словарь — считалось, что документированного эндпоинта нет).
def _xt_close_price(secrets, symbol):
    from xt_exchange import credentials_from_secrets, fetch_close_price

    since = int((time.time() - CLOSE_PRICE_LOOKBACK_MINUTES * 60) * 1000)
    return fetch_close_price(credentials_from_secrets(secrets), symbol, since)


_CLOSE_PRICE_FETCHERS = {
    "xt": _xt_close_price,
    "bybit": _bybit_close_price,
    "aster": _aster_close_price,
    "gate": _gate_close_price,
    "dydx": _dydx_close_price,
    "lighter": _lighter_close_price,
    "htx": _htx_close_price,
}


def _fmt_alert(exchange: str, symbol: str, reason: tuple | None) -> str:
    label = EXCHANGE_LABELS.get(exchange, exchange)
    if reason is None:
        # Причина не определена (обычное/ручное закрытие, ликвидация, либо
        # биржа не поддерживает уточнение причины — см. докстринг модуля) —
        # сам факт закрытия всё равно известен точно, шлём его как есть.
        return f"⚪️ Позиция {label} {symbol} закрыта"
    kind, price = reason
    emoji = "🛑" if kind == "SL" else "🎯"
    kind_ru = "стоп-лоссу" if kind == "SL" else "тейк-профиту"
    price_part = f" по цене {price:g}" if price else ""
    return f"{emoji} Позиция {label} {symbol} закрыта по {kind_ru}{price_part}"


def _lighter_position_sides(secrets: dict) -> dict[str, str]:
    """Снимок направлений открытых позиций: символ -> long/short."""
    if "lighter_account_index" not in secrets:
        return {}
    markets = fetch_lighter_markets()
    positions = _cached_raw_positions(
        "lighter", lambda: _lighter_positions_raw(
            secrets["lighter_account_index"], secrets["lighter_auth_token"],
        ),
    )
    sides = {}
    for pos in positions:
        size = float(pos.get("position", pos.get("size", pos.get("position_size", 0))) or 0)
        market_id = pos.get("market_id", pos.get("market_index"))
        if size and market_id is not None:
            sides[markets.get(market_id, f"MARKET_{market_id}")] = "long" if size > 0 else "short"
    return sides


def check_closed_positions(secrets: dict, prev_open: dict, prev_lighter_sides: dict | None = None) -> dict:
    """
    Один проход: сравнивает prev_open ({exchange: set(symbols)} с прошлой
    итерации) с текущим состоянием открытых позиций, шлёт алерт при
    ЛЮБОМ обнаруженном закрытии — на любой из семи подключённых бирж. Если биржа входит
    в _CLOSE_REASON_FETCHERS (Bybit/Aster), дополнительно пытается уточнить
    причину (SL/TP) и добавить её в текст; для остальных бирж, а также если
    уточнить не удалось (ошибка запроса или закрытие действительно было
    обычным/ручным), алерт всё равно уходит — просто без пометки причины.
    Возвращает новое состояние для следующей итерации.

    ВАЖНО (реальный баг, найденный на живом аккаунте — ложный алерт о закрытии
    позиции BTW_USDT и ложная запись даты закрытия в Google Sheet для
    связки, которая на самом деле оставалась открытой): get_open_positions
    возвращает ВТОРЫМ элементом failed_exchanges — биржи, у которых запрос
    списка позиций в ЭТОМ проходе завершился ошибкой (временный сбой сети/
    прокси/API). Раньше это никак не отличалось от "на бирже открытых
    позиций сейчас нет" — current_open.get(exchange, []) в обоих случаях
    давал пустой список, из-за чего единичный сетевой сбой на бирже
    выглядел как одновременное закрытие ВСЕХ открытых на ней позиций.
    Теперь для таких бирж сравнение в этом проходе просто пропускается —
    прежнее состояние переносится в результат как есть, без диффа.
    """
    token = secrets["telegram_token"]
    chat_ids = secrets["telegram_chat_ids"]
    now_ms = int(time.time() * 1000)  # центр окна поиска цены/продажи на споте при закрытии (см. ниже)

    current_open, failed_exchanges = get_open_positions(secrets)  # {exchange: [symbols]}
    if failed_exchanges:
        print(f"[sltp] Запрос списка открытых позиций не удался: {sorted(failed_exchanges)} — "
              f"эти биржи в этом проходе не сравниваются с прошлым состоянием (временный сбой "
              f"API не должен приниматься за закрытие всех позиций на бирже).")

    # Проходим по объединению бирж из обоих состояний, а не только по
    # _CLOSE_REASON_FETCHERS — иначе Gate/Lighter вообще выпали бы
    # из отслеживания закрытий.
    for exchange in set(prev_open) | set(current_open):
        if exchange in failed_exchanges:
            continue  # текущее состояние неизвестно — не диффим и не алертим (см. докстринг выше)

        prev_symbols = prev_open.get(exchange, set())
        current_symbols = set(current_open.get(exchange, []))
        closed_symbols = prev_symbols - current_symbols

        for symbol in closed_symbols:
            reason = None
            fetcher = _CLOSE_REASON_FETCHERS.get(exchange)
            if fetcher:
                try:
                    reason = fetcher(secrets, symbol)
                except Exception as e:
                    print(f"[sltp/{exchange}/{symbol}] Не удалось определить причину закрытия: {e}")
                    reason = None  # не блокирует отправку алерта о самом факте закрытия

            text = _fmt_alert(exchange, symbol, reason)
            send_telegram_broadcast(token, chat_ids, text)
            print(f"[sltp] Отправлен алерт: {exchange} {symbol} причина={reason}")

            # Цена закрытия фьючерса (столбец AE) — только для бирж из
            # _CLOSE_PRICE_FETCHERS (см. её докстринг про Lighter). Ошибка
            # не блокирует ни алерт (уже отправлен), ни запись остального.
            futures_close_price = None
            price_fetcher = _CLOSE_PRICE_FETCHERS.get(exchange)
            if price_fetcher:
                try:
                    futures_close_price = (
                        price_fetcher(secrets, symbol, (prev_lighter_sides or {}).get(symbol))
                        if exchange == "lighter" else price_fetcher(secrets, symbol)
                    )
                    if futures_close_price is None:
                        print(f"[sltp/{exchange}/{symbol}] Цена закрытия фьючерса не найдена "
                              f"в окне поиска.")
                except Exception as e:
                    print(f"[sltp/{exchange}/{symbol}] Не удалось получить цену закрытия фьючерса: {e}")

            # Цена закрытия на споте (столбец AD) — ищем ПРОДАЖУ того же
            # актива в том же окне, по всем подключённым спот-биржам сразу
            # (симметрично поиску покупки при открытии, см. entry_price.
            # _search_spot_exit). Если не нашлась — не гадаем, оставляем
            # пустой, как и для остальных полей в этой таблице.
            spot_close_price = None
            try:
                base_asset = _base_asset(exchange, symbol)
                spot_exit = _search_spot_exit(secrets, base_asset, now_ms, CLOSE_PRICE_LOOKBACK_MINUTES)
                if spot_exit:
                    spot_close_price = spot_exit["price"]
                else:
                    print(f"[sltp/{exchange}/{symbol}] Продажа на споте не найдена ни на одной бирже "
                          f"в окне ±{CLOSE_PRICE_LOOKBACK_MINUTES:.0f} мин.")
            except Exception as e:
                print(f"[sltp/{exchange}/{symbol}] Ошибка поиска продажи на споте: {e}")

            # Запись в Google Sheet — отдельным try/except: если она упадёт
            # (таблица не подключена, неоднозначное совпадение строки и
            # т.п.), это не должно повлиять на уже отправленный
            # Telegram-алерт и не должно останавливать обработку остальных
            # закрывшихся позиций в этом же проходе.
            try:
                record_position_close(exchange, symbol, spot_close_price, futures_close_price)
            except Exception as e:
                print(f"[sltp/{exchange}/{symbol}] Не удалось записать данные закрытия в Google Sheet: {e}")

    # Для бирж с успешным запросом — новое состояние из current_open. Для
    # бирж из failed_exchanges — состояние НЕ трогаем, переносим prev_open
    # как есть (см. докстринг выше): иначе, если биржа отвалится на
    # несколько проходов подряд, а затем восстановится, следующее сравнение
    # пойдёт с пустого состояния и упустит реальные закрытия, случившиеся,
    # пока биржа была недоступна, — то же самое, только менее заметное,
    # проявление одной и той же ошибки "нет данных = позиций нет".
    new_state = {exchange: set(symbols) for exchange, symbols in current_open.items()}
    for exchange in failed_exchanges:
        if exchange in prev_open:
            new_state[exchange] = prev_open[exchange]
    if prev_lighter_sides is not None and "lighter" not in failed_exchanges:
        try:
            current_lighter_sides = _lighter_position_sides(secrets)
        except Exception as exc:
            print(f"[sltp/lighter] Не удалось обновить сторону позиции: {exc}")
        else:
            prev_lighter_sides.clear()
            prev_lighter_sides.update(current_lighter_sides)
    return new_state


def sltp_alert_loop(secrets: dict | None = None) -> None:
    """Бесконечный цикл проверки раз в SLTP_CHECK_INTERVAL_MINUTES минут."""
    if secrets is None:
        secrets = load_secrets()
    prev_open: dict = {}
    interval_s = max(30.0, SLTP_CHECK_INTERVAL_MINUTES * 60)
    print(f"[sltp] Запущен цикл проверки закрытий по SL/TP каждые {SLTP_CHECK_INTERVAL_MINUTES:.0f} мин.", flush=True)

    prev_lighter_sides: dict[str, str] = {}
    first_run = True
    next_aster_retry = 0.0
    while True:
        try:
            if first_run:
                # На первом проходе только заполняем состояние — иначе все
                # позиции, открытые ДО старта бота, покажутся "закрывшимися"
                # прямо на первой итерации и породят ложные алерты.
                initial_open, _ = get_open_positions(secrets)
                prev_open = {ex: set(syms) for ex, syms in initial_open.items()}
                try:
                    prev_lighter_sides = _lighter_position_sides(secrets)
                except Exception as exc:
                    print(f"[sltp/lighter] Не удалось сохранить сторону позиции: {exc}")
                first_run = False
            else:
                prev_open = check_closed_positions(secrets, prev_open, prev_lighter_sides)
        except Exception as e:
            print(f"[sltp] Ошибка цикла проверки: {e}", flush=True)
        # Отдельная попытка раз в 10 минут: ошибки запроса истории не должны
        # навсегда оставлять AE пустой после того, как F перевела строку в done.
        if time.monotonic() >= next_aster_retry:
            next_aster_retry = time.monotonic() + 600
            try:
                _retry_aster_close_prices(secrets)
            except Exception:
                # В том числе исключения подписанного positionRisk: не выводим URL.
                print("[sltp/aster] Не удалось проверить пропущенные цены закрытия; повторим.", flush=True)
        time.sleep(interval_s)


if __name__ == "__main__":
    sltp_alert_loop()
