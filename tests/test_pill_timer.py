"""The pill's timer shows no zeros it does not need.

Ryan (31 Dec 2026): "no zeros until it justifies that amount", because
"00:42.0" makes the pill busy.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from popup import timer_text


class TimerText(unittest.TestCase):

    def test_grows_only_when_the_time_does(self):
        for secs, shown in ((0, "0s"), (9.9, "9s"), (42, "42s"), (59.99, "59s"),
                            (60, "1:00"), (65, "1:05"), (599, "9:59"),
                            (600, "10:00"), (3599, "59:59"), (3600, "1:00:00"),
                            (3723, "1:02:03"), (-1, "0s")):
            with self.subTest(secs=secs):
                self.assertEqual(shown, timer_text(secs))


if __name__ == "__main__":
    unittest.main()
