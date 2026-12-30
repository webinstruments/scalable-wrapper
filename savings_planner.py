import os
import subprocess
import json
import calendar
import re
import time
import shlex
from datetime import date


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Erforderliche Umgebungsvariable '{name}' ist nicht gesetzt oder leer.")
    return val


# Konfiguration
PORTFOLIO_ID = require_env("SCW_BROKER1")
MAX_REQUESTS_PER_MINUTE = 25

# Rate-Limit Tracking (Rolling Window von 60 Sekunden)
request_timestamps = []

def run_cli_with_rate_limit(command):
    now = time.time()
    # Entferne Timestamps, die älter als 60 Sekunden sind
    while request_timestamps and now - request_timestamps[0] >= 60:
        request_timestamps.pop(0)
    
    # Falls Limit erreicht: warten, bis der älteste Request älter als 60s ist
    if len(request_timestamps) >= MAX_REQUESTS_PER_MINUTE:
        wait_seconds = 60 - (now - request_timestamps[0]) + 1.0
        if wait_seconds > 0:
            print(f"Rate-Limit ({MAX_REQUESTS_PER_MINUTE}/Min) erreicht – pausiere für {wait_seconds:.1f} Sekunden...")
            time.sleep(wait_seconds)
            now = time.time()
            while request_timestamps and now - request_timestamps[0] >= 60:
                request_timestamps.pop(0)
    
    request_timestamps.append(time.time())
    result = subprocess.run(command, capture_output=True, text=True)
    
    # Prüfen ob die CLI selbst ein hartes Rate-Limit meldet
    combined_output = (result.stdout + "\n" + result.stderr).lower()
    if "rate limit" in combined_output or "too many requests" in combined_output or "429" in combined_output:
        raise RuntimeError("API Rate-Limit durch CLI gemeldet. Skript wird abgebrochen.")
    
    if result.returncode != 0:
        raise RuntimeError(f"CLI Fehler bei Befehl {' '.join(command)}:\n{result.stderr.strip() or result.stdout.strip()}")
        
    return result.stdout

def add_months(base_date, months):
    target_year = base_date.year + (base_date.month + months - 1) // 12
    target_month = (base_date.month + months - 1) % 12 + 1
    return target_year, target_month

# 1. Bestehende Sparpläne abrufen (zählt als 1. Request)
list_cmd = ["sc", "broker", "savings-plans", "--portfolio-id", PORTFOLIO_ID]
raw_json = run_cli_with_rate_limit(list_cmd)
data = json.loads(raw_json)

# 2. Datumsberechnungen
today = date.today()

# Filter-Enddatum: Ende des 2. Monats ab heute
end_year, end_month = add_months(today, 2)
last_day = calendar.monthrange(end_year, end_month)[1]
end_date = date(end_year, end_month, last_day)

# Ziel-Monat für neuen Sparplan: heute + 3 Monate (YYYY-MM)
ym_year, ym_month = add_months(today, 3)
target_year_month = f"{ym_year:04d}-{ym_month:02d}"

# 3. Treffer filtern
items = data.get("result", {}).get("items", [])
matching_isins = []

for item in items:
    if item.get("frequency") != "ANNUALLY":
        continue
    exec_date_str = item.get("next_execution_date")
    isin = item.get("isin")
    if exec_date_str and isin:
        exec_date = date.fromisoformat(exec_date_str)
        if today <= exec_date <= end_date:
            matching_isins.append((isin, item.get("name")))

print(f"Gefundene ISINs zum Verarbeiten: {len(matching_isins)} (Ziel-Monat: {target_year_month})")

# 4. 2-Step Verification für jede gefundene ISIN durchführen
for idx, (isin, name) in enumerate(matching_isins, start=1):
    print(f"\n[{idx}/{len(matching_isins)}] Verarbeite {isin} ({name})...")
    
    # Step 1: Cost Disclosure & command_template abrufen
    step1_cmd = [
        "sc", "broker", "savings-plans", "add",
        "--portfolio-id", PORTFOLIO_ID,
        "--isin", isin,
        "--amount", "1",
        "--year-month", target_year_month,
        "--day-of-month", "25",
        "--frequency", "annually"
    ]
    step1_out = run_cli_with_rate_limit(step1_cmd)
    
    # command_template aus stdout extrahieren
    match = re.search(r"command_template:\s*(.+)", step1_out)
    if not match:
        raise RuntimeError(f"Konnte 'command_template' für {isin} nicht im Output finden:\n{step1_out}")
    
    confirm_cmd_str = match.group(1).strip()
    confirm_cmd = shlex.split(confirm_cmd_str)
    
    # Step 2: Bestätigungsbefehl ausführen
    print(f"Bestätige: {confirm_cmd_str}")
    step2_out = run_cli_with_rate_limit(confirm_cmd)
    print(f"Erfolgreich angelegt für {isin}.")
