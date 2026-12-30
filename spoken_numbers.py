"""
Spoken numbers and dates, written the way people type them.

    "the twenty-first of October"     -> "the 21st of October"
    "October the third"               -> "October the 3rd"
    "twenty five stamps"              -> "25 stamps"
    "two hundred and fifty people"    -> "250 people"
    "in twenty twenty seven"          -> "in 2027"
    "at nine thirty tomorrow"         -> "at 9:30 tomorrow"
    "version one point eight"         -> "version 1.8"
    "nine out of ten"                 -> "9 out of 10"
    "two pounds fifty each"           -> "£2.50 each"

One to nine stay words on their own ("two things", "one of them"), which is how
they are normally written, and so do first to tenth outside a date ("the first
thing", "a third of it").

A run of number words is converted only when ALL of it reads as one number, a
year, or a time. "ten fifteen minutes" and "twenty thirty people" are ranges,
not numbers, so they stay exactly as spoken. Digits already in the text are
never touched. "a hundred", "a thousand" and "a million" stay words too.

Runs inside apply_spoken_commands, before the percent and currency rules, so
"fifty four point five percent" reaches them as "54.5 percent".
"""

import re

_ONES = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine".split(), 1)}
_TEENS = {w: i for i, w in enumerate(
    "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen "
    "nineteen".split(), 10)}
_TENS = {w: i * 10 for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_TENS["fourty"] = 40
_SCALES = {"hundred": 100, "thousand": 1000, "million": 1000000}
_ORD_ONES = {w: i for i, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth".split(), 1)}
_ORD_TEENS = {w: i for i, w in enumerate(
    "tenth eleventh twelfth thirteenth fourteenth fifteenth sixteenth "
    "seventeenth eighteenth nineteenth".split(), 10)}
_ORD_TENS = {w: i * 10 for i, w in enumerate(
    "twentieth thirtieth fortieth fiftieth sixtieth seventieth eightieth "
    "ninetieth".split(), 2)}
_CARDINALS = {**_ONES, **_TEENS, **_TENS}
_ORDINALS = {**_ORD_ONES, **_ORD_TEENS, **_ORD_TENS}
_DIGITS = {**_ONES, "zero": 0, "oh": 0, "nought": 0}


def _alt(words) -> str:
    return "(?:" + "|".join(sorted(words, key=len, reverse=True)) + ")"


_SEP = r"(?:[ \t]+|-)"
_CARD = _alt([*_CARDINALS, *_SCALES])
_AND = "".join(f"|(?<={s}){_SEP}and{_SEP}{_alt(_CARDINALS)}" for s in _SCALES)
_AND_ORD = "|".join(f"(?<={s}){_SEP}and{_SEP}" for s in _SCALES)
_RUN = re.compile(
    rf"(?<![\w.,'’@-])(?P<a>a[ \t]+(?=hundred|thousand|million))?"
    rf"(?P<run>(?:zero|nought)(?=[ \t]+point[ \t]+{_alt(_DIGITS)}\b)"
    rf"|{_CARD}(?:{_SEP}(?:{_CARD}|oh(?={_SEP}{_alt(_ONES)}\b)){_AND})*"
    rf"|{_alt([*_ORD_TEENS, *_ORD_TENS])})\b"
    rf"(?P<dec>(?:[ \t]+point(?:[ \t]+{_alt(_DIGITS)}\b)+)+)?"
    rf"(?P<ord>(?:{_SEP}|{_AND_ORD}){_alt(_ORDINALS)}\b)?"
    # "Eleven Labs" is a product (tech_terms.py); "nineteen eighties" a decade.
    r"(?![\w'’]|[ \t-]*labs\b|[ \t-](?:twent|thirt|fort|fift|sixt|sevent|eight|ninet)ies\b)",
    re.IGNORECASE)

_MONTH = (r"(?:january|february|march|april|may|june|july|august|september"
          r"|october|november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct"
          r"|nov|dec)")
_CLOSE = r"(?=[ \t]*(?:[.,;:!?)\n]|$)"      # clause end; callers add words, then ")"
# "the first of October". Nothing else follows an ordinal with "of <month>".
_DAY_OF_MONTH = re.compile(
    rf"(?<![\w-])({_alt(_ORDINALS)})(?=[ \t]+of[ \t]+{_MONTH}\b)", re.IGNORECASE)
# "October the third", "October third". "In October first we need to" is not a
# date, so what follows has to look like the end of one.
_MONTH_DAY = re.compile(
    rf"\b({_MONTH}[ \t]+(?:the[ \t]+)?)({_alt(_ORDINALS)})\b(?!-)"
    + _CLOSE + r"|[ \t]+(?:at|to|until|till|through|onwards|or|and(?![ \t]+foremost)"
    r"|is|was|will|would|works|suits|looks"
    r"|twenty|nineteen|two[ \t]+thousand|\d)\b)", re.IGNORECASE)

# "twenty first class stamps", "twenty third party apps": a count, then a word
# that owns its ordinal. Only when the engine did not join it with a hyphen.
_OWNS_ORDINAL = {
    "first": re.compile(r"-|[ \t]+(?:time|timers?|class|aid|names?|years?|hand)\b",
                        re.IGNORECASE),
    "third": re.compile(r"-|[ \t]+(?:party|parties|world)\b", re.IGNORECASE),
}
_HYPHEN = re.compile("-")
# "the twenty first time was the charm" is the 21st; "the twenty first class
# passengers" could be either, so with "the" or "my" in front it stays words.
_THE = re.compile(r"\b(?:the|this|that|my|your|his|her|its|our|their)[ \t]+$",
                  re.IGNORECASE)
_NTH_TIME = re.compile(
    r"[ \t]+(?:time|year)" + r"(?=[ \t]*(?:[.,;:!?)\n]|$)|[ \t]+(?:i|we|you|he|she"
    r"|it|they|is|was|that|this|in|of|at|on|since|ever|today|now|and|but)\b)",
    re.IGNORECASE)
# "twenty second" is a length of time far more often than a position.
_SECOND_IS_PLACE = re.compile(
    _CLOSE + rf"|[ \t]+(?:of|{_MONTH}|birthday|anniversary|century|floor|street"
    r"|edition|day|year|week|month|season|chapter|episode|attempt)\b)", re.IGNORECASE)
_SECOND_IS_TIME = re.compile(
    r"[ \t]+(?:clips?|videos?|adverts?|ads?|timers?|timeouts?|delays?|gaps?"
    r"|breaks?|pauses?|waits?|windows?|intervals?|recordings?|countdowns?|limits?"
    r"|rests?|sprints?|intros?|demos?|animations?)\b", re.IGNORECASE)

_YEAR_CUE = re.compile(
    rf"\b(?:in|since|by|from|until|till|before|after|year|early|late|mid|during"
    rf"|{_MONTH}|of[ \t]+{_MONTH})[ \t,]+$", re.IGNORECASE)
_NOT_YEAR = re.compile(
    r"[ \t]+(?:people|minutes?|seconds?|hours?|days?|weeks?|months?|years?"
    r"|percent|per[ \t]cent|pounds?|dollars?|euros?|quid|pence|miles?|metres?"
    r"|times|vision|or|to)\b", re.IGNORECASE)
_TIME_CUE = re.compile(r"\b(?:at|by|until|till|from|to|before|after)[ \t]+$",
                       re.IGNORECASE)
_AM_PM = r"[ \t]*(?:[ap]\.m\b|[AP]M\b|pm\b)"
_AM_PM_NEXT = re.compile(_AM_PM)
_TIME_NEXT = re.compile(
    _CLOSE + r"|[ \t]+(?:on|in|and|to|or|if|because|when|so|but|until|till"
    r"|today|tonight|tomorrow|every|this|next|sharp|monday|tuesday|wednesday"
    r"|thursday|friday|saturday|sunday)\b)", re.IGNORECASE)

# A run is converted whole or not at all: "$twenty five thousand" must never
# become "$twenty 5000", nor "twenty five's" "20 five's".
_CUT_BEFORE = re.compile(rf"\b{_CARD}{_SEP}$", re.IGNORECASE)
_CUT_AFTER = re.compile(rf"{_SEP}{_CARD}(?![\w])", re.IGNORECASE)
# Part of an address the earlier pass built: "twenty@example.com", "five.com".
_ADDRESS_NEXT = re.compile(r"[@_]|\.\w")
_PERCENT_NEXT = re.compile(r"[ \t-]+per[ \t]?cent\b", re.IGNORECASE)
_DATE_NEXT = re.compile(rf"[ \t]+(?:of[ \t]+)?{_MONTH}\b", re.IGNORECASE)

_LINK = r"[ \t]+(?:to|or|past|out[ \t]+of)[ \t]+"
_LINK_NEXT = re.compile(rf"({_LINK})({_alt([*_TEENS, *_TENS])}|\d\d)\b", re.IGNORECASE)
_LINK_PREV = re.compile(
    rf"(?<![\w.-])(?:{_alt([*_TEENS, *_TENS])}(?:{_SEP}{_alt(_ONES)})?){_LINK}$",
    re.IGNORECASE)
# "between five and ten" is a pair; "eight, nine, ten" and "five and ten" are
# counting, where one figure among words reads wrong, so ten stays a word.
_BETWEEN = re.compile(r"\bbetween[ \t]+$", re.IGNORECASE)
_BETWEEN_NEXT = re.compile(rf"[ \t]+and[ \t]+{_alt([*_TEENS, *_TENS])}\b", re.IGNORECASE)
_THEN = r"(?:,[ \t]+(?:and[ \t]+)?|[ \t]+and[ \t]+)"
_COUNT_PREV = re.compile(
    rf"(?<!between )\b{_alt(_ONES)}(?:{_THEN}{_alt(_CARDINALS)})*{_THEN}$",
    re.IGNORECASE)
_COUNT_NEXT = re.compile(
    rf"(?:{_THEN}{_alt(_CARDINALS)})*{_THEN}{_alt(_ONES)}\b", re.IGNORECASE)
# "two or three hundred": the scale belongs to both numbers.
_SHARED_SCALE = re.compile(
    rf"\b{_alt(_ONES)}[ \t]+(?:or|to)[ \t]+$|\bbetween[ \t]+{_alt(_ONES)}[ \t]+and[ \t]+$",
    re.IGNORECASE)
# "two pounds fifty" -> "£2.50". What follows has to end the price, so "two
# pounds fifty times" is left alone.
_PRICE = re.compile(
    rf"(?<![\w.,'’$£€-])({_CARD}(?:{_SEP}{_CARD}{_AND})*)[ \t]+(pounds?|dollars?|euros?)"
    rf"[ \t]+({_alt([*_TEENS, *_TENS])}(?:{_SEP}{_alt(_ONES)})?)"
    + _CLOSE + r"|[ \t]+(?:per|each|a|an|for|and|on|in|to|or|is|was|plus|off|back"
    r"|extra|more|every|with|but|so)\b)", re.IGNORECASE)
_FEW = re.compile(r"\b(?:few|couple|several|many)[ \t]+(?:of[ \t]+)?$", re.IGNORECASE)
_FRACTION = re.compile(rf"\b(?:a|an|{_alt(_CARDINALS)}|\d+)[ \t]+$", re.IGNORECASE)
# "at one point five people left", "the one point two of you made"
_POINT_IS_WORD = re.compile(
    r"\b(?:at|the|this|that|any|some|no|made|make|raised)[ \t]+$", re.IGNORECASE)

# The engine's own broken spelling of an ordinal: "2-1. ST", "21 st". Never
# "St", which is a street or a saint ("won 2-1. St Mirren").
_SPLIT_ORDINAL = re.compile(
    r"(?<![\w.-])(\d{1,2}|\d-\d)\.?[ \t](st|nd|rd|th|ST|ND|RD|TH)\b")


def _suffix(n: int) -> str:
    if n % 100 in (11, 12, 13):
        return f"{n}th"
    return f"{n}" + {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _under_100(toks: list):
    """Take a number below 100 off the front of toks. None if there is none."""
    if toks and toks[0] in _TENS:
        n = _TENS[toks.pop(0)]
        if toks and toks[0] in _ONES:
            n += _ONES[toks.pop(0)]
        return n
    if toks and (toks[0] in _TEENS or toks[0] in _ONES):
        return _CARDINALS[toks.pop(0)]
    return None


def _under_1000(toks: list):
    n = _under_100(toks)
    if n is not None and toks and toks[0] == "hundred":
        toks.pop(0)
        return n * 100 + (_under_100(toks) or 0)
    return n


def _cardinal(words: list):
    """The one number the whole run spells, or None."""
    toks = [w for w in words if w != "and"]
    total = 0
    for scale in ("million", "thousand"):
        if scale in toks:
            head, toks = toks[:toks.index(scale)], toks[toks.index(scale) + 1:]
            n = _under_1000(head)
            if n is None or head:
                return None
            total += n * _SCALES[scale]
            if not toks:
                return total
    n = _under_1000(toks)
    return None if n is None or toks else total + n


def _two_digits(words: list):
    """"thirty" -> 30, "forty five" -> 45, "oh five" -> 5. Never one to nine."""
    if len(words) == 2 and words[0] == "oh":
        return _ONES.get(words[1])
    toks = list(words)
    n = _under_100(toks)
    return n if n is not None and n >= 10 and not toks else None


def _year(words: list, before: str, after: str):
    if words[0] not in ("nineteen", "twenty") or len(words) < 2:
        return None
    n = _two_digits(words[1:])
    if n is None:
        return None
    # "twenty twenty seven" can only be a year. "twenty thirty" may be a range.
    if (len(words) == 3 and words[1] != "oh") or (
            _YEAR_CUE.search(before) and not _NOT_YEAR.match(after)):
        return f"{_CARDINALS[words[0]]}{n:02d}"
    return None


def _time(words: list, before: str, after: str):
    hour = _CARDINALS.get(words[0], 99)
    if hour > 12:
        return None
    half = _AM_PM_NEXT.match(after)
    if len(words) == 1:
        return str(hour) if half else None
    mins = _two_digits(words[1:])
    if mins is None or mins > 59:
        return None
    if half or (_TIME_CUE.search(before) and _TIME_NEXT.match(after)):
        return f"{hour}:{mins:02d}"
    return None


def _write(n: int) -> str:
    if n and n % 1000000 == 0:
        return f"{n // 1000000} million"
    return f"{n:,}" if n >= 10000 else str(n)


def _mid_sentence_name(run: str, before: str) -> bool:
    """"One Hundred Acre Wood", "the Twenty One Club": a capital mid-sentence, or
    on any word after the first ("Twenty One Pilots are on")."""
    if re.search(r"[ \t-][A-Z]", run):
        return True
    return run[:1].isupper() and bool(re.search(r"[\w,][ \t]+$", before))


def _sub_run(m: "re.Match") -> str:
    text, whole = m.string, m.group(0)
    # A short window either side is all any rule reads; the whole text would
    # make a long dictation cost its length squared.
    before, after = text[max(0, m.start() - 80):m.start()], text[m.end():m.end() + 80]
    run, dec, tail = m.group("run"), m.group("dec") or "", m.group("ord") or ""
    words = re.split(r"[ \t-]+", run.lower())
    if m.group("a"):
        words = ["one", *words]
    if (_CUT_BEFORE.search(before) or _ADDRESS_NEXT.match(after)
            or (not dec and _CUT_AFTER.match(after))):
        return whole

    if words[0] in _ORDINALS:                       # "the fifteenth"
        # "a twentieth of it" is a fraction; "tenth" is a date only; idiom.
        if (words[0] == "tenth" or tail or dec
                or _mid_sentence_name(run, before)
                or (_FRACTION.search(before) and re.match(r"[ \t]+of\b", after))
                or (words[0] == "eleventh" and re.match(r"[ \t]+hour\b", after, re.I))):
            return whole
        return _suffix(_ORDINALS[words[0]])

    if tail and not dec:                            # "twenty first"
        last = re.split(r"[ \t-]+", tail.strip(" \t-").lower())[-1]
        stem = words if words[-1] in _TENS or words[-1] in _SCALES else None
        base = stem and _cardinal(stem)
        fits = base and (words[-1] in _SCALES or last in _ORD_ONES)
        if (fits and "-" not in tail and _OWNS_ORDINAL.get(last, _HYPHEN).match(after)
                and not (_THE.search(before) and _NTH_TIME.match(after))):
            if _THE.search(before):
                return whole
            fits = False
        if fits and last == "second" and not _SECOND_IS_PLACE.match(after):
            if not _SECOND_IS_TIME.match(after):
                return whole
            fits = False
        if fits and _mid_sentence_name(run + tail, before) and not _DATE_NEXT.match(after):
            return whole                            # "Meet Twenty First Group"
        if fits:
            return _suffix(base + _ORDINALS[last])
    after = tail + after

    if _FEW.search(before):
        return whole
    if dec:
        if words == ["one"] and _POINT_IS_WORD.search(before):
            return whole
        n = 0 if words[0] in _DIGITS and not _DIGITS[words[0]] else _cardinal(words)
        if n is None:
            return whole
        out = str(n)
        for part in re.split(r"[ \t]+point[ \t]+", dec.lower())[1:]:
            out += "." + "".join(str(_DIGITS[d]) for d in part.split())
        return out + tail
    if _mid_sentence_name(run, before):
        return whole
    joined = " ".join(words)
    if joined == "fifty fifty":
        return "50/50" + tail
    if joined == "twenty four seven":
        return "24/7" + tail
    special = None if before.endswith(("$", "£", "€")) else (
        _year(words, before, after) or _time(words, before, after))
    if special:
        return special + tail
    if m.group("a") and len(words) == 2:            # plain "a hundred"
        return whole
    if words[-1] in _SCALES and _SHARED_SCALE.search(before):
        return whole
    n = _cardinal(words)
    if n is None or (n < 10 and not _paired(words[0], before, after)):
        return whole
    if len(words) == 1 and n >= 10 and (
            _COUNT_PREV.search(before) or _COUNT_NEXT.match(after)):
        return whole
    # "2 million" reads well; "2 million%" does not.
    return (f"{n:,}" if _PERCENT_NEXT.match(after) else _write(n)) + tail


def _paired(word: str, before: str, after: str) -> bool:
    """A small number tied to a bigger one is written the same way as it:
    "9 out of 10", "5 to 10 minutes". "Give that one to twenty people" is not
    a range, so "one" needs its own lead-in."""
    if _BETWEEN.search(before) and _BETWEEN_NEXT.match(after):
        return True
    nxt = _LINK_NEXT.match(after)
    if nxt:
        return (word != "one" or "out" in nxt.group(1).lower()
                or bool(re.search(r"\b(?:from|of)[ \t]+$", before, re.IGNORECASE)))
    return bool(_LINK_PREV.search(before)) and not re.match(r"[ \t]+of\b", after)


def _sub_price(m: "re.Match") -> str:
    n = _cardinal(re.split(r"[ \t-]+", m.group(1).lower()))
    pence = _two_digits(re.split(r"[ \t-]+", m.group(3).lower()))
    before = m.string[max(0, m.start() - 20):m.start()]
    if n is None or pence is None or _CUT_BEFORE.search(before):
        return m.group(0)
    return f"{ {'p': '£', 'd': '$', 'e': '€'}[m.group(2)[0].lower()]}{n:,}.{pence}"


def _sub_day(m: "re.Match") -> str:
    if re.search(r"\b(?:a|one)[ \t]+$", m.string[max(0, m.start() - 8):m.start()],
                 re.IGNORECASE):
        return m.group(0)                           # "a third of May was wet"
    if re.match(r"\s+of\s+may\b", m.string[m.end():m.end() + 16]):  # "a second of may be"
        return m.group(0)
    return _suffix(_ORDINALS[m.group(1).lower()])


def _sub_month_day(m: "re.Match") -> str:
    if re.match(r"mar|may", m.group(1)):            # "they march first and then"
        return m.group(0)
    return m.group(1) + _suffix(_ORDINALS[m.group(2).lower()])


def _join_ordinal(m: "re.Match") -> str:
    joined = _suffix(int(m.group(1).replace("-", "")))
    return joined if joined.endswith(m.group(2).lower()) else m.group(0)


def apply_spoken_numbers(text: str) -> str:
    """Write spoken numbers and dates as figures. Anything unclear is left."""
    if not text:
        return text
    out = _SPLIT_ORDINAL.sub(_join_ordinal, text)
    out = _PRICE.sub(_sub_price, out)
    out = _RUN.sub(_sub_run, out)
    out = _DAY_OF_MONTH.sub(_sub_day, out)
    return _MONTH_DAY.sub(_sub_month_day, out)
