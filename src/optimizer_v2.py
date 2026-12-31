"""
Optimizer v2 for Batterycontrol
Implementerar specifikation november 2026:
- Batterikapacitet: 25 kWh nominellt, 85% användbart (15% - 100%, dvs 3.75 kWh - 25.0 kWh).
- Cyklingskostnad: 0.30 kr/kWh totalt (0.15 kr in, 0.15 kr ut).
- Inköp: spotpris m moms + avgifter (ca 0.50 kr/kWh).
- Sälj: spotpris x moms + nätnytta (0.07 kr/kWh). Ingen aktiv batteriexport (Self-Use: batt täcker huslast).
- Max laddeffekt / urladdningseffekt batteri: 10 kW.
- Max timmedeleffekt nät: 13.5 kW (marginal mot avtal 14 kW).
- Progressivt laddeffektpåslag (0.04 kr per kW effekt) för mjuk och utspridd laddning.
- Elbilsladdning: 3 sammanhängande timmar à 5.5 kW (8A x 3 x 240V) mellan 22:00 och 07:00 som ren nätimport.
- Effekttariff: 1 nov - 31 mars, helgfria vardagar 07:00-20:00.
  Pris över tröskel = 45 kr/kW mätt per timmedelvärde (minut 00-00).
  Tröskel = max(P_tak, P_3, P_max), där P_max är dagens högsta faktiska
  timmedel och P_3 månadens tredje största (se src/peak_tracker.py).
- En klocktimme är alltid 1,0 h: timmedeleffektsraderna räknar mot 1,0 h med
  redan importerad energi (E_nu) i högerledet, oavsett hur många av timmens
  kvartar som finns kvar i horisonten.
"""

import sys
import os
import json
import time
import datetime
import zoneinfo
import holidays
import numpy as np
import scipy.optimize

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.optimizer import (HAPriceAndStateClient, build_price_vector,
                           is_effekttariff_day, get_p_dag_floor_kw)
from src import ev_block
from src import buffer as buffer_mod
import src.peak_tracker as peak_tracker


def _read_float(client, entity_id, default):
    """Läs en numerisk HA-entitet med fallback. Aldrig fatal — en saknad
    helper ska inte stoppa kvartsloopen, bara ge standardvärdet."""
    try:
        st = client.get_state(entity_id)
        return float(st.get("state", default)) if st else default
    except (TypeError, ValueError, AttributeError):
        return default
from src import rescue_hour as rescue_hour_mod
from src import batterycontrol_view as view_module
from src import battery_control as bc

# Konstanter enligt spec
NOMINAL_CAPACITY_KWH = 25.0
USABLE_MIN_SOC_PCT = 15.0     # 15% hälsogolv
USABLE_MAX_SOC_PCT = 100.0    # 100% fullt
SOC_MIN_KWH = (USABLE_MIN_SOC_PCT / 100.0) * NOMINAL_CAPACITY_KWH   # 3.75 kWh
SOC_MAX_KWH = (USABLE_MAX_SOC_PCT / 100.0) * NOMINAL_CAPACITY_KWH   # 25.00 kWh

C_CYK_IN = 0.15               # kr/kWh cyklingskostnad in
C_CYK_OUT = 0.15              # kr/kWh cyklingskostnad ut
ETA_CHG = 0.95                # Laddverkningsgrad
ETA_DIS = 0.95                # Urladdningsverkningsgrad

MAX_BATTERY_KW = 10.0         # Max laddeffekt & urladdningseffekt mot batteriet
MAX_GRID_HOUR_KW = 13.5       # Högsta tillåtna timmedeleffekt från nätet

P_TARIFF_RATE = 45.0          # kr/kW per toppdag
P_GRID_LIMIT_RATE = 90.0      # kr/kW över 13.5 kW (se nedan)
P_EFT_MARGIN_PCT = 10.0       # marginal på p_eft_prognos, se nedan

# Varför P_GRID_LIMIT_RATE > P_TARIFF_RATE (Rogers krav 2026-11-16):
# 13.5 kW-taket (rad 6) är INTE effekttariffen. Det är Rogers nätavtal:
# 20 A huvudsäkringar, 14 kW effektnivå, och vid ett fjärde överskridande
# under avtalsperioden hissas han till 43 kW med kraftigt höjd fast avgift
# (Göteborg Energi, särskilda avtalsvillkor p. 3.8). Att överskrida 13.5 kW
# måste därför vara dyrare än att överskrida effekttaket, annars väljer
# optimeraren fel risk. 90 kr/kW = 2x tariffpriset uppfyller det.
#
# Ingen fast kostnad på 250 kr: 20 A x 3 x 230 V = 13.8 kW är den fysiska
# maxlasten, så 14 kW kan aldrig nås och en fast kostnad skulle aldrig trigga.
# Den skulle dessutom kräva en binär variabel (MILP) — en fast kostnad går
# inte att uttrycka i linprog. Säkrningen själv är den fysiska backstoppen.
#
# Varför P_EFT_MARGIN_PCT (Rogers beslut 2026-11-16):
# p_eft_prognos är ett GOLV — minsta genomsnittliga import som krävs för att
# klara fönstret, räknat med att batteriet töms helt. Att sätta tröskeln UNDER
# det värdet skapar ingen marginal, bara en garanterad straffavgift, eftersom
# behovet finns kvar oavsett vad taket säger. Marginalen läggs därför UPPSTRÖMS
# på prognosen (p_eft_prognos x (1 + m)), så att ett något högre faktiskt behov
# fortfarande ligger under effekttaket. Marginalen ska inte läggas i max()-termen:
# då vore den en konstgjord justering av ett ärligt ingångsvärde.


def get_tariff_floor_p_tak(dt: datetime.datetime) -> float:
    """Säsongsgolv P_tak: 1.3 kW (nov, feb, mar), 1.3 kW (dec, jan — sankt
    2026-12-01 med P_TAK_MARGIN_KW 0.3 under det dokumenterade 1.6)."""
    return get_p_dag_floor_kw(dt)


def optimize_v2(soc_now_kwh: float,
                 load_forecast_kw: list,
                 pv_forecast_kw: list,
                 p_in: list,
                 p_out: list,
                 timestamps: list,
                 p3_historical_kw: float = 0.0,
                 p_max_today_kw: float = 0.0,
                 force_effekttariff_tomorrow: bool = False,
                 ev_charge_ordered: bool = False,
                 ev_booking: dict = None,
                 ev_now: datetime.datetime = None,
                 prev_charge_kw: float = 0.0,
                 hour_used_kwh: float = None,
                 hour_threshold_kw: float = None,
                 soc_floor=None):
    """
    Kör QP/HiGHS optimering enligt Specifikation 2026-11.

    hour_used_kwh: netto import (kWh) som redan tagits ur nätet i innevarande
    klocktimme. Förs in i timmedeleffektsraderna som E_now i högerledet, så att
    en pågående timme mäts mot hela timmens medelvärde och inte bara mot de
    kvartar som råkar återstå i horisonten.

    hour_threshold_kw: ANVÄNDS INTE LÄNGRE (2026-11-17). Parametern behålls
    enbart för bakåtkompatibilitet med anropare. Den användes av den tidigare
    "rädda timmen"-raden (7b), som tagits bort — se kommentaren vid dess
    före detta plats. Innevarande timme hanteras nu enbart av rad 7, som har
    slackvariabel (P_peak_excess) och därmed är en prissättning, inte ett hårt
    tak. Se GOM §4.7, som behöver skrivas om.

    soc_floor: golv per kvart (kWh) som ersätter SOC_MIN i SOC-villkoret.
    Används av bufferten (src/buffer.py, Rogers spec 2026-12-27) så att LP:n
    inte får planera uttag ur reserven. None = nuvarande beteende (SOC_MIN
    gäller alla kvartar). Längden måste vara T.
    """
    T = len(timestamps)
    if T == 0:
        return None, "empty_horizon", 0.0, {}

    E_load = np.array(load_forecast_kw) * 0.25
    E_pv = np.array(pv_forecast_kw) * 0.25

    # 1. Identifiera timblock för nätgräns (13.5 kW) och effekttariff
    # Gruppera kvartar efter kalendertimme
    hour_map = {}
    for t, dt in enumerate(timestamps):
        h_key = (dt.date(), dt.hour)
        if h_key not in hour_map:
            hour_map[h_key] = []
        hour_map[h_key].append(t)

    # 2. Elbilsallokering: FAST block (se src/ev_block.py).
    # Blocket väljs en gång och sparas; vid varje kvart minskar bara det
    # återstående behovet. Detta förhindrar att fönstret glider framför sig.
    #
    # ev_booking kan skickas in av anroparen (run_loop) som redan löst bokningen;
    # annars byggs arrayen från ev_booking direkt.
    #     Allt räknas i kvartstal — se src/ev_block.py.
    _q_now = ev_block.q_now(ev_now or timestamps[0])
    ev_grid_kw = np.zeros(T)
    if ev_booking is not None:
        ev_grid_kw = ev_block.build_ev_array(timestamps, ev_booking, _q_now)
    elif ev_charge_ordered:
        # Bakåtkompatibel väg: ingen bokning angiven, men order finns.
        # resolve_booking returnerar (booking, is_new) — packa upp, annars får
        # build_ev_array en tuple och kastar TypeError.
        booking, _ = ev_block.resolve_booking(
            timestamps, p_in, _q_now, True)
        if booking is not None:
            ev_grid_kw = ev_block.build_ev_array(
                timestamps, booking, _q_now)

    # 3. Förbereda P_eft_prognos och P_tröskel för varje effekttariff-dag
    # Dagar som ingår
    tariff_days = set()
    for dt in timestamps:
        is_eff = is_effekttariff_day(dt)
        if force_effekttariff_tomorrow:
            # Tvinga aktiv effekttariff under 07-20 för alla ingående dagar i test/simulering
            if 7 <= dt.hour < 20:
                is_eff = True
        if is_eff and 7 <= dt.hour < 20:
            tariff_days.add(dt.date())

    sorted_tariff_days = sorted(list(tariff_days))
    day_to_idx = {d: i for i, d in enumerate(sorted_tariff_days)}

    # Beräkna P_eft_prognos per tariffdag
    day_eft_prognos = {}
    for d in sorted_tariff_days:
        day_q_indices = [t for t, ts in enumerate(timestamps) if ts.date() == d and 7 <= ts.hour < 20]
        if day_q_indices:
            tot_load_eft = sum(E_load[t] for t in day_q_indices)
            tot_pv_eft = sum(E_pv[t] for t in day_q_indices)
            # Tillgänglig energi från batteri NÄR FÖNSTRET BÖRJAR (fix 2026-12-01).
            #
            # Tidigare: avail_batt = soc_now_kwh - SOC_MIN_KWH, dvs SOC vid
            # PLANERINGSTILLFÄLLET. Mitt i natten är batteriet tomt -> golvet
            # trodde att hela dagsbehovet måste importeras och hamnade ~3x för
            # högt (2,30 i stället för 0,78 kW). Planen själv laddar ju
            # batteriet i förväg (nattladdningen), så vid 07:00 finns energin.
            #
            # Nu räknas den laddning som hinner ske före fönstret. Två tak
            # gäller, och det lägsta vinner:
            #
            #   1. TIDEN  — 10 kW * timmar_innan * ETA_CHG (hur mycket hinns med)
            #   2. PLATSEN — SOC_MAX - soc_now (hur mycket får plats)
            #
            # Plats-taket är det viktiga. Utan det antog formeln att ett
            # nästan tomt batteri hann bli fullt bara det fanns timmar nog —
            # och då hade golvet blivit 0,52 kW även från 16 % SOC, dvs. vi
            # hade bytt en övertro mot en annan. Med båda taken gäller:
            #
            #   tomt batteri mitt i natten  ->  hinner laddas, plats finns
            #   tomt batteri 10 min innan   ->  hinner inte, golvet står kvar
            #
            # Vid beräkningstillfället (first_q = 0) är bägge tilläggen noll och
            # formeln faller tillbaka på exakt det gamla beteendet — fixen rör
            # alltså aldrig innevarande kvart, bara dagar framåt i horisonten.
            #
            # Varför det är rimligt att vara "optimistisk" här: värdet blir
            # p_eft_prognos, som är ett GOLV för vad som är genomförbart.
            # Sätts det för högt slutar villkoret att binda (det var buggen).
            # Sätts det för lågt tvingas LP:n över taket och betalar
            # P_peak_excess till P_TARIFF_RATE = 45 kr/kW — exakt samma pris
            # som den riktiga tariffen. Felet är alltså aldrig dolt: det
            # kostar vad det ska kosta, och LP:n ser det i förväg och kan
            # välja att ladda batteriet i stället. Det är just den
            # självkorrigeringen som uteblir när golvet ligger för högt.
            first_q = day_q_indices[0]
            pre_hours = first_q * 0.25
            headroom_kwh = max(0.0, SOC_MAX_KWH - soc_now_kwh)
            pre_charge_kwh = min(MAX_BATTERY_KW * pre_hours * ETA_CHG, headroom_kwh)
            avail_batt = min(
                SOC_MAX_KWH - SOC_MIN_KWH,
                max(0.0, soc_now_kwh - SOC_MIN_KWH + pre_charge_kwh),
            )
            net_energy_needed = max(0.0, tot_load_eft - tot_pv_eft - avail_batt)
            hours_eft = len(day_q_indices) * 0.25
            # Marginalen läggs här, uppströms — se P_EFT_MARGIN_PCT ovan.
            p_eft_prognos = (net_energy_needed / max(1.0, hours_eft)) * (1.0 + P_EFT_MARGIN_PCT / 100.0)
        else:
            p_eft_prognos = 0.0

        sample_dt = datetime.datetime.combine(d, datetime.time(12, 0), tzinfo=timestamps[0].tzinfo)
        p_tak = get_tariff_floor_p_tak(sample_dt)
        # P_tak = max(P_tak, P_max, P_3, P_eft_prognos)
        # För idag används uppmätt P_max under 07-20. För morgondagen/framtida dagar är P_max ännu 0.
        #
        # p_eft_prognos återinförd 2026-11-17 (Rogers beslut). Den togs bort
        # 2026-11-13 med hänvisning till GOM §4.4: "prognostiserat kvarvarande
        # importbehov kan inte avgöra om en topp blir en av månadens tre högsta
        # — att använda prognosen som tröskel gör taket godtyckligt högt på
        # svaga dagar och låser batteriet."
        #
        # Det argumentet gäller bara om prognosen är ENDA tröskeln. Inne i en
        # max() kan den bara HÖJA taket, aldrig sänka det — så på svaga dagar
        # ger den ett lågt p_eft_prognos och påverkar ingenting. Kvar står den
        # mekanism den skyddade mot: att dygnets energibehov helt enkelt inte
        # ryms under tröskeln, vilket var precis vad som gjorde LP:n infeasible.
        is_today = (d == timestamps[0].date())
        effective_p_max = p_max_today_kw if is_today else 0.0
        p_thresh = max(p_tak, p3_historical_kw, effective_p_max, p_eft_prognos)
        day_eft_prognos[d] = {
            "p_tak": p_tak,
            "p_max": effective_p_max,
            "p_eft_prognos": p_eft_prognos,
            "p_threshold": p_thresh,
            "avail_batt_kwh": avail_batt,
            "net_energy_needed_kwh": net_energy_needed,
            "hours_eft": hours_eft,
        }

    # Fix 6: logga tröskelns komponenter så att marginalen kan kalibreras mot
    # verkligheten i stället för att gissas. p_eft_prognos loggades tidigare
    # aldrig — därför vet vi inte om den typiskt ligger över eller under P3.
    if day_eft_prognos:
        for d in sorted(day_eft_prognos):
            v = day_eft_prognos[d]
            drivande = max((("p_tak", v["p_tak"]), ("P3", p3_historical_kw),
                            ("P_max", v["p_max"]), ("p_eft", v["p_eft_prognos"])),
                           key=lambda kv: kv[1])[0]
            print(f"[TROSKEL] {d} p_tak={v['p_tak']:.2f} P3={p3_historical_kw:.2f} "
                  f"P_max={v['p_max']:.2f} p_eft={v['p_eft_prognos']:.2f} "
                  f"-> p_thresh={v['p_threshold']:.2f} (drivande: {drivande})")
            # Vilket batteri golvet räknade med. Utan den här raden går det
            # inte att skilja "p_eft är hög för att lasten är hög" från
            # "p_eft är hög för att batteriet räknades som tomt".
            print(f"[P_EFT] {d} avail_batt={v['avail_batt_kwh']:.2f} kWh "
                  f"netto_behov={v['net_energy_needed_kwh']:.2f} kWh "
                  f"over {v['hours_eft']:.2f} h")

    # 4. Formulering av optimeringsvariabler:
    # Per kvart t:
    # 0: E_grid_load (kWh)
    # 1..5: E_grid_batt_tier[0..4] (kWh) -> 5 konvexa segment för 0-2, 2-4, 4-6, 6-8, 8-10 kW
    # 6..10: E_batt_load_tier[0..4] (kWh) -> samma 5 segment för URLADDNING
    # 11: E_pv_load (kWh)
    # 12: E_pv_batt (kWh)
    # 13: E_pv_grid (kWh)
    # 14: dP_chg (kWh ändring laddning för växlingsdämpning)
    # 15: dP_dis (kWh ändring urladdning för växlingsdämpning)
    # 16: hy_chg (kWh, min(ladd[t], ladd[t-1]) — rabatt för intilliggande kvart)
    #
    # URLADDNINGSTRAPPAN (2026-12-03): urladdningen var tidigare EN variabel utan
    # segment. Symmetrin med laddningen krävs för att utjämningen ska gälla båda
    # riktningarna — annars kan LP:n lägga hela urladdningen i en enda kvart.
    num_tiers = 5
    tier_caps_kw = [2.0, 2.0, 2.0, 2.0, 2.0]     # Varje steg är 2 kW (totalt 10 kW)
    tier_penalties = [0.04, 0.12, 0.20, 0.28, 0.36] # 0.04 kr/kWh ökande per steg
    HYST_RATE = 0.05                              # 5 öre/kWh rabatt för intilliggande kvart

    num_vars_per_t = 1 + num_tiers + num_tiers + 3 + 2 + 1  # grid_load + 2 trappor + 3 pv + 2 dP + 1 hyst
    base_vars = T * num_vars_per_t

    # Slackvariabler för effekttariff: en variabel P_peak_excess per tariffdag
    num_tariff_days = len(sorted_tariff_days)
    # Slackvariabel för 13.5 kW-taket: en per klocktimme. Se rad 6 nedan.
    num_hours = len(hour_map)
    grid_slack_base = base_vars + num_tariff_days
    total_vars = base_vars + num_tariff_days + num_hours
    hour_to_slack = {h: i for i, h in enumerate(hour_map.keys())}

    c = np.zeros(total_vars)
    # Terminalvärde för batteriets kvarvarande energi vid horisontens slut.
    #
    # Det är priset i horisontens SISTA KVART — inte ett förväntat nattpris och inte
    # ett dygnsmedelvärde (det senare var beteendet före 0.5.1 och gjorde att
    # optimeraren sparade energi mot dyra dagpriser eller panikladdade till 100 %).
    #
    # Modellmässigt är det korrekt: 1 kWh kvar i batteriet vid horisontens slut är
    # värd vad den kvarten kostar, inte vad hela dagen i genomsnitt kostar.
    #
    # ⚠️ MEN horisontens slut styrs av DATATILLGÄNGLIGHET, inte av modellen.
    # `build_price_vector` klipper till kända Nordpool-priser: före ~13:00 (då
    # morgondagens priser publiceras) slutar horisonten vid 23:45 IDAG, efter 13:00
    # vid 23:45 IMORGON. Alltså gör `v_term` ett språng mitt på dagen, från dagens
    # sista pris till morgondagens sista pris — det är ett administrativt snitt i
    # prisdatafilen, inte en parameter som rör sig med marknaden.
    #
    # Konsekvens att känna till: på en dag då horisontens sista kvart råkar vara
    # dagens billigaste blir `v_term = min(p_in)`; en annan dag är den den dyraste.
    # Beteendet är MEDVETET valt (Roger 2026-12-03, bekräftat 2026-12-26 "väg 1"):
    # enklare och mer robust än att härleda ett "rätt" terminalvärde. Ändra det
    # inte utan att först mäta mot en rullande kedja över minst sju dygn — en
    # enskild dags körning bevisar ingenting (se CHANGELOG 0.10.14).
    v_term = float(p_in[-1])

    # Kostnader per variabel
    for t in range(T):
        idx = t * num_vars_per_t
        # E_grid_load: betalar spotpris in
        c[idx + 0] = p_in[t]

        # E_grid_batt_tier_i: betalar spotpris in + cyklingskostnad in + progressivt kW-påslag - terminalvärde
        for i in range(num_tiers):
            c[idx + 1 + i] = p_in[t] + C_CYK_IN + tier_penalties[i] - (v_term * ETA_CHG)

        b_idx = idx + 1 + num_tiers
        # E_batt_load_tier_i: cyklingskostnad ut + terminalvärde + progressivt påslag
        # (symmetri med laddtrappan — se variabellistan ovan)
        for i in range(num_tiers):
            c[b_idx + 0 + i] = C_CYK_OUT + (v_term / ETA_DIS) + tier_penalties[i]

        # Sol
        c[b_idx + 5] = 0.0                           # pv->load (gratis)
        c[b_idx + 6] = C_CYK_IN - (v_term * ETA_CHG) # pv->batt (cykling in men bygger terminalvärde)
        c[b_idx + 7] = -p_out[t]                     # pv->grid (intäkt!)

        # Växlingsdämpning: 2 öre per kWh ändring mellan kvartar, båda riktningarna
        c[b_idx + 8] = 0.02                          # dP_chg
        c[b_idx + 9] = 0.02                          # dP_dis

        # Hysteres: rabatt när laddning pågår i två kvartar i följd.
        # Negativ koefficient => LP:n maximerar hy, och de två taken nedan
        # tvingar hy = min(ladd[t], ladd[t-1]).
        c[b_idx + 10] = -HYST_RATE

    # Kostnad för att överskrida tröskeln under effekttariff
    for d_idx in range(num_tariff_days):
        c[base_vars + d_idx] = P_TARIFF_RATE

    # Kostnad för att överskrida 13.5 kW-taket (dyrare än tariffen — se P_GRID_LIMIT_RATE)
    for h_idx in range(num_hours):
        c[grid_slack_base + h_idx] = P_GRID_LIMIT_RATE

    # Bivillkor
    A_eq = []
    b_eq = []
    A_ub = []
    b_ub = []

    # Redan importerad energi i innevarande klocktimme (E_now).
    #
    # En klocktimme är alltid 1,0 h. När horisonten börjar mitt i en timme
    # innehåller hour_map bara de kvartar som ÅTERSTÅR av den timmen — men
    # timmedeleffekten mäts över hela timmen. Utan E_now i högerledet skulle
    # LP:n tro att timmen började nu och tillåta full effekt, vilket är precis
    # den blindfläck som "rädda timmen" tidigare kompenserade för.
    cur_hour_key = (timestamps[0].date(), timestamps[0].hour)
    hour_elapsed_kwh = {}
    if hour_used_kwh is not None:
        hour_elapsed_kwh[cur_hour_key] = max(0.0, float(hour_used_kwh))

    # 1. Husets lastbalans varje kvart: E_grid_load + E_batt_load + E_pv_load == E_load[t]
    for t in range(T):
        idx = t * num_vars_per_t
        b_idx = idx + 1 + num_tiers
        row = np.zeros(total_vars)
        row[idx + 0] = 1.0     # grid_load
        for i in range(num_tiers):
            row[b_idx + 0 + i] = 1.0   # batt_load-tiers
        row[b_idx + 5] = 1.0   # pv_load
        A_eq.append(row)
        b_eq.append(E_load[t])

    # 2. Solens balans varje kvart: E_pv_load + E_pv_batt + E_pv_grid == E_pv[t]
    for t in range(T):
        idx = t * num_vars_per_t
        b_idx = idx + 1 + num_tiers
        row = np.zeros(total_vars)
        row[b_idx + 5] = 1.0   # pv_load
        row[b_idx + 6] = 1.0   # pv_batt
        row[b_idx + 7] = 1.0   # pv_grid
        A_eq.append(row)
        b_eq.append(E_pv[t])

    # 3. Växlingsdämpning, BÅDA riktningarna:
    #    dP_chg[t] >= |ladd[t] - ladd[t-1]|
    #    dP_dis[t] >= |urladdn[t] - urladdn[t-1]|
    # Två olikheter per riktning ger absolutbeloppet utan abs().
    # Urladdningsdelen tillkom 2026-12-03 (symmetri; urladdningen drevs förut
    # utan dämpning och kunde slå av och på mellan kvartar).
    for t in range(T):
        idx = t * num_vars_per_t
        b_idx = idx + 1 + num_tiers

        for off_dp, off_src, is_charge in ((b_idx + 8, idx + 1, True),
                                           (b_idx + 9, b_idx + 0, False)):
            row_pos = np.zeros(total_vars)
            row_neg = np.zeros(total_vars)
            row_pos[off_dp] = -1.0
            row_neg[off_dp] = -1.0

            for i in range(num_tiers):
                row_pos[off_src + i] += 1.0
                row_neg[off_src + i] -= 1.0

            if t > 0:
                prev_idx = (t - 1) * num_vars_per_t
                prev_src = (prev_idx + 1) if is_charge else (prev_idx + 1 + num_tiers)
                for i in range(num_tiers):
                    row_pos[prev_src + i] -= 1.0
                    row_neg[prev_src + i] += 1.0
                A_ub.append(row_pos); b_ub.append(0.0)
                A_ub.append(row_neg); b_ub.append(0.0)
            else:
                # t == 0: jämför mot föregående kvarts faktiska effekt.
                # Urladdningen vid horisontens start är inte känd på samma sätt
                # som laddningen; 0,0 är ett konservativt val (ingen dämpning
                # mot det förflutna den första kvarten).
                prev_e = (prev_charge_kw * 0.25) if is_charge else 0.0
                A_ub.append(row_pos); b_ub.append(prev_e)
                A_ub.append(row_neg); b_ub.append(-prev_e)

    # 3b. Hysteres: hy_chg[t] <= ladd[t] OCH hy_chg[t] <= ladd[t-1]
    #     Med negativ kostnad (-HYST_RATE) maximerar LP:n hy, så de två taken
    #     tvingar hy = min(ladd[t], ladd[t-1]). Ger en kontinuitetsrabatt som
    #     motverkar att en påbörjad laddning bryts av en liten prisändring.
    #
    #     OBS: hy_chg[0] MÅSTE ha eget tak. Utan det har variabeln negativ
    #     kostnad och ingen övre gräns, och LP:n blir obegränsad (HiGHS:
    #     "The problem is unbounded"). Fällan kostade en felsökning 2026-12-03.
    for t in range(T):
        idx = t * num_vars_per_t
        b_idx = idx + 1 + num_tiers
        row = np.zeros(total_vars)
        row[b_idx + 10] = 1.0
        if t == 0:
            A_ub.append(row); b_ub.append(0.0)
        else:
            for i in range(num_tiers):
                row[idx + 1 + i] -= 1.0
            A_ub.append(row); b_ub.append(0.0)

            row2 = np.zeros(total_vars)
            row2[b_idx + 10] = 1.0
            prev_idx = (t - 1) * num_vars_per_t
            for i in range(num_tiers):
                row2[prev_idx + 1 + i] -= 1.0
            A_ub.append(row2); b_ub.append(0.0)

    # 4. Batteriets maxgräns urladdning per kvart: sum(tiers) <= 10 kW * 0.25 = 2.5 kWh
    #    (trappan kan aldrig nå över taket ändå — 5 x 0,5 = 2,5 — men raden är
    #    kvar som explicit skydd om stegstorlekarna ändras)
    for t in range(T):
        idx = t * num_vars_per_t
        b_idx = idx + 1 + num_tiers
        row = np.zeros(total_vars)
        for i in range(num_tiers):
            row[b_idx + 0 + i] = 1.0
        A_ub.append(row)
        b_ub.append(MAX_BATTERY_KW * 0.25)

    # 5. SOC-ackumulering och gränser (3.75 kWh <= SOC <= 25.0 kWh)
    # SOC(k) = SOC_now + sum_{t=0}^{k-1} [ ETA_CHG*(grid_batt + pv_batt) - (1/ETA_DIS)*batt_load ]
    for k in range(1, T + 1):
        row_upper = np.zeros(total_vars)
        row_lower = np.zeros(total_vars)
        for t in range(k):
            idx = t * num_vars_per_t
            b_idx = idx + 1 + num_tiers
            for i in range(num_tiers):
                row_upper[idx + 1 + i] += ETA_CHG
                row_lower[idx + 1 + i] -= ETA_CHG
            row_upper[b_idx + 6] += ETA_CHG     # pv_batt
            row_lower[b_idx + 6] -= ETA_CHG
            for i in range(num_tiers):
                row_upper[b_idx + 0 + i] -= (1.0 / ETA_DIS) # batt_load-tiers
                row_lower[b_idx + 0 + i] += (1.0 / ETA_DIS)

        # SOC(k) <= SOC_MAX_KWH
        A_ub.append(row_upper)
        b_ub.append(SOC_MAX_KWH - soc_now_kwh)

        # SOC(k) >= golv(k-1). Utan buffert är golvet SOC_MIN_KWH för alla
        # kvartar (oförändrat beteende). Med buffert höjs golvet i tariff-
        # fönstret så att LP:n inte får planera uttag ur reserven.
        floor_k = SOC_MIN_KWH
        if soc_floor is not None and (k - 1) < len(soc_floor):
            floor_k = max(SOC_MIN_KWH, float(soc_floor[k - 1]))
        A_ub.append(row_lower)
        b_ub.append(soc_now_kwh - floor_k)

    # 6. Max timmedeleffekt nät: Högst 13.5 kW över varje klocktimme
    # Timmedeleffekt = sum_{q in timme} (E_grid_load + sum(E_grid_batt) + E_ev_grid) <= 13.5 kWh
    #
    # Divisorn är ALLTID 1,0 h: en klocktimme är en timme, oavsett hur många av
    # dess kvartar som råkar finnas i horisonten. För en pågående timme läggs den
    # redan importerade energin (E_now) till i högerledet i stället.
    for h_key, quarters in hour_map.items():
        row_hour = np.zeros(total_vars)
        ev_energy_hour = sum(ev_grid_kw[q] * 0.25 for q in quarters)
        for q in quarters:
            idx = q * num_vars_per_t
            row_hour[idx + 0] += 1.0 # grid_load
            for i in range(num_tiers):
                row_hour[idx + 1 + i] += 1.0 # grid_batt

        # sum(E_kvar) + E_now <= 13.5 kW * 1,0 h - E_ev + slack
        #
        # SLACK INFÖRD 2026-11-17 (Rogers beslut).
        #
        # Raden var tidigare hård, med hogerledet klampat till 0 nar timmen
        # redan var forbrukad. Det gjorde LP:n infeasible sa fort lasten
        # oversteg 13.5 kW en hel timme (test: 15 kW last -> INFEASIBLE,
        # oavsett SOC). Men taket ar inte fysiskt: vi skriver aldrig nagon
        # natimportgrans till inverteraren (registret
        # peak_max_usable_grid_power, 13 000 W, skrivs aldrig av koden).
        # Huset far sin effekt - vaxelriktaren prioriterar self-use och tar
        # resten fran natet. Ett hart tak i LP:n ar darfor en logn om
        # verkligheten, och "infeasible" betyder aldrig "omojligt i huset",
        # bara "omojligt i modellen".
        #
        # Priset ar P_GRID_LIMIT_RATE (90 kr/kW), hogre an tariffens 45,
        # eftersom ett fjarde overskridande enligt avtalet hissar honom till
        # 43 kW. Se kommentaren vid konstanten.
        #
        # max(0.0, ...) ar borttagen: nar E_now redan overstiger taket ska
        # hogerledet fa bli negativt sa att slacken absorberar overskottet.
        # Med klamningen tvingades resten av timmen till noll import, vilket
        # ar precis den omojlighet som dödade de tre korningarna 2026-11-12.
        e_now = hour_elapsed_kwh.get(h_key, 0.0)
        row_hour[grid_slack_base + hour_to_slack[h_key]] = -1.0
        A_ub.append(row_hour)
        b_ub.append(MAX_GRID_HOUR_KW * 1.0 - ev_energy_hour - e_now)

    # 7. Effekttariff: timmedeleffekt under 07-20 vardagar <= P_tröskel + P_peak_excess
    #
    # Tariffen mäts som medeleffekt över en FAST klocktimme (minut 00-00).
    # Divisorn är därför alltid 1,0 h — aldrig antalet kvartar som råkar återstå.
    # För innevarande timme läggs E_now (redan importerad energi) i högerledet:
    #
    #     (E_now + sum(E_kvar)) / 1,0 h  <=  p_thresh + P_peak_excess
    # <=>  sum(E_kvar) - 1,0*P_peak_excess <= p_thresh - E_now
    #
    # Det gör "rädda timmen" till en inneboende egenskap hos prisfunktionen i
    # stället för en separat heuristik.
    for h_key, quarters in hour_map.items():
        d, h = h_key
        # Kontrollera om denna timme är under aktiv effekttariff
        is_eff = (d in sorted_tariff_days and 7 <= h < 20)
        if is_eff:
            d_idx = day_to_idx[d]
            p_thresh = day_eft_prognos[d]["p_threshold"]
            e_now = hour_elapsed_kwh.get(h_key, 0.0)

            row_eff = np.zeros(total_vars)
            ev_energy_hour = sum(ev_grid_kw[q] * 0.25 for q in quarters)
            for q in quarters:
                idx = q * num_vars_per_t
                row_eff[idx + 0] += 1.0 # grid_load
                for i in range(num_tiers):
                    row_eff[idx + 1 + i] += 1.0 # grid_batt

            row_eff[base_vars + d_idx] = -1.0
            A_ub.append(row_eff)
            b_ub.append(p_thresh * 1.0 - ev_energy_hour - e_now)

            # Kvartsbegränsning: förhindra att en enskild kvart spikar upp mot 10-13 kW
            # och chansar på att efterföljande kvartar parerar ned.
            # Max nätimport per kvart under 07-20 begränsas till p_thresh + P_peak_excess
            for q in quarters:
                idx = q * num_vars_per_t
                row_q = np.zeros(total_vars)
                row_q[idx + 0] += 1.0  # grid_load
                for i in range(num_tiers):
                    row_q[idx + 1 + i] += 1.0  # grid_batt
                row_q[base_vars + d_idx] = -0.25
                A_ub.append(row_q)
                b_ub.append(p_thresh * 0.25 - ev_grid_kw[q] * 0.25)

    # 7b. BORTTAGEN 2026-11-17 (Rogers beslut).
    #
    # "Rädda timmen" lades ursprungligen som ett hart skyddsnat HAR (utan
    # slackvariabel) med motiveringen att specen §4.7 kravde att timmen SKA
    # raddas - det var ingen avvagning. Det visade sig ha tva problem:
    #
    # 1. Rad 7 ovan mater redan innevarande timme korrekt, eftersom E_now
    #    ligger i hogerledet dar (hour_elapsed_kwh). 7b gjorde alltsa samma
    #    sak en gang till, men utan slack och med en troskel som ibland var
    #    strangare (p_now = max(p_tak, P3), utan P_max och utan prognos).
    #    Matt 2026-11-16: rad 7 ensam gav 1,20 kW import i q0, 7b stramade
    #    at till 0,76 kW - utan att det fanns nagon verklig kostnad bakom.
    #
    # 2. Utan slackvariabel kunde raden gora LP:n infeasible. Var budgeten
    #    redan forbrukad klipptes den till 0 med max(0.0, ...), vilket
    #    tvingade all import i resten av timmen till exakt noll - omojligt
    #    med tomt batteri. Tre korningar 2026-11-12 (16:30, 17:00, 18:00)
    #    dog exakt sa, med SOC pa eller under golvet.
    #
    # Rogers beslut 2026-11-16: aven 7b ska vara en prissattning (45 kr/kW),
    # inte en garanti. Da ar den identisk med rad 7 och tillfor ingenting.
    # Specen §4.7 ("timmen SKA raddas, inte en avvagning") behover skrivas om.
    #
    # Argument for borttagningen som Roger formulerade det: vart eget
    # nattak i inverteraren ar inte hart. Huset far sin effekt - vaxelriktaren
    # prioriterar self-use och tar resten fran natet. Ett hart tak i LP:n ar
    # darfor en logn om verkligheten: infeasible ar aldrig "omojligt i huset",
    # bara "omojligt i modellen".

    # Variabelgränser (bounds)
    bounds = []
    for t in range(T):
        idx = t * num_vars_per_t
        bounds.append((0.0, None)) # grid_load
        for i in range(num_tiers):
            bounds.append((0.0, tier_caps_kw[i] * 0.25)) # grid_batt tiers (max 2 kW per tier = 0.5 kWh)
        for i in range(num_tiers):
            bounds.append((0.0, tier_caps_kw[i] * 0.25)) # batt_load tiers (urladdning, symmetrisk)
        bounds.append((0.0, None))                     # pv_load
        bounds.append((0.0, MAX_BATTERY_KW * 0.25))     # pv_batt
        bounds.append((0.0, None))                     # pv_grid
        bounds.append((0.0, None))                     # dP_chg
        bounds.append((0.0, None))                     # dP_dis
        bounds.append((0.0, None))                     # hy_chg (taket sätts som bivillkor)

    for d_idx in range(num_tariff_days):
        bounds.append((0.0, None))                     # P_peak_excess

    for h_idx in range(num_hours):
        bounds.append((0.0, None))                     # slack mot 13.5 kW-taket

    # Kör HiGHS linjär/konvex optimerare
    res = scipy.optimize.linprog(c, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq, bounds=bounds, method="highs")
    if not res.success:
        return None, f"failed: {res.message}", 0.0, day_eft_prognos

    sol = res.x

    # Tolka resultat och bygg plan
    plan = []
    curr_soc = soc_now_kwh

    for t in range(T):
        dt = timestamps[t]
        idx = t * num_vars_per_t
        b_idx = idx + 1 + num_tiers

        g_load = sol[idx + 0]
        g_batt = sum(sol[idx + 1 + i] for i in range(num_tiers))
        b_load = sum(sol[b_idx + 0 + i] for i in range(num_tiers))
        p_load = sol[b_idx + 5]
        p_batt = sol[b_idx + 6]
        p_grid = sol[b_idx + 7]
        ev_kw = ev_grid_kw[t]

        # SOC vid kvartens start
        soc_start_kwh = curr_soc
        soc_start_pct = (soc_start_kwh / NOMINAL_CAPACITY_KWH) * 100.0

        # Beräkna SOC vid kvartens slut
        curr_soc += ETA_CHG * (g_batt + p_batt) - (1.0 / ETA_DIS) * b_load
        curr_soc = max(SOC_MIN_KWH, min(SOC_MAX_KWH, curr_soc))
        soc_end_kwh = curr_soc
        soc_end_pct = (soc_end_kwh / NOMINAL_CAPACITY_KWH) * 100.0

        grid_imp_kw = (g_load + g_batt) / 0.25 + ev_kw
        grid_chg_kw = g_batt / 0.25
        dis_kw = b_load / 0.25
        pv_exp_kw = p_grid / 0.25

        d_str = dt.date()
        p_thresh = day_eft_prognos[d_str]["p_threshold"] if d_str in day_eft_prognos else None

        plan.append({
            "time": dt.isoformat(),
            "time_str": dt.strftime("%a %H:%M"),
            "hour": dt.hour,
            "minute": dt.minute,
            "load_kw": round(float(load_forecast_kw[t]), 2),
            "pv_kw": round(float(pv_forecast_kw[t]), 2),
            "ev_grid_kw": round(float(ev_kw), 2),
            "grid_import_kw": round(float(grid_imp_kw), 2),
            "grid_charge_kw": round(float(grid_chg_kw), 2),
            "discharge_kw": round(float(dis_kw), 2),
            "grid_export_kw": round(float(pv_exp_kw), 2),
            "soc_kwh": round(float(soc_start_kwh), 2),
            "soc_pct": round(float(soc_start_pct), 1),
            "soc_end_kwh": round(float(soc_end_kwh), 2),
            "soc_end_pct": round(float(soc_end_pct), 1),
            "price_in": round(float(p_in[t]), 3),
            "price_out": round(float(p_out[t]), 3),
            "tariff_threshold_kw": round(float(p_thresh), 2) if p_thresh is not None else None
        })

    return plan, "optimal", res.fun, day_eft_prognos


def build_plan_payload(plan, *, soc_now_pct=None, extra=None):
    """Bygger state + attribut for sensor.batterycontrol_plan (spec 8.2).

        state      = arbetslaget for nuvarande kvart (work-mode)
        attributes = {"plan": [<kvartsobjekt>...], ...}

    Ersatter den tidigare kvartsplanen (kolumnformat). Skillnaden ar att
    posterna nu ar FULLA planobjekt med ett fast faltkontrakt, identiskt med
    sensor.batterycontrol_now - sa att grafen kan lagga dem pa samma axel.

    Detta objekt ar MEDVETET for stort for recordern (192 kvartar ~29 kB mot
    gransen 16 384 B). Planen ska inte sparas i historiken; den ar en prognos
    som blir inaktuell var 15:e minut. Darfor star sensor.batterycontrol_plan
    i `recorder: exclude:` i configuration.yaml. `now`-sensorn, som ar liten
    och bar det som faktiskt hant, sparas och blir historiken.

    Returnerar (state, attributes).
    """
    if not plan:
        return "idle", {"plan": []}

    objects = view_module.build_plan_objects(
        plan, eta_chg=ETA_CHG, eta_dis=ETA_DIS)

    q0 = plan[0]
    # Arbetslaget for nuvarande kvart. Tariffonstret avgor bara HUR
    # urladdning/inaktivitet utforas, aldrig OM batteriet laddar (se
    # battery_control.choose_mode).
    now_local = datetime.datetime.now(zoneinfo.ZoneInfo("Europe/Stockholm"))
    is_tariff_window = is_effekttariff_day(now_local) and 7 <= now_local.hour < 20
    state = bc.work_mode(
        charge_kw=q0.get("grid_charge_kw", 0.0),
        discharge_kw=q0.get("discharge_kw", 0.0),
        is_tariff_window=is_tariff_window,
    )

    attrs = {
        "friendly_name": "Batteristyrning Plan",
        "unit_of_measurement": None,
        # Toppniva: metadata som inte ar en serie over tid.
        "start": objects[0]["time"],
        "quarters": len(objects),
        "step_minutes": 15,
        "generated": now_local.isoformat(timespec="seconds"),
        "soc_now": round(float(soc_now_pct), 1) if soc_now_pct is not None else None,
        "soc_kwh_nominal": NOMINAL_CAPACITY_KWH,
        # Enheter for falten, sa att en HA-konsument slipper gissa.
        "units": {
            "battery_kw": "kW (+ urladdning, - laddning)",
            "grid_import_kw": "kW", "load_kw": "kW", "pv_kw": "kW",
            "soc_pct": "%", "price_in": "SEK/kWh", "price_out": "SEK/kWh",
        },
        "plan": objects,
    }
    # `unit_of_measurement: None` far inte serialiseras som strängen "None".
    attrs.pop("unit_of_measurement")
    if extra:
        attrs.update(extra)
    return state, attrs


def main():
    """Huvudfunktion för körning av v2 LP-optimering och publicering till Home Assistant.

    Returnerar True om en plan publicerades, False om optimeringen misslyckades.
    Anroparen MÅSTE kontrollera detta: en misslyckad körning lämnar kvar
    föregående kvarts plan i sensor.batterycontrol_plan_now, och att styra på
    den är att styra på inaktuella data (se run_loop.py).
    """
    client = HAPriceAndStateClient()

    # 1. Läs aktuellt SOC från Solis
    soc_state = client.get_state("sensor.solis_s6_eh1p_battery_soc")
    soc_pct = float(soc_state.get("state", 20.0)) if soc_state else 20.0
    soc_kwh = (soc_pct / 100.0) * NOMINAL_CAPACITY_KWH

    # 2. Läs prognoser från HA
    load_state = client.get_state("sensor.batterycontrol_load_forecast_now")
    pv_state = client.get_state("sensor.batterycontrol_pv_forecast_now")

    if not load_state or "forecast_48h_kw" not in load_state.get("attributes", {}):
        print("Kunde inte läsa lastprognos från HA. Kör forecast.py först.")
        client.close()
        return False

    load_forecast = load_state["attributes"]["forecast_48h_kw"]
    pv_forecast = pv_state["attributes"]["forecast_48h_kw"] if pv_state else [0.0]*192

    tz_local = zoneinfo.ZoneInfo("Europe/Stockholm")
    now = datetime.datetime.now(tz_local)
    minute = (now.minute // 15) * 15
    base = now.replace(minute=minute, second=0, microsecond=0)
    timestamps = [base + datetime.timedelta(minutes=15 * i) for i in range(192)]

    p_in, p_out, valid_timestamps = build_price_vector(client, timestamps)
    T = len(valid_timestamps)
    load_f = load_forecast[:T]
    pv_f = pv_forecast[:T]

    # 3. Kontrollera elbilsorder från HA (input_boolean.ev_charge_order_10kwh)
    ev_order_state = client.get_state("input_boolean.ev_charge_order_10kwh")
    ev_order_active = (ev_order_state and ev_order_state.get("state") == "on")

    # 3b. Lös elbilsblocket EN gång och spara det. Fönstret är fast förankrat
    #     i tiden — bara det återstående behovet krymper per kvart.
    #     All jämförelse sker på KVARTSTAL (se src/ev_block.py). Skälet är mätt:
    #     2026-12-17 slutade blocket 01:30:00 och körningen kom 01:30:00,4 —
    #     fyra tiondels sekunder gjorde att natten ansågs slut och ett nytt block
    #     bokades. Ett heltal kan inte tippa på det sättet.
    ev_booking = None
    q_now = ev_block.q_now(now)
    if ev_order_active:
        order_id_attr = (ev_order_state.get("attributes") or {}).get("order_id")
        ev_booking, ev_is_new = ev_block.resolve_booking(
            valid_timestamps, p_in, q_now, True, order_id=order_id_attr)
        if ev_is_new and ev_booking:
            print(f"[ELBIL] Nytt laddblock bokat: "
                  f"{ev_block.fmt_block(ev_booking, tz_local)} "
                  f"({ev_booking['kw']} kW)")
        elif ev_booking:
            rem, elapsed = ev_block.quarters_remaining(ev_booking, q_now)
            print(f"[ELBIL] Fast block {ev_block.fmt_block(ev_booking, tz_local)}, "
                  f"{rem} kvartar kvar ({rem*0.25:.2f} h), {elapsed} förbrukade")
        else:
            # Ordern är aktiv men resolve_booking valde inget block. Det finns
            # TVÅ helt olika skäl, och loggen måste skilja dem åt — samma text
            # för båda kostade en felsökning 2026-12-18:
            #
            #   a) förra natten är levererad och det är fortfarande samma natt
            #      (buggfixen: ingen ombokning),
            #   b) prishorisonten når inte nattfönstret, så det FINNS inget block
            #      att välja. Morgondagens Nordpool-priser publiceras ~13:00, så
            #      före dess slutar horisonten vid 23:45 idag och fönstret
            #      22:00-07:00 ryms inte. Blocket bokas alltså först efter 13.
            #      Det är sedan länge normalt, inte ett fel.
            #
            # Flaggan är en STÅENDE önskan, inte ett engångskommando: en senare
            # natt faller igenom till ett nytt blockval av sig självt. Skriv
            # inte "toggla flaggan" här — det var sant i 0.10.10 och är fel
            # sedan 0.10.11 (se night_key() i src/ev_block.py).
            _b = ev_block.load_booking()
            _har = valid_timestamps[-1].strftime("%H:%M") if valid_timestamps else "?"
            if _b is not None and _b.get("completed"):
                print(f"[ELBIL] Forra natten ar levererad - inget nytt block. "
                      f"Horisonten racker till {_har}.")
            else:
                print(f"[ELBIL] Inget laddblock kunde valjas - horisonten racker "
                      f"bara till {_har}, nattfonstret 22-07 ryms inte. "
                      f"Blocket bokas nar morgondagens priser kommer (~13).")
    else:
        # Order av: glöm gammal bokning så nästa order får ett färskt block.
        ev_block.clear_booking()

    # Uppdatera och hämta månadens effekttoppar P1, P2, P3 samt dagens P_max från HA
    p1_peak, p2_peak, p3_hist, p_max_today, last_q_kw = peak_tracker.update_and_get_peaks(client, now)
    print(f"[EFFEKTAVGIFT] Aktuella toppar: P1={p1_peak} kW, P2={p2_peak} kW, P3={p3_hist} kW | P_max idag={p_max_today} kW | Senaste kvart={last_q_kw} kW")

    # 3c. "Rädda timmen": mät vad innevarande klocktimme redan förbrukat så att
    #     LP:n inte tillåter full effekt i de kvarvarande kvartarna.
    #
    #     KÖRS DYGNET RUNT sedan 2026-12-04.
    #
    #     Fram till dess låg hela anropet innanför `is_effekttariff_day(now) and
    #     7 <= now.hour < 20`, medan 13,5 kW-raden längre ned i denna funktion
    #     gäller ALLA klocktimmar. Utanför fönstret blev hour_used_kwh = None,
    #     alltså E_now = 0, och varje kvartskörning fick en NY full budget på
    #     13,5 kWh. Nattladdningen trappade därför upp obemärkt:
    #
    #       2 dec 23:00-24:00  ladda 0 -> 6 -> 8 -> 10 kW  = 14,37 kWh
    #
    #     Taket var alltså verksamt bara inne i tariffönstret, där importen
    #     aldrig är i närheten av det (mätt 30 nov-4 dec: högsta timme i
    #     fönstret 3,03 kWh, median 1,03). Utanför fönstret, där nattladdningen
    #     ligger, var det blint.
    #
    #     Tröskeln här används BARA till diagnostiken (allowed_kw/over_kw och
    #     describe-raden) samt till hour_threshold_kw, som LP:n inte läser
    #     (ANVÄNDS INTE sedan 2026-11-17). LP:n styrs enbart av hour_used_kwh.
    #     Inne i fönstret är tröskeln samma som tariffraden använder
    #     (max(p_tak, P3)); utanför finns ingen tariff att mäta mot, så där
    #     rapporteras avtalsgränsen MAX_GRID_HOUR_KW.
    rescue_progress = None
    hour_used_kwh = None
    hour_threshold_kw = None
    try:
        if is_effekttariff_day(now) and 7 <= now.hour < 20:
            p_tak_now = get_tariff_floor_p_tak(now)
            # Prognosen för dagen finns först efter att day_eft_prognos byggts,
            # men p_eft_prognos är en konservativ skattning som bara höjer taket.
            # Använd det som redan är känt här; P3 är i praktiken styrande.
            p_now = max(p_tak_now, p3_hist)
        else:
            p_now = MAX_GRID_HOUR_KW
        rescue_progress = rescue_hour_mod.hour_progress(client, now, p_now)
        hour_used_kwh, hour_threshold_kw = rescue_hour_mod.apply_to_optimizer(
            rescue_progress, p_now)
        print(rescue_hour_mod.describe(rescue_progress))
    except Exception as exc:
        print(f"[RADDA TIMMEN] kunde inte berakna: {exc}")
        hour_used_kwh = hour_threshold_kw = None

    print(f"Startar v2 HiGHS LP-optimering: SOC={soc_pct:.1f}% ({soc_kwh:.2f} kWh), horisont T={T} kvartar ({T/4:.2f} h).")
    t0 = time.time()

    # 4b. Buffert under effektklumpen (Rogers spec 2026-12-27).
    #     Reserven ligger UNDER den planerade urladdningen: LP:n får inte
    #     planera uttag ur den, bara inverterns peak-shaving får använda den
    #     i realtid. Storleken läses vid fönstrets INGÅNG och trappas ned
    #     linjärt till buffer_end_kwh vid 20:00, så att resten frigörs
    #     successivt till LP:n. Se src/buffer.py för varför golvet måste vara
    #     absolut per klockslag och klamrat mot laddförmåga (båda mätta).
    #
    #     Reserven kostar bara på tariffdagar: ingen topp kan slås på
    #     helgen, så där är behovet 0 och varje kWh som hålls tillbaka är
    #     ren förlust (mätt: 24-27 dec 2026 gav ~25 kr/mån för noll nytta).
    buffer_kwh = _read_float(client, "input_number.batterycontrol_buffer_kwh",
                             buffer_mod.DEFAULT_BUFFER_KWH)
    buffer_end_kwh = _read_float(client, "input_number.batterycontrol_buffer_end_kwh",
                                 buffer_mod.DEFAULT_BUFFER_END_KWH)
    soc_floor = buffer_mod.soc_floor_series(
        valid_timestamps, soc_kwh, SOC_MIN_KWH, buffer_kwh, buffer_end_kwh)
    # Hur mycket reserv golvet faktiskt kräver — 0 på helgen, och kapat till
    # vad batteriet hinner ladda. `avail` mäter vad som finns att skydda NU.
    floor_demand = max(soc_floor) - SOC_MIN_KWH
    avail = min(buffer_mod.buffer_available_kwh(soc_kwh, SOC_MIN_KWH, buffer_kwh),
                floor_demand if floor_demand > 0 else 0.0)
    if floor_demand < 0.005:
        print(f"[BUFFERT] ingen buffert i fonstret - "
              f"{'helgdag/utanfor tariffsasong' if not is_effekttariff_day(now) else 'inget behov'}"
              f", golv = SOC_MIN ({SOC_MIN_KWH:.2f} kWh)")
    else:
        print(f"[BUFFERT] behov {floor_demand:.2f} kWh vid "
              f"{buffer_mod.WINDOW_START_HOUR:02d}:00 -> {buffer_end_kwh:.2f} kWh vid "
              f"{buffer_mod.WINDOW_END_HOUR:02d}:00, tillgangligt nu {avail:.2f} kWh "
              f"(SOC {soc_pct:.1f}%), golv i fonstret "
              f"{max(soc_floor):.2f} kWh ({(max(soc_floor)/NOMINAL_CAPACITY_KWH*100):.1f}%)")

    plan, status, obj_val, day_eft = optimize_v2(
        soc_now_kwh=soc_kwh,
        load_forecast_kw=load_f,
        pv_forecast_kw=pv_f,
        p_in=p_in,
        p_out=p_out,
        timestamps=valid_timestamps,
        p3_historical_kw=p3_hist,
        p_max_today_kw=p_max_today,
        ev_charge_ordered=ev_order_active,
        ev_booking=ev_booking,
        ev_now=now,
        hour_used_kwh=hour_used_kwh,
        hour_threshold_kw=hour_threshold_kw,
        soc_floor=soc_floor,
    )
    elapsed = time.time() - t0

    if not plan:
        print(f"Optimeringen misslyckades: {status}")
        client.close()
        return False

    print(f"Optimering löst på {elapsed:.3f} s! Status: {status}")
    q0 = plan[0]
    q0_start = valid_timestamps[0].strftime("%H:%M")
    q0_end = (valid_timestamps[0] + datetime.timedelta(minutes=15)).strftime("%H:%M")
    print(f"Första kvarten ({q0_start} -> {q0_end}, {valid_timestamps[0].strftime('%Y-%m-%d')}):")
    print(f"  Nätladdning:      {q0['grid_charge_kw']} kW")
    print(f"  Urladdning:       {q0['discharge_kw']} kW")
    print(f"  Nätimport:        {q0['grid_import_kw']} kW")
    print(f"  Elbil:            {q0['ev_grid_kw']} kW")
    print(f"  Beräknad SOC:     {q0['soc_pct']}% -> {q0.get('soc_end_pct', q0['soc_pct'])}%")

    # Konvertera plan för bakåtkompatibilitet med v1 sensorer och plot
    plan_compat = []
    for p in plan:
        p_comp = dict(p)
        p_comp["datetime"] = p["time"]
        p_comp["charge_kw"] = p["grid_charge_kw"]  # v2: ren nätladdning
        p_comp["soc_percent"] = p["soc_pct"]
        plan_compat.append(p_comp)

    ev_charge_now = (q0["ev_grid_kw"] > 0.05)
    ev_plan_quarters = [p["time"] for p in plan if p["ev_grid_kw"] > 0.05]

    optimal_p_dag = max([d_info.get("p_threshold", 0.0) for d_info in day_eft.values()] or [0.0])

    # Publicera optimeringsplanen till HA
    client.post_state(
        "sensor.batterycontrol_plan_now",
        "Laddar" if q0["grid_charge_kw"] > 0.1 else ("Laddar ur" if q0["discharge_kw"] > 0.1 else "Väntar"),
        {
            "friendly_name": "Batteristyrning Optimeringsplan",
            "next_charge_kw": q0["grid_charge_kw"],
            "next_grid_charge_kw": q0["grid_charge_kw"],
            "next_pv_charge_kw": 0.0,
            "next_discharge_kw": q0["discharge_kw"],
            # Planens natimport for kvarten. Styrlage (c)/(e) satter inverterns
            # peak_shaving-tak till detta varde - det ar samma storhet som
            # balansformeln Phus - Ppv = Pnat + Pbatt loser ut.
            "next_grid_import_kw": q0.get("grid_import_kw", 0.0),
            # Effekttariffens troskel for innevarande kvart. Lage e satter
            # inverterns importtak till detta varde (2026-12-08) - utan
            # nyckeln har har faller styrningen tillbaka pa avtalstaket
            # 14 kW och peak shaving binder aldrig. `None` utanfor fonstret.
            #
            # ANLEDNINGEN till att den maste sta i plan_now OCH inte bara i
            # batterycontrol_plan: run_loop.py:178 laser `_plan_now`. Att lagga
            # vardet bara i den stora planen ar en tyst no-op - exakt samma
            # fel som p_threshold_kw hade innan den har raden fanns.
            "p_threshold_kw": q0.get("tariff_threshold_kw"),
            "target_soc_percent": q0["soc_pct"],
            # Priset for innevarande kvart. run_loop publicerar det i
            # batterycontrol_now, sa att det uppmatta objektet bär samma
            # priser som planens - annars skulle grafen visa olika skalor
            # for samma kvart.
            "next_price_in": q0.get("price_in"),
            "next_price_out": q0.get("price_out"),
            "solve_time_seconds": round(elapsed, 3),
            "optimal_p_dag": optimal_p_dag,
            # Bufferten (Rogers spec 2026-12-27). `buffer_kwh` är behovet vid
            # fonstrets ingang, `buffer_end_kwh` det som ar kvar vid 19:00.
            # `buffer_available_kwh` ar vad som FYSISKT finns att skydda just
            # nu - med ett tomt batteri ar den 0 och reserven kan inte
            # existera, oavsett onskad storlek.
            # `soc_floor_kw` ar det golv LP:n faktiskt fick, sa att
            # styrningen och uppfoljningen kan se vad planeringen gick pa.
            # Det FAKTISKA behovet, inte input_number-vardet: pa helgen ar
            # det 0 aven om ratten står pa 4,0. Sensorlasaren ska se
            # sanningen for denna horisont, inte en installning.
            "buffer_kwh": round(floor_demand, 2),
            "buffer_end_kwh": round(buffer_end_kwh, 2),
            "buffer_available_kwh": round(avail, 2),
            "soc_floor_kwh": round(max(soc_floor), 2) if soc_floor else None,
            "ev_charge_order_active": ev_order_active,
            "ev_charge_now": ev_charge_now,
            "ev_plan_quarters": ev_plan_quarters,
            "day_eft_prognos": {str(k): v for k, v in day_eft.items()},
            "plan_48h": plan_compat
        }
    )

    # Plan-sensorn (Rogers spec 8.2). Ersätter den gamla kvartsplanen.
    #
    # state = arbetslaget för nuvarande kvart, attributes = {"plan": [...]}.
    # Posterna är fulla planobjekt med samma fältkontrakt som
    # sensor.batterycontrol_now, så grafen kan lägga dem på samma axel.
    #
    # Sensorn är medvetet för stor för recordern (~29 kB för 192 kvartar mot
    # gränsen 16 384 B). Det är meningen: planen är en prognos som blir
    # inaktuell var 15:e minut och ska INTE sparas. Därför står den i
    # `recorder: exclude:` i configuration.yaml. Historiken bärs av
    # batterycontrol_now, som är liten och innehåller det som faktiskt hänt.
    try:
        p_state, p_attrs = build_plan_payload(
            plan,
            soc_now_pct=soc_pct,
            extra={
                "p1_kw": round(float(p1_peak), 2),
                "p2_kw": round(float(p2_peak), 2),
                "p3_kw": round(float(p3_hist), 2),
                "p_max_today_kw": round(float(p_max_today), 2),
                "p_threshold_kw": (round(float(q0["tariff_threshold_kw"]), 2)
                                   if q0.get("tariff_threshold_kw") is not None
                                   else None),
            },
        )
        client.post_state("sensor.batterycontrol_plan", p_state, p_attrs)
        size = view_module.payload_size_bytes(p_attrs)
        print(f"Plan publicerad: {len(p_attrs['plan'])} kvartar, "
              f"state={p_state}, {size} B "
              f"({'ÖVER' if size > 16384 else 'under'} recorder-gränsen 16384 B)")
    except Exception as exc:
        # En trasig plan-sensor får aldrig stoppa styrningen - planen till
        # sensor.batterycontrol_plan_now är redan publicerad och det är den
        # run_loop styr på.
        print(f"Varning: kunde inte publicera plan-sensorn: {exc}")

    client.close()
    print("Plan publicerad till sensor.batterycontrol_plan_now i Home Assistant.")
    return True


if __name__ == "__main__":
    main()
