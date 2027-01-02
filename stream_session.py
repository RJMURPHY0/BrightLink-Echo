"""
Streaming transcription session — incremental committed-prefix transcription.

While the user is recording, a worker thread watches the audio buffer. Once
the uncommitted audio grows past ~10s it finds a silence boundary (a natural
pause), transcribes everything up to it ONCE, appends the text to a committed
list, and releases that audio back to the recorder. The tail that still needs
transcribing at hotkey-release is therefore always bounded (~10-18s max, and
with Parakeet that transcribes in ~0.3-0.8s) — a 5-minute dictation lands just
as fast as a 5-second one.

The same worker feeds live captions: when captions are on, each tick also
transcribes the current uncommitted window (non-blocking — skipped if the
engine is busy) and reports committed + hypothesis text via on_caption.

One engine lock serialises everything, so the finalize() pass can never race
a caption tick.

Each chunk is decoded as if it were the whole utterance, so Parakeet ends it
with a full stop and capitalises the next chunk even when the commit fell on a
breath mid-sentence ("the point where this is. The most accurate"). The worker
therefore decodes every join once more WITH audio on both sides of it, in the
background while the user is still talking, and finalize() takes the
punctuation at each join from that decode (repair_seam). Stop latency never
pays for it: a join with no seam decode yet falls back to a word rule.
"""

import threading
import time
from typing import Callable, Optional

import numpy as np

import sentence_end
from voice_filter import relative_spans

_QUOTES = "\"'“‘”’()[]{}«»"
_CLOSERS = "\"'”’)]}»"
_JOIN_MARKS = ".,;:"


def _bare(word: str) -> str:
    return word.strip(".,!?;:…" + _QUOTES).lower()


def _seam_pair(prev: str, nxt: str, seam: str) -> Optional[tuple[str, str]]:
    """The seam decode's own spelling of the last word of `prev` and the first
    word of `nxt`, found side by side in `seam`. None when the decode does not
    contain that pair (the two passes heard the join differently)."""
    pw, nw, sw = prev.split(), nxt.split(), seam.split()
    if not pw or not nw or len(sw) < 2:
        return None
    a, b = _bare(pw[-1]), _bare(nw[0])
    if not a or not b:
        return None
    hits = [i for i in range(len(sw) - 1)
            if _bare(sw[i]) == a and _bare(sw[i + 1]) == b]
    if not hits:
        return None
    if len(hits) > 1:
        # Repeated pair: the one whose neighbours also agree, then the one
        # nearest the middle (the join sits mid-window by construction).
        def score(i: int) -> tuple:
            left = len(pw) > 1 and i > 0 and _bare(sw[i - 1]) == _bare(pw[-2])
            right = (len(nw) > 1 and i + 2 < len(sw)
                     and _bare(sw[i + 2]) == _bare(nw[1]))
            return (-(int(left) + int(right)), abs(i - len(sw) / 2))
        hits.sort(key=score)
    i = hits[0]
    return sw[i], sw[i + 1]


def repair_seam(prev: str, nxt: str,
                seam: Optional[str] = None) -> tuple[str, str]:
    """Settle the punctuation at a chunk join: ("...where this is.", "The
    most") -> ("...where this is", "the most").

    With a seam decode that holds the join's two words side by side, the join
    takes that decode's mark after the last word (none, comma, semicolon,
    colon or full stop) and its casing of the next word: what one decode of
    the whole clip writes there. A name after the join keeps its capital, an
    acronym is never lowercased, and "?", "!", an ellipsis, an abbreviation
    dot or a stop inside a quote or bracket is never touched or added.

    Without a seam decode, only a full stop before a capital is judged: it
    goes when the last word can't end a sentence ("is", "the") AND the next
    word is a function word that is safe to lowercase. No word ever changes."""
    p, n = prev.rstrip(), nxt.lstrip()
    if not p or not n or p[-1] in _CLOSERS or p[-1] in "!?…":
        return prev, nxt
    if p.endswith(".") and not sentence_end.ends_with_full_stop(p):
        return prev, nxt                         # ellipsis or abbreviation dot
    first_word = n.split()[0]
    pair = _seam_pair(p, n, seam) if seam else None
    if pair is not None:
        last, first = pair
        core = last.rstrip(_CLOSERS)
        if core[-1:] in "!?…":
            return prev, nxt                     # never add a question here
        mark = core[-1] if core[-1:] in _JOIN_MARKS else ""
        if p.endswith(".") and mark not in ("", "."):
            # A short window hears a real sentence end as a comma ("like a
            # hairdryer, I moved"): a stop is only ever dropped outright, on
            # the seam decode hearing no mark at all, never turned into one.
            return prev, nxt
        body = p[:-1].rstrip() if p[-1] in _JOIN_MARKS else p
        if first[:1].islower() and not (first_word.isupper() and len(first_word) > 1):
            n = n[0].lower() + n[1:]
        elif first[:1].isupper():
            n = n[0].upper() + n[1:]
        return body + mark, n
    if (n[:1].isupper() and p.endswith(".")
            and sentence_end.ends_on_hanging_word(p[:-1])
            and sentence_end.is_hanging_word(first_word)
            and not first_word.isupper()):
        return p[:-1].rstrip(), n[0].lower() + n[1:]
    return prev, nxt


JOIN_WORDS = 4     # words either side of a cut that join_plan lines up
JOIN_GAP = 0.25    # silence (s) a pass must leave before a word is filled in


def join_plan(prev: str, trail: list, text: str, lead: list = (),
              first: Optional[float] = None, trail_at: list = ()) -> tuple[int, int, int]:
    """How to settle the WORDS at a chunk join: (drop, back, fill). `drop`
    words come off the head of `text`, or the last `back` words of `lead` go
    in front of it, or the first `fill` words of `trail` do. At most one is
    non-zero.

    `prev` is the text before the cut and `trail` what that same pass heard
    just after it; `text` is the next piece, `lead` what its pass heard just
    before the cut and `first` how long after the cut its first word starts
    (both only when it was decoded with context; the piece at the stop has
    neither).

    Two passes time a word at the cut up to a quarter of a second apart, so
    each kept it ("is already used" + "used because it") or each left it to
    the other. The cut in `text` moves only when `text` does not already
    open the way `trail` does, and only to a place where the passes agree: a
    word both kept is dropped when the earlier pass also heard what follows
    it, and a word both left out is put back. A phrase said twice ("Send the
    report." + "Send the report to me") opens as `trail` does and stays said
    twice. When the later pass heard none of `trail` and starts after it,
    `trail` is filled in ("well, I don't know" was heard only by the earlier
    pass). `prev` is never changed (it may already be typed)."""
    pw, nw = prev.split()[-JOIN_WORDS:], text.split()
    lw = list(lead)[-JOIN_WORDS:]
    if not pw or not (trail or lw):
        return 0, 0, 0
    left = [_bare(w) or w for w in pw + list(trail)]
    right = [_bare(w) or w for w in lw + nw[:2 * JOIN_WORDS]]
    cut, base = len(pw), len(lw)

    def agree(at: int) -> tuple[int, int]:
        """Words in a row the passes share before and after a cut at `at`."""
        back = 0
        while back < min(cut, at) and left[cut - 1 - back] == right[at - 1 - back]:
            back += 1
        fwd = 0
        while (cut + fwd < len(left) and at + fwd < len(right)
               and left[cut + fwd] == right[at + fwd]):
            fwd += 1
        return back, fwd

    back, fwd = agree(base)
    if fwd:
        return 0, 0, 0
    best, best_score = None, back
    for at in range(len(right) + 1):
        b, f = agree(at)
        # Dropped words must all be words `prev` ends with, with the word
        # after them agreed too; words put back must all open `trail`.
        ok = (b >= at - base and f) if at > base else (f >= base - at)
        if at != base and ok and (b + f > best_score or (
                b + f == best_score and best is not None
                and abs(at - base) < abs(best - base))):
            best, best_score = at, b + f
    if best is not None:
        return (best - base, 0, 0) if best > base else (0, base - best, 0)
    if first is not None and not set(left[cut:]) & set(right):
        return 0, 0, sum(1 for t in list(trail_at)[:len(trail)] if t < first - JOIN_GAP)
    return 0, 0, 0


def join_head(prev: str, trail: list, text: str, lead: list = (),
              first: Optional[float] = None, trail_at: list = (),
              clean: Optional[Callable[[str], str]] = None) -> str:
    """`text` with its head settled as join_plan says. `clean` is the
    engine's own clean-up, run on any word put in front so a filler it
    removes stays removed."""
    drop, back, fill = join_plan(prev, trail, text, lead, first, trail_at)
    added = list(lead)[len(lead) - back:] if back else list(trail)[:fill]
    if not drop and not added:
        return text
    if added and clean is not None:
        added = clean(" ".join(added)).split()
    return " ".join(added + text.split()[drop:])


class StreamingSession:
    TICK_INTERVAL = 0.3        # seconds between worker checks
    COMMIT_AFTER = 10.0        # start looking for a boundary once uncommitted > this
    FORCE_COMMIT_AT = 18.0     # commit at the quietest point even without clear silence
    KEEP_TAIL = 1.2            # never commit audio closer than this to "now"
    MIN_HEAD = 2.0             # never commit a boundary earlier than this
    SILENCE_WIN = 0.1          # RMS window for silence search
    SILENCE_RUN = 3            # consecutive quiet windows (=300ms) that count as a pause
    CAPTION_TAIL_TRIM = 0.25   # drop the trailing partial word from the caption window
    LOCK_LAG = 1               # keep the freshest N agreed words un-injected (churn buffer)
    PAUSE_FLUSH_QUIET = 0.55   # trailing silence (s) that counts as "speaker paused"
    PAUSE_FLUSH_RMS = 0.006    # quiet floor for the pause flush (matches the commit floor)
    PARAGRAPH_PAUSE = 2.5      # continuous quiet (s) that MAY start a new paragraph
                               # (2.0 broke paragraphs on mid-sentence thinking
                               # pauses; the text must also agree, see
                               # _assemble_paragraphs)
    PARAGRAPH_RMS = 0.006      # absolute quiet floor for paragraph detection
    SPEC_EVERY = 1.5           # seconds between hypothesis decodes for the AI
                               # check (speculative_fix.py), only when it is on
    SPEC_MIN_AUDIO = 3.0       # uncommitted speech before one is worth it
    SPEC_VOICE_WIN = 0.3       # trailing window that must hold speech
    SEAM_LEFT = 5.0            # audio (s) before a commit boundary in its seam
                               # decode: the model judges "is this sentence
                               # finished" from what came before the join
    SEAM_SIDE = 3.0            # audio (s) after the boundary in a full seam
                               # decode (~0.5s of CPU in all, in the background)
    SEAM_MIN_RIGHT = 1.5       # first seam decode once this much follows the
                               # boundary; redone at SEAM_SIDE for more context
    FINAL_PAD = 0.4            # silence (s) after the tail in the final decode.
                               # The transducer drops a last word whose audio
                               # ends abruptly; measured on 60 known-truth
                               # clips cut 60ms early, 0.4s brought the last
                               # word back in every one (57/60 without) for
                               # ~10ms of decode. Never reaches the returned
                               # tail audio (history clip, near-silence gate).
    CONTEXT = 2.0              # real audio (s) either side of a committed chunk
                               # in its decode. A chunk cut from run-on speech
                               # and decoded alone loses words at both edges:
                               # "result pains for each of the three" came
                               # back "result pains. Freach of the three" and
                               # silence either side did not mend it; the
                               # speech before it did. The engine keeps only
                               # the chunk's own words and join_plan settles
                               # the word at each cut. Errors per 100 words on
                               # run-on casual speech, 2 Jan 2027: 22.6 and
                               # 17.5 alone, 21.3 and 16.4 with 1 s, 20.8 and
                               # 15.8 with 2 s (one whole-clip decode: 20.5
                               # and 15.0). Worker only, never the tail at the
                               # stop. 0 decodes the chunk alone, as every
                               # build to 1.8.71.
    FRAME = 0.08               # the model writes one step per 80 ms. Cuts and
                               # context sit on that grid so the two decodes
                               # either side of a cut time a word the same way.

    def __init__(
        self,
        recorder,
        engine,
        context_words: str = "",
        hotwords: str = "",
        on_caption: Optional[Callable[[str], None]] = None,
        captions_enabled: bool = False,
        on_inject: Optional[Callable[[str], bool]] = None,
        live_inject: bool = False,
        audio_sink=None,
        auto_paragraphs: bool = False,
        trim_silence: bool = False,
        voice_track=None,
        on_hypothesis: Optional[Callable[[str], None]] = None,
    ):
        self._recorder = recorder
        # Voice isolation (voice_filter.VoiceTrack): judges the user's voice
        # on its own thread while they talk. None = the session exactly as
        # before the feature. Never with Live Typing: those words are typed
        # before a cut could be decided.
        self._voice = voice_track if not live_inject else None
        if voice_track is not None and self._voice is None:
            voice_track.close()
        self.voice_cut_s = 0.0
        # Chunks committed before voice isolation could decide whether the
        # dictation began with someone else (it needs the user's first
        # window). Kept until it decides, then re-decoded on the worker with
        # the cut, still while the user talks. Each entry: abs start sample,
        # audio, first index in _committed_texts, entry count, _conf range.
        self._head_pending: list[dict] = []
        self._engine = engine
        # Committed audio is dropped from the recorder ring to keep memory
        # flat, so the sink is the only place the full clip survives: each
        # chunk is handed over at the exact moment its samples are committed.
        self._audio_sink = audio_sink
        self._context = context_words
        self._hotwords = hotwords
        self._on_caption = on_caption
        self._captions = captions_enabled
        # Live-injection: emit locked words into the target app AS the user speaks.
        # on_inject returns True only if the chunk actually landed; append-only —
        # never a backspace here (the app's finalize reconcile owns correction).
        self._on_inject = on_inject
        self._live_inject = live_inject
        self._injected_words: list[str] = []   # words handed to on_inject (that landed)
        self._injected_text = ""               # exact string sent — drives finalize reconcile
        self._stream_frozen = False            # transport emit failed — stop emitting
        # Terminal punctuation stripped from a pause-flushed word: the model
        # ends EVERY pause with a period, even mid-sentence. It's held here and
        # restored on the next emit only if the model still ends the sentence
        # there (next word capitalised).
        self._pending_punct = ""
        # Consecutive ticks held by frontier disagreement — a commit that
        # rewords already-typed text must stall emission briefly, not forever.
        self._hold_ticks = 0

        # Auto-paragraphs: a clear dictation pause (PARAGRAPH_PAUSE of true
        # silence) after a finished sentence becomes a paragraph break in the
        # final text. Never under live injection: the live stream is append-only
        # plain words, and a newline emitted as a keypress could submit a chat
        # box, so the reconcile must never see paragraph breaks it didn't type.
        self._auto_paragraphs = bool(auto_paragraphs) and not live_inject
        # Text so far for the AI check that runs while the user talks
        # (speculative_fix.py). Never under live injection. Display-only like
        # captions: nothing it receives reaches the final text by this path.
        self._on_hypothesis = on_hypothesis if not live_inject else None
        self._last_spec = 0.0
        self._trim_silence = bool(trim_silence)
        # Break-BEFORE flag per _committed_texts entry (parallel list; only
        # finalize() reads it, so captions/context joins stay space-separated).
        self._para_flags: list[bool] = []
        # Trailing quiet seconds of the previous committed chunk, so a pause
        # that spans a commit boundary still counts in full.
        self._carry_quiet = 0.0

        self._committed_texts: list[str] = []
        # Seam repair (see module docs): the last SEAM_LEFT seconds of the
        # newest committed chunk, and per join the seam decode as
        # (seconds of audio after the boundary, text), keyed by the index of
        # the entry AFTER the join. Worker-only, except finalize's copy.
        self._seam_left: Optional[np.ndarray] = None
        self._seam_texts: dict[int, tuple[float, str]] = {}
        # (word, confidence) for every KEPT pass, in spoken order — committed
        # chunks then the tail, which is exactly the order the final text is
        # assembled in. Caption hypotheses are excluded on purpose: they are
        # thrown away, and folding them in would repeat words and break the
        # alignment phrase_learning does against the finished transcript.
        self._conf: list = []
        self._committed_sample = 0     # absolute sample position of the commit frontier
        # (sample, (text, trail, trail_at)): the newest cut and what the pass
        # before it heard either side (see join_head). Worker and finalize.
        self._left: Optional[tuple] = None
        self._part_join: Optional[tuple] = None
        self._prev_hyp_words: list[str] = []  # last caption hypothesis (for agreement)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._finalized = False
        # Guards commit-state mutation vs finalize's tail computation: if the
        # 3s worker join times out mid-commit, the straggler tick must discard
        # its result instead of committing AFTER the tail range was computed
        # (which would duplicate that audio's text).
        self._state_lock = threading.Lock()

    # ------------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name="stream-session"
        )
        self._thread.start()

    def _worker(self) -> None:
        # Wait for recording to actually begin (start may run in another thread)
        for _ in range(25):
            if self._recorder.is_recording or self._stop_event.is_set():
                break
            time.sleep(0.04)

        while not self._stop_event.is_set() and self._recorder.is_recording:
            tick_start = time.time()
            try:
                self._tick()
            except Exception as e:
                print(f"[Stream] Tick error: {e}")
            remaining = self.TICK_INTERVAL - (time.time() - tick_start)
            if remaining > 0:
                self._stop_event.wait(remaining)

    def _tick(self) -> None:
        rate = max(1, self._recorder.active_sample_rate)
        audio = self._recorder.get_audio_range(self._committed_sample)
        if self._voice is not None and rate != self.VOICE_RATE:
            self._drop_voice(f"microphone at {rate} Hz")
        if self._voice is not None and audio is not None:
            # Before any commit drops this audio from the recorder ring.
            self._voice.feed(self._committed_sample, audio)
        if self._head_pending and not self._stop_event.is_set():
            self._settle_head(rate)
        if audio is None or len(audio) < rate * 0.6:
            return
        uncommitted_secs = len(audio) / rate

        if self._seam_wanted(uncommitted_secs):
            # Before any commit moves the frontier: the join's decode needs
            # the audio straight after it.
            self._decode_seam(audio, rate)
            if uncommitted_secs < self.COMMIT_AFTER:
                return

        if uncommitted_secs >= self.COMMIT_AFTER:
            boundary = self._find_commit_point(audio, rate, uncommitted_secs)
            if boundary is not None and self.CONTEXT > 0:
                # At most 80 ms earlier, still inside the quiet run.
                boundary -= (self._committed_sample + boundary) % self._frame(rate)
            if boundary is not None:
                chunk = audio[:boundary]
                # finalize_text=False: forced capitals/periods per chunk corrupt
                # the joined text at mid-sentence commit boundaries — polish is
                # applied once on the full utterance in finalize().
                cut = None
                if self._voice is not None:
                    # Only the start can be settled mid-dictation: the end
                    # belongs to the tail decode at the stop.
                    cut = relative_spans(
                        self._voice.spans(head_only=True),
                        self._committed_sample, self._committed_sample + boundary)
                conf_at = len(self._conf)
                before = after = None
                if self.CONTEXT > 0 and not cut:
                    n = int(self.CONTEXT * rate)
                    after = audio[boundary:boundary + n]
                    if self._seam_left is not None:
                        # Start the decode on the frame grid as well.
                        lead = min(n, len(self._seam_left))
                        lead -= (self._committed_sample - lead) % self._frame(rate)
                        if lead > 0:
                            before = self._seam_left[-lead:]
                results = self._transcribe_paragraph_parts(
                    chunk, rate, cut, before=before, after=after,
                    left=self._left_at(self._committed_sample))
                join = self._part_join
                if cut:
                    self.voice_cut_s += getattr(self._engine, "last_voice_cut_s", 0.0)
                preview = " ".join(t for t, _ in results if t)
                with self._state_lock:
                    if self._finalized or self._stop_event.is_set():
                        return  # finalize owns the tail now — discard, tail re-covers it
                    first = len(self._committed_texts)
                    for text, brk in results:
                        if text:
                            self._committed_texts.append(text)
                            self._para_flags.append(brk)
                    if (self._voice is not None and not cut
                            and self._committed_sample < self._voice.head_horizon()):
                        self._head_pending.append({
                            "at": self._committed_sample, "audio": chunk.copy(),
                            "first": first, "n": len(self._committed_texts) - first,
                            "conf": (conf_at, len(self._conf))})
                    if preview:
                        print(f"[Stream] Committed {boundary / rate:.1f}s: {len(preview)} chars")
                    # A chunk with no words (noise) breaks the chain: the next
                    # join's left side would be noise, not the words before it.
                    self._seam_left = (
                        chunk[-int(self.SEAM_LEFT * rate):].copy()
                        if preview else None)
                    # Advance even when the chunk transcribed empty (pure noise) so
                    # a noisy environment can't make the window grow unbounded.
                    # Sink write sits inside the same locked commit: a tick that
                    # loses the finalize race returns above and never writes, so
                    # the tail (which re-covers its audio) can't be duplicated.
                    # trim_silence: a chunk that transcribed to NO words is a
                    # silent/noise span the user left running. Skip storing it —
                    # it has no words for playback or retry, so dropping it only
                    # shrinks the local WAV. Speech chunks are always stored.
                    if self._audio_sink is not None and (
                            preview or not self._trim_silence):
                        self._audio_sink.write(chunk, rate)
                    self._committed_sample += boundary
                    # Inside the locked commit: a decode finalize discarded
                    # must not describe a cut that was never made.
                    self._left = (self._committed_sample, join) if join else None
                    self._recorder.drop_audio_before(self._committed_sample)
                    # The caption window's start just moved — the previous
                    # hypothesis no longer aligns with it.
                    self._prev_hyp_words = []
                    committed_now = " ".join(t for t in self._committed_texts if t)
                self._hypothesis_out(committed_now)
                return

        # The stable-hypothesis pass feeds BOTH live captions and live injection.
        # Run it whenever either consumer is active.
        want_captions = bool(self._captions and self._on_caption)
        want_inject = bool(self._live_inject and self._on_inject and not self._stream_frozen)
        want_spec = self._spec_decode_due(audio, rate, uncommitted_secs)
        if want_captions or want_inject or want_spec:
            # Use the SAME context as finalize() so the live hypothesis tracks the
            # text that will actually be injected — a context-free hypothesis
            # reads noticeably rougher than the final pass. Display-only for
            # captions; for injection only the LOCK_LAG-lagged prefix is emitted.
            #
            # Two guards keep us from surfacing words the user never said:
            #  1. Trim the trailing ~0.25s — that's the half-spoken word the
            #     model would otherwise have to guess at.
            #  2. LocalAgreement: only the word-prefix that two consecutive
            #     hypotheses agree on. A guess that changes next tick is withheld.
            trim = int(self.CAPTION_TAIL_TRIM * rate)
            cap_audio = audio[:-trim] if len(audio) > trim + int(rate * 0.6) else audio
            hyp = self._engine.transcribe(
                cap_audio, rate,
                context_words=self._context_with_committed(),
                hotwords_str=self._hotwords,
                blocking=False,   # skip the tick if the engine is busy
                finalize_text=False,
            ).strip()
            if not hyp:
                # Engine busy (skipped tick) or nothing spoken since the commit
                # frontier. Leave the caption showing its last text — updating
                # it with committed-only would visibly shrink then regrow.
                return
            if want_spec:
                self._last_spec = time.monotonic()
                self._hypothesis_out(" ".join(
                    [t for t in self._committed_texts if t] + [hyp]))
            stable: list[str] = []
            words = hyp.split()
            if self._prev_hyp_words:
                n = 0
                for a, b in zip(self._prev_hyp_words, words):
                    # Punctuation/caps on a word often settle one tick
                    # later than the word itself — compare bare words.
                    if a.strip(".,!?;:").lower() != b.strip(".,!?;:").lower():
                        break
                    n += 1
                stable = words[:n]
            else:
                # First hypothesis: nothing to agree with yet — withhold
                # only the in-flight final word instead of showing nothing.
                stable = words[:-1]
            self._prev_hyp_words = words
            # ── Captions ──
            if want_captions:
                shown_hyp = " ".join(stable)
                if shown_hyp or self._committed_texts:
                    # Full transcript-so-far, not a trailing window: the popup tails
                    # the newest words itself and lets the user scroll back through
                    # everything said. Strings this size are trivial to rejoin.
                    shown = " ".join(
                        [t for t in self._committed_texts if t]
                        + ([shown_hyp] if shown_hyp else [])
                    )
                    self._on_caption(shown)
            # ── Live injection (append-only) ──
            if want_inject:
                committed_words = " ".join(self._committed_texts).split()
                pause = bool(stable and self._tail_is_quiet(audio, rate))
                if pause:
                    # Speaker paused: no upcoming words will push the tail past
                    # LOCK_LAG, so the withheld words would sit untyped until
                    # the next commit or hotkey release. The pause itself is
                    # the stability signal — flush the whole agreed hypothesis.
                    locked_hyp = stable
                else:
                    locked_hyp = stable[:-self.LOCK_LAG] if len(stable) > self.LOCK_LAG else []
                self._emit_locked(committed_words + locked_hyp, pause_flush=pause)

    @staticmethod
    def _norm_word(w: str) -> str:
        return w.strip(".,!?;:\"'").lower()

    def _quiet_profile(
        self, audio: np.ndarray, rate: int
    ) -> tuple[list[int], float, float]:
        """Scan for paragraph-length quiet runs. Returns (split_points,
        lead_secs, trail_secs): sample indices at the middle of each INTERNAL
        quiet run at least PARAGRAPH_PAUSE long, plus the quiet durations at
        the chunk's edges. Edge runs are never split points here — the carry
        logic in _transcribe_paragraph_parts joins them across boundaries."""
        win = max(1, int(self.SILENCE_WIN * rate))
        n_wins = len(audio) // win
        dur = len(audio) / rate
        if n_wins < 1:
            return [], dur, dur
        rms = np.sqrt(
            np.mean(
                audio[: n_wins * win].reshape(n_wins, win).astype(np.float64) ** 2,
                axis=1,
            )
        )
        quiet = rms < self.PARAGRAPH_RMS
        need = max(1, int(round(self.PARAGRAPH_PAUSE / self.SILENCE_WIN)))
        lead = 0
        for q in quiet:
            if not q:
                break
            lead += 1
        trail = 0
        for q in quiet[::-1]:
            if not q:
                break
            trail += 1
        splits: list[int] = []
        run = 0
        for i, q in enumerate(quiet):
            if q:
                run += 1
            else:
                if run >= need and run < i:  # internal run only, never leading
                    splits.append((i - run // 2) * win)
                run = 0
        return splits, lead * self.SILENCE_WIN, trail * self.SILENCE_WIN

    def _left_at(self, sample: int) -> Optional[tuple]:
        """The join left by the pass that ended exactly at `sample`, if any."""
        left = self._left
        return left[1] if left and left[0] == sample else None

    def _frame(self, rate: int) -> int:
        return max(1, int(round(self.FRAME * rate)))

    @staticmethod
    def _with_context(part: np.ndarray, before: Optional[np.ndarray],
                      after: Optional[np.ndarray]) -> tuple[np.ndarray, dict]:
        """`part` with the real audio either side of it, and the engine
        argument that says how much of each end is context. No context gives
        the part itself and no argument: the call that shipped before."""
        lead = 0 if before is None else len(before)
        trail = 0 if after is None else len(after)
        if not lead and not trail:
            return part, {}
        pieces = [x for x in (before, part, after) if x is not None and len(x)]
        return np.concatenate(pieces), {"context": (lead, trail)}

    def _decode_part(self, part: np.ndarray, rate: int, ctx: str, conf,
                     extra: dict, left: Optional[tuple]) -> tuple[str, Optional[tuple]]:
        """One engine pass over `part`, its head settled against `left` (the
        text before it and what that pass heard after its cut; see
        join_plan). Returns the text and the same for the join after this
        part, or None when this pass has nothing to say about it."""
        conf_at = len(conf)
        text = self._engine.transcribe(
            part, rate,
            context_words=ctx,
            hotwords_str=self._hotwords,
            finalize_text=False,
            conf_out=conf,
            **extra,
        ).strip()
        edges = getattr(self._engine, "last_edges", None) if "context" in extra else None
        if left:
            prev, trail, trail_at, trail_conf = left
            lead = edges["lead"] if edges else []
            drop, back, fill = join_plan(
                prev, trail, text, lead, edges["first"] if edges else None, trail_at)
            words = text.split()
            added = lead[len(lead) - back:] if back else trail[:fill]
            heard = ((edges.get("lead_conf") or [])[len(lead) - back:] if back
                     else list(trail_conf)[:fill])
            # The confidence record follows the words: align() reads it in
            # spoken order, and a word with no entry would take the next
            # same word's.
            for w in words[:drop]:
                import phrase_learning
                key = phrase_learning.normalise_word(w)
                for k in range(conf_at, len(conf)):
                    if conf[k][0] == key:
                        del conf[conf_at:k + 1]
                        break
            if added:
                clean = getattr(self._engine, "clean_words", None)
                if clean is not None:
                    added = clean(" ".join(added), self._hotwords).split()
                conf[conf_at:conf_at] = [e for group in heard for e in group]
            if drop or added:
                text = " ".join(added + words[drop:])
        if not edges or not text or not extra["context"][1]:
            return text, None
        return text, (text, edges["trail"], edges["trail_at"],
                      edges.get("trail_conf") or [])

    def _transcribe_paragraph_parts(
        self, chunk: np.ndarray, rate: int, voice_spans=None, conf_out=None,
        before: Optional[np.ndarray] = None, after: Optional[np.ndarray] = None,
        left: Optional[tuple] = None
    ) -> list[tuple[str, bool]]:
        """Transcribe a chunk, split at paragraph-length pauses when
        auto-paragraphs is on. Returns (text, break_before) pairs and updates
        the boundary-spanning quiet carry. Context chains across the parts so
        a split never costs recognition accuracy. voice_spans (chunk-relative
        sample ranges of someone else's voice) are handed to the engine only
        when there are any, so without them every call is the one that
        shipped before voice isolation. `before` and `after` are the audio
        either side of the chunk (see CONTEXT); a chunk with voice spans is
        decoded without them. `left` is the join before the chunk and
        `self._part_join` is left holding the join after it (see join_head)."""
        base_ctx = self._context_with_committed()
        conf = self._conf if conf_out is None else conf_out
        self._part_join = None
        if voice_spans:
            before = after = left = None
        if not self._auto_paragraphs:
            extra = {"voice_spans": list(voice_spans)} if voice_spans else {}
            chunk, around = self._with_context(chunk, before, after)
            extra.update(around)
            text, self._part_join = self._decode_part(
                chunk, rate, base_ctx, conf, extra, left)
            return [(text, False)]
        splits, lead_q, trail_q = self._quiet_profile(chunk, rate)
        first_break = (self._carry_quiet + lead_q) >= self.PARAGRAPH_PAUSE
        if lead_q >= (len(chunk) / rate) - 1e-6:
            # Whole chunk is silence — keep accumulating across chunks so a
            # very long pause spanning several commits still counts in full.
            self._carry_quiet += len(chunk) / rate
        else:
            self._carry_quiet = trail_q
        # With context, a split gets its neighbouring audio too: a long
        # mumble reads as a pause, and the words either side of a split made
        # inside one were lost ("I don't know").
        inner = 0
        if before is not None or after is not None:
            inner = int(self.CONTEXT * rate)
            grid = self._frame(rate)
            splits = [s - (self._committed_sample + s) % grid for s in splits]
        parts: list[tuple[int, np.ndarray]] = []
        prev = 0
        for s in splits:
            parts.append((prev, chunk[prev:s]))
            prev = s
        parts.append((prev, chunk[prev:]))
        out: list[tuple[str, bool]] = []
        ctx = base_ctx
        for i, (at, part) in enumerate(parts):
            if len(part) < int(rate * 0.25):
                self._part_join = None
                continue
            mine = relative_spans(voice_spans, at, at + len(part)) if voice_spans else []
            extra = {"voice_spans": mine} if mine else {}
            if inner and not mine:
                end = at + len(part)
                lead = min(inner, at)
                lead -= lead % grid
                part, around = self._with_context(
                    part,
                    before if i == 0 else chunk[at - lead:at],
                    after if i == len(parts) - 1 else chunk[end:end + inner])
                extra.update(around)
            # The join before this part: the caller's for the part that opens
            # the chunk, the part before's otherwise.
            text, self._part_join = self._decode_part(
                part, rate, ctx, conf, extra, left if at == 0 else self._part_join)
            if not text:
                continue
            # Parts after the first surviving one were separated from it by a
            # paragraph-length pause by construction.
            out.append((text, first_break if not out else True))
            ctx = f"{ctx} {text}".strip()
        if not out:
            return [("", False)]
        return out

    # Voice isolation judges and cuts in 16 kHz samples. A microphone that
    # opened at another rate (44.1 or 48 kHz fallback) is never filtered.
    VOICE_RATE = 16000

    def _drop_voice(self, why: str) -> None:
        voice, self._voice = self._voice, None
        self._head_pending = []
        if voice is not None:
            voice.close()
            print(f"[Stream] Voice isolation off for this dictation: {why}")

    def _settle_head(self, rate: int, at_stop: bool = False) -> None:
        """Voice isolation: once the start of the dictation is decided, put
        right the chunks committed before it was. A chunk that was all
        someone else loses its text (no decode); one that was partly someone
        else is decoded again with the cut, on the worker. At the stop only
        the free case runs, so the stop never pays for a decode."""
        voice = self._voice
        if voice is None or not self._head_pending:
            return
        head = voice.spans(head_only=True)
        if not head:
            if voice.head_settled():
                self._head_pending = []     # began with the user: nothing to fix
            return
        pending, self._head_pending = self._head_pending, []
        conf_shift = 0      # earlier chunks' confidence lists changed length
        for ch in pending:
            n = len(ch["audio"])
            cut = relative_spans(head, ch["at"], ch["at"] + n)
            if not cut:
                continue
            covered = sum(e - s for s, e in cut) >= n
            if not covered and (at_stop or self._stop_event.is_set()):
                continue    # the key is up: a decode now would cost the stop
            new_conf: list = []
            texts: list[str] = []
            if not covered:
                keep_carry = self._carry_quiet
                try:
                    texts = [t for t, _ in self._transcribe_paragraph_parts(
                        ch["audio"], rate, cut, conf_out=new_conf) if t]
                finally:
                    self._carry_quiet = keep_carry
            with self._state_lock:
                if self._finalized and not at_stop:
                    return
                first = ch["first"]
                # Same number of entries, so seam decodes keyed by entry stay
                # in step: the new text goes in the chunk's first slot.
                joined = " ".join(texts)
                for i in range(ch["n"]):
                    self._committed_texts[first + i] = joined if i == 0 else ""
                # The join after this chunk described the text just replaced.
                self._left = None
                a, b = ch["conf"][0] + conf_shift, ch["conf"][1] + conf_shift
                self._conf[a:b] = new_conf
                conf_shift += len(new_conf) - (b - a)
                self.voice_cut_s += sum(e - s for s, e in cut) / rate
            print(f"[Stream] Voice isolation: start of the dictation was someone "
                  f"else; chunk at {ch['at'] / rate:.1f}s "
                  f"{'dropped' if covered else 're-decoded'}")

    def _spec_decode_due(self, audio: np.ndarray, rate: int,
                         uncommitted_secs: float) -> bool:
        """Whether this tick runs a hypothesis decode for the AI check. At
        most every SPEC_EVERY seconds, only with SPEC_MIN_AUDIO of uncommitted
        speech, and only while the user is audibly talking: the release comes
        after they stop, so a decode started in a pause is the one most likely
        to still hold the engine when the final tail decode wants it."""
        if self._on_hypothesis is None or uncommitted_secs < self.SPEC_MIN_AUDIO:
            return False
        if time.monotonic() - self._last_spec < self.SPEC_EVERY:
            return False
        n = int(self.SPEC_VOICE_WIN * rate)
        if n <= 0 or len(audio) < n:
            return False
        tail = audio[-n:].astype(np.float64)
        return float(np.sqrt(np.mean(tail * tail))) >= self.PAUSE_FLUSH_RMS

    def _hypothesis_out(self, text: str) -> None:
        if self._on_hypothesis is None or not text:
            return
        try:
            self._on_hypothesis(text)
        except Exception as e:
            print(f"[Stream] Hypothesis consumer error: {e}")

    def _tail_is_quiet(self, audio: np.ndarray, rate: int) -> bool:
        """True when the trailing PAUSE_FLUSH_QUIET seconds of the uncommitted
        window are silence — the speaker has paused. Uses an absolute floor, so
        a noisy room simply never flushes early (fail-safe: behaves as before)."""
        n = int(self.PAUSE_FLUSH_QUIET * rate)
        if n <= 0 or len(audio) < n:
            return False
        tail = audio[-n:].astype(np.float64)
        return float(np.sqrt(np.mean(tail * tail))) < self.PAUSE_FLUSH_RMS

    def _emit_locked(self, locked: list[str], pause_flush: bool = False) -> None:
        """Append-only live injection. `locked` is the confident word list so far
        (committed words + lagged agreed hypothesis). Emit whatever extends what
        we already typed. Never retracts — the app's finalize reconcile owns
        correction. on_inject's return contract: True = landed, None = target
        not focused right now (skip, retry next tick), False = transport failure
        (freeze for the rest of the dictation)."""
        # Once finalize has begun (stop_event set) it owns the document — a
        # straggler tick must NOT inject after the reconcile has started, or it
        # would append past the corrected text and desync the char count.
        if self._stop_event.is_set() or self._finalized:
            return
        n_have = len(self._injected_words)
        if n_have > len(locked):
            return  # locked shrank this tick — wait for it to regrow
        # Agreement check on the recent frontier ONLY (last 6 words). A commit
        # re-transcription can reword text far behind the frontier; requiring
        # full-prefix agreement made emission stall permanently ("live typing
        # just stops"). Old-text correctness belongs to the finalize reconcile.
        start = max(0, n_have - 6)
        diverged = any(
            self._norm_word(a) != self._norm_word(b)
            for a, b in zip(self._injected_words[start:n_have],
                            locked[start:n_have])
        )
        if diverged:
            self._hold_ticks += 1
            if self._hold_ticks <= 4:
                return  # hypothesis churn — usually settles within a tick or two
            # Persistent rewording at the frontier (a commit changed words we
            # already typed): keep the stream flowing anyway — finalize repairs
            # the wording. A frozen stream reads far worse than a small drift.
        self._hold_ticks = 0
        new_words = list(locked[n_have:])
        if not new_words:
            return
        if n_have == 0 and new_words[0] and new_words[0][0].islower():
            # Mirror polish()'s leading capital NOW: finalize() capitalises the
            # first word, and a byte-exact reconcile prefix-compare means a
            # lowercase live first char would force a FULL delete+retype of the
            # whole dictation (the exact "typed twice / truncated" corruption
            # when a transport drops keys). Capitalising here collapses the
            # reconcile to appending the terminal period. Agreement compares
            # via _norm_word (case-folded), so this never breaks the prefix check.
            new_words = [new_words[0][0].upper() + new_words[0][1:], *new_words[1:]]
        # Restore a previously withheld pause period only if the model STILL
        # ends the sentence there (next word starts a capital). If it re-read
        # the pause as mid-sentence, the period silently disappears — which is
        # exactly what the document needs.
        lead = ""
        if self._injected_text:
            lead = " "
            if self._pending_punct and 0 < n_have <= len(locked):
                prev = locked[n_have - 1]
                if prev and prev[-1] in ".!?" and new_words[0][:1].isupper():
                    lead = prev[-1] + " "
        # A pause flush carries the model's utterance-final period even when the
        # user merely paused mid-sentence. Hold that punctuation back; the next
        # chunk decides whether it was real (see above).
        new_pending = ""
        if pause_flush and new_words[-1] and len(new_words[-1]) > 1 \
                and new_words[-1][-1] in ".!?":
            new_pending = new_words[-1][-1]
            new_words = [*new_words[:-1], new_words[-1][:-1]]
        chunk = lead + " ".join(new_words)
        ok = None
        try:
            ok = self._on_inject(chunk)
        except Exception as e:
            print(f"[Stream] live-inject emit error: {e}")
            ok = False
        if ok is None:
            # Target not foreground right now (toast, brief alt-tab). Nothing
            # was typed and no state changed — emission resumes automatically
            # when focus returns. This must NOT freeze the stream: a transient
            # focus flick used to kill live typing for the whole dictation.
            return
        if ok:
            self._injected_words.extend(new_words)
            self._injected_text += chunk
            self._pending_punct = new_pending
        else:
            # Transport genuinely failed — stop emitting so we can't leave a
            # gap in the document; the finalize reconcile appends the rest.
            self._stream_frozen = True
            print("[Stream] live-inject frozen (emit transport failed)")

    def _find_commit_point(
        self, audio: np.ndarray, rate: int, uncommitted_secs: float
    ) -> Optional[int]:
        """Latest natural pause in the eligible region, or (past FORCE_COMMIT_AT)
        the quietest window. Returns a sample index into `audio` or None."""
        win = max(1, int(self.SILENCE_WIN * rate))
        lo = int(self.MIN_HEAD * rate)
        hi = len(audio) - int(self.KEEP_TAIL * rate)
        if hi - lo < win * self.SILENCE_RUN:
            return None

        seg = audio[lo:hi]
        n_wins = len(seg) // win
        if n_wins < self.SILENCE_RUN:
            return None
        rms = np.sqrt(
            np.mean(
                seg[: n_wins * win].reshape(n_wins, win).astype(np.float64) ** 2,
                axis=1,
            )
        )
        thr = max(0.006, float(np.percentile(rms, 20)) * 1.5)

        run = 0
        best_end = None
        for i, v in enumerate(rms):
            if v < thr:
                run += 1
                if run >= self.SILENCE_RUN:
                    best_end = i  # latest qualifying run wins
            else:
                run = 0
        if best_end is not None:
            # Middle of the quiet run — clean cut inside the pause
            mid_win = best_end - self.SILENCE_RUN // 2
            return lo + mid_win * win

        if uncommitted_secs >= self.FORCE_COMMIT_AT:
            return lo + int(np.argmin(rms)) * win + win // 2
        return None

    def _seam_wanted(self, uncommitted_secs: float) -> bool:
        """True when the join after the newest committed chunk needs a (better)
        seam decode. A chunk ending in "?", "!" or an ellipsis needs none:
        repair_seam never touches those."""
        if self._seam_left is None or not self._committed_texts:
            return False
        if self._committed_texts[-1].rstrip()[-1:] in "!?…":
            return False
        have = self._seam_texts.get(len(self._committed_texts))
        if have is not None and have[0] >= self.SEAM_SIDE - 1e-6:
            return False
        if uncommitted_secs >= self.SEAM_SIDE:
            return True
        return have is None and uncommitted_secs >= self.SEAM_MIN_RIGHT

    def _decode_seam(self, right: np.ndarray, rate: int) -> None:
        """Decode the newest committed chunk's end together with the start of
        `right` (audio from the commit frontier on) and keep the text for
        finalize. Runs on the worker only, never on the stop path."""
        key = len(self._committed_texts)
        right = right[: int(self.SEAM_SIDE * rate)]
        text = self._engine.transcribe(
            np.concatenate([self._seam_left, right]), rate,
            hotwords_str=self._hotwords,
            finalize_text=False,
        ).strip()
        with self._state_lock:
            if self._finalized or key != len(self._committed_texts):
                return
            self._seam_texts[key] = (len(right) / rate, text)

    def _context_with_committed(self) -> str:
        tail = " ".join(" ".join(self._committed_texts).split()[-30:])
        return f"{self._context} {tail}".strip()

    # ------------------------------------------------------------------

    def finalize(self) -> tuple[str, Optional[np.ndarray], int]:
        """Stop the worker, stop the recorder, transcribe the remaining tail and
        return (full_text, tail_audio, sample_rate). Call exactly once, from the
        stop-recording path. tail_audio is the audio the final text's last part
        came from (None if nothing was captured)."""
        with self._state_lock:
            if self._finalized:
                return "", None, self._recorder.active_sample_rate
            self._finalized = True

        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)

        rate = max(1, self._recorder.active_sample_rate)
        offset_before = self._recorder.dropped_samples
        audio = self._recorder.stop()
        if self._voice is not None and rate != self.VOICE_RATE:
            self._drop_voice(f"microphone at {rate} Hz")
        voice = self._voice
        if voice is not None:
            # Stop judging now; the stop only reads what was judged while the
            # user talked, so it costs no model time here.
            voice.close()

        if voice is not None and self._head_pending and audio is not None:
            voice.feed(offset_before, audio)
            self._settle_head(rate, at_stop=True)
        with self._state_lock:
            committed_sample = self._committed_sample
            committed_texts = list(self._committed_texts)
            para_flags = list(self._para_flags)
            seams = {k: t for k, (_r, t) in self._seam_texts.items()}
            left = self._left_at(committed_sample)

        tail: Optional[np.ndarray] = None
        if audio is not None and len(audio) > 0:
            rel = committed_sample - offset_before
            tail = audio[rel:] if 0 < rel < len(audio) else (None if rel >= len(audio) else audio)

        tail_entries: list[tuple[str, bool]] = []
        if tail is not None and len(tail) >= rate * 0.25:
            cut = None
            if voice is not None and audio is not None:
                voice.feed(offset_before, audio)
                tail_at = offset_before + (len(audio) - len(tail))
                cut = relative_spans(voice.spans(), tail_at, tail_at + len(tail))
            padded = np.concatenate(
                [tail, np.zeros(int(self.FINAL_PAD * rate), dtype=tail.dtype)])
            # The same decode as ever; `left` only settles a word the last
            # commit already wrote (text work, no model time at the stop).
            tail_entries = self._transcribe_paragraph_parts(
                padded, rate, cut, left=left)
            if cut:
                self.voice_cut_s += getattr(self._engine, "last_voice_cut_s", 0.0)
        if voice is not None:
            print(f"[Stream] Voice isolation: {voice.windows} windows judged while "
                  f"talking ({voice.embed_ms} ms), {self.voice_cut_s:.1f}s of "
                  f"someone else cut")

        entries = list(zip(committed_texts, para_flags))
        entries += [(t, b) for t, b in tail_entries if t]
        full = self._assemble_paragraphs(entries, seams)
        if full and hasattr(self._engine, "polish"):
            full = self._engine.polish(full)
        return full, tail, rate

    @staticmethod
    def _assemble_paragraphs(entries: list[tuple[str, bool]],
                             seams: Optional[dict[int, str]] = None) -> str:
        """Join (text, break_before) entries into paragraph text. A paragraph
        break needs BOTH signals to agree: the pause said "break" AND the text
        reads like a boundary (previous part ends a sentence with .!? and the
        next starts with a capital). Anything less is mid-sentence thinking:
        the parts join as one paragraph, and a chunk-final period contradicted
        by a lowercase continuation is dropped (the model ends every pause
        with a period, even mid-sentence). Punctuation is never invented here.
        The old behaviour of supplying a period at an unpunctuated break
        produced ",." artefacts and paragraph breaks in the middle of a
        sentence whenever the speaker paused to think. With auto-paragraphs
        off every flag is False and this reduces to a space-joined string.

        `seams` maps an entry's index to the seam decode of the join before it.
        repair_seam settles the stop at every join first, so a stop it removes
        can never start a paragraph."""
        paras: list[list[str]] = [[]]
        for idx, (text, brk) in enumerate(entries):
            if not text:
                continue
            if paras[-1]:
                paras[-1][-1], text = repair_seam(
                    paras[-1][-1], text, (seams or {}).get(idx))
                prev = paras[-1][-1].rstrip()
                nxt = text.lstrip()
                if brk and prev and prev[-1] in ".!?" and nxt[:1].isupper():
                    paras.append([])
                elif prev and prev[-1] == "." and not prev.endswith("...") \
                        and nxt[:1].islower():
                    # Pause-induced period, lowercase continuation: the model
                    # re-read the pause as mid-sentence — the period goes.
                    paras[-1][-1] = prev[:-1].rstrip()
            paras[-1].append(text)
        para_strs = [" ".join(" ".join(p).split()) for p in paras]
        return "\n\n".join(p for p in para_strs if p)

    def abort(self) -> None:
        """Cancel path — just stop the worker; caller handles the recorder."""
        with self._state_lock:
            self._finalized = True
        self._stop_event.set()
        if self._voice is not None:
            self._voice.close()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)

    @property
    def confidence(self) -> list:
        """The recogniser's own (word, confidence) pairs for this dictation, in
        spoken order. Empty when the engine could not supply them, which makes
        every phrase-learning gate fail closed."""
        return list(self._conf)

    @property
    def committed_text(self) -> str:
        return " ".join(t for t in self._committed_texts if t)

    @property
    def injected_text(self) -> str:
        """The exact string live-injected into the target while speaking (drives
        the finalize reconcile). Empty if live-inject was off or nothing landed."""
        return self._injected_text

    @property
    def stream_frozen(self) -> bool:
        """True if live-injection stopped early (an emit failed / focus was lost) —
        the caller must NOT backspace-reconcile; append the remainder instead."""
        return self._stream_frozen
