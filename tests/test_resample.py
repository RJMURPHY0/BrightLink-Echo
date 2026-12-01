"""A mic that opens at 44.1 or 48 kHz is brought down to the engines' 16 kHz
without folding everything above 8 kHz back onto the speech band.

Pins, with tones (no audio files):
  * sound above the new rate's limit is removed, not aliased into the band;
  * sound inside the band comes through at the same level and pitch;
  * the output length is what the old linear version gave (callers slice by it);
  * 16 kHz in is returned untouched, so most mics never pay for this.
"""
import os
import sys
import time
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from resample import resample
from asr_engine import ParakeetTranscriber
from transcriber import Transcriber


def _tone(freq, rate, seconds=1.0, amp=0.5):
    t = np.arange(int(rate * seconds)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _level_at(audio, freq, rate):
    """Amplitude of `freq` in `audio` (windowed, middle of the clip)."""
    mid = audio[len(audio) // 8: -len(audio) // 8].astype(np.float64)
    win = np.hanning(len(mid))
    t = np.arange(len(mid)) / rate
    return 2 * abs(np.sum(mid * win * np.exp(-2j * np.pi * freq * t))) / np.sum(win)


def _linear(audio, src, dst):
    """The version this replaced, kept here to show what it let through."""
    n = max(1, int(round(len(audio) * dst / src)))
    return np.interp(np.linspace(0, 1, n, endpoint=False),
                     np.linspace(0, 1, len(audio), endpoint=False),
                     audio.astype(np.float64)).astype(np.float32)


class ResampleTests(unittest.TestCase):
    def test_sound_above_the_band_is_removed_not_folded_down(self):
        for src in (48000, 44100):
            # 10 kHz at 16 kHz output would alias to 6 kHz.
            hiss = _tone(10000, src)
            self.assertGreater(_level_at(_linear(hiss, src, 16000), 6000, 16000), 0.3,
                               "the old version folds it straight into the band")
            out = resample(hiss, src, 16000)
            self.assertLess(_level_at(out, 6000, 16000), 0.005, src)
            self.assertLess(float(np.sqrt(np.mean(out[1600:-1600] ** 2))), 0.005, src)

    def test_speech_band_comes_through_at_the_same_level(self):
        for src in (48000, 44100, 32000, 22050):
            for freq in (200, 1000, 3000, 6000):
                out = resample(_tone(freq, src), src, 16000)
                self.assertAlmostEqual(_level_at(out, freq, 16000), 0.5, delta=0.01,
                                       msg=f"{freq} Hz from {src}")

    def test_length_matches_the_old_version(self):
        for src in (48000, 44100, 22050, 8000):
            for n in (1, 15, 16, 441, 48000, 123457):
                audio = np.zeros(n, dtype=np.float32)
                self.assertEqual(len(resample(audio, src, 16000)),
                                 len(_linear(audio, src, 16000)), (src, n))

    def test_sixteen_k_in_is_untouched(self):
        audio = _tone(1000, 16000)
        self.assertIs(resample(audio, 16000, 16000), audio)
        self.assertEqual(resample(np.zeros(0, np.float32), 48000, 16000).size, 0)

    def test_silence_stays_silent_and_edges_do_not_ring_into_it(self):
        audio = np.zeros(48000, dtype=np.float32)
        audio[12000:36000] = _tone(1000, 48000, 0.5)
        out = resample(audio, 48000, 16000)
        self.assertEqual(out.dtype, np.float32)
        self.assertLess(float(np.max(np.abs(out[:3000]))), 0.01)
        self.assertLess(float(np.max(np.abs(out[-3000:]))), 0.01)

    def test_upsampling_keeps_the_tone(self):
        out = resample(_tone(1000, 8000), 8000, 16000)
        self.assertAlmostEqual(_level_at(out, 1000, 16000), 0.5, delta=0.01)

    def test_both_engines_use_it(self):
        hiss = _tone(10000, 48000)
        for fn in (ParakeetTranscriber._resample, Transcriber._resample_audio):
            self.assertLess(_level_at(fn(hiss, 48000, 16000), 6000, 16000), 0.005)

    def test_cost_on_the_longest_piece_the_stop_path_can_hold(self):
        # 18 s is the most audio a stop can leave undecoded (FORCE_COMMIT_AT).
        # Timing note, this laptop, 1 Dec 2026: see the decision note.
        audio = (np.random.default_rng(0).standard_normal(48000 * 18) * 0.1).astype(np.float32)
        resample(audio, 48000, 16000)
        t0 = time.perf_counter()
        resample(audio, 48000, 16000)
        took = time.perf_counter() - t0
        self.assertLess(took, 0.25, f"{took * 1000:.0f} ms")


if __name__ == "__main__":
    unittest.main()
