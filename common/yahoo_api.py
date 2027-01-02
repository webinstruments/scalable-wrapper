import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from common.log_config import logger

USER_AGENT = "Mozilla/5.0"
DEFAULT_TIMEOUT = 10

YAHOO_HOSTS: Tuple[str, ...] = (
    ".".join(["query1", "finance", "yahoo", "com"]),
    ".".join(["query2", "finance", "yahoo", "com"]),
)
EZB_FX_HOST = ".".join(["api", "frankfurter", "dev"])
EUR_EXCHANGE_SUFFIXES: Tuple[str, ...] = (".DE", ".F", ".MU", ".DU", ".HM", ".BE")

def _fetch_json(url: str, timeout: int = DEFAULT_TIMEOUT) -> Optional[Dict[str, Any]]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        logger.warning(f"[HTTP-{exc.code}] URL={url} | Fehler={exc.reason}")
    except (urllib.error.URLError, TimeoutError) as exc:
        logger.warning(f"[NET-ERR] URL={url} | Fehler={exc}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.warning(f"[JSON-ERR] URL={url} | Fehler={exc}")
    return None

def _fetch_yahoo_json(path: str, params: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    query = urllib.parse.urlencode(params)
    last_url = ""
    for host in YAHOO_HOSTS:
        last_url = f"https://{host}{path}?{query}"
        payload = _fetch_json(last_url)
        if payload is not None:
            return payload, last_url
    return None, last_url

def _fetch_yahoo_chart_result(symbol: str, range_str: str = "1mo", interval: str = "1d") -> Tuple[Optional[Dict[str, Any]], str]:
    encoded_sym = urllib.parse.quote(symbol, safe="")
    payload, url = _fetch_yahoo_json(
        f"/v8/finance/chart/{encoded_sym}",
        {"range": range_str, "interval": interval},
    )
    if not payload:
        return None, url
    try:
        chart = payload.get("chart") or {}
        if chart.get("error"):
            logger.warning(f"[YAHOO-CHART-ERR] {symbol} | URL={url} | Fehler={chart['error']}")
            return None, url
        results = chart.get("result") or []
        return (results[0] if results else None), url
    except (KeyError, IndexError, TypeError) as exc:
        logger.warning(f"[YAHOO-PARSE-ERR] {symbol} | URL={url} | Fehler={exc}")
        return None, url

def get_ezb_eur_usd_rates(needed_dates: List[str], cache_dir: Path) -> Dict[str, float]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    ezb_cache = cache_dir / "ezb_eur_usd.json"
    today_str = datetime.now(timezone.utc).date().isoformat()

    rates: Dict[str, float] = {}
    fetched_date = ""

    if ezb_cache.exists():
        try:
            cached = json.loads(ezb_cache.read_text(encoding="utf-8"))
            rates = cached.get("rates", {})
            fetched_date = cached.get("fetched_date", "")
        except json.JSONDecodeError:
            logger.warning(f"[EZB-FX] Defekter Cache in {ezb_cache} – lade neu.")

    missing_dates = [d for d in needed_dates if d not in rates]
    if not missing_dates or fetched_date == today_str:
        return rates

    start_d = (datetime.now(timezone.utc).date() - timedelta(days=10)).isoformat()
    url = f"https://{EZB_FX_HOST}/v1/{start_d}..{today_str}?base=EUR&symbols=USD"
    logger.info(f"[EZB-FX] Lade EUR/USD Wechselkurse ({start_d} bis {today_str})...")

    payload = _fetch_json(url)
    if not payload or "rates" not in payload:
        logger.warning(f"[EZB-FX-FAIL] URL={url} | Abruf der Wechselkurse fehlgeschlagen.")
        return rates

    for d_str, cur_map in payload.get("rates", {}).items():
        if isinstance(cur_map, dict) and "USD" in cur_map:
            rates[d_str] = float(cur_map["USD"])

    ezb_cache.write_text(
        json.dumps({"fetched_date": today_str, "rates": rates}, indent=2),
        encoding="utf-8",
    )
    logger.info(f"[EZB-FX-OK] {len(rates)} Wechselkurse in {ezb_cache} gespeichert.")
    return rates

def resolve_yahoo_symbol(isin: str) -> Optional[str]:
    payload, _ = _fetch_yahoo_json(
        "/v1/finance/search",
        {"q": isin, "quotesCount": 10, "newsCount": 0},
    )
    if not payload:
        return None

    quotes = payload.get("quotes") or []
    for suffix in EUR_EXCHANGE_SUFFIXES:
        for q in quotes:
            sym = q.get("symbol", "")
            if sym.upper().endswith(suffix):
                return sym
    return quotes[0].get("symbol") if quotes else None

def get_yahoo_volumes(ticker: str) -> Dict[str, float]:
    if not ticker or not ticker.strip():
        return {}
    sym = ticker.strip().split()[0].upper()
    res, url = _fetch_yahoo_chart_result(sym, range_str="3mo", interval="1d")
    if not res:
        logger.warning(f"[VOL-FAIL] Yahoo {sym} | URL={url} | Keine Chart-Daten erhalten.")
        return {}

    try:
        ts_list = res.get("timestamp") or []
        vols = (res.get("indicators", {}).get("quote") or [{}])[0].get("volume") or []
        vmap = {
            datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"): float(v)
            for t, v in zip(ts_list, vols)
            if t is not None and v is not None
        }
        logger.debug(f"[VOL-OK] Yahoo {sym}: {len(vmap)}d")
        return vmap
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning(f"[VOL-FAIL] Yahoo {sym} | URL={url} | Fehler={exc}")
        return {}

def fill_missing_candles_from_yahoo(
    isin: str, timeframe: str, data: Dict[str, Any], cache_dir: Path
) -> Dict[str, Any]:
    candles = data.get("candlesticks") or []
    target_curr = (data.get("currency") or "EUR").upper()
    if not candles:
        return data

    last_ts = (candles[-1].get("end_time_utc") or candles[-1].get("start_time_utc") or "")[:10]
    yesterday_str = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    if not last_ts or last_ts >= yesterday_str:
        return data

    symbol = resolve_yahoo_symbol(isin)
    if not symbol:
        logger.warning(f"[YAHOO-FALLBACK] {isin}: Kein Yahoo-Symbol gefunden.")
        return data

    res, url = _fetch_yahoo_chart_result(symbol, range_str="1mo", interval="1d")
    if not res:
        logger.warning(f"[YAHOO-FALLBACK] {isin} ({symbol}) | URL={url} | Abruf fehlgeschlagen.")
        return data

    try:
        src_curr = (res.get("meta", {}).get("currency") or "").upper()
        ts_list = res.get("timestamp") or []
        quote = (res.get("indicators", {}).get("quote") or [{}])[0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
    except (KeyError, IndexError, TypeError) as exc:
        logger.warning(f"[YAHOO-FALLBACK] {isin} ({symbol}) | URL={url} | Unerwartete Struktur: {exc}")
        return data

    raw_days: List[Dict[str, Any]] = []
    for ts, o, h, l, c in zip(ts_list, opens, highs, lows, closes):
        if None in (ts, o, h, l, c):
            continue
        d_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        if last_ts < d_str <= yesterday_str:
            raw_days.append({"date": d_str, "open": float(o), "high": float(h), "low": float(l), "close": float(c)})

    if not raw_days:
        logger.info(f"[YAHOO-FALLBACK] {isin} ({symbol}): Keine neueren Tageskerzen nach {last_ts} vorhanden.")
        return data

    fx_rates: Dict[str, float] = {}
    if target_curr == "EUR" and src_curr == "USD":
        fx_rates = get_ezb_eur_usd_rates([d["date"] for d in raw_days], cache_dir=cache_dir)
        if not fx_rates:
            logger.warning(f"[YAHOO-FALLBACK] {isin} ({symbol}): USD->EUR Umrechnung nicht moeglich (keine EZB-Kurse).")
            return data
    elif src_curr and src_curr != target_curr:
        logger.warning(f"[YAHOO-FALLBACK] {isin} ({symbol}): Nicht unterstuetzte Waehrung {src_curr} != {target_curr}.")
        return data

    sorted_fx_dates = sorted(fx_rates.keys())
    patched_days: List[Dict[str, str]] = []

    for d in raw_days:
        o, h, l, c = d["open"], d["high"], d["low"], d["close"]
        if target_curr == "EUR" and src_curr == "USD":
            rate = fx_rates.get(d["date"])
            if rate is None:
                prior = [fd for fd in sorted_fx_dates if fd <= d["date"]]
                rate = fx_rates[prior[-1]] if prior else fx_rates[sorted_fx_dates[-1]]
            o, h, l, c = o / rate, h / rate, l / rate, c / rate

        patched_days.append({
            "open": f"{round(o, 3):g}",
            "high": f"{round(h, 3):g}",
            "low": f"{round(l, 3):g}",
            "close": f"{round(c, 3):g}",
            "start_time_utc": f"{d['date']}T05:00:00.000Z",
            "end_time_utc": f"{d['date']}T22:00:00.000Z",
            "_quote_source": "yahoo",
        })

    if timeframe == "three_months":
        candles.extend(patched_days)
    elif timeframe == "one_year":
        candles.append({
            "open": patched_days[0]["open"],
            "high": f"{max(float(x['high']) for x in patched_days):g}",
            "low": f"{min(float(x['low']) for x in patched_days):g}",
            "close": patched_days[-1]["close"],
            "start_time_utc": patched_days[0]["start_time_utc"],
            "end_time_utc": patched_days[-1]["end_time_utc"],
            "_quote_source": "yahoo",
        })

    data["_yahoo_patched"] = {
        "symbol": symbol,
        "src_curr": src_curr,
        "added_days": [x["end_time_utc"][:10] for x in patched_days],
    }
    logger.info(
        f"[YAHOO-FALLBACK-OK] {isin} ({timeframe}): {len(patched_days)} Tag(e) via '{symbol}' ({src_curr}->{target_curr}) ergaenzt."
    )
    return data


def get_yahoo_1y_candles(symbol: str) -> Optional[Dict[str, Any]]:
    """Laedt 1-Jahres-Tageskerzen und 52W-Meta-Daten fuer ein Yahoo-Symbol."""
    res, url = _fetch_yahoo_chart_result(symbol, range_str="1y", interval="1d")
    if not res:
        logger.warning(f"[YAHOO-1Y-FAIL] {symbol} | URL={url} | Keine Chart-Daten erhalten.")
        return None

    meta = res.get("meta") or {}
    ts_list = res.get("timestamp") or []
    quote = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []

    candles: List[Dict[str, Any]] = []
    for ts, o, h, l, c in zip(ts_list, opens, highs, lows, closes):
        if None in (ts, o, h, l, c):
            continue
        candles.append({
            "date": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d"),
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
        })

    if not candles:
        logger.warning(f"[YAHOO-1Y-EMPTY] {symbol} | URL={url} | Keine gueltigen Kerzen.")
        return None

    return {
        "symbol": symbol,
        "currency": (meta.get("currency") or "").upper(),
        "fifty_two_week_low": meta.get("fiftyTwoWeekLow"),
        "fifty_two_week_high": meta.get("fiftyTwoWeekHigh"),
        "candles": candles,
    }
