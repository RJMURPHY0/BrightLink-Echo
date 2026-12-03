"""
Whisper transcription engine wrapper using faster-whisper.
Loads the model once on startup and exposes a simple transcribe() method.
"""

import multiprocessing
import re
import threading
import numpy as np
from typing import TYPE_CHECKING, Optional

import hallucination
import disfluency
import sentence_end

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

_MODEL_SAMPLE_RATE = 16000


def _report_echo(text: str) -> None:
    """Fleet-log a discarded prompt echo. Shares hallucination.py's sink, which
    app.py already wires — a suppressed echo is the same class of event as a
    suppressed repetition loop: the engine returned words nobody said. Silent
    and non-raising: this sits on the transcription path."""
    try:
        hallucination.report("transcribe_prompt_echo",
                             {"words": len(text.split()), "sample": text[:200]})
    except Exception:
        pass

# Cached once — avoids repeated failed `import torch` on CPU-only machines
_DEVICE_CACHE: str = ""


def _detect_device() -> str:
    global _DEVICE_CACHE
    if _DEVICE_CACHE:
        return _DEVICE_CACHE
    try:
        import torch
        _DEVICE_CACHE = "cuda" if torch.cuda.is_available() else "cpu"
    except ImportError:
        _DEVICE_CACHE = "cpu"
    return _DEVICE_CACHE


# Every install downloads the SAME fallback model: each is pinned to the commit
# of its Hugging Face repo (read from the HF API on 2026-12-01), never the
# repo's moving "main". A commit fixes the content hash of every file in it.
_PINNED_REVISION = {
    "tiny": "d90ca5fe260221311c53c58e660288d3deb8d356",
    "tiny.en": "0d3d19a32d3338f10357c0889762bd8d64bbdeba",
    "base": "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66",
    "base.en": "3d3d5dee26484f91867d81cb899cfcf72b96be6c",
    "small": "536b0662742c02347bc0e980a01041f333bce120",
    "small.en": "d1d751a5f8271d482d14ca55d9e2deeebbae577f",
    "medium": "08e178d48790749d25932bbc082711ddcfdfbc4f",
    "medium.en": "a29b04bd15381511a9af671baec01072039215e3",
    "large-v3": "edaa852ec7e145841d8ffdb056a99866b5f0a478",
    "large-v3-turbo": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
}


class Transcriber:
    VALID_MODELS = [
        "tiny",
        "tiny.en",
        "base",
        "base.en",
        "small",
        "small.en",
        "medium",
        "medium.en",
        "large-v3",
        "large-v3-turbo",
    ]

    # Class-level default so an instance built without __init__ still has
    # a valid mode (see sentence_end.MODES).
    end_punctuation = "always"

    def __init__(
        self,
        model_size: str = "base.en",
        language: str = "en",
        device: str = "auto",
        compute_type: str = "auto",
        beam_size: int = 5,
        vad_speech_pad_ms: int = 60,
        min_silence_duration_ms: int = 200,
        cpu_threads: int = 0,
        num_workers: int = 1,
        auto_punctuate: bool = True,
        end_punctuation: str = "always",
    ):
        if model_size not in self.VALID_MODELS:
            print(
                f"[Transcriber] Invalid model '{model_size}', falling back to 'base.en'."
            )
            model_size = "base.en"

        self.model_size = model_size
        self.language = language
        self._model: Optional["WhisperModel"] = None
        # Text of the last load failure, for speech_health to classify (empty
        # when never attempted or last attempt succeeded). A runtime string
        # (DLL/module names), never user speech.
        self.last_load_error = ""
        self._load_lock = threading.Lock()
        # Prevents streaming preview and final transcription running at the same time
        self._transcribe_lock = threading.Lock()

        if device == "auto":
            device = _detect_device()

        if compute_type == "auto":
            compute_type = "float16" if device == "cuda" else "int8"

        self._device = device
        self._compute_type = compute_type
        self._beam_size = beam_size
        self._vad_speech_pad_ms = vad_speech_pad_ms
        self._min_silence_duration_ms = min_silence_duration_ms
        self._num_workers = num_workers
        self._cpu_threads = cpu_threads or max(1, multiprocessing.cpu_count())
        self.auto_punctuate = auto_punctuate
        # "smart" | "always" | "never" — see sentence_end.
        self.end_punctuation = end_punctuation

        print(
            f"[Transcriber] model={model_size!r}  device={device}  "
            f"compute={compute_type}  threads={self._cpu_threads}"
        )

    def load_model(self) -> None:
        with self._load_lock:
            if self._model is not None:
                return
            try:
                from faster_whisper import WhisperModel  # lazy — called from daemon thread
                print(f"[Transcriber] Loading '{self.model_size}'…")
                options = dict(
                    device=self._device,
                    compute_type=self._compute_type,
                    cpu_threads=self._cpu_threads,
                    num_workers=self._num_workers,
                )
                try:
                    self._model = WhisperModel(
                        self.model_size, revision=_PINNED_REVISION[self.model_size],
                        **options)
                except Exception as first:
                    # No route to the pinned build (offline, proxy): use a copy
                    # already on this PC. Never a fresh unpinned download.
                    print(f"[Transcriber] Pinned model not reachable ({first}); "
                          f"using the copy already on this PC.")
                    try:
                        self._model = WhisperModel(
                            self.model_size, local_files_only=True, **options)
                    except Exception as second:
                        # The first error is the real one when the cause was
                        # never the network (a blocked DLL, memory): keep it.
                        raise RuntimeError(
                            f"{type(first).__name__}: {first}; local copy: "
                            f"{type(second).__name__}: {second}") from second
                print("[Transcriber] Model ready.")
                self.last_load_error = ""
            except Exception as e:
                # Record why before re-raising. The whisper load has always
                # raised to its caller (daemon preload threads catch and
                # print); keeping that contract means no caller changes, while
                # speech_health can now read the signature of a quarantined
                # ctranslate2 DLL instead of a vanished print.
                self.last_load_error = f"{type(e).__name__}: {e}"
                raise

    def transcribe(
        self, audio: np.ndarray, sample_rate: int = 16000, blocking: bool = True,
        context_words: str = "", hotwords_str: str = "", conf_out=None,
    ) -> str:
        """
        Transcribe audio to text.

        Args:
            blocking: If False, skip and return "" when another transcription is
                      already running (used by the streaming preview loop).
            context_words: Recent transcription words to include in initial_prompt.
            hotwords_str: Comma-separated terms to boost via Whisper hotwords param.
            conf_out: Optional list the engine appends (word, confidence) pairs
                      to — see the Parakeet engine's own conf_out. Whisper has no
                      per-word probability, so every word in a segment carries
                      that segment's avg_logprob: coarser than Parakeet's, and
                      still a real measure of how sure the model was.
        """
        if self._model is None:
            self.load_model()

        if audio is None or len(audio) == 0:
            return ""

        if audio.ndim > 1:
            audio = audio.flatten()
        audio = audio.astype(np.float32, copy=False)
        if sample_rate and sample_rate != _MODEL_SAMPLE_RATE:
            audio = self._resample_audio(audio, sample_rate, _MODEL_SAMPLE_RATE)
            sample_rate = _MODEL_SAMPLE_RATE

        acquired = self._transcribe_lock.acquire(blocking=blocking)
        if not acquired:
            return ""  # streaming preview bails out rather than queuing
        try:
            # unload() may have run between the check above and the lock.
            if self._model is None:
                self.load_model()
            return self._run(audio, sample_rate, context_words=context_words,
                             hotwords_str=hotwords_str, conf_out=conf_out)
        finally:
            self._transcribe_lock.release()

    def _run(self, audio: np.ndarray, _sample_rate: int,
             context_words: str = "", hotwords_str: str = "",
             conf_out=None) -> str:
        is_en_model = self.model_size.endswith(".en")
        base_prompt = "Professional business conversation. Clear dictation."
        # Custom vocabulary is passed via the dedicated `hotwords=` param below;
        # do NOT also flatten it into initial_prompt — that polluted the prompt
        # with comma-stripped term soup on every call and hurt accuracy.
        parts = [p for p in [context_words, base_prompt] if p]
        prompt = " ".join(parts)
        segments, _ = self._model.transcribe(
            audio,
            language=None if is_en_model else self.language,
            beam_size=self._beam_size,
            vad_filter=True,
            vad_parameters=dict(
                min_silence_duration_ms=self._min_silence_duration_ms,
                threshold=0.45,
                speech_pad_ms=self._vad_speech_pad_ms,
            ),
            no_speech_threshold=0.7,
            # Drop segments the model itself doubts: skipped only when BOTH
            # no-speech probability is high AND avg log-prob is poor, so real
            # mumbled speech (decoded confidently) is never affected.
            log_prob_threshold=-0.8,
            condition_on_previous_text=False,
            temperature=[0.0],        # list disables temperature fallback retries entirely
            repetition_penalty=1.1,   # discourages looping/repeated phrases
            initial_prompt=prompt,
            hotwords=hotwords_str or None,
        )

        segments = list(segments)
        if conf_out is not None:
            try:
                import math

                import phrase_learning
                for seg in segments:
                    p = math.exp(float(getattr(seg, "avg_logprob", 0.0) or 0.0))
                    for raw in (seg.text or "").split():
                        w = phrase_learning.normalise_word(raw)
                        if w:
                            conf_out.append((w, p))
            except Exception as exc:
                print(f"[Transcriber] Confidence unavailable (non-fatal): {exc}")
        text = "".join(s.text for s in segments)
        text = self._post_process(text)
        # Prompt-echo guard: on unclear audio whisper sometimes emits part of
        # its prompt verbatim instead of what was said. A long exact repeat of
        # the prompt is echo, not coincidence — 8+ words so a genuinely
        # re-dictated short phrase ("Kind regards, Ryan") is never suppressed.
        #
        # BOTH prompt sources are checked. faster-whisper does not keep hotwords
        # in a separate hint channel: `get_prompt` encodes them under `sot_prev`,
        # the same token slot as the rolling context, so a hotword term can be
        # echoed exactly like a previous dictation can. Checking only
        # context_words left that half unguarded, which is how CRM company names
        # reached transcripts as fluent sentences about businesses the user had
        # never mentioned. Managed terms no longer reach this prompt at all (see
        # app._get_prompt_hotwords) — this is the belt to that braces, and it
        # also covers the user's own vocabulary, which legitimately stays.
        prompt_sources = " ".join(p for p in (context_words, hotwords_str) if p)
        if prompt_sources and len(text.split()) >= 8:
            norm = lambda s: re.sub(
                r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s.lower())).strip()
            if norm(text) and norm(text) in norm(prompt_sources):
                print(f"[Transcriber] Discarding prompt echo: {len(text)} chars")
                _report_echo(text)
                return ""
        print(f"[Transcriber] {len(text)} chars")
        return text

    # Bracketed/symbol tokens can never be dictated speech — safe to strip anywhere.
    _TOKEN_ARTIFACTS = (
        "[BLANK_AUDIO]", "[MUSIC]", "[SOUND]", "[NOISE]", "[INAUDIBLE]",
        "(music)", "(silence)", "(Silence)", "(applause)", "♪",
    )
    # Hallucinated SENTENCES appear standalone or as a leading/trailing segment on
    # silence. They are also perfectly dictatable English — a blind substring
    # replace() deleted them out of the MIDDLE of real dictation (saying
    # "Thank you for watching. Please subscribe." transcribed as "" — words the
    # user actually spoke, silently destroyed). Only strip at the edges.
    _PHRASE_ARTIFACTS = (
        "Thank you for watching.", "Thank you for watching!",
        "Thanks for watching.", "Thanks for watching!",
        "Please subscribe.",
    )
    # "Subtitles by the Amara.org community." style credits — strip only as a
    # short trailing sentence (few tokens, so a real dictated sentence that
    # merely starts with these words is left alone), never out of mid-dictation.
    _CREDIT_RE = re.compile(
        r"(?:^|(?<=[.!?]\s))(?:Subtitles|Transcribed) by \S+(?:\s+\S+){0,5}\s*$"
    )

    def _post_process(self, text: str) -> str:
        text = text.strip()
        for artifact in self._TOKEN_ARTIFACTS:
            text = text.replace(artifact, "")
        # "..." mid-sentence: replace with a space, not "" — deleting it merged
        # the surrounding words ("thought...maybe" -> "thoughtmaybe").
        text = text.replace("...", " ")
        text = self._CREDIT_RE.sub("", text.strip())
        # Degenerate repetition. `repetition_penalty` in _run lowers the odds of
        # an autoregressive loop but cannot remove them, and a loop that does
        # escape is injected into the user's document verbatim.
        text = hallucination.clean(text, source=f"whisper:{self.model_size}")
        if not text:
            return ""
        # False-start stutters ("rec recent" -> "recent", "the the" -> "the"),
        # same single point every whisper path flows through.
        text = disfluency.destutter(text, source=f"whisper:{self.model_size}")
        for artifact in self._PHRASE_ARTIFACTS:
            t = text.strip()
            if t == artifact:
                text = ""
            elif t.startswith(artifact):
                text = t[len(artifact):]
            elif t.endswith(artifact):
                text = t[: -len(artifact)]
        # Strip lines that are just whitespace/punctuation after artifact removal
        text = text.strip(" \t\n.,!")
        # Whisper sometimes outputs a lone full stop on silence — discard it
        if text in {".", "!", "?", ","}:
            text = ""
        text = text.strip()
        if text and text[0].islower():
            text = text[0].upper() + text[1:]

        # Remove only pure non-word fillers (sounds with no semantic meaning).
        # Do NOT strip words like "like", "so", "actually", "yeah" — the user
        # may have said them intentionally and removing them corrupts the text.
        # "er" is NOT stripped: it deleted the real word "ER" (emergency room)
        # and the element symbol "Er" — "I went to the ER" became "I went to the."
        fillers = (
            r"\bum+\b", r"\buh+\b", r"\berm+\b", r"\bhmm+\b", r"\bmhm+\b",
        )
        for filler in fillers:
            text = re.sub(filler, "", text, flags=re.IGNORECASE)

        # Collapse multiple spaces/commas left by removal
        text = re.sub(r" {2,}", " ", text)
        text = re.sub(r",\s*,", ",", text)
        text = re.sub(r"\s+([.,!?])", r"\1", text)

        # Ensure ends with punctuation (only when auto_punctuate is enabled).
        # A trailing comma/semicolon/colon is replaced, never stacked ("then,.").
        # Under "smart" the stop is added only when the utterance reads as a
        # finished sentence — see sentence_end.
        text = text.strip()
        if self.auto_punctuate and text:
            text = sentence_end.apply(text, self.end_punctuation)

        # Re-capitalise first letter after cleanup
        if text and text[0].islower():
            text = text[0].upper() + text[1:]

        return text

    @staticmethod
    def _resample_audio(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
        if src_rate <= 0 or dst_rate <= 0 or audio.size == 0:
            return audio.astype(np.float32, copy=False)
        if src_rate == dst_rate:
            return audio.astype(np.float32, copy=False)

        from resample import resample
        print(f"[Transcriber] Resampled audio {src_rate} Hz -> {dst_rate} Hz")
        return resample(audio, src_rate, dst_rate)

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def unload(self) -> bool:
        """Free the loaded model; the next transcribe() loads it again.
        Returns False, and keeps the model, while a transcription holds the
        lock: freeing it mid-decode is never worth the memory."""
        if not self._transcribe_lock.acquire(blocking=False):
            return False
        try:
            with self._load_lock:
                if self._model is None:
                    return True
                self._model = None
        finally:
            self._transcribe_lock.release()
        import gc
        gc.collect()
        print(f"[Transcriber] Unloaded '{self.model_size}'.")
        return True
