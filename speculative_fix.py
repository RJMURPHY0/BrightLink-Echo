"""
The AI accuracy check and paragraph planner, run WHILE the user is speaking.

Echo's stop must stay instant, so nothing here ever runs at the release. While
the user talks, the streaming session hands over its text so far (`feed`). A
background thread checks each finished sentence once (`context_fix` with the
speaker's names) and, every few sentences, asks where the paragraphs go. At the
release the app calls `apply_fixes` and `apply_paragraphs`, which only read
what is already known: no network, no wait.

Fixes are kept as small word swaps with the words either side ("and clawed
or" -> "and Claude or"), not as whole sentences, because the final decode can
differ from the text heard mid-speech in punctuation or a word elsewhere in
the sentence; a swap whose surrounding words are still there still applies.
Paragraph breaks are kept as the first words of each sentence that starts one.

The sentence still being spoken is checked too, once it is long enough to
mean something and again as it grows: half of all dictations are one sentence
or end before a second one does (Echo's own log, 420 dictations to 1 Jan 2027:
39% of sentences checked before the paste, none at all in 199). Sending it
also hands the check the words that come AFTER an earlier one, which is what
tells it who "Parthy, he's like an AI guy" is.

Two kinds of fix are applied without asking. A swap INTO a name the speaker
listed, as before. And a name put right for a name (`is_name_fix`): a word the
engine itself wrote with a capital in the middle of a sentence, swapped for a
capitalised word spelt much like it, and only where the engine was unsure of
it at the release. Every other change stays the pop-up offer's job.

Whatever was not checked before the release (the last second or two of speech)
is left as the engine wrote it and the app offers the usual post-paste check.
"""

import difflib
import re
import threading
import time
from typing import Callable, Optional

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=\S)")
_PUNCT = ".,!?;:\"'()"
_KEY_WORDS = 6


def _bare(w: str) -> str:
    return w.strip(_PUNCT).lower()


def sentences(text: str) -> list:
    return [s for s in _SENT_SPLIT.split((text or "").strip()) if s.strip()]


def _norm(s: str) -> str:
    return " ".join(_bare(w) for w in s.split() if _bare(w))


def sentence_key(s: str) -> str:
    return " ".join(_norm(s).split()[:_KEY_WORDS])


class _Swap:
    __slots__ = ("left", "old", "right", "new", "raw", "opens", "name",
                 "left_raw", "right_raw", "left_opens")

    def __init__(self, left, old, right, new, raw=(), opens=False,
                 left_raw="", right_raw="", left_opens=False):
        self.left, self.old, self.right, self.new = left, old, right, new
        self.raw = tuple(raw)       # the old words as written, capitals kept
        self.opens = bool(opens)    # the swap starts a sentence
        self.name = False           # a name-for-name fix (is_name_fix)
        # The word either side as written, "" where punctuation stands
        # between it and the swap (another clause or sentence: never part of
        # the same name).
        self.left_raw = left_raw
        self.right_raw = right_raw
        self.left_opens = bool(left_opens)   # the left word starts a sentence

    def __repr__(self):
        kind = " (name)" if self.name else ""
        return (f"<{self.left} [{' '.join(self.old)}] {self.right} -> "
                f"{' '.join(self.new)}{kind}>")

    def key(self) -> tuple:
        return (self.left, self.old, self.right, self.new, self.name)


def derive_swaps(before: str, after: str) -> list:
    """Small word swaps that turn `before` into `after`, each with the bare
    words either side of it. Insertions and deletions are dropped (the check
    may not add or remove words), as is any swap touching a number."""
    a = before.split()
    b = after.split()
    ab = [_bare(w) for w in a]
    bb = [_bare(w) for w in b]
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ab, bb, autojunk=False).get_opcodes():
        if op != "replace":
            continue
        if not (1 <= i2 - i1 <= 4 and 1 <= j2 - j1 <= 4):
            continue
        old = tuple(ab[i1:i2])
        new = tuple(w.strip(_PUNCT) for w in b[j1:j2])
        if any(re.search(r"\d", w) for w in old + new):
            continue
        if not all(old) or not all(new):
            continue
        # Words may join into a name ("chat gbt" -> "ChatGPT", "pine cone" ->
        # "Pinecone") or split, but only when the letters still spell it.
        # "clawed cloud" -> "Claude" and "has cloud" -> "Claude" drop a word
        # the speaker said (real-model check, 2026-11-20). Same for a swap of
        # several words at once: "clawed cloud" -> "Claude Code" (a claw
        # shaped cloud in a Halloween scene) rewrote two words.
        if len(old) > 1 or len(new) > 1:
            a_l = "".join(old)
            b_l = "".join(w.lower() for w in new)
            if difflib.SequenceMatcher(None, a_l, b_l).ratio() < 0.75:
                continue
        left = ab[i1 - 1] if i1 > 0 else None
        right = ab[i2] if i2 < len(ab) else None
        raw = tuple(w.strip(_PUNCT) for w in a[i1:i2])
        opens = i1 == 0 or a[i1 - 1].rstrip("\"')")[-1:] in ".!?"
        left_raw = right_raw = ""
        if i1 > 0 and not _ends_clause(a[i1 - 1]):
            left_raw = a[i1 - 1].strip(_PUNCT)
        if i2 < len(a) and not _ends_clause(a[i2 - 1]):
            right_raw = a[i2].strip(_PUNCT)
        left_opens = i1 == 1 or (
            i1 > 1 and a[i1 - 2].rstrip("\"')")[-1:] in ".!?")
        out.append(_Swap(left, old, right, new, raw, opens,
                         left_raw, right_raw, left_opens))
    return out


def _ends_clause(tok: str) -> bool:
    """The word is followed by punctuation, so the next word starts another
    clause or sentence."""
    return (tok or "").rstrip("\"')")[-1:] in ".,!?;:"


# Function words that are also given names. Opening a sentence, "Will Smit
# said" may be a man called Will or the verb.
_ALSO_FIRST_NAMES = frozenset({"will", "may"})


def is_opener_only(tok: str) -> bool:
    """A function word that cannot be somebody's first name ("Then", "So",
    "The"): where it opens a sentence its capital says nothing about the name
    after it."""
    w = (tok or "").strip(_PUNCT)
    low = w.lower()
    if not w[:1].isupper() or low in _ALSO_FIRST_NAMES:
        return False
    try:
        import text_expansion
        # Function words only (articles, pronouns, conjunctions, auxiliaries:
        # a closed class). The wider everyday list holds words people are
        # called ("Long", "Bell", "Day"), and in doubt it is a name: the fix
        # stays tied and nothing is taught (review 6, 2 Jan 2027).
        return low in text_expansion._FUNCTION_WORDS
    except Exception:
        return False


def is_name_word(tok: str) -> bool:
    """A word that reads as part of somebody's name: a capital, and not an
    everyday word that merely opens a sentence ("Then", "Also"). When in
    doubt it is a name, which only ever costs a fix, never a rename."""
    w = (tok or "").strip(_PUNCT)
    if len(w) < 2 or not w[:1].isupper():
        return False
    try:
        import text_expansion
        low = w.lower()
        return not (low in text_expansion._COMMON_WORDS
                    or low in text_expansion._FUNCTION_WORDS)
    except Exception:
        return True


# How alike two spellings must be for one to be the other misheard: "Parthy"
# and "Karpathy" score 0.71, "Hinten"/"Hinton" 0.83, "Kapathi"/"Karpathy" 0.80;
# "Amaday"/"Amodei" scores 0.50 and stays an offer, and "Dario"/"Maria" (0.60,
# another person, not a spelling) must stay out.
NAME_ALIKE = 0.7
NAME_MIN_LETTERS = 4


def is_name_fix(sw) -> bool:
    """A name written wrongly, put right: the only fix outside the speaker's
    own list that is applied without asking.

    Every word that changes must already be a name to the engine (it wrote a
    capital in the middle of a sentence; a sentence's first word has one
    whatever it is), must become a capitalised word, and the two spellings
    must be much alike. Same number of words, two at most. That leaves out
    what the real model got wrong before ("all clawed" -> "all crashed",
    "moon" -> "mood": plain words, no capital) and any rewording."""
    raw, new = getattr(sw, "raw", ()), sw.new
    if not raw or len(raw) != len(new) or len(new) > 2:
        return False
    changed = 0
    for k, (o, n) in enumerate(zip(raw, new)):
        if o.lower() == n.lower():
            continue
        changed += 1
        if k == 0 and sw.opens:
            return False
        if not (o[:1].isupper() and n[:1].isupper()):
            return False
        if len(o) < NAME_MIN_LETTERS or len(n) < NAME_MIN_LETTERS:
            return False
        if difflib.SequenceMatcher(None, o.lower(), n.lower(),
                                   autojunk=False).ratio() < NAME_ALIKE:
            return False
    return changed > 0


def _unsure_tokens(text: str, recorded) -> Optional[list]:
    """[[bool per space-separated token] per line] of `text`: True only where
    every word of the token has a KNOWN confidence under the engine's unsure
    line (word_confidence.UNSURE). None when there is no record to go on, so
    a name fix, which needs one, is not applied. One pass over the text."""
    if not recorded:
        return None
    try:
        import word_confidence as wc
        conf = wc.by_offset(text, recorded)
    except Exception as exc:
        print(f"[SpecFix] confidence unavailable, name fixes skipped: {exc}")
        return None
    starts = sorted(conf)
    out, pos, j = [], 0, 0
    for line in text.split("\n"):
        row, p = [], pos
        for tok in line.split(" "):
            end = p + len(tok)
            while j < len(starts) and starts[j] < p:
                j += 1
            k, seen, unsure = j, 0, True
            while k < len(starts) and starts[k] < end:
                seen += 1
                unsure = unsure and wc.is_unsure(conf[starts[k]])
                k += 1
            row.append(bool(seen) and unsure)
            p = end + 1
        out.append(row)
        pos += len(line) + 1
    return out


def _is_listed(words, names_block: str, left=None, right=None) -> bool:
    """Whether the swapped-in words are exactly one of the NAMES handed to the
    check: only the comma-separated list after vocab_context.LIST_MARK, never
    the block's own wording (a search of the whole block let "there" ->
    "here" through because the header says "written here", review
    2026-11-20)."""
    phrase = " ".join(words).strip().lower()
    if not phrase or not names_block:
        return False
    import vocab_context
    names = [n.lower() for n in vocab_context.listed_names(names_block)]
    if phrase in names:
        return True
    # Part of a longer name, with the rest of that name right beside it:
    # "John Smit" -> "John Smith" swaps only "Smith" (review 2026-11-20).
    new = [_bare(w) for w in words]
    for n in names:
        parts = [_bare(w) for w in n.split()]
        k = len(new)
        for i in range(len(parts) - k + 1):
            if parts[i:i + k] != new:
                continue
            if (i > 0 and left == parts[i - 1]) or (
                    i + k < len(parts) and right == parts[i + k]):
                return True
    return False


def apply_swaps(text: str, swaps, recorded=None) -> tuple:
    """Apply each swap wherever its words AND its neighbours appear. Returns
    (text, number applied). Line breaks are kept: only spaces inside a line
    are ever rewritten.

    A name fix (`sw.name`) is matched on the misspelt name alone, so the same
    name said again later in the dictation is put right too, but only where
    the engine wrote it with a capital and `recorded` (its own word scores)
    says it was unsure of it. With no scores no name fix is applied. A fix
    made beside a capitalised word (a first name) is applied only beside that
    word: the same surname elsewhere may be somebody else."""
    if not text or not swaps:
        return text, 0
    lines = text.split("\n")
    unsure = (_unsure_tokens(text, recorded)
              if any(getattr(sw, "name", False) for sw in swaps) else None)
    applied = 0
    for li, line in enumerate(lines):
        toks = line.split(" ")
        bare = [_bare(t) for t in toks]
        flags = unsure[li] if unsure is not None and li < len(unsure) else None
        for sw in swaps:
            n = len(sw.old)
            is_name = getattr(sw, "name", False)
            if is_name and (flags is None or len(flags) != len(toks)):
                continue
            i = 0
            while i + n <= len(toks):
                if tuple(bare[i:i + n]) != sw.old:
                    i += 1
                    continue
                if is_name:
                    ok = all(
                        sw.old[k] == _bare(sw.new[k])
                        or (flags[i + k]
                            and toks[i + k].lstrip(_PUNCT)[:1].isupper())
                        for k in range(n))
                    # The same surname beside ANOTHER first name is another
                    # person: "Satya Nadela" put right must leave "Priya
                    # Nadela in accounts" alone (review, 1 Jan 2027).
                    # Any capital beside it that is not the word the fix
                    # was made beside is taken as another person's name,
                    # everyday word or not ("Will Nadela in accounts"): in
                    # doubt the engine's text stands and the offer decides.
                    if (ok and i > 0 and bare[i - 1] != sw.left
                            and not _ends_clause(toks[i - 1])):
                        ok = not toks[i - 1].lstrip(_PUNCT)[:1].isupper()
                    if (ok and i + n < len(toks) and bare[i + n] != sw.right
                            and not _ends_clause(toks[i + n - 1])):
                        ok = not toks[i + n].lstrip(_PUNCT)[:1].isupper()
                    # A fix made beside a capitalised word ("Sam Oltman") is
                    # about that person: it is applied only beside that word.
                    # "My colleague Oltman" later on is somebody the AI left
                    # alone, and a surname said by itself is left to the
                    # offer (review 4, 2 Jan 2027). A name put right with no
                    # capital beside it ("called Parthy") still goes
                    # everywhere it was said, and so does one whose only
                    # capital neighbour is a plain sentence opener ("Then
                    # Parthy said"), which is nobody's first name.
                    if (ok and sw.left_raw[:1].isupper()
                            and not (sw.left_opens
                                     and is_opener_only(sw.left_raw))):
                        ok = (i > 0 and bare[i - 1] == sw.left
                              and not _ends_clause(toks[i - 1]))
                    if ok and sw.right_raw[:1].isupper():
                        ok = (i + n < len(toks) and bare[i + n] == sw.right
                              and not _ends_clause(toks[i + n - 1]))
                else:
                    left_ok = ((sw.left is None and i == 0)
                               or (i > 0 and bare[i - 1] == sw.left))
                    right_ok = ((sw.right is None and i + n == len(toks))
                                or (i + n < len(toks) and bare[i + n] == sw.right))
                    ok = left_ok and right_ok
                if not ok:
                    i += 1
                    continue
                first, last = toks[i], toks[i + n - 1]
                lead = first[:len(first) - len(first.lstrip(_PUNCT))]
                trail = last[len(last.rstrip(_PUNCT)):]
                new = list(sw.new)
                # A plain lower-case word that opens a sentence keeps its capital.
                if new[0] == new[0].lower() and first.lstrip(_PUNCT)[:1].isupper():
                    new[0] = new[0][:1].upper() + new[0][1:]
                new[0] = lead + new[0]
                new[-1] = new[-1] + trail
                toks[i:i + n] = new
                bare[i:i + n] = [_bare(w) for w in new]
                if flags is not None:
                    flags[i:i + n] = [False] * len(new)
                applied += 1
                i += len(new)
        lines[li] = " ".join(toks)
    return "\n".join(lines), applied


class SpeculativeFixer:
    """One per dictation. Thread-safe: `feed` from the stream thread, the rest
    from the app's pipeline thread."""

    MIN_GAP = 2.0          # seconds between AI calls (relay: 60 per 5 minutes)
    MAX_CALLS = 20         # per dictation, fixes and paragraph plans together
    PLAN_EVERY = 3         # new finished sentences before the plan is redone
    PLAN_MIN = 4           # finished sentences before the first plan
    TAIL_MIN = 5           # words before the sentence being spoken rides
                           # along with a check of finished sentences
    TAIL_GROW = 8          # words before it is sent by itself, and again
                           # every this many more (a one-sentence dictation
                           # under 8 words is over before an answer could be)
    TAIL_CALLS = 8         # checks spent on it alone, so a long dictation's
                           # finished sentences always have calls left

    def __init__(self, refiner, names_for: Callable[[str], str],
                 paragraphs: bool = True, fixes: bool = True):
        self._refiner = refiner
        self._names_for = names_for
        self._want_paras = bool(paragraphs)
        self._want_fixes = bool(fixes)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopped = False
        self._latest = ""
        self._checked: set = set()          # _norm of sentences already checked
        self._swaps: list = []
        self._break_keys: set = set()
        self._planned_keys: set = set()     # every sentence the latest plan saw
        self._planned_n = 0
        self._calls = 0
        self._last_call = 0.0
        self._tail_at = -1                  # finished sentences when the tail began
        self._tail_sent = 0                 # its length in words when last sent
        self._tail_calls = 0
        self.stats = {"fix_calls": 0, "plan_calls": 0, "failed": 0,
                      "tail_calls": 0, "name_fixes": 0}
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="speculative-fix")
        self._thread.start()

    # ── stream side ──────────────────────────────────────────────────────
    def feed(self, text_so_far: str) -> None:
        with self._lock:
            if self._stopped:
                return
            self._latest = text_so_far or ""
        self._wake.set()

    # ── worker ───────────────────────────────────────────────────────────
    def _run(self) -> None:
        while True:
            self._wake.wait(0.5)
            self._wake.clear()
            with self._lock:
                if self._stopped:
                    return
                text = self._latest
            try:
                self._step(text)
            except Exception as exc:   # never lose the dictation over this
                self.stats["failed"] += 1
                print(f"[SpecFix] step failed: {type(exc).__name__}: {exc}")

    def _budget_ok(self) -> bool:
        return (self._calls < self.MAX_CALLS
                and time.monotonic() - self._last_call >= self.MIN_GAP)

    def _spend(self) -> None:
        self._calls += 1
        self._last_call = time.monotonic()

    def _step(self, text: str) -> None:
        sents = sentences(text)
        if not sents:
            return
        done = sents[:-1]            # the last one may still be being spoken
        tail = sents[-1]
        tail_n = len(tail.split())
        if self._want_fixes and self._budget_ok():
            fresh = [i for i, s in enumerate(done) if _norm(s) not in self._checked]
            if self._tail_at != len(done):      # a new sentence is being spoken
                self._tail_at, self._tail_sent = len(done), 0
            with_tail = tail_n >= self.TAIL_MIN
            tail_due = (with_tail and tail_n - self._tail_sent >= self.TAIL_GROW
                        and self._tail_calls < self.TAIL_CALLS)
            if fresh or tail_due:
                first = fresh[0] if fresh else len(done)
                ctx = done[max(0, first - 2):first]
                # The sentence being spoken goes too: it is checked early, and
                # it tells the check what the sentences before it were about.
                batch_s = ctx + [done[i] for i in fresh] + ([tail] if with_tail else [])
                batch = " ".join(batch_s)
                self._spend()
                self.stats["fix_calls"] += 1
                if not fresh:
                    self._tail_calls += 1
                    self.stats["tail_calls"] += 1
                if with_tail:
                    self._tail_sent = tail_n
                names = self._names_for(batch) or ""
                fixed = self._refiner.context_fix(batch, names)
                # Kept even after stop(): a fix that lands during the tail
                # decode is still read by apply_fixes.
                if (fixed or "") and fixed != batch:
                    # Applied without asking: a swap INTO a listed name or
                    # work word, and a misspelt name put right (is_name_fix,
                    # never one the speaker listed). The real model also
                    # "fixed" plain words wrongly ("all clawed" -> "all
                    # crashed", "moon" -> "mood"); those stay the pop-up
                    # offer's job, where the user decides.
                    swaps = []
                    for w in derive_swaps(batch, fixed):
                        if _is_listed(w.new, names, w.left, w.right):
                            swaps.append(w)
                        elif is_name_fix(w) and not _is_listed(
                                w.raw, names, w.left, w.right):
                            w.name = True
                            swaps.append(w)
                    with self._lock:
                        have = {s.key() for s in self._swaps}
                        swaps = [w for w in swaps if w.key() not in have]
                        self._swaps.extend(swaps)
                    if swaps:
                        print(f"[SpecFix] {len(swaps)} fix(es) ready: {swaps}")
                if getattr(self._refiner, "last_relay_error", "") in ("", None):
                    with self._lock:
                        for i in fresh:
                            self._checked.add(_norm(done[i]))
                else:
                    # Rate limited or offline: stop asking for this dictation.
                    self._calls = self.MAX_CALLS
                return
        if (self._want_paras and len(done) >= self.PLAN_MIN
                and len(done) - self._planned_n >= self.PLAN_EVERY and self._budget_ok()):
            self._spend()
            self.stats["plan_calls"] += 1
            idx = self._refiner.plan_paragraphs(done)
            if idx is None:
                return
            with self._lock:
                self._break_keys = {sentence_key(done[i]) for i in idx}
                self._planned_keys = {sentence_key(s) for s in done}
                self._planned_n = len(done)
            print(f"[SpecFix] paragraph plan: {len(idx)} break(s) over {len(done)} sentences")

    # ── release side (never waits) ───────────────────────────────────────
    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        self._wake.set()

    def apply_fixes(self, final_text: str, recorded=None) -> tuple:
        """(text, swaps applied, sentences checked, sentences total).

        `recorded` is the engine's (word, confidence) record for this
        dictation; a name fix is applied only with it, on unsure words."""
        with self._lock:
            swaps = list(self._swaps)
            checked = set(self._checked)
        out, n = apply_swaps(final_text, swaps, recorded)
        if n:
            self.stats["name_fixes"] = sum(
                1 for sw in swaps if sw.name and " ".join(sw.new) in out)
        sents = sentences(final_text.replace("\n", " "))
        hit = sum(1 for s in sents if _norm(s) in checked)
        return out, n, hit, len(sents)

    def paragraph_plan(self) -> tuple:
        """(break keys, keys the plan covered)."""
        with self._lock:
            return set(self._break_keys), set(self._planned_keys)


def apply_paragraphs(text: str, break_keys: set, covered_keys: set,
                     local_rules: Optional[Callable] = None) -> str:
    """Put a blank line before each sentence the plan said starts a
    paragraph; for the sentences the plan never saw (the tail), the local
    rules decide. Text that already has single line breaks (a list, an email
    layout) is left exactly as it is."""
    if not text or re.search(r"(?<!\n)\n(?!\n)", text):
        return text
    paras = text.split("\n\n")
    out_paras = []
    for para in paras:
        sents = sentences(para)
        if not sents:
            out_paras.append(para)
            continue
        groups = [[sents[0]]]
        for s in sents[1:]:
            k = sentence_key(s)
            if k in break_keys:
                groups.append([s])
            else:
                groups[-1].append(s)
        out_paras.extend(" ".join(g) for g in groups)
    joined = "\n\n".join(out_paras)
    if local_rules is not None:
        joined = local_rules(joined, covered_keys)
    return joined
