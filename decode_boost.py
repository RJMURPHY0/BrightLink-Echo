"""
Names heard right inside the engine: a small bias in the decoder towards the
person's own vocabulary.

Without it the engine has never seen "Uniserve", writes its nearest everyday
guess, and the vocabulary pass has to repair the text afterwards from spelling
alone. Here the engine itself is told which names this person uses: when it is
choosing its next piece of a word and one that carries on a listed name scores
within `bonus` of its first choice, the name wins.

What it can never do, by construction:
  * add a word nobody said. It only ever acts on a step where the engine had
    already decided to write something (its own top choice is a real token,
    not "nothing here"), so it re-ranks between candidates and never turns
    silence into text;
  * override a clear decision. The bonus is small and fixed: a token the
    engine preferred by more than the bonus keeps its place;
  * make a guess look certain. A name piece that wins this way keeps the
    modest confidence the engine really gave it, so the word is recorded as
    unsure and the later passes may still correct it;
  * act on one or two letters. Nothing is pushed until at least three letters
    of a name would be written ("a car" must never become "Acar...").

Only human-reviewed terms may be passed in (the user's own vocabulary and the
everyday tool names), the same rule as a decoder prompt: see
.claude/rules/transcription-pipeline.md.

Matching is by the letters spelled so far, not by token ids, so every way the
engine can split a name into pieces counts. Cost: one dictionary lookup on the
steps that emit a token (a few per second of speech).
"""

from typing import Iterable, Optional

import numpy as np

# How far behind the engine's own first choice a name piece may be and still
# win, in logit units. Tuned on tools/term_bench.py and tools/wer_bench.py;
# see docs/decisions/accuracy-vocabulary.md.
DEFAULT_BONUS = 1.5
# Starting a name from nothing is the riskiest step ("under" must not become
# "Uni..."), so the first piece of a name gets a smaller push than the rest.
START_SCALE = 0.5
MIN_LETTERS = 3      # shorter terms collide with ordinary words
_TAIL_TOKENS = 24    # no listed name is longer than this many pieces
_warned = False      # one log line per run if the bias ever has to stand down


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().split())


class Booster:
    """Built once per vocabulary; `bias()` is called on every decode step."""

    def __init__(self, vocab: dict, blank: int, phrases: Iterable[str],
                 bonus: float = DEFAULT_BONUS, start_scale: float = START_SCALE):
        self._blank = int(blank)
        self._bonus = float(bonus)
        self._start = float(bonus) * float(start_scale)
        size = max(vocab) + 1
        # Token text with the word-start marker as a leading space, lowered.
        self._piece = [""] * size
        for i, tok in vocab.items():
            if i != self._blank and not (tok.startswith("<") and tok.endswith(">")):
                self._piece[i] = tok.replace("▁", " ").lower()
        self._prefixes: set = set()
        self.phrases = []
        for p in phrases:
            n = _norm(p)
            if sum(c.isalnum() for c in n) < MIN_LETTERS:
                continue
            self.phrases.append(n)
            spaced = " " + n
            for k in range(2, len(spaced) + 1):
                self._prefixes.add(spaced[:k])
        self._starts = self._candidates("")
        self._cache: dict = {}
        self.swaps = 0   # how many times a name piece was preferred (for the bench)

    def __bool__(self) -> bool:
        return bool(self.phrases)

    def _candidates(self, matched: str) -> tuple:
        """(continuing ids, starting ids) for the name text matched so far.

        Nothing is pushed until at least MIN_LETTERS letters of a name would
        be on the page: one or two letters are the start of half the language
        ("a", "in", "un"), and a push there glues an ordinary word to the next
        one. Until `matched` itself has that many letters a piece only gets
        the smaller starting push."""
        def letters(s: str) -> int:
            return sum(c.isalnum() for c in s)

        deep = letters(matched) >= MIN_LETTERS
        cont, start = [], []
        for i, piece in enumerate(self._piece):
            if not piece:
                continue
            if matched and (matched + piece) in self._prefixes:
                if deep:
                    cont.append(i)
                elif letters(matched + piece) >= MIN_LETTERS:
                    start.append(i)
            elif (piece[0] == " " and piece in self._prefixes
                    and letters(piece) >= MIN_LETTERS):
                start.append(i)
        return (np.asarray(cont, dtype=np.int64), np.asarray(start, dtype=np.int64))

    def _matched(self, tokens: list) -> str:
        """The longest run at the end of what has been written that starts at
        a word start and is the beginning of a listed name ("" for none)."""
        tail = "".join(self._piece[t] for t in tokens[-_TAIL_TOKENS:])
        at = tail.find(" ")
        while at != -1:
            if tail[at:] in self._prefixes:
                return tail[at:]
            at = tail.find(" ", at + 1)
        return ""

    def bias(self, tokens: list, logits: np.ndarray) -> np.ndarray:
        """`logits` for the next token given `tokens` written so far, with the
        name bias applied. Returns the same array untouched when the engine's
        own choice is "nothing here" or no name is in play."""
        if not self.phrases or int(logits.argmax()) == self._blank:
            return logits
        matched = self._matched(tokens) if tokens else ""
        ids = self._cache.get(matched)
        if ids is None:
            ids = self._candidates(matched) if matched else self._starts
            if len(self._cache) < 4096:
                self._cache[matched] = ids
        cont, start = ids
        top = float(logits.max())
        pick, reach = -1, top
        for group, push in ((cont, self._bonus), (start, self._start)):
            if len(group):
                j = int(group[int(np.argmax(logits[group]))])
                if float(logits[j]) + push > reach:
                    pick, reach = j, float(logits[j]) + push
        if pick < 0 or float(logits[pick]) >= top:
            return logits            # no name piece close enough, or it won anyway
        # Make the name piece the winner by holding the pieces above it just
        # below it, never by raising its own score. Its confidence then stays
        # near what the engine really gave it (well under "sure"), so the
        # passes that repair unsure words can still undo a wrong push.
        out = logits.copy()
        out[out >= logits[pick]] = logits[pick] - 1e-3
        out[pick] = logits[pick]
        self.swaps += 1
        return out


def install(asr, get_booster) -> bool:
    """Wrap the model's per-step decode so `get_booster()` (a Booster or None)
    biases it. Returns False, changing nothing, when the model is not the
    transducer shape this was written for: dictation then runs exactly as it
    did before."""
    decode = getattr(asr, "_decode", None)
    vocab = getattr(asr, "_vocab", None)
    if not callable(decode) or not isinstance(vocab, dict) \
            or getattr(asr, "_blank_idx", None) is None:
        return False

    def boosted(prev_tokens, *args, **kwargs):
        result = decode(prev_tokens, *args, **kwargs)
        # Anything unexpected (another onnx-asr version returning a different
        # shape, an error in the matcher) hands back the engine's own result:
        # the bias may fail, a dictation may not.
        try:
            booster: Optional[Booster] = get_booster()
            if booster and isinstance(result, tuple) and len(result) == 3 \
                    and isinstance(result[0], np.ndarray) and result[0].ndim == 1:
                return (booster.bias(list(prev_tokens), result[0]),) + result[1:]
        except Exception as e:
            global _warned
            if not _warned:
                _warned = True
                print(f"[NameBias] Skipped, dictation unchanged: {e}")
        return result

    asr._decode = boosted
    return True
