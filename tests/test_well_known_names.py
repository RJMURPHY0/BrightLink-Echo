"""A well-known name the engine garbled ("Parthy" for Karpathy, 1 Jan 2027).

The engine heard what was said, so no sound-alike rule or name bias could
reach it: only the AI check knows who "an AI guy" with "rules" is. These pin
the three things that make that safe: the check is told it may do it, told
whom it must leave alone, and may still only touch a word the engine itself
was unsure of. The real-model proof is tools/name_fix_eval.py.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ai_refiner
import name_learning
import speculative_fix as sf
import word_confidence

PROMPT = ai_refiner.REFINE_PROMPTS["context_fix"]

# What the engine scored on a replay of the real recording.
CONF = [("what's", 0.81), ("his", 0.88), ("name", 0.97), ("um", 0.99),
        ("something", 0.85), ("called", 0.78), ("parthy", 0.65), ("he's", 0.9),
        ("like", 1.0), ("an", 0.99), ("ai", 1.0), ("guy", 0.78), ("and", 0.94),
        ("like", 0.97), ("you", 1.0), ("have", 1.0), ("like", 0.98),
        ("the", 1.0), ("rules", 1.0), ("of", 0.96), ("parthy", 0.76)]
INJECTED = ("What's his name? there's something called Parthy. He's like an AI "
            "guy, and like you have like the rules of Parthy.")
PROPOSED = INJECTED.replace("Parthy", "Karpathy")


class PromptTests(unittest.TestCase):
    def test_check_may_restore_a_well_known_name(self):
        self.assertIn("Well-known names the engine garbled", PROMPT)
        self.assertIn("(kind 4)", PROMPT)

    def test_check_must_leave_people_the_speaker_deals_with(self):
        self.assertIn("a colleague, customer, supplier, neighbour", PROMPT)
        self.assertIn("even when it resembles a famous name", PROMPT)

    def test_check_may_not_add_a_first_name_nobody_said(self):
        self.assertIn("a surname alone stays a surname alone", PROMPT)

    def test_kinds_are_counted_right(self):
        self.assertIn("these four kinds of error", PROMPT)
        for n in ("1. ", "2. ", "3. ", "4. "):
            self.assertIn("\n" + n if n != "1. " else n, PROMPT)


class GateTests(unittest.TestCase):
    def test_unsure_name_reaches_the_offer_both_times(self):
        out = word_confidence.restrict_to_unsure(INJECTED, PROPOSED, CONF)
        self.assertEqual(out, PROPOSED)

    def test_a_name_the_engine_was_sure_of_is_left(self):
        sure = [(w, 0.95) for w, _c in CONF]
        out = word_confidence.restrict_to_unsure(INJECTED, PROPOSED, sure)
        self.assertEqual(out, INJECTED)

    def test_only_the_unsure_one_changes(self):
        mixed = list(CONF)
        mixed[-1] = ("parthy", 0.93)
        out = word_confidence.restrict_to_unsure(INJECTED, PROPOSED, mixed)
        self.assertEqual(out.count("Karpathy"), 1)
        self.assertTrue(out.endswith("the rules of Parthy."))


class NameFixTests(unittest.TestCase):
    """speculative_fix.is_name_fix: the one fix outside the speaker's list
    that is applied without asking."""

    def _swap(self, before, after):
        (sw,) = sf.derive_swaps(before, after)
        return sw

    def test_a_misspelt_name_mid_sentence_is_one(self):
        self.assertTrue(sf.is_name_fix(self._swap(
            "something called Parthy, he's an AI guy",
            "something called Karpathy, he's an AI guy")))
        self.assertTrue(sf.is_name_fix(self._swap(
            "then Sam Oltman said that", "then Sam Altman said that")))
        self.assertTrue(sf.is_name_fix(self._swap(
            "a talk by Andre Kapathi about", "a talk by Andrej Karpathy about")))

    def test_plain_words_are_never_one(self):
        # What the real model got wrong before (2026-11-20).
        self.assertFalse(sf.is_name_fix(self._swap(
            "they were all clawed up", "they were all crashed up")))
        self.assertFalse(sf.is_name_fix(self._swap(
            "a claw around the moon tonight", "a claw around the mood tonight")))
        self.assertFalse(sf.is_name_fix(self._swap(
            "I used clawed for the code", "I used Claude for the code")))

    def test_a_sentence_opening_capital_proves_nothing(self):
        self.assertFalse(sf.is_name_fix(self._swap(
            "It was late. Parthy said so", "It was late. Karpathy said so")))
        self.assertFalse(sf.is_name_fix(self._swap(
            "Parthy said so", "Karpathy said so")))

    def test_a_different_name_is_not_a_spelling(self):
        self.assertFalse(sf.is_name_fix(self._swap(
            "I spoke to Dario about lunch", "I spoke to Maria about lunch")))
        self.assertFalse(sf.is_name_fix(self._swap(
            "the Dario Amaday essay", "the Dario Amodei essay")))   # 0.50: an offer

    def test_short_names_and_rewordings_are_left(self):
        self.assertFalse(sf.is_name_fix(self._swap(
            "ask Jon about it", "ask Jan about it")))
        self.assertEqual(sf.derive_swaps("ask Parthy now", "ask Andrej Karpathy now"), [])


class NameFixApplyTests(unittest.TestCase):
    def _name_swap(self):
        (sw,) = sf.derive_swaps("something called Parthy, he's like an AI guy",
                                "something called Karpathy, he's like an AI guy")
        sw.name = True
        return sw

    def test_both_times_it_was_said_when_the_engine_was_unsure(self):
        out, n = sf.apply_swaps(INJECTED, [self._name_swap()], CONF)
        self.assertEqual(out, PROPOSED)
        self.assertEqual(n, 2)

    def test_never_without_the_engines_scores(self):
        self.assertEqual(sf.apply_swaps(INJECTED, [self._name_swap()]), (INJECTED, 0))
        self.assertEqual(sf.apply_swaps(INJECTED, [self._name_swap()], []), (INJECTED, 0))

    def test_never_a_word_the_engine_was_sure_of(self):
        sure = [(w, 0.95) for w, _c in CONF]
        self.assertEqual(sf.apply_swaps(INJECTED, [self._name_swap()], sure),
                         (INJECTED, 0))
        mixed = list(CONF)
        mixed[-1] = ("parthy", 0.93)
        out, n = sf.apply_swaps(INJECTED, [self._name_swap()], mixed)
        self.assertEqual(n, 1)
        self.assertTrue(out.endswith("the rules of Parthy."))

    def test_line_breaks_and_a_listed_swap_still_work_beside_it(self):
        text = "Hi Jo,\n\nsomething called Parthy, he used clawed for it"
        conf = [("hi", 0.99), ("jo", 0.99), ("something", 0.9), ("called", 0.9),
                ("parthy", 0.6), ("he", 0.99), ("used", 0.99), ("clawed", 0.99),
                ("for", 0.99), ("it", 0.99)]
        (listed,) = sf.derive_swaps("he used clawed for it", "he used Claude for it")
        out, n = sf.apply_swaps(text, [self._name_swap(), listed], conf)
        self.assertEqual(out, "Hi Jo,\n\nsomething called Karpathy, he used Claude for it")
        self.assertEqual(n, 2)

    def test_the_same_surname_beside_another_first_name_is_left(self):
        # Codex review, 1 Jan 2027: the colleague was renamed too.
        text = ("Can you check what Satya Nadela said, and ask Priya Nadela "
                "in accounts to chase it.")
        conf = [(w.strip(".,").lower(), 0.97) for w in text.split()]
        conf = [(w, 0.6 if w == "nadela" else c) for w, c in conf]
        (sw,) = sf.derive_swaps("check what Satya Nadela said, and",
                                "check what Satya Nadella said, and")
        sw.name = True
        out, n = sf.apply_swaps(text, [sw], conf)
        self.assertEqual(n, 1)
        self.assertIn("Satya Nadella said", out)
        self.assertIn("Priya Nadela in accounts", out)

    def test_a_first_name_that_is_also_a_word_still_marks_another_person(self):
        # Codex review 3, 1 Jan 2027: "Will Nadela in accounts" was renamed.
        text = ("Can you check what Satya Nadela said, and ask Will Nadela "
                "in accounts to chase it.")
        conf = [(w.strip(".,").lower(), 0.97) for w in text.split()]
        conf = [(w, 0.6 if w == "nadela" else c) for w, c in conf]
        (sw,) = sf.derive_swaps("check what Satya Nadela said, and",
                                "check what Satya Nadella said, and")
        sw.name = True
        out, n = sf.apply_swaps(text, [sw], conf)
        self.assertEqual(n, 1)
        self.assertIn("Will Nadela in accounts", out)

    def test_punctuation_between_two_words_means_two_names(self):
        # A bare name put right is still put right after a comma that follows
        # somebody else's first name: the comma says they are two people.
        text = "Ask Priya, Parthy said it was fine."
        conf = [("ask", 0.97), ("priya", 0.97), ("parthy", 0.6), ("said", 0.97),
                ("it", 0.97), ("was", 0.97), ("fine", 0.97)]
        out, n = sf.apply_swaps(text, [self._name_swap()], conf)
        self.assertEqual((out, n), ("Ask Priya, Karpathy said it was fine.", 1))

    def test_a_fix_made_beside_a_first_name_stays_with_that_person(self):
        # Codex review 4, 2 Jan 2027: the AI put "Sam Oltman" right and left
        # "my colleague Oltman" alone; the live check renamed both.
        text = ("Sam Oltman spoke about OpenAI. My colleague Oltman sent "
                "the invoice.")
        conf = [(w.strip(".,").lower(), 0.97) for w in text.split()]
        conf = [(w, 0.6 if w == "oltman" else c) for w, c in conf]
        (sw,) = sf.derive_swaps("Sam Oltman spoke about OpenAI.",
                                "Sam Altman spoke about OpenAI.")
        sw.name = True
        out, n = sf.apply_swaps(text, [sw], conf)
        self.assertEqual(n, 1)
        self.assertEqual(out, "Sam Altman spoke about OpenAI. My colleague "
                              "Oltman sent the invoice.")

    def test_a_plain_sentence_opener_is_nobodys_first_name(self):
        # Codex review 5, 2 Jan 2027: "The"/"Then" before the name must not
        # stop the same name being put right later in the dictation.
        for opener in ("The", "Then", "So"):
            text = f"{opener} Parthy spoke today. I met Parthy after."
            conf = [(w.strip(".,").lower(), 0.97) for w in text.split()]
            conf = [(w, 0.6 if w == "parthy" else c) for w, c in conf]
            (sw,) = sf.derive_swaps(f"{opener} Parthy spoke today.",
                                    f"{opener} Karpathy spoke today.")
            sw.name = True
            out, n = sf.apply_swaps(text, [sw], conf)
            self.assertEqual(
                (out, n),
                (f"{opener} Karpathy spoke today. I met Karpathy after.", 2))

    def test_an_opener_that_is_also_a_first_name_still_ties_the_fix(self):
        text = "Will Smit said so. My colleague Smit sent the invoice."
        conf = [(w.strip(".,").lower(), 0.97) for w in text.split()]
        conf = [(w, 0.6 if w == "smit" else c) for w, c in conf]
        (sw,) = sf.derive_swaps("Will Smit said so.", "Will Smith said so.")
        sw.name = True
        out, n = sf.apply_swaps(text, [sw], conf)
        self.assertEqual(
            (out, n),
            ("Will Smith said so. My colleague Smit sent the invoice.", 1))

    def test_a_surname_said_alone_later_is_left_to_the_offer(self):
        text = "Ask Priya, Nadela said it was fine."
        conf = [("ask", 0.97), ("priya", 0.97), ("nadela", 0.6), ("said", 0.97),
                ("it", 0.97), ("was", 0.97), ("fine", 0.97)]
        (sw,) = sf.derive_swaps("check what Satya Nadela said, and",
                                "check what Satya Nadella said, and")
        sw.name = True
        self.assertEqual(sf.apply_swaps(text, [sw], conf), (text, 0))

    def test_the_release_pays_next_to_nothing_for_it(self):
        import time
        words = ("the quick brown fox jumps over the lazy dog and " * 170).split()
        text = " ".join(words[:800] + ["Parthy,"] + words[800:1500] + ["Parthy."])
        conf = ([(w, 0.97) for w in words[:800]] + [("parthy", 0.6)]
                + [(w, 0.97) for w in words[800:1500]] + [("parthy", 0.7)])
        # Best of five after one warm-up: the cost of the code, not of a busy
        # machine or a first import (one cold run failed this on 2 Jan 2027).
        sf.apply_swaps(text, [self._name_swap()], conf)
        best = None
        for _ in range(5):
            t0 = time.perf_counter()
            out, n = sf.apply_swaps(text, [self._name_swap()], conf)
            ms = (time.perf_counter() - t0) * 1000
            best = ms if best is None else min(best, ms)
            self.assertEqual(n, 2)
        self.assertLess(best, 60, f"{best:.1f} ms on a 1,500 word dictation")


class _NameRefiner:
    """Stands in for the AI: knows who the AI guy is once it is told."""
    last_relay_error = ""
    is_available = True

    def __init__(self):
        self.calls = []

    def context_fix(self, text, names=""):
        self.calls.append(text)
        return text.replace("Parthy", "Karpathy") if "AI guy" in text else text


def _wait(cond, timeout=3.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class LiveCheckTests(unittest.TestCase):
    def _fixer(self, ref, names=""):
        f = sf.SpeculativeFixer(ref, lambda t: names, paragraphs=False)
        f.MIN_GAP = 0.0
        self.addCleanup(f.stop)
        return f

    def test_the_sentence_being_spoken_is_checked_and_tells_who_is_meant(self):
        ref = _NameRefiner()
        f = self._fixer(ref)
        f.feed("What's his name? There's something called Parthy. "
               "He's like an AI guy and you have")
        self.assertTrue(_wait(lambda: f._swaps))
        self.assertIn("He's like an AI guy", ref.calls[0])
        self.assertTrue(f._swaps[0].name)
        f.stop()
        out, n, _h, _t = f.apply_fixes(INJECTED, CONF)
        self.assertEqual((out, n), (PROPOSED, 2))

    def test_a_one_sentence_dictation_is_reached(self):
        # 147 of 420 real dictations were one sentence: never checked before.
        ref = _NameRefiner()
        f = self._fixer(ref)
        f.feed("so I was reading what Parthy said, the AI guy, about")
        self.assertTrue(_wait(lambda: ref.calls))
        self.assertTrue(_wait(lambda: f._swaps))

    def test_a_few_words_are_not_worth_a_call(self):
        ref = _NameRefiner()
        f = self._fixer(ref)
        f.feed("so I was")
        import time
        time.sleep(0.7)
        self.assertEqual(ref.calls, [])

    def test_a_name_the_speaker_listed_is_never_rewritten(self):
        import vocab_context
        ref = _NameRefiner()
        f = self._fixer(ref, vocab_context.LIST_MARK + "Parthy.")
        f.feed("There's something called Parthy. He's like an AI guy and you have")
        self.assertTrue(_wait(lambda: ref.calls))
        import time
        time.sleep(0.2)
        self.assertEqual(f._swaps, [])

    def test_a_listed_full_name_is_not_rewritten_through_its_surname(self):
        # Codex review 2, 1 Jan 2027.
        import time
        import vocab_context

        class _Ref(_NameRefiner):
            def context_fix(self, text, names=""):
                self.calls.append(text)
                return text.replace("Nadela", "Nadella")

        ref = _Ref()
        f = self._fixer(ref, vocab_context.LIST_MARK + "Satya Nadela.")
        f.feed("Can you check what Satya Nadela said about Copilot. Then we can")
        self.assertTrue(_wait(lambda: ref.calls))
        time.sleep(0.2)
        self.assertEqual(f._swaps, [])

    def test_checks_of_the_spoken_sentence_alone_are_capped(self):
        ref = _NameRefiner()
        f = self._fixer(ref)
        f.TAIL_CALLS = 2
        import time
        for k in range(1, 8):
            f.feed("so " + " ".join(["word"] * (10 * k)))
            time.sleep(0.12)
        self.assertLessEqual(len(ref.calls), 2)
        self.assertEqual(f.stats["tail_calls"], len(ref.calls))

    def test_the_same_fix_is_kept_once(self):
        ref = _NameRefiner()
        f = self._fixer(ref)
        import time
        for extra in ("", " some more words here now", " some more words here now and yet more of them"):
            f.feed("There's something called Parthy and he's like an AI guy" + extra)
            time.sleep(0.15)
        self.assertTrue(_wait(lambda: f._swaps))
        time.sleep(0.2)
        self.assertEqual(len(f._swaps), 1)


class LearningTests(unittest.TestCase):
    """name_learning: accepting a corrected name teaches it, names only."""

    def test_the_accepted_name_and_how_it_was_heard(self):
        self.assertEqual(
            name_learning.accepted_name_lessons(INJECTED, PROPOSED, CONF),
            [{"heard": "parthy", "term": "Karpathy"}])

    def test_heard_clearly_teaches_the_name_but_no_rule(self):
        sure = [(w, 0.95) for w, _c in CONF]
        self.assertEqual(
            name_learning.accepted_name_lessons(INJECTED, PROPOSED, sure),
            [{"heard": None, "term": "Karpathy"}])
        self.assertEqual(
            name_learning.accepted_name_lessons(INJECTED, PROPOSED, None),
            [{"heard": None, "term": "Karpathy"}])

    def test_a_real_first_name_never_becomes_a_rule(self):
        before = "I watched a talk by Andre Kapathi about neural nets"
        after = "I watched a talk by Andrej Karpathy about neural nets"
        conf = [(w.lower(), 0.97) for w in before.split()]
        conf[6] = ("kapathi", 0.55)       # "Andre" said clearly, the surname not
        self.assertEqual(
            name_learning.accepted_name_lessons(before, after, conf),
            [{"heard": None, "term": "Andrej Karpathy"}])

    def test_an_accepted_ai_rewrite_of_plain_words_teaches_nothing(self):
        for before, after in (
                ("I used clawed for the code today", "I used Claude for the code today"),
                ("a claw around the moon tonight", "a claw around the mood tonight"),
                ("we meet on Monday at ten", "we meet on Tuesday at ten"),
                ("send it to the team please", "Please send it to the team.")):
            self.assertEqual(name_learning.accepted_name_lessons(before, after, None), [])

    def test_one_of_their_own_names_is_never_the_heard_side(self):
        self.assertEqual(name_learning.accepted_name_lessons(
            INJECTED, PROPOSED, CONF, own_terms=["Parthy"]), [])

    def test_a_surname_is_learned_with_its_first_name(self):
        # Codex review, 1 Jan 2027: "nadela" alone would rename a colleague.
        import text_expansion
        before = "Can you check what Satya Nadela said about Copilot"
        after = "Can you check what Satya Nadella said about Copilot"
        conf = [(w.lower(), 0.97) for w in before.split()]
        conf[5] = ("nadela", 0.6)
        lessons = name_learning.accepted_name_lessons(before, after, conf)
        self.assertEqual(lessons, [{"heard": "satya nadela", "term": "Satya Nadella"}])
        vocab = [{"id": "1", "term": "Satya Nadella", "sounds_like": ["satya nadela"]}]
        later = "Ask Priya Nadela in accounts, then read what Satya Nadela wrote."
        self.assertEqual(
            text_expansion.apply_vocabulary(later, vocab),
            "Ask Priya Nadela in accounts, then read what Satya Nadella wrote.")

    def test_a_first_name_that_is_also_a_word_still_goes_with_the_surname(self):
        # Codex review 2, 1 Jan 2027: "smit" alone renamed Priya Smit.
        import text_expansion
        before = "I had a call with Will Smit about the invoice"
        after = "I had a call with Will Smith about the invoice"
        conf = [(w.lower(), 0.97) for w in before.split()]
        conf[6] = ("smit", 0.6)
        lessons = name_learning.accepted_name_lessons(before, after, conf)
        self.assertEqual(lessons, [{"heard": "will smit", "term": "Will Smith"}])
        vocab = [{"id": "1", "term": "Will Smith", "sounds_like": ["will smit"]}]
        later = "Please ask Priya Smit about the invoice"
        self.assertEqual(text_expansion.apply_vocabulary(later, vocab), later)

    def test_a_sentence_opening_first_name_teaches_nothing(self):
        # Codex review 4, 2 Jan 2027: it used to teach the bare surname
        # "Smith", and the vocabulary's sounds-alike pass then renamed a
        # colleague called Priya Smyth. "Will" here may be his first name or
        # the verb, so the surname cannot be tied to one person: the offer is
        # simply made again next time.
        before = "It was late. Will Smit said the invoice was wrong"
        after = "It was late. Will Smith said the invoice was wrong"
        conf = [(w.strip(".").lower(), 0.6) for w in before.split()]
        self.assertEqual(
            name_learning.accepted_name_lessons(before, after, conf), [])

    def test_a_name_after_a_plain_opener_is_taught_as_a_name_by_itself(self):
        before = "It was late. Then Parthy said the invoice was wrong"
        after = "It was late. Then Karpathy said the invoice was wrong"
        conf = [(w.strip(".").lower(), 0.97) for w in before.split()]
        conf[4] = ("parthy", 0.6)
        self.assertEqual(
            name_learning.accepted_name_lessons(before, after, conf),
            [{"heard": "parthy", "term": "Karpathy"}])

    def test_an_everyday_word_people_are_called_is_not_a_plain_opener(self):
        # Codex review 6, 2 Jan 2027: "Long Parthy" taught a bare "parthy"
        # rule that then renamed "Priya Parthy".
        before = "It was late. Long Parthy said the invoice was wrong"
        after = "It was late. Long Karpathy said the invoice was wrong"
        conf = [(w.strip(".").lower(), 0.97) for w in before.split()]
        conf[4] = ("parthy", 0.6)
        self.assertEqual(
            name_learning.accepted_name_lessons(before, after, conf), [])
        for w in ("Long", "Bell", "Day", "Will", "May"):
            self.assertFalse(sf.is_opener_only(w), w)
        for w in ("The", "Then", "So", "And", "But"):
            self.assertTrue(sf.is_opener_only(w), w)

    def test_the_owner_is_whoever_was_signed_in_when_the_key_went_down(self):
        # Reviews 5 and 6: read at the press, not when the offer appears.
        import inspect
        import app as app_mod
        src = inspect.getsource(app_mod.WhisperFlowApp)
        self.assertIn("self._rec_owner = self._account_email()", src)
        self.assertIn('who=getattr(self, "_rec_owner", None)', src)

    def test_a_fix_accepted_under_another_account_teaches_nothing(self):
        # Codex review 4: A dictates, signs out, B signs in and presses
        # Replace on the offer that survived. A's name must not land in B's
        # vocabulary.
        import app as app_mod
        from types import SimpleNamespace
        from unittest import mock

        fake = SimpleNamespace(
            config=SimpleNamespace(learn_accepted_names=True),
            _account_email=lambda: "b@example.com",
            _user_entries=lambda kind: [],
            app_window=None)
        with mock.patch("word_fixes.apply_learned") as learned:
            app_mod.WhisperFlowApp._learn_accepted_names(
                fake, INJECTED, PROPOSED, CONF, owner="a@example.com")
            learned.assert_not_called()
            app_mod.WhisperFlowApp._learn_accepted_names(
                fake, INJECTED, PROPOSED, CONF, owner="b@example.com")
            learned.assert_called_once()

    def test_names_are_never_joined_across_a_sentence_end(self):
        # Codex review 2: "parthy microsoft" -> "Karpathy Microsoft".
        before = "So I read what Parthy. Microsoft released an update"
        after = "So I read what Karpathy. Microsoft released an update"
        conf = [(w.strip(".").lower(), 0.97) for w in before.split()]
        conf[4] = ("parthy", 0.6)
        self.assertEqual(
            name_learning.accepted_name_lessons(before, after, conf),
            [{"heard": "parthy", "term": "Karpathy"}])

    def test_a_word_of_one_of_their_own_terms_teaches_nothing(self):
        before = "Can you check what Satya Nadela said about Copilot"
        after = "Can you check what Satya Nadella said about Copilot"
        conf = [(w.lower(), 0.6) for w in before.split()]
        self.assertEqual(name_learning.accepted_name_lessons(
            before, after, conf, own_terms=["Priya Nadela"]), [])

    def test_once_accepted_the_same_slip_is_fixed_locally_and_can_be_undone(self):
        import text_expansion
        import vocab_store
        import word_fixes

        class _Cfg:
            def __init__(self):
                self.vocabulary, self.snippets, self.custom_vocabulary = {}, {}, ""

            def save_async(self):
                pass

        cfg, email = _Cfg(), "someone@example.com"
        lessons = name_learning.accepted_name_lessons(INJECTED, PROPOSED, CONF)
        undo = word_fixes.apply_learned(cfg, lessons, email)
        self.assertEqual(len(undo), 1)
        vocab = vocab_store.load(cfg, "vocabulary", email)
        later = "I was reading what Parthy wrote about agents."
        self.assertEqual(text_expansion.apply_vocabulary(later, vocab),
                         "I was reading what Karpathy wrote about agents.")
        self.assertIn("Karpathy", word_fixes.summary(lessons))
        # A second acceptance of the same thing changes nothing more.
        self.assertEqual(word_fixes.apply_learned(cfg, lessons, email), [])
        word_fixes.undo_learned(cfg, undo, email)
        self.assertEqual(vocab_store.load(cfg, "vocabulary", email), [])


if __name__ == "__main__":
    unittest.main()
