# SUMMARY: CLI Scanner auf Basis von three_months Tageskerzen via sc broker candlesticks mit 30-Minuten File-Cache (scache/sw3_<isin> & scache/sw12_<isin>), SMA20/SMA50 Trend-Analyse, Slope, RVOL & Double-Top / Failed-Double-Top Erkennung.
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger
import numpy as np
from scipy.signal import find_peaks

from common.broker_utils import (
    get_candlesticks_cached,
    get_output_json_path,
    save_json,
)

WATCHLIST = sys.argv[1] if len(sys.argv) > 1 else "watchlist.txt"
OUT_JSON = get_output_json_path(__file__)
STALE_WARN_AGE_DAYS = 1  # Ab > 1 Tag gilt die Kerze als veraltet (stale)


def is_candles_stale(candles, warn_age_days=STALE_WARN_AGE_DAYS):
    if not candles:
        return True, -1
    last_candle = candles[-1]
    last_ts = (last_candle.get("end_time_utc") or last_candle.get("start_time_utc") or "")[:10]
    if not last_ts:
        return True, -1
    try:
        last_date = datetime.strptime(last_ts, "%Y-%m-%d").date()
        age_days = (datetime.now(timezone.utc).date() - last_date).days
        return age_days > warn_age_days, age_days
    except ValueError:
        return True, -1


def get_vols(ticker):
    if not ticker or not ticker.strip():
        return {}
    sym = ticker.strip().split()[0].upper()
    host = ".".join(["query1", "finance", "yahoo", "com"])
    url = f"https://{host}/v8/finance/chart/{sym}?range=3mo&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        time.sleep(0.5)
        with urllib.request.urlopen(req, timeout=10) as r:
            res = json.loads(r.read().decode())["chart"]["result"][0]
        ts, vs = res.get("timestamp", []), res["indicators"]["quote"][0].get("volume", [])
        vmap = {datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"): float(v) for t, v in zip(ts, vs) if t and v}
        logger.debug(f"[VOL-OK] Yahoo {sym}: {len(vmap)}d")
        return vmap
    except Exception as e:
        logger.warning(f"[VOL-FAIL] Yahoo {sym}: {e}")
        return {}


def get_macro(isin):
    d = get_candlesticks_cached(isin, "one_year")
    if not d:
        return None
    wcs = d.get("candlesticks", [])
    if len(wcs) < 40:
        return None
    stale, age_days = is_candles_stale(wcs)
    if stale:
        logger.warning(f"[SKIP-MACRO] {isin} (one_year): Kerzen veraltet ({age_days} Tage alt) – überspringe Macro-Berechnung.")
        return None
    wc, wh = np.array([float(x["close"]) for x in wcs]), np.array([float(x["high"]) for x in wcs])
    s200, h52, curr = float(np.mean(wc[-40:])), float(np.max(wh)), float(wc[-1])
    return {
        "sma200_proxy": round(s200, 2),
        "above_sma200": bool(curr >= s200),
        "dist_sma200_pct": round(((curr - s200) / s200) * 100.0, 2),
        "dist_52w_high_pct": round(((curr - h52) / h52) * 100.0, 2),
    }


def calc_rsi(c, p=14):
    d = np.diff(c)
    g, l = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    ag, al = np.zeros_like(c), np.zeros_like(c)
    ag[p], al[p] = np.mean(g[:p]), np.mean(l[:p])
    for i in range(p + 1, len(c)):
        ag[i], al[i] = (ag[i - 1] * (p - 1) + g[i - 1]) / p, (al[i - 1] * (p - 1) + l[i - 1]) / p
    rs = np.divide(ag, al, out=np.zeros_like(ag), where=al != 0)
    return 100.0 - (100.0 / (1.0 + rs))


def trend_setup(app, curr, s50, s50_rising, atr, h, l, macro, r_now):
    crv = lambda e, sl, tp: round(abs(tp - e) / abs(e - sl), 2) if abs(e - sl) > 0 else 0.0
    ab200 = macro["above_sma200"] if macro else True
    h20, h3m, l20, l3m = float(np.max(h[-20:])), float(np.max(h)), float(np.min(l[-20:])), float(np.min(l))

    if "Breaking Down" in app and ab200 and s50_rising:
        ent, sl = s50 + 0.2 * atr, float(np.min(l[-5:])) - 0.5 * atr
        tp2 = max(h3m, ent + 2.5 * atr)
        tp1 = round((ent + tp2) / 2.0, 2) if tp2 > ent + 2.0 * atr else tp2
        fit = "OPTIMAL (35-50)" if 35 <= r_now <= 50 else "CHECK_RSI"
        return {"dir": "LONG (Reclaim)", "entry": round(ent, 2), "sl": round(sl, 2), "tp": round(tp1, 2), "tp2_3m": round(tp2, 2), "crv": crv(ent, sl, tp1), "crv_max": crv(ent, sl, tp2), "rsi_fit": fit}

    if "Testing Support" in app and ab200 and s50_rising:
        ent, sl = float(h[-1]) + 0.1 * atr, s50 - 0.8 * atr
        tp2 = max(h3m, ent + 2.5 * atr)
        tp1 = round((ent + tp2) / 2.0, 2) if tp2 > ent + 2.0 * atr else tp2
        fit = "OPTIMAL (40-55)" if 40 <= r_now <= 55 else "CHECK_RSI"
        return {"dir": "LONG (Bounce)", "entry": round(ent, 2), "sl": round(sl, 2), "tp": round(tp1, 2), "tp2_3m": round(tp2, 2), "crv": crv(ent, sl, tp1), "crv_max": crv(ent, sl, tp2), "rsi_fit": fit}

    if "Reclaim / Breakout" in app and ab200 and s50_rising:
        ent, sl = curr, s50 - 0.8 * atr
        tp2 = max(h3m, ent + 2.5 * atr)
        tp1 = round((ent + tp2) / 2.0, 2) if tp2 > ent + 2.0 * atr else tp2
        fit = "OVERBOUGHT (>68)" if r_now > 68 else ("OPTIMAL (50-65)" if 50 <= r_now <= 65 else "NEUTRAL (<50)")
        return {"dir": "LONG (Breakout)", "entry": round(ent, 2), "sl": round(sl, 2), "tp": round(tp1, 2), "tp2_3m": round(tp2, 2), "crv": crv(ent, sl, tp1), "crv_max": crv(ent, sl, tp2), "rsi_fit": fit}

    if "Testing Resistance" in app and macro and not ab200 and not s50_rising:
        ent, sl = float(np.min(l[-3:])) - 0.1 * atr, s50 + 0.6 * atr
        tp1, tp2 = min(l20, ent - 1.5 * atr), min(l3m, ent - 2.5 * atr)
        fit = "OPTIMAL (48-62)" if 48 <= r_now <= 62 else "CHECK_RSI"
        return {"dir": "SHORT (Rejection)", "entry": round(ent, 2), "sl": round(sl, 2), "tp": round(tp1, 2), "tp2_3m": round(tp2, 2), "crv": crv(ent, sl, tp1), "crv_max": crv(ent, sl, tp2), "rsi_fit": fit}

    return None

def analyze(isin, name, candles, is_stale=False):
    if len(candles) < 50:
        return None, None, None, False
    c = np.array([float(x["close"]) for x in candles])
    asset, curr = (f"{isin} ({name})" if name else isin), float(c[-1])

    rsi = calc_rsi(c)
    r_now = float(rsi[-1])
    rsi_hit = (
        {
            "asset": asset,
            "rsi": round(r_now, 1),
            "state": "WEAK (<32)" if r_now < 32 else "STRONG (>68)",
            "close": round(curr, 2),
            "is_stale": is_stale,
        }
        if (r_now < 32 or r_now > 68)
        else None
    )

    if is_stale:
        return None, rsi_hit, None, False

    o = np.array([float(x["open"]) for x in candles])
    h = np.array([float(x["high"]) for x in candles])
    l = np.array([float(x["low"]) for x in candles])
    dates = [x["start_time_utc"][:10] for x in candles]
    atr = float(np.mean(np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))[-14:]))

    vmap_cache = None

    def get_rvol():
        nonlocal vmap_cache
        if vmap_cache is None:
            vmap_cache = get_vols(name)
        vols = np.array([vmap_cache.get(d, 0.0) for d in dates])
        has_v = np.count_nonzero(vols) >= 15
        avg10 = float(np.mean(vols[-11:-1])) if has_v and len(vols) >= 11 else 0.0
        rv = round(float(vols[-1]) / avg10, 2) if avg10 > 0 else None
        return vols, has_v, rv

    s20, s50 = float(np.mean(c[-20:])), float(np.mean(c[-50:]))
    s50_p = float(np.mean(c[-60:-10])) if len(c) >= 60 else s50
    s50_rising = bool(s50 > s50_p)
    s50_slope_pct = round(((s50 - s50_p) / s50_p) * 100.0, 2) if s50_p > 0 else 0.0

    trend_hit, macro = None, None
    if s20 > s50 or (s50_rising and curr >= s50):
        d50 = ((curr - s50) / s50) * 100.0
        edge = abs(d50) <= 3.5 or curr < s50
        if edge:
            macro = get_macro(isin)
        fa = float(c[-6]) >= (float(np.mean(c[-55:-5])) if len(c) >= 55 else s50)
        app = ("FROM ABOVE -> Testing Support" if curr >= s50 else "FROM ABOVE -> Breaking Down (Shakeout)") if fa else ("FROM BELOW -> Reclaim / Breakout" if curr >= s50 else "FROM BELOW -> Testing Resistance")
        tt = ("UPTREND (20>50)" if s20 > s50 else "PULLBACK (SMA50 steigt)") + (f" | {chr(62)}SMA200" if (macro and macro["above_sma200"]) else (" | BEAR-RALLY (<SMA200)" if macro else ""))
        setup = trend_setup(app, curr, s50, s50_rising, atr, h, l, macro, r_now) if (edge and atr > 0) else None
        if setup and setup["crv"] >= 1.2:
            _, _, rv = get_rvol()
            setup["rvol"] = rv
            if rv is not None:
                if "Breakout" in setup["dir"] or "Reclaim" in setup["dir"]:
                    setup["vol_check"] = "STRONG_VOL (>=1.1x)" if rv >= 1.1 else "LOW_VOL (<1.1x)"
                else:
                    setup["vol_check"] = "QUIET_PULLBACK (<1.0x)" if rv < 1.0 else "HIGH_VOL (>=1.0x)"
        trend_hit = {
            "asset": asset,
            "trend_type": tt,
            "rsi": round(r_now, 1),
            "atr": round(atr, 2),
            "atr_pct": round((atr / curr) * 100.0, 2),
            "approach": app,
            "state": "ABOVE SMA50" if curr >= s50 else "UNDER SMA50",
            "sma50_rising": s50_rising,
            "sma50_slope_pct": s50_slope_pct,
            "close": round(curr, 2),
            "sma20": round(s20, 2),
            "sma50": round(s50, 2),
            "dist_sma50_pct": round(d50, 2),
            "trade_setup": setup,
            "macro_1y": macro,
        }

    if atr <= 0:
        return None, rsi_hit, trend_hit, False
    peaks, _ = find_peaks(h, distance=8, prominence=1.2 * atr)
    if len(peaks) < 2:
        return None, rsi_hit, trend_hit, False
    p1, p2 = peaks[-2], peaks[-1]
    h1, h2, res = float(h[p1]), float(h[p2]), float(max(h[p1], h[p2]))
    if not (8 <= (p2 - p1) <= 45) or p1 < 10:
        return None, rsi_hit, trend_hit, False

    rally, diff, neck = h1 - float(np.min(l[max(0, p1 - 25):p1])), abs(h1 - h2), float(np.min(l[p1:p2 + 1]))
    drop = min(h1, h2) - neck
    if rally < 2.5 * atr or c[p1] <= float(np.mean(c[max(0, p1 - 30):p1])) or diff > 0.6 * atr or drop < 2.0 * atr:
        return None, rsi_hit, trend_hit, False
    if curr < neck - 1.5 * atr or curr > res + 0.5 * atr:
        return None, rsi_hit, trend_hit, False

    vols, has_v, rvol = get_rvol()
    if macro is None:
        macro = get_macro(isin)
    crv = lambda e, sl, tp: round(abs(tp - e) / abs(e - sl), 2) if abs(e - sl) > 0 else 0.0

    days_p2 = len(candles) - 1 - p2
    if days_p2 >= 3:
        p_low, p_rng = float(np.min(l[p2 + 1:])), float(np.max(h[p2 + 1:]) - np.min(l[p2 + 1:]))
        if (p_low > neck + 0.5 * drop and p_rng <= 2.2 * atr) and (curr <= res + 0.5 * atr):
            sc = 45.0 + max(0, 20 * (1 - diff / (0.6 * atr))) + (15 if p_rng <= 1.5 * atr else 0) + (10 if (rvol and rvol >= 1.2 and curr > res) else 0) + (10 if curr > res else 5)
            sl, tp, ent = p_low - 0.5 * atr, res + drop, (curr if curr > res else res)
            cv = crv(ent, sl, tp)
            if sc < 50 or cv < 1.2:
                logger.debug(f"[DROP-LONG] Score={sc:.1f} CRV={cv}")
                return None, rsi_hit, trend_hit, True
            return {
                "asset": asset,
                "dir": "LONG",
                "rsi": round(r_now, 1),
                "atr": round(atr, 2),
                "atr_pct": round((atr / curr) * 100.0, 2),
                "score": round(min(100.0, sc), 1),
                "crv": cv,
                "rvol": rvol,
                "status": "LONG BESTÄTIGT" if curr > res else "LONG WATCHLIST",
                "close": round(curr, 2),
                "entry": round(ent, 2),
                "sl": round(sl, 2),
                "tp": round(tp, 2),
                "macro_1y": macro,
            }, rsi_hit, trend_hit, True

    sc = max(0, 25 * (1 - diff / (0.6 * atr))) + min(20, ((drop / atr) / 4.0) * 20)
    sigs = [f"Rally+{rally/atr:.1f}ATR"]
    if rsi[p2] < rsi[p1] - 1.5:
        sc += 15
        sigs.append(f"RSI-Div({rsi[p1]:.0f}->{rsi[p2]:.0f})")
    if (h[p2] - l[p2]) > 0 and (h[p2] - max(o[p2], c[p2])) / (h[p2] - l[p2]) > 0.4:
        sc += 10
        sigs.append("UpperWick")
    if has_v and 0 < vols[p2] < vols[p1]:
        sc += 10
        sigs.append(f"Vol-{round((1-vols[p2]/vols[p1])*100)}%")
    if rvol and rvol >= 1.2 and curr < neck:
        sc += 10
        sigs.append(f"RVOL:{rvol}x")
    if macro and macro["dist_52w_high_pct"] >= -5.0:
        sigs.append(f"52W-Hoch:{macro['dist_52w_high_pct']}%")

    sl, tp, dist = res + 0.5 * atr, neck - drop, (curr - neck) / atr
    if curr < neck:
        ent, st, sc = curr, ("SHORT BESTÄTIGT (Frisch)" if abs(dist) <= 1.0 else "SHORT BESTÄTIGT (Spät)"), sc + (10 if abs(dist) <= 1.0 else 3)
    else:
        ent, st, sc = neck, ("SHORT WATCHLIST" if dist <= 0.75 else "SHORT POTENZIELL"), sc + (8 if dist <= 0.75 else 3)

    cv = crv(ent, sl, tp)
    if sc < 50 or cv < 1.2:
        logger.debug(f"[DROP-SHORT] Score={sc:.1f} CRV={cv} P1={h1:.2f} P2={h2:.2f} Neck={neck:.2f}")
        return None, rsi_hit, trend_hit, True
    return {
        "asset": asset,
        "dir": "SHORT",
        "rsi": round(r_now, 1),
        "atr": round(atr, 2),
        "atr_pct": round((atr / curr) * 100.0, 2),
        "score": round(min(100.0, sc), 1),
        "crv": cv,
        "rvol": rvol,
        "status": st,
        "p1": f"{h1:.2f}({dates[p1]})",
        "p2": f"{h2:.2f}({dates[p2]})",
        "close": round(curr, 2),
        "entry": round(ent, 2),
        "sl": round(sl, 2),
        "tp": round(tp, 2),
        "signals": sigs,
        "macro_1y": macro,
    }, rsi_hit, trend_hit, True


def main():
    p = Path(WATCHLIST)
    if not p.exists():
        logger.error(f"{WATCHLIST} fehlt")
        sys.exit(1)
    items = [(s.split(maxsplit=1)[0], s.split(maxsplit=1)[1] if len(s.split(maxsplit=1)) > 1 else "") for l in p.read_text(encoding="utf-8").splitlines() if (s := l.strip()) and not s.startswith("#")]
    logger.info(f"Scanne {len(items)} Assets (3M Daily + Lazy 1Y Weekly + 30m File-Cache)...")
    pats, rsis, trends = [], [], []
    for i, (isin, name) in enumerate(items, 1):
        logger.info(f"[{i}/{len(items)}] {isin} {name}")
        d = get_candlesticks_cached(isin, "three_months")
        if not d:
            continue
        candles = d.get("candlesticks", [])
        stale, age_days = is_candles_stale(candles)
        if stale:
            logger.warning(f"  -> [STALE: {age_days}d] Berechne nur RSI (Trend/Pattern übersprungen).")

        m, r, t, dropped = analyze(isin, name, candles, is_stale=stale)
        if m:
            pats.append(m)
            logger.info(f"  -> [PATTERN] {m['dir']} Score={m['score']} CRV={m['crv']} ({m['status']})")
        if r:
            rsis.append(r)
            stale_tag = " [STALE]" if stale else ""
            logger.info(f"  -> [RSI] {r['state']} RSI={r['rsi']} @ {r['close']}{stale_tag}")
        if t:
            trends.append(t)
            stxt = f" | {t['trade_setup']['dir']} Entry={t['trade_setup']['entry']} SL={t['trade_setup']['sl']} TP={t['trade_setup']['tp']} (CRV {t['trade_setup']['crv']} | RVOL {t['trade_setup'].get('rvol')})" if t['trade_setup'] else ""
            logger.info(f"  -> [TREND] {t['approach']} | SMA50:{t['dist_sma50_pct']:+.1f}% (Slope:{t['sma50_slope_pct']:+.2f}%){stxt}")
        if not m and not r and not t and not dropped and not stale:
            logger.info("  -> [INFO] Unauffaellig.")

    pats.sort(key=lambda x: x["score"], reverse=True)
    rsis.sort(key=lambda x: abs(x["rsi"] - 50.0), reverse=True)
    trends.sort(key=lambda x: abs(x["dist_sma50_pct"]))
    save_json(OUT_JSON, {"double_tops": pats, "rsi_extremes": rsis, "uptrends": trends})
    logger.info(f"[DONE] {len(pats)} Muster, {len(rsis)} RSI & {len(trends)} Trends -> {OUT_JSON}")


if __name__ == "__main__":
    main()
