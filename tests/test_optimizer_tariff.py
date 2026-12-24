#!/usr/bin/env python3
"""
Tester för is_effekttariff_day — Göteborg Energis helgdagsdefinition.

Bakgrund (2026-12-24): holidays.Sweden följer lagen, där julafton och
nyårsafton inte är helgdagar. GE:s prislista räknar dem ändå som helgdag
(fotnot under pristabellen: "Helgdagar: lördag, söndag, julafton och
nyårsafton"). Koden ansåg därför julafton 2026 (torsdag) vara tariffdag.

Felet gick inte i säker riktning: peak_tracker skriver dagens högsta timme
till daily_peaks, och P1/P2/P3 härleds ur dygnstopparna — en fantomtopp på
en avgiftsfri dag håller p_thresh hög på de riktiga tariffdagarna.
"""
import datetime
import sys
import unittest
import zoneinfo
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.optimizer import is_effekttariff_day, GE_EXTRA_HELG

TZ = zoneinfo.ZoneInfo("Europe/Stockholm")


def d(y, m, day, hour=10):
    return datetime.datetime(y, m, day, hour, 0, tzinfo=TZ)


class TestAftnarArHelgdagar(unittest.TestCase):
    """Julafton och nyårsafton ska ge 0 kr även på vardagar."""

    def test_julafton_torsdag_2026_ar_inte_tariffdag(self):
        # 2026-12-24 är en torsdag — utan GE_EXTRA_HELG blev detta True.
        self.assertEqual(d(2026, 12, 24).weekday(), 3, "testet förutsätter torsdag")
        self.assertFalse(is_effekttariff_day(d(2026, 12, 24)))

    def test_nyarsafton_torsdag_2026_ar_inte_tariffdag(self):
        self.assertEqual(d(2026, 12, 31).weekday(), 3, "testet förutsätter torsdag")
        self.assertFalse(is_effekttariff_day(d(2026, 12, 31)))

    def test_julafton_lordag_2027_ar_inte_tariffdag(self):
        self.assertFalse(is_effekttariff_day(d(2027, 12, 24)))

    def test_bade_aftnarna_finns_i_listan(self):
        self.assertIn((12, 24), GE_EXTRA_HELG)
        self.assertIn((12, 31), GE_EXTRA_HELG)

    def test_dagarna_fore_och_efter_afton_ar_tariffdagar(self):
        # 23 dec (ons) och 28 dec (mån) är vanliga vardagar i tariffperioden.
        self.assertTrue(is_effekttariff_day(d(2026, 12, 23)))
        self.assertTrue(is_effekttariff_day(d(2026, 12, 28)))


class TestOvrigaHelgdagar(unittest.TestCase):
    """Lagens helgdagar ska fortsätta fungera via holidays.Sweden."""

    def test_juldagen_och_annandag_jul(self):
        self.assertFalse(is_effekttariff_day(d(2026, 12, 25)))
        self.assertFalse(is_effekttariff_day(d(2026, 12, 26)))

    def test_trettondag_jul_2027(self):
        # 2027-01-06 är en onsdag och röd dag.
        self.assertFalse(is_effekttariff_day(d(2027, 1, 6)))

    def test_forsta_maj_och_nationaldagen(self):
        self.assertFalse(is_effekttariff_day(d(2027, 5, 1)))
        self.assertFalse(is_effekttariff_day(d(2027, 6, 6)))


class TestHelgerOchSasong(unittest.TestCase):

    def test_helger_ar_aldrig_tariffdagar(self):
        for day in (26, 27):  # lördag, söndag
            self.assertFalse(is_effekttariff_day(d(2026, 12, day)))

    def test_utanfor_sasongen_ar_aldrig_tariffdag(self):
        # Vardagar i april-oktober.
        self.assertFalse(is_effekttariff_day(d(2026, 4, 15)))
        self.assertFalse(is_effekttariff_day(d(2026, 10, 15)))

    def test_sasongen_borjar_1_november(self):
        # 2026-11-02 är första vardagen i november (1 nov är söndag).
        self.assertFalse(is_effekttariff_day(d(2026, 11, 1)))
        self.assertTrue(is_effekttariff_day(d(2026, 11, 2)))

    def test_sasongen_slutar_31_mars(self):
        self.assertTrue(is_effekttariff_day(d(2027, 3, 30)))   # tisdag
        self.assertFalse(is_effekttariff_day(d(2027, 4, 1)))   # torsdag, april


class TestTidPavErkanInteDagen(unittest.TestCase):
    """is_effekttariff_day avser DATUMET — timfönstret 07-20 hanteras separat."""

    def test_kl_03_och_kl_23_ger_samma_svar_som_kl_10(self):
        for hour in (3, 10, 23):
            self.assertTrue(is_effekttariff_day(d(2026, 12, 23, hour)),
                            f"timme {hour} ska ge samma tariffdagssvar")

    def test_afton_ger_false_oberoende_av_timme(self):
        for hour in (0, 3, 7, 12, 19, 20, 23):
            self.assertFalse(is_effekttariff_day(d(2026, 12, 24, hour)),
                             f"julafton kl {hour} ska vara avgiftsfri")


if __name__ == "__main__":
    unittest.main(verbosity=2)
