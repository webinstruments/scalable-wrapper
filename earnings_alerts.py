import json
import sys
import urllib.request
from datetime import datetime, timezone

from loguru import logger

from common.broker_utils import (
    ALERTS_PORTFOLIO_ID,
    WATCHLIST_PORTFOLIO_ID,
    add_price_alert,
    get_output_json_path,
    parse_res,
    run_cli,
    save_json,
)

ALERT_OFFSETS = [0.05, -0.05]
OUTPUT_JSON = get_output_json_path(__file__)
MIN_MCAP = 1_000_000_000
MIN_VOL_10D = 700_000
TIME_MAP = {-1: "BMO", 0: "INTRADAY", 1: "AMC", None: "UNSPEC (EU)"}


def get_date():
    if len(sys.argv) > 1 and sys.argv[1].strip():
        d = sys.argv[1].strip()
        datetime.strptime(d, "%Y-%m-%d")
        return d
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def fetch_earnings(date_str):
    ts0 = int(datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    ts1 = ts0 + 86399
    url = "https://" + ".".join(["scanner", "tradingview", "com"]) + "/global/scan"
    payload = {
        "filter": [
            {"left": "earnings_release_date", "operation": "in_range", "right": [ts0, ts1]},
            {"left": "market_cap_basic", "operation": "greater", "right": MIN_MCAP},
            {"left": "average_volume_10d_calc", "operation": "egreater", "right": MIN_VOL_10D},
            {"left": "exchange", "operation": "in_range", "right": [
                "NASDAQ", "NYSE", "AMEX", "XETR", "FWB", "EURONEXT", "LSE", "SIX", "MIL", "BME", "VIE", "OMXSTO", "OMXCOP", "OMXHEX"
            ]}
        ],
        "options": {"lang": "en"},
        "symbols": {"query": {"types": ["stock"]}, "tickers": []},
        "columns": ["isin", "description", "earnings_release_date", "earnings_release_time", "market_cap_basic", "average_volume_10d_calc"],
        "sort": {"sortBy": "average_volume_10d_calc", "sortOrder": "desc"},
        "range": [0, 1000]
    }
    logger.info(f"Suche Earnings fuer {date_str} | URL: {url}")
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json", "Origin": "https://tradingview.com"})
    with urllib.request.urlopen(req) as resp:
        rows = json.loads(resp.read().decode()).get("data", [])

    seen_isin, seen_name, out = set(), set(), []
    for item in rows:
        isin, desc, ts, rtime, mcap, vol = item.get("d", [])
        norm = (desc or "").strip().lower()
        if rtime == 1 or not isin or isin in seen_isin or (norm and norm in seen_name):
            continue
        seen_isin.add(isin)
        if norm:
            seen_name.add(norm)
        utc_t = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M") if ts else "-"
        out.append({"isin": isin, "name": desc or "Unbekannt", "session": TIME_MAP.get(rtime, str(rtime)), "utc": utc_t, "vol_k": round((vol or 0) / 1000)})
    logger.info(f"Gefundene Kandidaten (ohne AMC, distinct): {len(out)}")
    return out


def main():
    date_str = get_date()
    candidates = fetch_earnings(date_str)
    results = []
    with_alerts_count = 0

    for i, c in enumerate(candidates, 1):
        isin = c["isin"]
        logger.info(f"[{i}/{len(candidates)}] {isin} | {c['name']} ({c['session']}, {c['utc']} UTC, Vol={c['vol_k']}k)")

        entry = {
            "date": date_str,
            "session": c["session"],
            "utc": c["utc"],
            "isin": isin,
            "name": c["name"],
            "prev_close": None,
            "alerts": []
        }

        raw_q = run_cli(["sc", "broker", "quote", "--portfolio-id", WATCHLIST_PORTFOLIO_ID, "--isin", isin])
        if raw_q:
            q = parse_res(raw_q)
            if q.get("name"):
                entry["name"] = q.get("name")
            mid, curr = q.get("quote_mid_price"), q.get("quote_currency", "EUR")
            perf = next((p.get("performance") for p in q.get("quote_performances", []) if p.get("timeframe") == "INTRADAY"), None)

            if mid is not None and perf is not None and (1 + perf) != 0:
                prev = mid / (1 + perf)
                entry["prev_close"] = round(prev, 4)
                logger.info(f"[QUOTE] Aktuell={mid:.4f} {curr} | Intraday={perf*100:+.2f}% | Vortag={prev:.4f} {curr}")

                for off in ALERT_OFFSETS:
                    tp = round(prev * (1 + off), 4)
                    _, aid, direction = add_price_alert(isin, tp, ALERTS_PORTFOLIO_ID)
                    logger.info(f"[ALERT] {off*100:+.1f}% ({direction}) @ {tp:.4f} {curr} | id: {aid}")
                    entry["alerts"].append({"offset": off, "target": tp, "alert_id": aid, "direction": direction})
                with_alerts_count += 1
            else:
                logger.info("Keine Intraday-Daten (Eintrag wird ohne Alerts gespeichert).")
        else:
            logger.info("Kein Quote abrufbar (Eintrag wird ohne Alerts gespeichert).")

        results.append(entry)
        save_json(OUTPUT_JSON, results)

    logger.info(f"[DONE] {len(results)}/{len(candidates)} gespeichert ({with_alerts_count} mit Alerts) -> {OUTPUT_JSON}")


if __name__ == "__main__":
    main()
