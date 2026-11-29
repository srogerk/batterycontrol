"""Tester for Rogers spec 8.1/8.2: batterycontrol_now + batterycontrol_plan.

Kor: /usr/local/bin/python3 -m unittest discover -s tests -v
"""

import sys, os, json, datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src import batterycontrol_view as view_module
from src import battery_control as bc


def mk(i, base="2026-11-26T12:00:00+01:00"):
    """En planpost som optimizer_v2 bygger den."""
    dt = datetime.datetime.fromisoformat(base) + datetime.timedelta(minutes=15 * i)
    return {
        "time": dt.isoformat(), "time_str": dt.strftime("%a %H:%M"),
        "hour": dt.hour, "minute": dt.minute,
        "load_kw": 2.44, "pv_kw": 3.28, "ev_grid_kw": 0.0,
        "grid_import_kw": 0.0, "grid_charge_kw": 0.0, "discharge_kw": 0.0,
        "grid_export_kw": 0.0,
        "soc_kwh": 19.0, "soc_pct": 76.0, "soc_end_kwh": 19.2, "soc_end_pct": 76.8,
        "price_in": 5.157, "price_out": 3.7, "tariff_threshold_kw": 4.34,
    }


ok = True


def chk(cond, msg):
    global ok
    print(("  OK   " if cond else "  FEL  ") + msg)
    if not cond:
        ok = False


print("=== 1. FEM arbetslagen (Rogers beslut 2026-11-27) ===")
chk(set(bc.WORK_MODES) == {"charge", "self-use", "peakshaving", "idle", "idle-ps"},
    f"exakt fem lagen (fick {sorted(bc.WORK_MODES)})")
chk(bc.WORK_MODE[bc.MODE_CHARGE] == "charge", "a) charge -> charge")
chk(bc.WORK_MODE[bc.MODE_IDLE_GRID] == "idle-ps", "e) idle_grid -> idle-ps")
chk(bc.WORK_MODE[bc.MODE_DISCHARGE_BATTERY] == "self-use", "b) -> self-use")
chk(bc.WORK_MODE[bc.MODE_DISCHARGE_GRID] == "peakshaving", "c) -> peakshaving")
chk(bc.WORK_MODE[bc.MODE_IDLE] == "idle", "d) -> idle")

print("\n=== 2. work_mode foljer choose_mode, bara etiketten skiljer ===")
cases = [
    (dict(charge_kw=2.0, discharge_kw=0.0), True, "charge"),
    (dict(charge_kw=2.0, discharge_kw=0.0), False, "charge"),
    (dict(charge_kw=0.0, discharge_kw=3.0), True, "peakshaving"),
    (dict(charge_kw=0.0, discharge_kw=3.0), False, "self-use"),
    (dict(charge_kw=0.0, discharge_kw=0.0), True, "idle-ps"),
    (dict(charge_kw=0.0, discharge_kw=0.0), False, "idle"),
]
for kw, tw, want in cases:
    got = bc.work_mode(is_tariff_window=tw, **kw)
    chk(got == want, f"{kw} tariff={tw} -> {want} (fick {got})")

print("\n=== 3. now-objektet: ratt falt och enheter ===")
now = view_module.build_now_object(
    when=datetime.datetime.fromisoformat("2026-11-29T21:30:00+01:00"),
    battery_kw=-1.991, grid_import_kw=4.555, load_kw=2.432, pv_kw=0.0,
    soc_pct=21.0, price_in=2.094, price_out=1.249, ev_kw=5.36)
chk(tuple(now) == view_module.FIELDS, f"faltordningen ar kontraktet (fick {tuple(now)})")
chk(now["battery_kw"] == -1.99, f"battery_kw avrundat 2 dec (fick {now['battery_kw']})")
chk(now["price_in"] == 2.094, "price_in 3 dec")
chk(now["soc_pct"] == 21.0, "soc_pct 1 dec")
chk(now["time"] == "2026-11-29T21:30:00+01:00", "time ar ISO")
chk(now["battery_kw"] < 0, "negativt battery_kw = laddning (samma tecken som battery_power_net)")

print("\n=== 4. plan-objektet har IDENTISK struktur med now ===")
p = view_module.plan_quarter_to_object(mk(0))
chk(tuple(p) == tuple(now), "samma falt, samma ordning -> samma axel i grafen")
chk(p["grid_import_kw"] == 0.0 and p["load_kw"] == 2.44, "grid/load fran planposten")
chk(p["ev_kw"] == 0.0 and now["ev_kw"] == 5.36,
    "ev_kw: planens ev_grid_kw vs uppmatt EV-effekt")
# Samma betydelse i bada: load_kw ar hushall UTAN bil. Grafens load_kw+ev_kw
# ger darmed samma sak i plan och nu.
chk(now["load_kw"] == 2.43 and now["ev_kw"] == 5.36,
    "now: load_kw ar hushall utan bil, ev_kw bar bilen")

print("\n=== 5. battery_kw harleds ur SOC-deltat, inte ur charge/discharge ===")
q = mk(0)
# soc 19.0 -> 19.2 kWh = +0.2 kWh laddning under kvarten = 0.8 kW in
# HA-tecknet: -0.8 kW (laddning ar negativt)
o = view_module.plan_quarter_to_object(q)
chk(o["battery_kw"] == -0.8, f"0.2 kWh/15 min = 0.8 kW laddning -> -0.8 (fick {o['battery_kw']})")

q2 = mk(0); q2["soc_kwh"] = 19.2; q2["soc_end_kwh"] = 19.0   # urladdning
o2 = view_module.plan_quarter_to_object(q2)
chk(o2["battery_kw"] == 0.8, f"urladdning -> +0.8 (fick {o2['battery_kw']})")

# PV-laddning syns i SOC-deltat men INTE i grid_charge_kw. Det ar hela skalet
# till att vi inte raknar battery_kw = discharge - grid_charge.
q3 = mk(0); q3["grid_charge_kw"] = 0.0; q3["discharge_kw"] = 0.0
q3["soc_kwh"] = 18.0; q3["soc_end_kwh"] = 18.8                # enbart PV-laddning
o3 = view_module.plan_quarter_to_object(q3)
chk(o3["battery_kw"] == -3.2,
    f"PV-laddning 0.8 kWh syns som -3.2 kW trots grid_charge=0 (fick {o3['battery_kw']})")

print("\n=== 6. saknade varden blir None, inte noll ===")
q4 = mk(0); q4["soc_end_kwh"] = None
chk(view_module.plan_quarter_to_object(q4)["battery_kw"] is None, "saknat soc_end -> None")
now2 = view_module.build_now_object(when="2026-11-29T21:30:00+01:00", battery_kw=None,
                                    grid_import_kw=1.0, load_kw=2.0, pv_kw=0.0,
                                    soc_pct=None, price_in=1.0, price_out=1.0)
chk(now2["battery_kw"] is None and now2["soc_pct"] is None, "None bevaras i now")

print("\n=== 7. STORLEK mot recorderns 16384 B ===")
full = view_module.build_plan_objects([mk(i) for i in range(192)])
b192 = view_module.payload_size_bytes({"plan": full})
chk(b192 > 16384, f"192 kvartar {b192} B > 16384 B -> maste exkluderas ur recordern")
print(f"       (per objekt: {view_module.payload_size_bytes(full[0])} B)")
chk(view_module.payload_size_bytes(now) < 400, "now-objektet ar litet och kan sparas")

print("\n=== 8. tidssteg ar strikt 15 min ===")
dts = [datetime.datetime.fromisoformat(x["time"]) for x in full]
steps = {int((dts[i+1]-dts[i]).total_seconds()) for i in range(len(dts)-1)}
chk(steps == {900}, f"alla steg 900 s (fick {steps})")

print("\n=== 9. quarter_start snappar nedat ===")
qs = view_module.quarter_start(datetime.datetime(2026, 11, 29, 21, 44, 59, 123456))
chk((qs.hour, qs.minute, qs.second, qs.microsecond) == (21, 30, 0, 0),
    f"21:44:59 -> 21:30 (fick {qs.strftime('%H:%M:%S')})")

print("\n" + ("ALLA TEST OK" if ok else "TEST MISSLYCKADES"))
# Ingen sys.exit pa modulniva: unittest discover importerar filen, och ett
# exit dar avbryter hela sviten. Som skript avslutar vi anda med ratt kod.
if __name__ == "__main__":
    sys.exit(0 if ok else 1)
else:
    assert ok, "test_batterycontrol_view: nagot fall misslyckades (se utskriften)"
