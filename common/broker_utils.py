import json
import os
import subprocess
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from common.log_config import logger
from common.sector_utils import enrich_isins_with_sectors
from common.yahoo_api import fill_missing_candles_from_yahoo


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Erforderliche Umgebungsvariable '{name}' ist nicht gesetzt oder leer.")
    return val


BROKER1_PORTFOLIO_ID = require_env("SCW_BROKER1")
BROKER2_PORTFOLIO_ID = require_env("SCW_BROKER2")
BROKER3_PORTFOLIO_ID = require_env("SCW_BROKER3")
EXTRA_BROKER1_PORTFOLIO_IDS: Tuple[str, ...] = (
    BROKER2_PORTFOLIO_ID,
    BROKER3_PORTFOLIO_ID,
)

RATE_LIMIT_WAIT = 20
ERROR_RETRY_WAIT = 10

RESULTS_DIR = Path("sresults")
CACHE_DIR = Path("scache")
CACHE_TTL_SECONDS = 2 * 60 * 60  # 2 Stunden
STALE_WARN_AGE_DAYS = 1

DEFAULT_EXCLUDED_SECURITY_TYPES: Set[str] = {"DERIVATIVE"}
DEFAULT_EXCLUDED_ISIN_PREFIXES: Tuple[str, ...] = ("XS",)


def get_output_json_path(script_file: str) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    return RESULTS_DIR / f"{Path(script_file).stem}.json"


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def parse_res(raw: str) -> Dict[str, Any]:
    d = json.loads(raw)
    return d.get("data", d).get("result", {})


def count_significant_decimals(price_val: Any) -> int:
    # Zaehlt echte Nachkommastellen ohne nachgestellte Nullen (z. B. 1.600000 -> 1)
    if price_val is None:
        return 0
    try:
        cleaned = round(float(price_val), 6)
    except (ValueError, TypeError):
        return 0
    s = f"{cleaned:.6f}".rstrip("0").rstrip(".")
    return len(s.split(".")[1]) if "." in s else 0


def format_target_price(raw_price: float, target_decimals: int = 3) -> float:
    # Auf 6 Nachkommastellen bereinigen, um Float-Ungenauigkeiten zu vermeiden
    cleaned = round(raw_price, 6)
    decimals = count_significant_decimals(cleaned)
    step = 10 ** (-target_decimals)

    if decimals > target_decimals:
        res = round(cleaned, target_decimals)
        dec_res = count_significant_decimals(res)
        return round(res + step, target_decimals) if dec_res < target_decimals else res
    elif decimals < target_decimals:
        return round(cleaned + step, target_decimals)
    return round(cleaned, target_decimals)


def run_cli(cmd: List[str], retry_on_error: bool = False) -> Optional[str]:
    while True:
        logger.debug(f"[CLI-EXEC] {' '.join(cmd)}")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            return res.stdout

        err = res.stderr.strip() or res.stdout.strip()
        err_lower = err.lower()
        if "rate_limited" in err_lower or ("rate" in err_lower and "limit" in err_lower):
            logger.info(f"[RATE-LIMIT] {err} – Warte {RATE_LIMIT_WAIT}s...")
            time.sleep(RATE_LIMIT_WAIT)
            continue

        if retry_on_error:
            logger.error(f"[CLI-RETRY] {' '.join(cmd)}: {err} – versuche erneut in {ERROR_RETRY_WAIT}s...")
            time.sleep(ERROR_RETRY_WAIT)
            continue

        logger.error(f"[CLI-ERROR] {' '.join(cmd)}: {err}")
        return None


def collect_all_watchlist_isins(
    portfolio_id: str = BROKER1_PORTFOLIO_ID,
    extra_watchlist_portfolio_ids: Optional[Tuple[str, ...]] = EXTRA_BROKER1_PORTFOLIO_IDS,
    excluded_security_types: Optional[Set[str]] = None,
    excluded_isin_prefixes: Optional[Tuple[str, ...]] = None,
    extra_isins: Optional[List[str]] = None,
    retry_on_error: bool = True,
    return_meta: bool = False,
    enrich_sectors: bool = True,
) -> Dict[str, Any]:
    excl_types = DEFAULT_EXCLUDED_SECURITY_TYPES if excluded_security_types is None else excluded_security_types
    excl_prefixes = DEFAULT_EXCLUDED_ISIN_PREFIXES if excluded_isin_prefixes is None else excluded_isin_prefixes

    watchlist: Dict[str, str] = {}
    meta: Dict[str, Dict[str, Any]] = {}
    skipped_count = 0

    def add_item(item: Dict[str, Any], group_name: str = "", source_portfolio_id: str = "") -> None:
        nonlocal skipped_count
        isin = item.get("isin")
        if not isin:
            return
        sec_type = (item.get("security_type") or "").upper()
        if (
            sec_type in excl_types
            or isin.upper().startswith(excl_prefixes)
        ):
            skipped_count += 1
            return
        name = item.get("name", "Unbekannt")
        if isin not in watchlist or watchlist[isin] in ("Unbekannt", "Statische ISIN"):
            watchlist[isin] = name
        if isin not in meta:
            meta[isin] = {
                "name": watchlist[isin],
                "security_type": sec_type,
                "group": group_name,
                "portfolio_ids": [source_portfolio_id] if source_portfolio_id else [],
            }
        else:
            meta[isin]["name"] = watchlist[isin]
            if sec_type and not meta[isin].get("security_type"):
                meta[isin]["security_type"] = sec_type
            if group_name and not meta[isin].get("group"):
                meta[isin]["group"] = group_name
            if source_portfolio_id and source_portfolio_id not in meta[isin]["portfolio_ids"]:
                meta[isin]["portfolio_ids"].append(source_portfolio_id)

    # 1. Portfolio-Groups (grouped + ungrouped items)
    groups_raw = run_cli(
        ["sc", "broker", "portfolio-groups", "--portfolio-id", portfolio_id, "--json"],
        retry_on_error=retry_on_error,
    )
    if groups_raw:
        res_groups = parse_res(groups_raw)
        for grp in res_groups.get("portfolio_groups", []):
            gname = (grp.get("name") or "").strip()
            g_items = grp.get("items", [])
            logger.debug(f"[GROUP] '{gname}': {len(g_items)} Items geladen")
            for it in g_items:
                add_item(it, group_name=gname, source_portfolio_id=portfolio_id)
        for it in res_groups.get("ungrouped_items", []):
            add_item(it, source_portfolio_id=portfolio_id)

    # 2. Classic Watchlist (`sc broker watchlist`)
    wl_ids = list(dict.fromkeys([portfolio_id, *(extra_watchlist_portfolio_ids or ())]))
    for wl_pid in wl_ids:
        wl_raw = run_cli(
            ["sc", "broker", "watchlist", "--portfolio-id", wl_pid],
            retry_on_error=retry_on_error,
        )
        if not wl_raw or not wl_raw.strip():
            logger.error(f"[WATCHLIST] Leere Antwort für portfolio-id '{wl_pid}'")
        else:
            res_wl = parse_res(wl_raw)
            wl_items = res_wl.get("items", [])
            logger.debug(f"[WATCHLIST] '{wl_pid}': {len(wl_items)} Items geladen")
            for it in wl_items:
                add_item(it, source_portfolio_id=wl_pid)

    # 3. Current Portfolio Holdings (`sc broker holdings`)
    holdings_raw = run_cli(
        ["sc", "broker", "holdings", "--portfolio-id", portfolio_id],
        retry_on_error=retry_on_error,
    )
    if holdings_raw:
        res_holdings = parse_res(holdings_raw)
        for it in res_holdings.get("items", []):
            add_item(it, source_portfolio_id=portfolio_id)

    # 4. Extra / Static ISINs
    if extra_isins:
        for custom_isin in extra_isins:
            watchlist.setdefault(custom_isin, "Statische ISIN")
            meta.setdefault(custom_isin, {"name": "Statische ISIN", "security_type": "", "group": "", "portfolio_ids": []})

    logger.info(f"Eindeutige ISINs gesamt: {len(watchlist)} (übersprungene Derivate/XS-ISINs: {skipped_count})")

    # 5. Sektor & Subsektor aus lokalem Cache (ssector/<ISIN>) oder API anreichern
    #    (nur für Einträge mit security_type == 'STOCK')
    if enrich_sectors and watchlist:
        stock_isins = [
            isin for isin, m in meta.items()
            if (m.get("security_type") or "").upper() == "STOCK"
        ]
        logger.debug(f"[SECTOR] Filtere auf security_type=='STOCK': {len(stock_isins)}/{len(watchlist)} ISINs")
        if stock_isins:
            sector_map = enrich_isins_with_sectors(stock_isins, names_map=watchlist)
            for isin, info in sector_map.items():
                if isin in meta:
                    meta[isin]["ticker"] = info.get("ticker", "")
                    meta[isin]["sector"] = info.get("sector", "")
                    meta[isin]["subsector"] = info.get("subsector", "")

    return meta if return_meta else watchlist


def get_live_quotes(
    isins: List[str], batch_size: int = 100, retry_on_error: bool = True
) -> Dict[str, Dict[str, Any]]:
    quotes_map: Dict[str, Dict[str, Any]] = {}
    unique_isins = list(dict.fromkeys(isins))

    for i in range(0, len(unique_isins), batch_size):
        batch = unique_isins[i : i + batch_size]
        isin_arg = ",".join(batch)
        raw = run_cli(
            ["sc", "quotes", "--isin", isin_arg, "--json"],
            retry_on_error=retry_on_error,
        )
        if not raw:
            continue
        try:
            payload = json.loads(raw)
            items = payload.get("data", {}).get("items", [])
            for item in items:
                isin = item.get("isin")
                quote = item.get("quote")
                if isin and quote and quote.get("mid_price") is not None:
                    q_copy = dict(quote)
                    if item.get("security_type"):
                        q_copy["security_type"] = item["security_type"]
                    quotes_map[isin] = q_copy
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass

    return quotes_map


def count_business_days(start_date: date, end_date: date) -> int:
    if end_date <= start_date:
        return 0
    days = 0
    cur = start_date
    while cur < end_date:
        cur += timedelta(days=1)
        if cur.weekday() < 5:  # Mo-Fr (Sa/So ausgenommen)
            days += 1
    return days


def is_candles_stale(
    candles: List[Dict[str, Any]], warn_age_days: int = STALE_WARN_AGE_DAYS
) -> Tuple[bool, int]:
    if not candles:
        return True, -1
    last_candle = candles[-1]
    last_ts = (last_candle.get("end_time_utc") or last_candle.get("start_time_utc") or "")[:10]
    if not last_ts:
        return True, -1
    try:
        last_date = datetime.strptime(last_ts, "%Y-%m-%d").date()
        today = datetime.now(timezone.utc).date()
        age_bdays = count_business_days(last_date, today)
        return age_bdays > warn_age_days, age_bdays
    except ValueError:
        return True, -1


def _check_candlesticks_freshness(
    isin: str,
    timeframe: str,
    data: Dict[str, Any],
    warn_age_days: int = STALE_WARN_AGE_DAYS,
    error_age_days: int = 4,
) -> None:
    is_stale, age_days = is_candles_stale(data.get("candlesticks") or [], warn_age_days=warn_age_days)
    data["is_stale"] = is_stale
    data["stale_age_days"] = age_days

    if not is_stale or age_days < 0:
        return

    last_candle = (data.get("candlesticks") or [{}])[-1]
    last_ts = (last_candle.get("end_time_utc") or last_candle.get("start_time_utc") or "")[:10]

    if age_days > error_age_days:
        logger.error(
            f"[STALE-CANDLES] {isin} ({timeframe}): Letzte Kerze ist vom {last_ts} ({age_days} Handelstage alt > {error_age_days})!"
        )
    else:
        logger.warning(
            f"[OLD-CANDLES] {isin} ({timeframe}): Letzte Kerze ist vom {last_ts} ({age_days} Handelstage alt > {warn_age_days})"
        )


def _fetch_candlesticks_from_cli(
    isin: str, timeframe: str, quote_source: str, retry_on_error: bool
) -> Optional[Dict[str, Any]]:
    logger.debug(f"[CANDLES-FETCH] {isin} ({timeframe}) via --quote-source {quote_source}...")
    raw = run_cli(
        [
            "sc", "broker", "candlesticks",
            "--isin", isin,
            "--timeframe", timeframe,
            "--quote-source", quote_source,
        ],
        retry_on_error=retry_on_error,
    )
    if not raw:
        logger.warning(f"[CANDLES-EMPTY] {isin} ({timeframe}): Leere Antwort von '{quote_source}'.")
        return None
    try:
        data = json.loads(raw)
        if data.get("candlesticks"):
            data["_quote_source"] = quote_source
            return data
        logger.warning(f"[CANDLES-EMPTY] {isin} ({timeframe}): Keine Kerzen im JSON von '{quote_source}'.")
    except json.JSONDecodeError as exc:
        logger.error(f"[CANDLES-JSON-ERR] {isin} ({timeframe}) von '{quote_source}': {exc}")
    return None


def get_candlesticks_cached(
    isin: str,
    timeframe: str = "three_months",
    retry_on_error: bool = False,
    force_refresh: bool = False,
) -> Optional[Dict[str, Any]]:
    prefix = "sw12" if timeframe == "one_year" else "sw3"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{prefix}_{isin}"
    today_date = datetime.now(timezone.utc).date()

    cached_data: Optional[Dict[str, Any]] = None
    checked_sources: Set[str] = set()
    cache_fresh_by_ttl = False

    if not force_refresh and cache_file.exists():
        stat = cache_file.stat()
        age = time.time() - stat.st_mtime
        cache_date = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).date()
        cache_fresh_by_ttl = (age <= CACHE_TTL_SECONDS)

        try:
            loaded = json.loads(cache_file.read_text(encoding="utf-8"))
            if loaded.get("_empty") and cache_fresh_by_ttl and cache_date == today_date:
                logger.error(f"[NO-CANDLES] {isin} ({timeframe}): Keine Kerzendaten verfuegbar (aus Cache {cache_file}, {int(age)}s alt)!")
                return None
            if loaded.get("candlesticks"):
                cached_data = loaded
                if cache_date == today_date:
                    checked_sources = set(loaded.get("_checked_sources") or [loaded.get("_quote_source", "eix")])

                is_stale_cached, age_cached = is_candles_stale(loaded.get("candlesticks") or [])
                cached_src = loaded.get("_quote_source", "eix")

                if not is_stale_cached and age_cached >= 0 and cache_fresh_by_ttl:
                    logger.debug(f"[CACHE-HIT] {cache_file} ({int(age)}s alt, Quelle={cached_src})")
                    _check_candlesticks_freshness(isin, timeframe, loaded)
                    return loaded

                if cache_fresh_by_ttl and {"eix", "gettex", "yahoo"}.issubset(checked_sources):
                    logger.debug(
                        f"[CACHE-HIT-STALE] {cache_file} ({int(age)}s alt): Alle Quellen heute bereits geprueft -> kein erneuter Call."
                    )
                    _check_candlesticks_freshness(isin, timeframe, loaded)
                    return loaded

                logger.info(
                    f"[CACHE-REFRESH] {cache_file}: Alter={int(age)}s (TTL={CACHE_TTL_SECONDS}s), "
                    f"Kerzenalter={age_cached}d, heute_geprueft={sorted(checked_sources) or 'keine'} -> aktualisiere..."
                )
        except json.JSONDecodeError:
            pass

    data: Optional[Dict[str, Any]] = cached_data
    is_stale_eix = True
    age_eix = -1

    # 1. 'eix' abfragen
    if "eix" not in checked_sources or not cache_fresh_by_ttl or data is None:
        fresh_eix = _fetch_candlesticks_from_cli(isin, timeframe, "eix", retry_on_error=retry_on_error)
        checked_sources.add("eix")
        if fresh_eix:
            data = fresh_eix
            is_stale_eix, age_eix = is_candles_stale(data.get("candlesticks") or [])
    else:
        is_stale_eix, age_eix = is_candles_stale(data.get("candlesticks") or [])

    # 2. Fallback auf 'gettex'
    if is_stale_eix:
        if "gettex" not in checked_sources or not cache_fresh_by_ttl:
            logger.info(f"[CANDLES-FALLBACK] {isin} ({timeframe}): 'eix' stale ({age_eix}d) -> versuche 'gettex'...")
            data_gettex = _fetch_candlesticks_from_cli(isin, timeframe, "gettex", retry_on_error=retry_on_error)
            checked_sources.add("gettex")
            if data_gettex:
                _, age_gettex = is_candles_stale(data_gettex.get("candlesticks") or [])
                if data is None or (age_gettex >= 0 and (age_eix < 0 or age_gettex < age_eix)):
                    logger.info(
                        f"[CANDLES-FALLBACK-OK] {isin} ({timeframe}): Wechsle auf 'gettex' ({age_gettex}d alt statt 'eix' {age_eix}d)."
                    )
                    data = data_gettex
                else:
                    logger.info(
                        f"[CANDLES-FALLBACK-SKIP] {isin} ({timeframe}): 'gettex' nicht aktueller ({age_gettex}d vs. 'eix' {age_eix}d) -> bleibe bei 'eix'."
                    )
            else:
                logger.warning(f"[CANDLES-FALLBACK-FAIL] {isin} ({timeframe}): Kein Ergebnis von 'gettex' -> bleibe bei 'eix'.")

    if not data:
        logger.error(
            f"[NO-CANDLES] {isin} ({timeframe}): Keine Kerzendaten von 'eix' oder 'gettex' erhalten!"
        )
        empty_payload = {
            "isin": isin,
            "timeframe": timeframe,
            "candlesticks": [],
            "_empty": True,
            "_checked_sources": sorted(checked_sources),
        }
        cache_file.write_text(json.dumps(empty_payload, ensure_ascii=False), encoding="utf-8")
        return None

    # 3. Fallback auf Yahoo Finance + EZB-Wechselkurs-Cache (nur fehlende Tage nachfuellen)
    is_still_stale, _ = is_candles_stale(data.get("candlesticks") or [])
    if is_still_stale and "yahoo" not in checked_sources:
        data = fill_missing_candles_from_yahoo(isin, timeframe, data, cache_dir=CACHE_DIR)
        checked_sources.add("yahoo")

    data["_checked_sources"] = sorted(checked_sources)
    cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    # Warnung/Error nur noch, wenn nach eix, gettex UND Yahoo immer noch stale
    _check_candlesticks_freshness(isin, timeframe, data)
    return data


def find_alert_by_price(items: List[Dict[str, Any]], target_price: float) -> Tuple[str, str]:
    best_match: Optional[Dict[str, Any]] = None
    best_diff = float("inf")

    for it in items:
        if it.get("price") is None:
            continue
        diff = abs(float(it["price"]) - target_price)
        if diff < 1e-2 and diff < best_diff:
            best_diff = diff
            best_match = it

    if best_match:
        return best_match.get("alert_id") or "Unbekannt", best_match.get("direction") or "?"
    return "Unbekannt", "?"


def add_price_alert(
    isin: str,
    target_price: float,
    portfolio_id: str = BROKER3_PORTFOLIO_ID,
    retry_on_error: bool = False,
    decimals: int = 3,
) -> Tuple[Optional[str], str, str, float]:
    formatted_price = format_target_price(target_price, target_decimals=decimals)
    price_str = f"{formatted_price:.{decimals}f}"
    raw = run_cli(
        [
            "sc", "broker", "price-alerts", "add",
            "--isin", isin,
            "--price", price_str,
            "--portfolio-id", portfolio_id,
        ],
        retry_on_error=retry_on_error,
    )
    if raw is None:
        return None, "Unbekannt", "?", formatted_price
    try:
        items = parse_res(raw).get("items", [])
        aid, direction = find_alert_by_price(items, formatted_price)
        return raw, aid, direction, formatted_price
    except (json.JSONDecodeError, ValueError, TypeError):
        return raw, "Unbekannt", "?", formatted_price
