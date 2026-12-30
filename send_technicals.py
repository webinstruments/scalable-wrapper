# SUMMARY: Schreibt Double Top Muster, SMA50 Trend Setups und RSI Extremwerte ins snoti-Logfile und sendet eine kompakte Summary-Notification.
import json
from pathlib import Path

from loguru import logger

from common.send_utils import get_json_path, log_notification, send_notification

JSON_FILE = get_json_path(__file__)
MIN_TREND_CRV = 1.2


def extract_ticker(asset_str: str) -> str:
    if "(" in asset_str and asset_str.endswith(")"):
        return asset_str.split("(", 1)[1][:-1].strip()
    return asset_str.strip()


def fmt_atr(item: dict) -> str:
    if item.get("atr") is None:
        return ""
    pct = f" ({item['atr_pct']}%)" if item.get("atr_pct") is not None else ""
    return f" | ATR:{item['atr']}{pct}"


def main():
    path = Path(JSON_FILE)
    if not path.exists():
        logger.error(f"{JSON_FILE} nicht gefunden.")
        return

    data = json.loads(path.read_text(encoding="utf-8"))
    patterns = data.get("double_tops") or []
    rsi_items = data.get("rsi_extremes") or []
    uptrends = data.get("uptrends") or []

    pat_lines = []
    for p in patterns:
        t = extract_ticker(p["asset"])
        rsi_s = f" | RSI:{p['rsi']:.0f}" if p.get("rsi") is not None else ""
        pat_lines.append(
            f"• {p['dir']} {t} (Sc:{p['score']:.0f} | CRV:{p['crv']}) - {p['status']}{rsi_s}{fmt_atr(p)}\n"
            f"  Kurs:{p['close']} | IN:{p['entry']} | SL:{p['sl']} | TP:{p['tp']}"
        )
    if pat_lines:
        title = f"Double Tops ({len(pat_lines)})"
        content = "\n".join(pat_lines)
        log_notification(__file__, title, content)
        logger.info(f"[dt_patterns] {title}\n{content}")

    trend_lines = []
    for u in uptrends:
        s = u.get("trade_setup")
        if not s or s.get("crv", 0) < MIN_TREND_CRV:
            continue
        t = extract_ticker(u["asset"])
        rsi_s = f" | RSI:{u['rsi']:.0f}" if u.get("rsi") is not None else ""
        rvol_s = f" | RVOL:{s['rvol']}x" if s.get("rvol") is not None else ""
        trend_lines.append(
            f"• {s['dir']}: {t} (CRV:{s['crv']}) - {u['approach']}{rsi_s}{rvol_s}{fmt_atr(u)}\n"
            f"  Kurs:{u['close']} | IN:{s['entry']} | SL:{s['sl']} | TP:{s['tp']}"
        )
    if trend_lines:
        title = f"SMA50 Setups ({len(trend_lines)})"
        content = "\n".join(trend_lines)
        log_notification(__file__, title, content)
        logger.info(f"[dt_trends] {title}\n{content}")

    weak_rsi = [f"{extract_ticker(r['asset'])} ({r['rsi']} @ {r['close']})" for r in rsi_items if r["rsi"] < 32]
    strong_rsi = [f"{extract_ticker(r['asset'])} ({r['rsi']} @ {r['close']})" for r in rsi_items if r["rsi"] >= 32]

    if weak_rsi:
        title = f"RSI WEAK ({len(weak_rsi)})"
        content = "\n".join(weak_rsi)
        log_notification(__file__, title, content)
        logger.info(f"[dt_rsi_weak] {title}\n{content}")

    if strong_rsi:
        title = f"RSI STRONG ({len(strong_rsi)})"
        content = "\n".join(strong_rsi)
        log_notification(__file__, title, content)
        logger.info(f"[dt_rsi_strong] {title}\n{content}")

    summary = (
        f"Technicals, {len(pat_lines)} double tops, "
        f"{len(trend_lines)} sma50 setups, "
        f"{len(weak_rsi)} rsi weak, "
        f"{len(strong_rsi)} rsi strong"
    )
    send_notification(__file__, "technicals_summary", "Technicals", summary, log_content=False)
    logger.info(f"[DONE] {summary}")


if __name__ == "__main__":
    main()
