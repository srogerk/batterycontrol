# Changelog

## 0.10.14 — 2026-12-26

### Dokumenterat: `v_term` är horisontens sista kvart, inte ett förväntat nattpris

**Ingen beteendeändring.** Kommentaren ovanför `v_term` i `optimizer_v2.py` sade
att värdet var *"det förväntade nattpriset vid/efter horisonten"*. Det är sant
före kl 13 och **fel** efter: `build_price_vector` klipper horisonten till kända
Nordpool-priser, så före ~13:00 (då morgondagens priser publiceras) slutar
horisonten vid 23:45 **idag** — efter 13:00 vid 23:45 **imorgon**. `v_term` gör
alltså ett språng mitt på dagen, från dagens sista pris till morgondagens sista
pris. Det är ett administrativt snitt i prisdatafilen, inte en parameter som
rör sig med marknaden.

Kommentaren säger nu detta, plus varför beteendet är medvetet valt.

**Bakgrund (2026-12-26).** Roger: *"Betydelsen av `v_term` är väl 'värdet av
1 kWh' vid planens slut. Ersättningsvärdet är priset i 2 kvartar vid horisonten
(2 kvartar kan ladda/ladda ur helt). Så `v_term` är `p[horisonten]`, det är det
modell-mässigt riktiga."* — Formeln är riktig och står kvar. Beslut **väg 1**:
behåll beteendet, rätta dokumentationen.

**Mätning samma dag, fyra `v_term`-policyer över två dygn med rullande
omlösning** (endast `q0` verkställs, nästa kvart löses om från scratch):

| `v_term` | kostnad | SOC dygn 1 | slut-SOC |
|---|---|---|---|
| `p_in[-1]` (nuvarande) | 48,50 kr | 14,41 kWh | 13,34 kWh |
| `0.0` | 41,75 kr | 14,41 kWh | 3,75 kWh |
| `medelpris` | 56,20 kr | **17,41 kWh** | 23,06 kWh |
| `min pris` | 48,50 kr | 14,41 kWh | 13,34 kWh |

Två observationer som är värda att behålla:

1. **`min(pris)` var bitvis identisk med nuvarande** — inte för att policyn är
   bra, men för att horisontens sista kvart råkade vara horisontens billigaste
   denna dag. En annan dag är den den dyraste. Det illustrerar hela poängen med
   den nya kommentaren.
2. **`medelpris` bär 3 kWh mer lagrat över ett helt dygn** — skillnaden är inte
   en transient som självjusterar bort. Men `v_term` fungerar som en
   **nivåknapp för hur mycket energi planen vill bära**, inte som en
   prissignal. Och **kassan mäter flöde, inte lager**: de extra 7,70 kr köpte
   9,72 kWh lager (0,79 kr/kWh), vilket inte är en förlust givet att priserna i
   horisonten låg 0,55–1,12 kr/kWh. Två dygn kan därför **inte** avgöra frågan.
   Det kräver 7+ dygn, som i `[[vterm-rullande-kedja-sju-dygn-2026-12-03]]` —
   och där försvann skillnaden.

⚠️ En enskild dags körning bevisar ingenting; en slut-SOC är bara meningsfull i
en sammanhängande kedja. Det var den fällan som skapade "klippan" i december.

## 0.10.13 — 2026-12-24

### Rättat: julafton och nyårsafton räknades som tariffdagar

Göteborg Energis prislista för valbar tidsindelad elnätsavgift, fotnoten under
pristabellen, säger:

> `**Helgdagar: lördag, söndag, julafton och nyårsafton.`

Koden konsulterade bara `holidays.Sweden`, som följer **lagen** om allmänna
helgdagar — där är julafton och nyårsafton inte helgdagar. När de infaller på en
vardag blev `is_effekttariff_day` därför `True`. 2026-12-24 är en torsdag, så
julafton behandlades som en vanlig tariffdag.

**Felet gick inte i säker riktning.** `peak_tracker` skriver dagens högsta timme
till `daily_peaks`, och P1/P2/P3 härleds ur dygnstopparna. En topp på en
avgiftsfri dag blev alltså kvar som månadstopp och höll `p_thresh` hög på de
riktiga tariffdagarna — regulatorn kunde tillåta en verklig topp upp mot
fantomnivån. Upptäckt i drift 2026-12-24: en elbilsladdning på julafton hade
skrivit in ~9,4 kW som dagens topp och höjt P-medlet från 4,78 till 6,56 kW,
dvs **+240 kr/månad** för en dag som inte debiteras.

**Åtgärd:** `GE_EXTRA_HELG = frozenset({(12, 24), (12, 31)})` i `optimizer.py`,
och ett villkor i `is_effekttariff_day`. Datumet jämförs som `(månad, dag)`, så
regeln gäller alla år utan att listan behöver byggas om. Midsommarafton lades
**inte** till: GE:s fotnot nämner den inte, och den infaller utanför
tariffperioden (1/11–31/3).

**Tester:** `tests/test_optimizer_tariff.py` (14 st) låser beteendet — att
aftnarna är avgiftsfria oavsett veckodag och timme, att dagarna före och efter
fortsätter vara tariffdagar, och att lagens helgdagar fortfarande fungerar.

⚠️ Kvarstår: `SE_HOLIDAYS` hårdkodar `years=[2026, 2027]` och slutar känna igen
lagens helgdagar efter 2027. Separat åtgärd.

## 0.8.1 — 2026-11-25

### Rättat: ~10 kW nätladdning i läge e (larm 2026-11-25)

Läge `idle_grid` lämnade laddporten `battery_charge_limit_power` (43130) på
**10 000 W** — värdet från senaste laddläge. Koden rörde entiteten bara i
laddläget, så den låg kvar hela dagen. Med 10 kW-porten öppen, importtaket på
14 kW och `peak_baseline_soc` = 100 % (mot en SOC på 67–69 %) natladdade
invertern **9,7 kW** tre gånger: 09:30, 10:15 och 13:30, vardera ~15–30 min.
Nättopparna nådde 12,9 kW och satte dagens P1 (6,05 kW timmedel) och P3
(3,58 kW) — båda skapade av felet.

Korrelationen är exakt: varje episod började samma sekund som 43488 skrevs till
14 000 W och slutade samma sekund som den nollades (09:45, 10:45, 14:00).

**Åtgärd:** `battery_charge_limit_power` sätts nu till **200 W** i alla
icke-laddande lägen (b, c, d, e), inte bara i laddläget. Roger har mätt att
0 och 100 W betyder "obegränsat" för båda effektgränserna; 200 W är lägsta
värde som faktiskt stänger av.

### Rättat: importtaket måste täcka huslasten i laddläge

Roger 2026-11-25: *"Peak Max Usable Grid Power kan påverka laddning av
batteriet. Den måste täcka huslasten under batteriladdningen annars försätts
batteriet i urladdning för att hjälpa till med huslasten, och det blir ingen
laddning."*

Laddläget skrev tidigare inte `peak_max_grid` alls. Kom värdet från ett
föregående läge c/e kunde det stå på 0 eller planens nattak — då täcker det
inte huslasten och laddningen uteblir. Det var mekanismen bakom den uteblivna
nattladdningen 2026-11-23. Laddläget skriver nu `PEAK_GRID_MAX_W` (15 000 W)
explicit, med bit 7 fortsatt AV.

### Två invarianter upphävda

Testerna kodifierade den gamla specen och uppdaterades:

| gammal invariant | ny invariant |
|---|---|
| "endast laddläge rör `charge_limit_power`" | laddporten stängs i **alla** icke-laddande lägen |
| "`peak_max_grid` skrivs inte i laddläge" | laddläget skriver ett tak som **täcker huslasten** |

Nytt regressionsskydd: `BothLimitsClosedTest` samt
`test_charge_mode_writes_import_cap_that_covers_house_load`.
130 tester gröna, 21/21 entiteter validerade.

## 0.8.0 — 2026-11-25

### Nytt: styrningen flyttad till en egen modul, läge per kvart

All styrning sker nu via `src/battery_control.py` — en ren modul som bygger en
lista åtgärder och skriver **enbart HA-entiteter**, aldrig Modbus-register.
Fem lägen: `charge`, `discharge_battery`, `discharge_grid`, `idle`, `idle_grid`.
Laddning går före allt annat; tariffönstret avgör **hur** urladdningen sker,
aldrig **om** laddning ska ske.

Diffning: en åtgärd skrivs bara när värdet faktiskt avviker från det lästa.
Mätt i laddläge: 17 åtgärder → 1 skrivning när inget behöver ändras.

Verifiering: efter att laddfönstret öppnats läses slot 5:s register tillbaka
(`43736..43742` + periodmask `43707`) och jämförs med det som skrevs.

### Rättat: importtaket 43488 var verkningslöst utan bit 7

`peak_max_usable_grid_power` (43488) håller bara importen under taket om
`switch.grid_peak_shaving_power_enable` (43483 bit 7) är **på**. Utan den gick
importen till 8 041 W mot ett tak på 6 000 W — 69,8 % av minuterna över tak.
Med bit 7 på: 0,7 % över, och nattimporten låst på 1 628–1 636 W timme efter
timme. Bit 11 (`peak_shaving_mode`) räcker alltså inte.

Koden satte bit 11 och 43488 men rörde aldrig bit 7, vilket gjorde läge
`discharge_grid` och `idle_grid` verkningslösa. Värre: med bit 7 på ströps
**laddningen** — 24 nov 21:57–23:00 bad planen 4,0 kW, huslasten var 2 571 W,
taket 5 000 W, och faktisk laddning blev 1 970 W.

Bit 7 sätts nu **av** i `charge`, `discharge_battery` och `idle`, och **på** i
`discharge_grid` och `idle_grid`.

### Rättat: laddfönstrets sluttid låg 1 minut för tidigt

Slot-registren har minutupplösning utan sekund. Slutet sätts nu till kvartens
slut + 1 minut (`END_MARGIN_MINUTES = 1`), med klämning till 23:59 vid midnatt.

### Rättat: urladdningsgränsen 0 gav FRI urladdning

Spec 7d/7e angav `battery_discharge_limit_power = 0` för "batteriet inaktivt".
Skåpmatning 2026-11-25 visar att 0 är **ogiltigt** i enheten och ger motsatsen
— batteriet laddade ur fullt.

| entitet | register | faktisk urladdning | utfall |
|---|---|---|---|
| 10 000 W | 1 000 | 3 069 W | fri (referens) |
| 1 000 W | 100 | 1 045 W | taket biter |
| 500 W | 50 | 550 W | taket biter |
| 200 W | 20 | 226 W | taket biter — lägsta fungerande |
| 100 W | 10 | 3 004 W | biter INTE |
| 50 W | 5 | — | avvisas tyst |
| 0 W | 0 | 3 064 W | fri |

Två fallgropar: **entiteten räknar watt, registret tiotal watt** (faktor 10), så
entiteten 50 W blir register 5 och ligger under enhetens minimi — då avvisar
enheten tyst och behåller sitt gamla värde (syns i HA:s loggbok som en ändring
med `user=None`). Och 100 W ligger precis på specens angivna minimigräns men
biter ändå inte. Entitetens `min=0, max=655350` är registergränser, inte
enhetens verkliga.

Läge `idle` och `idle_grid` skriver nu `DISCHARGE_LIMIT_IDLE_W = 200`.

### Rättat: verifieringen läste tillbaka för snabbt

En läsning 12 s efter skrivning visar cachens eftersläpning och ger falska
avvisanden. Acceptans verifieras nu med faktisk effekt över minst 90 s, eller
via loggbokens `context_user_id` (`None` = enhetens eget värde).

## 0.7.2 — 2026-11-21

### Rättat: onödig golvsvängning varje kvart

0.7.1 skrev det säkra golvet (15) **varje** kvart i vänteläge, även när bit 5
redan var bekräftat av. Det gav två extra skrivningar per kvart och — värre —
under ~5 s stod urladdningsgolvet på 15, dvs batteriet kunde laddas ur fritt.
Upptäcktes av bevakningen 12:15:01: `golv 52 -> 15 -> 51`.

Nedskrivningen till 15 sker nu **endast när bit 5 kan vara öppen**: bekräftat på,
eller okänt läge (entiteten `unavailable` efter reload). Är bit 5 bekräftat av är
ett högt golv ofarligt — det kan bara strypa urladdning — och körningen rör inget.

## 0.7.1 — 2026-11-21

### Rättat: självförstärkande nätladdning i vänteläge (rotorsak)

`backup_soc` (register 43024) är inget spärrvärde utan ett **börvärde** som
verkar i båda riktningarna. Med bit 5 (`allow_grid_to_charge_the_battery`) på
betyder **varje** golv över aktuell SOC en nätladdningsorder.

Koden skrev i vänteläge `golv = round(SOC)` för att "låsa" batteriet. Eftersom
SOC-sensorn har 1 %-upplösning och det visade värdet är en **övre gräns** för
det verkliga hamnade golvet på eller över det verkliga värdet — alltså en
laddorder varje kvart. Reservvägen är inte effektreglerad (går på
`43012` = 50,0 A) och drog 3–12,8 kW tills SOC tickat ett helt steg.

Uppmätt 2026-11-21: **44 laddstötar** mot 0–7 per dag veckan innan. 93 % av
kvartarna 03:00–10:00 gav en stöt, varje stöt 0,19–0,30 kWh = 0,75–1,19 % av
batteriet, alla 5–16 s efter appens skrivning. Batteriet hissades 12 → 50 %
utan att planen någon gång begärde nätladdning.

**Ändringar i `src/run_loop.py`:**

- Rolluppdelning: **bit 5** = får batteriet laddas från nätet överhuvudtaget,
  **43024** = urladdningsgolv. Ett "håll" uttrycks numera i bit 5, aldrig i golvet.
- Bit 5 är på **endast** när planen faktiskt vill nätladda.
- Sekvensen är säker mot de omvända skrivlatenserna (43110 upp till ~40 s,
  43024 ~5 s): vid låsning skrivs först `SAFE_FLOOR = 15` (ofarligt även med
  bit 5 på), därefter stängs bit 5, sist sätts mål-golvet. Inget ögonblick har
  högt golv och öppen kran samtidigt — oavsett latens.
- `grid_charge_allowed` publiceras som attribut på `sensor.batterycontrol_plan_now`
  så att felet inte kan hålla i sig osynligt igen.

**Not:** `round()` var inte boven i sig — SOC är heltal (1326 mätpunkter 14–21 nov,
noll decimalvärden), så `floor()` hade varit en no-op. Felet satt i att `golv = SOC`
överhuvudtaget användes som "lås".
