import json
from pathlib import Path
from typing import Optional

from loguru import logger

from common.send_utils import get_json_path, log_notification, send_notification

JSON_FILE = get_json_path(__file__)
BENCHMARK_ISIN = "IE00B53SZB19"


def fmt_perf(pct, mult) -> str:
    if pct is None:
        return "n/a"
    if mult is not None and abs(mult) > 0:
        exp_pct = abs(pct / mult)
        return f"{pct:+.1f}% ({exp_pct:.1f}%)"
    return f"{pct:+.1f}%"


def fmt_strategy(s: Optional[dict]) -> str:
    if not s:
        return ""
    return (
        f"\n  -> {s['setup']} | IN:{s['entry']} | SL:{s['sl']} | TP:{s['tp']} (CRV:{s['crv']})\n"
        f"     Strategie: {s['rule']}"
    )


def format_outlier(h: dict) -> str:
    name = h.get("name") or h.get("isin", "Unbekannt")
    p1w = fmt_perf(h.get("perf_1w_pct"), h.get("atr_mult_1w"))
    p1m = fmt_perf(h.get("perf_1m_pct"), h.get("atr_mult_1m"))
    return f"• {name} | 1W: {p1w} | 1M: {p1m}"


def format_index_info(h: dict) -> str:
    name = h.get("name") or h.get("symbol", "Unbekannt")
    close = h.get("close", 0.0)
    dist_high = h.get("dist_from_high_pct", 0.0)
    dist_low = h.get("dist_from_low_pct", 0.0)
    high = h.get("high_52w", 0.0)
    low = h.get("low_52w", 0.0)
    return (
        f"• {name}: {close:.2f} | "
        f"52W-High: {dist_high:+.2f}% ({high:.2f}) | "
        f"52W-Low: {dist_low:+.2f}% ({low:.2f})"
    )


def format_low(h: dict) -> str:
    name = h.get("name") or h.get("isin", "Unbekannt")
    curr = h.get("currency", "EUR")
    dist = h.get("dist_from_low_pct", 0.0)
    close = h.get("close", 0.0)
    low = h.get("low_52w", 0.0)
    strat = fmt_strategy(h.get("strategy"))
    return f"• {name}: +{dist:.2f}% (Kurs:{close:.2f} | 52W-Low:{low:.2f} {curr}){strat}"


def format_tight_base(h: dict) -> str:
    name = h.get("name") or h.get("isin", "Unbekannt")
    curr = h.get("currency", "EUR")
    dist_h = h.get("dist_from_high_pct", 0.0)
    ratio = h.get("atr_contraction", 0.0)
    close = h.get("close", 0.0)
    high = h.get("high_52w", 0.0)
    strat = fmt_strategy(h.get("strategy"))
    return f"• {name}: {dist_h:+.2f}% v.High (Kurs:{close:.2f} | 52W-High:{high:.2f} {curr} | VCP:{ratio:.2f}x){strat}"


def format_atr_row(h: dict) -> str:
    name = h.get("name") or h.get("isin", "Unbekannt")
    atr_14d = h.get("atr_14d_pct", 0.0)
    atr_1m = h.get("atr_1m_pct", 0.0)
    return f"{name} - {atr_14d:.2f}% - {atr_1m:.2f}%"


def main() -> None:
    path = Path(JSON_FILE)
    if not path.exists():
        logger.error(f"{JSON_FILE} nicht gefunden.")
        return

    data = json.loads(path.read_text(encoding="utf-8"))
    benchmark = data.get("benchmark")
    index_info_hits = data.get("index_infos") or []
    all_atr = data.get("all_atr") or []

    pos_hits = [
        h for h in (data.get("pos_outliers") or [])
        if h.get("rating_1w") == "SEHR STARK" or h.get("rating_1m") == "SEHR STARK"
    ]
    neg_hits = [
        h for h in (data.get("neg_outliers") or [])
        if h.get("rating_1w") == "SEHR SCHWACH" or h.get("rating_1m") == "SEHR SCHWACH"
    ]
    near_low_hits = data.get("near_low") or []
    tight_base_hits = data.get("tight_bases") or []

    bench_summary = ""
    if benchmark:
        log_notification(__file__, "Benchmark", format_outlier(benchmark))
        b1w = f"{benchmark['perf_1w_pct']:+.1f}%" if benchmark.get("perf_1w_pct") is not None else "n/a"
        b1m = f"{benchmark['perf_1m_pct']:+.1f}%" if benchmark.get("perf_1m_pct") is not None else "n/a"
        bench_summary = f" | NDX: {b1w} (1W), {b1m} (1M)"

    if index_info_hits:
        lines = [format_index_info(h) for h in index_info_hits]
        log_notification(__file__, f"Index Infos ({len(lines)})", "\n".join(lines))

    if tight_base_hits:
        lines = [format_tight_base(h) for h in tight_base_hits]
        log_notification(__file__, f"Tight Bases / VCP ({len(lines)})", "\n".join(lines))

    if pos_hits:
        lines = [format_outlier(h) for h in pos_hits]
        log_notification(__file__, f"Outlier Sehr Stark (+) ({len(lines)})", "\n".join(lines))

    if neg_hits:
        lines = [format_outlier(h) for h in neg_hits]
        log_notification(__file__, f"Outlier Sehr Schwach (-) ({len(lines)})", "\n".join(lines))

    if near_low_hits:
        lines = [format_low(h) for h in near_low_hits]
        log_notification(__file__, f"52W Lows ({len(lines)})", "\n".join(lines))

    if all_atr:
        atr_lines = [format_atr_row(h) for h in all_atr]
        log_notification("atr", f"ATR ({len(atr_lines)})", "\n".join(atr_lines))

    summary = (
        f"Movers, {len(near_low_hits)} 52w lows, "
        f"{len(tight_base_hits)} tight bases, "
        f"{len(pos_hits)} strong, {len(neg_hits)} weak{bench_summary}"
    )
    send_notification(__file__, "market_movers_summary", "Market Movers", summary, log_content=False)
    logger.info(f"[DONE] {summary}")


if __name__ == "__main__":
    main()
