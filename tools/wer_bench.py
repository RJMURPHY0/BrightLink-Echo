"""WER benchmark harness for Echo's speech path.

Two modes in one tool.

1. Consistency mode (no --dataset, no --variant): replay stored dictation WAVs
   through Parakeet engine versions and score them against Echo's own past
   output (the original behaviour; --versions, --limit, --judge).

     audio      %APPDATA%\\BrightLink Echo\\audio\\<created_at digits>.wav
     reference  %APPDATA%\\BrightLink Echo\\history.json (transcribed_text)

   The reference is the shipped engine's own accepted output, so this is a
   consistency score, not truth.

2. Truth mode (--dataset and/or --variant): score variants of the engine and
   pipeline against human-checked transcripts, through the real code path
   (the real StreamingSession fed in real-time-sized blocks, or one whole-clip
   transcribe), with speed and memory measured in the same run.

   --dataset NAME=PATH   repeatable. PATH holds either a LibriSpeech style tree
                         (.flac files plus *.trans.txt lines "utt-id TEXT") or
                         a manifest.tsv (relative/audio/path<TAB>reference).
   --dataset corrections clips where a person fixed Echo by hand: a history row
                         with heard_text; its transcribed_text is the truth.
   --variant NAME[:key=value,...]  repeatable (default: one "shipped" variant).
        version=v2|v3        model_dir=<folder>      quantization=int8|none
        threads=<n> (4)      path=stream|batch
        set.<dotted.attr>=<python literal>   override a module or class
        constant for that variant only, restored afterwards.
   --limit N applies per dataset; selection is sorted then a fixed-seed sample.

Reports hold dictated text, so they stay on this PC under
<local data folder>\\bench\\wer-YYYYMMDD-HHMMSS.json. The screen shows scores
only, never transcripts, for stored clips and the corrections set.

Usage (venv python, from the project root):
  venv\\Scripts\\python.exe tools\\wer_bench.py                      # consistency
  venv\\Scripts\\python.exe tools\\wer_bench.py --versions v2 v3 --judge
  venv\\Scripts\\python.exe tools\\wer_bench.py --dataset libri=D:\\LibriSpeech\\dev-clean --limit 50
  venv\\Scripts\\python.exe tools\\wer_bench.py --dataset libri=D:\\LibriSpeech\\dev-clean --limit 50 ^
      --variant int8 --variant "full:quantization=none,model_dir=D:\\parakeet-fp32"
  venv\\Scripts\\python.exe tools\\wer_bench.py --dataset corrections ^
      --variant base --variant "pad:set.stream_session.StreamingSession.FINAL_PAD=0.5"
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import gc
import importlib
import json
import math
import os
import random
import re
import sys
import time
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import audio_store  # noqa: E402
from asr_engine import (  # noqa: E402
    ParakeetTranscriber, download_model, model_files_present,
)

JUDGE_MODEL = "deepseek/deepseek-chat"
SELECTION_SEED = 20261201
BOOTSTRAP_SEED = 7
BOOTSTRAP_RESAMPLES = 1000
DEFAULT_THREADS = 4          # the shipped ParakeetTranscriber value
AUDIO_EXTS = (".wav", ".flac", ".mp3", ".ogg")


# ---------------------------------------------------------------------------
# Consistency mode helpers (unchanged behaviour; term_bench imports these)
# ---------------------------------------------------------------------------

def norm_words(text: str) -> list[str]:
    return [w.strip(".,!?;:\"'()").lower()
            for w in (text or "").split() if w.strip(".,!?;:\"'()")]


def wer(ref: list[str], hyp: list[str]) -> float:
    """Word error rate via Levenshtein distance. 0.0 = identical."""
    if not ref:
        return 0.0 if not hyp else 1.0
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1,
                         prev[j - 1] + (0 if r == h else 1))
        prev = cur
    return prev[-1] / len(ref)


def load_references() -> dict[str, str]:
    import data_paths
    path = os.path.join(data_paths.roaming_dir(), "history.json")
    refs: dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for row in json.load(f):
                key = re.sub(r"[^0-9]", "", row.get("created_at") or "")[:20]
                text = (row.get("transcribed_text") or "").strip()
                if key and text:
                    refs[key] = text
    except Exception as e:
        print(f"[bench] No usable history.json ({e}) - pairwise scores only.")
    return refs


def collect_clips(limit: int) -> list[tuple[str, str]]:
    d = audio_store.audio_dir()
    clips = []
    try:
        names = sorted(os.listdir(d), reverse=True)
    except OSError:
        names = []
    for name in names:
        if name.endswith(".wav"):
            clips.append((name[:-4], os.path.join(d, name)))
        if limit and len(clips) >= limit:
            break
    return clips


def load_engine(version: str) -> ParakeetTranscriber:
    if not model_files_present(version=version):
        print(f"[bench] Downloading parakeet {version} (~660 MB, one-time)...")
        last = [-10]

        def _progress(frac, msg):
            pct = int(frac * 100)
            if pct - last[0] >= 10:
                last[0] = pct
                print(f"[bench] {msg} ({pct}%)")

        if not download_model(progress=_progress, version=version):
            raise SystemExit(f"[bench] {version} download failed")
    eng = ParakeetTranscriber(auto_punctuate=True, cpu_threads=8,
                              vad_gate=False, model_version=version)
    if not eng.load_model():
        raise SystemExit(f"[bench] {version} failed to load")
    return eng


def judge_pair(text_a: str, text_b: str, va: str, vb: str) -> tuple[str, dict]:
    """Ask a cheap OpenRouter model which transcript reads correct.
    Returns (winner version or 'tie', usage dict)."""
    key = os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        return "no-key", {}
    prompt = (
        "Two speech-to-text systems transcribed the same short dictation. "
        "Answer with exactly A, B, or TIE: which transcript is more likely "
        "an accurate transcription of natural spoken English (grammar, "
        "plausible wording, no dropped or invented words)?\n\n"
        f"A: {text_a}\n\nB: {text_b}"
    )
    body = json.dumps({
        "model": JUDGE_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 5,
        "temperature": 0,
    }).encode()
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions", data=body,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode())
        answer = (data["choices"][0]["message"]["content"] or "").strip().upper()
        usage = data.get("usage") or {}
        if answer.startswith("A"):
            return va, usage
        if answer.startswith("B"):
            return vb, usage
        return "tie", usage
    except Exception as e:
        print(f"[bench] judge call failed: {e}")
        return "error", {}


# ---------------------------------------------------------------------------
# Shared streaming harness (crosstalk_bench reuses these)
# ---------------------------------------------------------------------------

class StreamRecorder:
    """Plays a clip into a StreamingSession tick by tick (no waiting)."""

    def __init__(self, audio: np.ndarray, rate: int = 16000):
        self.a = audio
        self.active_sample_rate = rate
        self.now = 0
        self.dropped_samples = 0
        self.is_recording = True

    def get_audio_range(self, start):
        seg = self.a[start:self.now]
        return seg if len(seg) else None

    def drop_audio_before(self, abs_):
        self.dropped_samples = abs_

    def stop(self):
        self.is_recording = False
        return self.a[self.dropped_samples:]


def drive_stream(rec: StreamRecorder, sess,
                 on_tick: Optional[Callable[[], None]] = None
                 ) -> tuple[str, float]:
    """Feed the whole clip in TICK_INTERVAL-sized blocks (the cadence the
    worker thread sees while a person talks), then finalize. Returns
    (text, finalize milliseconds): that last call is what a person waits for
    after releasing the key."""
    step = max(1, int(sess.TICK_INTERVAL * rec.active_sample_rate))
    while rec.now < len(rec.a):
        rec.now = min(len(rec.a), rec.now + step)
        sess._tick()
        if on_tick is not None:
            on_tick()
    t = time.perf_counter()
    text, _tail, _rate = sess.finalize()
    return text, (time.perf_counter() - t) * 1000.0


# ---------------------------------------------------------------------------
# Text normalisation and scoring
# ---------------------------------------------------------------------------

_CONTRACTIONS = {
    "won't": "will not", "can't": "can not", "cannot": "can not",
    "shan't": "shall not", "ain't": "is not", "let's": "let us",
    "i'm": "i am", "you're": "you are", "we're": "we are",
    "they're": "they are", "he's": "he is", "she's": "she is",
    "it's": "it is", "that's": "that is", "there's": "there is",
    "what's": "what is", "who's": "who is", "here's": "here is",
    "i've": "i have", "you've": "you have", "we've": "we have",
    "they've": "they have", "i'd": "i would", "you'd": "you would",
    "he'd": "he would", "she'd": "she would", "we'd": "we would",
    "they'd": "they would", "i'll": "i will", "you'll": "you will",
    "he'll": "he will", "she'll": "she will", "we'll": "we will",
    "they'll": "they will", "it'll": "it will", "that'll": "that will",
}
_FILLERS = {"um", "umm", "uh", "uhh", "mm", "mmm", "hmm", "erm"}
_PAREN_TAG = re.compile(
    r"\((?:inaudible|unintelligible|unclear|laughs?|laughter|laughing|noise|"
    r"coughs?|coughing|sighs?|breath|music|applause|crosstalk|overlap|"
    r"silence|pause|foreign)\)")
_ONES = ("zero one two three four five six seven eight nine ten eleven twelve "
         "thirteen fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_ORDINALS = {"one": "first", "two": "second", "three": "third",
             "five": "fifth", "eight": "eighth", "nine": "ninth",
             "twelve": "twelfth", "twenty": "twentieth", "thirty": "thirtieth",
             "forty": "fortieth", "fifty": "fiftieth", "sixty": "sixtieth",
             "seventy": "seventieth", "eighty": "eightieth",
             "ninety": "ninetieth", "hundred": "hundredth",
             "thousand": "thousandth"}
_SPELLINGS = {}
for _uk, _us in {
    "colour": "color", "favour": "favor", "behaviour": "behavior",
    "labour": "labor", "neighbour": "neighbor", "honour": "honor",
    "realise": "realize", "organise": "organize",
    "recognise": "recognize", "apologise": "apologize",
    "analyse": "analyze", "centre": "center", "metre": "meter",
    "theatre": "theater", "litre": "liter",
    "travel": "travel", "cancel": "cancel", "model": "model",
    "label": "label", "programme": "program", "cheque": "check",
    "grey": "gray", "defence": "defense", "licence": "license",
    "practise": "practice", "judgement": "judgment",
    "aluminium": "aluminum", "mum": "mom",
    "favourite": "favorite", "favourites": "favorites",
    "neighbourhood": "neighborhood", "neighbourhoods": "neighborhoods",
    "honourable": "honorable", "flavour": "flavor", "flavours": "flavors",
    "humour": "humor", "rumour": "rumor", "rumours": "rumors",
}.items():
    _SPELLINGS[_uk] = _us
for _uk, _us in {"colour": "color", "favour": "favor",
                 "behaviour": "behavior", "labour": "labor",
                 "neighbour": "neighbor", "honour": "honor"}.items():
    for _suffix in ("s", "ed", "ing", "ful", "less"):
        _SPELLINGS[_uk + _suffix] = _us + _suffix
for _uk, _us in {"realise": "realize", "organise": "organize",
                 "recognise": "recognize", "apologise": "apologize",
                 "analyse": "analyze"}.items():
    for _ending, _replacement in (("s", "s"), ("d", "d"), ("r", "r")):
        _SPELLINGS[_uk + _ending] = _us + _replacement
    _SPELLINGS[_uk[:-1] + "ing"] = _us[:-1] + "ing"
for _uk, _us in {"organisation": "organization", "realisation": "realization",
                 "recognition": "recognition", "apology": "apology"}.items():
    _SPELLINGS[_uk] = _us
    _SPELLINGS[_uk + "s"] = _us + "s"
for _uk, _us in {"centre": "center", "metre": "meter",
                 "theatre": "theater", "litre": "liter"}.items():
    _SPELLINGS[_uk + "s"] = _us + "s"
for _uk, _us in {"travelling": "traveling", "travelled": "traveled",
                 "traveller": "traveler", "cancelled": "canceled",
                 "cancelling": "canceling", "modelling": "modeling",
                 "modelled": "modeled", "labelled": "labeled",
                 "labelling": "labeling"}.items():
    _SPELLINGS[_uk] = _us
for _uk, _us in {"programme": "program", "cheque": "check",
                 "grey": "gray", "defence": "defense",
                 "licence": "license", "practise": "practice",
                 "judgement": "judgment", "mum": "mom"}.items():
    _SPELLINGS[_uk + "s"] = _us + "s"
_NUMBER_SCALES = {"hundred", "thousand", "million", "billion"}
_NUMBER_WORDS = set(_ONES + _TENS[2:]) | _NUMBER_SCALES


def _spell_int(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + (" " + _ONES[n % 10] if n % 10 else "")
    if n < 1000:
        rest = n % 100
        return _ONES[n // 100] + " hundred" + (" " + _spell_int(rest) if rest else "")
    for size, name in ((10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand")):
        if n >= size:
            rest = n % size
            return (_spell_int(n // size) + " " + name
                    + (" " + _spell_int(rest) if rest else ""))
    return str(n)


def _spell_number(tok: str) -> str:
    """Digits to words: 1,200 -> one thousand two hundred; 3.5 -> three point
    five; 1990 stays a plain cardinal (consistent on both sides, which is all
    a WER needs)."""
    tok = tok.replace(",", "")
    if "." in tok:
        whole, _, frac = tok.partition(".")
        out = _spell_int(int(whole)) if whole else "zero"
        return out + " point " + " ".join(_ONES[int(c)] for c in frac if c.isdigit())
    return _spell_int(int(tok)) if len(tok) < 16 else tok


def _ordinal(n: int) -> str:
    words = _spell_int(n).split()
    words[-1] = _ORDINALS.get(words[-1], words[-1] + "th")
    return " ".join(words)


def normalise(text: str, lang: str = "en") -> list[str]:
    """Words for WER: lower-case, typographic apostrophes straightened,
    contractions expanded, digits spelt out, punctuation and hyphens removed,
    fillers (um, uh, mm) dropped. Applied identically to reference and
    hypothesis."""
    t = (text or "").lower()
    # Transcript tags are not speech: <laugh>, [noise]. Dictation never writes
    # angle or square brackets, so these go in every language.
    t = re.sub(r"<[^>]*>|\[[^]]*\]", " ", t)
    if lang != "en":
        return [w for w in "".join(
            ch if unicodedata.category(ch)[0] in "LMN" else " "
            for ch in t).split()]
    # Round brackets can hold real words ("(that is the plan)"), so only a
    # known tag inside them is dropped.
    t = _PAREN_TAG.sub(" ", t)
    t = t.replace("\u2019", "'").replace("\u2018", "'")
    t = t.replace("%", " percent ").replace("&", " and ")
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)
    def currency(match):
        amount = match.group(2)
        whole, dot, pennies = amount.partition(".")
        unit = "pound" if match.group(1) == "£" else "dollar"
        result = _spell_int(int(whole)) + " " + unit + ("" if whole == "1" else "s")
        pennies = (pennies + "0")[:2]  # "2.5" is two pounds fifty
        if dot and int(pennies):
            result += " " + _spell_int(int(pennies))
        return result
    t = re.sub(r"([£$])(\d+(?:\.\d{1,2})?)", currency, t)
    t = re.sub(r"\b(\d+)(st|nd|rd|th)\b", lambda m: _ordinal(int(m[1])), t)
    t = re.sub(r"\b(\d{1,2}):(\d{2})\b",
               lambda m: _spell_int(int(m[1])) + " " + _spell_int(int(m[2])), t)
    t = re.sub(r"\b(gonna|wanna)\b",
               lambda m: "going to" if m[1] == "gonna" else "want to", t)
    out: list[str] = []
    for raw in re.split(r"\s+", t):
        raw = raw.strip("\"()[]{}.,!?;:-_*/\\")
        if not raw:
            continue
        if raw in _CONTRACTIONS:
            raw = _CONTRACTIONS[raw]
        elif raw.endswith("n't"):
            raw = raw[:-3] + " not"
        elif raw.endswith("'ll"):
            raw = raw[:-3] + " will"
        elif raw.endswith("'re"):
            raw = raw[:-3] + " are"
        elif raw.endswith("'ve"):
            raw = raw[:-3] + " have"
        elif raw.endswith("'m"):
            raw = raw[:-2] + " am"
        for piece in raw.split():
            piece = piece.replace("-", " ")
            for sub in piece.split():
                if re.fullmatch(r"\d+(\.\d+)?", sub):
                    out.extend(_spell_number(sub).split())
                    continue
                sub = re.sub(r"[^a-z0-9']", "", sub).strip("'")
                if sub and sub not in _FILLERS:
                    out.append(_SPELLINGS.get(sub, "okay" if sub == "ok" else sub))
    return [out[j] for j in _number_and_kept(out)]


def _number_and_kept(words: list[str]) -> list[int]:
    """Indexes to keep once the "and" inside a spelt number is dropped
    ("one hundred and five"). An "and" between two plain numbers is a real
    word ("add one and two") and stays."""
    return [j for j, w in enumerate(words) if not (
        w == "and" and 0 < j < len(words) - 1
        and words[j - 1] in _NUMBER_SCALES and words[j + 1] in _NUMBER_WORDS)]


def align_counts(ref: list[str], hyp: list[str]) -> tuple[int, int, int]:
    """(substitutions, deletions, insertions) of a minimum edit alignment."""
    n, m = len(ref), len(hyp)
    d = np.zeros((n + 1, m + 1), dtype=np.int32)
    d[:, 0] = np.arange(n + 1)
    d[0, :] = np.arange(m + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1,
                          d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    i, j, s, dele, ins = n, m, 0, 0, 0
    while i > 0 or j > 0:
        if i > 0 and j > 0 and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            s += int(ref[i - 1] != hyp[j - 1])
            i, j = i - 1, j - 1
        elif j > 0 and d[i, j] == d[i, j - 1] + 1:
            ins += 1
            j -= 1
        else:
            dele += 1
            i -= 1
    return s, dele, ins


# A resample of one or two speakers or clips gives a point, not an interval.
MIN_BOOTSTRAP_UNITS = 5


def paired_bootstrap(err_a: list[int], err_b: list[int], words: list[int],
                     resamples: int = BOOTSTRAP_RESAMPLES,
                     seed: int = BOOTSTRAP_SEED,
                     speakers: Optional[list[str]] = None) -> dict:
    """WER(a) - WER(b) over the same clips, resampling clips with replacement.
    Returns the observed difference (percentage points), the 95% interval and
    whether it excludes zero."""
    ea, eb, w = (np.asarray(x, dtype=np.float64) for x in (err_a, err_b, words))
    if speakers is not None and any(speakers):
        if len(speakers) != len(w):
            raise ValueError("speaker count must match clip count")
        keys = list(dict.fromkeys(s or f"__clip_{i}" for i, s in enumerate(speakers)))
        groups = [np.array([j for j, s in enumerate(speakers)
                            if (s or f"__clip_{j}") == key]) for key in keys]
        ea = np.array([ea[g].sum() for g in groups])
        eb = np.array([eb[g].sum() for g in groups])
        w = np.array([w[g].sum() for g in groups])
    n = len(w)
    if n == 0 or w.sum() == 0:
        return {"clips": n, "diff_pts": 0.0, "lo": 0.0, "hi": 0.0,
                "excludes_zero": False, "too_few": True}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(resamples, n))
    tw = w[idx].sum(axis=1)
    ok = tw > 0
    diffs = (ea[idx].sum(axis=1)[ok] - eb[idx].sum(axis=1)[ok]) / tw[ok] * 100.0
    lo, hi = np.percentile(diffs, [2.5, 97.5])
    return {"clips": n, "diff_pts": float((ea.sum() - eb.sum()) / w.sum() * 100.0),
            "lo": float(lo), "hi": float(hi),
            "excludes_zero": bool(lo > 0 or hi < 0),
            "too_few": n < MIN_BOOTSTRAP_UNITS}


# ---------------------------------------------------------------------------
# Datasets
# ---------------------------------------------------------------------------

@dataclass
class Clip:
    clip_id: str
    path: str
    reference: str
    speaker: str = ""
    group: str = ""
    parts: tuple[str, ...] = ()


def load_librispeech(root: str) -> list[Clip]:
    clips: list[Clip] = []
    for dirpath, _dirs, files in os.walk(root):
        for name in sorted(files):
            if not name.endswith(".trans.txt"):
                continue
            with open(os.path.join(dirpath, name), "r", encoding="utf-8") as fh:
                for line in fh:
                    utt, _, text = line.strip().partition(" ")
                    if not utt or not text:
                        continue
                    for ext in (".flac", ".wav"):
                        p = os.path.join(dirpath, utt + ext)
                        if os.path.isfile(p):
                            clips.append(Clip(utt, p, text.strip(), utt.split("-")[0]))
                            break
    return clips


def load_manifest(root: str) -> list[Clip]:
    clips: list[Clip] = []
    columns = None
    with open(os.path.join(root, "manifest.tsv"), "r", encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.rstrip("\r\n")
            if line.startswith("#cols:"):
                columns = [name.strip().lower() for name in line[6:].split("\t")]
                if "path" not in columns or "text" not in columns:
                    raise ValueError("manifest #cols: needs path and text")
                continue
            if not line.strip() or line.startswith("#"):
                continue
            if columns is None:
                rel, tab, text = line.partition("\t")
                speaker = group = ""
            else:
                fields = dict(zip(columns, line.split("\t")))
                rel, text = fields.get("path", ""), fields.get("text", "")
                speaker, group = fields.get("speaker", ""), fields.get("group", "")
                tab = "\t"
            if not tab or not text.strip():
                continue
            p = os.path.normpath(os.path.join(root, rel.strip()))
            if p.lower().endswith(AUDIO_EXTS) and os.path.isfile(p):
                clips.append(Clip(rel.strip().replace("\\", "/"), p, text.strip(),
                                  speaker.strip(), group.strip()))
    return clips


def load_folder(root: str) -> list[Clip]:
    if os.path.isfile(os.path.join(root, "manifest.tsv")):
        return load_manifest(root)
    return load_librispeech(root)


def load_corrections(history: Optional[list] = None) -> list[Clip]:
    """Rows a person corrected by hand (heard_text present): the corrected
    transcribed_text is the truth, the stored WAV is the audio."""
    if history is None:
        import data_paths
        try:
            with open(os.path.join(data_paths.roaming_dir(), "history.json"),
                      "r", encoding="utf-8") as fh:
                history = json.load(fh)
        except Exception as e:
            print(f"[bench] corrections: no usable history.json ({e}).")
            return []
    clips: list[Clip] = []
    for row in history or []:
        if not isinstance(row, dict) or not row.get("heard_text"):
            continue
        text = (row.get("transcribed_text") or "").strip()
        created = row.get("created_at") or ""
        p = audio_store.path_for(created)
        if text and created and os.path.isfile(p):
            clips.append(Clip(re.sub(r"[^0-9]", "", created)[:20], p, text))
    return clips


def select_clips(clips: list[Clip], limit: int) -> list[Clip]:
    """Deterministic: sorted by id, then a fixed-seed sample when limited."""
    ordered = sorted(clips, key=lambda c: c.clip_id)
    if limit and len(ordered) > limit:
        pick = sorted(random.Random(SELECTION_SEED).sample(range(len(ordered)), limit))
        ordered = [ordered[i] for i in pick]
    return ordered


def join_clips(clips: list[Clip], seconds: float) -> list[Clip]:
    """Join in manifest order, within each speaker and group."""
    if seconds <= 0:
        return clips
    buckets: dict[tuple[str, str], list[Clip]] = {}
    for clip in clips:
        buckets.setdefault((clip.speaker, clip.group), []).append(clip)
    joined = []
    for bucket in buckets.values():
        pending, duration = [], 0.0
        for clip in bucket:
            audio, rate = decode_audio(clip.path)
            pending.append(clip)
            duration += len(audio) / rate
            if duration >= seconds:
                joined.append(_joined_clip(pending))
                pending, duration = [], 0.0
        if pending:
            if joined and joined[-1].speaker == pending[0].speaker and joined[-1].group == pending[0].group:
                previous = joined.pop()
                joined.append(_joined_clip([Clip(previous.clip_id, previous.path,
                                                  previous.reference, previous.speaker,
                                                  previous.group, previous.parts)] + pending))
            else:
                joined.append(_joined_clip(pending))
    return joined


def _joined_clip(clips: list[Clip]) -> Clip:
    paths = tuple(path for clip in clips for path in (clip.parts or (clip.path,)))
    return Clip("+".join(c.clip_id for c in clips), paths[0],
                " ".join(c.reference for c in clips), clips[0].speaker,
                clips[0].group, paths)


def decode_audio(path: str) -> tuple[np.ndarray, int]:
    """Decode wav/flac/mp3/ogg with PyAV to mono float32 at the file's own
    rate. Deliberately no resampling: the engine path resamples."""
    import av
    chunks: list[np.ndarray] = []
    with av.open(path) as container:
        stream = container.streams.audio[0]
        rate = int(stream.codec_context.sample_rate or stream.rate)
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=rate)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None) or []:
            chunks.append(out.to_ndarray().reshape(-1))
    audio = (np.concatenate(chunks) if chunks else np.zeros(0)).astype(np.float32)
    return audio, rate


def resample_16k(audio: np.ndarray, rate: int) -> np.ndarray:
    if rate == 16000:
        return audio
    if not len(audio):
        return np.zeros(0, np.float32)
    import av
    frame = av.AudioFrame.from_ndarray(audio.reshape(1, -1), format="fltp",
                                       layout="mono")
    frame.sample_rate = rate
    converter = av.AudioResampler(format="fltp", layout="mono", rate=16000)
    frames = converter.resample(frame) + (converter.resample(None) or [])
    return (np.concatenate([f.to_ndarray().reshape(-1) for f in frames]).astype(np.float32)
            if frames else np.zeros(0, np.float32))


def change_tempo(audio: np.ndarray, speed: float) -> np.ndarray:
    """Use FFmpeg atempo to change duration without shifting pitch."""
    if speed == 1.0 or not len(audio):
        return audio
    import av
    graph = av.filter.Graph()
    source = graph.add("abuffer", args="time_base=1/16000:sample_rate=16000:"
                       "sample_fmt=fltp:channel_layout=mono")
    tempo = graph.add("atempo", args=str(speed))
    sink = graph.add("abuffersink")
    source.link_to(tempo)
    tempo.link_to(sink)
    graph.configure()
    for start in range(0, len(audio), 4096):
        frame = av.AudioFrame.from_ndarray(audio[start:start + 4096].reshape(1, -1),
                                           format="fltp", layout="mono")
        frame.sample_rate = 16000
        graph.push(frame)
    graph.push(None)
    chunks = []
    while True:
        try:
            chunks.append(sink.pull().to_ndarray().reshape(-1))
        except (av.error.EOFError, BlockingIOError):
            break
    return np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, np.float32)


def prepare_audio(clip: Clip, variant: Variant) -> tuple[np.ndarray, int]:
    if not clip.parts and variant.speed == 1 and variant.gain_db == 0 and variant.noise_rms == 0:
        return decode_audio(clip.path)
    parts = [resample_16k(*decode_audio(path)) for path in (clip.parts or (clip.path,))]
    audio = np.concatenate(parts) if parts else np.zeros(0, np.float32)
    audio = change_tempo(audio, variant.speed)
    if variant.gain_db:
        audio = audio * np.float32(10 ** (variant.gain_db / 20))
    if variant.noise_rms:
        noise = np.random.default_rng(SELECTION_SEED).standard_normal(len(audio))
        audio = audio + noise.astype(np.float32) * np.float32(variant.noise_rms)
    return np.clip(audio, -1, 1).astype(np.float32), 16000


# ---------------------------------------------------------------------------
# Variants
# ---------------------------------------------------------------------------

@dataclass
class Variant:
    name: str
    version: str = "v2"
    model_dir: str = ""
    quantization: str = "int8"
    threads: int = DEFAULT_THREADS
    path: str = "stream"
    speed: float = 1.0
    gain_db: float = 0.0
    noise_rms: float = 0.0
    overrides: dict = field(default_factory=dict)


def _split_top(text: str) -> list[str]:
    """Split on commas outside brackets and quotes (set. values are Python
    literals and may hold commas)."""
    parts, depth, quote, cur = [], 0, "", []
    for ch in text:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return [p for p in parts if p.strip()]


def parse_variant(spec: str) -> Variant:
    name, _, rest = spec.partition(":")
    v = Variant(name=name.strip() or "shipped")
    for item in _split_top(rest):
        key, eq, val = item.partition("=")
        key, val = key.strip(), val.strip()
        if not eq:
            raise ValueError(f"variant {v.name}: '{item}' is not key=value")
        if key == "version":
            if val not in ("v2", "v3"):
                raise ValueError("version must be v2 or v3")
            v.version = val
        elif key == "model_dir":
            v.model_dir = val
        elif key == "quantization":
            if val not in ("int8", "none"):
                raise ValueError("quantization must be int8 or none")
            v.quantization = val
        elif key == "threads":
            v.threads = int(val)
        elif key == "path":
            if val not in ("stream", "batch"):
                raise ValueError("path must be stream or batch")
            v.path = val
        elif key in ("speed", "gain_db", "noise_rms"):
            try:
                number = float(val)
            except ValueError as exc:
                raise ValueError(f"{key} must be a number") from exc
            if not math.isfinite(number):
                raise ValueError(f"{key} must be finite")
            if key == "speed" and not 0.5 <= number <= 2.0:
                raise ValueError("speed must be from 0.5 to 2.0")
            if key == "gain_db" and not -100 <= number <= 40:
                raise ValueError("gain_db must be from -100 to 40")
            if key == "noise_rms" and not 0 <= number <= 1:
                raise ValueError("noise_rms must be from 0 to 1")
            setattr(v, key, number)
        elif key.startswith("set."):
            v.overrides[key[4:]] = ast.literal_eval(val)
        else:
            raise ValueError(f"variant {v.name}: unknown key '{key}'")
    return v


def _resolve(dotted: str) -> tuple[object, str]:
    """(owner object, final attribute name) for 'module.Class.ATTR'."""
    parts = dotted.split(".")
    if len(parts) < 2:
        raise ValueError(f"set.{dotted}: need module.attribute")
    obj = None
    used = 0
    for i in range(len(parts) - 1, 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
            used = i
            break
        except ImportError:
            continue
    if obj is None:
        raise ValueError(f"set.{dotted}: no importable module in the path")
    for name in parts[used:-1]:
        obj = getattr(obj, name)
    if not hasattr(obj, parts[-1]):
        raise ValueError(f"set.{dotted}: attribute does not exist")
    return obj, parts[-1]


@contextlib.contextmanager
def applied_overrides(overrides: dict) -> Iterator[None]:
    """Set each dotted constant, restore every one afterwards (even on error)."""
    saved: list[tuple[object, str, object, bool]] = []
    try:
        for dotted, value in overrides.items():
            owner, attr = _resolve(dotted)
            in_dict = attr in getattr(owner, "__dict__", {})
            saved.append((owner, attr, getattr(owner, attr), in_dict))
            setattr(owner, attr, value)
        yield
    finally:
        for owner, attr, old, in_dict in reversed(saved):
            if in_dict:
                setattr(owner, attr, old)
            else:
                with contextlib.suppress(AttributeError):
                    delattr(owner, attr)


def build_engine(v: Variant) -> ParakeetTranscriber:
    """The shipped engine for a plain variant (load_model itself). For a
    model_dir or non-int8 variant, load_model has no hook for either, so the
    onnx-asr model is built here exactly as load_model builds it (same session
    options, same arena-shrink wrapper) and injected as eng._model."""
    eng = ParakeetTranscriber(auto_punctuate=True, cpu_threads=v.threads,
                              vad_gate=True, model_version=v.version)
    plain = not v.model_dir and v.quantization == "int8"
    if plain:
        if not model_files_present(version=v.version):
            raise SystemExit(f"[bench] parakeet {v.version} is not downloaded; "
                             "this bench never downloads")
        if not eng.load_model():
            raise SystemExit(f"[bench] {v.name}: load failed: {eng.last_load_error}")
        return eng
    import onnx_asr
    import onnxruntime as ort
    import asr_engine
    folder = v.model_dir or asr_engine.models_dir(v.version)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = v.threads
    opts.inter_op_num_threads = 1
    try:
        eng._model = onnx_asr.load_model(
            f"nemo-parakeet-tdt-0.6b-{v.version}", folder,
            quantization=None if v.quantization == "none" else "int8",
            sess_options=opts)
    except Exception as e:
        raise SystemExit(f"[bench] {v.name}: cannot load a {v.quantization} model "
                         f"from {folder}: {type(e).__name__}: {e}")
    asr_engine._shrink_arena_after_long_runs(eng._model, ort)
    return eng


def peak_memory_mb() -> float:
    """Peak working set of this process in MB (psutil if installed, else
    GetProcessMemoryInfo)."""
    try:
        import psutil
        return psutil.Process().memory_info().peak_wset / 1048576.0
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC),
                                               wintypes.DWORD]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc),
                                      pmc.cb):
            return pmc.PeakWorkingSetSize / 1048576.0
    except Exception:
        pass
    return float("nan")


# ---------------------------------------------------------------------------
# Truth-mode run
# ---------------------------------------------------------------------------

def run_clip(eng: ParakeetTranscriber, v: Variant, audio: np.ndarray,
             rate: int, conf_report: bool = False):
    """(text, decode seconds, finalize ms or None for batch)."""
    t0 = time.perf_counter()
    if v.path == "batch":
        conf = []
        text = (eng.transcribe(audio, rate, conf_out=conf) if conf_report
                else eng.transcribe(audio, rate)).strip()
        result = (text, time.perf_counter() - t0, None)
        return (*result, conf) if conf_report else result
    from stream_session import StreamingSession
    rec = StreamRecorder(audio, rate)
    sess = StreamingSession(rec, eng, auto_paragraphs=True, trim_silence=True)
    text, fin_ms = drive_stream(rec, sess)
    result = (text.strip(), time.perf_counter() - t0, fin_ms)
    return (*result, sess.confidence) if conf_report else result


def confidence_stats(ref: list[str], hyp: list[str], pairs: list,
                     lang: str = "en") -> Optional[dict]:
    words, values = [], []
    for word, value in pairs:
        expanded = normalise(word, lang)
        words.extend(expanded)
        values.extend([value] * len(expanded))
    if lang == "en":
        # The same whole-text step normalise() applies to the hypothesis.
        kept = _number_and_kept(words)
        words = [words[j] for j in kept]
        values = [values[j] for j in kept]
    if words != hyp or not values or any(v is None or not math.isfinite(float(v))
                                           for v in values):
        return None
    n, m = len(ref), len(hyp)
    d = np.zeros((n + 1, m + 1), dtype=np.int32)
    d[:, 0], d[0, :] = np.arange(n + 1), np.arange(m + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1,
                          d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    i, j, wrong = n, m, []
    while i or j:
        if i and j and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            if ref[i - 1] != hyp[j - 1]:
                wrong.append(float(values[j - 1]))
            i, j = i - 1, j - 1
        elif j and d[i, j] == d[i, j - 1] + 1:
            wrong.append(float(values[j - 1]))
            j -= 1
        else:
            i -= 1
    return {"words": len(values), "under_080": sum(v < .8 for v in values),
            "under_090": sum(v < .9 for v in values),
            "wrong_count": len(wrong), "wrong_sum": sum(wrong)}


def score_clip(clip: Clip, hyp: str, audio_s: float, decode_s: float,
               fin_ms: Optional[float], lang: str = "en",
               confidences: Optional[list] = None) -> dict:
    ref_w, hyp_w = normalise(clip.reference, lang), normalise(hyp, lang)
    s, d, i = align_counts(ref_w, hyp_w)
    row = {"id": clip.clip_id, "ref_words": len(ref_w), "errors": s + d + i,
            "sub": s, "del": d, "ins": i, "ref": clip.reference, "hyp": hyp,
            "audio_s": round(audio_s, 3), "decode_s": round(decode_s, 3),
            "finalize_ms": None if fin_ms is None else round(fin_ms, 1)}
    if clip.group:
        row["group"] = clip.group
    if clip.speaker:
        row["speaker"] = clip.speaker
    if confidences is not None:
        row["confidence"] = confidence_stats(ref_w, hyp_w, confidences, lang)
    return row


def summarise(rows: list[dict]) -> dict:
    words = sum(r["ref_words"] for r in rows)
    errs = sum(r["errors"] for r in rows)
    audio = sum(r["audio_s"] for r in rows)
    dec = sum(r["decode_s"] for r in rows)
    fins = [r["finalize_ms"] for r in rows if r["finalize_ms"] is not None]
    return {"clips": len(rows), "ref_words": words,
            "wer_pct": round(100.0 * errs / words, 3) if words else 0.0,
            "sub": sum(r["sub"] for r in rows), "del": sum(r["del"] for r in rows),
            "ins": sum(r["ins"] for r in rows),
            "audio_s": round(audio, 2), "decode_s": round(dec, 2),
            "rtf": round(dec / audio, 4) if audio else 0.0,
            "finalize_ms_median": round(float(np.median(fins)), 1) if fins else None,
            "finalize_ms_p95": round(float(np.percentile(fins, 95)), 1) if fins else None}


def top_disagreements(rows_a: dict, rows_b: dict, n: int = 20,
                      lang: str = "en") -> list[dict]:
    out = []
    for cid, ra in rows_a.items():
        rb = rows_b.get(cid)
        if rb is None:
            continue
        wa, wb = normalise(ra["hyp"], lang), normalise(rb["hyp"], lang)
        s, d, i = align_counts(wa, wb)
        if s + d + i:
            out.append({"id": cid, "differences": s + d + i, "ref": ra["ref"],
                        "hyp_a": ra["hyp"], "hyp_b": rb["hyp"]})
    out.sort(key=lambda x: (-x["differences"], x["id"]))
    return out[:n]


def report_dir() -> str:
    import data_paths
    d = os.path.join(data_paths.local_dir(), "bench")
    os.makedirs(d, exist_ok=True)
    return d


def truth_main(args) -> int:
    variants = [parse_variant(s) for s in (args.variant or ["shipped"])]
    names = [v.name for v in variants]
    if len(set(names)) != len(names):
        raise SystemExit("[bench] variant names must be unique")

    datasets: dict[str, list[Clip]] = {}
    for spec in args.dataset or []:
        if spec == "corrections":
            name, clips = "corrections", load_corrections()
            if not clips:
                print("[bench] corrections: no hand-corrected rows with stored "
                      "audio; skipping.")
                continue
        else:
            name, eq, path = spec.partition("=")
            if not eq or not os.path.isdir(path):
                raise SystemExit(f"[bench] --dataset {spec!r}: need NAME=PATH "
                                 "with an existing folder")
            clips = load_folder(path)
            if not clips:
                print(f"[bench] {name}: no clips found under {path}; skipping.")
                continue
        if args.join_seconds:
            clips = join_clips(clips, args.join_seconds)
        datasets[name] = select_clips(clips, args.limit)
    if not datasets:
        print("[bench] nothing to score (no usable dataset).")
        return 2
    print("[bench] " + ", ".join(f"{n}: {len(c)} clips" for n, c in datasets.items())
          + " | variants: " + ", ".join(names))

    results: dict[str, dict] = {}
    for v in variants:
        with applied_overrides(v.overrides):
            eng = build_engine(v)
            per_ds: dict[str, dict] = {}
            for dname, clips in datasets.items():
                rows = []
                for clip in clips:
                    audio, rate = prepare_audio(clip, v)
                    outcome = run_clip(eng, v, audio, rate, args.conf_report)
                    text, dec_s, fin_ms = outcome[:3]
                    confidences = outcome[3] if args.conf_report else None
                    rows.append(score_clip(clip, text, len(audio) / max(rate, 1),
                                           dec_s, fin_ms, args.lang, confidences))
                per_ds[dname] = {"summary": summarise(rows), "per_clip": rows}
            eng._model = None
            del eng
        gc.collect()  # free the model before the next variant loads its own
        results[v.name] ={"config": {"version": v.version, "model_dir": v.model_dir,
                                      "quantization": v.quantization,
                                      "threads": v.threads, "path": v.path,
                                      "speed": v.speed, "gain_db": v.gain_db,
                                      "noise_rms": v.noise_rms,
                                      "overrides": {k: repr(x) for k, x in v.overrides.items()}},
                           "datasets": per_ds,
                           "peak_memory_mb_after_variant": round(peak_memory_mb(), 1)}

    pairs: dict[str, dict] = {}
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            for dname in datasets:
                ra = {r["id"]: r for r in results[a]["datasets"][dname]["per_clip"]}
                rb = {r["id"]: r for r in results[b]["datasets"][dname]["per_clip"]}
                common = sorted(set(ra) & set(rb))
                boot = paired_bootstrap([ra[c]["errors"] for c in common],
                                        [rb[c]["errors"] for c in common],
                                        [ra[c]["ref_words"] for c in common],
                                        speakers=[ra[c].get("speaker", "") for c in common])
                boot["unit"] = "speakers" if any(ra[c].get("speaker") for c in common) else "clips"
                if boot["unit"] == "speakers":
                    # Same clips, two settings: the clip-level interval says
                    # whether the setting changed THIS data. Only the
                    # speaker-level one says whether it carries to new voices.
                    by_clip = paired_bootstrap([ra[c]["errors"] for c in common],
                                               [rb[c]["errors"] for c in common],
                                               [ra[c]["ref_words"] for c in common])
                    boot["by_clip"] = {k: by_clip[k] for k in
                                       ("clips", "lo", "hi", "excludes_zero", "too_few")}
                boot["top_disagreements"] = top_disagreements(ra, rb, lang=args.lang)
                pairs[f"{a} vs {b} | {dname}"] = boot

    print_table(results, pairs, args.conf_report)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = os.path.join(report_dir(), f"wer-{stamp}.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"created": stamp, "seed": SELECTION_SEED, "results": results,
                   "pairs": pairs}, fh, indent=1)
    print(f"[bench] report (holds dictated text, stays on this PC): {out}")
    return 0


def print_table(results: dict, pairs: dict, conf_report: bool = False) -> None:
    head = (f"{'variant':<14}{'dataset':<12}{'clips':>6}{'words':>7}{'WER%':>8}"
            f"{'S':>5}{'D':>5}{'I':>5}{'RTF':>8}{'fin med':>9}{'fin p95':>9}"
            f"{'peak MB':>9}")
    print("\n" + head)
    print("-" * len(head))
    for vname, res in results.items():
        for dname, d in res["datasets"].items():
            s = d["summary"]
            med = "-" if s["finalize_ms_median"] is None else f"{s['finalize_ms_median']:.0f}"
            p95 = "-" if s["finalize_ms_p95"] is None else f"{s['finalize_ms_p95']:.0f}"
            print(f"{vname[:13]:<14}{dname[:11]:<12}{s['clips']:>6}{s['ref_words']:>7}"
                  f"{s['wer_pct']:>8.2f}{s['sub']:>5}{s['del']:>5}{s['ins']:>5}"
                  f"{s['rtf']:>8.3f}{med:>9}{p95:>9}"
                  f"{res['peak_memory_mb_after_variant']:>9.0f}")
    print("(fin = finalize() alone in ms, stream path only; peak MB is the "
          "process peak so far, so it only ever rises)")
    for vname, res in results.items():
        config = res["config"]
        stress = config.get("speed", 1) != 1 or config.get("gain_db", 0) != 0 or config.get("noise_rms", 0) != 0
        if stress:
            print(f"  {vname}: stress test, speed={config['speed']}, "
                  f"gain_db={config['gain_db']}, noise_rms={config['noise_rms']}."
                  + (" Sped-up read speech is not proof about natural fast speech."
                     if config.get("speed", 1) != 1 else ""))
    if any(row.get("group") for res in results.values() for ds in res["datasets"].values()
           for row in ds["per_clip"]):
        print("\nWER by group:")
        print(f"  {'variant':<14}{'dataset':<12}{'group':<20}{'words':>7}{'errors':>8}{'WER%':>8}")
        for vname, res in results.items():
            for dname, ds in res["datasets"].items():
                groups: dict[str, list[dict]] = {}
                for row in ds["per_clip"]:
                    groups.setdefault(row.get("group") or "(unlabelled)", []).append(row)
                for group, rows in groups.items():
                    words = sum(r["ref_words"] for r in rows)
                    errors = sum(r["errors"] for r in rows)
                    pct = 100 * errors / words if words else 0
                    print(f"  {vname[:13]:<14}{dname[:11]:<12}{group[:19]:<20}"
                          f"{words:>7}{errors:>8}{pct:>8.2f}")
    if conf_report:
        print("\nWord confidence:")
        for vname, res in results.items():
            rows = [r for ds in res["datasets"].values() for r in ds["per_clip"]]
            available = [r["confidence"] for r in rows if r.get("confidence")]
            if not available:
                print(f"  {vname}: confidence unavailable")
                continue
            words = sum(c["words"] for c in available)
            wrong = sum(c["wrong_count"] for c in available)
            mean = sum(c["wrong_sum"] for c in available) / wrong if wrong else None
            print(f"  {vname}: under 0.80 {sum(c['under_080'] for c in available) / words:.1%}, "
                  f"under 0.90 {sum(c['under_090'] for c in available) / words:.1%}, "
                  f"substituted or inserted mean {mean:.3f}" if mean is not None else
                  f"  {vname}: under 0.80 {sum(c['under_080'] for c in available) / words:.1%}, "
                  f"under 0.90 {sum(c['under_090'] for c in available) / words:.1%}, "
                  "no substituted or inserted words")
            if len(available) != len(rows):
                print(f"  {vname}: confidence unavailable for {len(rows) - len(available)} clips")
    if pairs:
        print("\nPaired bootstrap, WER(first) - WER(second), points, 95% interval:")
        for key, p in pairs.items():
            verdict = "excludes zero" if p["excludes_zero"] else "includes zero (noise)"
            if p.get("too_few"):
                verdict = f"too few to judge (under {MIN_BOOTSTRAP_UNITS})"
            print(f"  {key}: {p['diff_pts']:+.2f} [{p['lo']:+.2f}, {p['hi']:+.2f}] "
                  f"over {p['clips']} {p.get('unit', 'clips')}: {verdict}")
            c = p.get("by_clip")
            if c:
                same = ("too few to judge" if c["too_few"] else
                        "excludes zero" if c["excludes_zero"] else "includes zero (noise)")
                print(f"      on these same {c['clips']} clips: "
                      f"[{c['lo']:+.2f}, {c['hi']:+.2f}] {same}")


# ---------------------------------------------------------------------------
# Consistency mode (original behaviour)
# ---------------------------------------------------------------------------

def consistency_main(args) -> None:
    refs = load_references()
    clips = collect_clips(args.limit)
    if not clips:
        raise SystemExit("[bench] no stored WAVs found")
    print(f"[bench] {len(clips)} clips, {len(refs)} reference transcripts, "
          f"versions: {', '.join(args.versions)}")

    results: dict[str, dict[str, str]] = {v: {} for v in args.versions}
    times: dict[str, float] = {}
    for ver in args.versions:
        eng = load_engine(ver)
        t0 = time.time()
        for key, path in clips:
            audio, rate = audio_store.read(path)
            results[ver][key] = eng.transcribe(audio, rate).strip()
        times[ver] = time.time() - t0
        del eng

    # Per-version consistency vs the history reference
    for ver in args.versions:
        scored = []
        for key, _ in clips:
            if key in refs and results[ver].get(key):
                scored.append(wer(norm_words(refs[key]),
                                  norm_words(results[ver][key])))
        if scored:
            print(f"\n[bench] {ver}: mean WER vs history reference "
                  f"{sum(scored) / len(scored):.3f} over {len(scored)} clips "
                  f"(transcribe time {times[ver]:.0f}s)")

    # Pairwise divergence + optional judge
    if len(args.versions) == 2:
        va, vb = args.versions
        wins = {va: 0, vb: 0, "tie": 0}
        judged = 0
        total_tokens = 0
        print(f"\n[bench] divergent clips ({va} vs {vb}):")
        for key, _ in clips:
            ta, tb = results[va].get(key, ""), results[vb].get(key, "")
            if not ta or not tb:
                continue
            d = wer(norm_words(ta), norm_words(tb))
            if d < 0.05:
                continue
            print(f"  {key}  divergence {d:.2f}")
            print(f"    {va}: {ta[:110]}")
            print(f"    {vb}: {tb[:110]}")
            if args.judge:
                winner, usage = judge_pair(ta, tb, va, vb)
                judged += 1
                total_tokens += int(usage.get("total_tokens") or 0)
                if winner in wins:
                    wins[winner] += 1
                print(f"    judge: {winner}")
        if args.judge and judged:
            print(f"\n[bench] judge verdicts over {judged} divergent clips: "
                  f"{va}={wins[va]}  {vb}={wins[vb]}  tie={wins['tie']}  "
                  f"({JUDGE_MODEL}, ~{total_tokens} tokens)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--versions", nargs="+", default=["v2"])
    ap.add_argument("--limit", type=int, default=0,
                    help="max clips (0 = all); per dataset in truth mode")
    ap.add_argument("--judge", action="store_true",
                    help="LLM-judge divergent pairs (needs OPENROUTER_API_KEY)")
    ap.add_argument("--dataset", action="append", metavar="NAME=PATH",
                    help="truth set (repeatable); 'corrections' is built in")
    ap.add_argument("--variant", action="append", metavar="NAME[:key=value,...]",
                    help="engine/pipeline variant (repeatable)")
    ap.add_argument("--join-seconds", type=float, default=0,
                    help="join clips within each speaker until at least N seconds")
    ap.add_argument("--lang", default="en", help="language for text normalisation")
    ap.add_argument("--conf-report", action="store_true",
                    help="report word confidence when the engine provides it")
    args = ap.parse_args()
    if not math.isfinite(args.join_seconds) or args.join_seconds < 0:
        ap.error("--join-seconds must be zero or a positive number")
    if args.dataset or args.variant:
        if not args.dataset:
            args.dataset = ["corrections"]
        return truth_main(args)
    consistency_main(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
