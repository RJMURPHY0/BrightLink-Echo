"""tools/wer_bench.py truth-mode pieces: normaliser, scoring, bootstrap,
variant and override parsing, dataset loaders. No audio, no model, and never
the real history.json."""

import os
import sys
import contextlib
import io
import shutil
import uuid
import types
import unittest
from unittest import mock
import numpy as np


@contextlib.contextmanager
def bench_temp_dir():
    # Windows sandboxes can block files under tempfile's private directories.
    path = os.path.join(os.path.dirname(__file__), "bench-" + uuid.uuid4().hex)
    os.mkdir(path)
    try:
        yield path
    finally:
        shutil.rmtree(path)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import wer_bench as wb  # noqa: E402


class NormaliseTests(unittest.TestCase):
    def test_review_fixes_for_numbers(self):
        self.assertEqual(wb.normalise("add one and two"), ["add", "one", "and", "two"])
        self.assertEqual(wb.normalise("one hundred and five"),
                         wb.normalise("one hundred five"))
        self.assertEqual(wb.normalise("\u00a32.5"), ["two", "pounds", "fifty"])
        self.assertEqual(wb.normalise("\u00a32.05"), ["two", "pounds", "five"])

    def test_confidence_survives_a_spelt_number(self):
        hyp = wb.normalise("one hundred and five cats")
        stats = wb.confidence_stats(hyp, hyp, [("one", .9), ("hundred", .9),
                                               ("and", .5), ("five", .9),
                                               ("cats", .7)])
        self.assertIsNotNone(stats)
        self.assertEqual(stats["words"], 4)

    def test_disagreements_follow_the_language(self):
        a = {"c": {"hyp": "\u6771\u4eac", "ref": "x"}}
        b = {"c": {"hyp": "\u4eac\u90fd", "ref": "x"}}
        self.assertEqual(len(wb.top_disagreements(a, b, lang="ja")), 1)

    def test_real_words_in_round_brackets_are_kept(self):
        self.assertEqual(wb.normalise("paid (that is the plan) today (laughs)"),
                         ["paid", "that", "is", "the", "plan", "today"])
        self.assertEqual(wb.normalise("bonjour <rire> [bruit] (le plan)", "fr"),
                         ["bonjour", "le", "plan"])
        self.assertEqual(wb.normalise("my favourite neighbourhood"),
                         wb.normalise("my favorite neighborhood"))

    def test_tags_and_british_spellings(self):
        self.assertEqual(wb.normalise("<laugh> [noise] (inaudible) <overlap> hello"),
                         ["hello"])
        for uk, us in (("colour", "color"), ("favour", "favor"),
                       ("behaviour", "behavior"), ("labour", "labor"),
                       ("neighbour", "neighbor"), ("realise", "realize"),
                       ("organise", "organize"), ("recognise", "recognize"),
                       ("apologise", "apologize"),
                       ("organisation", "organization"),
                       ("analyse", "analyze"), ("centre", "center"),
                       ("metre", "meter"), ("theatre", "theater"),
                       ("litre", "liter"), ("travelling", "traveling"),
                       ("cancelled", "canceled"), ("modelling", "modeling"),
                       ("labelled", "labeled"), ("programme", "program"),
                       ("cheque", "check"), ("grey", "gray"),
                       ("defence", "defense"), ("licence", "license"),
                       ("practise", "practice"), ("judgement", "judgment"),
                       ("aluminium", "aluminum"), ("mum", "mom")):
            with self.subTest(uk=uk):
                self.assertEqual(wb.normalise(uk), wb.normalise(us))

    def test_currency_ordinals_times_and_colloquial_words(self):
        for written, spoken in (("£5", "five pounds"),
                                ("$5", "five dollars"),
                                ("£2.50", "two pounds fifty"),
                                ("1st", "first"), ("2nd", "second"),
                                ("3rd", "third"), ("21st", "twenty first"),
                                ("9:30", "nine thirty"),
                                ("ok", "okay"), ("gonna", "going to"),
                                ("wanna", "want to"),
                                ("one hundred and five", "one hundred five")):
            with self.subTest(written=written):
                self.assertEqual(wb.normalise(written), wb.normalise(spoken))
        self.assertEqual(wb.normalise("cause"), ["cause"])

    def test_non_english_keeps_unicode_and_skips_english_rules(self):
        self.assertEqual(wb.normalise("Été, 東京! café", "fr"),
                         ["été", "東京", "café"])
        self.assertEqual(wb.normalise("I'm 21, um colour", "fr"),
                         ["i", "m", "21", "um", "colour"])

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
    def test_group_and_confidence_report(self):
        clip = wb.Clip("one", "unused", "the cat", "s1", "Welsh")
        row = wb.score_clip(clip, "the dog", 1, .1, None,
                            confidences=[("the", .95), ("dog", .7)])
        result = {"v": {"config": {"speed": 1.2, "gain_db": -20,
                                   "noise_rms": .002},
                        "datasets": {"set": {"summary": wb.summarise([row]),
                                              "per_clip": [row]}},
                        "peak_memory_mb_after_variant": 1}}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            wb.print_table(result, {}, True)
        shown = output.getvalue()
        self.assertIn("Welsh", shown)
        self.assertIn("stress test", shown)
        self.assertIn("natural fast speech", shown)
        self.assertIn("under 0.80", shown)
        self.assertIn("substituted or inserted mean 0.700", shown)

    def test_confidence_for_substitution_and_insertion(self):
        stats = wb.confidence_stats("the cat".split(), "the dog now".split(),
                                    [("the", .95), ("dog", .7), ("now", .6)])
        self.assertEqual(stats["under_080"], 2)
        self.assertEqual(stats["wrong_count"], 2)
        self.assertAlmostEqual(stats["wrong_sum"] / 2, .65)
        self.assertIsNone(wb.confidence_stats(["a"], ["a"], []))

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
    def test_one_speaker_is_too_few_to_judge(self):
        one = wb.paired_bootstrap([5, 4], [1, 0], [50, 50], speakers=["a", "a"])
        self.assertTrue(one["too_few"])
        many = wb.paired_bootstrap([1] * 8, [0] * 8, [10] * 8)
        self.assertFalse(many["too_few"])

    def test_resamples_whole_speakers(self):
        grouped = wb.paired_bootstrap([1, 1, 0, 0], [0, 0, 1, 1],
                                      [10] * 4, speakers=["a", "a", "b", "b"])
        self.assertEqual(grouped["clips"], 2)
        self.assertFalse(grouped["excludes_zero"])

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
    def test_stress_keys_and_rejections(self):
        v = wb.parse_variant("stress:speed=1.2,gain_db=-20,noise_rms=0.002")
        self.assertEqual((v.speed, v.gain_db, v.noise_rms), (1.2, -20, .002))
        for spec in ("speed=nan", "speed=0", "speed=3", "gain_db=inf",
                     "noise_rms=-1", "noise_rms=2", "noise_rms=no"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                wb.parse_variant("bad:" + spec)

    def test_audio_stress_is_deterministic_and_path_independent(self):
        with bench_temp_dir() as d:
            import wave
            path = os.path.join(d, "a.wav")
            samples = (np.sin(np.arange(16000) * .1) * 12000).astype("<i2")
            with wave.open(path, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(samples.tobytes())
            clip = wb.Clip("a", path, "a")
            a = wb.prepare_audio(clip, wb.parse_variant("a:speed=1.2,gain_db=-20,noise_rms=0.002,path=batch"))
            b = wb.prepare_audio(clip, wb.parse_variant("b:speed=1.2,gain_db=-20,noise_rms=0.002,path=stream"))
            np.testing.assert_array_equal(a[0], b[0])
            self.assertEqual(a[1], 16000)
            self.assertLess(len(a[0]), 16000)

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
    def test_manifest_header_bom_and_join_by_speaker(self):
        with bench_temp_dir() as d:
            for name in ("a.wav", "b.wav", "c.wav"):
                self._touch(d, name)
            with open(os.path.join(d, "manifest.tsv"), "w", encoding="utf-8-sig") as fh:
                fh.write("#cols:path\ttext\tspeaker\tgroup\textra\n"
                         "a.wav\tfirst\ts1\tWelsh\tx\n"
                         "b.wav\tsecond\ts2\tWelsh\tx\n"
                         "c.wav\tthird\ts1\tWelsh\tx\n")
            clips = wb.load_folder(d)
            self.assertEqual([(c.speaker, c.group) for c in clips],
                             [("s1", "Welsh"), ("s2", "Welsh"), ("s1", "Welsh")])
            with mock.patch.object(wb, "decode_audio", return_value=(np.zeros(16000), 16000)):
                joined = wb.join_clips(clips, 2)
            self.assertEqual(joined[0].reference, "first third")
            self.assertEqual(len(joined[0].parts), 2)
            self.assertEqual(joined[1].speaker, "s2")
            def fake_decode(path):
                level = {"a.wav": .1, "b.wav": .2, "c.wav": .3}[os.path.basename(path)]
                return np.full(16000, level, dtype=np.float32), 16000
            with mock.patch.object(wb, "decode_audio", side_effect=fake_decode):
                audio, rate = wb.prepare_audio(joined[0], wb.parse_variant("plain"))
            self.assertEqual(rate, 16000)
            self.assertEqual(len(audio), 32000)
            self.assertAlmostEqual(float(audio[15999]), .1, places=5)
            self.assertAlmostEqual(float(audio[16000]), .3, places=5)

    def _touch(self, *parts):
        p = os.path.join(*parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(b"x")
        return p

    def test_librispeech(self):
        with bench_temp_dir() as d:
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
            self.assertEqual(clips[0].speaker, "84")

    def test_manifest(self):
        with bench_temp_dir() as d:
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
        with bench_temp_dir() as d:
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
            with bench_temp_dir() as d:
                self._touch(d, "x.wav")
                with open(os.path.join(d, "manifest.tsv"), "w", encoding="utf-8") as fh:
                    fh.write("x.wav\thi\n")
                self.assertEqual(len(wb.load_folder(d)), 1)


if __name__ == "__main__":
    unittest.main()
