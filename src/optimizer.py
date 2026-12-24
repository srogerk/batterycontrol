#!/usr/bin/env python3
"""
Delade hjälpfunktioner för batteristyrningen.

OBS: trots filnamnet finns ingen LP-optimerare här längre. Den globala
LP:n (optimize_48h) och dess main() togs bort 2026-12-03 som död kod —
produktionen kör src/optimizer_v2.py. Se kommentaren i filens slut.

Kvar finns det som flera moduler faktiskt importerar:
  is_effekttariff_day    — tariffdag (1/11-31/3, helgfria vardagar)
  get_p_dag_floor_kw     — säsongsgolv för effekttaket
  HAPriceAndStateClient  — fabrik som väljer SSH- eller Supervisor-backend
  build_price_vector     — spotpris in/ut ur Nordpool-sensorerna
"""

import datetime
import holidays
import numpy as np

SE_HOLIDAYS = holidays.Sweden(years=[2026, 2027])

# Aftnar som nätbolaget räknar som helgdag men lagen inte gör.
#
# VARFÖR DENNA LISTA BEHÖVS: holidays.Sweden följer lagen om allmänna
# helgdagar, där julafton och nyårsafton INTE är helgdagar. Göteborg Energis
# tariff gör en vidare definition. Källa: GE:s prislista för valbar
# tidsindelad elnätsavgift, fotnoten under pristabellen —
#     "**Helgdagar: lördag, söndag, julafton och nyårsafton."
# Fotnoten skiljer dessutom ut "***Röda dagar: ... juldagen och annandag jul",
# men båda grupperna ger 0 kr/kW, så för tariffen räcker det att veta att
# dagen inte är högpris.
#
# ATT LITA PÅ BIBLIOTEKET RÄCKER INTE: felet går inte i säker riktning.
# peak_tracker skriver dagens högsta timme till daily_peaks, och P1/P2/P3
# härleds ur dygnstopparna. En fantomtopp på en avgiftsfri dag blir alltså
# kvar som månadstopp och håller p_thresh hög på de riktiga tariffdagarna.
# Upptäckt 2026-12-24 (julafton, torsdag): koden ansåg dagen vara tariffdag
# och hade räknat in timmarna sedan kl 07:00.
#
# Midsommarafton står INTE med: GE:s fotnot nämner bara julafton och
# nyårsafton, och den infaller dessutom utanför tariffperioden (1/11-31/3).
# Lägg inte till den utan att ha läst GE:s prislista för aktuellt år.
GE_EXTRA_HELG = frozenset({(12, 24), (12, 31)})


def is_effekttariff_day(dt: datetime.datetime) -> bool:
    """
    Göteborg Energi Tidsindelad elnätsavgift:
    Effektavgift högpris (135 kr/kW) gäller endast 1 nov - 31 mars, helgfria vardagar 07:00-20:00.
    Övrig tid (april-oktober, helger, röda dagar) har 0 kr/kW i effektavgift.

    Helgdagsdefinitionen är nätbolagets, inte lagens: julafton och nyårsafton
    räknas som helgdagar (se GE_EXTRA_HELG) även när de infaller på en vardag.
    """
    d = dt.date()
    if d.month not in [11, 12, 1, 2, 3]:
        return False
    if dt.weekday() >= 5 or d in SE_HOLIDAYS:
        return False
    if (d.month, d.day) in GE_EXTRA_HELG:
        return False
    return True

# Marginal under säsongsgolvet, Rogers beslut 2026-12-01.
#
# VARFÖR HÄR OCH INTE PÅ p_thresh: p_thresh = max(p_tak, P3, P_max, p_eft).
# P3 och P_max mäter toppar som REDAN inträffat - en marginal på dem kan bara
# verka nar de redan ligger over golvet, dvs efter att skadan ar skedd. Att
# dra av 0.3 fran P_max var dessutom verkningslost: P_max - 0.3 = 1.46 < 1.6
# = p_tak, sa golvet vann alltid. p_tak ar den enda termen som ar en
# policymarginal styrningen kan verka mot fran forsta kvarten.
#
# ATT ATERSTALLA: anvand det dokumenterade vardet 1.6 igen. Se
# EFFEKTAVGIFT-GOLV-LOGIK.md avsnitt 3 - dar ar 1.6 motiverat med att
# skillnaden mot teoretiskt optimum (~1.50) ar < 2 kr/manad, sa 1.3 ar
# nastan-optimalt och kostar latt batterislitage. Margen ar en avvagning
# mot prognosfel (median |fel| 0.12 kW, 90-percentil 2.37 kW i tariffonstret).
P_TAK_MARGIN_KW = 0.3


def get_p_dag_floor_kw(dt: datetime.datetime) -> float:
    """
    Säsongsgolv för effekttak P_dag (helgfria vardagar 07:00-20:00):
    Undviker onödigt batterislitage på baslast under milda dagar.
    - December och Januari (kallast, hög baslast): 1.6 kW (dokumenterat)
    - November, Februari och Mars (mildare vinter): 1.3 kW
    - Övriga månader (apr-okt): 0.0 kW

    Dec/jan ar sankt med P_TAK_MARGIN_KW sedan 2026-12-01 (Rogers beslut).
    Ovriga manader ar oforandrade - marginalen ar en vinterfraga, och under
    apr-okt finns ingen effekttariff att ta marginal mot.
    """
    d = dt.date() if isinstance(dt, datetime.datetime) else dt
    if d.month in [12, 1]:
        return 1.6 - P_TAK_MARGIN_KW
    elif d.month in [11, 2, 3]:
        return 1.3
    return 0.0

class HAPriceAndStateClient:
    """
    Fabrik som returnerar rätt HA-backend för miljön (se src/ha_client.py).

    Utveckling/cron  -> SshHA (paramiko + HS256-JWT, oförändrat beteende)
    HA-add-on        -> SupervisorHA (SUPERVISOR_TOKEN mot http://supervisor/core/api)

    Klassen behålls som namn så att befintliga anropare
    (`opt.HAPriceAndStateClient()`, `optimizer_v2`, `generate_web`, ...) inte
    behöver ändras. Sätt BATTERYCONTROL_HA_BACKEND=ssh|supervisor för att tvinga.
    """

    def __new__(cls, *args, **kwargs):
        from src.ha_client import get_client
        return get_client()


def build_price_vector(client, timestamps):
    """
    Bygger prisvektorer för kända kvartar (kr/kWh).
    
    Dynamisk horisont:
    Avgränsar horisonten strikt till de kvartar som faktiskt är kända från Nord Pool
    (fram till 23:45 idag före kl 13, och fram till 23:45 imorgon efter kl 13).
    Påhittade/upprepade priser i framtiden undviks helt.
    """
    import_data = client.get_state("sensor.nordpool_predbat_import")
    export_data = client.get_state("sensor.nordpool_predbat_export")

    lookup_import = {}
    lookup_export = {}

    if import_data and "attributes" in import_data:
        for entry in import_data["attributes"].get("raw_today", []) + import_data["attributes"].get("raw_tomorrow", []):
            st = entry["start"][:16]  # YYYY-MM-DDTHH:MM
            lookup_import[st] = float(entry["value"])

    if export_data and "attributes" in export_data:
        for entry in export_data["attributes"].get("raw_today", []) + export_data["attributes"].get("raw_tomorrow", []):
            st = entry["start"][:16]
            lookup_export[st] = float(entry["value"])

    p_in = []
    p_out = []
    valid_timestamps = []

    for dt in timestamps:
        key = dt.strftime("%Y-%m-%dT%H:%M")
        if key in lookup_import:
            valid_timestamps.append(dt)
            p_in.append(lookup_import[key])
            p_out.append(lookup_export.get(key, 0.0))
        else:
            # Så fort prisdata upphör bryter vi horisonten
            break

    # Fallback om inga priser alls hittades i raw_today
    if not valid_timestamps:
        default_p_in = float(import_data.get("state", 1.5)) if import_data else 1.5
        default_p_out = float(export_data.get("state", 1.0)) if export_data else 1.0
        return np.array([default_p_in] * len(timestamps)), np.array([default_p_out] * len(timestamps)), timestamps

    return np.array(p_in), np.array(p_out), valid_timestamps

# ---------------------------------------------------------------------------
# 2026-12-03: v1-LP:n (optimize_48h + main) BORTTAGEN.
#
# Filen behålls för de delade funktionerna ovan — HAPriceAndStateClient,
# build_price_vector, is_effekttariff_day, get_p_dag_floor_kw — som
# optimizer_v2, peak_tracker, generate_web, generate_plot och daily_profit
# importerar. Att radera hela filen hade kraschat produktionen.
#
# VARFÖR DEN BORT: optimize_48h anropades bara av filens egen main(), som
# ingen startar (s6-tjansten kor src/run_loop.py -> optimizer_v2). Filen var
# dessutom internt inkonsekvent om tariffonstret: 7 <= h < 20 pa ett stalle,
# 7 <= h < 19 pa ett annat. En felaktig rad i dod kod kostar inget i drift men
# kostar nasta lasare som tror att den galler.
#
# Vill du se den gamla koden: git show b62a1dd:src/optimizer.py
# ---------------------------------------------------------------------------
