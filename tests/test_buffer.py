#!/usr/bin/env python3
"""
Tester för bufferten under effektklumpen (Rogers spec 2026-12-27).

Varje test motsvarar ett mätt beteende. Kommentarerna namnger mätningen, så
att en framtida ändring kan avgöra om den bryter mot ett faktiskt fynd eller
bara mot en åsikt.
"""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import buffer as buf

SOC_MIN = 3.75
NOMINAL = 25.0


def ts_series(start_hour, n, day=28):
    base = datetime.datetime(2026, 12, day, start_hour, 0)
    return [base + datetime.timedelta(minutes=15 * i) for i in range(n)]


class TestBufferTarget(unittest.TestCase):

    def test_fullt_behov_vid_fonstrets_ingang(self):
        self.assertAlmostEqual(buf.buffer_target_kwh(7.0), 4.0)

    def test_trappa_ned_till_slutvarde(self):
        # Slutvardet galler nu 20:00 (fonstret stanger da, matt 2026-12-27).
        self.assertAlmostEqual(buf.buffer_target_kwh(20.0), 1.0)
        # 19:00 ar ett steg PA trappan, inte slutet: 1,231 kWh, inte 1,0.
        self.assertAlmostEqual(buf.buffer_target_kwh(19.0), 1.2308, places=4)

    def test_mitt_i_fonstret_ar_linjart(self):
        # Fönstret är 07-20 (13 h), så halva skillnaden kvar ligger 13:30.
        # Mätt 2026-12-27: 4,00 -> 1,00 över 13 h = 0,231 kWh/h.
        self.assertAlmostEqual(buf.buffer_target_kwh(13.5), 2.5)
        self.assertAlmostEqual(buf.buffer_target_kwh(12.0), 2.8462, places=3)
        self.assertAlmostEqual(buf.buffer_target_kwh(8.0), 3.7692, places=3)

    def test_lika_mycket_per_timme(self):
        # "1/3 kWh/h i en fast trappa" (Rogers ord). Differensen mellan två
        # på varandra följande timmar ska vara konstant.
        diffs = [buf.buffer_target_kwh(h) - buf.buffer_target_kwh(h + 1)
                 for h in range(7, 20)]
        for d in diffs:
            self.assertAlmostEqual(d, 3.0 / 13.0, places=6)

    def test_fore_fonstret_ar_behovet_fullt(self):
        # LP:n måste få ladda UPP till behovet före 07:00, annars finns ingen
        # buffert när fönstret börjar (mätt: 23 dec hade 0,0 kWh över golv).
        for h in (0.0, 3.0, 6.75):
            self.assertAlmostEqual(buf.buffer_target_kwh(h), 4.0)

    def test_efter_fonstret_ar_reserven_slappt(self):
        # Efter 19:00 kan effekttoppen inte längre slås. Att hålla kvar energi
        # då kostar urladdning utan att skydda något.
        # Mätt: håll kvar 1 kWh gav lägsta-SOC 8,33 men 0,60 kWh mindre
        # urladdning än att släppa (12,32 -> 11,67 vid 80 % SOC).
        self.assertAlmostEqual(buf.buffer_target_kwh(20.0), 1.0)
        self.assertAlmostEqual(buf.buffer_target_kwh(23.0), 1.0)

    def test_konfigurerbar_storlek(self):
        self.assertAlmostEqual(buf.buffer_target_kwh(7.0, buffer_kwh=8.0), 8.0)
        self.assertAlmostEqual(buf.buffer_target_kwh(20.0, buffer_kwh=8.0, end_kwh=0.0), 0.0)

    def test_noll_behov_ger_noll_golv(self):
        # Med buffer_kwh = 0 ska ingen buffert finnas - då är golvet SOC_MIN.
        floors = buf.soc_floor_series(ts_series(7, 48), 20.0, SOC_MIN,
                                      buffer_kwh=0.0, end_kwh=0.0)
        for f in floors:
            self.assertAlmostEqual(f, SOC_MIN)


class TestSocFloorSeries(unittest.TestCase):

    def test_golvet_ar_absolut_per_klockslag(self):
        # Mätt 2026-12-27: en indexerad trappa ger ingen återhämtning alls när
        # horisonten börjar inne i fönstret. Golvet måste läsa KLOCKSLAGET.
        # Horisont från 12:00 med gott om tid -> 3,333 kWh + SOC_MIN.
        late = buf.soc_floor_series(ts_series(12, 8), 20.0, SOC_MIN)
        early = buf.soc_floor_series(ts_series(7, 8), 20.0, SOC_MIN)
        self.assertAlmostEqual(late[0], SOC_MIN + 2.8462, places=3)
        self.assertAlmostEqual(early[0], SOC_MIN + 4.0, places=3)
        # Skillnaden är 5 timmar x 0,231 kWh. Det är den absoluta trappan
        # som ger den, inte indexet.
        self.assertAlmostEqual(early[0] - late[0], 5 * 3.0 / 13.0, places=3)

    def test_golvet_klamras_mot_laddformaga(self):
        # Ett hårt oklamrat golv gjorde LP:n OLÖSLIG (HiGHS Status 8) när
        # batteriet stod på SOC_MIN. Klamringen ger ett mål som går att nå.
        floors = buf.soc_floor_series(ts_series(7, 4), SOC_MIN, SOC_MIN)
        # Kvart 1 kan batteriet ladda 2,375 kWh -> golv SOC_MIN + 2,375.
        self.assertAlmostEqual(floors[0], SOC_MIN + buf.MAX_KWH_PER_QUARTER, places=3)
        # Det får aldrig överstiga det önskade behovet (5,0).
        self.assertLessEqual(floors[0], SOC_MIN + 5.0)

    def test_klamringen_vaxer_med_horisonten(self):
        # Start på SOC_MIN: kravet växer i takt med att batteriet hinner ladda,
        # men det kan aldrig överstiga trappans mål för klockslaget.
        floors = buf.soc_floor_series(ts_series(7, 40), SOC_MIN, SOC_MIN)
        self.assertLess(floors[0], floors[10])   # kan ladda mer på längre tid
        # Efter en kvart är förmågan 2,375 kWh; efter tre räcker den för det
        # mål som gäller då (07:45 -> 4,75 kWh).
        self.assertAlmostEqual(floors[0], SOC_MIN + 2.375, places=3)
        self.assertAlmostEqual(floors[3], SOC_MIN + 3.8269, places=3)
        # Längre fram är det trappan, inte laddförmågan, som sätter golvet.
        self.assertAlmostEqual(floors[39], SOC_MIN + buf.buffer_target_kwh(16.75), places=3)

    def test_golvet_ar_aldrig_under_soc_min(self):
        for start in (0, 7, 12, 18, 23):
            for soc in (SOC_MIN, 5.0, 10.0, 25.0):
                for f in buf.soc_floor_series(ts_series(start, 8), soc, SOC_MIN):
                    self.assertGreaterEqual(f, SOC_MIN - 1e-9)

    def test_golvet_overstiger_aldrig_soc_max(self):
        for f in buf.soc_floor_series(ts_series(7, 48), 25.0, SOC_MIN):
            self.assertLessEqual(f, NOMINAL)

    def test_klamras_inte_mot_aktuell_soc(self):
        # MÄTT FÄLLA: klamring mot soc_now varje kvart dödar bufferten -
        # SOC på golvet gav alla B (0/2,5/5/8) => 0,39 kWh urladdning.
        # Med rätt klamring ska ett batteri på golvet ändå få ett STIGANDE
        # mål, eftersom det kan ladda.
        floors = buf.soc_floor_series(ts_series(7, 12), SOC_MIN, SOC_MIN)
        self.assertGreater(floors[3], floors[0])
        self.assertGreater(floors[-1], SOC_MIN)

    def test_langd_matchar_timestamps(self):
        for n in (1, 4, 48, 192):
            self.assertEqual(len(buf.soc_floor_series(ts_series(7, n), 10.0, SOC_MIN)), n)


class TestBufferAvailable(unittest.TestCase):

    def test_tomt_batteri_ger_noll_reserv(self):
        # 15 % SOC = exakt SOC_MIN. Bufferten kan inte existera.
        # Mätt 2026-12-27 17:29: SOC 15 %, dvs 3,75 kWh.
        self.assertAlmostEqual(buf.buffer_available_kwh(SOC_MIN, SOC_MIN), 0.0)

    def test_reserven_kapas_till_behovet(self):
        # 80 % SOC = 20 kWh, men behovet är 4 kWh.
        self.assertAlmostEqual(buf.buffer_available_kwh(20.0, SOC_MIN), 4.0)

    def test_reserven_ar_det_som_finns_over_golvet(self):
        self.assertAlmostEqual(buf.buffer_available_kwh(8.75, SOC_MIN), 4.0)
        self.assertAlmostEqual(buf.buffer_available_kwh(6.0, SOC_MIN), 2.25)

    def test_under_golvet_ger_noll_inte_negativt(self):
        self.assertAlmostEqual(buf.buffer_available_kwh(2.0, SOC_MIN), 0.0)


class TestKonstanter(unittest.TestCase):

    def test_maxkvart_stammer_med_fysiken(self):
        # 10 kW i 15 min med 95 % verkningsgrad = 2,375 kWh.
        self.assertAlmostEqual(buf.MAX_KWH_PER_QUARTER, 2.375, places=4)

    def test_trappan_ar_konsistent_med_default(self):
        # 4,0 -> 1,0 över 13 h = 0,231 kWh/h.
        drop = buf.DEFAULT_BUFFER_KWH - buf.DEFAULT_BUFFER_END_KWH
        per_hour = drop / (buf.WINDOW_END_HOUR - buf.WINDOW_START_HOUR)
        self.assertAlmostEqual(per_hour, 3.0 / 13.0, places=4)


class TestTariffdag(unittest.TestCase):
    """Bufferten kostar bara pa tariffdagar (Rogers beslut 2026-12-27).

    Matt: 24-27 dec 2026 var jul/helg. Ingen effekttopp kan slas da, sa
    varje kWh som halls tillbaka ar ren forlust (~25 kr/manad for noll nytta).
    """

    def test_helg_ger_noll_behov(self):
        # 26 dec 2026 = lordag.
        self.assertAlmostEqual(
            buf.buffer_target_kwh(7.0, tariff_day=False), 0.0)
        self.assertAlmostEqual(
            buf.buffer_target_kwh(13.0, tariff_day=False), 0.0)

    def test_tariffdag_ger_fullt_behov(self):
        self.assertAlmostEqual(
            buf.buffer_target_kwh(7.0, tariff_day=True), 4.0)

    def test_golvet_ar_soc_min_pa_hela_helgen(self):
        # Lordag 26 dec 07:00 -> 09:00. Ingen buffert, inget golv.
        ts = [datetime.datetime(2026, 12, 26, 7, 0) + datetime.timedelta(minutes=15 * i)
              for i in range(9)]
        for f in buf.soc_floor_series(ts, 20.0, SOC_MIN):
            self.assertAlmostEqual(f, SOC_MIN)

    def test_horisont_over_midnatt_tander_forst_pa_mandagen(self):
        # Sondag 27 dec 22:00 -> mandag 28 dec 07:45.
        # Sondagen ska vara noll, mandagen ska ha fullt golv fran 00:00.
        # Mätt: golvet ar 0,000 over SOC_MIN kl 22-23, 4,000 fran midnatt.
        ts = [datetime.datetime(2026, 12, 27, 22, 0) + datetime.timedelta(minutes=15 * i)
              for i in range(40)]
        f = buf.soc_floor_series(ts, 20.0, SOC_MIN)
        # 22:00-23:45 = 8 kvartar in i sondagen.
        for i in range(8):
            self.assertAlmostEqual(f[i], SOC_MIN)
        # Mandag 00:00 (index 8) och framat: fullt behov.
        self.assertAlmostEqual(f[8], SOC_MIN + 4.0, places=3)
        # Mandag 07:00 (index 36) har fortfarande fullt behov ...
        self.assertAlmostEqual(f[36], SOC_MIN + 4.0, places=3)
        # ... men 07:45 (index 39) har trappan borjat: 4,0 - 3,0*(0,75/13).
        self.assertAlmostEqual(f[-1], SOC_MIN + 3.8269, places=3)

    def test_julafton_ar_inte_tariffdag(self):
        # GE rakner julafton som helgdag aven nar den infaller pa vardag
        # (GE_EXTRA_HELG). 24 dec 2026 = torsdag.
        ts = [datetime.datetime(2026, 12, 24, 9, 0) + datetime.timedelta(minutes=15 * i)
              for i in range(4)]
        for f in buf.soc_floor_series(ts, 20.0, SOC_MIN):
            self.assertAlmostEqual(f, SOC_MIN)


class TestBufferTracker(unittest.TestCase):
    """buffer_used: det peak-shavingen tog UTOVER planen.

    Roger 2026-12-27: "det som peak-shavingen tog, dvs det som släpptes till
    LP räknas inte". Gränsen går alltså vid PLANERAD urladdning, inte vid noll.
    """

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        os.environ["BATTERYCONTROL_DATA_DIR"] = self.tmp
        # paths.data_file() läser miljön vid anrop, så modulen kan laddas om
        # utan att röra den riktiga /data-katalogen.
        import importlib
        import src.paths as paths
        import src.buffer_tracker as tracker
        importlib.reload(paths)
        importlib.reload(tracker)
        self.bt = tracker
        self.now = datetime.datetime(2026, 12, 28, 10, 0)

    def tearDown(self):
        os.environ.pop("BATTERYCONTROL_DATA_DIR", None)

    def test_foljde_planen_ger_noll(self):
        st = self.bt.update_buffer_used(2.0, 2.0, self.now, True, 40.0)
        self.assertAlmostEqual(st["quarter_kwh"], 0.0)

    def test_overskott_utover_plan_raknas(self):
        # Plan 2,0 kW, faktisk 5,0 kW -> 3,0 kW över i en kvart = 0,75 kWh.
        st = self.bt.update_buffer_used(2.0, 5.0, self.now, True, 40.0)
        self.assertAlmostEqual(st["quarter_kwh"], 0.75, places=4)

    def test_mindre_an_planerat_ger_noll_inte_negativt(self):
        st = self.bt.update_buffer_used(2.0, 1.0, self.now, True, 40.0)
        self.assertAlmostEqual(st["quarter_kwh"], 0.0)

    def test_laddning_ger_noll(self):
        st = self.bt.update_buffer_used(0.0, -2.0, self.now, True, 40.0)
        self.assertAlmostEqual(st["quarter_kwh"], 0.0)

    def test_utanfor_fonstret_raknas_inget(self):
        # Peak-shaving kan bara förbruka bufferten i tariffönstret.
        st = self.bt.update_buffer_used(2.0, 8.0, self.now, False, 40.0)
        self.assertAlmostEqual(st["quarter_kwh"], 0.0)

    def test_dagssumman_ackumuleras(self):
        self.bt.update_buffer_used(0.0, 2.0, self.now, True, 40.0)
        st = self.bt.update_buffer_used(0.0, 2.0, self.now, True, 40.0)
        self.assertAlmostEqual(st["used_kwh"], 1.0, places=3)

    def test_nollstalls_vid_dygnsskifte(self):
        self.bt.update_buffer_used(0.0, 4.0, self.now, True, 40.0)
        nxt = self.bt.update_buffer_used(0.0, 0.0,
                                         datetime.datetime(2026, 12, 29, 0, 15),
                                         False, 30.0)
        self.assertAlmostEqual(nxt["used_kwh"], 0.0)
        self.assertEqual(nxt["date"], "2026-12-29")


if __name__ == "__main__":
    unittest.main()
