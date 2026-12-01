"""The in-engine name bias (decode_boost.py), on a toy token list.

Pins what it may and may not do:
  * a name piece close behind the engine's own choice wins, however the name
    is split into pieces;
  * a clear decision is never overridden;
  * it never turns "nothing here" (blank) into a word;
  * with no vocabulary, or on a model of another shape, nothing changes;
  * the first piece of a name gets a smaller push than the rest.
"""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import decode_boost
from decode_boost import Booster, install

W = "▁"   # the engine's word-start marker
TOKENS = ["<unk>", W + "un", W + "uni", "i", "der", "ser", "ve", "cef", W + "the",
          W + "smith", W + "jones", W + "s", "erve", W + "u", "n", W + "a", "<blk>"]
VOCAB = dict(enumerate(TOKENS))
BLANK = TOKENS.index("<blk>")
ID = {t.replace(W, "_"): i for i, t in enumerate(TOKENS)}


def _logits(**scores):
    out = np.full(len(TOKENS), -10.0, dtype=np.float32)
    for name, val in scores.items():
        out[ID[name]] = val
    return out


def _pick(booster, tokens, **scores):
    return TOKENS[int(booster.bias(tokens, _logits(**scores)).argmax())].replace(W, "_")


class BoosterTests(unittest.TestCase):
    def setUp(self):
        self.b = Booster(VOCAB, BLANK, ["Uniserve", "Smith Jones"], bonus=1.5,
                         start_scale=0.5)

    def test_a_close_name_piece_wins(self):
        # "_uni" already written; "cef" (UNICEF) just ahead of "ser".
        self.assertEqual(_pick(self.b, [ID["_uni"]], cef=2.0, ser=1.0), "ser")
        self.assertEqual(_pick(self.b, [ID["_uni"], ID["ser"]], der=2.0, ve=1.0), "ve")

    def test_a_clear_decision_is_never_overridden(self):
        self.assertEqual(_pick(self.b, [ID["_uni"]], cef=5.0, ser=1.0), "cef")
        # "under": after "_un", "der" is far ahead of the name's "i".
        self.assertEqual(_pick(self.b, [ID["_un"]], der=6.0, i=1.0), "der")

    def test_any_split_of_the_name_counts(self):
        for written in ([ID["_un"], ID["i"]], [ID["_u"], ID["n"], ID["i"]],
                        [ID["_uni"]]):
            self.assertEqual(_pick(self.b, written, cef=2.0, ser=1.0), "ser", written)
        # "_uni" + "_s"... is a new word, not the name; "_uni" + "s"-less
        # "erve" after a bare "s" piece would be, but this toy list has none.
        self.assertEqual(_pick(self.b, [ID["_uni"], ID["_s"]], der=2.0, erve=1.9), "der")

    def test_it_never_turns_silence_into_a_word(self):
        logits = _logits(ser=4.9)
        logits[BLANK] = 5.0
        out = self.b.bias([ID["_uni"]], logits)
        self.assertIs(out, logits)
        self.assertEqual(int(out.argmax()), BLANK)

    def test_starting_a_name_gets_the_smaller_push(self):
        # 0.75 at the start: "_the" ahead by 1.0 stays, ahead by 0.5 loses.
        self.assertEqual(_pick(self.b, [], _the=2.0, _uni=1.0), "_the")
        self.assertEqual(_pick(self.b, [], _the=2.0, _uni=1.5), "_uni")
        # Mid-name the full 1.5 applies.
        self.assertEqual(_pick(self.b, [ID["_uni"]], cef=2.0, ser=0.6), "ser")

    def test_a_name_only_starts_at_a_word_start(self):
        # "ser" in the middle of some other word is not the name's "ser".
        self.assertEqual(_pick(self.b, [ID["_the"]], der=2.0, ser=1.9), "der")

    def test_two_word_names_carry_across_the_space(self):
        self.assertEqual(_pick(self.b, [ID["_smith"]], _a=2.0, _jones=1.0), "_jones")
        self.assertEqual(_pick(self.b, [ID["_the"]], _a=2.0, _jones=1.9), "_a",
                         "the second word alone is not the name")

    def test_a_finished_name_is_not_extended(self):
        done = [ID["_uni"], ID["ser"], ID["ve"]]
        self.assertEqual(_pick(self.b, done, _the=2.0, ser=1.9), "_the")

    def test_one_or_two_letters_of_a_name_are_never_pushed(self):
        # Review 2026-12-01: "a" is the start of "Anser", and pushing there
        # glues the article to the next word ("a car" -> "acar").
        b = Booster(VOCAB, BLANK, ["Anser"], bonus=1.5, start_scale=0.5)
        self.assertEqual(_pick(b, [], _the=2.0, _a=1.9), "_the")
        self.assertEqual(_pick(b, [ID["_a"]], _the=2.0, n=1.9), "_the")
        # Three letters in ("an" + "ser"): the smaller starting push applies.
        self.assertEqual(_pick(b, [ID["_a"], ID["n"]], der=2.0, ser=1.5), "ser")
        self.assertEqual(_pick(b, [ID["_a"], ID["n"]], der=2.0, ser=1.0), "der")

    def test_a_pushed_name_piece_never_looks_certain(self):
        # The word must stay "unsure" (under 0.80) so later passes may still
        # correct a wrong push: its confidence is what the engine gave it.
        logits = _logits(cef=2.0, ser=1.0)
        out = self.b.bias([ID["_uni"]], logits)
        self.assertEqual(TOKENS[int(out.argmax())], "ser")
        p = np.exp(out - out.max())
        p /= p.sum()
        self.assertLess(float(p[ID["ser"]]), 0.8)
        self.assertEqual(float(out[ID["ser"]]), float(logits[ID["ser"]]))
        self.assertEqual(self.b.swaps, 1)

    def test_no_vocabulary_changes_nothing(self):
        empty = Booster(VOCAB, BLANK, [])
        self.assertFalse(empty)
        logits = _logits(cef=2.0, ser=1.9)
        self.assertIs(empty.bias([ID["_uni"]], logits), logits)

    def test_very_short_terms_are_left_out(self):
        self.assertEqual(Booster(VOCAB, BLANK, ["AI", "a", "Uniserve"]).phrases,
                         ["uniserve"])

    def test_the_input_scores_are_never_changed_in_place(self):
        logits = _logits(cef=2.0, ser=1.0)
        before = logits.copy()
        self.b.bias([ID["_uni"]], logits)
        np.testing.assert_array_equal(logits, before)


class _FakeAsr:
    def __init__(self):
        self._vocab = {i: t.replace(W, " ") for i, t in VOCAB.items()}
        self._blank_idx = BLANK
        self.calls = 0

    def _decode(self, prev_tokens, prev_state, encoder_out):
        self.calls += 1
        return _logits(cef=2.0, ser=1.0), 1, ("state",)


class InstallTests(unittest.TestCase):
    def test_wraps_the_step_and_keeps_its_other_results(self):
        asr = _FakeAsr()
        box = {"b": None}
        self.assertTrue(install(asr, lambda: box["b"]))
        logits, step, state = asr._decode([ID["_uni"]], None, None)
        self.assertEqual((TOKENS[int(logits.argmax())], step, state), ("cef", 1, ("state",)))
        box["b"] = Booster(asr._vocab, BLANK, ["Uniserve"])
        logits, step, state = asr._decode([ID["_uni"]], None, None)
        self.assertEqual((TOKENS[int(logits.argmax())], step, state), ("ser", 1, ("state",)))

    def test_the_engine_vocabulary_form_is_understood(self):
        # onnx-asr hands the vocabulary with the marker already a space.
        b = Booster({i: t.replace(W, " ") for i, t in VOCAB.items()}, BLANK, ["Uniserve"])
        self.assertEqual(_pick(b, [ID["_uni"]], cef=2.0, ser=1.0), "ser")

    def test_a_failing_matcher_never_costs_the_dictation(self):
        asr = _FakeAsr()

        class Broken:
            def __bool__(self):
                return True

            def bias(self, tokens, logits):
                raise ValueError("boom")
        install(asr, lambda: Broken())
        logits, step, state = asr._decode([ID["_uni"]], None, None)
        self.assertEqual((TOKENS[int(logits.argmax())], step, state), ("cef", 1, ("state",)))

    def test_an_unexpected_step_result_is_passed_through(self):
        asr = _FakeAsr()
        asr._decode = lambda *a, **k: ("something else",)
        install(asr, lambda: Booster(asr._vocab, BLANK, ["Uniserve"]))
        self.assertEqual(asr._decode([1], None, None, extra=True), ("something else",))

    def test_the_engine_only_hooks_the_model_when_there_are_terms(self):
        # With the feature off (no terms) the model's decode step is never
        # wrapped: the release that carries this code decodes as before.
        import types
        from asr_engine import ParakeetTranscriber
        eng = ParakeetTranscriber()
        asr = _FakeAsr()
        eng._model = types.SimpleNamespace(asr=asr)
        original = asr._decode
        eng.set_boost_terms(())
        eng.set_boost_terms(["", "  "])
        self.assertEqual(asr._decode, original)
        self.assertIsNone(eng._name_booster())
        eng.set_boost_terms(["Uniserve"])
        self.assertNotEqual(asr._decode, original)
        logits, _, _ = asr._decode([ID["_uni"]], None, None)
        self.assertEqual(TOKENS[int(logits.argmax())], "ser")
        eng.set_boost_terms(())                 # switched off again
        logits, _, _ = asr._decode([ID["_uni"]], None, None)
        self.assertEqual(TOKENS[int(logits.argmax())], "cef")

    def test_another_model_shape_is_left_alone(self):
        class Other:
            pass
        self.assertFalse(install(Other(), lambda: None))
        self.assertFalse(hasattr(Other, "_decode"))


if __name__ == "__main__":
    unittest.main()
