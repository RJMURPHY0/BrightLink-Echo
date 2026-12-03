"""tools/wer_bench.py truth-mode pieces: normaliser, scoring, bootstrap,
variant and override parsing, dataset loaders. No audio, no model, and never
the real history.json."""

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import wer_bench as wb  # noqa: E402


class NormaliseTests(unittest.TestCase):
    def test_case_and_punctuation(self):
        self.assertEqual(wb.normalise("Hello, World!  It works."),
                         ["hello", "world", "it", "works"])

    def test_contractions_expand_on_both_sides(self):
        self.assertEqual(wb.normalise("I don't know"), wb.normalise("I do not know"))
        self.assertEqual(wb.normalise("It\u2019s fine"), ["it", "is", "fine"])
        self.assertEqual(wb.normalise("won't"), ["will", "not"])

    def test_digits_spelt_out(self):
        self.assertEqual(wb.normalise("I have 21 cats"),
                         wb.normalise("I have twenty one cats"))
        self.assertEqual(wb.normalise("1,200"), wb.normalise("one thousand two hundred"))
        self.assertEqual(wb.normalise("3.5"), ["three", "point", "five"])
        self.assertEqual(wb.normalise("50%"), ["fifty", "percent"])

    def test_fillers_dropped(self):
        self.assertEqual(wb.normalise("Um, so uh yes mm"), ["so", "yes"])

    def test_hyphen_splits(self):
        self.assertEqual(wb.normalise("well-known"), ["well", "known"])

    def test_empty(self):
        self.assertEqual(wb.normalise(""), [])
        self.assertEqual(wb.normalise(None), [])


class ScoreTests(unittest.TestCase):
    def test_counts(self):
        ref = "the cat sat on the mat".split()
        self.assertEqual(wb.align_counts(ref, ref), (0, 0, 0))
        self.assertEqual(wb.align_counts(ref, "the dog sat on the mat".split()), (1, 0, 0))
        self.assertEqual(wb.align_counts(ref, "the cat sat the mat".split()), (0, 1, 0))
        self.assertEqual(wb.align_counts(ref, "the cat sat on the big mat".split()),
                         (0, 0, 1))
        self.assertEqual(wb.align_counts([], ["a", "b"]), (0, 0, 2))
        self.assertEqual(wb.align_counts(["a", "b"], []), (0, 2, 0))

    def test_score_clip(self):
        clip = wb.Clip("c1", "x.wav", "The cat sat.")
        row = wb.score_clip(clip, "the cat sit", 3.0, 1.5, 120.0)
        self.assertEqual((row["ref_words"], row["errors"], row["sub"]), (3, 1, 1))
        self.assertEqual(row["finalize_ms"], 120.0)

    def test_summarise(self):
        clip = wb.Clip("c1", "x.wav", "one two three four")
        rows = [wb.score_clip(clip, "one two three four", 2.0, 1.0, 100.0),
                wb.score_clip(clip, "one two", 2.0, 1.0, 300.0)]
        s = wb.summarise(rows)
        self.assertEqual((s["clips"], s["ref_words"], s["del"]), (2, 8, 2))
        self.assertAlmostEqual(s["wer_pct"], 25.0)
        self.assertAlmostEqual(s["rtf"], 0.5)
        self.assertEqual(s["finalize_ms_median"], 200.0)


class BootstrapTests(unittest.TestCase):
    def test_clear_difference_detected(self):
        n = 60
        r = wb.paired_bootstrap([3] * n, [1] * n, [10] * n)
        self.assertTrue(r["excludes_zero"])
        self.assertGreater(r["lo"], 0)
        self.assertAlmostEqual(r["diff_pts"], 20.0)

    def test_identical_includes_zero(self):
        errs = [0, 2, 1, 3, 0, 1, 2, 0]
        r = wb.paired_bootstrap(errs, list(errs), [10] * len(errs))
        self.assertFalse(r["excludes_zero"])
        self.assertLessEqual(r["lo"], 0)
        self.assertGreaterEqual(r["hi"], 0)

    def test_noise_not_read_as_gain(self):
        a = [1, 0, 2, 0, 1, 0, 2, 0]
        b = [0, 1, 0, 2, 0, 1, 0, 2]
        self.assertFalse(wb.paired_bootstrap(a, b, [10] * 8)["excludes_zero"])

    def test_deterministic(self):
        a, b = [1, 0, 2, 3], [0, 1, 0, 1]
        self.assertEqual(wb.paired_bootstrap(a, b, [10] * 4),
                         wb.paired_bootstrap(a, b, [10] * 4))

    def test_empty(self):
        self.assertFalse(wb.paired_bootstrap([], [], [])["excludes_zero"])


class VariantTests(unittest.TestCase):
    def test_defaults(self):
        v = wb.parse_variant("shipped")
        self.assertEqual((v.version, v.quantization, v.threads, v.path),
                         ("v2", "int8", 4, "stream"))

    def test_keys(self):
        v = wb.parse_variant("x:version=v3,quantization=none,threads=2,"
                             "path=batch,model_dir=C:\\m")
        self.assertEqual((v.version, v.quantization, v.threads, v.path, v.model_dir),
                         ("v3", "none", 2, "batch", "C:\\m"))

    def test_set_literals_with_commas(self):
        v = wb.parse_variant("p:set.a.b.C=[1, 2],set.a.b.D=0.5")
        self.assertEqual(v.overrides, {"a.b.C": [1, 2], "a.b.D": 0.5})

    def test_bad_input(self):
        for bad in ("x:version=v9", "x:nope=1", "x:threads", "x:path=fast"):
            with self.assertRaises(ValueError):
                wb.parse_variant(bad)


class OverrideTests(unittest.TestCase):
    def setUp(self):
        mod = types.ModuleType("fake_bench_mod")

        class Thing:
            PAD = 0.4

        class Child(Thing):  # PAD lives on the parent only
            pass

        mod.Thing, mod.Child, mod.LEVEL = Thing, Child, 3
        sys.modules["fake_bench_mod"] = mod
        self.mod = mod

    def tearDown(self):
        sys.modules.pop("fake_bench_mod", None)

    def test_apply_and_restore(self):
        with wb.applied_overrides({"fake_bench_mod.Thing.PAD": 0.9,
                                   "fake_bench_mod.LEVEL": 7}):
            self.assertEqual(self.mod.Thing.PAD, 0.9)
            self.assertEqual(self.mod.LEVEL, 7)
        self.assertEqual(self.mod.Thing.PAD, 0.4)
        self.assertEqual(self.mod.LEVEL, 3)

    def test_inherited_attribute_not_left_behind(self):
        with wb.applied_overrides({"fake_bench_mod.Child.PAD": 1.0}):
            self.assertEqual(self.mod.Child.PAD, 1.0)
        self.assertNotIn("PAD", self.mod.Child.__dict__)
        self.assertEqual(self.mod.Child.PAD, 0.4)

    def test_restored_after_error(self):
        with self.assertRaises(RuntimeError):
            with wb.applied_overrides({"fake_bench_mod.LEVEL": 9}):
                raise RuntimeError("boom")
        self.assertEqual(self.mod.LEVEL, 3)

    def test_unknown_attribute_refused_and_nothing_changed(self):
        with self.assertRaises(ValueError):
            with wb.applied_overrides({"fake_bench_mod.LEVEL": 9,
                                       "fake_bench_mod.Thing.NOPE": 1}):
                pass
        self.assertEqual(self.mod.LEVEL, 3)


class LoaderTests(unittest.TestCase):
    def _touch(self, *parts):
        p = os.path.join(*parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(b"x")
        return p

    def test_librispeech(self):
        with tempfile.TemporaryDirectory() as d:
            self._touch(d, "84", "121123", "84-121123-0000.flac")
            self._touch(d, "84", "121123", "84-121123-0001.flac")
            with open(os.path.join(d, "84", "121123", "84-121123.trans.txt"),
                      "w", encoding="utf-8") as fh:
                fh.write("84-121123-0000 GO DO YOU HEAR\n"
                         "84-121123-0001 BUT IN LESS THAN\n"
                         "84-121123-0002 NO AUDIO FOR THIS\n")
            clips = wb.load_folder(d)
            self.assertEqual([c.clip_id for c in clips],
                             ["84-121123-0000", "84-121123-0001"])
            self.assertEqual(clips[0].reference, "GO DO YOU HEAR")

    def test_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            self._touch(d, "a", "one.wav")
            self._touch(d, "two.mp3")
            self._touch(d, "three.txt")
            with open(os.path.join(d, "manifest.tsv"), "w", encoding="utf-8") as fh:
                fh.write("a/one.wav\tHello there\n"
                         "two.mp3\tSecond clip\n"
                         "three.txt\tNot audio\n"
                         "missing.wav\tGone\n"
                         "badline\n")
            clips = wb.load_folder(d)
            self.assertEqual([(c.clip_id, c.reference) for c in clips],
                             [("a/one.wav", "Hello there"), ("two.mp3", "Second clip")])

    def test_corrections_uses_only_corrected_rows_with_audio(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "20261130101010123456.wav"), "wb") as fh:
                fh.write(b"x")
            history = [
                {"created_at": "2026-11-30T10:10:10.123456",
                 "transcribed_text": "Fixed text", "heard_text": "fixt text"},
                {"created_at": "2026-11-30T11:00:00.000000",
                 "transcribed_text": "No audio kept", "heard_text": "x"},
                {"created_at": "2026-11-30T12:00:00.000000",
                 "transcribed_text": "Never corrected"},
            ]

            def fake_path(created):
                digits = "".join(ch for ch in created if ch.isdigit())[:20]
                return os.path.join(d, digits + ".wav")

            with mock.patch.object(wb.audio_store, "path_for", side_effect=fake_path):
                clips = wb.load_corrections(history)
            self.assertEqual(len(clips), 1)
            self.assertEqual(clips[0].reference, "Fixed text")
            self.assertEqual(clips[0].clip_id, "20261130101010123456")

    def test_corrections_none(self):
        self.assertEqual(wb.load_corrections([]), [])

    def test_selection_deterministic_and_limited(self):
        clips = [wb.Clip(f"c{i:03d}", "p", "t") for i in range(50)]
        a = wb.select_clips(list(reversed(clips)), 10)
        b = wb.select_clips(clips, 10)
        self.assertEqual([c.clip_id for c in a], [c.clip_id for c in b])
        self.assertEqual(len(a), 10)
        self.assertEqual([c.clip_id for c in a], sorted(c.clip_id for c in a))
        self.assertEqual(len(wb.select_clips(clips, 0)), 50)

    def test_loaders_do_not_decode(self):
        with mock.patch.object(wb, "decode_audio",
                               side_effect=AssertionError("loaders must not decode")):
            with tempfile.TemporaryDirectory() as d:
                self._touch(d, "x.wav")
                with open(os.path.join(d, "manifest.tsv"), "w", encoding="utf-8") as fh:
                    fh.write("x.wav\thi\n")
                self.assertEqual(len(wb.load_folder(d)), 1)


if __name__ == "__main__":
    unittest.main()
