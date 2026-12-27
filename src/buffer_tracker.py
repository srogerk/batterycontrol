#!/usr/bin/env python3
"""
Uppföljning av buffertförbrukning (Rogers önskemål 2026-12-27).

DEFINITION
----------
`buffer_used` = den energi som PEAK-SHAVINGEN tog ur batteriet utöver det
LP:n hade planerat för kvarten.

    per kvart:  max(0, faktisk_urladdning_kw - planerad_urladdning_kw) * 0.25

Det som LP:n själv planerade att ladda ur räknas alltså INTE — det är planerad
drift, inte buffert. Det som släpptes till LP:n (trappans frigjorda 0,33 kWh/h)
räknas inte heller, eftersom det redan ligger i den planerade urladdningen.

VARFÖR SKILJA PÅ PLANERAT OCH FAKTISKT
--------------------------------------
Peak-shaving är inverterns egen reglerkrets, sekundsnivå. Kvartsloopen sätter
ett tak var 15:e sekund* och tittar sedan bort. När verklig last överstiger
planerad tar invertern mellanskillnaden ur batteriet UTAN att appen ser det i
förväg — appen ser det bara som att faktisk urladdning blev högre än planerad.
Det är precis den differensen som är buffertens förbrukning.

* (kvartsloopen kör var 15:e MINUT; inverterns reglerkrets arbetar kontinuerligt
  däremellan. Formuleringen ovan avser den senare.)

BEGRÄNSNING
-----------
Mätningen sker vid kvartens körning och jämför då ett ögonblicksvärde på
`battery_power_net` med planens kvartsmedel. En enskild spik som hinner
passera mellan två körningar fångas därför bara om den råkar pågå vid
mättillfället. Energin syns däremot i SOC-förändringen över tid — se
`soc_delta_kwh` i state-filen, som ger en oberoende kontroll.
"""

import datetime
import json
import os

import src.paths as paths

STATE_FILE = paths.data_file("buffer_used.json")


def _today(now):
    return now.strftime("%Y-%m-%d")


def load_state():
    try:
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def save_state(state):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    except OSError as e:
        print(f"Kunde inte spara buffer_used.json: {e}")


def update_buffer_used(planned_discharge_kw, actual_battery_kw, now,
                       in_tariff_window, soc_pct=None):
    """Registrera kvartens buffertförbrukning och returnera dagens läge.

    planned_discharge_kw: LP:ns planerade urladdning för kvarten (kW, ≥0)
    actual_battery_kw:    uppmätt `battery_power_net` (kW, + = urladdning)
    in_tariff_window:     bara innanför 07-20 kan peak-shaving förbruka buffert
    soc_pct:              för en oberoende kontroll av energibalansen

    Returnerar dict med dagens summering. Nollställs vid dygnsskifte.
    """
    state = load_state()
    today = _today(now)

    if state.get("date") != today:
        state = {
            "date": today,
            "used_kwh": 0.0,
            "quarters": 0,
            "quarters_with_use": 0,
            "max_quarter_kw": 0.0,
            "soc_at_start_pct": soc_pct,
        }

    contrib = 0.0
    if (in_tariff_window
            and planned_discharge_kw is not None
            and actual_battery_kw is not None):
        excess_kw = max(0.0, actual_battery_kw - max(0.0, planned_discharge_kw))
        contrib = excess_kw * 0.25
        state["quarters"] = state.get("quarters", 0) + 1
        if contrib > 0.001:
            state["quarters_with_use"] = state.get("quarters_with_use", 0) + 1
        state["max_quarter_kw"] = round(
            max(state.get("max_quarter_kw", 0.0), excess_kw), 2)
        state["used_kwh"] = round(state.get("used_kwh", 0.0) + contrib, 3)
        state["last_excess_kw"] = round(excess_kw, 2)

    state["soc_now_pct"] = soc_pct
    save_state(state)
    state["quarter_kwh"] = round(contrib, 3)
    return state
