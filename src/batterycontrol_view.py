"""Bygger de tva planobjekten som publiceras till HA (Rogers spec 8.1/8.2).

    sensor.batterycontrol_now   state=work-mode  attributes={now: <planobjekt>}
    sensor.batterycontrol_plan  state=work-mode  attributes={plan: [<planobjekt>...]}

VARFOR DENNA MODUL
------------------
`now` och varje objekt i `plan` har IDENTISK struktur - bara kallan skiljer
(uppmatt kvart vs planerad kvart). Det ar hela poangen: da kan en graf lagga
dem pa samma axel utan mappning, och Roger kan anvanda HA-historiken for det
som redan hant och plan-attributet for det som komma skall. Hans egna ord
2026-11-27:

    "Tanken ar att inte spara historiken for _plan, utan bara for _state, och
     sedan gora en graf med de 2 kombinerade, dar jag anvander HA-historiken
     for _state, och plan for att 'plotta framtiden'."

TECKNET PA battery_kw
---------------------
+ = urladdning, - = laddning. Samma tecken som `sensor.solis_s6_eh1p_battery_power_net`,
sa att den uppmatta och den planerade kurvan kan ligga i samma serie utan
teckenbyte. (Se MEMORY: natteffektens tecken ar omvant mot vad man tror -
darfor ar `grid_import_kw` alltid positivt raknat som -(a+b+c).)

VARFOR ev_kw FINNS
------------------
`load_kw` ar huslasten UTAN bilen i planen men MED bilen i den uppmatta
sensorn: `sensor.solis_s6_eh1p_household_load_power` marter hela anlaggningen,
medan planens `load_kw` ar hushallets prognos och EV:n ligger i `ev_grid_kw`.
Utan ett eget ev_kw-falt skulle grafen visa ett falskt hopp pa 5-7 kW precis
vid "nu" varje gang bilen laddar - tva serier som ser ut att hoppa for att
huset plotsligt bytte last. Med ev_kw i bada objekten kan grafen rita
`load_kw + ev_kw` och da ar kurvorna jamforbara hela vagen.

    plan: load_kw = hushall,      ev_kw = planens ev_grid_kw
    now:  load_kw = hushall + EV, ev_kw = uppmatt EV-effekt

Sa laser grafen `load_kw` rakt av och far samma sak i bada fallen; ev_kw finns
for den som vill se bilen separat.

VARFOR battery_kw HARLEDS UR SOC-DELTAT I PLANEN
-------------------------------------------------
Planen har `grid_charge_kw` (enbart NATladdning) och `discharge_kw`. Att rakna
battery_kw = discharge_kw - grid_charge_kw vore fel: PV-laddning av batteriet
bars inte av nagon av dem, sa soliga dagar skulle planen pasta att batteriet
star stilla medan det i sjalva verket laddas. SOC-deltatfangar ALL laddning
oavsett kalla och gors jamforbart med den uppmatta sensorn.

    soc_end_kwh - soc_kwh = ETA_CHG*(natladd+PVladd) - (1/ETA_DIS)*urladdning

...vilket rakat ar netto-energin in i batteriet, precis det `battery_power_net`
visar (bortsett fran forluster, som ar inbakade i ETA-faktorerna i bada fallen).
"""

from __future__ import annotations

import datetime
import zoneinfo

# Faltnamnen ar kontraktet mot HA-vyn. Andra dem aldrig utan att bygga om
# dashboarden - graferna laser dem via data_generator.
FIELDS = (
    "time",
    "battery_kw",
    "grid_import_kw",
    "load_kw",
    "ev_kw",
    "pv_kw",
    "soc_pct",
    "price_in",
    "price_out",
)


def _round(value, digits=2):
    """None forblir None - en saknad matning ska synas som ett hal i grafen,
    inte som en nolla."""
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def build_now_object(*, when, battery_kw, grid_import_kw, load_kw, pv_kw,
                     soc_pct, price_in, price_out, ev_kw=None):
    """Ett uppmatt kvartsobjekt.

    Alla varden kommer fran HA:s egna sensorer i `run_loop`, dar de redan
    lases for styrningen. Ingen berakning sker har - modulen skriver bara
    om dem till kontraktets form.
    """
    return {
        "time": when.isoformat() if hasattr(when, "isoformat") else str(when),
        "battery_kw": _round(battery_kw),
        "grid_import_kw": _round(grid_import_kw),
        "load_kw": _round(load_kw),
        "ev_kw": _round(ev_kw),
        "pv_kw": _round(pv_kw),
        "soc_pct": _round(soc_pct, 1),
        "price_in": _round(price_in, 3),
        "price_out": _round(price_out, 3),
    }


def plan_quarter_to_object(q, eta_chg=0.95, eta_dis=0.95):
    """Ett planerat kvartsobjekt ur en planpost (optimizer_v2:s dict).

    `q` ar den rad som redan finns i planen - inga nya falt behover plockas
    fram ur LP:n. `eta_*` skickas in i stallet for att importeras, sa att
    modulen inte drar in optimizer_v2 (och darmed numpy/scipy) i tester.
    """
    # Netto-energi in i batteriet under kvarten, i kWh. Positivt = laddning.
    soc_delta_kwh = None
    if q.get("soc_end_kwh") is not None and q.get("soc_kwh") is not None:
        soc_delta_kwh = float(q["soc_end_kwh"]) - float(q["soc_kwh"])

    # kWh under en kvart -> kW (x4). Tecknet vands: HA-sensorn har
    # - = laddning, + = urladdning, medan soc_delta har + = laddning.
    battery_kw = -soc_delta_kwh * 4.0 if soc_delta_kwh is not None else None

    return {
        "time": q.get("time"),
        "battery_kw": _round(battery_kw),
        "grid_import_kw": _round(q.get("grid_import_kw")),
        "load_kw": _round(q.get("load_kw")),
        "ev_kw": _round(q.get("ev_grid_kw")),
        "pv_kw": _round(q.get("pv_kw")),
        "soc_pct": _round(q.get("soc_pct"), 1),
        "price_in": _round(q.get("price_in"), 3),
        "price_out": _round(q.get("price_out"), 3),
    }


def build_plan_objects(plan, eta_chg=0.95, eta_dis=0.95):
    """Hela planen som en lista av kvartsobjekt, i tidsordning."""
    return [plan_quarter_to_object(q, eta_chg=eta_chg, eta_dis=eta_dis)
            for q in plan]


def payload_size_bytes(value) -> int:
    """Storleken pa det som faktiskt skickas till HA, i byte.

    Anvands bade av testerna och av en varning i drift: recordern kastar
    attribut over 16 384 byte, och da forsvinner HELA planen ur historiken
    utan att nagon skriver nagot i loggen. Battre att saga det hogt sjalv.
    """
    import json
    return len(json.dumps(value, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8"))


STOCKHOLM = zoneinfo.ZoneInfo("Europe/Stockholm")


def quarter_start(now: datetime.datetime) -> datetime.datetime:
    """Kvartens borjan, i samma tidszon som `now`."""
    return now.replace(minute=(now.minute // 15) * 15,
                       second=0, microsecond=0)


def now_timestamp(now: datetime.datetime | None = None) -> str:
    """ISO-tidsstampel for det uppmatta kvartet."""
    return quarter_start(now or datetime.datetime.now(STOCKHOLM)).isoformat()
