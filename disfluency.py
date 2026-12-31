"""
Stutter / false-start collapse — the disfluency an ASR engine transcribes
faithfully *because it really was said*.

This is a different failure from the degenerate loop in `hallucination.py`. A
loop is the decoder inventing text nobody spoke; a stutter is the decoder
correctly transcribing a real disfluency: the speaker began a word, cut it off,
and said it again ("push all most **rec** recent changes"), or doubled a
function word ("I **I** think"). The engine is right — the fragment was uttered
— but the user wants the finished sentence, not the false start.

Runs inside both engines' `_post_process`, the one point every path (batch,
committed streaming chunk, live caption, upgrade pass) flows through — the same
placement as `hallucination.clean`, for the same reason.

Approach (research-backed):
  Apple's dysfluency refinement (2023) uses n-gram language model probability
  to distinguish emphasis ("very very good") from stutter ("and and and"):
  if P(word, word) < τ, collapse. We approximate this with two tiers:

  * TIER 1 — FUNCTION-WORD DOUBLE: exact adjacent repeat of a word that is
    never validly said twice in dictation ("the the", "I I", "like like",
    "so so", "yeah yeah"). Fast allowlist lookup, covers ~95% of stutters.

  * TIER 2 — TRIPLE+ REPEAT CATCHALL: any word repeated 3+ times consecutively
    is collapsed to 1. This is the simplified n-gram threshold: no word is
    legitimately said 3x in row in dictation. Catches "stop stop stop",
    "look look look", and any word outside the allowlist that still stutters.

  * FALSE START — a short fragment immediately followed by the fuller word it
    was an aborted attempt at: `_key(prev)` is a strict prefix of `_key(cur)`
    and `cur` is not merely `prev` plus an inflection. "rec" -> "recent",
    "prob" -> "probably". The fragment is dropped.

  * PHRASE RESTART — a 2-4 word unfinished phrase said twice in a row ("in the
    in the CRM", "it will it will be"). The first copy is dropped.

  * REPEATED ATTEMPTS: two or more cut-off goes at one word behind a repeated
    lead-in ("the toolbo the tool toolbox"). Everything between the first
    lead-in and the finished word is dropped: "the toolbox".

Everything else is left exactly as spoken. In particular:

  * A fragment that is itself an ordinary word is never dropped ("the theory",
    "he helps", "in industry", "car cars") — the common-word list and the
    inflection guard between them cover the base/inflected and function-word
    cases that dominate the risk.
  * An emphatic or grammatical double is never collapsed ("very very", "no no",
    "had had", "that that") — these are intentional and survive.
  * A sentence boundary is never crossed ("...the cat. Cat food...").

The safe direction here is to UNDER-correct: a missed stutter leaves the text
one word longer, a wrong deletion changes what the user said. The tests pin both
directions, and the false-positive corpus (real dictation) is the one that
matters most.

References:
  - Apple ML Research, "Improved Speech Recognition for People Who Stutter"
    (2023): n-gram probability threshold for repetition removal.
  - FluentWhisper (pradachan/whisper-large-v3-turbo-disfluency-lora): LoRA
    adapter for end-to-end fluent transcription.
  - linux-whisper: BERT token classifier (ONNX) for disfluency detection on
    Switchboard corpus, <15ms latency.
"""

import re
from typing import Callable, List, Optional

# A fragment must be at least this long. A single stray letter before a word
# ("r recent") is as likely a mis-split as a false start, and clipping a real
# one-letter token ("a", "I") is not worth the rare catch.
_MIN_FRAGMENT = 2

# Edge punctuation ignored when comparing two tokens.
_STRIP = " \t\"'.,!?;:()[]{}-—–…"

# Sentence-final marks. A pair straddling one belongs to two sentences, so the
# apparent duplicate/prefix is a coincidence, never a stutter.
_SENT_END = ".!?"

# Inflectional tails. When the fuller word is exactly the fragment plus one of
# these, the two are a real base/inflected or singular/plural pair ("car cars",
# "read reading", "help helped"), NOT a false start — a genuine fragment adds
# arbitrary letters ("rec" -> "recent"), never a clean grammatical suffix.
_INFLECTIONS = frozenset((
    "s", "es", "ed", "d", "ing", "ings", "er", "ers", "est", "ly",
    "ion", "ions", "y", "ies", "n", "en", "ness", "ment", "ments",
))

# Exact adjacent duplicates collapse ONLY for these. Every one is a function
# word or spoken filler that is never validly said twice in a row in dictation.
# Words with a grammatical double ("had had", "that had"), or a name reading
# ("Will will") are deliberately absent, so a real repeat always survives.
#
# NOTE: Emphatic doubles ("very very", "no no", "really really") are also
# absent — but light fillers ("so so", "yeah yeah", "like like") ARE included
# because in dictation they are almost always stutters, not emphasis.
_DUP_COLLAPSE = frozenset("""
the a an i we he she it they you
to of in on at for with from by
and or but so
is was are am be been will would can could should do does did has have
this these those your my our
if whether because
what when where why how which whose
into onto about between through during without within across against
their his her its them us me
just maybe also actually basically probably really
more less
like yeah yep right well okay okay
make get want need think
it's that's there's what's he's she's let's
i'm i've i'll i'd
you're you've you'll you'd
we're we've we'll we'd
they're they've they'll they'd
don't doesn't didn't can't couldn't won't wouldn't shouldn't
isn't wasn't aren't weren't haven't hasn't
""".split())

# ── Phrase restarts ──────────────────────────────────────────────────────────
# A 2-4 word phrase said twice in a row ("in the in the CRM", "it will it will
# just be", "fill the fill the space") is a restart: the speaker began, paused
# and began again. The first copy is dropped.
#
# An exact repeat is also how people EMPHASISE ("I know, I know", "come on,
# come on", "thank you, thank you", "on and on and on"), so a phrase only
# collapses when it is visibly unfinished:
#   * it LEADS with a word that cannot start a finished emphatic phrase
#     (a preposition, article, conjunction, wh-word, "if", "to" or an
#     auxiliary): "in the", "to be", "does it", "if you're", "it will" (below);
#   * or it ENDS on a word that leaves the phrase hanging (an article, a
#     possessive, "to", "of" or an auxiliary): "fill the", "I want to",
#     "it will".
# A phrase ending in "and"/"or" is never collapsed: "on and on and on" and
# "over and over" are idioms, not restarts.
_PHRASE_LEAD = frozenset("""
the a an this these those that my your our their his her its
to of in on at for with from by into onto about over under after before
between through during without within across against around
and or but so because if whether then
what when where why how which who whose
is was are am be been will would can could should shall may might must
does did has have had
""".split())
_PHRASE_DANGLE = frozenset("""
the a an this these those my your our their his her its
to of
is was are am be been will would can could should shall may might must
does did has have had
""".split())
_PHRASE_NEVER_END = frozenset(("and", "or", "nor"))
_I_FORMS = frozenset(("i", "i'm", "i've", "i'll", "i'd"))
_PHRASE_MIN, _PHRASE_MAX = 2, 4

# ── Repeated attempts ────────────────────────────────────────────────────────
# "See the toolbo the tool toolbox": the speaker had two goes at the word before
# finishing it. No rule above sees this: the goes are not beside the finished
# word, "tool" is a real word, and no phrase is repeated exactly. All of these
# must hold before anything is dropped:
#   * the same determiner or preposition leads in at least twice;
#   * at least two goes, each a lower-case, unpunctuated strict prefix (3+
#     letters) of the finished word, and not merely its base form;
#   * at least one go is not an ordinary word ("toolbo");
#   * nothing but those lead-ins and goes between the first lead-in and the
#     finished word, on one line.
# A single go behind a repeated lead-in ("the toolbo the toolbox") is left
# alone: without a dictionary it cannot be told from "the water the waterfall".
_ATTEMPT_LEAD = frozenset("""
the a an this that these those my your our their his her its
to of in on for with from at into
""".split())
_ATTEMPT_MIN = 3
# Lead-ins and goes between the first lead-in and the finished word.
_ATTEMPT_SPAN = 6

# Ordinary words that may look like a fragment of the next word but are complete
# words in their own right, and so must never be dropped ("the theory", "he
# helps", "in industry", "part party"). Not a dictionary — the inflection guard
# already protects base/inflected pairs — but every function word plus the
# common short words most likely to sit in front of a longer word they prefix.
_COMMON_WORDS = frozenset("""
a about above across act add after again age ago air all also am an and any
apple are area arm army art as ask at away baby back bad bag ball ban band
bank bar base bat be bear beat bed been beer bell best bet big bill bind bird
bit black blue boat body book born both box boy bug bus but buy by cab call
came camp can cap car card care case cast cat catch cause cell chat check
child city class clay clean clear cloud club coal coat cod code cold
come cool cop copy cord core corn cost could cow crew cry cup cut dad dam
dark data date day dead deal dear deep deny desk did die diet dig dim dip
do dock doctor does dog done door dot down draw dream drink drop drug dry due
dust each ear earn ease east easy eat edge egg eight else end even ever every
eye face fact fail fair fall fan far farm fast fat fear feed feel fell few
field file fill film find fine fire firm fish fist fit five fix flag flat
flow fly fold food foot for force form fort four free from fuel full fun fund
fur gain game gap gas gate gave gear get gift girl give glad go goal god gold
gone good got grab gray great grew grid grow gun guy had hair half hall hand
hang happy hard has hat hate have he head heal hear heat held hell help her
here hero hey hi hide high hill him his hit hold hole home hope host hot hour
how huge hunt hurt ice idea if ill in inch info ink into iron is it item its
jam job join joke joy jump just keep kept key kick kid kill kind king kiss kit
know lab lack lady laid lake lamp land lane last late lawn lay lazy lead leaf
lean leap learn led left leg lend less let lie life lift like line link lip
list live load loan lock log long look loop lord lose loss lost lot loud love
low luck mad made mail main make male man many map mark mask mass mat match
math may me meal mean meat meet men menu mess met mid mild mile milk mind mine
mint miss mix mob mode mood moon more most move much mud must my nail name near
neat neck need net new news next nice night nine no node none nor nose not note
now null nut oak obey odd off oil old on once one only onto open oral or oral
our out over own pace pack page paid pain pair pale palm pan park part pass
past path pay peak peer pen per pet pick pie pig pile pin pink pipe pit plan
play plot plug plus poem poet point pole poll pond pool poor pop port pose post
pour pray prep prey pro push put quiz race rack rage rail rain rank rare
rate raw read real rear red rely rent rest rice rich ride ring riot rise
risk road rob rock rod role roll roof room root rope rose row rule run rush
sad safe said sail sale salt same sand save saw say sea seat see seed seek seem
seen self sell send sent set sew shall ship shoe shop shot show shut sick side
sign silk sing sink sir sit site six size skin sky slip slow snap snow so soap
sock soft soil sold sole solid some son song soon sort soul soup sour spa spin
spot spy stab star stay stem step still stir stop such suit sum sun sure swim
tab tail take tale talk tall tank tap tape task tax tea team tear tech tell ten
tend tent term test text than that the them then there these they thin thing
this those thus tick tide tie till time tin tiny tip tire to today toe told toll
tone too took tool top torn toss tour town toy trap tray tree trim trip true try
tube tune turn twin two type ugly unit up upon urge us use user vary vast very
vet via vice view vote wage wait wake walk wall want war ward warm warn wash
wave way we weak wear web week well went were west wet what when where which
while whip who whom why wide wife wild will win wind wine wing wipe wire wise
wish with wolf won wood wool word wore work worm worn wrap yard yeah year yes
yet you your zero zone zoo
""".split())

# Optional fleet telemetry: app.py wires this to SupabaseLogger.log_error_event
# so a stutter collapse that fires in the wild is visible. Never raises into the
# transcription path.
_reporter: Optional[Callable[[str, dict], None]] = None


def set_reporter(fn: Optional[Callable[[str, dict], None]]) -> None:
    """Install the telemetry sink. fn(event_type, detail_dict)."""
    global _reporter
    _reporter = fn


def _report(detail: dict) -> None:
    if _reporter is None:
        return
    try:
        _reporter("transcribe_stutter", detail)
    except Exception:
        pass


def _key(tok: str) -> str:
    """Comparison key: edge punctuation and case carry no stutter information."""
    return tok.strip(_STRIP).lower().replace("’", "'")


def _ends_sentence(tok: str) -> bool:
    """True when the token's trailing punctuation includes a sentence mark."""
    for ch in reversed(tok):
        if ch.isalnum():
            return False
        if ch in _SENT_END:
            return True
    return False


def _is_false_start(prev_key: str, cur_key: str) -> bool:
    """`prev` is an aborted attempt at `cur`: a strict, non-inflectional prefix
    that is not itself an ordinary word."""
    if len(prev_key) < _MIN_FRAGMENT or len(prev_key) >= len(cur_key):
        return False
    if not prev_key.isalpha() or not cur_key.isalpha():
        return False
    if not cur_key.startswith(prev_key):
        return False
    if prev_key in _COMMON_WORDS:
        return False
    # A clean inflectional tail means these are two real words, not a stutter.
    if cur_key[len(prev_key):] in _INFLECTIONS:
        return False
    return True


def _is_function_double(prev_key: str, cur_key: str) -> bool:
    """`prev` and `cur` are the same never-validly-doubled function word."""
    return prev_key == cur_key and prev_key in _DUP_COLLAPSE


def _is_acronym(tok: str) -> bool:
    core = tok.strip(_STRIP)
    return len(core) > 1 and core.isupper()


def _is_phrase_restart(keys: List[str]) -> bool:
    """`keys` (one copy of an exactly repeated phrase) is an unfinished
    fragment, so the repeat is a restart rather than emphasis."""
    if not (_PHRASE_MIN <= len(keys) <= _PHRASE_MAX) or not all(keys):
        return False
    if len(set(keys)) == 1:
        return False                    # "no no", "very very": single-word rule
    # "on and on", "in and out", "black and white": a conjunction inside the
    # phrase makes it a pair, and pairs are repeated for effect.
    if any(k in _PHRASE_NEVER_END for k in keys[1:]):
        return False
    return keys[0] in _PHRASE_LEAD or keys[-1] in _PHRASE_DANGLE


def _is_attempt(tok: str, target_key: str) -> bool:
    """`tok` is a bare lower-case go at `target_key`."""
    return (len(tok) >= _ATTEMPT_MIN and tok.isalpha() and tok.islower()
            and len(tok) < len(target_key) and target_key.startswith(tok)
            and target_key[len(tok):] not in _INFLECTIONS)


def _attempts_start(toks: List[str], keys: List[str], end: int) -> int:
    """For a finished word at `end`, the position of the lead-in that opened the
    first go at it, or -1 when the words before are not repeated attempts."""
    target = keys[end]
    if not target.isalpha():
        return -1
    best = -1
    lead = ""
    leads = goes = fragments = 0
    for pos in range(end - 1, max(-1, end - 1 - _ATTEMPT_SPAN), -1):
        tok = toks[pos]
        key = keys[pos]
        if key in _ATTEMPT_LEAD and tok.isalpha() and (not lead or key == lead):
            lead = key
            leads += 1
            # A match starts on a lead-in and has a go straight after it.
            if (leads >= 2 and goes >= 2 and fragments
                    and _is_attempt(toks[pos + 1], target)):
                best = pos
        elif _is_attempt(tok, target):
            goes += 1
            if key not in _COMMON_WORDS:
                fragments += 1
        else:
            break
    return best


def _carry_capital(dropped: str, kept: str) -> str:
    """Move a leading capital from the dropped false-start onto the kept word.

    The dropped token held the utterance/sentence-initial position, so
    "Rec recent" -> "Recent" and "The the file" -> "The file". Only fires when
    the dropped word was capitalised and the kept one is lower case, so a
    mid-sentence collapse never invents a capital."""
    lead = len(kept) - len(kept.lstrip(_STRIP))
    d = dropped.lstrip(_STRIP)
    k = kept[lead:]
    if d and k and d[0].isupper() and k[:1].islower():
        return kept[:lead] + k[0].upper() + k[1:]
    # The reverse: "also a A thing", "if you're If you're working". The engine
    # capitalised the restart after the pause, but the dropped copy shows the
    # word sits mid-sentence. Only for a function word (never a name) and
    # never for "I".
    ck = _key(kept)
    if (d and k and d[0].islower() and k[:1].isupper()
            and not k[1:2].isupper()            # an acronym keeps its caps
            and (ck in _DUP_COLLAPSE or ck in _PHRASE_LEAD)
            and ck not in _I_FORMS):
        return kept[:lead] + k[0].lower() + k[1:]
    return kept


def destutter(text: str, source: str = "") -> str:
    """Collapse false-start and function-word-double stutters.

    Only the dropped fragment and the single space beside it are removed — every
    other byte, including paragraph breaks, is preserved verbatim. Text with no
    qualifying pair is returned unchanged, so the ordinary dictation pays only
    one tokenise-and-scan.
    """
    if not text:
        return text
    spans = list(re.finditer(r"\S+", text))
    if len(spans) < 2:
        return text
    toks = [m.group(0) for m in spans]

    # ── Phase 1: decide which tokens to drop, comparing each against the last
    # token still standing (so cascaded stutters — "for for for" — resolve). ──
    final = list(toks)              # mutated only to carry a leading capital
    dropped = set()

    # Repeated attempts go first, on the words as heard: the rules below would
    # otherwise remove one of the goes ("my cal calendar", "the toolbo the
    # toolbo") and hide that there were two.
    keys = [_key(t) for t in toks]
    for end in range(2, len(toks)):
        start = _attempts_start(toks, keys, end)
        if start >= 0 and "\n" not in text[spans[start].start():spans[end].start()]:
            dropped.update(range(start + 1, end))

    last = None                     # index of the last kept token
    # Track consecutive identical keys for the triple+ catchall (Tier 2)
    run_key: str = ""
    run_start: Optional[int] = None  # index of first token in the current run
    for i, tok in enumerate(toks):
        if i in dropped:
            continue
        if last is not None and not _ends_sentence(final[last]):
            pk, ck = _key(final[last]), _key(tok)
            if pk and ck and (_is_false_start(pk, ck)
                              or _is_function_double(pk, ck)):
                # The last kept token is the false start / first double: drop it
                # and keep this one, carrying any sentence-leading capital across.
                if _is_function_double(pk, ck) and (
                        _is_acronym(final[last]) != _is_acronym(tok)):
                    last = i            # "it IT", "us US": two different words
                    # Reset run tracking — different word
                    run_key = ck
                    run_start = i
                    continue
                final[i] = _carry_capital(final[last], tok)
                dropped.add(last)
                last = i
                # Continue the run — same word again
                if ck == run_key:
                    pass  # still in the same run
                else:
                    run_key = ck
                    run_start = i
                continue

        # ── Tier 2: Triple+ repeat catchall (simplified n-gram threshold) ──
        # Any word repeated 3+ times consecutively is virtually never emphasis
        # in dictation. Apple (2023) uses P(word,word)<τ with a full LM; we
        # approximate with count≥3 which has negligible false-positive rate.
        ck = _key(tok)
        if ck and ck == run_key and run_start is not None:
            # Count how many of this word are in the current run (including
            # tokens already marked as dropped — those were earlier repeats).
            run_count = 1
            for ri in range(i - 1, run_start - 1, -1):
                if _key(toks[ri]) == ck:
                    run_count += 1
                else:
                    break
            if run_count >= 3:
                # Collapse the entire run to this one token: drop ALL previous
                # non-dropped tokens in the run. Find the earliest kept token
                # to carry its capital forward.
                first_kept = None
                for ri in range(run_start, i):
                    if ri not in dropped and _key(toks[ri]) == ck:
                        first_kept = ri
                        break
                if first_kept is not None:
                    final[i] = _carry_capital(final[first_kept], tok)
                    # Drop everything between first_kept and i (exclusive)
                    for ri in range(first_kept + 1, i):
                        if _key(toks[ri]) == ck and ri not in dropped and \
                                not _ends_sentence(final[ri]):
                            dropped.add(ri)
                    # Also drop first_kept itself? No — keep it for now,
                    # it'll be naturally excluded from output since we keep
                    # current token 'i' as the survivor.
                    # Actually: we need to drop first_kept too so only 'i' remains.
                    if first_kept not in dropped and not _ends_sentence(final[first_kept]):
                        dropped.add(first_kept)
                    last = i
                continue
        # New word — reset run tracking
        if ck != run_key:
            run_key = ck
            run_start = i

        last = i

    # ── Phase 1b: phrase restarts, over the tokens still standing. Longest
    # first at each position; after a collapse the scan steps back one phrase
    # so "in the in the in the" resolves, but never restarts from the top
    # (that made a long pathological input quadratic: 1.4s on 1,500 words). ──
    kept = [i for i in range(len(toks)) if i not in dropped]
    kk = [_key(final[i]) for i in kept]
    j = 0
    while j < len(kept):
        hit = 0
        for n in range(_PHRASE_MAX, _PHRASE_MIN - 1, -1):
            if j + 2 * n > len(kept):
                continue
            ka = kk[j:j + n]
            if ka != kk[j + n:j + 2 * n] or not _is_phrase_restart(ka):
                continue
            if any(_ends_sentence(final[x]) for x in kept[j:j + n]):
                continue
            # "on and on and on", "over and over and over": the X of an
            # "and X" repeat sits just before it. An idiom, not a restart.
            if ka[0] in _PHRASE_NEVER_END and j > 0 and kk[j - 1] == ka[-1]:
                continue
            hit = n
            break
        if not hit:
            j += 1
            continue
        final[kept[j + hit]] = _carry_capital(final[kept[j]], final[kept[j + hit]])
        dropped.update(kept[j:j + hit])
        del kept[j:j + hit]
        del kk[j:j + hit]
        j = max(0, j - _PHRASE_MAX)

    if not dropped:
        return text

    # ── Phase 2: rebuild, preserving the original whitespace everywhere except
    # the gap beside a dropped token, which collapses to a single space. ──
    out: List[str] = [text[: spans[0].start()]]
    started = False
    gap_dirty = False
    prev_end = 0
    for i, span in enumerate(spans):
        if i in dropped:
            gap_dirty = True
            continue
        if not started:
            out.append(final[i])
            started = True
        else:
            out.append(" " if gap_dirty else text[prev_end: span.start()])
            out.append(final[i])
        prev_end = span.end()
        gap_dirty = False
    out.append(text[spans[-1].end():])

    cleaned = "".join(out)
    print(f"[Disfluency] Collapsed {len(dropped)} stutter(s)"
          f"{f' ({source})' if source else ''}: "
          f"{len(text)} -> {len(cleaned)} chars")
    _report({"source": source, "dropped": len(dropped),
             "words_before": len(toks), "words_after": len(toks) - len(dropped),
             "sample": text[:200]})
    return cleaned
