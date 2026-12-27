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
  * Reserven trappas ned linjärt till `BUFFER_END_KWH` vid 19:00, så att
    4/12 = 1/3 kWh frigörs per timme till LP:n. Det som frigörs är planerbar
    energi; resten är skyddad.
  * Reserven storlek läses vid fönstrets INGÅNG ur faktisk SOC. Höjer man
    start-SOC:n blir reserven större, men den kan aldrig överstiga vad
    batteriet faktiskt innehåller utöver SOC_MIN.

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
DEFAULT_BUFFER_KWH = 5.0      # reserv vid fönstrets ingång
DEFAULT_BUFFER_END_KWH = 1.0  # reserv kvar vid fönstrets slut (19:00)

WINDOW_START_HOUR = 7
WINDOW_END_HOUR = 19

# Fysisk laddningsförmåga per kvart, används bara för klamringen.
MAX_CHARGE_KW = 10.0
ETA_CHG = 0.95
MAX_KWH_PER_QUARTER = MAX_CHARGE_KW * 0.25 * ETA_CHG   # 2.375 kWh


def buffer_target_kwh(hour_float, buffer_kwh=DEFAULT_BUFFER_KWH,
                      end_kwh=DEFAULT_BUFFER_END_KWH):
    """Reservens målvärde (kWh ÖVER SOC_MIN) vid en given timme.

    Före fönstret: hela reserven (LP:n får ladda upp till den).
    Inne i fönstret: linjär trappa från `buffer_kwh` till `end_kwh`.
    Efter fönstret: 0 — reserven är släppt, den skyddar ingenting längre
    (effekttoppen kan inte längre slås efter 20:00).
    """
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
    19:00 ska LP:n få disponera allt som blev kvar.
    """
    floors = []
    for k, ts in enumerate(timestamps):
        hf = ts.hour + ts.minute / 60.0
        want = buffer_target_kwh(hf, buffer_kwh, end_kwh)
        # Klamra mot vad batteriet fysiskt hunnit ladda sedan horisontens start.
        reachable = soc_now_kwh + MAX_KWH_PER_QUARTER * (k + 1) - soc_min_kwh
        floors.append(soc_min_kwh + max(0.0, min(want, reachable)))
    return floors


def buffer_available_kwh(soc_now_kwh, soc_min_kwh, buffer_kwh=DEFAULT_BUFFER_KWH):
    """Hur stor reserv som faktiskt finns att skydda just nu."""
    return max(0.0, min(buffer_kwh, soc_now_kwh - soc_min_kwh))
