#!/usr/bin/env python3
"""
Buffert under effektklumpen (Rogers spec 2026-12-27).

IDÉN
-----
Batteriet ska ha en reserv som ligger UNDER (dvs. med högre prioritet än)
den planerade urladdningen. LP:n får inte planera uttag ur reserven. Reserven
används bara av inverterns egen peak-shaving i realtid, när det faktiska
behovet blir större än det planerade.

  * Vid tariffönstrets ingång (07:00) ska det finnas `BUFFER_KWH` i reserv.
  * Reserven trappas ned linjärt till `BUFFER_END_KWH` vid 20:00, så att
    3/13 = 0,23 kWh frigörs per timme till LP:n. Det som frigörs är planerbar
    energi; resten är skyddad.
  * Reserven storlek läses vid fönstrets INGÅNG ur faktisk SOC. Höjer man
    start-SOC:n blir reserven större, men den kan aldrig överstiga vad
    batteriet faktiskt innehåller utöver SOC_MIN.
  * Reserven kostar bara på TARIFFDAGAR. Lördag/söndag/helgdag kan ingen
    effekttopp slås, så där är behovet 0 — mätt 2026-12-27: 24-27 dec var
    helg och bufferten kostade ~25 kr/mån för noll nytta. Kontrollen sker
    per kvart, så en horisont som spänner över midnatt hanterar båda dygnen.

VARFÖR ETT GOLV OCH INTE EN VARIABEL
------------------------------------
Mätt 2026-12-27 (se `tests/test_buffer.py`): en trappa som LP:n får "dyka
under och återhämta" inom timmen förbrukas — LP:n ser den frigjorda energin
som planerbar och använder den mot huslasten. Bara ett golv som ligger fast
under varje timme binder.

GOLVET MÅSTE VARA ABSOLUT, INTE INDEXERAT
------------------------------------------
Trappan räknas mot KLOCKSLAG, inte mot horisontens första kvart. En horisont
som börjar 12:00 måste fortfarande veta att kravet är 3,33 kWh, inte 5,0.
Mätt: indexerad trappa ger ingen återhämtning alls när horisonten börjar
inne i fönstret.

KLAMRINGEN GÄLLER LADDFÖRMÅGA, INTE AKTUELL SOC
-----------------------------------------------
Ett golv som klamras mot `soc_now` varje kvart dödar bufferten: med SOC på
golvet blir varje golv lika med SOC_MIN och reserven försvinner (mätt:
B = 0/2,5/5/8 gav alla 0,39 kWh urladdning). I stället klamras kravet mot
vad batteriet FYSISKT kan hinna ladda sedan horisontens start:

    golv(t) = SOC_MIN + min( b(h_t), soc_now + MAX_KW*0.25*ETA*(k+1) - SOC_MIN )

Det gör att en horisont som börjar med ett redan decimerat batteri får ett
mål det kan nå, utan att LP:n blir olöslig (mätt: HiGHS Status 8 inträffade
med ett hårt oklamrat golv).
"""

import datetime

# Standardvärden. Överstyrs av input_number.buffer_kwh / buffer_end_kwh.
# 4,0 kWh: värsta uppmätta dagen (22 dec) krävde 3,25 kWh, så 4,0 ger 23 %
# marginal till 19 kr/mån i stället för 25 kr/mån för 5,0 (mätt 2026-12-27).
DEFAULT_BUFFER_KWH = 4.0      # reserv vid fönstrets ingång
DEFAULT_BUFFER_END_KWH = 1.0  # reserv kvar vid fönstrets slut (20:00)

WINDOW_START_HOUR = 7
# Effektfönstret stänger 20:00, inte 19:00 (mätt 2026-12-27). Med 19:00
# tömdes skölden en timme för tidigt — precis den timme kvällslasten toppar.
WINDOW_END_HOUR = 20

# Fysisk laddningsförmåga per kvart, används bara för klamringen.
MAX_CHARGE_KW = 10.0
ETA_CHG = 0.95
MAX_KWH_PER_QUARTER = MAX_CHARGE_KW * 0.25 * ETA_CHG   # 2.375 kWh


def buffer_target_kwh(hour_float, buffer_kwh=DEFAULT_BUFFER_KWH,
                      end_kwh=DEFAULT_BUFFER_END_KWH, tariff_day=True):
    """Reservens målvärde (kWh ÖVER SOC_MIN) vid en given timme.

    Före fönstret: hela reserven (LP:n får ladda upp till den).
    Inne i fönstret: linjär trappa från `buffer_kwh` till `end_kwh`.
    Efter fönstret: `end_kwh` — reserven är släppt, den skyddar ingenting
    längre (effekttoppen kan inte längre slås efter stängningen).

    `tariff_day=False` ger 0 överallt: ingen topp kan slås, alltså behövs
    ingen reserv, och varje kWh som hålls tillbaka är ren förlust.
    """
    if not tariff_day:
        return 0.0
    if hour_float < WINDOW_START_HOUR:
        return buffer_kwh
    if hour_float >= WINDOW_END_HOUR:
        return end_kwh
    span = WINDOW_END_HOUR - WINDOW_START_HOUR
    drop = buffer_kwh - end_kwh
    return buffer_kwh - drop * (hour_float - WINDOW_START_HOUR) / span


def soc_floor_series(timestamps, soc_now_kwh, soc_min_kwh,
                     buffer_kwh=DEFAULT_BUFFER_KWH,
                     end_kwh=DEFAULT_BUFFER_END_KWH):
    """Golv per kvart (kWh) som `optimize_v2` tar som `soc_floor`.

    Returnerar en lista med samma längd som `timestamps`. Värden under
    `soc_min_kwh` förekommer aldrig. Utanför tariffönstret är golvet
    `soc_min_kwh` — bufferten ska inte kosta något på natten, och efter
    stängningen ska LP:n få disponera allt som blev kvar.

    Tariffdag avgörs PER KVART, så en horisont som spänner över midnatt
    (söndag kväll -> måndag morgon) skyddar måndagen men inte söndagen.
    """
    from src.optimizer import is_effekttariff_day

    floors = []
    for k, ts in enumerate(timestamps):
        hf = ts.hour + ts.minute / 60.0
        is_tariff = is_effekttariff_day(ts)
        want = buffer_target_kwh(hf, buffer_kwh, end_kwh, tariff_day=is_tariff)
        # Klamra mot vad batteriet fysiskt hunnit ladda sedan horisontens start.
        reachable = soc_now_kwh + MAX_KWH_PER_QUARTER * (k + 1) - soc_min_kwh
        floors.append(soc_min_kwh + max(0.0, min(want, reachable)))
    return floors


def buffer_available_kwh(soc_now_kwh, soc_min_kwh, buffer_kwh=DEFAULT_BUFFER_KWH):
    """Hur stor reserv som faktiskt finns att skydda just nu."""
    return max(0.0, min(buffer_kwh, soc_now_kwh - soc_min_kwh))
