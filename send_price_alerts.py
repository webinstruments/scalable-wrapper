import json
from datetime import datetime

from loguru import logger

from common.send_utils import LOCAL_TZ, get_json_path, send_notification

JSON_FILE = get_json_path(__file__)


def main():
    today_str = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")

    with open(JSON_FILE, "r", encoding="utf-8") as f:
        entries = json.load(f)

    total_entries = len(entries)
    without_alerts = 0
    lt_2_alerts = 0
    gt_2_alerts = 0
    total_alerts_created = 0
    old_quote_price = 0

    for e in entries:
        alerts = e.get("alerts") or []
        alert_count = len(alerts)

        total_alerts_created += alert_count

        if alert_count == 0:
            without_alerts += 1
        if alert_count < 2:
            lt_2_alerts += 1
        elif alert_count > 2:
            gt_2_alerts += 1

        if e.get("quote_performance_date") != today_str:
            old_quote_price += 1

    message = (
        f"summary, {total_entries} entries, "
        f"{without_alerts} without alerts, "
        f"{lt_2_alerts} with <2 alerts, "
        f"{gt_2_alerts} with >2 alerts, "
        f"{total_alerts_created} alerts created, "
        f"{old_quote_price} with old quote price"
    )

    send_notification(__file__, "watchlist_summary", "Watchlist Summary", message)
    logger.info(f"Gesendet: {message}")


if __name__ == "__main__":
    main()
