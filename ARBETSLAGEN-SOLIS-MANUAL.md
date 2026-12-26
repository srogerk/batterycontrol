# Solis S6-EH3P — arbetslägen ur den svenska manualen

**Källa:** `Solis_svensk-manual-hybridväxelriktare-15kWE-S6-EH3P12-20K-ND-H-EU_EUR_SWE_V1020240828.pdf`
(80 sidor, V1.0 2024-08-28). Uppladdad av Roger 2026-12-26. Extraherad text: `/tmp/solis_clean.txt`.

Manualen är för **S6-EH3P** (trefas), medan anläggningen har **S6-EH1P** (enfas).
Lägena beskrivs som gemensamma för S6-serien, men registervärden kan skilja.

---

## 1. De fyra arbetslägena (§3.2, §5.5)

Manualen säger uttryckligen **fyra** lägen (sid 11):

> "Systemet har fyra arbetslägen: självanvändningsläge, prioriterat inmatningsläge,
> off-grid-läge och peak-shaving-läge."

Men menyerna visar **fem** val (sid 37):
`Self-Use Mode` · **`Feed in Priority Mode`** · **`Backup Mode`** · `Off-grid Mode` · `Self-Use Mode`.
Alltså: **Backup-läget är det femte** och nämns inte i sammanfattningen på sid 11.

⚠️ `Feed in Priority Mode` är **inte** samma sak som "tillåt export". Det är ett
prioriteringsläge med egen last- och försörjningsordning (se tabellen nedan).

---

## 2. Jämförelsetabellen — det Roger letade efter

| | **5.5.1 Självanvändning** | **5.5.2 Feed-In Priority** | **5.5.3 Peak-shaving** | **5.5.4 Off-grid** |
|---|---|---|---|---|
| **Lastprioritet** | last > batteri > elnät | **last > elnät > batteri** | last > batteri > elnät | last > batteri |
| **Försörjningsprioritet** | PV > batteri > elnät > DG | PV > batteri > elnät > DG | **PV > elnät > batteri > DG** | PV > batteri > DG |
| **Typiskt användningsfall** | låg inmatningstariff, högt elpris | **hög inmatningstariff + exportkontroll** | **elpris baserat på maxeffekt per tidsenhet** | ö-drift / reservlast |
| **TOU-inställningar stöds** | ✅ | ✅ | ✅ | — |
| **Batterireserv stöds** | ✅ | ✅ | (baslinje-SOC i stället) | — |

### Vad skillnaden egentligen består i

**Självanvändning:** sol → last → batteri → export. Batteriet laddas ur på natten
för att klara lasten. Klassiskt "spara solel till senare".

**Feed-In Priority:** `last > elnät > batteri` — **elnätet går före batteriet för
lasten**. Sol försörjer lasten, överskottet går till nätet. Vid inmatningsbegränsning
laddas batteriet i stället. Manualen (sid 42):

> "Solcellsanläggningen prioriterar att försörja lasten. Eventuellt överskott leds
> sedan till elnätet. Om det finns en inmatningsbegränsning kommer överskottsströmmen
> att ladda batteriet."

⚠️ **Det här är den avgörande upptäckten:** Feed-In Priority laddar **inte** batteriet
först. Batteriet är *sista* prioritet för lasten. Det betyder att läget **inte** är
"exportera batteri-el" — det är "låt nätet ta lasten, låt solen gå ut på nätet, och
använd batteriet bara när inmatningen är begränsad".

Notera att **försörjningsordningen är identisk** mellan de två (`PV > batteri > elnät > DG`).
Det är **lastprioriteringen** som skiljer. Det är lätt att läsa tabellen fel.

**Peak-shaving:** `PV > elnät > batteri` — elnätet före batteriet, och systemet laddar
till **Baseline SOC** så länge importen inte överstiger `max användbar näteffekt`.
Manualen (sid 43):

> "Om 'PV + P-urladdning + max. användbar näteffekt < P-belastning' överskrids det
> inställda värdet genom att den lagrade energin från batteriet används."

Det är exakt den mekanism `idle-ps` använder — och formuleringen förklarar varför
`charge_limit_power` måste hållas stängd: läget **strävar efter att ladda batteriet
till Baseline SOC**, och med öppen laddport tar den nätet för att nå dit.

---

## 3. Vad manualen säger om inställningarna vi använder

### `Max användbar näteffekt` (vårt `peak_max_usable_grid_power`)
Definieras som **den maximala effekt som tas från elnätet** i peak-shaving-läget (sid 43).
Manualen ger ingen undre gräns och ingen klamning — det är integrationens/registrets sak.

### `Baseline SOC` (vårt `peak_baseline_soc`)
"Ställ in en baslinje för batteriets laddningsstatus" (sid 43). Systemet strävar efter
att **ladda till** denna nivå. (`batterycontrol-styrmodes-spec` har samma tolkning:
"måste vara ≥ SOC; om SOC är större tas allt från batteriet".)

### **Peak-shaving under forcerad laddning** (sid 45–46) — NY OCH VIKTIG
> "Inställning för toppavlastning: Om den här omkopplaren är aktiverad kommer effekten
> av kraftladdningen att justeras dynamiskt."
>
> "Max. effekt i elnätet vid forcerad laddning: … (Obs: **Peak-shaving måste vara aktiverat**)."

Manualens räkneexempel med `Forcecharge Limited Power = 4 kW`:
```
Belastning 3 kW, PV 0 kW → P_forcecharge = 4 − 3 = 1 kW
Belastning 10 kW, PV 0 kW → P_forcecharge = 0 kW, P_Grid = P_Load = 10 kW
```

⇒ **Laddning kan begränsas av importtaket, men bara om peak-shaving är på.**
Det ger en möjlig väg runt den kända buggen att `MODE_CHARGE` slår **av**
importskyddet och sätter taket 15 000 W. I stället för att stänga av skyddet
skulle laddningen kunna ske **med** peak-shaving på och ett `max effekt vid
forcerad laddning`. **Ej prövat.**

### `Grid feed in power limit switch` (43073 bit 4)
Med den aktiverad kan effektgränsen sättas **per fas** (sid 50).
Det finns också **strömbegränsning** som alternativ till effektbegränsning.

### `Felsäker brytare` — fail-safe (sid 50)
> "När den här inställningen är aktiverad avbryter växelriktaren elproduktionen om den
> förlorar kommunikationen med den externa mätaren."

⚠️ Med den på kan ett Modbus-glapp **stänga av produktionen**. Värd att känna till
innan man slår på den.

### Tredjepartsväxelriktare begränsar exporten (sid 16)
> "…kan systemet inte styra uteffekten från den nätanslutna växelriktaren från tredje
> part, så inmatningsbegränsning kan inte utföras."

Gäller inte oss (en inverter), men förklarar varför gränsen är formulerad så.

---

## 4. Vad manualen INTE svarar på

- **Registernummer** (43110, 43073, 43483, 43488, 43291/43292) förekommer inte alls.
  Manualen är användar-UI, inte Modbus-dokumentation.
- **Konfliktdefinitionen** `Feed-In Priority conflicts_with [0, 11]` går inte att
  verifiera härifrån — den kommer från Solis-integrationens `switch_sensors.py`,
  inte från manualen.
- **Vad som händer med batteriet** om man slår på Feed-In Priority med tomt batteri
  och ingen sol. Tabellen ger prioriteringsordningen, inte beteendet i gränsfallet.
- Ingen uppgift om **exportpris-tröskel** eller ekonomi.

---

## 5. Vad tabellen betyder för feedin-first-idén

Rogers formulering: *"ligga med feedin-first när det finns prognos på billig solel
eller faktiskt billigare nät-inköp längre fram som kan ersätta sol-spar-möjligheten nu."*

Tabellen visar att **Feed-In Priority inte är det verktyget**. I det läget går
**elnätet före batteriet för lasten** — batteriet töms inte för att sälja, det
*hålls undan* och används bara vid inmatningsbegränsning. Det är ett läge för
**hög inmatningstariff**: sälj solen nu när den är värd mycket, låt nätet ta lasten.

Det Roger vill åstadkomma — sälja batteri-el nu för att köpa tillbaka billigare
senare — har **ingen entitet i registret** och ingen rad i manualen. Det kräver
fortfarande en LP-variabel (batteri→nät) plus en styråtgärd.

⚠️ Men manualen öppnar en **annan** dörr: `Feed-In Priority` + `inmatningsbegränsning`
= batteriet laddas bara när exporten är begränsad. Det är en *skyddsegenskap*,
inte ett arbitrage.

---

## 6. Öppna frågor som manualen väcker

1. **`MODE_CHARGE` och peak-shaving:** kan laddning ske med skyddet PÅ och ett
   `max effekt vid forcerad laddning` i stället för att slå av skyddet? (§3 ovan)
2. **`Felsäker brytare`** — är den på idag? Ett Modbus-glapp skulle då stoppa produktionen.
3. **Per-fas-effektgräns** — vi sätter en totalsiffra. Manualen erbjuder per fas.
4. **`Forcecharge SOC`** — manualen säger att "Tillåt laddning från elnät" rekommenderas
   för att undvika att batteriet går i viloläge. Vi slår av den i icke-laddande lägen.
