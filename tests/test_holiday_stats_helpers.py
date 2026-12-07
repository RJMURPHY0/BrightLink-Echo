"""Holiday tests: stats and range helpers (fixed dates, no clock, no network)."""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import stats


def _d(m, d, y=2026):
    return datetime.date(y, m, d)


class SavedMinutesTests(unittest.TestCase):
    def test_no_words_saves_nothing(self):
        self.assertEqual(stats._saved_minutes(0, 30), 0.0)

    def test_uses_real_duration_when_known(self):
        # 80 words typed at 40 wpm = 2 min; dictated in 60 s = 1 min
        self.assertAlmostEqual(stats._saved_minutes(80, 60), 1.0)

    def test_falls_back_to_nominal_speed_without_duration(self):
        # 160 words: 4 min typing, 1 min dictating
        self.assertAlmostEqual(stats._saved_minutes(160, 0), 3.0)

    def test_never_negative(self):
        self.assertEqual(stats._saved_minutes(10, 3600), 0.0)


class RefineSecondsTests(unittest.TestCase):
    def test_default_prompt_words_used_when_zero(self):
        self.assertEqual(stats.refine_manual_seconds(0),
                         stats.refine_manual_seconds(stats.REFINE_DEFAULT_PROMPT_WORDS))

    def test_saved_floored_at_zero(self):
        self.assertEqual(stats.refine_saved_seconds(10_000), 0.0)

    def test_saved_is_manual_minus_elapsed(self):
        self.assertAlmostEqual(stats.refine_saved_seconds(5, 10),
                               stats.refine_manual_seconds(10) - 5)

    def test_negative_elapsed_treated_as_zero(self):
        self.assertAlmostEqual(stats.refine_saved_seconds(-50, 10),
                               stats.refine_manual_seconds(10))


class BestStreakTests(unittest.TestCase):
    def test_empty_and_garbage(self):
        self.assertEqual(stats._best_streak([]), 0)
        self.assertEqual(stats._best_streak(None), 0)
        self.assertEqual(stats._best_streak(["nope", ""]), 0)

    def test_missed_weekday_resets_run(self):
        # Mon 3 Aug, Tue 4, (Wed 5 missed), Thu 6, Fri 7
        isos = ["2026-08-03", "2026-08-04", "2026-08-06", "2026-08-07"]
        self.assertEqual(stats._best_streak(isos), 2)

    def test_unused_weekend_bridges_without_counting(self):
        # Fri 7 Aug, Mon 10 Aug
        self.assertEqual(stats._best_streak(["2026-08-07", "2026-08-10"]), 2)

    def test_used_weekend_counts(self):
        self.assertEqual(
            stats._best_streak(["2026-08-07", "2026-08-08", "2026-08-10"]), 3)

    def test_order_does_not_matter(self):
        self.assertEqual(
            stats._best_streak(["2026-08-04", "2026-08-03", "2026-08-05"]), 3)


class WordsByRangeTests(unittest.TestCase):
    def test_future_row_counts_only_in_all(self):
        today = _d(8, 5)
        t = stats._words_by_range({"2026-08-20": {"w": 7}}, 0, today)
        self.assertEqual(t["all"], 7)
        self.assertEqual(t["today"], 0)
        self.assertEqual(t["month"], 0)

    def test_carry_only_in_all(self):
        t = stats._words_by_range({}, 100, _d(8, 5))
        self.assertEqual(t["all"], 100)
        self.assertEqual(t["year"], 0)

    def test_bad_date_skipped(self):
        t = stats._words_by_range({"bad": {"w": 9}}, 0, _d(8, 5))
        self.assertEqual(t["all"], 0)


class UtcIsoTests(unittest.TestCase):
    def test_garbage_gives_none(self):
        for v in ("", None, "not a date"):
            self.assertIsNone(stats._utc_iso_to_local_date(v))

    def test_z_and_offset_forms_agree(self):
        a = stats._utc_iso_to_local_date("2026-08-03T12:00:00Z")
        b = stats._utc_iso_to_local_date("2026-08-03T12:00:00+00:00")
        self.assertEqual(a, b)
        self.assertIsNotNone(a)


class RangeBoundsTests(unittest.TestCase):
    def test_months_back_clamps_to_month_end(self):
        self.assertEqual(config._months_back(_d(3, 31), 1), _d(2, 28))
        self.assertEqual(config._months_back(_d(3, 31, 2028), 1), _d(2, 29, 2028))

    def test_months_back_crosses_year(self):
        self.assertEqual(config._months_back(_d(1, 15), 2), _d(11, 15, 2025))

    def test_last_week_is_previous_monday_to_sunday(self):
        # 2026-08-05 is a Wednesday
        self.assertEqual(config.named_range_bounds("lastweek", _d(8, 5)),
                         (_d(7, 27), _d(8, 2)))

    def test_last_month_across_year_end(self):
        self.assertEqual(config.named_range_bounds("lastmonth", _d(1, 10)),
                         (_d(12, 1, 2025), _d(12, 31, 2025)))

    def test_rolling_three_months_is_inclusive(self):
        self.assertEqual(config.named_range_bounds("3m", _d(8, 5)),
                         (_d(5, 6), _d(8, 5)))

    def test_all_is_none(self):
        self.assertIsNone(config.named_range_bounds("all", _d(8, 5)))

    def test_custom_range_swaps_reversed_dates(self):
        self.assertEqual(config.parse_custom_range("custom:2026-09-09:2026-09-01"),
                         (_d(9, 1), _d(9, 9)))

    def test_custom_range_rejects_bad_input(self):
        for v in (None, 5, "custom:2026-09-01", "custom:x:y", "week"):
            self.assertIsNone(config.parse_custom_range(v), v)


if __name__ == "__main__":
    unittest.main()
