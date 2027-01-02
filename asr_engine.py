"""
Parakeet ASR engine — near-instant, high-accuracy English transcription on CPU.

Wraps NVIDIA Parakeet TDT 0.6b v2 (int8 ONNX) via the pure-Python `onnx-asr`
package (deps: numpy + onnxruntime, both already shipped). On this class of
desktop CPU it transcribes ~20x realtime with punctuation and capitalisation
built in, and — unlike Whisper — its cost scales with audio length (no 30s
encoder padding), so short tails transcribe in ~0.1-0.3s.

Model files (~660 MB) are downloaded once to %LOCALAPPDATA%\\BrightLink Echo\\models
using plain HTTPS downloads with atomic renames. The HuggingFace cache is NOT
used: hf_hub's symlink-based cache raises WinError 1314 on stock Windows
(no Developer Mode), which would kill the engine on most installs.

If anything fails (download, load, inference) the app silently falls back to
the faster-whisper pipeline — this engine is strictly additive.
"""

import brand
import data_paths
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

import numpy as np

import hallucination
import disfluency
import sentence_end
import voice_filter


_MODEL_SAMPLE_RATE = 16000

# Model version: "v2" (English, shipped default) or "v3" (multilingual). For
# English v2 is the more accurate of the two: 6.05% average WER on the Open ASR
# leaderboard against v3's 6.34% (both model cards, checked 2026-09-29); v3
# trades some English accuracy for 25 languages. Same file layout on the
# istupakov HF repos, and onnx-asr >= 0.11 knows both names natively.
DEFAULT_MODEL_VERSION = "v2"

# Every install must run the SAME model. "resolve/main" is whatever the repo
# owner last pushed, so the shipped version is pinned to a commit and each file
# to its size and SHA-256 (from the HF API, and matching a working install
# byte for byte on 2026-09-29). The model files in this commit are unchanged
# since the 2025-05-06 upload; the newest commit only edited the README.
# v3: the model files have not changed since the 2025-08-16 upload; the newest
# commit (2026-02-17) only edited the README. Sizes and SHA-256 read from the
# HF API (revision endpoint, blobs=true) on 2026-11-06; config.json and
# vocab.txt are not LFS files, so their hashes come from downloading them at
# this revision.
_PINNED_REVISION = {
    "v2": "0bbb45a3365852604aef28b538a8f066f4ccaa85",
    "v3": "8f23f0c03c8761650bdb5b40aaf3e40d2c15f1ce",
}
_PINNED_FILES = {
    "v2": {
        "encoder-model.int8.onnx": (
            652_184_014,
            "3e0581fda6ab843888b51e56d7ee78b6d5bc3237ec113af1f732d1d5286aa155"),
        "decoder_joint-model.int8.onnx": (
            8_998_286,
            "a449f49acd68979d418651dd2dcb737cc0f1bf0225e009e29ee326354edbf7d3"),
        "vocab.txt": (
            9_384,
            "ec182b70dd42113aff6c5372c75cac58c952443eb22322f57bbd7f53977d497d"),
        "config.json": (
            97,
            "666903c76b9798caf2c210afd4f6cd60b08a8dbf9800ec8d7a3bc0d2148ac466"),
    },
    "v3": {
        "encoder-model.int8.onnx": (
            652_183_999,
            "6139d2fa7e1b086097b277c7149725edbab89cc7c7ae64b23c741be4055aff09"),
        "decoder_joint-model.int8.onnx": (
            18_202_004,
            "eea7483ee3d1a30375daedc8ed83e3960c91b098812127a0d99d1c8977667a70"),
        "vocab.txt": (
            93_939,
            "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d"),
        "config.json": (
            97,
            "666903c76b9798caf2c210afd4f6cd60b08a8dbf9800ec8d7a3bc0d2148ac466"),
    },
}
_VERIFIED_MARKER = ".verified.json"


def _hf_base(version: str = DEFAULT_MODEL_VERSION) -> str:
    rev = _PINNED_REVISION.get(version, "main")
    return (f"https://huggingface.co/istupakov/parakeet-tdt-0.6b-{version}-onnx"
            f"/resolve/{rev}")


# Our own copy of the pinned files, byte for byte (same SHA-256s), as assets
# of a GitHub release on Echo's repo. Tried first: on 2026-12-20 the uploader
# rewrote the HuggingFace repo's history, the pinned revision went 404 and no
# new install could fetch the model (the 1.8.63 release failed its download
# step). The release is a pre-release, never "latest", so the updater (which
# reads releases/latest) never sees it. HuggingFace stays as the fallback.
_MIRROR_TAG = {"v2": "speech-model-parakeet-v2"}


def _download_bases(version: str = DEFAULT_MODEL_VERSION) -> list:
    """Where to fetch the model from, in order. Every source is checked
    against the same pinned size and SHA-256, so the source never changes
    which bytes are installed."""
    bases = []
    tag = _MIRROR_TAG.get(version)
    if tag:
        bases.append(f"https://github.com/{brand.GITHUB_REPO}/releases/download/{tag}")
    bases.append(_hf_base(version))
    return bases


# name -> minimum sane size in bytes. A pinned version checks the exact size
# instead; this floor only applies to a version with no pin.
_MODEL_FILES = {
    "encoder-model.int8.onnx": 600_000_000,
    "decoder_joint-model.int8.onnx": 5_000_000,
    "vocab.txt": 1_000,
    "config.json": 50,
}

_TOTAL_DOWNLOAD_BYTES = 680_000_000  # rough, for progress reporting


def models_dir(version: str = DEFAULT_MODEL_VERSION) -> str:
    return os.path.join(data_paths.local_dir(), "models",
                        f"parakeet-tdt-0.6b-{version}-onnx")


def _size_ok(path: str, name: str, version: str) -> bool:
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    pinned = _PINNED_FILES.get(version, {}).get(name)
    return size == pinned[0] if pinned else size >= _MODEL_FILES[name]


def model_files_present(directory: Optional[str] = None,
                        version: str = DEFAULT_MODEL_VERSION) -> bool:
    """Cheap presence check (sizes only). verify_model_files() is the one that
    reads the bytes."""
    d = directory or models_dir(version)
    return all(_size_ok(os.path.join(d, name), name, version)
               for name in _MODEL_FILES)


def _sha256(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def verify_model_files(directory: Optional[str] = None,
                       version: str = DEFAULT_MODEL_VERSION) -> bool:
    """True when every file of a pinned version matches its SHA-256.

    A file that does not match is DELETED, so the next download_model()
    fetches it again rather than loading a model that is not the one this
    build was tested with. Hashing 650 MB takes about a second, so a file that
    passed is recorded in a marker keyed on its size and mtime and not read
    again until it changes. An unpinned version has nothing to compare
    against and passes on presence alone."""
    import json
    d = directory or models_dir(version)
    pinned = _PINNED_FILES.get(version)
    if not pinned:
        return model_files_present(d, version)
    marker_path = os.path.join(d, _VERIFIED_MARKER)
    try:
        with open(marker_path, encoding="utf-8") as f:
            marker = json.load(f)
    except (OSError, ValueError):
        marker = {}
    ok, changed = True, False
    for name, (size, digest) in pinned.items():
        p = os.path.join(d, name)
        try:
            st = os.stat(p)
        except OSError:
            ok = False
            continue
        stamp = [st.st_size, st.st_mtime_ns, digest]
        if marker.get(name) == stamp:
            continue
        if st.st_size == size and _sha256(p) == digest:
            marker[name] = stamp
            changed = True
            continue
        print(f"[ParakeetEngine] {name} does not match the pinned model — "
              f"removing it so it is downloaded again")
        marker.pop(name, None)
        changed = True
        ok = False
        try:
            os.remove(p)
        except OSError:
            pass
    if changed:
        try:
            with open(marker_path, "w", encoding="utf-8") as f:
                json.dump(marker, f)
        except OSError:
            pass
    return ok


def download_model(
    progress: Optional[Callable[[float, str], None]] = None,
    directory: Optional[str] = None,
    version: str = DEFAULT_MODEL_VERSION,
    error_out: Optional[list] = None,
) -> bool:
    """Download the Parakeet model files. Returns True on success.

    progress(fraction 0..1, message) is called from the downloading thread.
    error_out, when given, receives the failure's text so the caller can
    report why the engine is missing.
    Partial downloads go to .part files and are atomically renamed, so an
    interrupted download never leaves a truncated file that passes the
    size check. A .part left by an interrupted attempt is RESUMED with an
    HTTP Range request, so a flaky connection makes progress across retries
    instead of restarting 650 MB each time. A pinned file is only renamed into
    place once its SHA-256 matches; a mismatch discards it.
    """
    d = directory or models_dir(version)
    os.makedirs(d, exist_ok=True)
    pinned = _PINNED_FILES.get(version, {})
    done_bytes = 0
    try:
        for name in _MODEL_FILES:
            dest = os.path.join(d, name)
            if _size_ok(dest, name, version):
                done_bytes += os.path.getsize(dest)
                continue
            tmp = dest + ".part"
            want = pinned[name][0] if name in pinned else 0
            bases = _download_bases(version)
            for i, base in enumerate(bases):
                last = i == len(bases) - 1
                have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
                if want and have > want:
                    have = 0  # a .part longer than the file is junk
                if want and have == want:
                    break  # finished last time, only the hash check was pending
                headers = {"User-Agent": brand.HTTP_USER_AGENT}
                if have and (not want or have < want):
                    headers["Range"] = f"bytes={have}-"
                req = urllib.request.Request(f"{base}/{name}", headers=headers)
                start_bytes = done_bytes
                try:
                    try:
                        resp_cm = urllib.request.urlopen(req, timeout=60)
                    except urllib.error.HTTPError as e:
                        if e.code == 416 and have:
                            # The server will not resume this .part: drop it
                            # so the next attempt starts clean instead of
                            # failing the same way forever.
                            os.remove(tmp)
                        raise
                    with resp_cm as resp:
                        # 206 = the server honoured the Range; anything else
                        # is the whole file, so start the .part again.
                        resumed = have and getattr(resp, "status", 200) == 206
                        if resumed:
                            done_bytes += have
                        with open(tmp, "ab" if resumed else "wb") as f:
                            while True:
                                chunk = resp.read(1024 * 512)
                                if not chunk:
                                    break
                                f.write(chunk)
                                done_bytes += len(chunk)
                                if progress:
                                    frac = min(0.99, done_bytes / _TOTAL_DOWNLOAD_BYTES)
                                    progress(frac, f"Downloading speech model… {done_bytes // 1_000_000} MB")
                    if want and os.path.getsize(tmp) != want and not last:
                        # A source that ended early (or sent the wrong file)
                        # gets no more turns: the next one resumes or restarts.
                        raise IOError(f"{name} from this source ended at "
                                      f"{os.path.getsize(tmp)} of {want} bytes")
                    if want and not last and _sha256(tmp) != pinned[name][1]:
                        os.remove(tmp)
                        raise IOError(f"{name} from this source failed its SHA-256 check")
                    break
                except Exception as e:
                    if last:
                        raise
                    # This source failed: the next one carries on from the
                    # .part (same bytes everywhere, checked by hash below).
                    print(f"[ParakeetEngine] {name} from {base} failed ({e}); "
                          f"trying the next source")
                    done_bytes = start_bytes
            got = os.path.getsize(tmp)
            if want:
                if got < want:
                    raise IOError(f"{name} download truncated ({got} of {want} bytes)")
                if got != want or _sha256(tmp) != pinned[name][1]:
                    os.remove(tmp)
                    raise IOError(f"{name} failed its SHA-256 check — discarded")
            elif got < _MODEL_FILES[name]:
                raise IOError(f"{name} download truncated ({got} bytes)")
            os.replace(tmp, dest)
        if progress:
            progress(1.0, "Speech model ready")
        return True
    except Exception as e:
        print(f"[ParakeetEngine] Model download failed: {e}")
        if error_out is not None:
            error_out.append(f"{type(e).__name__}: {e}"[:300])
        if progress:
            progress(0.0, "Speech model download failed — using the backup engine")
        return False


# Coordinating conjunctions: after a full stop in dictated speech these are
# almost always a pause artefact, not a real new sentence ("I did it. And then"
# was one thought said with a breath in the middle). "Because"/"That"/"Which"
# are deliberately excluded — they legitimately open sentences.
_PAUSE_CONJUNCTIONS = ("And", "But", "So", "Or", "Nor", "Yet")
_CONJ_AFTER_STOP = re.compile(
    r"\.\s+(" + "|".join(_PAUSE_CONJUNCTIONS) + r")\b"
)
# A full stop followed by a lowercase word: no English sentence starts
# lowercase, so the stop is a pause the model mis-heard as a boundary
# ("would actually be. inserted"). Require >=2 letters before the stop so
# single-letter abbreviations (i.e., e.g., a.m.) are left alone. A number or
# percentage is also a valid left-hand side ("set up 100%. correctly") — the
# original [a-z]{2,} could never match one, so those survived untouched.
_STOP_BEFORE_LOWER = re.compile(r"([a-z]{2,}|\d+%?)\.\s+([a-z])")

# A "sentence" that is nothing but a single -ly adverb is always a pause
# artefact, never intentional: "…is set up 100%. Correctly." is one thought the
# speaker paused in the middle of. Measured on 200 real dictations — this shape
# occurs and is wrong every time it occurs.
#
# The adverb must be the WHOLE sentence. "Obviously, we should ask" is a
# perfectly normal sentence opener, so an adverb followed by a comma or by more
# words is left alone; only the standalone case is merged back.
_LONE_ADVERB_SENTENCE = re.compile(r"\.\s+([A-Z][a-z]+ly)\s*([.!?])")


def fix_pause_punctuation(text: str) -> str:
    """Remove the sentence breaks Parakeet stamps at mid-sentence pauses.

    Only the two unambiguous cases are touched, so a real sentence boundary is
    never merged:
      * ". <lowercase>"  -> " <lowercase>"     (a stop can't precede lowercase)
      * ". And/But/So/…" -> ", and/but/so/…"   (coordinating conj. after a stop)

    Capitalised non-conjunction artefacts (". Name", ". That") are left for the
    LLM correction pass, which can read the context. Punctuation is only ever
    downgraded, never invented, and no words change."""
    if not text:
        return text
    # ". Correctly." -> " correctly.": a one-word adverb sentence is a pause the
    # model stamped as a boundary. Runs FIRST because it needs the adverb's own
    # terminator to identify the shape: the conjunction rule below rewrites
    # ". And" to ", and", which would replace that terminator with a comma and
    # leave "100%. Correctly, and then…" unfixable.
    text = _LONE_ADVERB_SENTENCE.sub(
        lambda m: " " + m.group(1).lower() + m.group(2), text)
    # ". And" -> ", and": a comma is the correct join for a clause continuation.
    text = _CONJ_AFTER_STOP.sub(lambda m: ", " + m.group(1).lower(), text)
    # ". inserted" -> " inserted": drop the spurious stop, keep the word.
    text = _STOP_BEFORE_LOWER.sub(r"\1 \2", text)
    # Tidy any artefacts a drop left behind (", ." / " ,." / doubled spaces).
    text = re.sub(r"\s+,\s*\.", ".", text)
    text = re.sub(r",\s*\.", ".", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


# A whole-clip pass (History Retry, a long clip that was not streamed) grows
# ONNX Runtime's CPU arena to that clip's size, and the arena never hands it
# back: one 229 s pass kept ~400 MB for the rest of the session (measured
# 2026-10-01). Encoder runs longer than this many feature frames (10 ms each)
# shrink the arena as they finish. Streamed dictation commits at most ~18 s
# per chunk, so it never reaches the threshold and keeps its speed. Turning
# the arena off altogether was measured 30-50% slower: never do that.
_ARENA_SHRINK_FRAMES = 3000


class _ArenaShrinkingSession:
    """Stands in for onnx_asr's encoder session: adds ORT's arena-shrink run
    option to long runs and forwards everything else unchanged."""

    def __init__(self, session, shrink_options, threshold: int):
        self._session = session
        self._shrink = shrink_options
        self._threshold = threshold

    def __getattr__(self, name):
        return getattr(self._session, name)

    def run(self, output_names, input_feed, run_options=None):
        if run_options is None:
            try:
                frames = int(input_feed["audio_signal"].shape[-1])
            except Exception:
                frames = 0
            if frames > self._threshold:
                run_options = self._shrink
        return self._session.run(output_names, input_feed, run_options)


def _shrink_arena_after_long_runs(model, ort) -> None:
    """Wrap the loaded model's encoder session. Reaches into onnx_asr's
    private attributes (version pinned by constraints.txt); if they move,
    transcription is untouched and only the memory give-back is lost."""
    try:
        asr = model.asr
        encoder = asr._encoder
        if not isinstance(encoder, ort.InferenceSession):
            raise TypeError(type(encoder).__name__)
        opts = ort.RunOptions()
        opts.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
        asr._encoder = _ArenaShrinkingSession(encoder, opts, _ARENA_SHRINK_FRAMES)
    except Exception as e:
        print(f"[ParakeetEngine] Arena shrink not set up ({e}).")


class ParakeetTranscriber:
    """Drop-in fast transcriber with the same call surface as Transcriber.

    Parakeet has no initial_prompt/hotwords support, so context_words is
    ignored and hotwords_str is applied as a conservative post-pass: exact
    case-insensitive whole-word matches of custom-vocabulary terms are
    replaced with the user's canonical casing (e.g. "ftc" -> "FTC").
    """

    # Class-level default so an instance built without __init__ (tests build
    # polish()-only doubles that way) still has a valid mode.
    end_punctuation = "always"
    last_used = 0.0  # time.monotonic() of the newest decode, real or keep-warm

    def __init__(self, auto_punctuate: bool = True, cpu_threads: int = 4,
                 vad_gate: bool = True,
                 model_version: str = DEFAULT_MODEL_VERSION,
                 end_punctuation: str = "always"):
        self.auto_punctuate = auto_punctuate
        # "smart" | "always" | "never" — see sentence_end. Defaults to the
        # pre-1.6.75 "always" so a bare ParakeetTranscriber() behaves as it did;
        # the app passes the user's configured mode.
        self.end_punctuation = end_punctuation
        self._cpu_threads = cpu_threads
        self._vad_gate = vad_gate
        self._vad_failed = False
        self._model = None
        self._model_version = model_version
        self._load_lock = threading.Lock()
        self._transcribe_lock = threading.Lock()
        self._load_failed = False
        # Text of the last load failure, for speech_health to classify (empty
        # when never attempted or last attempt succeeded). A runtime string
        # (DLL/module names), never user speech.
        self.last_load_error = ""
        # Timestamped/log-prob adapter, built on first use. Strictly additive:
        # if this onnx-asr build has no with_timestamps(), the flag latches and
        # every later call takes the plain text path unchanged.
        self._ts_model = None
        self._ts_failed = False
        # In-engine name bias (decode_boost.py): the reviewed terms in play
        # and the matcher built from them on first use. Empty = off, and the
        # decode is then exactly the one that shipped without it.
        self._boost_terms: tuple = ()
        self._booster = None
        self._boost_installed = False

    def set_boost_terms(self, terms) -> None:
        """The human-reviewed names the decoder may lean towards (the user's
        own vocabulary; never the CRM set, see decode_boost.py). Cheap to call
        on every dictation: nothing is rebuilt unless the list changed."""
        new = tuple(t.strip() for t in (terms or ()) if t and t.strip())
        if new != self._boost_terms:
            self._boost_terms = new
            self._booster = None
        if new:
            self._install_boost()

    def _install_boost(self) -> None:
        """Hook the name bias into the loaded model, once, and only when there
        are terms to lean towards: with the feature off the model's decode
        step is never wrapped at all. Any failure leaves dictation as it was."""
        if self._boost_installed or self._model is None:
            return
        self._boost_installed = True
        try:
            import decode_boost
            if not decode_boost.install(self._model.asr, self._name_booster):
                print("[ParakeetEngine] Name bias not available on this model "
                      "build; dictation is unchanged.")
        except Exception as e:
            print(f"[ParakeetEngine] Name bias not installed ({e}); "
                  f"dictation is unchanged.")

    def _name_booster(self):
        if not self._boost_terms:
            return None
        booster = self._booster
        if booster is None:
            import decode_boost
            asr = self._model.asr
            booster = self._booster = decode_boost.Booster(
                asr._vocab, asr._blank_idx, self._boost_terms)
        return booster

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def is_available(self) -> bool:
        """True once loaded, or loadable without a download."""
        return self._model is not None or (
            not self._load_failed and model_files_present(version=self._model_version)
        )

    def reset_load_failure(self) -> None:
        """Let load_model try again once the model files have been downloaded
        afresh. A failed load latches so a broken install does not retry on
        every press; the app clears it only after repairing the files."""
        with self._load_lock:
            self._load_failed = False
            self.last_load_error = ""

    def load_model(self) -> bool:
        """Load the model if the files are present. Never downloads (call
        download_model() from a UI-aware thread for that). Returns success."""
        with self._load_lock:
            if self._model is not None:
                return True
            if self._load_failed:
                return False
            if not model_files_present(version=self._model_version):
                return False
            try:
                import onnxruntime as ort
                import onnx_asr

                # int8 transducer decode is memory-bound: ~4 threads is the
                # sweet spot on desktop CPUs (measured faster than 8 here).
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self._cpu_threads
                opts.inter_op_num_threads = 1
                ver = self._model_version
                print(f"[ParakeetEngine] Loading parakeet-tdt-0.6b-{ver} int8…")
                self._model = onnx_asr.load_model(
                    f"nemo-parakeet-tdt-0.6b-{ver}",
                    models_dir(ver),
                    quantization="int8",
                    sess_options=opts,
                )
                _shrink_arena_after_long_runs(self._model, ort)
                self._boost_installed = False
                if self._boost_terms:
                    self._install_boost()
                print("[ParakeetEngine] Model ready.")
                self.last_load_error = ""
                return True
            except Exception as e:
                print(f"[ParakeetEngine] Load failed ({e}) — falling back to Whisper.")
                self.last_load_error = f"{type(e).__name__}: {e}"
                self._load_failed = True
                self._model = None
                return False

    def transcribe(
        self, audio: np.ndarray, sample_rate: int = 16000, blocking: bool = True,
        context_words: str = "", hotwords_str: str = "", finalize_text: bool = True,
        conf_out: Optional[list] = None,
        voice_spans: Optional[list] = None,
        context: Optional[tuple] = None,
    ) -> str:
        """context: (lead, trail) sample counts at the two ends of THIS audio
        that are there only so the model hears what came before and after.
        Words that start in them are left out of the text and of conf_out.
        A piece cut from run-on speech loses words at both edges when it is
        decoded alone ("for each" came back "Freach" until the two words
        before it were in the audio); the streaming session passes the second
        either side of a committed chunk. Without word timings the piece is
        decoded alone, exactly as before. None runs the path that shipped
        before it.

        voice_spans: sample ranges of THIS audio that voice isolation
        already found to be someone else (voice_filter.VoiceTrack, judged
        while the user was still talking). They are cut inside the speech gate
        in the same single decode, so they cost nothing at stop. None or empty
        runs exactly the path that shipped before voice isolation.

        conf_out, when given, is a list the engine APPENDS (word, confidence)
        pairs to, in spoken order — the decoder's own per-token probabilities,
        used by phrase_learning to decide what it may learn from and what it
        may rewrite. Only call sites whose text is KEPT should pass one: the
        caption preview throws its hypotheses away, and folding those in would
        put the same words in the list twice and lose the alignment.

        finalize_text=False skips the forced leading-capital / trailing-period
        polish — used by the streaming session for mid-dictation chunks, which
        may start or end mid-sentence. The session applies polish() once on the
        fully joined text instead."""
        if self._model is None:
            if not self.load_model():
                return ""
        if audio is None or len(audio) == 0:
            return ""

        if audio.ndim > 1:
            audio = audio.flatten()
        audio = audio.astype(np.float32, copy=False)
        # Silence floor: digital zeros / dead-mic hum must never reach the
        # model — on ultra-short constant input the int8 transducer can emit a
        # confident hallucinated word ("Yeah.") instead of nothing. Real
        # speech, even whisper-quiet, peaks well above this.
        if float(np.max(np.abs(audio))) < 0.001:
            return ""
        keep = None
        if context and not voice_spans:
            lead, trail = (max(0, int(c)) for c in context)
            if lead + trail and lead + trail < len(audio):
                # Where the piece itself sits, as a share of the audio: the
                # same after a resample.
                keep = [lead / len(audio), (len(audio) - trail) / len(audio)]
        if sample_rate and sample_rate != _MODEL_SAMPLE_RATE:
            audio = self._resample(audio, sample_rate, _MODEL_SAMPLE_RATE)
        if keep is not None:
            keep = [int(round(k * len(audio))) for k in keep]

        acquired = self._transcribe_lock.acquire(blocking=blocking)
        if not acquired:
            return ""
        self.last_used = time.monotonic()
        try:
            self.last_voice_cut_s = 0.0
            self.last_edges = None
            # VAD gate inside the lock so non-blocking caption ticks that bail
            # out above never pay for it.
            if self._vad_gate:
                if voice_spans:
                    audio = self._vad_clip(audio, voice_spans)
                    if self._voice_cut_applied:
                        self.last_voice_cut_s = sum(
                            e - s for s, e in voice_spans) / _MODEL_SAMPLE_RATE
                elif keep is not None:
                    audio = self._vad_clip(audio, marks=keep)
                else:
                    audio = self._vad_clip(audio)
                if audio is None:
                    return ""  # no speech anywhere in the clip
            # Without context these are the calls that shipped before it.
            if keep is not None:
                text = self._recognize_long(audio, conf_out, keep)
            else:
                text = self._recognize_long(audio, conf_out)
        except Exception as e:
            print(f"[ParakeetEngine] Inference error: {e}")
            return ""
        finally:
            self._transcribe_lock.release()

        text = self._post_process(text, hotwords_str)
        return self.polish(text) if finalize_text else text

    def keep_warm(self) -> Optional[int]:
        """Run a throwaway decode over a second of quiet noise, so the model's
        pages are in memory when the next dictation needs them. Windows pages an
        idle process's memory out when RAM is tight, and the next real decode
        then pays for it: measured 4.7-5.9 s instead of 1.5 s for a 13.6 s clip.
        Returns the milliseconds taken, or None when it did nothing (not loaded,
        or a real decode holds the lock, which keeps the pages warm anyway).
        The result is thrown away and never reaches the user."""
        if self._model is None or not self._transcribe_lock.acquire(blocking=False):
            return None
        started = time.perf_counter()
        try:
            noise = np.random.default_rng(0).normal(
                0.0, 0.01, _MODEL_SAMPLE_RATE).astype(np.float32)
            if self._vad_gate and not self._vad_failed:
                self._vad_clip(noise)
            self._model.recognize(noise)
            return int((time.perf_counter() - started) * 1000)
        except Exception as e:
            print(f"[ParakeetEngine] Keep-warm pass failed: {e}")
            return None
        finally:
            self.last_used = time.monotonic()
            self._transcribe_lock.release()

    # -- internals ----------------------------------------------------------

    # VAD gate — the whisper fallback filters non-speech through Silero VAD
    # (vad_filter=True) but Parakeet received the raw capture: steady background
    # noise (TV, traffic, machinery) sails over the peak floor above and the
    # transducer decodes it into a confident, fluent sentence the user never
    # said. Reuse faster-whisper's bundled Silero model so only speech regions
    # reach the model; noise-only clips transcribe to nothing at all.
    # threshold 0.40 is more permissive than the whisper path's 0.45 — quiet
    # real speech must survive the gate; pad 200ms protects word onsets.
    _VAD_OPTS = dict(threshold=0.40, min_speech_duration_ms=50,
                     min_silence_duration_ms=400, speech_pad_ms=200)
    _VAD_JOIN_GAP = 0.15      # silence re-inserted between spliced speech chunks
    # Never let the gate eat the START or the END of what the user said. Silero
    # decides where speech BEGINS from its own confidence curve, and a quiet
    # first word ("Can you…", "I…") routinely falls under threshold 0.40 — so
    # the gate cut it out and the model never saw it. Measured on Ryan's own
    # stored dictations: with the gate on, "Can you give me a prompt…" came back
    # as "Give me a prompt…" and "I haven't had…" as "Haven't had…"; with the
    # gate off both were complete. speech_pad_ms=200 does not help, because it
    # pads a region Silero has already placed after the missed word.
    #
    # So the first region is extended BACK and the last region FORWARD by this
    # much before splicing. The gate keeps doing its real job — a clip with no
    # speech anywhere still returns None, and long noise-only stretches in the
    # MIDDLE are still cut out — but the edges, which is exactly where the
    # user's own words live, are never trimmed.
    #
    # 3.0s, not 1.0s: measured against a real far-field dictation of Ryan's that
    # peaks at 0.030, where Silero placed its first region 1.9s after he
    # actually started talking. A 1.0s margin still cut "I haven't had" off the
    # front there and the clip came back as "Contacts that scraped this week".
    # The bound only ever costs the transducer a few seconds of the room the
    # user was already sitting in, and the gate's real protections are
    # untouched: a clip with no speech at all still returns None, so a
    # noise-only recording can never reach the model through this path.
    _VAD_EDGE_KEEP = 3.0

    last_voice_cut_s = 0.0   # seconds of someone else cut from the last clip
    _voice_cut_applied = False
    last_edges: Optional[dict] = None  # the last context decode's neighbours
                                       # (see _recognize_piece); None otherwise

    def _vad_clip(self, audio: np.ndarray,
                  others: Optional[list] = None,
                  marks: Optional[list] = None) -> Optional[np.ndarray]:
        """Return only the speech regions of 16 kHz `audio`; None when Silero
        found no speech at all; the input unchanged if VAD is unavailable.
        `others` are stretches voice isolation found to be someone else;
        empty or None runs exactly the gate that shipped before it.

        `marks` is [start, end] of the piece inside audio that carries context
        at its ends (see transcribe). The gate then judges and protects the
        PIECE: no speech in the piece returns None as it would for the piece
        alone, the piece's own first and last words get the edge keep, and
        the two marks are rewritten in place to where they sit in the audio
        returned."""
        self._voice_cut_applied = False
        if self._vad_failed:
            return audio
        try:
            from faster_whisper.vad import VadOptions, get_speech_timestamps
            chunks = get_speech_timestamps(audio, VadOptions(**self._VAD_OPTS))
        except Exception as e:
            print(f"[ParakeetEngine] VAD unavailable ({e}) — gate disabled.")
            self._vad_failed = True
            return audio
        if not chunks:
            return None
        # Voice isolation (voice_filter.py): cut out a stretch that is
        # confidently someone else's voice. If the cut would leave no speech,
        # trust the user and keep everything.
        others = list(others or [])
        if others:
            remaining = voice_filter.subtract(
                chunks, others, int(0.25 * _MODEL_SAMPLE_RATE))
            if remaining:
                chunks = remaining
                self._voice_cut_applied = True
            else:
                others = []
        # Widen the outer edges, then merge anything that now overlaps (a short
        # clip can collapse to a single region, which is the desired outcome:
        # no splice at all, natural timing preserved). The widening never
        # reaches back into a stretch voice isolation removed.
        edge = int(self._VAD_EDGE_KEEP * _MODEL_SAMPLE_RATE)
        first, last = 0, len(chunks) - 1
        if marks:
            inside = [k for k, c in enumerate(chunks)
                      if int(c["end"]) > marks[0] and int(c["start"]) < marks[1]]
            if not inside:
                return None  # speech only in the context: the piece has none
            first, last = inside[0], inside[-1]
        spans: list[dict] = []
        for i, c in enumerate(chunks):
            start = int(c["start"]) - (edge if i in (0, first) else 0)
            end = int(c["end"]) + (edge if i in (last, len(chunks) - 1) else 0)
            if others and i == 0:
                start = max([start] + [e for s, e in others if e <= int(c["start"])])
            if others and i == len(chunks) - 1:
                end = min([end] + [s for s, e in others if s >= int(c["end"])])
            start = max(0, start)
            end = min(len(audio), end)
            if spans and start <= spans[-1]["end"]:
                spans[-1]["end"] = max(spans[-1]["end"], end)
            else:
                spans.append({"start": start, "end": end})
        chunks = spans
        kept = sum(c["end"] - c["start"] for c in chunks)
        if kept >= 0.9 * len(audio) and not others:
            return audio  # nearly all speech — keep natural timing, skip the splice
        gap = np.zeros(int(self._VAD_JOIN_GAP * _MODEL_SAMPLE_RATE), dtype=np.float32)
        parts: list = []
        for c in chunks:
            if parts:
                parts.append(gap)
            parts.append(audio[c["start"]:c["end"]])
        if marks:
            marks[:] = [self._spliced_position(chunks, len(gap), m) for m in marks]
        return np.concatenate(parts)

    @staticmethod
    def _spliced_position(chunks: list, gap: int, at: int) -> int:
        """Where sample `at` of the original audio sits once only `chunks`
        are kept with `gap` samples between them. A position inside a removed
        stretch lands on the start of the next kept one."""
        pos = 0
        for k, c in enumerate(chunks):
            if k:
                pos += gap
            if at < c["start"]:
                return pos
            if at <= c["end"]:
                return pos + (at - c["start"])
            pos += c["end"] - c["start"]
        return pos

    _CHUNK_SECONDS = 60.0     # split very long clips (encoder attention is O(n^2))
    _CHUNK_SEARCH = 15.0      # search window for the quietest split point

    # onnx-asr's own rule for turning tokens into text (asr.py
    # DECODE_SPACE_PATTERN). _recognize_piece checks it still reproduces the
    # library's text before trusting a trimmed result.
    _TOKEN_SPACES = re.compile(r"\A\s|\s\B|(\s)\b")

    @classmethod
    def _tokens_text(cls, tokens) -> str:
        return cls._TOKEN_SPACES.sub(
            lambda m: " " if m.group(1) else "", "".join(str(t) for t in tokens))

    def _recognize_piece(self, audio: np.ndarray, conf_out: Optional[list],
                         keep: list) -> Optional[str]:
        """Decode `audio`, which carries context around samples keep[0] to
        keep[1], and return only the words that START inside that range (a
        word is every token up to the next one that opens a word). None when
        the timings cannot be trusted: the caller then decodes the piece
        alone, as every build before this one did."""
        if self._ts_failed:
            return None
        try:
            if self._ts_model is None:
                self._ts_model = self._model.with_timestamps()
            res = self._ts_model.recognize(audio)
            tokens, times = list(res.tokens or []), list(res.timestamps or [])
            if len(times) != len(tokens) or \
                    self._tokens_text(tokens) != str(res.text or ""):
                return None
            lo, hi = keep[0] / _MODEL_SAMPLE_RATE, keep[1] / _MODEL_SAMPLE_RATE
            kept, take = [], False
            words: list = []  # [text, start time, token indices] of every word heard
            for k, tok in enumerate(tokens):
                if k == 0 or str(tok)[:1] == " ":
                    take = lo <= times[k] < hi
                    words.append(["", times[k], []])
                words[-1][0] += str(tok)
                words[-1][2].append(k)
                if take:
                    kept.append(k)
            logprobs = res.logprobs
            scored = bool(logprobs) and len(logprobs) == len(tokens)
            if scored:
                import phrase_learning

            def conf_of(idx: list) -> list:
                """The confidence entries for one word, as conf_out holds them."""
                if not scored:
                    return []
                return phrase_learning.words_from_tokens(
                    [tokens[k] for k in idx], [logprobs[k] for k in idx])
            # What this pass heard either side of the piece. The pass for the
            # next piece times a word at the cut up to a quarter of a second
            # differently, so the word was written twice ("already used used
            # because") or by neither; the session settles each join from
            # these (stream_session.join_plan). A word that starts in the last
            # 0.2 s of the audio may be cut short and is left out.
            # Fillers are left out: _post_process takes them out of every
            # text, and a join lined up against "um very" put "very" in twice.
            end = len(audio) / _MODEL_SAMPLE_RATE - 0.2
            spoken = [w for w in words if not self._FILLER_WORD.match(w[0])]
            before = [w for w in spoken if w[1] < lo]
            after = [w for w in spoken if hi <= w[1] < end]
            inside = [w[1] for w in words if lo <= w[1] < hi]
            self.last_edges = {
                "lead": [w[0].strip() for w in before],
                "lead_conf": [conf_of(w[2]) for w in before],
                "trail": [w[0].strip() for w in after],
                "trail_at": [w[1] - hi for w in after],
                "trail_conf": [conf_of(w[2]) for w in after],
                "first": inside[0] - lo if inside else float("inf"),
            }
            if conf_out is not None and scored:
                conf_out.extend(phrase_learning.words_from_tokens(
                    [tokens[k] for k in kept], [logprobs[k] for k in kept]))
            return self._tokens_text([tokens[k] for k in kept])
        except Exception as e:
            print(f"[ParakeetEngine] Word timings unavailable ({e}): text only.")
            self.last_edges = None
            self._ts_failed = True
            self._ts_model = None
            return None

    def _recognize(self, audio: np.ndarray, conf_out: Optional[list],
                   keep: Optional[list] = None) -> str:
        """One model pass. With `conf_out` it goes through the timestamped
        adapter, which is the SAME decode plus one log-softmax per emitted
        token (microseconds on a whole dictation) — so asking for confidence
        never costs stop latency. Any failure there latches `_ts_failed` and
        falls back to the plain call for the rest of the session."""
        if keep is not None:
            text = self._recognize_piece(audio, conf_out, keep)
            if text is not None:
                return text
            audio = audio[keep[0]:keep[1]]
        if conf_out is None or self._ts_failed:
            return str(self._model.recognize(audio) or "")
        try:
            if self._ts_model is None:
                self._ts_model = self._model.with_timestamps()
            res = self._ts_model.recognize(audio)
            import phrase_learning
            conf_out.extend(
                phrase_learning.words_from_tokens(res.tokens, res.logprobs))
            return str(res.text or "")
        except Exception as e:
            print(f"[ParakeetEngine] Confidence unavailable ({e}) — text only.")
            self._ts_failed = True
            self._ts_model = None
            return str(self._model.recognize(audio) or "")

    def _recognize_long(self, audio: np.ndarray,
                        conf_out: Optional[list] = None,
                        keep: Optional[list] = None) -> str:
        rate = _MODEL_SAMPLE_RATE
        max_len = int(self._CHUNK_SECONDS * rate)
        if len(audio) <= max_len:
            if keep is not None:
                return self._recognize(audio, conf_out, keep)
            return self._recognize(audio, conf_out)
        if keep is not None:
            # Too long for one pass: the piece alone, split as before.
            audio = audio[keep[0]:keep[1]]
            if len(audio) <= max_len:
                return self._recognize(audio, conf_out)

        parts = []
        pos = 0
        while pos < len(audio):
            remaining = audio[pos:]
            if len(remaining) <= max_len:
                parts.append(self._recognize(remaining, conf_out))
                break
            # Split at the quietest 200ms window inside the last _CHUNK_SEARCH
            # seconds of the chunk, so we never cut mid-word.
            search_start = max_len - int(self._CHUNK_SEARCH * rate)
            search = remaining[search_start:max_len]
            win = int(0.2 * rate)
            n_wins = max(1, len(search) // win)
            energies = [
                float(np.mean(np.abs(search[i * win:(i + 1) * win])))
                for i in range(n_wins)
            ]
            best = int(np.argmin(energies))
            split = search_start + best * win + win // 2
            parts.append(self._recognize(remaining[:split], conf_out))
            pos += split
        return " ".join(p.strip() for p in parts if p.strip())

    # An utterance that is NOTHING but hesitation fillers ("Mm-hmm.", "Hmm,
    # hmm.", "Uh-huh?") is never intentional dictation — it's what the model
    # hallucinates from breath/room noise or a fraction of a second of audio.
    # Suppress it entirely rather than injecting it into the user's document.
    _FILLER_ONLY = re.compile(
        r"^(?:[\s,.!?\-]|(?:m+-?h+m+|h+m+|m+m+|u+h+(?:-?h+u+h*)?|u+m+|mhm+)\b)+$",
        re.IGNORECASE,
    )

    # One word that _post_process strips as a pure filler (its own pattern).
    _FILLER_WORD = re.compile(r"^\W*(?:um+|uh+|mhm+)\W*$", re.IGNORECASE)

    def clean_words(self, text: str, hotwords_str: str = "") -> str:
        """The clean-up every decode gets, for words the streaming session
        puts back at a join (stream_session.join_head): a filler the engine
        removes must not come back that way."""
        return self._post_process(text, hotwords_str)

    def _post_process(self, text: str, hotwords_str: str = "") -> str:
        text = (text or "").strip()
        if not text:
            return ""
        if self._FILLER_ONLY.match(text):
            print(f"[ParakeetEngine] Filler-only result suppressed: {len(text)} chars")
            return ""

        # Degenerate repetition ("no, no, no, no, …"). An RNN-T decoder can stay
        # on one audio frame and emit the same token until its budget runs out;
        # nothing above catches it, because the silence floor and the VAD gate
        # only decide whether the model RUNS, never whether its output is sane.
        # Runs here (not only in polish()) so a looped chunk is killed before it
        # reaches the streaming session's committed list or a live caption.
        text = hallucination.clean(text, source="parakeet")
        if not text:
            return ""

        # False-start stutters ("push all most rec recent" -> "recent", "the the"
        # -> "the"). Same placement as the loop guard, so committed chunks, live
        # captions and the batch path all collapse the same disfluency.
        text = disfluency.destutter(text, source="parakeet")

        # Pure non-word fillers only — never strip real words. Swallow one
        # adjacent comma so "So, um, I think" -> "So, I think" (not "So,, I").
        text = re.sub(
            r"(,\s*)?\b(?:um+|uh+|mhm+)\b\s*,?\s*", r"\1", text, flags=re.IGNORECASE
        )
        text = re.sub(r",\s*,", ",", text)
        text = re.sub(r"(^|[.!?]\s+)[,;\s]+", r"\1", text)  # no comma after sentence start
        text = re.sub(r" {2,}", " ", text)
        text = re.sub(r"\s+([.,!?])", r"\1", text)
        # Parakeet writes money with no space before it ("costs£250"). Lower
        # case only, so "US$50" keeps its own spelling.
        text = re.sub(r"(?<=[a-z,;:])(?=[£$€]\d)", " ", text)
        text = text.strip().lstrip(",;: ")

        # Custom vocabulary: canonical casing for exact whole-word matches.
        # Skip terms that collide with everyday English function words — a vocab
        # entry like "IT" (department) or "US" (country) would otherwise re-case
        # every ordinary "it is a test" / "call us today" in the dictation.
        for term in (t.strip() for t in (hotwords_str or "").split(",")):
            if len(term) >= 2 and term.lower() not in self._VOCAB_CASING_STOPLIST:
                text = re.sub(
                    rf"\b{re.escape(term)}\b", term, text, flags=re.IGNORECASE
                )
        return text

    # Common words whose casing must never be forced by the custom vocabulary —
    # the acronym reading ("IT", "US", "AM", "SO"…) is far rarer in dictation
    # than the plain English word, so re-casing corrupts correct text.
    _VOCAB_CASING_STOPLIST = frozenset({
        "it", "us", "in", "is", "at", "am", "an", "as", "be", "by", "do", "go",
        "he", "if", "me", "my", "no", "of", "on", "or", "so", "to", "up", "we",
        "was", "hi", "ok", "all", "and", "the", "for", "but", "not", "you",
    })

    def polish(self, text: str) -> str:
        """Final whole-utterance polish: leading capital + terminal punctuation.
        Applied exactly once per dictation — never per streamed chunk, where a
        forced capital/period corrupts mid-sentence commit boundaries."""
        text = (text or "").strip()
        if not text:
            return ""
        if self.auto_punctuate:
            # Kill the mid-sentence sentence-breaks Parakeet stamps at pauses
            # BEFORE fixing the leading capital / terminal stop, so a dropped
            # boundary can't leave a stray capital behind.
            text = fix_pause_punctuation(text)
        if text and text[0].islower():
            text = text[0].upper() + text[1:]
        if self.auto_punctuate:
            # Trailing punctuation: strip the pause artefact, then close the
            # sentence only if the mode (and, under "smart", the text itself)
            # says it is finished.
            text = sentence_end.apply(text, self.end_punctuation)
        return text

    @staticmethod
    def _resample(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
        from resample import resample
        return resample(audio, src_rate, dst_rate)
