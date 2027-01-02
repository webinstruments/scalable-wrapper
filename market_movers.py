import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from common.broker_utils import (
    CACHE_DIR,
    BROKER1_PORTFOLIO_ID,
    collect_all_watchlist_isins,
    get_candlesticks_cached,
    get_output_json_path,
    save_json,
)
from common.yahoo_api import get_yahoo_1y_candles

MAX_DIST_FROM_LOW_PCT = 5.0    # <= 5.0% Abstand ueber dem 52-Wochen-Tief
MAX_DIST_FROM_HIGH_PCT = -5.0  # >= -5.0% Abstand zum 52-Wochen-Hoch (nahe ATH/52W-High)
VCP_MAX_ATR_RATIO = 0.75       # 5d-ATR <= 75% der 20d-ATR (deutliche Volatilitaets-Verengung)

OUTLIER_MIN_ATR = 0.5          # Ab +/- 0.5x skalierter ATR gilt eine Bewegung als Ausreisser
BENCHMARK_ISIN = "IE00B53SZB19"
BENCHMARK_NAME = "NASDAQ 100"
INDEX_INFO_TARGETS: List[Tuple[str, str]] = [
    ("^NDX", "NASDAQ 100"),
    ("^GSPC", "S&P 500"),
    ("^GDAXI", "DAX"),
    ("^FCHI", "CAC 40"),
]
OUT_JSON = get_output_json_path(__file__)




def load_assets() -> Dict[str, str]:
    if len(sys.argv) > 1 and Path(sys.argv[1]).exists():
        p = Path(sys.argv[1])
        assets: Dict[str, str] = {}
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split(maxsplit=1)
            assets[parts[0]] = parts[1] if len(parts) > 1 else "Unbekannt"
        assets.setdefault(BENCHMARK_ISIN, BENCHMARK_NAME)
        logger.info(f"{len(assets)} Assets aus '{p}' geladen (inkl. {BENCHMARK_NAME}).")
        return assets

    logger.info(f"Lade Watchlist & Holdings ({BROKER1_PORTFOLIO_ID})...")
    assets = collect_all_watchlist_isins(
        portfolio_id=BROKER1_PORTFOLIO_ID,
        extra_isins=[BENCHMARK_ISIN],
        retry_on_error=True,
    )
    if assets.get(BENCHMARK_ISIN) in (None, "Unbekannt", "Statische ISIN"):
        assets[BENCHMARK_ISIN] = BENCHMARK_NAME
    return assets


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


def rate_performance(diff_abs: float, expected_atr: float) -> Tuple[Optional[float], str]:
    if expected_atr <= 0:
        return None, "UNBEKANNT"
    mult = round(diff_abs / expected_atr, 2)
    if mult >= 1.5:
        rating = "SEHR STARK"
    elif mult >= 1.0:
        rating = "STARK"
    elif mult >= OUTLIER_MIN_ATR:
        rating = "GUT"
    elif mult <= -1.0:
        rating = "SEHR SCHWACH"
    elif mult <= -OUTLIER_MIN_ATR:
        rating = "SCHWACH"
    else:
        rating = "NEUTRAL"
    return mult, rating


def build_tight_base_strategy(
    current_price: float, high_52w: float, atr_14d: float, candles_3m: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    if atr_14d <= 0 or len(candles_3m) < 5:
        return None
    low_5d = min(float(c["low"]) for c in candles_3m[-5:] if c.get("low") is not None)
    entry = round(high_52w + 0.1 * atr_14d, 2)
    sl = round(low_5d - 0.5 * atr_14d, 2)
    risk = entry - sl
    if risk <= 0:
        return None
    tp = round(max(entry + 2.5 * risk, entry + 3.0 * atr_14d), 2)
    crv = round((tp - entry) / risk, 2)
    return {
        "setup": "LONG (VCP Breakout)",
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "crv": crv,
        "rule": "Stop-Buy ueber 52W-Hoch (nur mit Vol-Schub) oder Retest abwarten",
    }


def build_low_strategy(
    current_price: float,
    low_52w: float,
    atr_14d: float,
    perf_1w_pct: Optional[float],
    candles_3m: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if atr_14d <= 0 or len(candles_3m) < 5:
        return None
    high_5d = max(float(c["high"]) for c in candles_3m[-5:] if c.get("high") is not None)
    high_20d = max(float(c["high"]) for c in candles_3m[-20:] if c.get("high") is not None)

    is_bouncing = (perf_1w_pct is not None and perf_1w_pct >= 0)
    if is_bouncing:
        setup = "LONG (Reversal Bounce)"
        entry = round(current_price + 0.1 * atr_14d, 2)
        rule = "1W dreht positiv -> Einstieg ueber Tageshoch, enger SL unter 52W-Low"
    else:
        setup = "LONG (Trigger-Wait)"
        entry = round(high_5d + 0.1 * atr_14d, 2)
        rule = "Noch schwach -> kein Direktkauf, erst Stop-Buy ueber 5d-Hoch"

    sl = round(low_52w - 0.5 * atr_14d, 2)
    risk = entry - sl
    if risk <= 0:
        return None
    tp = round(max(high_20d, entry + 2.0 * risk), 2)
    crv = round((tp - entry) / risk, 2)
    return {
        "setup": setup,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "crv": crv,
        "rule": rule,
    }


def collect_index_infos() -> List[Dict[str, Any]]:
    """Ruft waehrungsbereinigte Index-Staende (Punkte) sowie 52W-High/Low-Abstaende ueber Yahoo ab."""
    infos: List[Dict[str, Any]] = []
    for symbol, name in INDEX_INFO_TARGETS:
        data = get_yahoo_1y_candles(symbol)
        if not data:
            continue

        candles = data["candles"]
        last = candles[-1]
        close = float(last["close"])
        price_date = last["date"]

        lows = [c["low"] for c in candles if c["low"] > 0]
        highs = [c["high"] for c in candles if c["high"] > 0]

        meta_low = data.get("fifty_two_week_low")
        if meta_low is not None and float(meta_low) > 0:
            lows.append(float(meta_low))
        meta_high = data.get("fifty_two_week_high")
        if meta_high is not None and float(meta_high) > 0:
            highs.append(float(meta_high))

        if not lows or not highs:
            continue

        low_52w = min(lows)
        high_52w = max(highs)
        dist_from_low_pct = ((close - low_52w) / low_52w) * 100.0
        dist_from_high_pct = ((close - high_52w) / high_52w) * 100.0

        infos.append({
            "symbol": symbol,
            "name": name,
            "currency": data.get("currency", ""),
            "price_date": price_date,
            "close": round(close, 2),
            "low_52w": round(low_52w, 2),
            "high_52w": round(high_52w, 2),
            "dist_from_low_pct": round(dist_from_low_pct, 2),
            "dist_from_high_pct": round(dist_from_high_pct, 2),
        })
        logger.info(
            f"[INDEX] {name} ({symbol}): Stand={close:.2f} | "
            f"52W-High={dist_from_high_pct:+.2f}% ({high_52w:.2f}) | "
            f"52W-Low={dist_from_low_pct:+.2f}% ({low_52w:.2f})"
        )
    return infos


def main() -> None:
    assets = load_assets()
    total = len(assets)

    logger.info(
        f"Pruefe 52W-Lows (<= +{MAX_DIST_FROM_LOW_PCT}%), Tight Bases (>= {MAX_DIST_FROM_HIGH_PCT}% v.High) "
        f"& 1W/1M ATR-Ausreisser (Cache: {CACHE_DIR})..."
    )

    all_items: List[Dict[str, Any]] = []
    near_low: List[Dict[str, Any]] = []
    tight_bases: List[Dict[str, Any]] = []
    pos_outliers: List[Dict[str, Any]] = []
    neg_outliers: List[Dict[str, Any]] = []
    benchmark_item: Optional[Dict[str, Any]] = None

    for idx, (isin, name) in enumerate(assets.items(), 1):
        d_1y = get_candlesticks_cached(isin, timeframe="one_year", retry_on_error=True)
        if not d_1y:
            continue

        candles_1y = d_1y.get("candlesticks", [])
        if not candles_1y:
            continue

        d_3m = get_candlesticks_cached(isin, timeframe="three_months", retry_on_error=True)
        candles_3m = d_3m.get("candlesticks", []) if d_3m else []

        stale_1y = d_1y.get("is_stale", False)
        age_1y = d_1y.get("stale_age_days", -1)
        stale_3m = d_3m.get("is_stale", True) if d_3m else True
        age_3m = d_3m.get("stale_age_days", -1) if d_3m else -1
        is_stale = stale_1y or stale_3m

        if is_stale:
            logger.info(f"[{idx}/{total}] {isin} | {name}: Kerzen veraltet (1Y:{age_1y}d, 3M:{age_3m}d) -> berechne 1W/ATR ohne Tight Bases & Trading-Ideen.")

        curr = (d_3m or d_1y).get("currency", "EUR")
        ref_candle = candles_3m[-1] if candles_3m else candles_1y[-1]
        price_date = (ref_candle.get("end_time_utc") or ref_candle.get("start_time_utc") or "")[:10]
        current_price = float(ref_candle["close"])

        lows = [float(c["low"]) for c in candles_1y if c.get("low") is not None]
        highs = [float(c["high"]) for c in candles_1y if c.get("high") is not None]
        if not lows:
            continue

        low_52w = min(min(lows), current_price)
        high_52w = max(max(highs), current_price) if highs else current_price
        if low_52w <= 0:
            continue

        dist_from_low_pct = ((current_price - low_52w) / low_52w) * 100.0
        dist_from_high_pct = ((current_price - high_52w) / high_52w) * 100.0 if high_52w > 0 else 0.0

        atr_14d = calc_daily_atr(candles_3m, period=14)
        atr_14d_pct = (atr_14d / current_price) * 100.0 if current_price > 0 else 0.0
        atr_1m_pct = atr_14d_pct * math.sqrt(21)

        atr_5d = calc_daily_atr(candles_3m, period=5)
        atr_20d = calc_daily_atr(candles_3m, period=20)
        atr_contraction = round(atr_5d / atr_20d, 2) if atr_20d > 0 else None

        if len(candles_3m) >= 6 and float(candles_3m[-6]["close"]) > 0:
            c_1w = float(candles_3m[-6]["close"])
            perf_1w_pct = ((current_price - c_1w) / c_1w) * 100.0
            atr_mult_1w, rating_1w = rate_performance(current_price - c_1w, atr_14d * math.sqrt(5))
        else:
            perf_1w_pct, atr_mult_1w, rating_1w = None, None, "N/A"

        if len(candles_3m) >= 22 and float(candles_3m[-22]["close"]) > 0:
            c_1m = float(candles_3m[-22]["close"])
            perf_1m_pct = ((current_price - c_1m) / c_1m) * 100.0
            atr_mult_1m, rating_1m = rate_performance(current_price - c_1m, atr_14d * math.sqrt(21))
        else:
            perf_1m_pct, atr_mult_1m, rating_1m = None, None, "N/A"

        item: Dict[str, Any] = {
            "isin": isin,
            "name": name,
            "currency": curr,
            "price_date": price_date,
            "is_stale": is_stale,
            "close": round(current_price, 4),
            "low_52w": round(low_52w, 4),
            "high_52w": round(high_52w, 4),
            "dist_from_low_pct": round(dist_from_low_pct, 2),
            "dist_from_high_pct": round(dist_from_high_pct, 2),
            "atr_14d": round(atr_14d, 4),
            "atr_14d_pct": round(atr_14d_pct, 2),
            "atr_1m_pct": round(atr_1m_pct, 2),
            "atr_contraction": atr_contraction,
            "perf_1w_pct": round(perf_1w_pct, 2) if perf_1w_pct is not None else None,
            "atr_mult_1w": atr_mult_1w,
            "rating_1w": rating_1w,
            "perf_1m_pct": round(perf_1m_pct, 2) if perf_1m_pct is not None else None,
            "atr_mult_1m": atr_mult_1m,
            "rating_1m": rating_1m,
        }

        all_items.append(item)

        if isin == BENCHMARK_ISIN:
            benchmark_item = item

        if dist_from_low_pct <= MAX_DIST_FROM_LOW_PCT:
            low_item = dict(item)
            low_item["strategy"] = (
                None if is_stale else build_low_strategy(current_price, low_52w, atr_14d, perf_1w_pct, candles_3m)
            )
            near_low.append(low_item)

        if (
            not is_stale
            and len(candles_3m) >= 20
            and dist_from_high_pct >= MAX_DIST_FROM_HIGH_PCT
            and atr_contraction is not None
            and atr_contraction <= VCP_MAX_ATR_RATIO
        ):
            tb_item = dict(item)
            tb_item["strategy"] = build_tight_base_strategy(current_price, high_52w, atr_14d, candles_3m)
            tight_bases.append(tb_item)

        if rating_1w in ("GUT", "STARK", "SEHR STARK") or rating_1m in ("GUT", "STARK", "SEHR STARK"):
            pos_outliers.append(item)

        if rating_1w in ("SCHWACH", "SEHR SCHWACH") or rating_1m in ("SCHWACH", "SEHR SCHWACH"):
            neg_outliers.append(item)

        p1w_str = f"{perf_1w_pct:+.2f}% ({rating_1w})" if perf_1w_pct is not None else "n/a"
        p1m_str = f"{perf_1m_pct:+.2f}% ({rating_1m})" if perf_1m_pct is not None else "n/a"
        vcp_str = f" | VCP:{atr_contraction:.2f}x" if atr_contraction is not None else ""
        stale_str = " [STALE - keine TightBase/Strategie]" if is_stale else ""
        logger.info(
            f"[{idx}/{total}] {isin} | {name}: Kurs={current_price:.2f} {curr} | "
            f"52W-Low=+{dist_from_low_pct:.2f}% | 52W-High={dist_from_high_pct:+.2f}%{vcp_str} | "
            f"1W={p1w_str} | 1M={p1m_str}{stale_str}"
        )

    all_items.sort(key=lambda x: x["atr_14d_pct"], reverse=True)
    near_low.sort(key=lambda x: x["dist_from_low_pct"])
    tight_bases.sort(key=lambda x: x.get("atr_contraction") or 1.0)
    pos_outliers.sort(key=lambda x: max(x.get("atr_mult_1w") or 0.0, x.get("atr_mult_1m") or 0.0), reverse=True)
    neg_outliers.sort(key=lambda x: min(x.get("atr_mult_1w") or 0.0, x.get("atr_mult_1m") or 0.0))

    index_infos = collect_index_infos()

    save_json(OUT_JSON, {
        "benchmark": benchmark_item,
        "index_infos": index_infos,
        "near_low": near_low,
        "tight_bases": tight_bases,
        "pos_outliers": pos_outliers,
        "neg_outliers": neg_outliers,
        "all_atr": all_items,
    })
    logger.info(
        f"[DONE] {len(near_low)} nahe 52W-Low, {len(tight_bases)} Tight Bases, "
        f"{len(pos_outliers)} Pos-Ausreisser, {len(neg_outliers)} Neg-Ausreisser -> {OUT_JSON}"
    )


if __name__ == "__main__":
    main()
