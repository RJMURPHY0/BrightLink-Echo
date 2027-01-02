"""What the live AI check gets done BEFORE the paste, on real recordings.

    venv\\Scripts\\python.exe tools\\live_check_replay.py --clips 12
    venv\\Scripts\\python.exe tools\\live_check_replay.py --wav <one.wav>
    venv\\Scripts\\python.exe tools\\live_check_replay.py --spec <old speculative_fix.py> --refiner <old ai_refiner.py>

Each saved dictation is played into the real StreamingSession at wall-clock
speed with a real SpeculativeFixer and the real model, exactly as the app
runs them; at the "release" the fixes that are ready are applied with no wait.
Per clip it prints the stop time (finalize), the AI calls, how many sentences
had been checked, and any fix applied. Totals at the end are the figures to
compare between two versions of speculative_fix.py (--spec) and of the prompt
(--refiner).

The text of each clip goes to the same AI service the app's own check already
sent it to. The key comes from the environment or ~/.claude/bin/keyvault.py.
"""

from __future__ import annotations

import argparse
import glob
import importlib.util
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tools"))
os.environ.pop("SSLKEYLOGFILE", None)  # Avast's pipe breaks Python HTTPS here

import crosstalk_bench as cb                        # noqa: E402
import data_paths                                   # noqa: E402
import vocab_context                                # noqa: E402
from asr_engine import ParakeetTranscriber          # noqa: E402
from name_fix_eval import _key                      # noqa: E402
from stream_session import StreamingSession         # noqa: E402
from voice_stop_latency import RealtimeRecorder, SR  # noqa: E402


def _load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def one(eng, audio, sf, refiner) -> dict:
    rec = RealtimeRecorder(audio)
    fixer = sf.SpeculativeFixer(refiner, lambda t: vocab_context.block(t),
                                paragraphs=False)
    sess = StreamingSession(rec, eng, auto_paragraphs=True, trim_silence=True,
                            on_hypothesis=fixer.feed)
    sess.start()
    while rec.advance():
        time.sleep(0.005)
    fixer.stop()
    t = time.perf_counter()
    text, _tail, _r = sess.finalize()
    stop_ms = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    try:
        out, n, hit, tot = fixer.apply_fixes(text, sess.confidence)
    except TypeError:          # a version from before name fixes
        out, n, hit, tot = fixer.apply_fixes(text)
    apply_ms = (time.perf_counter() - t) * 1000
    return {"secs": len(audio) / SR, "stop_ms": stop_ms, "apply_ms": apply_ms,
            "calls": fixer.stats["fix_calls"],
            "tail_calls": fixer.stats.get("tail_calls", 0),
            "fixes": n, "hit": hit, "tot": tot, "before": text, "after": out}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", type=int, default=8)
    ap.add_argument("--wav", action="append", default=[])
    ap.add_argument("--audio", default=os.path.join(data_paths.roaming_dir(), "audio"))
    ap.add_argument("--spec", default=os.path.join(HERE, "speculative_fix.py"))
    ap.add_argument("--refiner", default=os.path.join(HERE, "ai_refiner.py"))
    ap.add_argument("--show-text", action="store_true")
    a = ap.parse_args()

    key = _key()
    if not key:
        print("No OPENROUTER_API_KEY: nothing run.")
        return 2
    sf = _load(a.spec, "spec_under_test")
    rmod = _load(a.refiner, "refiner_under_test")
    refiner = rmod.AIRefiner(api_key="", openrouter_api_key=key,
                             openrouter_model=rmod.AIRefiner.DEFAULT_OPENROUTER_MODEL)
    errors = []
    _send = refiner._refine_via_openrouter

    def _counted(*args, **kw):
        try:
            return _send(*args, **kw)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {str(exc)[:100]}")
            raise

    refiner._refine_via_openrouter = _counted

    paths = list(a.wav)
    if not paths:
        for p in sorted(glob.glob(os.path.join(a.audio, "*.wav"))):
            try:
                au = cb.read_wav(p)
            except Exception:
                continue
            if 4 * SR <= len(au) <= 40 * SR and cb.speech_rms(au) > 0.003:
                paths.append(p)
        paths = paths[-a.clips:]
    if not paths:
        print("no clips")
        return 2
    eng = ParakeetTranscriber(vad_gate=True)
    if not eng.load_model():
        print("Parakeet model not available")
        return 2
    eng.transcribe(cb.read_wav(paths[0]))            # warm

    print(f"spec:    {a.spec}\nrefiner: {a.refiner}")
    rows = []
    for i, p in enumerate(paths):
        r = one(eng, cb.read_wav(p), sf, refiner)
        rows.append(r)
        print(f"{i + 1:>2}/{len(paths)} {r['secs']:5.1f}s  stop {r['stop_ms']:5.0f} ms  "
              f"apply {r['apply_ms']:4.1f} ms  calls {r['calls']} "
              f"({r['tail_calls']} tail)  checked {r['hit']}/{r['tot']}  "
              f"fixes {r['fixes']}")
        if r["fixes"] or a.show_text:
            print(f"      engine: {r['before']}")
        if r["fixes"]:
            print(f"      pasted: {r['after']}")
    stops = np.array([r["stop_ms"] for r in rows])
    reached = sum(1 for r in rows if r["calls"])
    print(f"clips {len(rows)}   reached by a check before the paste {reached}/{len(rows)}   "
          f"sentences checked {sum(r['hit'] for r in rows)}/{sum(r['tot'] for r in rows)}   "
          f"fixes {sum(r['fixes'] for r in rows)}   "
          f"AI calls {sum(r['calls'] for r in rows)}   "
          f"stop median {np.median(stops):.0f} ms, p90 {np.percentile(stops, 90):.0f} ms   "
          f"apply max {max(r['apply_ms'] for r in rows):.1f} ms")
    if errors:
        print(f"NOT PROVED: {len(errors)} AI call(s) failed ({errors[0]}).")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
