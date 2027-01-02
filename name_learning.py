"""
A name is only ever got wrong once.

The engine writes what it hears. A name it has never been told ("Karpathy")
can come out as a fragment ("Parthy"), and on a short dictation the AI check's
answer arrives after the paste (measured 1 Jan 2027: the words that say who is
meant reached the check 1.4 s before the release, and the answer takes about a
second), so the first time the fix is an offer the person accepts with one
click. This module makes that click the last one for that name.

It does not keep anything itself. It works out which NAMES an accepted
correction put right and hands them to `word_fixes`, the module History's
"Fix words" already teaches through: the name becomes an ordinary Custom
Vocabulary entry with the way the engine wrote it as a "sounds like" line,
seen, edited, removed, undone and backed up where every other one is. From
then on

  * the same slip is put right by `text_expansion.apply_vocabulary`: local,
    offline, in the pass that already runs, before the paste;
  * close slips nobody listed are caught by the fuzzy pass;
  * the AI check is handed the name as one of the speaker's own, so other
    slips of it are fixed while they are still talking.

Why not teach everything `word_fixes.learn` would: in History the person
edits the text in order to teach. Here they pressed Replace to fix one
dictation, and the text they accepted was written by the AI ("clawed" ->
"Claude" accepted once must not rewrite every "clawed"). So only a name put
right for a name teaches (`speculative_fix.is_name_fix`: a word the engine
itself wrote with a capital mid-sentence, swapped for a capitalised word
spelt much like it), and the way it was heard becomes a rule only when it
cannot be a real word or somebody else's name: the engine was unsure of it in
that dictation, it is not an everyday word, and it is not one of the person's
own terms. "Andre" for "Andrej", said clearly, teaches the name and no rule.

A surname is learned WITH the first name said beside it: "Satya Nadela" ->
"Satya Nadella" teaches that pair, so a colleague called Priya Nadela is never
renamed by it, and a correction that touches a word of one of the person's
own terms ("Priya Nadela" is in their vocabulary) teaches nothing at all
(review, 1 Jan 2027). A capital mid-sentence is part of the name whatever the
word ("Will Smit": "will" is an everyday word and still his first name);
punctuation between two words means they are not one name ("Parthy.
Microsoft released"); and where the word before opens the sentence, so its
capital proves nothing ("Will Smit said" as the first words), nothing is
learned: a bare surname in the vocabulary would rename everyone who shares
it through the sounds-alike pass, so the offer is made again next time
(review 4, 2 Jan 2027).
"""


def accepted_name_lessons(original: str, accepted: str, recorded=None,
                          own_terms=()) -> list:
    """[{"heard": str | None, "term": str}] in `word_fixes.apply_learned`'s
    shape, for each name the accepted text put right. heard None teaches the
    name alone."""
    if not original or not accepted or original == accepted:
        return []
    import speculative_fix as sf
    import word_confidence as wc
    import word_fixes
    from text_expansion import _WORD_RE, validate_sounds_like

    unsure = set()
    if recorded:
        words = [m.group(0).lower() for m in _WORD_RE.finditer(original)]
        for w, c in zip(words, wc.aligned(original, recorded)):
            if wc.is_unsure(c):
                unsure.add(w)
    own_words = set()
    for t in own_terms:
        own_words.update(m.group(0).lower() for m in _WORD_RE.finditer(t or ""))
    out, seen = [], set()
    for sw in sf.derive_swaps(original, accepted):
        if not sf.is_name_fix(sw):
            continue
        changed = [o.lower() for o, n in zip(sw.raw, sw.new)
                   if o.lower() != n.lower()]
        if not changed or any(w in own_words for w in changed):
            continue        # it rewrote one of their own names: teach nothing
        heard_words, term_words = list(sw.raw), list(sw.new)
        # The rest of the name as it was said beside it, so the lesson is
        # about this person and nobody who shares a surname. left_raw and
        # right_raw are "" across punctuation.
        left, right = sw.left_raw, sw.right_raw
        if left[:1].isupper():
            if not sw.left_opens or sf.is_name_word(left):
                heard_words.insert(0, left)
                term_words.insert(0, left)
            elif not sf.is_opener_only(left):
                # "Will Smit said" opening a sentence: first name, or "will"?
                # The surname cannot be tied to one person, and a bare
                # "Smith" in the vocabulary renames every Smyth through the
                # sounds-alike pass (review 4, 2 Jan 2027): teach nothing.
                continue
            # else "Then Smit said": a plain opener is no part of the name,
            # so this is a name said by itself and is taught as one.
        if right[:1].isupper():
            heard_words.append(right)
            term_words.append(right)
        term = " ".join(term_words).strip()
        heard = " ".join(heard_words).strip().lower()
        if not term or not heard or term.lower() in seen:
            continue
        seen.add(term.lower())
        keep = (all(w in unsure and not word_fixes._everyday(w) for w in changed)
                and validate_sounds_like(heard, term)[0])
        out.append({"heard": heard if keep else None, "term": term})
    return out
