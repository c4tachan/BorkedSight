import math
import unittest

from borkedsight.coords import (alt_az, format_dec, format_ra, j2000_to_jnow, jnow_to_j2000,
                                lst_hours, parse_sexagesimal, separation_deg, zenith_position_angle)
from borkedsight.wcs import TanWcs, parse_header_cards


class ZenithPositionAngleTests(unittest.TestCase):
    JD = 2461383.5

    @staticmethod
    def step(ra_h, dec, pa_deg, d_deg):
        """The point d_deg away in direction pa_deg (north through east)."""
        dec0, th, d = math.radians(dec), math.radians(pa_deg), math.radians(d_deg)
        dec1 = math.asin(math.sin(dec0) * math.cos(d) + math.cos(dec0) * math.sin(d) * math.cos(th))
        dra = math.atan2(math.sin(th) * math.sin(d) * math.cos(dec0),
                         math.cos(d) - math.sin(dec0) * math.sin(dec1))
        return ra_h + math.degrees(dra) / 15, math.degrees(dec1)

    def test_points_up(self):
        # A step that way gains the most altitude, a step across it none: checked with alt_az.
        lat, lon = 35.0, -80.0
        lst = lst_hours(lon, self.JD)
        for ha, dec in [(-3, 20), (2, 50), (5, -10), (-0.5, 70), (8, 80)]:
            ra = lst - ha
            pa = zenith_position_angle(ra, dec, lat, lon, self.JD)
            alt0 = alt_az(ra, dec, lat, lon, self.JD)[0]
            up = alt_az(*self.step(ra, dec, pa, 0.01), lat, lon, self.JD)[0] - alt0
            across = alt_az(*self.step(ra, dec, pa + 90, 0.01), lat, lon, self.JD)[0] - alt0
            self.assertAlmostEqual(up, 0.01, delta=1e-5, msg=(ha, dec))
            self.assertAlmostEqual(across, 0, delta=1e-5, msg=(ha, dec))
            self.assertEqual(pa < 0, ha < 0, (ha, dec))     # east of the meridian: up is to the west


class PrecessionTests(unittest.TestCase):
    def test_meeus_example_21b(self):
        # theta Persei, Meeus "Astronomical Algorithms" example 21.b (2028 Nov 13.19 TD)
        ra, dec = j2000_to_jnow(41.054063 / 15, 49.227750, jd=2462088.69)
        self.assertAlmostEqual(ra * 15, 41.547214, places=4)
        self.assertAlmostEqual(dec, 49.348483, places=4)

    def test_round_trip(self):
        for ra, dec in [(0.1, 0), (5.5, -5.4), (12, 89.5), (23.9, -60), (18.6, 38.8)]:
            r2, d2 = jnow_to_j2000(*j2000_to_jnow(ra, dec, jd=2461354.5), jd=2461354.5)
            self.assertLess(separation_deg(ra, dec, r2, d2) * 3600, 0.01)


class SexagesimalTests(unittest.TestCase):
    def test_parse(self):
        self.assertAlmostEqual(parse_sexagesimal("05:35:17"), 5 + 35 / 60 + 17 / 3600)
        self.assertAlmostEqual(parse_sexagesimal("05:35.3"), 5 + 35.3 / 60)
        self.assertAlmostEqual(parse_sexagesimal("-05*23'28"), -(5 + 23 / 60 + 28 / 3600))
        self.assertAlmostEqual(parse_sexagesimal("+45*30"), 45.5)
        self.assertAlmostEqual(parse_sexagesimal("-00:30:00"), -0.5)
        self.assertAlmostEqual(parse_sexagesimal("12.25"), 12.25)
        for bad in ["nan", "NaN", "inf", "-inf", "12:nan", "1e999"]:
            with self.assertRaises(ValueError, msg=bad):
                parse_sexagesimal(bad)

    def test_format(self):
        self.assertEqual(format_ra(5 + 35 / 60 + 17 / 3600), "05:35:17")
        self.assertEqual(format_ra(23.99999), "00:00:00")
        self.assertEqual(format_ra(5.5, high_precision=False), "05:30.0")
        self.assertEqual(format_dec(-(5 + 23 / 60 + 28 / 3600)), "-05*23'28")
        self.assertEqual(format_dec(-0.25, high_precision=False), "-00*15")
        self.assertEqual(format_dec(45.999999), "+46*00'00")


class WcsTests(unittest.TestCase):
    def make(self, dec0=-5.39, rot_deg=30.0, scale=3.87 / 3600):
        r = math.radians(rot_deg)
        return TanWcs(83.82, dec0, 640.5, 480.5,
                      -scale * math.cos(r), scale * math.sin(r), scale * math.sin(r), scale * math.cos(r))

    def test_reference_pixel(self):
        w = self.make()
        ra, dec = w.pix_to_world(640.5, 480.5)
        self.assertAlmostEqual(ra * 15, 83.82, places=9)
        self.assertAlmostEqual(dec, -5.39, places=9)
        self.assertAlmostEqual(w.pixel_scale_arcsec, 3.87, places=6)

    def test_round_trip(self):
        for dec0 in (-5.39, 60.0, 88.9):
            w = self.make(dec0=dec0)
            for x, y in [(1, 1), (1280, 960), (2000, -500), (640.5, 100)]:
                x2, y2 = w.world_to_pix(*w.pix_to_world(x, y))
                self.assertAlmostEqual(x, x2, places=6)
                self.assertAlmostEqual(y, y2, places=6)

    def test_header_cdelt(self):
        cards = [f"{k:<8}= {v:>20}" for k, v in
                 [("CRVAL1", "10.0"), ("CRVAL2", "20.0"), ("CRPIX1", "5.0"), ("CRPIX2", "6.0"),
                  ("CDELT1", "-0.001"), ("CDELT2", "0.001"), ("CROTA2", "0.0")]] + ["END"]
        w = TanWcs.from_header(parse_header_cards(cards))
        self.assertEqual((w.cd11, w.cd22), (-0.001, 0.001))


if __name__ == "__main__":
    unittest.main()
