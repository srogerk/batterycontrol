"""Tester for Solcast-läsaren i src/forecast.py.

Fokus: P10-valet och att ett trasigt fält aldrig blir en tyst solnolla.

Kor: python3 -m unittest discover -s tests -v
"""

import datetime
import os
import sys
import unittest
import zoneinfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import forecast  # noqa: E402

TZ = zoneinfo.ZoneInfo("Europe/Stockholm")


def punkt(ts, **falt):
    return dict(period_start=ts, **falt)


class TestSolcastLookup(unittest.TestCase):

    def test_anvander_p10_inte_estimate(self):
        # Karna i Rogers beslut 2026-12-08: P10 ska styra, inte pv_estimate.
        raw = [punkt("2026-12-08T11:00:00+00:00",
                     pv_estimate=3.2233, pv_estimate10=2.5366, pv_estimate90=3.2233)]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        # 11:00 UTC = 12:00 lokal (CET)
        self.assertAlmostEqual(lookup["2026-12-08 12:00"], 2.5366, places=4)

    def test_p10_ar_lagre_an_estimate(self):
        # Skyddet ska dra nedat: P10 <= estimate for alla kvantiler Solcast ger.
        raw = [punkt("2026-12-08T12:00:00+00:00",
                     pv_estimate=3.2233, pv_estimate10=2.5366, pv_estimate90=3.2233)]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        self.assertLess(lookup["2026-12-08 13:00"], 3.2233)

    def test_saknat_p10_faller_tillbaka_pa_estimate(self):
        # Aldre/partiella filer kan sakna pv_estimate10. Da ska vardet INTE
        # bli 0,0 (tyst solnolla) utan hamta pv_estimate.
        raw = [punkt("2026-12-08T11:00:00+00:00", pv_estimate=3.2233)]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        self.assertAlmostEqual(lookup["2026-12-08 12:00"], 3.2233, places=4)

    def test_punkt_utan_bada_falten_hoppas_over(self):
        # Finns varken p10 eller estimate ska nyckeln saknas helt - inte vara
        # 0.0. Anroparens .get(key, 0.0) ska inte kunna gora sol av ett trasigt falt.
        raw = [punkt("2026-12-08T11:00:00+00:00", pv_estimate90=3.0)]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        self.assertNotIn("2026-12-08 12:00", lookup)

    def test_olasbart_varde_hoppas_over_utan_att_krascha(self):
        raw = [punkt("2026-12-08T11:00:00+00:00",
                     pv_estimate10="inte-ett-tal", pv_estimate=1.0)]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        self.assertNotIn("2026-12-08 12:00", lookup)

    def test_trasig_period_start_stopper_inte_hela_korningen(self):
        raw = [
            punkt("inte-ett-datum", pv_estimate10=1.0),
            punkt("2026-12-08T12:00:00+00:00", pv_estimate10=2.0),
        ]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        self.assertEqual(len(lookup), 1)
        self.assertIn("2026-12-08 13:00", lookup)

    def test_noll_ar_ett_giltigt_varde(self):
        # P10 = 0.0 ar verklig information (ingen sol), inte "saknas".
        raw = [punkt("2026-12-08T23:00:00+00:00", pv_estimate10=0.0, pv_estimate=0.0)]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        self.assertIn("2026-12-09 00:00", lookup)
        self.assertEqual(lookup["2026-12-09 00:00"], 0.0)

    def test_tidszon_konverteras_till_lokal(self):
        # Solcast-filen ar UTC; nycklarna maste vara lokal tid, annars matchar
        # de aldrig prognosens kvartar.
        raw = [punkt("2026-06-15T10:00:00+00:00", pv_estimate10=5.0)]
        lookup = forecast.build_solcast_lookup(raw, TZ)
        self.assertIn("2026-06-15 12:00", lookup)   # CEST = UTC+2 pa sommaren


if __name__ == "__main__":
    unittest.main()
