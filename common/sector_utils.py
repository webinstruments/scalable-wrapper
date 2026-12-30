import os
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from common.log_config import logger

SECTOR_DIR = Path("ssector")
OPENFIGI_URL = urllib.parse.urlunparse(
    ("https", ".".join(["api", "openfigi", "com"]), "/v3/mapping", "", "", "")
)
FMP_PROFILE_URL = urllib.parse.urlunparse(
    ("https", ".".join(["financialmodelingprep", "com"]), "/stable/profile", "", "", "")
)

# Mapping: ISIN-Laenderpraefix -> (bevorzugte OpenFIGI exchCodes, FMP/Yahoo Ticker-Suffix)
COUNTRY_EXCHANGE_RULES: Dict[str, Tuple[Tuple[str, ...], str]] = {
    "US": (("US", "UN", "UQ", "UA", "UP"), ""),
    "CA": (("CT", "CN", "CV"), ".TO"),
    "DE": (("GY", "GR", "GF", "GM", "GS", "GD"), ".DE"),
    "AT": (("AV",), ".VI"),
    "CH": (("SW", "SE"), ".SW"),
    "FR": (("FP",), ".PA"),
    "NL": (("NA",), ".AS"),
    "BE": (("BB",), ".BR"),
    "IT": (("IM",), ".MI"),
    "ES": (("SM",), ".MC"),
    "GB": (("LN",), ".L"),
    "IE": (("ID", "LN"), ".L"),
    "SE": (("SS",), ".ST"),
    "DK": (("DC",), ".CO"),
    "NO": (("NO",), ".OL"),
    "FI": (("FH",), ".HE"),
    "JP": (("JT", "JP"), ".T"),
    "AU": (("AU",), ".AX"),
}

EXCH_CODE_TO_SUFFIX: Dict[str, str] = {
    "GY": ".DE", "GR": ".DE", "GF": ".DE", "GM": ".DE", "GS": ".DE", "GD": ".DE",
    "AV": ".VI",
    "SW": ".SW", "SE": ".SW",
    "FP": ".PA",
    "NA": ".AS",
    "BB": ".BR",
    "IM": ".MI",
    "SM": ".MC",
    "LN": ".L",
    "SS": ".ST",
    "DC": ".CO",
    "NO": ".OL",
    "FH": ".HE",
    "CT": ".TO",
    "JT": ".T",
    "AU": ".AX",
}

FALLBACK_EXCHANGES = ("GY", "GR", "AV", "SW", "FP", "NA", "LN", "US", "UN", "UQ")


def _get_sector_file(isin: str) -> Path:
    SECTOR_DIR.mkdir(parents=True, exist_ok=True)
    return SECTOR_DIR / isin.upper()


def load_cached_sector(isin: str) -> Optional[Dict[str, Any]]:
    path = _get_sector_file(isin)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("isin"):
            return data
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning(f"[SECTOR-CACHE] Defekte Cache-Datei {path}: {exc}")
    return None


def save_cached_sector(isin: str, payload: Dict[str, Any]) -> None:
    path = _get_sector_file(isin)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _format_symbol(raw_ticker: str, exch_code: str) -> str:
    t = raw_ticker.strip()
    ex = exch_code.strip().upper()
    if "." in t:
        return t
    suffix = EXCH_CODE_TO_SUFFIX.get(ex, "")
    return f"{t}{suffix}"


def _pick_best_figi_matches(isin: str, matches: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Gibt (primaerer_heimat_match, us_fallback_match) zurueck.
    """
    equities = [m for m in matches if (m.get("marketSector") or "").lower() == "equity" and m.get("ticker")]
    candidates = equities or [m for m in matches if m.get("ticker")]
    if not candidates:
        return None, None

    country = isin[:2].upper()
    pref_exchanges, _ = COUNTRY_EXCHANGE_RULES.get(country, (FALLBACK_EXCHANGES, ""))

    primary: Optional[Dict[str, Any]] = None
    for pref in pref_exchanges:
        for cand in candidates:
            if (cand.get("exchCode") or "").upper() == pref:
                primary = cand
                break
        if primary:
            break

    if not primary:
        for pref in FALLBACK_EXCHANGES:
            for cand in candidates:
                if (cand.get("exchCode") or "").upper() == pref:
                    primary = cand
                    break
            if primary:
                break

    if not primary:
        primary = candidates[0]

    us_fallback: Optional[Dict[str, Any]] = None
    for cand in candidates:
        if (cand.get("exchCode") or "").upper() in ("US", "UN", "UQ", "UA"):
            us_fallback = cand
            break

    return primary, us_fallback


def _log_and_raise_http_error(tag: str, url: str, err: urllib.error.HTTPError) -> None:
    location = err.headers.get("Location", "") if err.headers else ""
    try:
        body = err.read().decode("utf-8", errors="replace").strip()
    except Exception:
        body = "<Body nicht lesbar>"

    logger.error(
        f"[{tag}] HTTP {err.code} ({err.reason}) | URL: {url} | "
        f"Location: '{location}' | Response-Body: {body}"
    )
    raise RuntimeError(f"{tag} HTTP {err.code} bei {url}: {body}") from err


def _http_post_json(url: str, payload: Any, headers: Dict[str, str], timeout: int = 30, retries: int = 3) -> Any:
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(1, retries + 1):
        logger.debug(f"[HTTP-POST] {url} (Versuch {attempt}/{retries}, {len(payload)} Items)")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError:
            raise
        except (http.client.IncompleteRead, urllib.error.URLError, TimeoutError) as net_err:
            logger.warning(f"[HTTP-POST-RETRY] {url} Versuch {attempt}/{retries} fehlgeschlagen: {net_err}")
            if attempt == retries:
                logger.error(f"[HTTP-POST-ERROR] URL: {url} endgültig fehlgeschlagen: {net_err}")
                raise
            time.sleep(2.0 * attempt)


def _http_get_json(url: str, params: Dict[str, str], timeout: int = 15) -> Any:
    query = urllib.parse.urlencode(params)
    full_url = f"{url}?{query}"
    logger.debug(f"[HTTP-GET] {url}")
    req = urllib.request.Request(full_url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as url_err:
        logger.error(f"[HTTP-GET-ERROR] URL: {url} | Grund: {url_err.reason}")
        raise


def fetch_tickers_openfigi(isins: List[str], batch_size: int = 10) -> Dict[str, Dict[str, str]]:
    result: Dict[str, Dict[str, str]] = {}
    headers = {"Content-Type": "application/json"}
    figi_key = os.getenv("OPENFIGI_API_KEY")
    if figi_key:
        headers["X-OPENFIGI-APIKEY"] = figi_key

    for i in range(0, len(isins), batch_size):
        batch = isins[i : i + batch_size]
        jobs = [{"idType": "ID_ISIN", "idValue": isin, "marketSecDes": "Equity"} for isin in batch]

        try:
            entries = _http_post_json(OPENFIGI_URL, jobs, headers, timeout=30)
        except urllib.error.HTTPError as http_err:
            if http_err.code == 429:
                logger.warning("[OPENFIGI] HTTP 429 Rate-Limit erreicht – warte 15s...")
                time.sleep(15)
                try:
                    entries = _http_post_json(OPENFIGI_URL, jobs, headers, timeout=30)
                except urllib.error.HTTPError as retry_err:
                    _log_and_raise_http_error("OPENFIGI", OPENFIGI_URL, retry_err)
            else:
                _log_and_raise_http_error("OPENFIGI", OPENFIGI_URL, http_err)

        for isin, entry in zip(batch, entries):
            matches = entry.get("data") or []
            primary, us_fb = _pick_best_figi_matches(isin, matches)
            if primary:
                p_exch = primary.get("exchCode", "")
                p_ticker = _format_symbol(primary.get("ticker", ""), p_exch)
                fb_ticker = _format_symbol(us_fb.get("ticker", ""), us_fb.get("exchCode", "")) if us_fb else ""
                result[isin] = {
                    "ticker": p_ticker,
                    "exch_code": p_exch,
                    "fallback_ticker": fb_ticker if fb_ticker != p_ticker else "",
                    "name": primary.get("name", ""),
                }
            else:
                logger.warning(f"[OPENFIGI] Kein Ticker gefunden für {isin}")

        if i + batch_size < len(isins):
            time.sleep(0.4 if figi_key else 2.5)

    return result


def fetch_fmp_sector_info(
    ticker: str,
    api_key: str,
    isin: str = "",
    name: str = "",
) -> Optional[Dict[str, str]]:
    ctx_parts = []
    if isin:
        ctx_parts.append(f"ISIN: {isin}")
    if name:
        ctx_parts.append(f"Name: {name}")
    ctx = f" ({', '.join(ctx_parts)})" if ctx_parts else ""

    try:
        data = _http_get_json(
            FMP_PROFILE_URL,
            {"symbol": ticker, "apikey": api_key},
            timeout=15,
        )
        if isinstance(data, list) and data:
            prof = data[0]
            return {
                "sector": prof.get("sector") or "",
                "subsector": prof.get("industry") or "",
                "company_name": prof.get("companyName") or "",
                "exchange": prof.get("exchangeShortName") or prof.get("exchange") or "",
            }
    except urllib.error.HTTPError as http_err:
        if http_err.code == 429:
            logger.error(f"[FMP] HTTP 429 Tages-/Minuten-Rate-Limit erreicht bei '{ticker}'{ctx}! Breche weitere API-Calls ab.")
            return {"_rate_limited": "1"}
        if http_err.code in (402, 404):
            return {"_http_status": str(http_err.code)}
        _log_and_raise_http_error("FMP", f"{FMP_PROFILE_URL}?symbol={ticker}{ctx}", http_err)
    return None


def enrich_isins_with_sectors(
    isins: List[str],
    names_map: Optional[Dict[str, str]] = None,
    sleep_seconds: float = 0.25,
) -> Dict[str, Dict[str, Any]]:
    SECTOR_DIR.mkdir(parents=True, exist_ok=True)
    unique_isins = list(dict.fromkeys(i.upper() for i in isins if i))
    norm_names = {k.upper(): v for k, v in (names_map or {}).items()}

    results: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []

    for isin in unique_isins:
        cached = load_cached_sector(isin)
        if cached is not None:
            results[isin] = cached
        else:
            missing.append(isin)

    logger.info(
        f"[SECTOR] Cache-Hits: {len(results)} | Neu abzufragen: {len(missing)}"
    )
    if not missing:
        return results

    figi_map = fetch_tickers_openfigi(missing, batch_size=10)
    fmp_key = os.getenv("FMP_API_KEY", "").strip()
    if not fmp_key:
        logger.warning(
            "[SECTOR] Umgebungsvariable FMP_API_KEY nicht gesetzt – speichere nur OpenFIGI-Ticker ohne Sektor/Subsektor."
        )

    for isin in missing:
        figi = figi_map.get(isin, {})
        ticker = figi.get("ticker", "")
        fb_ticker = figi.get("fallback_ticker", "")
        sector = ""
        subsector = ""
        exchange = figi.get("exch_code", "")
        name = norm_names.get(isin) or figi.get("name", "")

        if ticker and fmp_key:
            fmp_info = fetch_fmp_sector_info(ticker, fmp_key, isin=isin, name=name)
            if fmp_info and fmp_info.get("_rate_limited"):
                break

            primary_status = fmp_info.get("_http_status") if fmp_info else None
            if (not fmp_info or not fmp_info.get("sector")) and fb_ticker:
                time.sleep(sleep_seconds)
                fb_info = fetch_fmp_sector_info(fb_ticker, fmp_key, isin=isin, name=name)
                if fb_info and fb_info.get("_rate_limited"):
                    break
                if fb_info and fb_info.get("sector"):
                    fmp_info = fb_info
                else:
                    fb_status = fb_info.get("_http_status") if fb_info else "keine Daten"
                    logger.debug(
                        f"[FMP] HTTP {primary_status or 'keine Daten'} für '{ticker}' und Fallback '{fb_ticker}' ({fb_status}) "
                        f"fehlgeschlagen (ISIN: {isin}, Name: {name or '?'})"
                    )
            elif primary_status:
                logger.debug(
                    f"[FMP] HTTP {primary_status} für '{ticker}' ohne Fallback (ISIN: {isin}, Name: {name or '?'})"
                )

            if fmp_info and not fmp_info.get("_http_status"):
                sector = fmp_info.get("sector", "")
                subsector = fmp_info.get("subsector", "")
                if not name and fmp_info.get("company_name"):
                    name = fmp_info["company_name"]
            time.sleep(sleep_seconds)

        record = {
            "isin": isin,
            "name": name,
            "ticker": ticker,
            "exchange": exchange,
            "sector": sector,
            "subsector": subsector,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        if ticker:
            save_cached_sector(isin, record)
            logger.debug(
                f"[SECTOR-NEW] {isin} ({name or '?'}) -> {ticker} | {sector or '?'} / {subsector or '?'}"
            )
        else:
            logger.warning(f"[SECTOR-SKIP] {isin} ({name or '?'}) nicht gecacht (kein Ticker ermittelt)")

        results[isin] = record

    return results
