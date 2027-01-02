"""Chunk context keeps only words belonging to each committed piece."""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asr_engine
from asr_engine import ParakeetTranscriber
from stream_session import StreamingSession, join_head

RATE = asr_engine._MODEL_SAMPLE_RATE


class _TimedModel:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def recognize(self, audio):
        self.calls.append(audio)
        if self.error:
            raise self.error
        return self.result


def _result(tokens, times, text=None, logprobs=None):
    return SimpleNamespace(
        tokens=tokens, timestamps=times,
        text=ParakeetTranscriber._tokens_text(tokens) if text is None else text,
        logprobs=logprobs,
    )


class _FakeVad:
    def __init__(self, regions):
        self.regions = regions

    def install(self, test):
        import faster_whisper.vad as fwvad

        original = fwvad.get_speech_timestamps
        fwvad.get_speech_timestamps = lambda audio, opts=None: [
            {"start": int(a * RATE), "end": int(b * RATE)}
            for a, b in self.regions
        ]
        test.addCleanup(setattr, fwvad, "get_speech_timestamps", original)


class EngineContextTests(unittest.TestCase):
    def setUp(self):
        self.engine = ParakeetTranscriber(vad_gate=False)
        self.audio = np.full(6 * RATE, 0.1, dtype=np.float32)

    def test_tokens_text_and_empty_tokens(self):
        self.assertEqual(self.engine._tokens_text([" he", "llo", " wor", "ld", "."]),
                         "hello world.")
        self.assertEqual(self.engine._tokens_text([]), "")

    def test_piece_keeps_whole_words_by_first_token_time(self):
        tokens = ["hello", " again", "st", " good", "bye", ".", " late"]
        times = [0.4, 0.9, 1.2, 2.999, 3.1, 3.2, 3.5]
        self.engine._ts_model = _TimedModel(_result(tokens, times))
        self.assertEqual(self.engine._recognize_piece(self.audio, None,
                                                       [RATE, 3 * RATE]), "goodbye.")
        self.engine._ts_model = _TimedModel(_result(["hello", " world"], [1.0, 3.0]))
        self.assertEqual(self.engine._recognize_piece(self.audio, None,
                                                       [RATE, 3 * RATE]), "hello")

    def test_piece_rejects_untrustworthy_timing_and_text(self):
        self.engine._ts_failed = True
        self.engine._ts_model = _TimedModel(_result([" word"], [1.0]))
        self.assertIsNone(self.engine._recognize_piece(self.audio, None, [0, RATE]))
        self.assertEqual(self.engine._ts_model.calls, [])
        self.engine._ts_failed = False
        for res in (_result([" word"], []),
                    _result([" word"], [0.5], text="different")):
            self.engine._ts_model = _TimedModel(res)
            self.assertIsNone(self.engine._recognize_piece(self.audio, None,
                                                            [0, RATE]))

    def test_piece_latches_recognition_error(self):
        self.engine._ts_model = _TimedModel(error=RuntimeError("timings unavailable"))
        self.assertIsNone(self.engine._recognize_piece(self.audio, None, [0, RATE]))
        self.assertTrue(self.engine._ts_failed)

    def test_piece_confidence_receives_kept_tokens_only(self):
        tokens = [" before", " word", "end", " after"]
        self.engine._ts_model = _TimedModel(
            _result(tokens, [0.1, 1.1, 2.1, 3.1], logprobs=[-1, -2, -3, -4]))
        conf = []
        with patch("phrase_learning.words_from_tokens",
                   side_effect=lambda kept, probs: list(kept)) as words:
            self.assertEqual(self.engine._recognize_piece(
                self.audio, conf, [RATE, 3 * RATE]), "wordend")
        self.assertEqual(conf, [" word", "end"])
        words.assert_any_call([" word", "end"], [-2, -3])
        # The words either side are scored for the join, never recorded here.
        self.assertEqual(self.engine.last_edges["lead_conf"], [[" before"]])
        self.assertEqual(self.engine.last_edges["trail_conf"], [[" after"]])

    def test_plain_fallback_receives_only_the_piece(self):
        class PlainModel:
            def __init__(self):
                self.calls = []

            def recognize(self, audio):
                self.calls.append(audio)
                return "plain"

        plain = PlainModel()
        self.engine._model = plain
        keep = [RATE, 2 * RATE]
        with patch.object(self.engine, "_recognize_piece", return_value=None):
            self.assertEqual(self.engine._recognize(self.audio, None, keep), "plain")
        self.assertEqual(len(plain.calls), 1)
        np.testing.assert_array_equal(plain.calls[0], self.audio[keep[0]:keep[1]])

    def test_spliced_positions_cover_kept_and_removed_stretches(self):
        chunks = [{"start": 10, "end": 20}, {"start": 40, "end": 50}]
        position = self.engine._spliced_position
        self.assertEqual(position(chunks, 3, 15), 5)
        self.assertEqual(position(chunks, 3, 30), 13)
        self.assertEqual(position(chunks, 3, 45), 18)
        self.assertEqual(position(chunks, 3, 60), 23)

    def test_vad_rejects_speech_only_outside_piece(self):
        self.engine._vad_gate = True
        _FakeVad([(1.0, 2.0), (28.0, 29.0)]).install(self)
        audio = np.arange(30 * RATE, dtype=np.float32)
        self.assertIsNone(self.engine._vad_clip(audio, marks=[10 * RATE, 20 * RATE]))

    def test_vad_rewrites_marks_after_splice(self):
        self.engine._vad_gate = True
        _FakeVad([(1.0, 2.0), (12.2, 12.8), (28.0, 29.0)]).install(self)
        audio = np.arange(30 * RATE, dtype=np.float32)
        marks = [12 * RATE, 13 * RATE]
        out = self.engine._vad_clip(audio, marks=marks)
        self.assertIsNotNone(out)
        self.assertLess(len(out), 0.9 * len(audio))
        self.assertNotEqual(marks, [12 * RATE, 13 * RATE])
        np.testing.assert_array_equal(out[marks[0]:marks[1]],
                                      audio[12 * RATE:13 * RATE])

    def test_vad_none_marks_preserves_original_gate_result(self):
        self.engine._vad_gate = True
        _FakeVad([(1.0, 2.0), (28.0, 29.0)]).install(self)
        audio = np.arange(30 * RATE, dtype=np.float32)
        np.testing.assert_array_equal(self.engine._vad_clip(audio, marks=None),
                                      self.engine._vad_clip(audio))

    def test_transcribe_maps_context_across_resampling_and_ignores_invalid(self):
        self.engine._model = object()
        calls = []

        def capture(audio, conf_out, keep=None):
            calls.append((len(audio), keep))
            return "words"

        with patch.object(self.engine, "_recognize_long", side_effect=capture), \
             patch.object(self.engine, "_post_process", side_effect=lambda text, _: text), \
             patch.object(self.engine, "_resample", side_effect=lambda a, old, new: a[::3]):
            audio = np.full(4 * RATE, 0.1, dtype=np.float32)
            self.engine.transcribe(audio, RATE, finalize_text=False)
            self.engine.transcribe(audio, RATE, context=(RATE, RATE), finalize_text=False)
            self.engine.transcribe(np.repeat(audio, 3), 3 * RATE,
                                   context=(3 * RATE, 3 * RATE), finalize_text=False)
            self.engine.transcribe(audio, RATE, context=(RATE, RATE),
                                   voice_spans=[(0, RATE)], finalize_text=False)
            self.engine.transcribe(audio, RATE, context=(2 * RATE, 2 * RATE),
                                   finalize_text=False)
        self.assertEqual(calls[0][1], None)
        self.assertEqual(calls[1][1], [RATE, 3 * RATE])
        self.assertTrue(all(abs(a - b) <= 1 for a, b in
                            zip(calls[1][1], calls[2][1])))
        self.assertIsNone(calls[3][1])
        self.assertIsNone(calls[4][1])


class _Recorder:
    def __init__(self, seconds):
        self.a = np.full(int(seconds * RATE), 0.1, dtype=np.float32)
        self.a[int(7.2 * RATE):int(7.7 * RATE)] = 0
        self.a[int(15.2 * RATE):int(15.7 * RATE)] = 0
        self.active_sample_rate = RATE
        self.now = 0
        self.dropped_samples = 0
        self.is_recording = True

    def get_audio_range(self, start):
        segment = self.a[start:self.now]
        return segment if len(segment) else None

    def drop_audio_before(self, absolute):
        self.dropped_samples = absolute

    def stop(self):
        self.is_recording = False
        return self.a[self.dropped_samples:]


class _Engine:
    def __init__(self):
        self.calls = []

    def transcribe(self, audio, rate, **kwargs):
        self.calls.append((audio.copy(), rate, kwargs.copy()))
        return "spoken words"


class SessionContextTests(unittest.TestCase):
    def _session(self, seconds=30, auto_paragraphs=False):
        rec, engine = _Recorder(seconds), _Engine()
        return StreamingSession(rec, engine, auto_paragraphs=auto_paragraphs), rec, engine

    @staticmethod
    def _piece_calls(engine):
        return [call for call in engine.calls if "context_words" in call[2]]

    def test_zero_context_omits_keyword_on_commit(self):
        session, rec, engine = self._session()
        with patch.object(StreamingSession, "CONTEXT", 0.0):
            rec.now = 11 * RATE
            session._tick()
        self.assertEqual(len(self._piece_calls(engine)), 1)
        self.assertNotIn("context", self._piece_calls(engine)[0][2])

    def test_two_commits_carry_aligned_real_audio(self):
        session, rec, engine = self._session()
        with patch.object(StreamingSession, "CONTEXT", 1.0):
            rec.now = 11 * RATE
            session._tick()
            first_end = session._committed_sample
            self.assertEqual(first_end % 1280, 0)
            rec.now = 26 * RATE
            session._tick()
            second_end = session._committed_sample
        self.assertEqual(second_end % 1280, 0)
        self.assertGreater(second_end, first_end)
        first, second = self._piece_calls(engine)
        first_audio, _, first_kw = first
        self.assertEqual(first_kw["context"], (0, RATE))
        np.testing.assert_array_equal(first_audio, rec.a[:first_end + RATE])
        second_audio, _, second_kw = second
        lead, trail = second_kw["context"]
        self.assertGreater(lead, 0)
        self.assertLessEqual(lead, RATE)
        self.assertEqual(lead % 1280, 0)
        self.assertEqual(trail, RATE)
        np.testing.assert_array_equal(second_audio[:lead], rec.a[first_end - lead:first_end])
        np.testing.assert_array_equal(second_audio[lead:lead + second_end - first_end],
                                      rec.a[first_end:second_end])

    def test_finalize_tail_never_carries_context(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                session, rec, engine = self._session()
                with patch.object(StreamingSession, "CONTEXT", 1.0):
                    rec.now = 11 * RATE if committed else 2 * RATE
                    if committed:
                        session._tick()
                    before = len(self._piece_calls(engine))
                    session.finalize()
                calls = self._piece_calls(engine)
                self.assertEqual(len(calls), before + 1)
                self.assertNotIn("context", calls[-1][2])

    def test_with_context_identity_and_sample_order(self):
        part = np.array([3, 4], dtype=np.float32)
        audio, kwargs = StreamingSession._with_context(part, None, None)
        self.assertIs(audio, part)
        self.assertEqual(kwargs, {})
        before = np.array([1, 2], dtype=np.float32)
        after = np.array([5], dtype=np.float32)
        audio, kwargs = StreamingSession._with_context(part, before, after)
        np.testing.assert_array_equal(audio, [1, 2, 3, 4, 5])
        self.assertEqual(kwargs, {"context": (2, 1)})

    def test_caption_tick_before_any_commit_still_works(self):
        # A joined line once folded _prev_hyp_words into a comment: every
        # caption tick of a short dictation then raised before the first commit.
        rec, engine, shown = _Recorder(5), _Engine(), []
        session = StreamingSession(rec, engine, on_caption=shown.append,
                                   captions_enabled=True)
        rec.now = 2 * RATE
        session._tick()
        rec.now = 3 * RATE
        session._tick()
        self.assertTrue(engine.calls)
        self.assertEqual(session._committed_sample, 0)

    def test_chunk_with_someone_elses_voice_gets_no_context(self):
        session, _, engine = self._session()
        chunk = np.full(4 * RATE, 0.1, dtype=np.float32)
        side = np.full(RATE, 0.2, dtype=np.float32)
        with patch.object(StreamingSession, "CONTEXT", 1.0):
            session._transcribe_paragraph_parts(
                chunk, RATE, [(0, RATE)], before=side, after=side)
        (audio, _, kwargs), = self._piece_calls(engine)
        self.assertNotIn("context", kwargs)
        self.assertEqual(len(audio), len(chunk))

    def test_paragraph_parts_use_context_only_for_live_chunk(self):
        session, _, engine = self._session(auto_paragraphs=True)
        chunk = np.concatenate((np.full(2 * RATE, 0.1, dtype=np.float32),
                                np.zeros(3 * RATE, dtype=np.float32),
                                np.full(2 * RATE, 0.1, dtype=np.float32)))
        before = np.full(RATE, 0.2, dtype=np.float32)
        after = np.full(RATE, 0.3, dtype=np.float32)
        with patch.object(StreamingSession, "CONTEXT", 1.0):
            session._transcribe_paragraph_parts(chunk, RATE, before=before, after=after)
            live_calls = self._piece_calls(engine)
            self.assertEqual(len(live_calls), 2)
            self.assertTrue(all("context" in kw for _, _, kw in live_calls))
            self.assertGreater(live_calls[1][2]["context"][0], 0)
            engine.calls.clear()
            session._transcribe_paragraph_parts(chunk, RATE)
        tail_calls = self._piece_calls(engine)
        self.assertEqual(len(tail_calls), 2)
        self.assertTrue(all("context" not in kw for _, _, kw in tail_calls))


class JoinHeadTests(unittest.TestCase):
    """join_head settles the words at a cut from what the two passes heard."""

    def test_word_both_passes_kept_is_dropped(self):
        # Measured: "is already used" + "used because it highlights".
        self.assertEqual(
            join_head("the left click is already used", ["because", "it"],
                      "used because it highlights that",
                      lead=["Is", "already"], first=0.08),
            "because it highlights that")

    def test_real_repeat_is_kept(self):
        text = "I think that is fine"
        self.assertEqual(
            join_head("well I think", ["I", "think", "that"], text,
                      lead=["I", "think"], first=0.1), text)

    def test_piece_that_opens_as_the_earlier_pass_heard_is_left_alone(self):
        # Said three times, or a copy? It cannot be told, so nothing is deleted.
        # Codex review, 2 Jan 2027: the stop lost one "Send the report."
        self.assertEqual(
            join_head("Send the report.", ["Send", "the", "report."],
                      "Send the report. Send the report tomorrow."),
            "Send the report. Send the report tomorrow.")
        self.assertEqual(
            join_head("so I think", ["I", "think", "that"],
                      "I think I think that is", lead=[], first=0.05),
            "I think I think that is")

    def test_word_both_passes_left_out_is_put_back(self):
        self.assertEqual(
            join_head("rather than have", ["distinct", "or", "three"],
                      "or three hundred", lead=["mutually", "distinct"], first=0.3),
            "distinct or three hundred")

    def test_piece_at_the_stop_drops_a_word_the_commit_already_wrote(self):
        # Measured: "... a Windows or Linux" + "Linux for Law Water."
        self.assertEqual(
            join_head("use a Windows or Linux", ["for", "that", "matter."],
                      "Linux for Law Water. You have"),
            "for Law Water. You have")

    def test_lone_matching_word_is_not_enough_to_drop_it(self):
        # The earlier pass did not hear what follows: nothing backs the drop.
        args = ("click is already used", ["then"], "used cars are")
        self.assertEqual(join_head(*args), "used cars are")
        self.assertEqual(join_head(*args, first=0.1), "used cars are")

    def test_phrase_said_twice_stays_said_twice(self):
        # Codex review, 2 Jan 2027: a longest-match alignment returned "to me."
        self.assertEqual(
            join_head("Send the report.", ["Send"], "Send the report to me.",
                      lead=["report."], first=0.1),
            "Send the report to me.")
        self.assertEqual(
            join_head("Send the report.", ["Send", "the", "report"],
                      "Send the report to me.", lead=[], first=0.1),
            "Send the report to me.")

    def test_word_put_back_goes_through_the_engines_clean_up(self):
        # Codex review, 2 Jan 2027: "um" the engine removed came back.
        clean = lambda s: " ".join(w for w in s.split() if w.lower() != "um")
        self.assertEqual(
            join_head("send it", ["um", "to"], "to Bob", lead=["it", "um"],
                      first=0.3, clean=clean), "to Bob")
        self.assertEqual(
            join_head("send it", ["now", "to"], "to Bob", lead=["it", "now"],
                      first=0.3, clean=clean), "now to Bob")

    def test_words_only_the_earlier_pass_heard_are_filled_in(self):
        trail, at = ["well,", "I", "don't", "know."], [0.16, 0.48, 0.64, 0.72]
        self.assertEqual(
            join_head("clicking on for the", trail, "No, no, it could",
                      first=1.2, trail_at=at),
            "well, I don't know. No, no, it could")
        # Only what was heard before the later pass starts talking.
        self.assertEqual(
            join_head("clicking on for the", trail, "No, no, it could",
                      first=0.5, trail_at=at), "well, No, no, it could")
        # The piece at the stop has no timing: left alone.
        self.assertEqual(
            join_head("clicking on for the", trail, "No, no, it could",
                      trail_at=at), "No, no, it could")

    def test_nothing_to_go_on_changes_nothing(self):
        self.assertEqual(join_head("", ["a"], "a b", first=0.0), "a b")
        self.assertEqual(join_head("x y", [], "y z"), "y z")
        self.assertEqual(join_head("we saw it", ["go"], "then left", lead=["it"],
                                   first=0.1), "then left")


class _ScriptedEngine:
    """Returns scripted (text, edges) per call and records the calls."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.last_edges = None

    def transcribe(self, audio, rate, **kwargs):
        self.calls.append(kwargs.copy())
        if "context_words" not in kwargs:      # a seam decode: no script entry
            self.last_edges = None
            return ""
        text, edges = self.script.pop(0)
        self.last_edges = edges if "context" in kwargs else None
        # One confidence entry per word, as the real engine records them.
        kwargs["conf_out"].extend(
            (w.strip(".,").lower(), 0.9) for w in text.split())
        return text


def _edges(lead=(), trail=(), first=0.1):
    return {"lead": list(lead), "trail": list(trail),
            "trail_at": [0.2 + 0.2 * i for i in range(len(trail))], "first": first}


class JoinWiringTests(unittest.TestCase):
    def _session(self, script):
        rec, engine = _Recorder(30), _ScriptedEngine(script)
        return StreamingSession(rec, engine, auto_paragraphs=False), rec, engine

    def test_second_commit_and_the_stop_are_settled_against_the_cut_before(self):
        session, rec, engine = self._session([
            ("the left click is already used", _edges(trail=["because", "it"])),
            ("used because it highlights that so",
             _edges(lead=["is", "already"], trail=["you", "could"], first=0.08)),
            ("So you could just do that.", None),
        ])
        with patch.object(StreamingSession, "CONTEXT", 1.0):
            rec.now = 11 * RATE
            session._tick()
            rec.now = 26 * RATE
            session._tick()
            self.assertEqual(session._committed_texts,
                             ["the left click is already used",
                              "because it highlights that so"])
            full, _tail, _rate = session.finalize()
        self.assertEqual(" ".join(full.lower().split()).count("used used"), 0)
        self.assertNotIn("so so", full.lower())
        self.assertIn("highlights that so you could just do that", full.lower())

    def test_confidence_record_follows_the_words_the_join_moves(self):
        # Codex review, 2 Jan 2027: a word put back with no entry took the
        # confidence of the next same word.
        first = _edges(trail=["now", "to"])
        second = _edges(lead=["it", "now"], trail=["x"], first=0.3)
        second["lead_conf"] = [[("it", 0.8)], [("now", 0.4)]]
        session, rec, _engine = self._session([
            ("send it", first),
            ("to Bob then now leave", second),
        ])
        with patch.object(StreamingSession, "CONTEXT", 1.0):
            rec.now = 11 * RATE
            session._tick()
            rec.now = 26 * RATE
            session._tick()
        self.assertEqual(session._committed_texts[1], "now to Bob then now leave")
        self.assertEqual(session._conf[2:5], [("now", 0.4), ("to", 0.9), ("bob", 0.9)])
        self.assertEqual(len(session._conf), 2 + 6)

    def test_confidence_of_a_dropped_word_goes_with_it(self):
        session, rec, _engine = self._session([
            ("is already used", _edges(trail=["because", "it"])),
            ("used because it works", _edges(lead=["is", "already"], first=0.08)),
        ])
        with patch.object(StreamingSession, "CONTEXT", 1.0):
            rec.now = 11 * RATE
            session._tick()
            rec.now = 26 * RATE
            session._tick()
        self.assertEqual(session._committed_texts[1], "because it works")
        self.assertEqual([w for w, _p in session._conf],
                         ["is", "already", "used", "because", "it", "works"])

    def test_voice_isolation_rewrite_forgets_the_join(self):
        # Codex review, 2 Jan 2027: the chunk was dropped as someone else's
        # voice, and the next piece still lost the word it "already had".
        session, _rec, _engine = self._session([])
        session._committed_texts, session._para_flags = ["send it now"], [False]
        session._conf = [("send", 0.9), ("it", 0.9), ("now", 0.9)]
        session._left = (RATE, ("send it now", ["to"], [0.2], []))
        session._voice = SimpleNamespace(
            spans=lambda head_only=False: [(0, RATE)], head_settled=lambda: True)
        session._head_pending = [{
            "at": 0, "audio": np.zeros(RATE, dtype=np.float32),
            "first": 0, "n": 1, "conf": (0, 3)}]
        session._settle_head(RATE)
        self.assertEqual(session._committed_texts, [""])
        self.assertIsNone(session._left)

    def test_a_plain_decode_carries_no_join(self):
        # Context off: nothing is remembered and the stop is untouched.
        session, rec, engine = self._session([
            ("is already used", _edges(trail=["because"])),
            ("used because", None),
        ])
        with patch.object(StreamingSession, "CONTEXT", 0.0):
            rec.now = 11 * RATE
            session._tick()
            self.assertIsNone(session._left)
            full, _tail, _rate = session.finalize()
        self.assertIn("used used", full.lower())

    def test_join_is_only_used_at_the_cut_it_describes(self):
        session, _rec, _engine = self._session([])
        session._left = (1280, ("a b", ["c"], [0.2]))
        self.assertIsNone(session._left_at(2560))
        self.assertEqual(session._left_at(1280), ("a b", ["c"], [0.2]))

    def test_engine_reports_what_it_heard_either_side(self):
        engine = ParakeetTranscriber(vad_gate=False)
        audio = np.full(6 * RATE, 0.1, dtype=np.float32)
        tokens = [" is", " al", "ready", " used", " be", "cause", " it", " late"]
        times = [0.3, 0.6, 0.7, 1.08, 3.2, 3.3, 3.6, 5.9]
        engine._ts_model = _TimedModel(_result(tokens, times))
        self.assertEqual(engine._recognize_piece(audio, None, [RATE, 3 * RATE]), "used")
        edges = engine.last_edges
        self.assertEqual(edges["lead"], ["is", "already"])
        self.assertEqual(edges["trail"], ["because", "it"])   # "late" may be cut short
        self.assertAlmostEqual(edges["first"], 0.08, places=3)
        self.assertAlmostEqual(edges["trail_at"][0], 0.2, places=3)

    def test_engine_leaves_fillers_out_of_what_it_reports(self):
        # Codex review, 2 Jan 2027: "it is um very [cut] um very good" lined
        # up against raw "um very" and wrote "very" a third time.
        engine = ParakeetTranscriber(vad_gate=False)
        audio = np.full(6 * RATE, 0.1, dtype=np.float32)
        tokens = [" is", " um", " very", " um,", " very", " good", " Uh", " then"]
        times = [0.3, 0.5, 0.8, 1.1, 1.4, 1.8, 3.2, 3.5]
        engine._ts_model = _TimedModel(_result(tokens, times))
        engine._recognize_piece(audio, None, [RATE, 3 * RATE])
        self.assertEqual(engine.last_edges["lead"], ["is", "very"])
        self.assertEqual(engine.last_edges["trail"], ["then"])
        self.assertEqual(
            join_head("it is very", ["very", "good"], "very good",
                      lead=["is", "very"], first=0.4), "very good")


if __name__ == "__main__":
    unittest.main()
