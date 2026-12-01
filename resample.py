"""
Sample-rate conversion for the speech engines (numpy only).

Both engines want 16 kHz. Most mics open at 16 kHz directly (Windows converts
in the driver), but a mic that only opens at 44.1 or 48 kHz reaches here at
that rate. Plain linear interpolation, which this replaces, has no low-pass:
everything above 8 kHz (the hiss of s, f and th, fan noise, mains harmonics)
folds back down on top of the speech band as noise the engine then has to hear
through.

This converts in the frequency domain: transform, keep only the band the new
rate can hold, transform back at the new length. That is exact band-limited
resampling for any ratio, and one FFT each way is cheaper than a long filter
(measured in tests/test_resample.py's timing note). The top of the kept band
is rolled off smoothly so the cut does not ring.
"""

import math

import numpy as np

# Share of the new band's top that is rolled off rather than kept flat.
_ROLLOFF = 0.08


def _fast_len(n: int) -> int:
    """Smallest length >= n with only 2, 3 and 5 as factors: numpy's FFT is
    several times slower on a length with a large prime in it."""
    while True:
        m = n
        for p in (2, 3, 5):
            while m % p == 0:
                m //= p
        if m == 1:
            return n
        n += 1


def resample(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """`audio` (mono) at `src_rate`, returned as float32 at `dst_rate`.
    Same output length as the linear version it replaces."""
    if src_rate <= 0 or dst_rate <= 0 or src_rate == dst_rate or audio.size == 0:
        return audio.astype(np.float32, copy=False)
    n = int(audio.shape[0])
    dst_len = max(1, int(round(n * float(dst_rate) / float(src_rate))))
    if n < 16:
        # Too short to transform meaningfully; nothing audible is at stake.
        x = np.linspace(0.0, 1.0, num=n, endpoint=False)
        y = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
        return np.interp(y, x, audio.astype(np.float64, copy=False)).astype(np.float32)

    # Zero-pad so both transforms have FFT-friendly lengths in the exact rate
    # ratio (48 kHz: 3 to 1; 44.1 kHz: 441 to 160). The pad also keeps the
    # transform's wrap-around (it treats the clip as a loop) out of the clip.
    g = math.gcd(int(src_rate), int(dst_rate))
    down, up = int(src_rate) // g, int(dst_rate) // g
    k = _fast_len(-(-(n + int(0.05 * src_rate)) // down))
    pad_n, pad_m = k * down, k * up
    spec = np.fft.rfft(audio.astype(np.float64, copy=False), n=pad_n)

    keep = min(len(spec), pad_m // 2 + 1)
    out_spec = np.zeros(pad_m // 2 + 1, dtype=np.complex128)
    out_spec[:keep] = spec[:keep]
    if dst_rate < src_rate:
        edge = max(1, int(keep * _ROLLOFF))
        out_spec[keep - edge:keep] *= np.cos(np.linspace(0.0, np.pi / 2, edge)) ** 2
    out = np.fft.irfft(out_spec, n=pad_m) * (float(pad_m) / float(pad_n))
    return out[:dst_len].astype(np.float32)
