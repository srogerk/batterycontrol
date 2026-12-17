#!/usr/bin/env python3
"""
Elbilsladdblock — fast förankrat i tiden, räknat i kvartstal.

PROBLEMET (spec 2026-11, punkt 13–14 + implementationsbeaktande):
Den gamla koden sökte billigaste 3-timmarsfönstret mellan 22:00 och 07:00 på
nytt vid VARJE kvartsoptimering. Så länge fönstret låg framför sig i tiden var
det stabilt, men i samma stund blocket började konsumeras var dess starttid inte
längre valbar — då valdes ett helt nytt block. Fönstret "gled framför sig":

    03:00-block valt   ->  plan visar 03:00–05:45
    klockan 03:30      ->  plan visar 03:30–06:15   (bilen laddar aldrig klart)

LÖSNINGEN:
Blocket väljs EN gång, sparas i /data, och återanvänds. Vid varje kvart beräknas
bara hur många kvartar av blocket som ÅTERSTÅR — behovet krymper, fönstret ligger
fast.

=== 2026-12-17: två fel som tillsammans gav ett andra block ===

Natten 16→17 december laddade bilen 27,03 kWh i stället för 16,5 — två block,
22:30–01:30 och 01:45–03:47. Orsaken var två separata fel:

1. RACEN. Blocket slutade 01:30:00 och kvartsoptimeringen anlände 01:30:00,4.
   `now >= booking["end"]` blev sant med fyra tiondels sekunder. Dessutom
   jämförde find_best_block mot den OKAPADE tiden medan build_ev_array jämförde
   mot den Nedåtkapade — två olika uppfattningar om "nu" i samma körning.
   Mätt: 01:29:59,9 ⇒ gammalt block behålls; 01:30:00,0 ⇒ nytt block 01:30;
   01:30:00,4 ⇒ nytt block 01:45. En tiondels sekund avgjorde en hel natt.

2. INGET "LEVERERAD". resolve_booking kände bara "giltig" och "borta". Ett block
   som gått ut föll rakt igenom till find_best_block. Eftersom orderflaggan låg
   kvar på on (den släcks bara manuellt) valdes ett nytt block — så länge det
   fanns plats kvar i 22–07-fönstret. Vid 05:15 fanns ingen plats, därför
   hände det inte natten innan.

ÅTGÄRDEN: hela modulen räknar nu KVARTSTAL — antal 15-minutersintervall sedan
epok. `_q(ts) = int(ts.timestamp()) // 900`. Ett kvartstal är ett heltal: det
har inga bråkdelar som kan tippa en jämförelse, och det är immunt mot tidszon
och DST (samma ögonblick ger samma tal lokalt som i UTC). Dessutom finns nu ett
tredje tillstånd, `completed`: en levererad natt bokas inte om, den väntar på
att orderflaggan togglas av och på igen.

Kvartsregeln: en kvart som redan påbörjats räknas som förbrukad.
"""

import datetime
import json
import os

BLOCK_HOURS = 3.0
BLOCK_KW = 5.5
WINDOW_START_HOUR = 22
WINDOW_END_HOUR = 7

STATE_FILE = "ev_block.json"


def _state_path():
    try:
        try:
            from . import paths          # importerad som src.ev_block
        except ImportError:
            import paths                 # importerad med src/ på sys.path
        return paths.data_file(STATE_FILE)
    except Exception:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), STATE_FILE)


def _q(ts):
    """Kvartstal: antal hela 15-minutersintervall sedan epok (UTC).

    All jämförelse i denna modul sker på kvartstal, aldrig på datetime.
    Skälet är en mätt bugg: 2026-12-17 slutade blocket 01:30:00 och nästa
    kvartsoptimering anlände 01:30:00,4. `now >= booking["end"]` blev då sant
    med fyra tiondels sekunder, blocket ansågs förbrukat och ett helt nytt
    bokades — bilen laddade 27 kWh i stället för 16,5. En jämförelse på
    bråkdelar av en sekund får aldrig avgöra om en natt är slut.

    Kvartstalet är också immunt mot tidszon och DST: samma ögonblick ger
    samma tal oavsett om datetime-objektet är lokal eller UTC.
    """
    return int(ts.timestamp()) // 900


def _first_q(timestamps):
    """Kvartstalet för horisontens första kvart."""
    return _q(timestamps[0])


def load_booking():
    """Läs sparad bokning. Returnerar dict eller None.

    Bakåtkompatibel: en fil skriven av den gamla modulen har ISO-strängar i
    start/end och saknar kvartstal. Den läses då om till kvartstal.
    """
    try:
        with open(_state_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

    # Nytt format: kvartstal rakt av.
    if "q_start" in data and "q_end" in data:
        try:
            return {
                "q_start": int(data["q_start"]),
                "q_end": int(data["q_end"]),
                "kw": float(data.get("kw", BLOCK_KW)),
                "order_id": data.get("order_id"),
                "completed": bool(data.get("completed", False)),
            }
        except (TypeError, ValueError):
            return None

    # Gammalt format: konvertera ISO till kvartstal.
    try:
        start = datetime.datetime.fromisoformat(data["start"])
        end = datetime.datetime.fromisoformat(data["end"])
    except (KeyError, ValueError):
        return None

    return {
        "q_start": _q(start),
        "q_end": _q(end),
        "kw": float(data.get("kw", BLOCK_KW)),
        "order_id": data.get("order_id"),
        "completed": False,
    }


def save_booking(q_start, q_end, kw=BLOCK_KW, order_id=None, completed=False):
    """Skriv bokningen atomiskt. Tiderna härleds ur kvartstalen vid behov."""
    payload = {
        "q_start": int(q_start),
        "q_end": int(q_end),
        "kw": kw,
        "order_id": order_id,
        "completed": bool(completed),
    }
    path = _state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)
    return payload


def mark_completed(booking):
    """Flagga en levererad bokning som klar.

    Detta är kärnan i buggfixen. Förut fanns bara två tillstånd — "giltig"
    och "borta" — och ett block som gått ut föll rakt igenom till
    find_best_block, som valde ett nytt. Med `completed` finns ett tredje:
    natten är levererad, ordern får vänta till nästa toggle.
    """
    if booking is None:
        return None
    return save_booking(booking["q_start"], booking["q_end"],
                        booking.get("kw", BLOCK_KW),
                        booking.get("order_id"), completed=True)


def clear_booking():
    try:
        os.unlink(_state_path())
    except OSError:
        pass


def in_window(ts):
    """Är kvarten inom 22:00–07:00? Sluttiden 07:00 ingår inte.

    Använder lokal timme ur datetime-objektet. Detta är den ENDA platsen i
    modulen som rör vid tidszon, och den rör bara vid timmen — aldrig vid
    jämförelser mellan två tidpunkter.
    """
    return ts.hour >= WINDOW_START_HOUR or ts.hour < WINDOW_END_HOUR


def quarters_remaining(booking, q_now):
    """Antal hela kvartar kvar av blocket, räknat från och med nuvarande kvart.

    Returnerar (remaining, elapsed). Tar kvartstal, inte datetime.
    """
    if booking is None:
        return 0, 0
    q_start, q_end = booking["q_start"], booking["q_end"]
    total = q_end - q_start
    if q_now >= q_end:
        return 0, total
    if q_now <= q_start:
        return total, 0
    return q_end - q_now, q_now - q_start


def is_valid(booking, q_now, order_active):
    """Ska den sparade bokningen återanvändas denna kvart?

    Tre villkor, och det tredje är det som var buggen:
      - ordern måste vara aktiv,
      - bokningen måste finnas,
      - natten får inte redan vara levererad (`completed`),
      - nuvarande kvart måste ligga före blockets slut.
    """
    if not order_active:
        return False
    if booking is None:
        return False
    if booking.get("completed"):
        return False
    if q_now >= booking["q_end"]:
        return False
    return True


def find_best_block(timestamps, p_in, q_now, hours=BLOCK_HOURS, kw=BLOCK_KW):
    """
    Välj billigaste sammanhängande fönster mellan 22:00 och 07:00.

    Startkvarten måste vara >= q_now. Jämförelsen sker på kvartstal, så en
    körning som anländer 0,4 s in i kvarten ser samma sak som en som anländer
    på millisekunden.
    """
    needed = int(round(hours * 4))
    T = len(timestamps)
    if T < needed:
        return None

    base_q = _first_q(timestamps)
    eligible = []

    for t in range(T - needed + 1):
        window = timestamps[t:t + needed]
        if not all(in_window(ts) for ts in window):
            continue
        # starten får ligga i nuvarande kvart eller senare
        if base_q + t < q_now:
            continue
        eligible.append(t)

    if not eligible:
        return None

    best = min(eligible, key=lambda s: sum(p_in[s + k] for k in range(needed)))
    q_start = base_q + best
    return {"q_start": q_start, "q_end": q_start + needed, "kw": kw}


def resolve_booking(timestamps, p_in, q_now, order_active, order_id=None):
    """
    Returnerar (booking, is_new) eller (None, False).

    Skillnaden mot förut: en bokning som löpt ut men vars order fortfarande är
    aktiv markeras som `completed` i stället för att ersättas. Samma natt bokas
    alltså aldrig om — men en SENARE natt får ett nytt block, så länge ordern
    står kvar på on. Orderflaggan är en stående önskan ("ladda i natt"), inte
    ett engångskommando.
    """
    current = load_booking()

    if is_valid(current, q_now, order_active):
        return current, False

    if not order_active:
        # Ingen order: glöm gammal bokning så nästa order får ett färskt block.
        if current is not None:
            clear_booking()
        return None, False

    # Ordern är aktiv men bokningen är slut eller redan levererad.
    if current is not None and not current.get("completed"):
        # Natten är förbrukad — markera den klar så den inte bokas om.
        mark_completed(current)
        return None, False

    if current is not None and current.get("completed"):
        # Natten är levererad. Frågan är om det är SAMMA natt: då ska inget nytt
        # bokas (det var hela buggfixen). Är det en senare natt ska ett nytt
        # block väljas - annars blir orderflaggan engångsbruk och bilen laddar
        # aldrig mer, trots att flaggan står på on.
        tz = _tz_of(timestamps)
        if night_key(current["q_start"], tz) == night_key(q_now, tz):
            return None, False
        # Ny natt: fall igenom till nytt val nedan.

    # Ingen bokning alls: välj ett nytt block.
    chosen = find_best_block(timestamps, p_in, q_now)
    if chosen is None:
        return None, False

    save_booking(chosen["q_start"], chosen["q_end"], chosen["kw"], order_id)
    return chosen, True


def build_ev_array(timestamps, booking, q_now):
    """
    Bygg ev_grid_kw för horisonten från den fasta bokningen.

    Endast kvartar inom [max(q_start, q_now), q_end) får effekt. Passerade
    kvartar får 0 — de är redan laddade.

    Tar kvartstal i stället för datetime. Den gamla versionen kapade `now`
    nedåt till kvartens början medan find_best_block jämförde mot den okapade
    tiden — två olika uppfattningar om "nu" i samma körning.
    """
    import numpy as np

    ev = np.zeros(len(timestamps))
    if booking is None:
        return ev

    q_start, q_end = booking["q_start"], booking["q_end"]
    kw = booking.get("kw", BLOCK_KW)
    base_q = _first_q(timestamps)

    for t in range(len(timestamps)):
        q = base_q + t
        if q_start <= q < q_end and q >= q_now:
            ev[t] = kw
    return ev


def q_to_datetime(q, tz):
    """Kvartstal -> lokal datetime. Används bara för loggning."""
    return datetime.datetime.fromtimestamp(q * 900, tz)


def night_key(q, tz):
    """Vilken NATT tillhör kvartstalet? Returnerar datumet för kvällens start.

    En natt definieras som [D 22:00, D+1 07:00) och får nyckeln D. Behövs för
    att skilja "natten är levererad" från "en gammal natt är levererad":
    annars blockerar en avslutad natt all framtida laddning så länge
    orderflaggan ligger kvar på on.

    Dagtime (07:00-22:00) ger None - då pågår ingen natt.
    """
    local = q_to_datetime(q, tz)
    if local.hour >= WINDOW_START_HOUR:
        return local.date()
    if local.hour < WINDOW_END_HOUR:
        return local.date() - datetime.timedelta(days=1)
    return None


def _tz_of(timestamps):
    """Horisontens tidszon. Optimizer skickar lokal tid; fallet None -> UTC."""
    try:
        return timestamps[0].tzinfo
    except (IndexError, AttributeError):
        return datetime.timezone.utc


def q_now(now):
    """datetime -> kvartstal. Enda översättningen mellan de två världarna.

    Anropas en gång per kvartsoptimering. Allt därefter är heltal.
    """
    return _q(now)


def fmt_block(booking, tz):
    """Loggtext for ett block, t.ex. '2026-12-16 22:30-01:30'. Ren presentation."""
    if booking is None:
        return "-"
    start = q_to_datetime(booking["q_start"], tz)
    end = q_to_datetime(booking["q_end"], tz)
    if start.date() == end.date():
        return f"{start:%Y-%m-%d %H:%M}-{end:%H:%M}"
    return f"{start:%Y-%m-%d %H:%M}-{end:%Y-%m-%d %H:%M}"
