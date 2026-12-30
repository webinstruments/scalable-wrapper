# ==============================================================================
# SUMMARY: Bereinigt alte Alerts (>= 3 Nachkommastellen) auf Broker 1, 2 & 3 und
#          erstellt dynamische 1.8*ATR(14) Price-Alerts verteilt auf alle 3 Broker.
#
# REGELN & LOGIK:
# 1. Alert-Bereinigung (Cleanup):
#    - Loescht auf Broker 1, 2 & 3 nur Alerts mit >= 3 echten Nachkommastellen
#      (nach Entfernen nachgestellter Nullen, z.B. 1.600000 = 1 Stelle -> behalten).
#
# 2. Alert-Abstand (1.8 * ATR(14) bzw. 1.2 * ATR(14) fuer EU-Stocks):
#    - Aktien (STOCK): geklemmt auf min. 4.5% und max. 8.5%
#      (fuer Portfolio-Groups mit Praefix 'eu' wird 1.2 * ATR(14) verwendet)
#    - Index-ETFs (IE00B53SZB19 NASDAQ100, FR0007052782 CAC40, LU0274211480 DAX):
#      geklemmt auf min. 2.0% und max. 3.0%
#    - Sonstige ETFs / ETCs / ETNs (z. B. Rohstoffe): stur 1.8 * ATR ohne Deckelung
#    - Fallback ohne ATR / bei STALE-Candles: 4.5% (Stocks/Sonstige) bzw. 2.0% (Index-ETFs)
#
# 3. Dynamische Basispreis-Nachführung (Rauschfilter):
#    - Bis 0.8 * ATR Abweichung zum Vortag: prev_close bleibt fix
#    - Zwischen 0.8 * ATR und 1.5 * ATR: stufenloser Trailing-Anker (mid +/- 0.8 * ATR)
#    - Ab 1.5 * ATR Abweichung: harter Wechsel komplett auf aktuellen Live-Kurs (mid)
#    - Bei STALE-Candles (> 1 Handelstag alt): aktueller Preis (mid) als Basis, keine Vortagesdifferenz
#
# 4. Extra-Rebound-Alert:
#    - Bei Intraday-Verlust <= -3.0% wird zusätzlich ein +2.5% Alert gesetzt.
#
# 5. Zielpreis-Formatierung (immer exakt 3 Nachkommastellen):
#    - Mehr als 3 Nachkommastellen (> 3): auf 3 Nachkommastellen runden
#    - Weniger als 3 Nachkommastellen (< 3): +0.001 addieren
# ==============================================================================

from datetime import date
import sys
from typing import Any, Dict, List, Tuple

from loguru import logger

from common.broker_utils import (
    BROKER1_PORTFOLIO_ID,
    BROKER2_PORTFOLIO_ID,
    BROKER3_PORTFOLIO_ID,
    CACHE_DIR,
    add_price_alert,
    collect_all_watchlist_isins,
    get_candlesticks_cached,
    get_live_quotes,
    get_output_json_path,
    parse_res,
    run_cli,
    save_json,
)

ALERT_PORTFOLIO_IDS: List[str] = [
    BROKER1_PORTFOLIO_ID,
    BROKER2_PORTFOLIO_ID,
    BROKER3_PORTFOLIO_ID,
]

DEFAULT_ALERT_PERCENTAGE = 0.045    # +/- 4.5% Fallback ohne ATR / bei STALE-Candles
STOCK_MIN_ALERT_PCT = 0.045         # Min 4.5% fuer STOCK
STOCK_MAX_ALERT_PCT = 0.085         # Max 8.5% fuer STOCK

INDEX_ETF_MIN_ALERT_PCT = 0.020     # Min 2.0% fuer DAX, CAC40, NASDAQ100 ETFs
INDEX_ETF_MAX_ALERT_PCT = 0.030     # Max 3.0% fuer DAX, CAC40, NASDAQ100 ETFs

ATR_ALERT_MULTIPLIER = 1.8          # 1.8 * ATR(14) als Standard-Alert-Abstand
EU_STOCK_ATR_MULTIPLIER = 1.2     # 1.2 * ATR(14) fuer Aktien in Portfolio-Groups mit Praefix 'eu'
ATR_NOISE_BUFFER = 0.8              # Bis 0.8 * ATR bleibt prev_close fix (Rauschfilter)
ATR_HARD_SWITCH_MULT = 1.5          # Ab 1.5 * ATR harter Wechsel komplett auf aktuellen Kurs (mid)

INTRADAY_THRESHOLD = 0.03           # <= -3.0% fuer Extra-Rebound Alert
DIP_REBOUND_PERCENTAGE = 0.025      # +2.5% Extra-Alert bei Dip <= -3.0%

OUTPUT_JSON_PATH = get_output_json_path(__file__)

EXCLUDED_SECURITY_TYPES = {"DERIVATIVE"}
EXCLUDED_ISIN_PREFIXES = ("XS",)

INDEX_ETF_ISINS = {
    "IE00B53SZB19",  # NASDAQ 100
    "FR0007052782",  # CAC 40
    "LU0274211480",  # DAX
}

EXTRA_ISINS: List[str] = list(INDEX_ETF_ISINS)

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

def format_target_price(raw_price: float) -> float:
    # Auf 6 Nachkommastellen bereinigen, um Float-Ungenauigkeiten zu vermeiden
    cleaned = round(raw_price, 6)
    decimals = count_significant_decimals(cleaned)

    if decimals > 3:
        res = round(cleaned, 3)
        # Falls durch das Runden (z. B. 10.1299 -> 10.13) weniger als 3 Stellen entstehen
        dec_res = count_significant_decimals(res)
        return round(res + 0.001, 3) if dec_res < 3 else res
    elif decimals < 3:
        return round(cleaned + 0.001, 3)
    return round(cleaned, 3)

def calc_daily_atr(candles: List[Dict[str, Any]], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs: List[float] = []
    for i in range(1, len(candles)):
        h = float(candles[i]["high"])
        l = float(candles[i]["low"])
        prev_c = float(candles[i - 1]["close"])
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    recent = trs[-period:] if len(trs) >= period else trs
    return sum(recent) / len(recent) if recent else 0.0

def calc_dynamic_base(mid: float, prev_close: float, atr_14d: float) -> Tuple[float, str]:
    diff = mid - prev_close
    abs_move = abs(diff)

    if atr_14d > 0:
        noise = ATR_NOISE_BUFFER * atr_14d
        hard_limit = ATR_HARD_SWITCH_MULT * atr_14d

        if abs_move <= noise:
            return prev_close, "vortagesschluss"
        if abs_move >= hard_limit:
            return mid, "aktueller_kurs_atr"

        sign = 1.0 if diff > 0 else -1.0
        anchored = mid - sign * noise
        return round(anchored, 4), "trailing_atr_anchor"

    if abs(diff / prev_close) >= INTRADAY_THRESHOLD:
        return mid, "aktueller_kurs"
    return prev_close, "vortagesschluss"

def cleanup_price_alerts() -> None:
    logger.info("=== Schritt 1: Alerts bereinigen (>= 3 Nachkommastellen auf Broker 1, 2 & 3) ===")
    for b_idx, pid in enumerate(ALERT_PORTFOLIO_IDS, start=1):
        logger.info(f"--- Bereinige Broker {b_idx} ({pid}) ---")
        raw = run_cli(["sc", "broker", "price-alerts", "--portfolio-id", pid], retry_on_error=True)
        if not raw:
            continue

        items = parse_res(raw).get("items", [])
        logger.info(f"Gefundene Alerts auf Broker {b_idx}: {len(items)}")

        for idx, item in enumerate(items, 1):
            aid = item.get("alert_id")
            if not aid:
                continue
            price_val = item.get("price")
            sig_dec = count_significant_decimals(price_val)
            # Manuell gesetzte Alerts (< 3 Nachkommastellen) ueberspringen
            if sig_dec < 3:
                logger.info(
                    f"[{idx}/{len(items)}] Behalte {aid} ({item.get('name', '?')} @ {price_val} -> {sig_dec} Nachkommastellen)"
                )
                continue

            logger.info(
                f"[{idx}/{len(items)}] Entferne {aid} ({item.get('name', '?')} / {item.get('isin', '?')} @ {price_val} -> {sig_dec} Nachkommastellen)..."
            )
            rem_raw = run_cli(
                [
                    "sc", "broker", "price-alerts", "remove",
                    "--alert-id", aid, "--portfolio-id", pid,
                ],
                retry_on_error=True,
            )
            if rem_raw and parse_res(rem_raw).get("removed"):
                logger.info("  -> Entfernt.")

def process_watchlist_interleaved(dry_run: bool = False) -> None:
    logger.info(f"=== Schritt 2: Portfolio-Groups, Watchlist & Holdings abrufen ({BROKER1_PORTFOLIO_ID}) ===")
    watchlist_meta = collect_all_watchlist_isins(
        portfolio_id=BROKER1_PORTFOLIO_ID,
        excluded_security_types=EXCLUDED_SECURITY_TYPES,
        excluded_isin_prefixes=EXCLUDED_ISIN_PREFIXES,
        extra_isins=EXTRA_ISINS,
        retry_on_error=True,
        return_meta=True,
    )
    total = len(watchlist_meta)
    today_str = date.today().isoformat()

    logger.info("=== Schritt 2b: Live-Quotes abrufen (`sc quotes`, Batch=100) ===")
    live_quotes = get_live_quotes(list(watchlist_meta.keys()), batch_size=100, retry_on_error=True)
    logger.info(f"Erhaltene Live-Quotes: {len(live_quotes)}/{total}")

    logger.info(
        f"=== Schritt 3: Candlesticks abrufen (Cache: {CACHE_DIR}/sw3_*) & ATR-Alerts verteilt auf Broker 1, 2 & 3 anlegen (Heute: {today_str}) ==="
    )
    results: List[Dict[str, Any]] = []
    placed_assets_count = 0

    for idx, (isin, info) in enumerate(watchlist_meta.items(), 1):
        name = info.get("name", "Unbekannt")
        c_payload = get_candlesticks_cached(isin, timeframe="three_months", retry_on_error=True)
        if not c_payload:
            logger.warning(f"[{idx}/{total}] {isin} | {name}: Keine Candlestick-Daten erhalten.")
            continue

        candles = c_payload.get("candlesticks", [])
        curr = c_payload.get("currency", "EUR")

        if not candles:
            logger.warning(f"[{idx}/{total}] {isin} | {name}: Leere Candlestick-Liste.")
            continue

        last_candle = candles[-1]
        candle_date = (last_candle.get("end_time_utc") or last_candle.get("start_time_utc") or "")[:10]
        candle_close = float(last_candle["close"])
        stale_candles = c_payload.get("is_stale", False)
        age_days = c_payload.get("stale_age_days", -1)

        q = live_quotes.get(isin)
        q_date = (q.get("timestamp_utc") or "")[:10] if q else ""
        q_mid = float(q["mid_price"]) if (q and q.get("mid_price") is not None) else None
        q_curr = q.get("currency") if (q and q.get("currency")) else curr

        sec_type = (
            (q.get("security_type") if q else None)
            or info.get("security_type")
            or c_payload.get("security_type")
            or ""
        ).upper()
        group_name = (info.get("group") or "").strip()
        is_eu_group = group_name.lower().startswith("eu")
        is_stock = (sec_type == "STOCK")
        is_index_etf = (isin in INDEX_ETF_ISINS)

        if stale_candles:
            # Bei Stale-Candles (Warnung oder Error): aktueller Kurs als Basis, 4.5% (bzw. 2.0% Index-ETF), keine Vortagesdifferenz
            atr_14d = 0.0
            prev_close = None
            perf = None
            has_extra_dip_alert = False

            if q_mid is not None:
                curr = q_curr
                mid = q_mid
                perf_date = q_date or candle_date
                base_price = mid
                base_label = f"aktueller_kurs_stale (Kerze {candle_date}, {age_days}d alt)"
            else:
                mid = candle_close
                perf_date = candle_date
                base_price = mid
                base_label = f"kerzen_kurs_stale ({candle_date}, {age_days}d alt, kein Live-Quote)"

            perf_display = f"n/a [STALE: {age_days}d]"
            prev_display = "n/a"
            alert_pct = INDEX_ETF_MIN_ALERT_PCT if is_index_etf else DEFAULT_ALERT_PERCENTAGE
        else:
            atr_candles = candles[:-1] if (candle_date == today_str and len(candles) > 2) else candles
            atr_14d = calc_daily_atr(atr_candles, period=14)

            has_newer_quote = (
                q_mid is not None
                and q_date != ""
                and (q_date > candle_date or (q_date == today_str and q_date >= candle_date))
            )

            if has_newer_quote:
                curr = q_curr
                perf_date = q_date
                mid = q_mid
                if candle_date < q_date:
                    prev_close = candle_close
                elif len(candles) >= 2:
                    prev_close = float(candles[-2]["close"])
                else:
                    prev_close = None

                if prev_close is not None and prev_close != 0:
                    perf = (mid - prev_close) / prev_close
                    base_price, base_label = calc_dynamic_base(mid, prev_close, atr_14d)
                    if base_label != "vortagesschluss":
                        base_label += "_live"
                    has_extra_dip_alert = perf <= -INTRADAY_THRESHOLD
                    perf_display = f"{perf*100:+.2f}% [LIVE]"
                    prev_display = f"{prev_close:.4f} {curr}"
                else:
                    prev_close = None
                    perf = None
                    base_price = mid
                    base_label = f"live_mid_price ({perf_date})"
                    has_extra_dip_alert = False
                    perf_display = f"n/a [LIVE] (Datum: {perf_date})"
                    prev_display = "n/a"
            elif candle_date == today_str and len(candles) >= 2:
                perf_date = candle_date
                mid = candle_close
                prev_close = float(candles[-2]["close"])
                if prev_close == 0:
                    logger.warning(f"[{idx}/{total}] {isin} | {name}: Ungültiger Vortagesschluss (0).")
                    continue

                perf = (mid - prev_close) / prev_close
                base_price, base_label = calc_dynamic_base(mid, prev_close, atr_14d)
                has_extra_dip_alert = perf <= -INTRADAY_THRESHOLD
                perf_display = f"{perf*100:+.2f}%"
                prev_display = f"{prev_close:.4f} {curr}"
            else:
                perf_date = candle_date
                mid = candle_close
                prev_close = None
                perf = None
                base_price = mid
                q_info = f", Quote: {q_date} @ {q_mid}" if q_date else ", kein Quote"
                base_label = f"mid_price_alt ({perf_date or 'kein Datum'}{q_info})"
                has_extra_dip_alert = False
                perf_display = f"n/a (Datum: {perf_date})"
                prev_display = "n/a"

            if atr_14d > 0 and base_price > 0:
                # 1.2 * ATR(14) fuer Aktien in Portfolio-Groups mit Praefix 'eu', sonst 1.8 * ATR(14)
                atr_mult = EU_STOCK_ATR_MULTIPLIER if (is_stock and is_eu_group) else ATR_ALERT_MULTIPLIER
                raw_alert_pct = (atr_mult * atr_14d) / base_price
                if is_index_etf:
                    alert_pct = max(INDEX_ETF_MIN_ALERT_PCT, min(INDEX_ETF_MAX_ALERT_PCT, raw_alert_pct))
                elif is_stock:
                    alert_pct = max(STOCK_MIN_ALERT_PCT, min(STOCK_MAX_ALERT_PCT, raw_alert_pct))
                else:
                    alert_pct = raw_alert_pct
                logger.debug(
                    f"[ATR-CALC] {isin} ({name}): group='{group_name}', sec_type={sec_type}, "
                    f"mult={atr_mult}x, raw={raw_alert_pct*100:.2f}%, final={alert_pct*100:.2f}%"
                )
            else:
                if is_index_etf:
                    alert_pct = INDEX_ETF_MIN_ALERT_PCT
                else:
                    alert_pct = DEFAULT_ALERT_PERCENTAGE

        alert_pct = round(alert_pct, 6)
        offsets = [alert_pct, -alert_pct]

        if has_extra_dip_alert and DIP_REBOUND_PERCENTAGE not in offsets:
            offsets.append(DIP_REBOUND_PERCENTAGE)

        # Pro Aktie zuweisen: alle Alerts einer Aktie (+, -, Extra-Rebound) landen im selben Broker (Broker 1, 2 oder 3)
        broker_slot = placed_assets_count % len(ALERT_PORTFOLIO_IDS)
        placed_assets_count += 1
        target_portfolio_id = ALERT_PORTFOLIO_IDS[broker_slot]
        broker_label = f"Broker {broker_slot + 1}"

        targets: List[Dict[str, Any]] = []
        type_tag = "INDEX_ETF" if is_index_etf else ("EU_STOCK" if (is_stock and is_eu_group) else (sec_type if sec_type else "UNKNOWN"))

        logger.info(
            f"[{idx}/{total}] {isin} | {name} [{type_tag} -> {broker_label}]: Aktuell={mid:.4f} {curr} ({perf_date}) | "
            f"Intraday={perf_display} | Vortag={prev_display} | ATR14={atr_14d:.4f} | "
            f"Basis={base_label} ({base_price:.4f}) | Alert=±{alert_pct*100:.2f}%"
        )

        for offset in offsets:
            is_extra = has_extra_dip_alert and offset == DIP_REBOUND_PERCENTAGE
            ref_base = mid if is_extra else base_price
            target_price = format_target_price(ref_base * (1 + offset))
            tag = f" [Extra-Rebound @ {mid:.3f}]" if is_extra else ""

            if dry_run:
                direction = "UP" if offset > 0 else "DOWN"
                aid = "DRY_RUN"
                logger.info(
                    f"  -> [DRY-RUN | {broker_label}] {offset*100:+.2f}%{tag} ({direction}) @ {target_price:.3f} {curr}"
                )
            else:
                add_raw, aid, direction = add_price_alert(
                    isin, target_price, target_portfolio_id, retry_on_error=True
                )
                if add_raw is not None:
                    logger.info(
                        f"  -> [{broker_label}] {offset*100:+.2f}%{tag} ({direction}) @ {target_price:.3f} {curr} | alert_id: {aid}"
                    )

            targets.append({
                "portfolio_id": target_portfolio_id,
                "broker": broker_label,
                "percentage": offset,
                "target_price": target_price,
                "is_extra_rebound": is_extra,
                "alert_id": aid,
                "direction": direction,
            })

        results.append({
            "isin": isin,
            "name": name,
            "security_type": type_tag,
            "target_portfolio_id": target_portfolio_id,
            "target_broker": broker_label,
            "currency": curr,
            "quote_performance_date": perf_date,
            "current_mid_price": round(mid, 4),
            "intraday_performance": round(perf, 6) if perf is not None else None,
            "prev_close_price": round(prev_close, 4) if prev_close is not None else None,
            "atr_14d": round(atr_14d, 4),
            "alert_percentage": alert_pct,
            "calculation_base": base_label,
            "calculation_base_price": round(base_price, 4),
            "alerts": targets,
        })
        save_json(OUTPUT_JSON_PATH, results)

    logger.info(f"Fertig! Ergebnisse in '{OUTPUT_JSON_PATH}' gespeichert.")

def main() -> None:
    arg = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
    dry_run = (arg == "dry")

    if dry_run:
        logger.info("=== DRY-RUN MODUS: Löschen & Erstellen von Alerts wird übersprungen ===")
        process_watchlist_interleaved(dry_run=True)
        return

    cleanup_price_alerts()
    if arg:
        logger.info("Argument erkannt – beende nach dem Löschen der Alerts.")
        return
    process_watchlist_interleaved(dry_run=False)

if __name__ == "__main__":
    main()
