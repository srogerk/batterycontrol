"""Tester for src/ev_block.py — kvartstal, levererad natt, och racen 2026-12-17.

Kor:   python3 -m unittest discover -s tests -v

Bakgrunden till varje test finns i modulens docstring. Den viktigaste ar
test_second_block_same_night_som_gav_27_kwh, som reproducerar natten 16->17
december exakt: blocket slutade 01:30:00 och kvartsoptimeringen anlande
01:30:00,4. Da bokades ett nytt block och bilen laddade 27,03 kWh i stallet
for 16,5.
"""

import datetime
import json
import os
import sys
import tempfile
import unittest
import zoneinfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import ev_block  # noqa: E402

TZ = zoneinfo.ZoneInfo("Europe/Stockholm")


def dt(h, m, s=0, us=0, day=17):
    return datetime.datetime(2026, 12, day, h, m, s, us, tzinfo=TZ)


def quarter_series(start, count):
    return [start + datetime.timedelta(minutes=15 * i) for i in range(count)]


class QuarterNumberTest(unittest.TestCase):
    """Kvartstalet ar grunden allt annat vilar pa."""

    def test_same_instant_gives_same_number_local_and_utc(self):
        local = dt(1, 30)
        utc = local.astimezone(datetime.timezone.utc)
        self.assertEqual(ev_block.q_now(local), ev_block.q_now(utc))

    def test_consecutive_quarters_differ_by_exactly_one(self):
        a = ev_block.q_now(dt(1, 30))
        b = ev_block.q_now(dt(1, 45))
        self.assertEqual(b - a, 1)

    def test_fractional_seconds_inside_a_quarter_give_same_number(self):
        """Hela poangen: 0,4 s in i kvarten far inte andra kvartstalet."""
        base = ev_block.q_now(dt(1, 30, 0, 0))
        for us in (1, 400000, 900000, 999999):
            self.assertEqual(ev_block.q_now(dt(1, 30, 0, us)), base)

    def test_dst_transition_does_not_break_ordering(self):
        """Tva olika lokala tider under DST-overgangen ar fortfarande ordnade."""
        # 2026-10-25 02:30 local finns tva ganger; kvartstalet ar monotont.
        a = ev_block.q_now(datetime.datetime(2026, 10, 25, 1, 45, tzinfo=TZ))
        b = ev_block.q_now(datetime.datetime(2026, 10, 25, 3, 0, tzinfo=TZ))
        self.assertGreater(b, a)


class RaceTest(unittest.TestCase):
    """Racen: blockets slut mot korningens ankomsttid."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = ev_block._state_path
        ev_block._state_path = lambda: os.path.join(self.tmp, "ev_block.json")
        self.ts = quarter_series(dt(1, 30), 40)
        self.p = [1.0] * 40

    def tearDown(self):
        ev_block._state_path = self._orig

    def test_block_still_valid_millisecond_before_end(self):
        booking = {"q_start": ev_block.q_now(dt(1, 0)),
                   "q_end": ev_block.q_now(dt(1, 30)),
                   "kw": 5.5, "order_id": None, "completed": False}
        q_now = ev_block.q_now(dt(1, 29, 59, 900000))
        self.assertTrue(ev_block.is_valid(booking, q_now, True))

    def test_block_ends_exactly_at_its_end_quarter(self):
        booking = {"q_start": ev_block.q_now(dt(1, 0)),
                   "q_end": ev_block.q_now(dt(1, 30)),
                   "kw": 5.5, "order_id": None, "completed": False}
        # Kvarten 01:30 ar FORSTA kvarten efter blocket -> ej giltig.
        q_now = ev_block.q_now(dt(1, 30, 0, 0))
        self.assertFalse(ev_block.is_valid(booking, q_now, True))
        # Kvarten 01:15 ar den sista i blocket -> giltig.
        q_now = ev_block.q_now(dt(1, 15, 0, 400000))
        self.assertTrue(ev_block.is_valid(booking, q_now, True))

    def test_second_block_same_night_som_gav_27_kwh(self):
        """REGRESSIONSTEST for natten 16->17 december 2026.

        Blocket 22:30-01:30 skulle ha varit det enda. Vid 01:30:00,4 bokades
        ett nytt (01:45-04:45) och bilen laddade 27,03 kWh i stallet for 16,5.
        Efter fixen: natten ar levererad, inget nytt block, ingen laddning.
        """
        ev_block.save_booking(ev_block.q_now(dt(22, 30, day=16)),
                              ev_block.q_now(dt(1, 30)),
                              kw=5.5)

        # Kvartsoptimeringen anlander 01:30:00,4 — exakt som i driftloggen.
        booking, is_new = ev_block.resolve_booking(
            self.ts, self.p, ev_block.q_now(dt(1, 30, 0, 400000)), True)

        self.assertIsNone(booking, "inget nytt block far bokas samma natt")
        self.assertFalse(is_new)

        # Och bokningen ska nu vara markerad som levererad.
        saved = ev_block.load_booking()
        self.assertIsNotNone(saved)
        self.assertTrue(saved["completed"],
                        "natten ska markeras levererad, inte glommas")

    def test_completed_night_does_not_rebook_even_much_later(self):
        ev_block.save_booking(ev_block.q_now(dt(22, 30, day=16)),
                              ev_block.q_now(dt(1, 30)),
                              kw=5.5)
        ev_block.resolve_booking(self.ts, self.p,
                                 ev_block.q_now(dt(1, 30, 0, 400000)), True)
        # Fyra timmar senare, ordern fortfarande pa on.
        booking, is_new = ev_block.resolve_booking(
            self.ts, self.p, ev_block.q_now(dt(5, 30)), True)
        self.assertIsNone(booking)
        self.assertFalse(is_new)

    def test_toggle_order_off_then_on_books_a_fresh_block(self):
        """Nasta natt: anvandaren togglar flaggan -> nytt block far valjas."""
        ev_block.save_booking(ev_block.q_now(dt(22, 30, day=16)),
                              ev_block.q_now(dt(1, 30)), kw=5.5)
        ev_block.resolve_booking(self.ts, self.p,
                                 ev_block.q_now(dt(1, 30, 0, 400000)), True)
        # Ordern slacks.
        ev_block.resolve_booking(self.ts, self.p,
                                 ev_block.q_now(dt(12, 0)), False)
        self.assertIsNone(ev_block.load_booking(), "flaggan av => glom bokningen")
        # Nasta kvall togglas den pa igen.
        ts2 = quarter_series(dt(22, 0), 40)
        booking, is_new = ev_block.resolve_booking(
            ts2, self.p, ev_block.q_now(dt(22, 0)), True)
        self.assertIsNotNone(booking)
        self.assertTrue(is_new)

    def test_no_second_block_when_no_room_left_in_window(self):
        """Natten 15->16: blocket 02:15-05:15. Nytt block hade slutat 08:15,
        utanfor 22-07. Darfor bokades inget — det ar varfor buggen inte slog
        till da, och testet laser fast det beteendet."""
        ts = quarter_series(dt(5, 15), 8)  # 05:15 .. 07:00
        booking, is_new = ev_block.resolve_booking(
            ts, self.p[:8], ev_block.q_now(dt(5, 15)), True)
        self.assertIsNone(booking)
        self.assertFalse(is_new)


class NextNightTest(unittest.TestCase):
    """Orderflaggan ar en stående onskan, inte ett engangskommando.

    Fixen mot dubbelblocket far inte gora flaggan till engangsbruk: star den
    kvar pa on ska nasta natt fa ett nytt block. Det var en defekt i den
    forsta versionen av fixen (2026-12-17) - dar blockerade en levererad natt
    all framtida laddning.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = ev_block._state_path
        ev_block._state_path = lambda: os.path.join(self.tmp, "ev_block.json")

    def tearDown(self):
        ev_block._state_path = self._orig

    def _night(self, day):
        return quarter_series(dt(22, 0, day=day), 36)  # 22:00 .. 06:45

    def test_next_night_gets_a_new_block_with_order_still_on(self):
        # Natt 1: 16->17, block 22:30-01:30 som levereras och markeras klar.
        ev_block.save_booking(ev_block.q_now(dt(22, 30, day=16)),
                              ev_block.q_now(dt(1, 30)), kw=5.5)
        b, _ = ev_block.resolve_booking(
            quarter_series(dt(1, 30), 30),
            [1.0] * 30, ev_block.q_now(dt(1, 30, 0, 400000)), True)
        self.assertIsNone(b)
        self.assertTrue(ev_block.load_booking()["completed"])

        # Natt 2: kvallen 17 dec, ordern fortfarande pa on.
        ts = self._night(17)
        p = [1.0] * len(ts)
        b2, is_new = ev_block.resolve_booking(
            ts, p, ev_block.q_now(dt(22, 0, day=17)), True)
        self.assertIsNotNone(b2, "nasta natt ska fa ett nytt block")
        self.assertTrue(is_new)
        # Och blocket ska ligga inom natten 17->18, inte 16->17.
        self.assertEqual(ev_block.night_key(b2["q_start"], TZ),
                         datetime.date(2026, 12, 17))

    def test_same_night_is_never_rebooked(self):
        """Karnan i buggfixen: samma natt far aldrig ett andra block."""
        ev_block.save_booking(ev_block.q_now(dt(22, 30, day=16)),
                              ev_block.q_now(dt(1, 30)), kw=5.5)
        ev_block.resolve_booking(quarter_series(dt(1, 30), 30),
                                 [1.0] * 30,
                                 ev_block.q_now(dt(1, 30, 0, 400000)), True)
        # Fortfarande samma natt, klockan 04:00.
        ts = quarter_series(dt(4, 0), 12)
        b, is_new = ev_block.resolve_booking(
            ts, [1.0] * 12, ev_block.q_now(dt(4, 0)), True)
        self.assertIsNone(b, "samma natt - inget nytt block")
        self.assertFalse(is_new)


class NightKeyTest(unittest.TestCase):
    """Nattnyckeln maste lagga 22:00-07:00 pa ratt datum."""

    def test_evening_belongs_to_its_own_date(self):
        self.assertEqual(ev_block.night_key(ev_block.q_now(dt(22, 0, day=16)), TZ),
                         datetime.date(2026, 12, 16))

    def test_after_midnight_belongs_to_previous_date(self):
        self.assertEqual(ev_block.night_key(ev_block.q_now(dt(1, 30)), TZ),
                         datetime.date(2026, 12, 16))

    def test_last_night_quarter_before_seven(self):
        self.assertEqual(ev_block.night_key(ev_block.q_now(dt(6, 45)), TZ),
                         datetime.date(2026, 12, 16))

    def test_daytime_has_no_night(self):
        self.assertIsNone(ev_block.night_key(ev_block.q_now(dt(12, 0)), TZ))


class BuildArrayTest(unittest.TestCase):

    def test_array_covers_exactly_the_booked_quarters(self):
        ts = quarter_series(dt(22, 0), 20)  # 22:00 .. 02:45
        booking = {"q_start": ev_block.q_now(dt(22, 30)),
                   "q_end": ev_block.q_now(dt(23, 30)),
                   "kw": 5.5, "order_id": None, "completed": False}
        ev = ev_block.build_ev_array(ts, booking, ev_block.q_now(dt(22, 0)))
        on = [i for i, v in enumerate(ev) if v > 0]
        self.assertEqual(on, [2, 3, 4, 5])  # 22:30, 22:45, 23:00, 23:15

    def test_elapsed_quarters_get_zero(self):
        ts = quarter_series(dt(22, 0), 20)
        booking = {"q_start": ev_block.q_now(dt(22, 0)),
                   "q_end": ev_block.q_now(dt(23, 0)),
                   "kw": 5.5, "order_id": None, "completed": False}
        ev = ev_block.build_ev_array(ts, booking, ev_block.q_now(dt(22, 30)))
        self.assertEqual(ev[0], 0.0, "22:00 ar passerad")
        self.assertEqual(ev[1], 0.0, "22:15 ar passerad")
        self.assertEqual(ev[2], 5.5, "22:30 ar innevarande kvart")

    def test_none_booking_gives_all_zero(self):
        ts = quarter_series(dt(22, 0), 8)
        ev = ev_block.build_ev_array(ts, None, ev_block.q_now(dt(22, 0)))
        self.assertEqual(list(ev), [0.0] * 8)


class OldFormatTest(unittest.TestCase):
    """En fil skriven av den gamla modulen maste fortfarande lasas."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = ev_block._state_path
        ev_block._state_path = lambda: os.path.join(self.tmp, "ev_block.json")

    def tearDown(self):
        ev_block._state_path = self._orig

    def test_legacy_iso_booking_is_converted(self):
        legacy = {"start": dt(22, 30, day=16).isoformat(),
                  "end": dt(1, 30).isoformat(),
                  "kw": 5.5, "order_id": None}
        with open(os.path.join(self.tmp, "ev_block.json"), "w") as f:
            json.dump(legacy, f)
        b = ev_block.load_booking()
        self.assertEqual(b["q_start"], ev_block.q_now(dt(22, 30, day=16)))
        self.assertEqual(b["q_end"], ev_block.q_now(dt(1, 30)))
        self.assertFalse(b["completed"])


class NovemberCaseTest(unittest.TestCase):
    """Buggen hade redan slagit till 26->27 november 2026.

    Driftloggen visade da 'Nytt laddblock bokat: 2026-11-27 03:45 - 06:45'
    femton minuter efter att 00:30-03:30 tagit slut, och natten gav 27,82 kWh.
    Det utreddes som en separat foreteelse utan att nagon sag att mekanismen var
    identisk med 16->17 december. Testet laser fast att bada fallen tackes.

    Tidsstamplarna ar KVARTSJUSTERADE som appen skickar dem - bara `now` bar
    brakdel. Skickar man braktal i hela serien hamnar find_best_block i fel
    kvart och repliken ser ut att misslyckas trots att koden ar rätt.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = ev_block._state_path
        ev_block._state_path = lambda: os.path.join(self.tmp, "ev_block.json")

    def tearDown(self):
        ev_block._state_path = self._orig

    def test_november_night_is_not_rebooked_at_0330(self):
        start = datetime.datetime(2026, 11, 27, 0, 30, tzinfo=TZ)
        end = datetime.datetime(2026, 11, 27, 3, 30, tzinfo=TZ)
        ev_block.save_booking(ev_block.q_now(start), ev_block.q_now(end), kw=5.5)

        # 03:30-varvet, 0,4 s in i kvarten - da bokades 03:45-06:45 i drift.
        now = datetime.datetime(2026, 11, 27, 3, 30, 0, 400000, tzinfo=TZ)
        ts = [now.replace(microsecond=0) + datetime.timedelta(minutes=15 * i)
              for i in range(16)]

        booking, is_new = ev_block.resolve_booking(
            ts, [1.0] * 16, ev_block.q_now(now), True)

        self.assertIsNone(booking, "inget nytt block samma natt")
        self.assertFalse(is_new)
        self.assertTrue(ev_block.load_booking()["completed"])
