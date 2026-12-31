# TODO-NEXT — styrningsrisker i lägesväxlingen

## ✅ AVKLARAT 2026-12-31: NameError i buffertgrenen stoppade all styrning (0.11.2)

`now_local` användes i `main()` men definierades bara i `build_plan_attrs()`.
Låg i en villkorad gren (`floor_demand < 0.005`) och slog därför bara till på
**icke-tariffdagar**. Infört i 0.11.1, första träffen 31 dec (nyårsafton), där
den stoppade varje kvartsoptimering från 00:00 till 08:06.

Två `input_number` hette dessutom fel (`buffer_kwh` i stället för
`batterycontrol_buffer_kwh`) ⇒ 404 ⇒ Rogers 5,0 lästes aldrig, default 4,0
användes. Båda fixade i `a59b782`.

**Kvarstående lärdom:** `py_compile` ser bara syntax. En gren som bara körs
vissa veckodagar testas inte av att koden "kör i drift". AST-kontroll av
`main()` finns beskriven i `/workspace/TOOLS.md` — kör den före varje release.

---

**Skrivet 2026-12-30 efter genomgång av `solis_modbus`-integrationens källkod.**
Detta är inte detaljer i en tredjepartsintegration — det är risker i **vår** styrning.
Ordningen nedan är prioriteringsordningen.

---

---

## 🚨 NYCKELFYND (2026-12-30, efter att dokumentet först skrevs): Remote Dispatch är tillgänglig

**Växelriktaren stöder Remote Dispatch, och det är en helt separat styryta från 43110.**
Det gör stora delar av problemet ovan inaktuellt — inte för att bitfällan försvinner,
utan för att vi inte behöver gå genom den.

```
34502  capability  = 43605 (0xAA55)  ← STÖDS
34503  version     = 2 (Remote Dispatch V02)
44100  master      = 0  (inaktiv)
44101  failsafe    = 5 min
44105  mode        = 1  (battery_hold) — men master är 0, alltså verkar inget
44108  function    = 0
43110  storage     = 1  (Self-Use, som förut)
```

### Vad tjänsten ger (`solis_modbus.solis_dispatch`, `__init__.py:120–200, 455–540`)

| Läge (44105) | Värde | Betydelse |
|---|---|---|
| `battery_hold` | 1 | **fryser batteriet** — det riktiga IDLE vi saknade |
| `battery_charge` / `battery_discharge` | 2 | batterieffekt direkt |
| `grid_import` / `grid_export` | 3 | styrt mot mätpunkten, inte mot batteriet |
| `grid_port_import` / `grid_port_export` | 4 | styrt mot nätporten |
| `self_consumption` | 5 | Self-Use som dispatch-läge |
| `feed_in_priority` | 6 | **feed-in priority UTAN att röra bit 6** |

Plus, oberoende av läge:

- `import_limit_watts` — systemets importtak, **`0` är ett giltigt tak**
- `export_limit_watts` — exporttak, `0` giltigt
- `allow_grid_charge`, `disable_discharge` (V02), `battery_reserve_soc` (V02)
- `soc_min` / `soc_max` — SOC-fönster
- `failsafe_minutes` — **invertern återgår själv om vi tiger** (44101)

### Detta löser fyra av punkterna ovan

1. **Punkt 4 (riktigt IDLE) → löst i princip.** `battery_hold` är ett förstklassigt
   viloläge. Vi behöver inte 200 W-knepet för att uttrycka "batteriet av".
2. **Punkt 1 (registerhantering) → blir delvis överflödig.** Dispatch-blocket skrivs
   som **två atomiska FC16-block** (`44100–44104` global, `44105–44112` realtime)
   under `_dispatch_lock(controller)` + `controller.write_batch()`. Serialiseringen
   Roger efterfrågade finns redan i den vägen — men **inte** i switch-vägen.
   ⚠️ Skrivordningen är dokumenterad som live-verifierad: *failsafe → master på →
   effekt/funktion/SOC → styrläge SIST*, eftersom invertern annars re-initierar
   funktionsfältet.
3. **Punkt 2 (feed-in vs bit 11-konflikten) → kan kringgås.** `mode: feed_in_priority`
   är ett *dispatch-läge* (44105 = 6), inte bit 6 i 43110. Om det beter sig som
   arbetsläget behöver vi aldrig röra de ömsesidigt uteslutande bitarna.
   **⚠️ Inte verifierat att det är samma sak** — måste mätas.
4. **Failsafe är en bättre felmodell än 43110.** Registren 44100–44112 är **RAM-only**
   med inverterns egen återgång (`44101`). Går vår kontroll tyst återgår invertern
   själv — i stället för att en gammal bit ligger kvar och styr.

### Begränsningar (läs dessa)

- **Version 2, inte 3.** `pv_limit_percent` kräver V03 ⇒ **PV-begränsning är inte
  tillgänglig.** `disable_discharge` och `battery_reserve_soc` kräver V02 ⇒ finns.
- **RAM-only.** Dispatch-inställningen **försvinner vid omstart av invertern**.
  Styrloopen måste sätta om den varje kvart — det gör den redan, men det betyder
  också att en inversteromstart tyst återgår till 43110-läget.
- **Två styrytor samtidigt är farligt.** Ligger en 43110-bit kvar (t.ex. bit 11
  peak-shaving) *samtidigt* som dispatch kör, är det oklart vilken som vinner.
  En övergång måste vara explicit: antingen 43110-vägen **eller** dispatch-vägen.
- **`feed_in_priority` (mode 6) ≠ bevisat samma som 43110 bit 6.** Måste mätas.

### Nästa steg, reviderat

**Före** punkt 1 i ordningen nedan: verifiera Remote Dispatch i dagsljus.

| Test | Vad det avgör |
|---|---|
| `battery_hold` + PV-överskott | Laddas batteriet? Exporteras överskottet? — **ersätter 200 W-frågan** |
| `grid_import` med `import_limit_watts` | Hålls taket av batteriet utan bitarna 7/11? |
| `feed_in_priority` (mode 6) | Samma sak som 43110 bit 6? |
| `battery_hold` under en hel natt | Är det stabilt, eller återgår invertern? |

⚠️ **Rör inte dispatch skarpt förrän `battery_hold` är mätt mot PV.** Att sätta
`battery_hold` mitt i ett tariffönster stänger av det enda skyddet mellan
kvartsvarven om det inte fungerar som väntat.

---

## Bakgrund: vad som faktiskt står i källkoden

Två fynd i `/config/custom_components/solis_modbus/` som ändrar hur `build_actions()`
kan skrivas.

### Fynd 1 — lägesväxlingen är inte symmetrisk

`sensors/solis_binary_sensor.py:270–290`, `set_register_bit()`:

```python
if value is True:
    # Clear conflicting bits
    if self._conflicts_with:
        for cbit in self._conflicts_with:
            new_register_value = set_bit(new_register_value, cbit, False)
    ...
new_register_value = set_bit(new_register_value, self._bit_position, bit_to_write)
```

`conflicts_with` tillämpas **bara när `value is True`**. Att slå **av** ett läge rensar
bara dess egen bit — det **återställer inte** föregående läge.

Konsekvens: `Feed-in Priority ON` medan Self-Use är på ⇒ Self-Use släcks (korrekt).
`Feed-in Priority OFF` därefter ⇒ registret blir `0` = **inget arbetsläge alls**, tyst.

Vi kommer undan i dag bara för att `build_actions()` alltid sätter ett nytt läge aktivt
(`self_use → True` i a/b/d, `peak_shaving → True` i c/e). Den slår aldrig bara av.
Det är en **oskriven invariant**, inte en garanti.

### Fynd 2 — `200 W` är en bieffekt, inte ett viloläge

`battery_control.py:144` `CHARGE_LIMIT_IDLE_W = 200`.

- `0 W` = obegränsat
- `100 W` = obegränsat
- `200 W` = stänger båda riktningarna (Rogers mätning 2026-11-25, se TOOLS.md)

Det är ett **empiriskt knep**, inte ett dokumenterat generellt batterivilo. Manualen
nämner ingen "charge limit = 200 W ⇒ vila". Vi vet inte om beteendet håller i
feed-in-priority eller peak-shaving.

---

## 1. Säker registerhantering — skriv hela driftlägeskombinationen

`build_actions()` ska **inte** behandla bitarna som oberoende switchar. Styrningen ska
ha en funktion som bygger ett **komplett önskat registervärde** för 43110 och skriver det
i en enda operation. Vi ska inte förlita oss på att integrationens `conflicts_with` gör
rätt sak åt oss.

### Tänkt registermatris (inte ett påstående om att alla kombinationer stöds av växelriktaren)

| Önskat läge | Bit 0 | Bit 5 | Bit 6 | Bit 11 |
|---|---|---|---|---|
| Self-use | 1 | 0 | 0 | 0 |
| Self-use + grid charge | 1 | 1 | 0 | 0 |
| Feed-in priority | 0 | 0 | 1 | 0 |
| Peak-shaving | 0 | 0 | 0 | 1 |
| Peak-shaving + grid charge | 0 | 1 | 0 | 1 |

Varje övergång ska skriva ett **fullständigt, giltigt tillstånd**.

### Maskerad uppdatering — skriv inte hela 43110 med bara de fyra bitarna

- Styrningen äger bitarna **0, 5, 6, 11**.
- **Övriga bitar bevaras** om de inte uttryckligen ingår i styrningens ansvar.
- Bit 8, 9 och 10 har också betydelse för batteriets beteende
  (`Battery Forcecharge Peakshaving`, `Battery Current Correction`, `Battery Healing Mode`)
  — de får **inte** nollas som sidoeffekt av ett lägesbyte.
- Bit 4 (`Reserve Battery Mode`) kräver bit 0 och är en **modifierare**, inte ett basläge.
- Bit 1 (`Time of Use`) är V1-only; V2-firmware rensar den ~15 s efter varje skrivning
  (issue #475). Vi använder `grid_time_of_use_charging_period_5` i stället.

### Krav på implementationen

1. **Läs-modifiera-skriv** mot färskt registervärde, aldrig mot cache.
2. **Serialisera** hela uppdateringen så att två samtidiga tjänsteanrop inte skriver
   över varandras ändringar. (`PARALLEL_UPDATES = 1` i integrationen räcker inte —
   det serialiserar integrationens egna anrop, inte vår sekvens av dem.)
3. **Läs tillbaka register 43110 efter övergången** och verifiera det **faktiska**
   tillståndet mot den önskade masken. Ett `OK` på tjänsteanropet bevisar inget —
   samma familj som `set_max_current`, `SupervisorHA._req` och `hassio.store_reload`.
4. **Aldrig** lämna registret i ett tillstånd där varken self-use, feed-in priority
   eller peak-shaving är aktivt, om inte just det tillståndet är avsiktligt och
   dokumenterat. Hellre vägra skriva och larma än att skriva `0`.

---

## 2. Verifiera feed-in priority

Framför allt **PV-underskott** och **exportbegränsning**, med `200 W` som batterispärr.

`bit 6` har `conflicts_with: [0, 11]` och `bit 11` har `conflicts_with: [0, 1, 2, 4, 6]`
— de är **ömsesidigt uteslutande**. Att slå på feed-in-priority släcker importskyddet.
Det måste verifieras i `sw_value`/43110, inte antas.

⚠️ Manualen är intern inkonsekvent för detta läge:
`Lastprioritet: last > elnät > batteri` men `Prioritet för strömförsörjning: PV > batteri > elnät > DG`.
De två raderna kan inte båda gälla. Det avgörs bara av mätning i dagsljus.

---

## 3. Verifiera peak-shaving: baseline 100 % och den implicita laddningen

### 🚨 Korrigering av premissen — läs denna först

Manualen §5.5.3 säger ordagrant:

> *"I det här läget strävar systemet efter att **ladda batteriet till Baseline SOC**,
> förutsatt att den ström som levereras från elnätet inte överskrider den inställda
> maximala användbara elnätströmmen."*

**Baseline 100 % undviker alltså inte implicit laddning — den maximerar den.**
Inställningen betyder "fyll batteriet så långt importtaket tillåter". Med gott om
utrymme under taket (låg huslast) laddar invertern från nätet upp till 100 %.

Det bekräftas av den skarpa händelsen **2026-11-25**: invertern nätladdade **9,7 kW
tre gånger** i läge e. Orsaken var att `charge_limit_power` låg kvar på 10 000 W från
föregående laddläge — med tak satt tog invertern nät för att nå `peak_baseline_soc`.

⇒ **`200 W`-spärren är det enda som hindrar den laddningen.** Höjs den, eller tas den
bort "för att den är ett knep", börjar invertern ladda från nät i peak-shaving.

### Att verifiera

- Vad händer när SOC faktiskt **når 100 %**? (Går den över till urladdning, eller
  klampar den?)
- Kan någon annan funktion ändå initiera laddning — `Forcecharge SOC` (står på **13 %**,
  alltså *under* `overdischarge_soc` 14 %) eller `Peak SOC`?
- Kan batteriet **fortfarande urladda** för att hålla importtaket med `200 W` satt?
  **Detta är den viktigaste raden i hela dokumentet.** Om 200 W spärrar båda
  riktningarna även i peak-shaving kan metoden inte användas där utan att
  effektavgiftsfunktionen upphör att fungera.
- Går det att sätta baseline under 7 %? **Nej** — `min: 7` i integrationen
  (`hybrid_sensors.py:4415`) stoppar det före skrivningen. Golvet 7 finns inte i
  protokollet (specen säger 0–100 %); det är integrationens eget påhitt.

---

## 4. Sluta övertolka Charge Limit Power

Mätningen väger tyngre än registerdefinitionen. Det vi **vet**:

| Värde | Beteende | Källa |
|---|---|---|
| 0 W | obegränsat | Rogers mätning 2026-11-25 |
| 100 W | obegränsat | samma |
| 200 W | stänger båda riktningarna | samma |

Det vi **inte** vet: om beteendet är stabilt i feed-in priority och peak-shaving.

### Testmatris — körs innan 200 W rörs

| Driftläge | Charge limit | Fråga |
|---|---|---|
| Self-use | 200 W | Fortsätter batteriet vara passivt? |
| Feed-in priority | 200 W | Exporteras överskottet när batteriet inte kan laddas? |
| Peak-shaving | 200 W | Kan batteriet fortfarande urladda för att hålla importtaket? |

⚠️ Registerdefinitionen (`hybrid_sensors.py:2736–2744`): `min: 0`,
`max` = protokolltak **655 350 W** (U16 × 10), default **1500 W**,
`device_limit = 60 000 W` med `device_limit_source: inverter_rating`.
`device_limit` är **rådgivande** — HA vägrar inte skriva över det, den varnar bara.

---

## 5. Definiera ett riktigt IDLE

Ett viloläge som **inte** är beroende av att 200 W råkar vara en magisk tröskel i en
annan funktion. Kandidater att utreda:

- `switch.battery_healing_mode` (bit 10) — manualen §5.8 säger ordagrant att
  låg-effekt-drift länge försämrar SOC-mätningen, och att läkningsfunktionen laddar
  batteriet till en läknings-SOC. Just nu **off**, och ingen healing-SOC-`number`
  finns i integrationen (måste sättas via app eller rå Modbus).
- `battery_discharge_limit_power = 200 W` som motsvarande spärr i urladdningsriktningen.
- Om integrationen kan uttrycka "batteriet av" ärligt i stället för via två gränsvärden.

---

## 6. Ändra beslutsgränssnittet

Behåll **PV-laddning och nätladdning som separata storheter** från LP till styrning.
I dag (se tidigare analys i denna tråd):

- `run_loop.py:200–204` läser `next_charge_kw` **och** `next_grid_charge_kw` — asymmetriskt,
  bara laddningen har en nät-komponent.
- `choose_mode()` använder `next_grid_charge_kw` — **PV-laddning utlöser alltså inte
  `MODE_CHARGE`**. Om planen bara laddar från sol blir läget idle/idle_grid.
- `EPS_KW = 0.05` är för litet som dödband när ladd- och urladdningspriset ligger
  0,15 kr isär (vippbrädan, belagd 28 dec: 8 riktningsbyten 10:00–12:00, ~6,2 kWh).

---

## 7. Modellkonfigurationen — undersök, dra inte slutsatsen

Config entry `01KSTPNASSE8XDPEBTGY8XRTHS` har **två olika modeller**:

```json
"data":    { "model": "S6-EH1P", ... },
"options": { "model": "S6-EH3P", ... }
```

`wattage_chosen = max(wattage)` (`data/solis_config.py:81`) ⇒ **options vinner**:

| Källa | Modell | `wattage`-lista | Max |
|---|---|---|---|
| `data.model` | S6-EH1P | `[3000, 3600, 5000, 6000, 8000]` | 8 000 W |
| `options.model` | S6-EH3P | `[…, 40000, 49000, 50000, 60000]` | **60 000 W** |

Det syns i namngivningen: `entity_id` = `solis_s6_eh1p_*` (från `data.model`) medan
`friendly_name` = **"Solis S6-EH3P …"** (från `options.model`). Enheten är en **EH1P**
(1-fas, serienummer `1033151256240168`), men integrationen konfigureras som **EH3P**
(3-fas).

### Tre saker att hålla isär

1. vilken modell som **registrerades** i config entry,
2. vilken modell som valts i **integrationsalternativen**,
3. vilken **fysisk** växelriktare som sitter där.

**Åtgärd:** kontrollera modellbeteckningen på växelriktarens **typskylt**, granska sedan
hur integrationen väljer sensorgrupper och registeradresser. `device_limit = 60 000 W`
gör den rådgivande gränsen på RC- och batteriregistren **verkningslös** — fyra gånger
namnskylten.

### ⚠️ AC-kopplad sol — noll på `pv_power_1..4` är förväntat

Anläggningen har **SolarEdge som AC-kopplad produktion**. Det är därför **inte
självklart** att Solis egna PV-strängsensorer ska visa SolarEdge-produktionen.
`pv_power_1..4 = 0` och `total_pv_power = 0` behöver alltså **inte** bero på
fel modellkonfiguration — det beror på hur AC-kopplingen och Smart Port-mätningen är
implementerade.

**Slutsatsen "PV-sensorerna är trasiga" är inte belagd.** Se
`[[batterisensorer-eh1p-noll-2026-11-25]]` för samma mönster på batterisensorerna.

---

## 8. Nästa konkreta steg: empirisk beteendekarta

Skapa en testmatris för de **tre** driftlägena `self_use`, `feed_in_priority` och
`peak_shaving`, där vi varierar:

| Axel | Värden |
|---|---|
| PV | överskott · underskott · noll |
| SOC | låg (< baseline) · vid baseline · 100 % |
| Exportgräns | ingen · satt (EPM/`backflow_power`) |
| Charge limit | 200 W · 10 000 W |

Resultatet blir en **beteendekarta för just denna inverter och firmware**, som sedan
ligger till grund för den nya styrningen.

### 🚨 Vad vi särskilt vill undvika

Att bygga en ny beslutsmodell som ser elegant ut i Python men som bygger på
antagandet att **Solis driftlägen är oberoende och kombinerbara**. De är det
uppenbarligen inte: `bit 6 conflicts_with [0, 11]`, `bit 11 conflicts_with [0, 1, 2, 4, 6]`,
och bit 1 är dessutom V2-död.

---

## Ordning

1. **Säker registerhantering** — maskerad + serialiserad uppdatering av 43110 med läsback.
2. **Verifiera feed-in priority** — PV-underskott och exportbegränsning, med 200 W som spärr.
3. **Verifiera peak-shaving** — baseline 100 % förhindrar oönskad laddning, men batteriet
   måste fortfarande kunna urladda för importbegränsningen.
4. **Definiera ett riktigt IDLE** — inte beroende av 200 W som bieffekt.
5. **Ändra beslutsgränssnittet** — PV-laddning och nätladdning som separata storheter.

---

## Referenser

- `src/battery_control.py` — `:31–35` modes · `:144` `CHARGE_LIMIT_IDLE_W = 200` ·
  `:238` `EPS_KW` · `:306–328` `choose_mode` · `:389–760` `build_actions`
- `src/run_loop.py` — `:200–204` plan-attribut · `:209` tariffönsket · `:236` `choose_mode`
- `solis_modbus/sensor_data/switch_sensors.py:46–63` — 43110 bitdefinitioner
- `solis_modbus/sensor_data/hybrid_sensors.py:2729–2745` — 43130 charge limit
- `solis_modbus/sensor_data/hybrid_sensors.py:4403–4419` — 43487 peak baseline
- `solis_modbus/sensors/solis_binary_sensor.py:248–295` — `set_register_bit`
- `solis_modbus/sensors/solis_base_sensor.py:47–54, 275–355` — `max_source` / `device_limit`
- `solis_modbus/data/solis_config.py:81` — `wattage_chosen = max(wattage)`
- Manualen §5.5.2 (feed-in), §5.5.3 (peak-shaving), §5.8 (healing), §4.5 (grid charging)
- Minnesnoden `[[feed-in-priority-overskott-underskott-axel-2026-12-30]]`
