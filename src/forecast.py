#!/usr/bin/env python3
"""
Adaptiv prognosmodul för Sol och Huslast (48 timmar med 15-minutersupplösning = 192 kvartar).
Hämtar data från Home Assistant (Solcast, NIBE/BT1, SMHI, Solis huslast) via REST API,
interpolerar till kvartar, applicerar adaptiv EWMA/PID-korrigering och publicerar till HA.
"""

import os
import json
import time
import datetime
import zoneinfo

# HA-atkomst skots av src/ha_client.py (get_client). Inga hemligheter har.


def _persistence_file():
    """Tillståndet måste överleva add-on-uppdateringar -> /data i add-on-läge."""
    try:
        try:
            from . import paths          # importerad som src.forecast
        except ImportError:
            import paths                 # importerad med src/ pa sys.path
        return paths.data_file("forecast_state.json")
    except Exception:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "forecast_state.json")


PERSISTENCE_FILE = _persistence_file()

class HAForecastClient:
    """
    Prognosklient. Delegerar till rätt HA-backend (se src/ha_client.py) så att
    samma kod körs som cron-jobb (SSH) och som HA-add-on (Supervisor).

    get_weather_forecast() är specifik för prognosmodulen och finns bara här.
    """

    def __init__(self):
        from src.ha_client import get_client
        self._client = get_client()

    def __getattr__(self, name):
        # get_state / post_state / call_service / history / read_json_file / close
        return getattr(self._client, name)

    def get_weather_forecast(self):
        # return_response=True krävs: utan den svarar HA med tom kropp och
        # prognosmodulen tappar tyst sol/väder-data.
        res = self._client.call_service(
            "weather", "get_forecasts",
            {"entity_id": "weather.smhi_home", "type": "hourly"},
            return_response=True)
        if isinstance(res, str):
            try:
                res = json.loads(res)
            except json.JSONDecodeError:
                return []
        return (res or {}).get("service_response", {}).get("weather.smhi_home", {}).get("forecast", [])

    def read_solcast_json(self):
        data = self._client.read_json_file("/homeassistant/solcast_solar/solcast.json")
        site = list(data["siteinfo"].keys())[0]
        return data["siteinfo"][site]["forecasts"]


def load_state():
    if os.path.exists(PERSISTENCE_FILE):
        try:
            with open(PERSISTENCE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "integral_bias_kw": 0.0,
        "last_predicted_kw": 1.5,
        "last_updated_epoch": 0,
        "solar_scale_factor": 1.0
    }

def save_state(state):
    with open(PERSISTENCE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def build_solcast_lookup(solcast_raw, tz_local):
    """Solcast-punkter -> {"YYYY-MM-DD HH:MM" (lokal tid, halvtimme): kW}.

    2026-12-08 (Rogers beslut): anvander P10 (`pv_estimate10`) i stallet for
    `pv_estimate`. Solcast levererar tre kvantiler per halvtimme; P10 ar den
    forsiktiga - "90 % chans att det blir minst sa har mycket".

    Skalet, matt 2026-12-08 over 50 prognospunkter 4-7 dec: felet ar
    ASYMMETRISKT. 28 % av fallen var prognosen mer an 0,5 kW for hog, vilket
    far LP:n att tro att solen racker, sa den valjer urladdning 0 och
    importtoppen gar rakt igenom - det ar den som kostar effektavgift. Bara
    2 % var mer an 0,5 kW for lag, och det kostar ingenting: batteriet tar
    bara lite mer. Att hellre underskatta solen an overskatta den ar alltsa
    ratt riktning, och P10 gor precis det.

    Uppmatt skillnad samma dag (8 dec kl 12): pv_estimate 3,22 mot P10 2,54.

    FIELDBRIST: en punkt utan pv_estimate10 far ALDRIG bli 0,0 - det vore en
    tyst solnolla som stanger av laddningen en solig dag. Vi faller tillbaka
    pa pv_estimate; finns inte den heller hoppar vi over punkten, sa att
    anroparens `.get(key, 0.0)` inte kan forvandla ett trasigt falt till sol.
    """
    lookup = {}
    for item in solcast_raw:
        dt_str = item.get("period_start")
        if not dt_str:
            continue
        try:
            dt = datetime.datetime.fromisoformat(dt_str).astimezone(tz_local)
        except (TypeError, ValueError):
            print(f"VARNING: Solcast-punkt {dt_str} hade olasbart period_start "
                  f"- hoppar over")
            continue

        value = item.get("pv_estimate10")
        if value is None:
            value = item.get("pv_estimate")
            if value is not None:
                print(f"VARNING: Solcast-punkt {dt_str} saknade pv_estimate10 "
                      f"- anvander pv_estimate {value}")
        try:
            lookup[dt.strftime("%Y-%m-%d %H:%M")] = float(value)
        except (TypeError, ValueError):
            print(f"VARNING: Solcast-punkt {dt_str} hade inget giltigt "
                  f"pv_estimate10/pv_estimate - hoppar over")
    return lookup


def generate_15m_timestamps(start_dt, steps=192):
    # Runda start_dt till närmaste föregående kvart
    minute = (start_dt.minute // 15) * 15
    base = start_dt.replace(minute=minute, second=0, microsecond=0)
    return [base + datetime.timedelta(minutes=15 * i) for i in range(steps)]

def base_load_kw(dt, temp_c):
    """
    Parametrisk baslast för hushållet:
    - Temperaturkänslighet: cirka 70 W per grad C under 17 C (värmepump).
    - Tidsprofil: morgonpeak (07-09), kvällspeak (17-21), låglast natt (23-06).
    """
    hour = dt.hour + dt.minute / 60.0
    is_weekend = dt.weekday() >= 5

    # Värmebehov (kW)
    heating_kw = max(0.0, (17.0 - temp_c) * 0.075)

    # Hushållsel basprofil (kW)
    if is_weekend:
        if 0 <= hour < 7:
            appl_kw = 0.45
        elif 7 <= hour < 10:
            appl_kw = 1.10
        elif 10 <= hour < 17:
            appl_kw = 0.85
        elif 17 <= hour < 22:
            appl_kw = 1.30
        else:
            appl_kw = 0.65
    else:
        if 0 <= hour < 6:
            appl_kw = 0.40
        elif 6 <= hour < 8.5:
            appl_kw = 1.25
        elif 8.5 <= hour < 16.5:
            appl_kw = 0.60
        elif 16.5 <= hour < 21.5:
            appl_kw = 1.45
        else:
            appl_kw = 0.55

    return heating_kw + appl_kw

def main():
    client = HAForecastClient()
    state = load_state()

    # 1. Hämta aktuella realtidsdata
    actual_load_state = client.get_state("sensor.solis_s6_eh1p_household_load_power")
    ev_power_state = client.get_state("sensor.ev_power")
    outdoor_temp_state = client.get_state("sensor.aktuell_utetemperatur_bt1_40004")

    # Läs sensorns värde robust. HA rapporterar "unknown"/"unavailable" när en
    # enhet tappar kontakt (t.ex. NIBE-BT1 en kort stund), och float() på den
    # strängen kastade ValueError som dödade HELA kvartskörningen via
    # `return` i run_loop.py - mitt i effekttariffönstret, utan styrning.
    # En trasig givare ska ge ett rimligt default, inte stoppa optimeringen.
    def _sensor_float(state, default):
        if not state:
            return default
        raw = state.get("state")
        if raw is None:
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError):
            print(f"VARNING: sensorn {state.get('entity_id', '?')} hade olasbart varde "
                  f"{raw!r} - anvander default {default}")
            return default
        if value != value or value in (float("inf"), float("-inf")):   # NaN/inf
            return default
        return value

    actual_load_w = _sensor_float(actual_load_state, 1500.0)
    # sensor.ev_power is in kW
    ev_power_kw = _sensor_float(ev_power_state, 0.0)
    net_house_load_kw = max(0.1, (actual_load_w / 1000.0) - ev_power_kw)

    outdoor_temp = _sensor_float(outdoor_temp_state, 10.0)

    # 2. Adaptiv felberäkning (EWMA / I-del)
    last_pred = state.get("last_predicted_kw", net_house_load_kw)
    instant_error_kw = net_house_load_kw - last_pred

    # EWMA för integrerande bias (begränsad till +/- 1.5 kW för stabilitet)
    alpha = 0.20  # Inlärningshastighet
    current_bias = state.get("integral_bias_kw", 0.0)
    updated_bias = max(-1.5, min(1.5, (1 - alpha) * current_bias + alpha * instant_error_kw))
    state["integral_bias_kw"] = updated_bias

    # 3. Hämta Solcast solprognos & SMHI väderprognos
    solcast_raw = client.read_solcast_json()
    smhi_hourly = client.get_weather_forecast()

    # Bygg temperaturlookup per timme från SMHI i lokal svensk tid
    tz_local = zoneinfo.ZoneInfo("Europe/Stockholm")
    temp_by_hour = {}
    for item in smhi_hourly:
        dt_str = item.get("datetime")
        if not dt_str:
            continue
        dt = datetime.datetime.fromisoformat(dt_str).astimezone(tz_local)
        # Ett enskilt trasigt vardeprognospunkt far inte stoppa hela korningen.
        try:
            temp_by_hour[dt.strftime("%Y-%m-%d %H")] = float(item["temperature"])
        except (KeyError, TypeError, ValueError):
            print(f"VARNING: SMHI-punkt {dt_str} hade inget giltigt temperaturvarde - hoppar over")

    # Bygg Solcast lookup per halvtimme i lokal svensk tid
    solcast_by_period = build_solcast_lookup(solcast_raw, tz_local)

    # 4. Skapa 192 kvartar (48 h) i lokal svensk tid
    now = datetime.datetime.now(tz_local)
    quarters = generate_15m_timestamps(now, steps=192)

    load_forecast_kw = []
    pv_forecast_kw = []

    for dt in quarters:
        hour_key = dt.strftime("%Y-%m-%d %H")
        t_c = temp_by_hour.get(hour_key, outdoor_temp)

        # Baslast + adaptiv bias
        base_kw = base_load_kw(dt, t_c)
        p_load = max(0.2, base_kw + updated_bias)
        load_forecast_kw.append(round(p_load, 3))

        # Solcast: matcha halvtimmen
        half_hour_min = (dt.minute // 30) * 30
        dt_half = dt.replace(minute=half_hour_min, second=0, microsecond=0)
        sol_key = dt_half.strftime("%Y-%m-%d %H:%M")
        p_pv = solcast_by_period.get(sol_key, 0.0)
        pv_forecast_kw.append(round(p_pv, 3))

    # Spara förra prediktionen för nästa kvarts adaptiva jämförelse
    state["last_predicted_kw"] = load_forecast_kw[0]
    state["last_updated_epoch"] = int(time.time())
    save_state(state)

    # 5. Publicera till Home Assistant
    client.post_state(
        "sensor.batterycontrol_load_forecast_now",
        load_forecast_kw[0],
        {
            "unit_of_measurement": "kW",
            "friendly_name": "Batteristyrning Lastprognos Kvart 0",
            "integral_bias_kw": round(updated_bias, 3),
            "actual_house_kw": round(net_house_load_kw, 3),
            "instant_error_kw": round(instant_error_kw, 3),
            "forecast_48h_kw": load_forecast_kw
        }
    )

    client.post_state(
        "sensor.batterycontrol_pv_forecast_now",
        pv_forecast_kw[0],
        {
            "unit_of_measurement": "kW",
            "friendly_name": "Batteristyrning Solprognos Kvart 0",
            "forecast_48h_kw": pv_forecast_kw
        }
    )

    client.close()
    print("Klart! 48h-prognoser genererade och skickade till HA.")
    print(f"Aktuell faktisk huslast: {net_house_load_kw:.2f} kW")
    print(f"Predikterad last kvart 0: {load_forecast_kw[0]:.2f} kW (Adaptiv bias: {updated_bias:+.2f} kW)")
    print(f"Solprognos kvart 0: {pv_forecast_kw[0]:.2f} kW")

if __name__ == "__main__":
    main()
