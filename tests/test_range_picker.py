"""The "Your impact" from/to range.

Two halves, pinned separately: the picker (a Dropdown with a second tab holding
a calendar) and the range key it produces, which has to scope every card the
same way the five named windows already do.
"""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tkinter as tk

import config as config_mod
import stats as stats_mod
from app_window import C, Dropdown, RangePicker, _period_span_label, _span_label

_SHARED_ROOT = None
_LABELS = ["Today", "Yesterday", "This week", "Last week", "This month",
           "Last month", "Last 3 months", "Last 6 months", "Last 12 months",
           "All time"]


def _shared_root():
    global _SHARED_ROOT
    if _SHARED_ROOT is not None and _SHARED_ROOT.winfo_exists():
        return _SHARED_ROOT
    try:
        _SHARED_ROOT = tk.Tk()
    except Exception as e:                          # no window station (CI)
        raise unittest.SkipTest(f"Tk unavailable: {e}")
    _SHARED_ROOT.geometry("440x620")
    return _SHARED_ROOT


def tearDownModule():
    global _SHARED_ROOT
    if _SHARED_ROOT is not None:
        try:
            _SHARED_ROOT.destroy()
        except Exception:
            pass
        _SHARED_ROOT = None


class RangeKeyTests(unittest.TestCase):
    """"custom:<start>:<end>" is the whole contract between the picker, the
    config file and the stats window."""

    def test_round_trip(self):
        self.assertEqual(
            config_mod.parse_custom_range("custom:2026-09-01:2026-09-09"),
            (datetime.date(2026, 9, 1), datetime.date(2026, 9, 9)))

    def test_reversed_span_is_normalised(self):
        self.assertEqual(
            config_mod.parse_custom_range("custom:2026-09-09:2026-09-01"),
            (datetime.date(2026, 9, 1), datetime.date(2026, 9, 9)))

    def test_rubbish_is_rejected(self):
        for bad in ("custom:", "custom:2026-09-01", "custom:a:b", "week", "",
                    None, "custom:2026-13-01:2026-09-09"):
            self.assertIsNone(config_mod.parse_custom_range(bad))

    def test_config_accepts_a_custom_key(self):
        self.assertTrue(config_mod._valid_impact_range("custom:2026-01-01:2026-01-31"))
        self.assertTrue(config_mod._valid_impact_range("week"))
        self.assertFalse(config_mod._valid_impact_range("custom:nonsense"))


class SpanLabelTests(unittest.TestCase):
    def test_two_dates(self):
        self.assertEqual(_span_label(datetime.date(2026, 9, 1),
                                     datetime.date(2026, 9, 9)),
                         "1 Sep to 9 Sep")

    def test_single_day(self):
        d = datetime.date(2026, 9, 9)
        self.assertEqual(_span_label(d, d), "9 Sep")

    def test_crossing_years_shows_the_year(self):
        self.assertEqual(_span_label(datetime.date(2025, 12, 30),
                                     datetime.date(2026, 1, 2)),
                         "30 Dec 25 to 2 Jan 26")


class _Host:
    """Stands in for AppWindow: a section (a plain frame) that the panel is
    swapped in for, exactly like _toggle_range_panel does."""

    H = 204

    def __init__(self, root):
        self.frame = tk.Frame(root, bg=C["bg"], width=384)
        self.frame.pack(fill="x")
        self.section = tk.Frame(self.frame, bg=C["surface"], height=self.H)
        self.section.pack(fill="x")
        self.bar = tk.Frame(self.section, bg=C["surface"])
        self.bar.pack(fill="x")
        self.panel = tk.Canvas(self.frame, bg=C["bg"], highlightthickness=0,
                               bd=0, height=self.H, width=384)
        self.toggles = []

    def toggle(self, show, paint):
        self.toggles.append(show)
        if show:
            self.section.pack_forget()
            self.panel.pack(fill="x")
            self.frame.update_idletasks()
            paint()
        else:
            self.panel.pack_forget()
            self.section.pack(fill="x")
            paint()


def _picker(test, **kw):
    root = _shared_root()
    host = _Host(root)
    test.addCleanup(host.frame.destroy)
    var = tk.StringVar(value="All time")
    p = RangePicker(host.bar, var, _LABELS, bg=C["surface"],
                    panel=host.panel, on_toggle=host.toggle, **kw)
    p.pack()
    root.update_idletasks()
    test.addCleanup(p.close)
    return root, host, var, p


class CalmPeriodsTests(unittest.TestCase):
    """Only the chosen period is a boxed tile with a tick; the rest are plain
    rows (2026-10-28: ten bordered tiles and ten rings read as busy)."""

    def setUp(self):
        self.root, self.host, self.var, self.p = _picker(self)

    def test_only_the_chosen_period_draws_a_tile_and_tick(self):
        self.p.open()
        self.assertEqual(2, len(self.p._tile_imgs))

    def test_period_rows_never_overlap_and_stay_inside(self):
        self.p.open()
        w, h = self.p._menu_w, self.p._menu_h
        rows = [x for x in self.p._hits if x[1] > self.p._TAB_H]
        self.assertEqual(len(_LABELS), len(rows))
        for a in rows:
            self.assertGreaterEqual(a[0], 0)
            self.assertLessEqual(a[2], w)
            self.assertLessEqual(a[3], h)
            for b in rows:
                if a is not b:
                    self.assertFalse(a[0] < b[2] and b[0] < a[2]
                                     and a[1] < b[3] and b[1] < a[3])


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.periods = []
        self.spans = []
        self.root, self.host, self.var, self.p = _picker(
            self, on_period=self.periods.append,
            on_custom=lambda a, b: self.spans.append((a, b)))

    def test_it_is_still_a_dropdown(self):
        # The closed control and the dismiss-anywhere binding are inherited,
        # not reimplemented.
        self.assertIsInstance(self.p, Dropdown)
        self.assertTrue(hasattr(self.p, "_on_toplevel_click"))

    def test_two_clicks_make_a_span(self):
        a = datetime.date(2026, 9, 1)
        b = datetime.date(2026, 9, 9)
        self.p._pick_day(a)
        self.assertEqual((self.p._sel_start, self.p._sel_end), (a, None))
        self.p._pick_day(b)
        self.assertEqual((self.p._sel_start, self.p._sel_end), (a, b))

    def test_a_click_before_the_start_restarts_rather_than_inverting(self):
        self.p._pick_day(datetime.date(2026, 9, 9))
        self.p._pick_day(datetime.date(2026, 9, 1))
        self.assertEqual(self.p._sel_start, datetime.date(2026, 9, 1))
        self.assertIsNone(self.p._sel_end)

    def test_apply_reports_the_span_and_labels_the_control(self):
        self.p.open()
        self.p._pick_day(datetime.date(2026, 9, 1))
        self.p._pick_day(datetime.date(2026, 9, 9))
        self.p._apply_custom()
        self.assertEqual(self.spans,
                         [(datetime.date(2026, 9, 1), datetime.date(2026, 9, 9))])
        self.assertEqual(self.var.get(), "1 Sep to 9 Sep")
        self.assertEqual(self.host.toggles, [True, False], "panel left open")

    def _day_items(self, cv):
        return [i for i in cv.find_all() if cv.type(i) == "text"
                and cv.itemcget(i, "text").isdigit()]

    def test_only_this_months_days_are_drawn(self):
        # Ryan (2026-09-28): no 31 Aug / 1-11 Oct filler round September.
        self.p._tab = "custom"
        self.p._cal_month = datetime.date(2026, 9, 1)
        self.p.open()
        cv = self.p._menu_cv
        days = [cv.itemcget(i, "text") for i in self._day_items(cv)]
        self.assertEqual(days, [str(d) for d in range(1, 31)])

    def test_grid_rows_follow_the_month(self):
        self.assertEqual(RangePicker._grid_rows(datetime.date(2026, 9, 1)), 5)
        self.assertEqual(RangePicker._grid_rows(datetime.date(2027, 2, 1)), 4)
        self.assertEqual(RangePicker._grid_rows(datetime.date(2026, 3, 1)), 6)

    def test_calendar_left_fields_right(self):
        self.p._tab = "custom"
        self.p.open()
        cv = self.p._menu_cv
        day_x = max(cv.coords(i)[0] for i in self._day_items(cv))
        ent_x = min(cv.coords(i)[0] for i in cv.find_all()
                    if cv.type(i) == "window")
        self.assertLess(day_x, ent_x)

    def test_calendar_fits_the_panel(self):
        self.p._tab = "custom"
        for m in (datetime.date(2026, 3, 1), datetime.date(2027, 2, 1)):
            self.p._cal_month = m
            self.p.open()
            cv = self.p._menu_cv
            bottom = max(cv.coords(i)[1] for i in self._day_items(cv))
            self.assertLess(bottom, self.p._menu_h - 8)
            self.p.close()

    def test_every_period_tile_shows_its_dates(self):
        # At the real panel height the tiles come out under 30px; the date
        # line must still be drawn on every one of them.
        root, host, var, p = _picker(self, describe=lambda v: "19 to 25 Oct")
        p._tab = "periods"
        p.open()
        cv = p._menu_cv
        dates = [i for i in cv.find_all() if cv.type(i) == "text"
                 and cv.itemcget(i, "text") == "19 to 25 Oct"]
        self.assertEqual(len(dates), len(_LABELS))

    def test_apply_with_one_date_is_a_single_day(self):
        d = datetime.date(2026, 9, 4)
        self.p._pick_day(d)
        self.p._apply_custom()
        self.assertEqual(self.spans, [(d, d)])

    def test_apply_with_nothing_picked_does_nothing(self):
        self.p._apply_custom()
        self.assertEqual(self.spans, [])

    def test_clear_resets(self):
        self.p._pick_day(datetime.date(2026, 9, 1))
        self.p._clear_custom()
        self.assertIsNone(self.p._sel_start)

    def test_month_stepping_wraps_the_year(self):
        self.p._cal_month = datetime.date(2026, 1, 1)
        self.p._step_month(-1)
        self.assertEqual(self.p._cal_month, datetime.date(2025, 12, 1))
        self.p._step_month(1)
        self.assertEqual(self.p._cal_month, datetime.date(2026, 1, 1))

    def test_period_click_reports_the_label(self):
        self.p.open()
        self.p._choose_period("This week")
        self.assertEqual(self.periods, ["This week"])
        self.assertEqual(self.var.get(), "This week")
        self.assertIsNone(self.p._menu)

    def test_set_custom_seeds_the_calendar_and_opens_on_that_tab(self):
        a = datetime.date(2026, 3, 4)
        self.p.set_custom(a, datetime.date(2026, 3, 20))
        self.assertEqual(self.p._cal_month, datetime.date(2026, 3, 1))
        self.assertEqual(self.p._tab, "custom")

    def test_control_widens_for_a_span_label(self):
        narrow = self.p._natural_width()
        self.var.set("30 Dec 25 to 2 Jan 26")
        self.assertGreater(self.p._natural_width(), narrow)


class InWindowTests(unittest.TestCase):
    """Reported with screenshots (2026-09-25): the floating panel stayed open
    over the Hotkey tab and hung past the bottom of the app over whatever sat
    behind it. It now opens IN the section it belongs to."""

    def setUp(self):
        self.root, self.host, self.var, self.p = _picker(self)

    def test_it_is_never_a_toplevel(self):
        import inspect
        src = inspect.getsource(RangePicker)
        self.assertNotIn("Toplevel(", src)
        self.assertNotIn(".overrideredirect(", src)
        self.assertNotIn('"-topmost"', src)
        self.p.open()
        self.assertIs(self.p._menu_cv, self.host.panel)
        self.assertIs(self.host.panel.winfo_toplevel(), self.root)

    def test_open_swaps_the_section_for_the_panel_and_back(self):
        self.p.open()
        self.assertTrue(self.host.panel.winfo_ismapped()
                        or self.host.panel.winfo_manager() == "pack")
        self.assertEqual(self.host.section.winfo_manager(), "")
        self.p.close()
        self.assertEqual(self.host.panel.winfo_manager(), "")
        self.assertEqual(self.host.section.winfo_manager(), "pack")

    def test_the_panel_is_never_destroyed_by_close(self):
        self.p.open()
        self.p.close()
        self.assertTrue(self.host.panel.winfo_exists())
        self.p.open()                               # and opens again
        self.assertIsNotNone(self.p._menu)

    def _all_inside(self):
        w, h = self.p._menu_w, self.p._menu_h
        self.assertGreater(w, 100)
        self.assertEqual(h, _Host.H)
        for x0, y0, x1, y1, _fn, _hv in self.p._hits:
            self.assertGreaterEqual(x0, 0)
            self.assertGreaterEqual(y0, 0)
            self.assertLessEqual(x1, w)
            self.assertLessEqual(y1, h)

    def test_both_tabs_fit_the_section(self):
        self.p.open()
        for tab in ("periods", "custom"):
            self.p._set_tab(tab)
            self._all_inside()
        cv = self.p._menu_cv
        for item in cv.find_all():
            x0, y0, x1, y1 = cv.bbox(item)
            self.assertGreaterEqual(y0, -1)
            self.assertLessEqual(y1, _Host.H + 1)

    def test_every_period_is_offered(self):
        self.p.open()
        cv = self.p._menu_cv
        shown = {cv.itemcget(i, "text") for i in cv.find_all()
                 if cv.type(i) == "text"}
        self.assertTrue(set(_LABELS) <= shown)

    def test_calendar_days_do_not_overlap(self):
        self.p._tab = "custom"
        self.p._cal_month = datetime.date(2026, 3, 1)   # a six-week month
        self.p.open()
        days = [h for h in self.p._hits if h[3] - h[1] < 30
                and h[2] - h[0] <= 28 and h[1] > self.p._TAB_H + 40]
        self.assertEqual(len(days), 31)
        for a in days:
            for b in days:
                if a is b:
                    continue
                self.assertFalse(a[0] < b[2] and b[0] < a[2]
                                 and a[1] < b[3] and b[1] < a[3],
                                 "two day cells overlap")

    def test_a_click_in_a_date_field_keeps_it_open(self):
        self.p._tab = "custom"
        self.p.open()
        ent = self.p._entries["start"]
        self.p._on_toplevel_click(type("E", (), {"widget": ent})())
        self.assertIsNotNone(self.p._menu)

    def test_a_click_elsewhere_closes_it(self):
        self.p.open()
        self.p._on_toplevel_click(type("E", (), {"widget": self.root})())
        self.assertIsNone(self.p._menu)

    def test_the_close_control_closes_it(self):
        self.p.open()
        w = self.p._menu_w
        self.p._on_panel_click(type("E", (), {"x": w - 20,
                                              "y": self.p._TAB_H // 2})())
        self.assertIsNone(self.p._menu)

    def test_close_all_closes_it(self):
        # What AppWindow._switch_dash_tab calls on every page change.
        self.p.open()
        Dropdown.close_all()
        self.assertIsNone(self.p._menu)
        self.assertEqual(self.host.section.winfo_manager(), "pack")


class CloseIsOneFrameTests(unittest.TestCase):
    """The button used to lose its open outline one frame after the cards
    came back: it was repainted after the covered change (2026-12-31)."""

    def test_the_button_is_painted_only_inside_the_hosts_change(self):
        _root, host, _var, p = _picker(self)
        p.open()
        inside, seen = [], []
        real = p._on_toggle

        def toggle(show, paint):
            inside.append(1)
            real(show, paint)
            inside.pop()
        p._on_toggle = toggle
        p._paint = lambda: seen.append((bool(inside), p._menu))
        p.close()
        self.assertEqual([(True, None)], seen)

    def test_the_window_paints_the_button_before_the_cover_drops(self):
        from app_window import AppWindow
        win = AppWindow.__new__(AppWindow)
        inside, painted = [], []

        class _W:
            def __getattr__(self, _n):
                return lambda *a, **k: None
        win._impact_range_panel = _W()
        win._impact_title = None
        win._impact_today_card = win._impact_row = _W()
        win._gap = lambda _k: 0

        def covered(fn):
            inside.append(1)
            fn()
            inside.pop()
        win._covered_change = covered
        win._toggle_range_panel(False, lambda: painted.append(bool(inside)))
        self.assertEqual([True], painted)


class TabSwitchTests(unittest.TestCase):
    def test_switching_page_closes_every_open_list(self):
        import inspect
        from app_window import AppWindow
        src = inspect.getsource(AppWindow._switch_dash_tab)
        self.assertIn("Dropdown.close_all()", src)

    def test_the_host_swaps_the_same_slot_as_the_breakdowns(self):
        import inspect
        from app_window import AppWindow
        src = inspect.getsource(AppWindow._toggle_range_panel)
        self.assertIn("_impact_stack.winfo_height()", src)
        self.assertIn("_impact_today_card.pack_forget()", src)
        self.assertIn("_impact_row.pack_forget()", src)
        self.assertIn("_atomic_ui", src)
        self.assertNotIn("_resize", src)

    def test_the_panel_borrows_the_heading_line_and_gives_it_back(self):
        # Ten two-line periods in the cards' height alone sat line on line
        # (Ryan, 2026-10-28). The heading's height goes to the panel, so it
        # still ends where the cards did and nothing below moves.
        import inspect
        from app_window import AppWindow
        src = inspect.getsource(AppWindow._toggle_range_panel)
        self.assertIn("title.pack_forget()", src)
        self.assertIn("height=block_h + extra", src)
        self.assertIn("before=self._impact_stack", src)
        build = inspect.getsource(AppWindow._build_impact_section)
        self.assertIn("self._impact_title = title", build)


class NamedWindowTests(unittest.TestCase):
    """Every named window comes from config.named_range_bounds, so the cards
    and the words count agree."""

    TODAY = datetime.date(2026, 9, 25)

    def b(self, key):
        return config_mod.named_range_bounds(key, self.TODAY)

    def test_bounds(self):
        d = datetime.date
        self.assertEqual(self.b("today"), (d(2026, 9, 25), d(2026, 9, 25)))
        self.assertEqual(self.b("yesterday"), (d(2026, 9, 24), d(2026, 9, 24)))
        self.assertEqual(self.b("week"), (d(2026, 9, 21), d(2026, 9, 25)))
        self.assertEqual(self.b("lastweek"), (d(2026, 9, 14), d(2026, 9, 20)))
        self.assertEqual(self.b("month"), (d(2026, 9, 1), d(2026, 9, 25)))
        self.assertEqual(self.b("lastmonth"), (d(2026, 8, 1), d(2026, 8, 31)))
        self.assertEqual(self.b("3m"), (d(2026, 6, 26), d(2026, 9, 25)))
        self.assertEqual(self.b("6m"), (d(2026, 3, 26), d(2026, 9, 25)))
        self.assertEqual(self.b("12m"), (d(2025, 9, 26), d(2026, 9, 25)))
        self.assertEqual(self.b("year"), (d(2026, 1, 1), d(2026, 9, 25)))
        self.assertIsNone(self.b("all"))

    def test_month_end_clamps(self):
        got = config_mod.named_range_bounds("6m", datetime.date(2026, 8, 31))
        self.assertEqual(got[0], datetime.date(2026, 3, 1))   # 28 Feb + 1

    def test_last_month_in_january_is_last_december(self):
        d = datetime.date
        self.assertEqual(config_mod.named_range_bounds("lastmonth", d(2027, 1, 9)),
                         (d(2026, 12, 1), d(2026, 12, 31)))

    def test_last_week_on_a_monday_is_the_whole_week_before(self):
        d = datetime.date
        self.assertEqual(config_mod.named_range_bounds("lastweek", d(2026, 10, 26)),
                         (d(2026, 10, 19), d(2026, 10, 25)))

    def test_tile_dates(self):
        # The line under each period tile says exactly which days it covers.
        d = datetime.date
        self.assertEqual(_period_span_label(d(2026, 10, 27), d(2026, 10, 27)),
                         "Tue 27 Oct")
        self.assertEqual(_period_span_label(d(2026, 10, 19), d(2026, 10, 25)),
                         "19 to 25 Oct")
        self.assertEqual(_period_span_label(d(2026, 7, 28), d(2026, 10, 27)),
                         "28 Jul to 27 Oct")
        self.assertEqual(_period_span_label(d(2025, 10, 28), d(2026, 10, 27)),
                         "28 Oct 25 to 27 Oct 26")

    def test_every_key_is_a_valid_saved_value(self):
        for k in config_mod.IMPACT_RANGES:
            self.assertTrue(config_mod._valid_impact_range(k), k)

    def test_words_buckets_match_the_bounds(self):
        days = {"2026-09-25": {"w": 1}, "2026-09-24": {"w": 10},
                "2026-05-01": {"w": 100}, "2025-12-01": {"w": 1000},
                "2025-01-01": {"w": 10000}}
        t = stats_mod._words_by_range(days, 5, self.TODAY)
        self.assertEqual(t["today"], 1)
        self.assertEqual(t["yesterday"], 10)
        self.assertEqual(t["3m"], 11)
        self.assertEqual(t["lastmonth"], 0)
        self.assertEqual(t["6m"], 111)
        self.assertEqual(t["12m"], 1111)
        self.assertEqual(t["all"], 11116)


class StatsWindowTests(unittest.TestCase):
    """A custom span is a bounded window: it scopes the aggregates and, like
    the named windows, excludes the collapsed carry total."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = stats_mod._stats_path
        stats_mod._stats_path = lambda: os.path.join(self.tmp.name, "stats.json")
        self.addCleanup(lambda: setattr(stats_mod, "_stats_path", self._old))
        self.store = stats_mod.StatsStore()
        blob = self.store._user_blob()
        blob["carry_words"] = 5000
        for iso, words in (("2026-09-01", 100), ("2026-09-05", 200),
                           ("2026-09-20", 400)):
            blob["days"][iso] = {"w": words, "s": 60.0, "v": 40.0, "vw": words}
        self.store._save_locked()

    def test_span_scopes_the_words(self):
        snap = self.store.snapshot("custom:2026-09-01:2026-09-05")
        self.assertEqual(snap["total_words"], 300)
        self.assertEqual(snap["active_in_range"], 2)

    def test_span_excludes_the_carry_total(self):
        snap = self.store.snapshot("custom:2026-09-01:2026-09-30")
        self.assertEqual(snap["total_words"], 700)      # no 5000 carry

    def test_all_still_includes_the_carry_total(self):
        self.assertEqual(self.store.snapshot("all")["total_words"], 5700)

    def test_footer_count_is_keyed_by_the_range(self):
        key = "custom:2026-09-01:2026-09-05"
        snap = self.store.snapshot(key)
        self.assertEqual(snap["words"][key], 300)
        # The five named totals are still there for the named windows.
        self.assertIn("all", snap["words"])

    def test_a_span_with_no_days_is_empty_not_lifetime(self):
        snap = self.store.snapshot("custom:2020-01-01:2020-01-31")
        self.assertEqual(snap["total_words"], 0)
        self.assertEqual(snap["active_in_range"], 0)


if __name__ == "__main__":
    unittest.main()
