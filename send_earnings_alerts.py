import json
from datetime import datetime, timezone
from common.send_utils import LOCAL_TZ, get_json_path, send_notification

JSON_FILE = get_json_path(__file__)


def convert_to_local_time(date_str: str, utc_str: str) -> str:
    if not date_str or not utc_str:
        return "--:--"
    dt_utc = datetime.strptime(f"{date_str} {utc_str}", "%Y-%m-%d %H:%M").replace(
        tzinfo=timezone.utc
    )
    return dt_utc.astimezone(LOCAL_TZ).strftime("%H:%M")


def main():
    with open(JSON_FILE, "r", encoding="utf-8") as f:
        entries = json.load(f)

    for i, entry in enumerate(entries):
        name = entry.get("name", "Unbekannt")
        local_time = convert_to_local_time(
            entry.get("date", ""), entry.get("utc", "")
        )
        alert_count = len(entry.get("alerts", []))

        message = f"e {name} {local_time} {alert_count}"

        send_notification(__file__, f"earnings_{i}", "Earnings", message)
        print(f"Gesendet: {message}")


if __name__ == "__main__":
    main()
