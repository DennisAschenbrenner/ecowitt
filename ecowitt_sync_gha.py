import csv
from datetime import datetime, timedelta
import os
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import requests

# ==========================================
# 1. DEINE ZUGANGSDATEN & PARAMETER EINTRAGEN
# ==========================================
APPLICATION_KEY = os.environ.get("APPLICATION_KEY")
API_KEY = os.environ.get("API_KEY")
MAC_ADRESSE = os.environ.get("MAC_ADRESSE")
TOKEN = os.environ.get("TOKEN")
URL = os.environ.get("URL")
url = os.environ.get("URL_ECOWITT")

# Ordner der .py-Datei automatisch ermitteln
ORDNER = (
    os.path.dirname(os.path.abspath(__file__))
    if "__file__" in locals()
    else os.getcwd()
)
CSV_DATEINAME = os.path.join(ORDNER, "ecowitt_wind_10min.csv")
STATUS_DATEI = os.path.join(ORDNER, "letzter_upload.txt")
LOG_DATEI = os.path.join(ORDNER, "sync.log")


def log(nachricht):
    zeit = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    zeile = f"[{zeit}] {nachricht}"
    print(zeile)
    with open(LOG_DATEI, "a", encoding="utf-8") as lf:
        lf.write(zeile + "\n")


# ==========================================
# 2. API-ABRUF (AKTUELLER TAG AB 00:00 UHR IN m/s & W/m²)
# ==========================================
jetzt = datetime.now(ZoneInfo("Europe/Berlin"))
start_zeit = jetzt.replace(hour=0, minute=0, second=0, microsecond=0)

# Kurz nach Mitternacht (00:00 - 00:15) auch den Vortag mitnehmen,
# damit das letzte 10-Minuten-Intervall (23:50 - 00:00) komplett (2x 5min) vorliegt
if jetzt.hour == 0 and jetzt.minute <= 15:
    start_zeit = start_zeit - timedelta(days=1)

params = {
    "application_key": APPLICATION_KEY,
    "api_key": API_KEY,
    "mac": MAC_ADRESSE,
    "start_date": start_zeit.strftime("%Y-%m-%d %H:%M:%S"),
    "end_date": jetzt.strftime("%Y-%m-%d %H:%M:%S"),
    "cycle_type": "5min",
    "call_back": "wind,solar_and_uvi",
    "wind_speed_unitid": 6,         # 6 = m/s
    "solar_irradiance_unitid": 16,  # 16 = W/m²
}

try:
    response = requests.get(
        url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=20
    )
    daten = response.json()
except Exception as e:
    log(f"Fehler beim Ecowitt-Abruf: {e}")
    exit()

if daten.get("code") != 0:
    log(f"API-Fehler ({daten.get('code')}): {daten.get('msg')}")
    exit()

data_root = daten.get("data", {})
wind_data = data_root.get("wind", {})
solar_data = data_root.get("solar_and_uvi", {})

if not wind_data:
    log("Keine Winddaten für diesen Zeitraum gefunden.")
    exit()

# ==========================================
# 3. IN DATAFRAME LADEN & 10-MIN-AGGREGATION
# ==========================================
df_dict = {}

# Winddaten auslesen
for sensor_name, sensor_info in wind_data.items():
    if isinstance(sensor_info, dict) and "list" in sensor_info:
        serie = pd.Series(
            {int(ts): float(val) for ts, val in sensor_info["list"].items()}
        )
        df_dict[sensor_name] = serie

# Solardaten auslesen
if isinstance(solar_data.get("solar"), dict) and "list" in solar_data["solar"]:
    df_dict["solar"] = pd.Series(
        {int(ts): float(val) for ts, val in solar_data["solar"]["list"].items()}
    )

df = pd.DataFrame(df_dict)
df.index = pd.to_datetime(df.index, unit="s", utc=True).tz_convert(
    "Europe/Berlin"
)
df = df.sort_index()


def circular_mean_deg(angles):
    angles = angles.dropna()
    if len(angles) == 0:
        return np.nan
    rad = np.deg2rad(angles)
    mean_angle = np.rad2deg(np.arctan2(np.mean(np.sin(rad)), np.mean(np.cos(rad))))
    return round(mean_angle % 360, 1)


agg_regeln = {}
for col in df.columns:
    if "gust" in col or "max" in col:
        agg_regeln[col] = "max"
    elif "direction" in col:
        agg_regeln[col] = circular_mean_deg
    else:
        agg_regeln[col] = "mean"

resampler = df.resample("10min", label="right", closed="left")
df_10min = resampler.agg(agg_regeln)
anzahl_5min = resampler.count()

# Nur 10-Minuten-Intervalle behalten, in denen mindestens 2x 5-Min-Werte vorliegen
df_10min = df_10min[(anzahl_5min >= 2).all(axis=1)]

if df_10min.empty:
    log(
        "Noch kein vollständiges 10-Minuten-Intervall (2x 5min) vorhanden – warte"
        " auf nächsten Lauf."
    )
    exit()

for col in df_10min.columns:
    if "direction" not in col:
        df_10min[col] = df_10min[col].round(2)

df_10min.index = df_10min.index.strftime("%Y-%m-%d %H:%M:%S")
df_10min.index.name = "timestamp"
df_neu = df_10min.reset_index()

# ==========================================
# 4. LOKALE CSV ERWEITERN & SPEICHERN
# ==========================================
if os.path.exists(CSV_DATEINAME):
    df_alt = pd.read_csv(CSV_DATEINAME, sep=";", encoding="utf-8-sig")
    df_gesamt = pd.concat([df_alt, df_neu], ignore_index=True)
    df_gesamt = df_gesamt.drop_duplicates(subset=["timestamp"], keep="last")
    df_gesamt = df_gesamt.sort_values(by="timestamp").reset_index(drop=True)
else:
    df_gesamt = df_neu

# Sicherstellen, dass die Spalte 'solar' existiert und ganz rechts steht
if "solar" not in df_gesamt.columns:
    df_gesamt["solar"] = np.nan

spalten_reihenfolge = [col for col in df_gesamt.columns if col != "solar"] + ["solar"]
df_gesamt = df_gesamt[spalten_reihenfolge]

df_gesamt.to_csv(CSV_DATEINAME, sep=";", index=False, encoding="utf-8-sig")

# ==========================================
# 5. PER HTTP POST AUF DEN SERVER HOCHLADEN
# ==========================================
letzter_ts = ""
if os.path.exists(STATUS_DATEI):
    with open(STATUS_DATEI, "r", encoding="utf-8") as sf:
        letzter_ts = sf.read().strip()

hochgeladen = 0
fehler_aufgetreten = False

with requests.Session() as session:
    with open(CSV_DATEINAME, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f, delimiter=";")
        for zeile in reader:
            ts = zeile.get("timestamp", "").strip()
            if not ts or (letzter_ts and ts <= letzter_ts):
                continue

            # Fallback auf Spaltenposition, falls Spaltennamen abweichen
            werte = list(zeile.values())
            solar_wert = zeile.get("solar")
            if solar_wert is None and len(werte) > 5:
                solar_wert = werte[5]

            payload = {
                "api_key": TOKEN,
                "timestamp": ts,
                "wind_mean": zeile.get("wind_speed") or werte[1],
                "wind_max": zeile.get("wind_gust") or werte[2],
                "wind_dir_mean": zeile.get("wind_direction") or werte[3],
                "wind_dir_mean10": zeile.get("10_minute_average_wind_direction") or werte[4],
                "solar": solar_wert or "",
            }

            try:
                res = session.post(URL, data=payload, timeout=10)
                if res.status_code == 200 and not res.text.strip().startswith(
                    "<!DOCTYPE"
                ):
                    letzter_ts = ts
                    hochgeladen += 1
                elif res.status_code == 500:
                    log(
                        f"HTTP 500 bei {ts} | Antwort: {res.text.strip()[:200]} |"
                        f" Gesendet: {payload}"
                    )
                    log(
                        f"Hinweis bei {ts} -> HTTP 500 (vermutlich schon in DB)."
                        " Überspringe..."
                    )
                    letzter_ts = ts
                    with open(STATUS_DATEI, "w", encoding="utf-8") as sf:
                        sf.write(letzter_ts)
                else:
                    log(
                        f"Upload-Fehler bei {ts} -> HTTP {res.status_code}:"
                        f" {res.text.strip()[:100]}"
                    )
                    fehler_aufgetreten = True
                    break
            except Exception as e:
                log(f"Verbindungsfehler beim Upload: {e}")
                fehler_aufgetreten = True
                break

if hochgeladen > 0:
    with open(STATUS_DATEI, "w", encoding="utf-8") as sf:
        sf.write(letzter_ts)
    log(
        f"Erfolgreich {hochgeladen} neue Einträge hochgeladen (Stand:"
        f" {letzter_ts})."
    )
elif not fehler_aufgetreten:
    log("Lauf OK – keine neuen Daten zum Hochladen vorhanden.")
