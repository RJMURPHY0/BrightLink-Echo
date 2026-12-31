"""The pill, pop-up panel and notices share one slightly see-through look.

Ryan (24 Nov 2026): "slightly transparent, not too much". One value, so they
always match, and near-solid so the text reads over any page.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from glass import FROST_ALPHA, GLASS_ALPHA

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class Glass(unittest.TestCase):

    def test_slightly_see_through_not_too_much(self):
        self.assertGreaterEqual(GLASS_ALPHA, 0.85)
        self.assertLess(GLASS_ALPHA, 0.95)

    def test_popup_windows_use_it(self):
        # Sharp page behind: only until (or unless) there is a blur.
        src = _src("popup.py")
        self.assertIn('win.attributes("-alpha", GLASS_ALPHA)', src)
        self.assertIn('if self._frost.hwnd:', src)
        self.assertIn('win.attributes("-alpha", FROST_ALPHA)', src)

    def test_the_wash_keeps_its_colours_whatever_the_alpha_says(self):
        import glass
        orange, blue = bytes((0, 146, 243, 0)), bytes((230, 110, 30, 0))
        out = glass.wash((2, (orange + blue) * 2), 40, 10)
        self.assertEqual(40 * 10 * 4, len(out))
        # The smoothing may overshoot a little at the ends.
        for want, got in ((orange, out[:3]), (blue, out[39 * 4:39 * 4 + 3])):
            for a, b in zip(want, got):
                self.assertAlmostEqual(a, b, delta=30)

    def test_labels_read_over_a_white_or_black_page(self):
        # The pop-up's own text fades with it, so it is measured as seen:
        # 4.5:1 or better over the two worst pages.
        from popup import CP

        def seen(colour, page):
            return [FROST_ALPHA * int(colour[i:i + 2], 16)
                    + (1 - FROST_ALPHA) * page for i in (1, 3, 5)]

        def lum(rgb):
            parts = [v / 255 for v in rgb]
            parts = [v / 12.92 if v <= 0.03928
                     else ((v + 0.055) / 1.055) ** 2.4 for v in parts]
            return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]

        for page in (255, 0):
            for ink, fill in (("text", "bg"), ("text", "btn_bg"),
                              ("subtext", "bg"), ("subtext", "btn_bg"),
                              ("on_accent", "accent")):
                with self.subTest(page=page, ink=ink, fill=fill):
                    a, b = sorted((lum(seen(CP[ink], page)),
                                   lum(seen(CP[fill], page))), reverse=True)
                    self.assertGreaterEqual((a + 0.05) / (b + 0.05), 4.5)

    def test_notices_fade_in_to_it_not_to_solid(self):
        src = _src("app_window.py")
        self.assertIn("min(GLASS_ALPHA, alpha + step)", src)
        self.assertIn("min(GLASS_ALPHA, a + 0.14)", src)
        self.assertNotIn("min(1.0, alpha + step)", src)
        self.assertNotIn("min(1.0, a + 0.14)", src)


if __name__ == "__main__":
    unittest.main()
