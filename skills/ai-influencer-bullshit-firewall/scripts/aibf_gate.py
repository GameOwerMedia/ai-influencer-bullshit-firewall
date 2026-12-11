#!/usr/bin/env python3
"""aibf_gate - the answer gate: does every factual sentence of a finished report rest on a passage that was
really stored from a fetched source? Deterministic, no model call, no network.

Input: a report (Markdown or plain text) whose factual sentences carry citation ids [S#:e#] that point to
evidence items of a run folder written by aibf_research, and optional explicit tags for opinion or summary
sentences ([opinion], [summary]). Output: one machine-readable result per sentence, the gated report
(failing sentences removed or marked, the caller chooses) and a header with the counts.

Gates, in order (a sentence is evaluated by all of them; the first that fails is its failing gate):
  G1  split into sentences (English and Polish aware); tagged opinion/summary sentences and sentences with
      no number, date or proper name are NON-FACTUAL. A tag never hides a number or a date.
  G2  every factual sentence carries at least one citation id.
  G3  every cited id resolves to an evidence item of that source and the stored text still matches its hash.
  G4  the cited span exists verbatim (Unicode NFKC, whitespace, quotes, dashes, line hyphenation) in the
      stored text; a near match above a fixed threshold is allowed and marked "fuzzy".
  G5  anchors: every number (units converted, rounding respected), date, proper name, quoted string and
      negation of the sentence appears in the cited span(s), and no negation of the span's matching clause is
      missing from the sentence.
  G6  independence: fewer than two independent clusters behind the sentence -> SINGLE-SOURCE.
  G7  the span is not an injected-instruction passage; a sentence phrased as current gets the date of its
      source (or fails, with fresh_policy="fail", when the source is stale or undated).
  G8/G9  entailment hooks only: a function(sentence, spans) -> "SUPPORTED" | "PARTIAL" | "NOT" supplied by the
      host agent or by a repo's two-judge cross-examination. With no hook the result says
      "entailment not checked".

Labels: SUPPORTED-BY-SPAN, SINGLE-SOURCE, UNSUPPORTED, NON-FACTUAL (and CONTESTED when two G9 judges split).

What the gate cannot catch: see CORE-README.md. In short: a wrong source, evidence never fetched, one-sided
selection, a true quote used for a wrong conclusion that keeps every anchor, and meaning changes that use no
number, name, date or negation word.

Command line: python aibf_gate.py --help          Standard library only.
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import json
import re
import sys
import unicodedata
from pathlib import Path

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:          # lets "python -I aibf_gate.py" find its sibling modules
    sys.path.insert(0, _HERE)

import aibf_store
from aibf_store import RunStore, StoreError, _invisible, find_verbatim, fold, normalize, normalize_with_map

MAX_REPORT_CHARS = 2_000_000
MAX_SENTENCES = 20000
FUZZY_THRESHOLD = 0.9
FUZZY_MIN_TOKENS = 10          # below this a span must match verbatim: one changed word would be 10% or more
MIN_OVERLAP = 0.25
FRESH_DAYS = 365
UNTAGGED_REASON = "untagged and no number, date, name or citation"
UNCHECKED_FLAG = "not checked: no citation, number, date, name or tag"
LABELS = ("SUPPORTED-BY-SPAN", "SINGLE-SOURCE", "UNSUPPORTED", "NON-FACTUAL", "CONTESTED")
GATES = ("G2", "G3", "G4", "G5", "G6", "G7", "G8", "G9")


class GateError(Exception):
    """A caller problem (report too large, bad run folder, bad verdict file). The message is for the user."""


# --------------------------------------------------------------------------- word lists

_ABBREV = set("""mr mrs ms mx dr prof sr jr st vs etc eg ie inc ltd co corp no fig figs approx jan feb mar apr jun jul aug sep sept
oct nov dec cf al ed eds vol pp p mt ft gen col lt sgt rep sen gov pres dept est ca u.s u.k u.n e.g i.e a.m p.m ph.d
np tzn tj itd itp ul al pl im inz mgr hab godz nr pt ww wg ok tys mln mld zl ks sw art ust pkt ob plk por kpt mjr wew zob
r m.in m.st prof.dr hab rys tab str poz wyd red tel""".split())
_ABBREV_END = {"etc", "itd", "itp", "inc", "ltd", "corp", "co"}
_OPEN = "\"'(\u00ab\u201c\u2018[\u201e"
_CLOSE = "\"')]}\u00bb\u201d\u2019"

_EN_NEG = {"not", "no", "never", "none", "nobody", "nothing", "nowhere", "neither", "nor", "without", "cannot", "cant",
           "isnt", "arent", "wasnt", "werent", "dont", "doesnt", "didnt", "wont", "wouldnt", "shouldnt", "couldnt",
           "hasnt", "havent", "hadnt", "mustnt", "neednt", "aint", "nt"}
_PL_NEG = {"nie", "nigdy", "brak", "braku", "bez", "zaden", "zadna", "zadne", "zadnej", "zadnego", "zadnych", "ani",
           "nikt", "nic", "nigdzie", "niczego", "nikogo", "nieprawda"}
_STOP = set("""a an the and or but if then than that this these those of in on at to for from by with into onto over under about
as is are was were be been being it its they them their there here he she his her we you your our i me my us who whom whose
what when where why how which while after before during since until also however moreover meanwhile although because
thus therefore overall instead still yet already both either each every some any many most much more less few several
other another such same own just only even again further once all no not nor so too very can will would should could may
might must shall do does did done has have had having says said say according reportedly officials authorities researchers
scientists experts analysts critics residents users people people's studies study reports report data prices price
officials' government company companies city cities country countries market markets year years month months week weeks
day days time times first second third last next new old one two three four five six seven eight nine ten
w we z ze na do od po za przy o u i oraz lub albo ale oraz ten ta to te ci tych tej tego tym tymi jest sa byl byla bylo byli
byly bedzie beda ktory ktora ktore ktorzy ktorych jak gdy kiedy gdzie dlatego jednak rowniez takze wiec wtedy tez juz
jeszcze tylko wszystkie wszystkich kazdy kazda niektore wiele wielu inne inny inna lata roku roczny badacze naukowcy
eksperci analitycy urzednicy wladze mieszkancy uzytkownicy ludzie badania raport raporty dane ceny cena rzad firma
miasto kraj rynek rok miesiac tydzien dzien czas pierwszy drugi trzeci ostatni nowy stary""".split())
_WEEKDAYS = {fold(w) for w in "monday tuesday wednesday thursday friday saturday sunday poniedzialek wtorek sroda czwartek piatek sobota niedziela poniedzialku srode czwartek piatek sobote niedziele".split()}
_MONTH_WORDS = {fold(w) for w in """january february march april may june july august september october november december
jan feb mar apr jun jul aug sep sept oct nov dec stycznia lutego marca kwietnia maja czerwca lipca sierpnia wrzesnia
pazdziernika listopada grudnia styczen luty marzec kwiecien maj czerwiec lipiec sierpien wrzesien pazdziernik listopad
grudzien styczniu lutym marcu kwietniu maju czerwcu lipcu sierpniu wrzesniu pazdzierniku listopadzie grudniu""".split()}
_MONTHS = {}
for _i, _names in enumerate([
        "january jan stycznia styczen styczniu", "february feb lutego luty lutym", "march mar marca marzec marcu",
        "april apr kwietnia kwiecien kwietniu", "may maja maj maju", "june jun czerwca czerwiec czerwcu",
        "july jul lipca lipiec lipcu", "august aug sierpnia sierpien sierpniu", "september sep sept wrzesnia wrzesien wrzesniu",
        "october oct pazdziernika pazdziernik pazdzierniku", "november nov listopada listopad listopadzie",
        "december dec grudnia grudzien grudniu"], 1):
    for _n in _names.split():
        _MONTHS[_n] = _i
_PL_MONTH_WORDS = {w for w in _MONTHS if w in {"stycznia", "styczen", "styczniu", "lutego", "luty", "lutym", "marca", "marzec",
                                                 "marcu", "kwietnia", "kwiecien", "kwietniu", "maja", "maj", "maju", "czerwca",
                                                 "czerwiec", "czerwcu", "lipca", "lipiec", "lipcu", "sierpnia", "sierpien",
                                                 "sierpniu", "wrzesnia", "wrzesien", "wrzesniu", "pazdziernika", "pazdziernik",
                                                 "pazdzierniku", "listopada", "listopad", "listopadzie", "grudnia", "grudzien",
                                                 "grudniu"}}
_EN_MONTH_WORDS = set(_MONTHS) - _PL_MONTH_WORDS | {"maj" if False else "may"}
_NOUN_NEG = {"no", "none", "nobody", "nothing", "nowhere", "neither", "nor", "without", "brak", "braku", "bez", "zaden", "zadna",
             "zadne", "zadnej", "zadnego", "zadnych", "ani", "nikt", "nic", "niczego", "nikogo", "nigdzie"}
_UNIT_NAMES = {"celsius", "fahrenheit", "kelvin", "celsjusza", "fahrenheita"}
_NUMBER_WORDS = {}
for _w, _v in {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
               "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
               "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
               "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
               "dwa": 2, "dwie": 2, "dwoch": 2, "dwoje": 2, "trzy": 3, "trzech": 3, "trzej": 3, "cztery": 4, "czterech": 4,
               "piec": 5, "pieciu": 5, "szesc": 6, "szesciu": 6, "siedem": 7, "siedmiu": 7, "osiem": 8, "osmiu": 8,
               "dziewiec": 9, "dziewieciu": 9, "dziesiec": 10, "dziesieciu": 10, "jedenascie": 11, "dwanascie": 12,
               "trzynascie": 13, "czternascie": 14, "pietnascie": 15, "szesnascie": 16, "siedemnascie": 17,
               "osiemnascie": 18, "dziewietnascie": 19, "dwadziescia": 20, "dwudziestu": 20, "trzydziesci": 30,
               "czterdziesci": 40, "piecdziesiat": 50, "szescdziesiat": 60, "siedemdziesiat": 70, "osiemdziesiat": 80,
               "dziewiecdziesiat": 90, "sto": 100}.items():
    _NUMBER_WORDS[_w] = _v

_UNIT_DEFS = [
    (("mm", "millimeter", "millimeters", "millimetre", "millimetres", "milimetr", "milimetry", "milimetrow"), "len", 0.001),
    (("cm", "centimeter", "centimeters", "centimetre", "centimetres", "centymetr", "centymetry", "centymetrow"), "len", 0.01),
    (("m", "meter", "meters", "metre", "metres", "metr", "metry", "metrow"), "len", 1.0),
    (("km", "kilometer", "kilometers", "kilometre", "kilometres", "kilometr", "kilometry", "kilometrow"), "len", 1000.0),
    (("inch", "inches"), "len", 0.0254),
    (("ft", "foot", "feet", "stopa", "stopy"), "len", 0.3048),
    (("yd", "yard", "yards"), "len", 0.9144),
    (("mile", "miles", "mila"), "len", 1609.344),
    (("mg", "milligram", "milligrams", "miligram", "miligramy"), "mass", 1e-6),
    (("g", "gram", "grams", "gramy", "gramow"), "mass", 0.001),
    (("kg", "kilogram", "kilograms", "kilogramy", "kilogramow", "kilo"), "mass", 1.0),
    (("tonne", "tonnes", "tona", "tony", "ton", "tons", "metric ton", "metric tons"), "mass", 1000.0),
    (("lb", "lbs", "pound", "pounds", "funt", "funty", "funtow"), "mass", 0.45359237),
    (("oz", "ounce", "ounces", "uncja", "uncje"), "mass", 0.0283495),
    (("ml", "milliliter", "milliliters", "millilitre", "millilitres", "mililitr", "mililitry", "mililitrow"), "vol", 0.001),
    (("l", "liter", "liters", "litre", "litres", "litr", "litry", "litrow"), "vol", 1.0),
    (("gal", "gallon", "gallons", "galon", "galony"), "vol", 3.78541),
    (("km/h", "kmh", "kph", "km/godz", "kilometers per hour", "kilometres per hour"), "speed", 1 / 3.6),
    (("mph", "miles per hour"), "speed", 0.44704),
    (("m/s",), "speed", 1.0),
    (("ha", "hectare", "hectares", "hektar", "hektary", "hektarow"), "area", 10000.0),
    (("acre", "acres", "akr", "akry"), "area", 4046.8564224),
    (("km2", "km\u00b2", "sq km", "square kilometers", "square kilometres", "kilometrow kwadratowych"), "area", 1e6),
    (("m2", "m\u00b2", "sq m", "square meters", "square metres", "metrow kwadratowych"), "area", 1.0),
    (("s", "sec", "secs", "second", "seconds", "sekunda", "sekundy", "sekund"), "time", 1.0),
    (("min", "mins", "minute", "minutes", "minuta", "minuty", "minut"), "time", 60.0),
    (("h", "hr", "hrs", "hour", "hours", "godzina", "godziny", "godzin"), "time", 3600.0),
    (("day", "days", "dzien", "dni", "dnia"), "time", 86400.0),
    (("week", "weeks", "tydzien", "tygodnie", "tygodni", "tygodnia"), "time", 604800.0),
    (("month", "months", "miesiac", "miesiace", "miesiecy", "miesiaca"), "time", 2629800.0),
    (("year", "years", "yr", "yrs", "rok", "lata", "lat", "roku"), "time", 31557600.0),
    (("kb", "kilobyte", "kilobytes"), "data", 1e3), (("mb", "megabyte", "megabytes"), "data", 1e6),
    (("gb", "gigabyte", "gigabytes"), "data", 1e9), (("tb", "terabyte", "terabytes"), "data", 1e12),
    (("usd", "dollar", "dollars", "dolar", "dolary", "dolarow"), "cur:USD", 1.0),
    (("eur", "euro", "euros"), "cur:EUR", 1.0), (("gbp",), "cur:GBP", 1.0),
    (("pln", "zl", "zloty", "zlotych", "zlote"), "cur:PLN", 1.0),
]
_UNITS: dict[str, tuple[str, float]] = {}
for _al, _dim, _f in _UNIT_DEFS:
    for _a in _al:
        _UNITS.setdefault(_a, (_dim, _f))
_SCALES = {"hundred": 100.0, "thousand": 1e3, "tys": 1e3, "tysiac": 1e3, "tysiace": 1e3, "tysiecy": 1e3, "million": 1e6, "milion": 1e6,
           "miliony": 1e6, "milionow": 1e6, "mln": 1e6, "mn": 1e6, "billion": 1e9, "bn": 1e9, "miliard": 1e9,
           "miliardy": 1e9, "miliardow": 1e9, "mld": 1e9, "trillion": 1e12, "tn": 1e12, "bilion": 1e12,
           "bilionow": 1e12, "bilony": 1e12}
_CUR_SYMBOL = {"$": "cur:USD", "\u20ac": "cur:EUR", "\u00a3": "cur:GBP", "\u00a5": "cur:JPY"}
_NUMBER_CATEGORIES = ("Nd", "Nl", "No")
_NUM_CORE = r"\d{1,3}(?:[ \u00a0\u202f\u2009'.,]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?"
_QTY = re.compile(r"(?<![\w.,])(?P<cur>[$\u20ac\u00a3\u00a5]\s?|(?:USD|EUR|GBP|PLN)\s)?(?P<sign>[-\u2212+])?(?P<num>"
                  + _NUM_CORE + r")(?!\d)")
_WORD_NUM = re.compile(r"(?<![\w])(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)-(?:one|two|three|four|five|six|"
                       r"seven|eight|nine)|" + "|".join(sorted(map(re.escape, _NUMBER_WORDS), key=len, reverse=True))
                       + r")(?![\w])", re.IGNORECASE)
_PCT = re.compile(r"^\s?(%|\u2030|percent\b|per cent\b|procent\w*|proc\.)")
_PP = re.compile(r"^\s?(pp\b|p\.p\.|percentage points?\b|punkt\w* procent\w*)")
_ORD = re.compile(r"^(st|nd|rd|th)\b", re.IGNORECASE)
_TEMP = re.compile(r"^\s?(?:\u00b0\s?([CFK])\b|degrees?\s+(celsius|fahrenheit|kelvin)|stopni\w*\s+(celsjusza|fahrenheita)|(kelvin)s?\b)", re.IGNORECASE)
_TEMP_K = re.compile(r"^\s+(K)(?![A-Za-z])")
_SCALE_RE = re.compile(r"^\s?(hundred|thousand|million|billion|trillion|mln|mld|mn|bn|tn|tys\.?|tysi\w+|milion\w*|miliard\w*|bilion\w*|[kKMBkmb])(?![A-Za-z])")
_UNIT_RE = re.compile(r"^\s?(" + "|".join(sorted(map(re.escape, _UNITS), key=len, reverse=True)) + r")(?![\w])")
_TIME = re.compile(r"(?<![\d:])(\d{1,2}):([0-5]\d)(?::[0-5]\d)?\s?(am|pm|a\.m\.|p\.m\.)?(?![\d:])", re.IGNORECASE)

_ISO = re.compile(r"(?<![\d.])(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?![\d])")
_DMY = re.compile(r"(?<![\d.])(\d{1,2})[./-](\d{1,2})[./-](\d{4})(?![\d])")
_MN = "|".join(sorted(map(re.escape, _MONTHS), key=len, reverse=True))
_D_MON_Y = re.compile(r"(?<![\w])(\d{1,2})(?:st|nd|rd|th)?\.?\s+(?:of\s+)?(" + _MN + r")\.?(?:,?\s+(\d{4}))?(?![\w])", re.IGNORECASE)
_MON_D_Y = re.compile(r"(?<![\w])(" + _MN + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?(?![\w\d])", re.IGNORECASE)
_MON_Y = re.compile(r"(?<![\w])(" + _MN + r")\.?,?\s+(\d{4})(?![\w\d])", re.IGNORECASE)
_YEAR = re.compile(r"(?<![\w.,\u2212-])(1[89]\d\d|20\d\d)(?![\w]|[.,]\d)")
_YEAR_PRE = re.compile(r"(?:\b(?:in|for|as\s+of|from\s+(?:1[89]\d\d|20\d\d)\s+to|since|from|until|till|during|before|after|by|through|around|circa|between|year|w|od|do|przed|po|przez|za|roku)|[(\[])\s*$", re.IGNORECASE)
_YEAR_POST = re.compile(r"^\s*(?:year\b|roku\b|r\.|[)\]])", re.IGNORECASE)
_YEAR_QTY_PRE = re.compile(r"\b(?:reached|totalled|totaled|to|of|at|is|was|were|numbered)\s+$", re.IGNORECASE)
_QUARTER = re.compile(r"\b[Qq]([1-4])\b")
_QUOTED = re.compile(r"\"([^\"]{4,300})\"")
_WORDTOK = re.compile(r"[^\W\d_][\w'\u2019-]*", re.UNICODE)


def detect_lang(text: str) -> str:
    """'pl' when the text has Polish letters or several Polish function words, else 'en'."""
    sample = text[:20000]
    pl_letters = len(re.findall(r"[\u0105\u0107\u0119\u0142\u0144\u00f3\u015b\u017a\u017c\u0104\u0106\u0118\u0141\u0143\u00d3\u015a\u0179\u017b]", sample))
    pl_words = len(re.findall(r"\b(nie|jest|oraz|dla|przez|ktory|ktora|rowniez|jednak|roku|procent)\b", fold(sample)))
    return "pl" if pl_letters >= 3 or pl_words >= 4 else "en"


# --------------------------------------------------------------------------- G1: units and sentences

_CITE = re.compile(r"\[\s*(S\d+\s*:\s*e\d+(?:\s*[,;]\s*S\d+\s*:\s*e\d+)*)\s*\]")
_CITE_ANY = re.compile(r"\s*\[\s*(?:S\d+|e\d+)\b[^\]\[]{0,60}\]")
_CITE_BAD = re.compile(r"\[\s*(?:S\d+|e\d+)\b[^\]\[]{0,25}\]")
_TAG = re.compile(r"^\s*\[\s*(opinion|summary|non-?factual|nf|opinia|podsumowanie|komentarz)\s*\]\s*:?\s*", re.IGNORECASE)
_TAG_LINE = re.compile(r"^\s*\[\s*(opinion|summary|non-?factual|nf|opinia|podsumowanie|komentarz)\s*\]\s*:?\s*$", re.IGNORECASE)
_LIST_PREFIX = re.compile(r"^(\s*(?:[-*+\u2022]|\d{1,3}[.)])\s+)")
_ABSTAIN = re.compile(r"not found in the fetched sources|nie znaleziono w pobranych (?:\u017ar\u00f3d\u0142ach|zrodlach)", re.IGNORECASE)


def _strip_markdown(s: str) -> str:
    s = re.sub(r"^\s{0,3}#{1,6}\s+", "", s)
    s = re.sub(r"!\[([^\]\n]{0,200})\]\([^)\n]{0,300}\)", r" \1 ", s)
    s = re.sub(r"\[([^\]\n]{1,200})\]\([^)\n]{0,300}\)", r"\1", s)
    s = re.sub(r"<[^>\n]{1,200}>", " ", s)
    s = re.sub(r"(\*\*|__|~~|`)", "", s)
    s = re.sub(r"(?<!\w)[*_](\S[^*_\n]{0,300}?)[*_](?!\w)", r"\1", s)
    return s


def _boundaries(text: str) -> list[int]:
    """Offsets where a sentence ends (after its closing quote and trailing citations)."""
    cuts, n, i = [], len(text), 0
    while i < n:
        ch = text[i]
        if ch not in ".!?\u2026":
            i += 1
            continue
        j = i + 1
        while j < n and text[j] in ".!?\u2026":
            j += 1
        while j < n and text[j] in _CLOSE:
            j += 1
        while True:
            m = _CITE_ANY.match(text, j)
            if not m:
                break
            j = m.end()
            while j < n and text[j] in _CLOSE:
                j += 1
        end = j
        k = j
        while k < n and text[k].isspace():
            k += 1
        if end >= n or text[end:].strip() == "":
            cuts.append(n)
            break
        if k == end:                      # no whitespace after the mark: 3.5, e.g., U.S.A
            i = j
            continue
        nxt = text[k]
        look = nxt
        if look in _OPEN and k + 1 < n:
            look = text[k + 1]
        ok_start = look.isupper() or look.isdigit() or look in "[#*-\u2022"
        if text[i] == "." and not ok_start:
            i = j
            continue
        if text[i] in "!?" and look.islower():
            i = j
            continue
        if text[i] == "." and j == i + 1:
            m2 = re.search(r"([\w.\u0105\u0107\u0119\u0142\u0144\u00f3\u015b\u017a\u017c]+)$", text[:i])
            w = fold(m2.group(1)) if m2 else ""
            raw = m2.group(1) if m2 else ""
            if w in _ABBREV:
                if w in _ABBREV_END and (nxt.isupper() or nxt in _OPEN):
                    cuts.append(end)               # "etc. The next" ends the sentence
                elif w in _ABBREV_END and not look.isdigit():
                    cuts.append(end)
                else:
                    i = j                          # ambiguous: keep the text together (a merge is the safe error)
                    continue
                i = j
                continue
            if len(raw) == 1 and raw.isalpha() and (raw.isupper()):   # initial: "J. Smith"
                i = j
                continue
        cuts.append(end)
        i = j
    if not cuts or cuts[-1] < n:
        cuts.append(n)
    return cuts


def split_report(report: str) -> list[dict]:
    """Units of the report with offsets into the original text: {start, end, text, kind, tag}."""
    units: list[dict] = []
    pos, in_code, pending_tag = 0, False, None
    lines = report.split("\n")
    offs, o = [], 0
    for ln in lines:
        offs.append(o)
        o += len(ln) + 1
    para: list[int] = []

    def flush():
        nonlocal pending_tag
        if not para:
            return
        a, b = offs[para[0]], offs[para[-1]] + len(lines[para[-1]])
        _add_para(units, report, a, b, pending_tag)
        pending_tag = None
        para.clear()

    for idx, ln in enumerate(lines):
        stripped = ln.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            flush()
            in_code = not in_code
            continue
        if in_code:
            units.append({"start": offs[idx], "end": offs[idx] + len(ln), "text": ln, "kind": "code", "tag": None})
            continue
        if not stripped:
            flush()
            continue
        if _TAG_LINE.match(ln):
            flush()
            pending_tag = _TAG_LINE.match(ln).group(1).lower()
            continue
        if re.match(r"^\s{0,3}#{1,6}\s", ln):
            flush()
            units.append({"start": offs[idx], "end": offs[idx] + len(ln), "text": stripped, "kind": "heading", "tag": None})
            continue
        if stripped.startswith("|"):
            flush()
            if re.fullmatch(r"[|\s:\-]+", stripped):
                continue
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            units.append({"start": offs[idx], "end": offs[idx] + len(ln), "text": "; ".join(c for c in cells if c),
                          "kind": "table", "tag": pending_tag})
            continue
        if _LIST_PREFIX.match(ln) or stripped.startswith(">"):
            flush()
            para.append(idx)
            flush()
            continue
        para.append(idx)
    flush()
    return sorted(units, key=lambda u: u["start"])


def _add_para(units: list[dict], report: str, a: int, b: int, tag) -> None:
    seg = report[a:b]
    m = _LIST_PREFIX.match(seg)
    if m:
        a += m.end()
        seg = report[a:b]
    q = re.match(r"^\s*>+\s?", seg)
    if q:
        a += q.end()
        seg = report[a:b]
    cuts = _boundaries(seg)
    prev, first = 0, True
    for c in cuts:
        piece = seg[prev:c]
        lead = len(piece) - len(piece.lstrip())
        txt = piece.strip()
        if txt:
            units.append({"start": a + prev + lead, "end": a + prev + lead + len(txt), "text": txt, "kind": "sentence",
                          "tag": tag})
        prev, first = c, False


def parse_citations(raw: str) -> tuple[list[tuple[str, str]], list[str]]:
    """([(S, e)] in order, malformed bracket texts)."""
    cites = []
    for m in _CITE.finditer(raw):
        for s, e in re.findall(r"(S\d+)\s*:\s*(e\d+)", m.group(1)):
            if (s, e) not in cites:
                cites.append((s, e))
    stripped = _CITE.sub(" ", raw)
    bad = [m.group(0) for m in _CITE_BAD.finditer(stripped)]
    return cites, bad


def analysis_text(raw: str) -> str:
    """Sentence text for anchor extraction: citations, tags and markdown removed, normalised."""
    t = _CITE.sub(" ", raw)
    t = _CITE_BAD.sub(" ", t)
    t = _TAG.sub("", t)
    t = _strip_markdown(t)
    return normalize(t)


# --------------------------------------------------------------------------- G5: anchors


def parse_number(tok: str, lang: str) -> list[tuple[float, int]]:
    """Candidate (value, decimals) readings of a written number (thousands separators, decimal comma)."""
    sp = re.search(r"[ \u00a0\u202f\u2009']", tok)
    t2 = re.sub(r"[ \u00a0\u202f\u2009']", "", tok)
    has_dot, has_com = "." in t2, "," in t2
    try:
        if has_dot and has_com:
            last = max(t2.rfind("."), t2.rfind(","))
            dec, ip = t2[last + 1:], re.sub(r"[.,]", "", t2[:last])
            return [(float(ip + "." + dec), len(dec))] if dec.isdigit() and ip.isdigit() else []
        if has_dot or has_com:
            sep = "." if has_dot else ","
            parts = t2.split(sep)
            if len(parts) > 2:
                return [(float("".join(parts)), 0)] if parts[0].isdigit() and all(len(p) == 3 and p.isdigit() for p in parts[1:]) else []
            a, b = parts
            if not (a.isdigit() and b.isdigit()):
                return []
            if sp:
                return [(float(a + "." + b), len(b))]
            if len(b) == 3 and 1 <= len(a) <= 3 and a[0] != "0":
                if (sep == "," and lang == "pl") or (sep == "." and lang != "pl"):
                    return [(float(a + "." + b), 3)]
                return [(float(a + b), 0)]
            return [(float(a + "." + b), len(b))]
        return [(float(t2), 0)] if t2.isdigit() else []
    except ValueError:
        return []


def _ascii(s: str) -> str:
    """Length-preserving fold for matching tails: lower case, accents and the Polish l-stroke removed."""
    out = []
    for ch in s:
        c = "l" if ch in "łŁ" else ch
        d = unicodedata.normalize("NFD", c)
        out.append((d[0] if d else c).lower() if c.isalpha() else c)
    return "".join(out)


def _match_temp(s: str, allow_bare_k: bool = True):
    mm = _TEMP.match(s)
    if mm:
        unit = (mm.group(1) or mm.group(2) or mm.group(3) or mm.group(4) or "").lower()[:1]
        return "temp:" + {"c": "C", "f": "F", "k": "K"}.get(unit, "C"), mm.end()
    if allow_bare_k:
        mm = _TEMP_K.match(s)
        if mm:
            return "temp:K", mm.end()
    return None


def _tail(tail: str, cur: str | None, tok: str):
    """(dim, factor, scale, consumed_chars) from the text right after a number."""
    tp = _match_temp(tail, allow_bare_k=not cur)
    if tp:
        return tp[0], 1.0, 1.0, tp[1]
    ft = _ascii(tail)
    scale, used = 1.0, 0
    m = _SCALE_RE.match(ft)
    if m:
        w = tail[m.start(1):m.end(1)]
        key = ft[m.start(1):m.end(1)].rstrip(".")
        if len(w) == 1:
            if w in ("k", "K", "M", "B"):
                scale = {"k": 1e3, "K": 1e3, "M": 1e6, "B": 1e9}[w]
                used = m.end()
        else:
            scale = _SCALES.get(key) or (1e3 if key.startswith("tysi") else 1e6 if key.startswith("milion") else
                                         1e9 if key.startswith("miliard") else 1e12 if key.startswith("bilion") else 1.0)
            used = m.end() if scale != 1.0 else 0
            if key == "hundred" and used:
                m2 = _SCALE_RE.match(ft[used:])
                if m2:
                    key2 = ft[used + m2.start(1):used + m2.end(1)].rstrip(".")
                    s2 = _SCALES.get(key2, 1.0)
                    if s2 > 100.0:
                        scale *= s2
                        used += m2.end()
    rest, frest = tail[used:], ft[used:]
    mm = _PCT.match(frest)
    if mm:
        return "pct", (0.1 if mm.group(1) == "\u2030" else 1.0), scale, used + mm.end()
    mm = _PP.match(frest)
    if mm:
        return "pp", 1.0, scale, used + mm.end()
    tp = _match_temp(rest, allow_bare_k=False)
    if tp:
        return tp[0], 1.0, scale, used + tp[1]
    mm = _UNIT_RE.match(frest)
    if mm:
        key = frest[mm.start(1):mm.end(1)]
        raw = rest[mm.start(1):mm.end(1)]
        if key in _UNITS:
            dim, f = _UNITS[key]
            # single letters are units only in lower case (m metre, g gram, l litre, s second, h hour); "1990s" is a decade
            if not (len(raw) == 1 and raw.isupper()) and not (key == "s" and re.fullmatch(r"(1[89]\d\d|20\d\d)", tok)):
                return dim, f, scale, used + mm.end()
    if cur:
        return cur, 1.0, scale, used
    return "n", 1.0, scale, used


def _to_base(dim: str, v: float) -> float:
    if dim == "temp:F":
        return (v - 32.0) * 5.0 / 9.0 + 273.15
    if dim == "temp:C":
        return v + 273.15
    return v


def extract_quantities(text: str, lang: str, mask: list[tuple[int, int]]) -> list[dict]:
    """Numbers with unit and scale. Each: {raw, dim, cands: [(base_value, half_precision)], year}."""
    used_mask = list(mask)

    def masked(a, b):
        return any(a < y and b > x for x, y in used_mask)

    out = []
    for m in _QTY.finditer(text):
        if masked(m.start(), m.end()):
            continue
        if m.end() < len(text) and unicodedata.category(text[m.end()]) in _NUMBER_CATEGORIES:
            continue                      # a number character right after it ("10" in superscript-8 or a vulgar half): one longer token, not a number of its own
        tok = m.group("num")
        cands = parse_number(tok, lang)
        if not cands:
            out.append({"raw": m.group(0).strip(), "dim": "unparsed", "cands": [], "year": None})
            used_mask.append((m.start(), m.end()))
            continue
        tail_text = text[m.end():m.end() + 40]
        cur = _CUR_SYMBOL.get((m.group("cur") or "").strip()[:1]) or (
            "cur:" + m.group("cur").strip() if m.group("cur") and m.group("cur").strip().isalpha() else None)
        if _ORD.match(tail_text):
            dim, f, scale, used = "ord", 1.0, 1.0, _ORD.match(tail_text).end()
        else:
            dim, f, scale, used = _tail(tail_text, cur, tok)
        sign = -1.0 if m.group("sign") in ("-", "\u2212") else 1.0
        vals = []
        for v, dec in cands:
            sv = _to_base(dim, sign * v * scale * f) if dim.startswith("temp:") else sign * v * scale * f
            half = 0.5 * (10 ** -dec) * scale * f * (5.0 / 9.0 if dim == "temp:F" else 1.0)
            vals.append((sv, half))
        temp_unit = None
        if dim.startswith("temp:"):
            temp_unit = dim.split(":", 1)[1]
            dim = "temp"
        year = None
        year_qty = False
        if dim == "n" and scale == 1.0 and not m.group("sign") and re.fullmatch(r"(1[89]\d\d|20\d\d)", tok):
            year = int(tok)
            year_qty = bool(_YEAR_QTY_PRE.search(text[:m.start()]))
        rec = {"raw": m.group(0).strip() + tail_text[:used], "dim": dim, "cands": vals, "year": year}
        if year_qty:
            rec["year_qty"] = True
        if temp_unit:
            rec["unit"] = temp_unit
        out.append(rec)
        used_mask.append((m.start(), m.end() + used))
    for m in _WORD_NUM.finditer(text):
        if masked(m.start(), m.end()):
            continue
        w = fold(m.group(0))
        if "-" in w:
            a, b = w.split("-")
            v = float(_NUMBER_WORDS.get(a, 0) + _NUMBER_WORDS.get(b, 0))
        else:
            v = float(_NUMBER_WORDS[w])
        dim, f, scale, used = _tail(text[m.end():m.end() + 40], None, w)
        sv = _to_base(dim, v * scale * f) if dim.startswith("temp:") else v * scale * f
        half = 0.5 * scale * f * (5.0 / 9.0 if dim == "temp:F" else 1.0)
        temp_unit = None
        if dim.startswith("temp:"):
            temp_unit = dim.split(":", 1)[1]
            dim = "temp"
        rec = {"raw": m.group(0) + text[m.end():m.end() + used], "dim": dim, "cands": [(sv, half)], "year": None}
        if temp_unit:
            rec["unit"] = temp_unit
        out.append(rec)
        used_mask.append((m.start(), m.end() + used))
    return out


def extract_dates(text: str, lang: str = "en") -> tuple[list[dict], list[tuple[int, int]]]:
    """Dates as {y, m, d, cands, raw}; cands is a list of (y, m, d) readings.
    Also returns the character ranges they occupy so numbers inside them are not read twice."""
    found, spans = [], []

    def taken(a, b):
        return any(a < y and b > x for x, y in spans)

    def month_of(w):
        return _MONTHS.get(fold(w).rstrip("."))

    def ok(y, m, d):
        if not ((y is None or 1000 <= y <= 2200) and (m is None or 1 <= m <= 12) and (d is None or 1 <= d <= 31)):
            return False
        if y is not None and m is not None and d is not None:
            try:
                datetime.date(y, m, d)
            except ValueError:
                return False
        return True

    for m in _ISO.finditer(text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if ok(y, mo, d):
            found.append({"cands": [(y, mo, d)], "raw": m.group(0)})
            spans.append((m.start(), m.end()))
    for m in _D_MON_Y.finditer(text):
        mo = month_of(m.group(2))
        if mo is None or taken(m.start(), m.end()):
            continue
        w = m.group(2)
        if w[:1].islower() and fold(w) not in _PL_MONTH_WORDS:
            continue
        d, y = int(m.group(1)), int(m.group(3)) if m.group(3) else None
        if ok(y, mo, d):
            found.append({"cands": [(y, mo, d)], "raw": m.group(0)})
            spans.append((m.start(), m.end()))
    for m in _MON_D_Y.finditer(text):
        mo = month_of(m.group(1))
        if mo is None or taken(m.start(), m.end()):
            continue
        w = m.group(1)
        if w[:1].islower() and fold(w) not in _PL_MONTH_WORDS:
            continue
        d = int(m.group(2))
        y = int(m.group(3)) if m.group(3) else None
        if ok(y, mo, d):
            found.append({"cands": [(y, mo, d)], "raw": m.group(0)})
            spans.append((m.start(), m.end()))
    for m in _MON_Y.finditer(text):
        mo = month_of(m.group(1))
        if mo is None or taken(m.start(), m.end()):
            continue
        w = m.group(1)
        if w[:1].islower() and fold(w) not in _PL_MONTH_WORDS:
            continue
        found.append({"cands": [(int(m.group(2)), mo, None)], "raw": m.group(0)})
        spans.append((m.start(), m.end()))
    for m in _DMY.finditer(text):
        if taken(m.start(), m.end()):
            continue
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if "." in m.group(0):
            order = [(y, b, a)]
        elif lang == "pl":
            order = [(y, b, a), (y, a, b)]
        else:
            order = [(y, a, b), (y, b, a)]
        cands = []
        for cand in order:
            if ok(*cand):
                cands.append(cand)
                break
        if cands:
            found.append({"cands": cands, "raw": m.group(0)})
            spans.append((m.start(), m.end()))
    for m in _YEAR.finditer(text):
        if taken(m.start(), m.end()):
            continue
        found.append({"cands": [(int(m.group(1)), None, None)], "raw": m.group(1), "year_only": True})
        if _YEAR_PRE.search(text[:m.start()]) or _YEAR_POST.search(text[m.end():]):
            spans.append((m.start(), m.end()))
    return found, spans


def date_covered(sd: dict, span_dates: list[dict], span_year_numbers: set[int]) -> bool:
    """A sentence date is covered when some span date states every component the sentence states."""
    for cand in sd["cands"]:
        y, m, d = cand
        for pd in span_dates:
            for py, pm, pdd in pd["cands"]:
                if y is not None and py != y:
                    continue
                if m is not None and pm != m:
                    continue
                if d is not None and pdd != d:
                    continue
                if (m is not None and pm is None) or (d is not None and pdd is None):
                    continue
                return True
        if y is not None and m is None and d is None and y in span_year_numbers:
            return True
    return False


def _stem(w: str) -> str:
    return fold(w)[:4]


def stem_match(a: str, b: str) -> bool:
    """Names match across case, accents and Polish case endings (Warszawa / Warszawie)."""
    a, b = fold(a), fold(b)
    if a == b:
        return True
    if abs(len(a) - len(b)) > 2:
        return False
    n = min(len(a), len(b))
    if n < 5:
        return False
    k = 0
    while k < n and a[k] == b[k]:
        k += 1
    return k >= max(5, n - 2)


def extract_names(text: str) -> list[str]:
    """Proper-name anchors: capitalised words and acronyms (month and weekday names, function words and
    generic subjects excluded). A sentence-initial word counts unless it is a function word or generic subject."""
    toks = [(m.group(0), m.start()) for m in _WORDTOK.finditer(text)]
    out: list[str] = []
    for tok, pos in toks:
        t = re.sub(r"(?:'s|\u2019s)$", "", tok).strip("-'\u2019")
        if len(t) < 2 or not t[0].isupper():
            continue
        f = fold(t)
        if f in _STOP or f in _MONTH_WORDS or f in _WEEKDAYS or f in _UNIT_NAMES or re.search(r"n['\u2019]t$", f):
            continue
        if re.fullmatch(r"Q[1-4]", t):
            out.append(t)
            continue
        out.append(t)
    return out


def _is_neg_word(w: str, lang: str) -> bool:
    neg = _PL_NEG if lang == "pl" else _EN_NEG
    if w in neg:
        return True
    return (lang != "pl" and w.endswith("nt")
            and w[:-2] in {"is", "are", "was", "were", "do", "does", "did", "wo", "would", "should", "could",
                           "has", "have", "had", "ca", "must", "need"})


def negation_tokens(text: str, lang: str) -> list[str]:
    out = []
    for m in re.finditer(r"[^\W\d_][\w'\u2019]*", text, re.UNICODE):
        w = fold(m.group(0)).replace("'", "").replace("\u2019", "")
        if _is_neg_word(w, lang):
            if w == "no" and re.match(r"\.\s*\d", text[m.end():]):
                continue
            out.append(w)
    return out


def _clauses(text: str) -> list[str]:
    parts = re.split(r"[;:()\u2014\[\]]|\s-\s|[.!?]|\b(?:but|while|although|whereas|however|though|yet|ale|jednak|chocia\u017c|chociaz)\b",
                     text, flags=re.IGNORECASE)
    return [p.strip() for p in parts if p and p.strip()]


def _stems(text: str) -> set[str]:
    """Stems of the lower-case content words (names are left out: they are checked as anchors)."""
    return {_stem(w) for w in re.findall(r"[^\W\d_]{4,}", text, re.UNICODE)
            if w[0].islower() and fold(w) not in _STOP}


def _is_content(w: str) -> bool:
    return len(w) >= 3 and w[0].islower() and fold(w) not in _STOP


def _scoped_detail(text: str, lang: str) -> tuple[set[str], set[str], set[str], list[tuple[str, str]]]:
    """(negated, affirmed, noun_negated, verb_pairs) stems of the lower-case content words. A word is negated when
    it is one of the next content words after a negation word of the same clause: one word after a noun negator
    ("no dividend", "bez zgody"), two after a verb negator ("did not pay a dividend", "nie zatwierdzil planu")."""
    neg_s: set[str] = set()
    aff_s: set[str] = set()
    noun_neg_s: set[str] = set()
    verb_pairs: list[tuple[str, str]] = []
    for clause in _clauses(text):
        matches = list(re.finditer(r"[^\W\d_][\w'\u2019]*", clause, re.UNICODE))
        toks = [m.group(0) for m in matches]
        is_neg = []
        for m in matches:
            wf = fold(m.group(0)).replace("'", "").replace("\u2019", "")
            is_neg.append(_is_neg_word(wf, lang) and not (wf == "no" and re.match(r"\.\s*\d", clause[m.end():])))
        scope: set[int] = set()
        for i, t in enumerate(toks):
            if not is_neg[i]:
                continue
            is_noun = fold(t).replace("'", "").replace("\u2019", "") in _NOUN_NEG
            need = 1 if is_noun else 2
            picked: list[str] = []
            for j in range(i + 1, min(len(toks), i + 9)):
                w = toks[j].strip("'\u2019")
                if _is_content(w) and not is_neg[j]:
                    scope.add(j)
                    picked.append(_stem(w))
                    need -= 1
                    if need == 0:
                        break
            if is_noun and picked:
                noun_neg_s.add(picked[0])
            elif not is_noun and len(picked) == 2:
                verb_pairs.append((picked[0], picked[1]))
        for i, t in enumerate(toks):
            w = t.strip("'\u2019")
            if not _is_content(w) or is_neg[i]:
                continue
            (neg_s if i in scope else aff_s).add(_stem(w))
    return neg_s, aff_s, noun_neg_s, verb_pairs


def _scoped(text: str, lang: str) -> tuple[set[str], set[str]]:
    neg_s, aff_s, _, _ = _scoped_detail(text, lang)
    return neg_s, aff_s


def number_characters(text: str) -> list[str]:
    """The number tokens of a text that hold a number character other than an ASCII digit: a run of Unicode digits and number
    characters (categories Nd, Nl, No: a half, a circled number, a Roman numeral sign, superscripts and subscripts, digits of other
    scripts), exactly as written, so "10\u2078" is one token and "CO\u2082" gives "\u2082". The text is read in the one view the
    sentences and the spans share (``normalize``: invisible format characters gone, full-width digits folded), so a subscript
    glued to a digit by an invisible character is "10\u2082", not a lone "\u2082". Runs of ASCII digits only are left to the
    ordinary number handling. Nothing is computed from the characters, so no number can overflow."""
    out, run = [], []
    for ch in normalize(text) + "\0":
        if unicodedata.category(ch) in _NUMBER_CATEGORIES:
            run.append(ch)
            continue
        if run and not all(c.isascii() for c in run):
            out.append("".join(run))
        run = []
    return out


def _number_character_in(token: str, span_text: str) -> bool:
    """The span holds the sentence's number token as a whole token, character for character, in the same view the sentence was
    read in: no digit or number character directly before or after it. "10\u2078" is not "108", "2" is not inside "2024", a half is
    not the "1/2" of another fraction, and "\u2082" is not found in "10<zero-width space>\u2082" (that is "10\u2082")."""
    token = normalize(token)
    span = normalize(span_text)
    if not token:
        return False
    start = 0
    while True:
        at = span.find(token, start)
        if at < 0:
            return False
        end = at + len(token)
        before = span[at - 1] if at else ""
        after = span[end] if end < len(span) else ""
        if not (before and unicodedata.category(before) in _NUMBER_CATEGORIES) and not (after and unicodedata.category(after) in _NUMBER_CATEGORIES):
            return True
        start = at + 1


def _without_hidden(text: str) -> str:
    """The text with every character removed that draws nothing (format characters, the combining grapheme joiner, controls that are
    not white space): the sentence and the span are tokenised in this one view, so "10<zero-width space>857" is one number in both."""
    return "".join(c for c in text if not _invisible(c))


def extract_anchors(sentence_text: str, lang: str) -> dict:
    """Everything the gate holds the sentence to: numbers, dates, years, times, names, quotes, negations."""
    text = _without_hidden(sentence_text)
    dates, mask = extract_dates(text, lang)
    times = []
    for m in _TIME.finditer(text):
        h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower().replace(".", "")
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        if h <= 24:
            times.append({"raw": m.group(0), "minutes": h * 60 + mi})
            mask.append((m.start(), m.end()))
    quants = extract_quantities(text, lang, mask)
    quotes = [normalize(m.group(1)) for m in _QUOTED.finditer(text)]
    return {"dates": [d for d in dates if not d.get("year_only")],
            "years": [d for d in dates if d.get("year_only")], "times": times,
            "quantities": quants, "number_chars": number_characters(text), "names": extract_names(text), "negations": negation_tokens(text, lang),
            "quotes": quotes}


def check_anchors(sent_text: str, span_text: str, lang: str, min_overlap: float = MIN_OVERLAP) -> list[str]:
    """Reasons the sentence is not anchored in the span (empty list = anchored)."""
    sent_text, span_text = _without_hidden(sent_text), _without_hidden(span_text)
    sa = extract_anchors(sent_text, lang)
    pa = extract_anchors(span_text, lang)
    why: list[str] = []
    span_year_set = {c[0] for d in pa["dates"] + pa["years"] for c in d["cands"] if c[0] is not None}
    span_year_set |= {q["year"] for q in pa["quantities"] if q["year"]}
    span_years_plain = set()
    for q in pa["quantities"]:
        for v, _h in q["cands"]:
            if q["dim"] == "n" and float(v).is_integer():
                span_years_plain.add(int(v))
    # numbers
    for q in sa["quantities"]:
        if q["year"] and not q.get("year_qty") and (q["year"] in span_year_set or q["year"] in span_years_plain):
            continue
        hit = False
        for pq in pa["quantities"]:
            if pq["dim"] != q["dim"]:
                continue
            for sv, sh in q["cands"]:
                for pv, ph in pq["cands"]:
                    if q["dim"] == "temp" and q.get("unit") != pq.get("unit"):
                        tol = max(sh, ph) + 1e-9 * max(1.0, abs(sv))
                        if abs(sv - pv) <= tol:
                            hit = True
                    else:
                        tol = sh + 1e-9 * max(1.0, abs(sv))
                        if abs(sv - pv) <= tol and ph <= sh * (1 + 1e-9) + 1e-12:
                            hit = True
        if not hit:
            why.append(f"number {q['raw'].strip()!r} is not in the span")
    for tok in sa["number_chars"]:
        if not _number_character_in(tok, span_text):
            why.append(f"number {tok[:30]!r} is not in the span")
    for d in sa["dates"]:
        if not date_covered(d, pa["dates"], span_year_set):
            why.append(f"date {d['raw'].strip()!r} is not in the span")
    for d in sa["years"]:
        y = d["cands"][0][0]
        if y not in span_year_set and y not in span_years_plain:
            why.append(f"year {y} is not in the span")
    pt = {t["minutes"] for t in pa["times"]}
    for t in sa["times"]:
        if t["minutes"] not in pt:
            why.append(f"time {t['raw'].strip()!r} is not in the span")
    span_names = [w for w in re.findall(r"[^\W\d_][\w'\u2019-]*", span_text, re.UNICODE)]
    seen = set()
    for nm in sa["names"]:
        k = fold(nm)
        if k in seen:
            continue
        seen.add(k)
        if not any(stem_match(re.sub(r"(?:'s|\u2019s)$", "", nm), re.sub(r"(?:'s|\u2019s)$", "", w)) for w in span_names):
            why.append(f"name {nm!r} is not in the span")
    ns = normalize(span_text)
    for qt in sa["quotes"]:
        if qt not in ns:
            why.append(f"quoted text \"{qt[:40]}\" is not in the span")
    # negation: presence, then polarity of the words inside each negation's scope
    if sa["negations"] and not pa["negations"]:
        why.append(f"negation {sa['negations'][0]!r} is not in the span")
    else:
        sneg, saff, _, sverb_pairs = _scoped_detail(sent_text, lang)
        pneg, paff, pnoun, _ = _scoped_detail(span_text, lang)
        clash = (sneg & (paff - pneg)) | (saff & (pneg - paff))
        if clash:
            why.append("negation differs from the span for: " + ", ".join(sorted(clash)[:4]))
        else:
            missing = sneg - pneg
            for w1, w2 in sverb_pairs:
                if w2 in pnoun:
                    missing.discard(w1)
            if missing:
                why.append("negation scope does not match the span for: " + ", ".join(sorted(missing)[:4]))
    # on-topic check
    has_digits = bool(sa["quantities"] or sa["dates"] or sa["years"] or sa["times"] or sa["number_chars"])
    if min_overlap > 0 and not why and not has_digits:
        ss = _stems(sent_text)
        ps = _stems(span_text)
        if len(ss) >= 2 and len(ss & ps) / len(ss) < min_overlap:
            why.append("the span shares too few content words with the sentence")
    return why


# --------------------------------------------------------------------------- G4: locating spans


def _words_with_pos(norm: str):
    return [(m.group(0), m.start()) for m in re.finditer(r"\S+", norm)]


def locate_fuzzy(text: str, span: str) -> tuple[int, int, float] | None:
    """Best token-level alignment of span in text (original-text offsets, ratio) at or above FUZZY_THRESHOLD."""
    nt, starts, ends = normalize_with_map(text)
    ns = normalize(span)
    sw = ns.split()
    if len(sw) < FUZZY_MIN_TOKENS:
        return None
    tw = _words_with_pos(nt)
    twords = [w for w, _ in tw]
    anchor_i = max(range(len(sw)), key=lambda i: len(sw[i]))
    anchor = sw[anchor_i]
    best = (0.0, None)
    tried = 0
    for pos, w in enumerate(twords):
        if w != anchor:
            continue
        tried += 1
        if tried > 300:
            break
        for delta in (-2, -1, 0, 1, 2):
            for length in (len(sw),):          # equal length only: a shorter window could hide the altered word
                i0 = pos - anchor_i + delta
                if i0 < 0 or i0 + length > len(twords):
                    continue
                r = difflib.SequenceMatcher(None, sw, twords[i0:i0 + length], autojunk=False).ratio()
                if r > best[0]:
                    best = (r, (i0, i0 + length))
    if best[1] and best[0] >= FUZZY_THRESHOLD:
        i0, i1 = best[1]
        return starts[tw[i0][1]], ends[tw[i1 - 1][1] + len(tw[i1 - 1][0]) - 1], best[0]
    return None


# --------------------------------------------------------------------------- the gate


_CURRENT = re.compile(r"\b(currently|at present|presently|as of|these days|nowadays|to date|so far|right now|as it stands|"
                      r"at the moment|today|now|latest|still|this year)\b|\b(obecnie|aktualnie|teraz|dzisiaj|dzi\u015b|"
                      r"na dzie\u0144|w tej chwili|do tej pory|najnowsz\w+|nadal|wci\u0105\u017c|w tym roku)\b", re.IGNORECASE)


class Context:
    """Run data the gate reads, loaded once."""

    def __init__(self, store: RunStore, fresh_days: int = FRESH_DAYS):
        self.store = store
        self.meta = store.meta()
        self.evidence = {e["id"]: e for e in store.evidence()}
        self.clusters = store.clusters()
        self.cluster_of = {m: c for c in self.clusters for m in c["members"]}
        self.origin_of: dict[str, str] = {}              # filled on first use: source id -> independent origin (aibf_store.origin_roots)
        self.plan = store.plan()["subquestions"]
        self._text: dict[str, str | Exception] = {}
        self._meta: dict[str, dict] = {}
        self.fresh_days = fresh_days

    def source_meta(self, sid):
        if sid not in self._meta:
            self._meta[sid] = self.store.source_meta(sid)
        return self._meta[sid]

    def origins(self) -> dict[str, str]:
        """Source id -> the origin it belongs to. Sources of one cluster or of one publisher are one origin, and the ties chain
        (the rule the research gap report uses)."""
        if not self.origin_of and self.cluster_of:
            def publisher_of(sid):
                try:
                    return self.source_meta(sid).get("publisher") or sid
                except StoreError:
                    return sid
            self.origin_of = aibf_store.origin_roots({sid: c["id"] for sid, c in self.cluster_of.items()}, publisher_of)
        return self.origin_of

    def source_text(self, sid) -> str:
        if sid not in self._text:
            try:
                self._text[sid] = self.store.source_text(sid, verify=True)
            except StoreError as exc:
                self._text[sid] = exc
        v = self._text[sid]
        if isinstance(v, Exception):
            raise v
        return v

    def freshness_window(self) -> tuple[str, str]:
        w = self.meta.get("window") or {}
        import datetime
        ref = self.meta.get("created_at", "")[:10] or datetime.date.today().isoformat()
        try:
            cutoff = (datetime.date.fromisoformat(ref) - datetime.timedelta(days=self.fresh_days)).isoformat()
        except ValueError:
            cutoff = "1990-01-01"
        return w.get("from") or cutoff, w.get("to") or "9999-12-31"


def _resolve_citation(ctx: Context, s: str, e: str) -> dict:
    """Evaluate G3 and G4 for one citation. Returns {id, ok, gate, reason, span_text, loc, fuzzy, source}."""
    rec = {"id": f"{s}:{e}", "source": s, "ok": False}
    ev = ctx.evidence.get(e)
    if ev is None:
        return dict(rec, gate="G3", reason=f"evidence item {e} does not exist")
    if ev.get("source") != s:
        return dict(rec, gate="G3", reason=f"evidence item {e} belongs to {ev.get('source')}, not {s}")
    try:
        meta = ctx.source_meta(s)
        text = ctx.source_text(s)
    except StoreError as exc:
        return dict(rec, gate="G3", reason=str(exc))
    if ev.get("text_sha256") != meta.get("sha256_text"):
        return dict(rec, gate="G3", reason=f"{s} text changed since evidence {e} was stored (hash mismatch)")
    loc = find_verbatim(text, ev["span"])
    fuzzy, ratio = False, 1.0
    if loc is None:
        fz = locate_fuzzy(text, ev["span"])
        if fz is None:
            return dict(rec, gate="G4", reason=f"the span of {e} is not in the stored text of {s}")
        loc, fuzzy, ratio = (fz[0], fz[1]), True, fz[2]
    a, b = loc
    flagged = [f for f in meta.get("injection", []) if a < f["end"] and b > f["start"]]
    return dict(rec, ok=True, span_text=text[a:b], loc=[a, b], fuzzy=fuzzy, ratio=round(ratio, 3), flagged=flagged,
                subq=ev.get("subq"), date=_best_date(meta), published=meta.get("published", "unknown"),
                origin=meta.get("origin", ""))


def _best_date(meta: dict) -> str:
    pub = meta.get("published")
    return pub if pub and pub != "unknown" else "unknown"


_WRAPPERS = " \"'()[]{}<>\u00ab\u00bb\u2039\u203a\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f"      # quotes and brackets around a sentence (the text is normalised first, so curly ones are plain)
_CLOSERS = " \"')]}\u00bb\u201d\u2019\u300d\u300f"      # what may follow the last character of a sentence: closing quotes and brackets of every kind
_QUOTE_CLOSERS = "\"'\u00bb\u201d\u2019\u300d\u300f"
_QUOTE_OPENERS = "\"'\u00ab\u201c\u2018\u300c\u300e"
_QUOTE_MARKS = "\"\u00ab\u00bb\u201c\u201d\u300c\u300d\u300e\u300f"


def is_own_question(text: str) -> bool:
    """True when the sentence's own last character is a question mark: after the closing quotes and brackets that follow it are
    set aside, the last character is "?", and that mark does not sit inside a quotation the sentence reports ("Smith said
    "why?"" is a statement about Smith). A question mark inside a quotation counts only when the quotation is the whole sentence
    (it opens at the start and nothing else is quoted inside it). When unsure it is not a question."""
    s = text.rstrip()
    core = s.rstrip(_CLOSERS)
    if not core.endswith("?"):
        return False
    quote_closers = [c for c in s[len(core):] if c in _QUOTE_CLOSERS]
    if not quote_closers:
        return True
    lead = s[:len(s) - len(s.lstrip(_WRAPPERS))]
    if sum(1 for c in lead if c in _QUOTE_OPENERS) < len(quote_closers):
        return False                                          # the quotation opens after the sentence began: it is reported
    inside = core[len(lead):]
    if any(c in _QUOTE_MARKS for c in inside):
        return False
    return not re.search(r"(?<![^\W\d_])'|'(?![^\W\d_])", inside)      # a single quote inside that is not an apostrophe between letters


def evaluate_sentence(ctx: Context, unit: dict, idx: int, lang: str, strict_untagged: bool, fresh_policy: str,
                      min_overlap: float) -> dict:
    raw = unit["text"]
    cites, bad = parse_citations(raw)
    tag_m = _TAG.match(raw)
    tag = (tag_m.group(1).lower() if tag_m else None) or unit.get("tag")
    clean = analysis_text(raw)
    res = {"id": f"s{idx}", "start": unit["start"], "end": unit["end"], "text": raw, "label": None, "gate": None,
           "failed_gates": [], "reason": "", "citations": [], "flags": [], "entailment": "not checked", "checked": True}
    core = clean.strip().strip(_WRAPPERS)           # a sentence in quotes or brackets is counted by what is inside them
    words = re.findall(r"\w+", core, re.UNICODE)
    lang_s = detect_lang(clean) if lang == "auto" else lang
    anchors = extract_anchors(clean, lang_s)
    has_digit_anchor = bool(anchors["quantities"] or anchors["dates"] or anchors["years"] or anchors["times"] or anchors["number_chars"])
    has_name = bool(anchors["names"])
    if _ABSTAIN.search(clean) and not cites and not bad and not has_digit_anchor and not has_name:
        return dict(res, label="NON-FACTUAL", reason="abstention line", checked=False)
    # a short declarative sentence ("Inflation fell.") is a claim like a longer one when every untagged sentence has to be backed
    short_claim = strict_untagged and len(words) >= 2 and clean.rstrip().rstrip(_WRAPPERS).rstrip().endswith((".", "!", "…"))
    if len(words) < 3 and not short_claim and not cites and not bad and not has_digit_anchor and not has_name:
        return dict(res, label="NON-FACTUAL", reason="too short to be a claim", checked=False)
    if tag and not has_digit_anchor:
        return dict(res, label="NON-FACTUAL", reason=f"tagged {tag}", checked=False)
    if tag and has_digit_anchor:
        res["flags"].append(f"tag {tag} ignored: the sentence contains a number or a date")
    if is_own_question(clean) and not has_digit_anchor and not has_name and not cites and not bad:       # a name, a number or a date, or any citation marker, makes it a claim even in a question
        return dict(res, label="NON-FACTUAL", reason="question", checked=False)
    factual = bool(cites or bad or has_digit_anchor or has_name or strict_untagged)
    if not factual:
        return dict(res, label="NON-FACTUAL", reason=UNTAGGED_REASON, checked=False,
                    flags=res["flags"] + [UNCHECKED_FLAG])
    failed: list[tuple[str, str]] = []
    # G2
    if not cites and not bad:
        failed.append(("G2", "factual sentence without a citation id"))
    for b in bad:
        failed.append(("G3", f"malformed citation {b}"))
    # G3 / G4 per citation
    resolved = []
    for s, e in cites:
        c = _resolve_citation(ctx, s, e)
        resolved.append(c)
        if not c["ok"]:
            failed.append((c["gate"], c["reason"]))
    good = [c for c in resolved if c["ok"]]
    for c in good:
        if c["fuzzy"]:
            res["flags"].append(f"fuzzy span match for {c['id']} (ratio {c['ratio']})")
    # G5: the union of the cited spans must carry every anchor; a citation "supports" when its span alone does
    supporting = list(good)
    if good and not any(g in ("G3", "G4") for g, _ in failed):
        slang = detect_lang(clean + " " + " ".join(c["span_text"] for c in good)) if lang == "auto" else lang
        span_union = " \n ".join(c["span_text"] for c in good)
        why = check_anchors(clean, span_union, slang, min_overlap)
        for w in why:
            failed.append(("G5", w))
        if not why:
            alone = [c for c in good if not check_anchors(clean, c["span_text"], slang, min_overlap)]
            supporting = alone or good
            if alone and len(alone) < len(good):
                res["flags"].append("cited, but the span alone does not carry the sentence: " +
                                    ", ".join(c["id"] for c in good if c not in alone))
    # G7 injection
    for c in good:
        if c["flagged"]:
            failed.append(("G7", f"{c['id']} cites a passage flagged as an injected instruction ({c['flagged'][0]['rule']})"))
    # freshness
    if good and _CURRENT.search(clean):
        lo, hi = ctx.freshness_window()
        dates = [c["date"] for c in good]
        status = "fresh"
        if any(d == "unknown" for d in dates):
            status = "unknown"
        elif any(d < lo or d > hi for d in dates):
            status = "stale"
        res["freshness"] = {"status": status, "source_dates": dates, "window": [lo, hi]}
        if status != "fresh":
            res["flags"].append(f"phrased as current; source date {'unknown' if status == 'unknown' else min(dates)}")
            if fresh_policy == "fail":
                failed.append(("G7", f"phrased as current but the source is {status}"))
    # G6
    clusters = sorted({ctx.cluster_of[c["source"]]["id"] for c in supporting if c["source"] in ctx.cluster_of})
    origins = {ctx.origins()[c["source"]] for c in supporting if c["source"] in ctx.cluster_of}
    res["clusters"] = clusters
    res["primary"] = any(ctx.source_meta(c["source"]).get("kind") == "primary" for c in supporting)
    res["subqs"] = sorted({c["subq"] for c in good if c.get("subq")})
    res["anchors"] = {"numbers": [q["raw"].strip() for q in anchors["quantities"]] + anchors["number_chars"],
                      "dates": [d["raw"].strip() for d in anchors["dates"]] + [str(d["cands"][0][0]) for d in anchors["years"]],
                      "names": anchors["names"], "negations": anchors["negations"], "quotes": len(anchors["quotes"])}
    res["citations"] = [{k: v for k, v in c.items() if k not in ("span_text", "flagged")} for c in resolved]
    res["failed_gates"] = sorted({g for g, _ in failed}, key=lambda g: GATES.index(g))
    if failed:
        first = min(failed, key=lambda f: GATES.index(f[0]))
        res.update(label="UNSUPPORTED", gate=first[0], reason="; ".join(r for g, r in failed if g == first[0])[:400])
        res["all_reasons"] = [f"{g}: {r}" for g, r in failed][:10]
        return res
    if len(origins) < 2:
        res.update(label="SINGLE-SOURCE", gate="G6",
                   reason="one independent " + ("cluster" if len(clusters) < 2 else "origin (the sources share a publisher or one is a copy of the other)")
                   + " behind the sentence" + (" (a primary source)" if res["primary"] else ""))
        res["failed_gates"] = ["G6"]
    else:
        res["label"] = "SUPPORTED-BY-SPAN"
    res["_spans"] = [c["span_text"] for c in supporting]
    res["_span_refs"] = [(c["source"], c["loc"][0], c["loc"][1]) for c in supporting]
    return res


VERDICT_WORDS = ("SUPPORTED", "PARTIAL", "NOT")


def check_verdicts(verdicts, n_sentences: int | None = None) -> dict:
    """Validate judge verdicts supplied from outside ({"s3": {"g8": "SUPPORTED", "g9": ["PARTIAL", "NOT"]}}) before any
    of them is used. Anything else is a GateError (a clean exit 2), never counted as support: a value that is not an
    object, a key other than g8 and g9, an unknown verdict word, a g9 list that is not exactly two answers (a one-judge
    file), or a sentence id that does not exist in the report."""
    if not isinstance(verdicts, dict):
        raise GateError("the verdicts must be a JSON object keyed by sentence id")
    for sid, v in verdicts.items():
        if not isinstance(sid, str) or not re.fullmatch(r"s[1-9]\d{0,5}", sid):
            raise GateError(f"verdicts: {str(sid)[:40]!r} is not a sentence id (s1, s2, ...)")
        if n_sentences is not None and int(sid[1:]) > n_sentences:
            raise GateError(f"verdicts: {sid} does not exist, the report has {n_sentences} sentences")
        if not isinstance(v, dict):
            raise GateError(f'verdicts: {sid} must be an object like {{"g8": "SUPPORTED", "g9": ["PARTIAL", "NOT"]}}, '
                            f"not {type(v).__name__}")
        extra = sorted(str(k)[:20] for k in v if k not in ("g8", "g9"))
        if extra:
            raise GateError(f"verdicts: {sid} has unknown key(s) {', '.join(extra[:3])}; only g8 and g9 are read")
        if not v:
            raise GateError(f"verdicts: {sid} is empty; give g8, g9 or both")
        if "g8" in v and v["g8"] not in VERDICT_WORDS:
            raise GateError(f"verdicts: {sid} g8 must be one of {', '.join(VERDICT_WORDS)}")
        if "g9" in v:
            g9 = v["g9"]
            if not isinstance(g9, list) or len(g9) != 2:
                raise GateError(f"verdicts: {sid} g9 must be a list of exactly two answers, one per judge (a one-judge file is not accepted)")
            if any(x not in VERDICT_WORDS for x in g9):
                raise GateError(f"verdicts: {sid} g9 answers must each be one of {', '.join(VERDICT_WORDS)}")
    return verdicts


def apply_entailment(res: dict, verdicts) -> None:
    """Fold G8 / G9 verdicts into a result. verdicts: {"g8": "SUPPORTED"|"PARTIAL"|"NOT", "g9": [v1, v2]}."""
    if not verdicts:
        return
    g8, g9 = verdicts.get("g8"), verdicts.get("g9")
    note = []
    if g8:
        res["entailment"] = g8
        note.append(f"G8 {g8}")
        if g8 == "NOT":
            _demote(res, "G8", "the span does not entail the sentence (host judge)")
    if g9 and isinstance(g9, (list, tuple)) and len(g9) == 2:
        note.append(f"G9 {g9[0]}/{g9[1]}")
        res["entailment"] = f"G9 {g9[0]}/{g9[1]}" if not g8 else res["entailment"] + f"; G9 {g9[0]}/{g9[1]}"
        if g9[0] == "NOT" and g9[1] == "NOT":
            _demote(res, "G9", "both judges: NOT")
        elif (g9[0] == "NOT") != (g9[1] == "NOT"):
            if res["label"] in ("SUPPORTED-BY-SPAN", "SINGLE-SOURCE"):
                res["label"] = "CONTESTED"
                res["gate"] = "G9"
                res["reason"] = f"the two judges split: {g9[0]} / {g9[1]}"
    if "PARTIAL" in (g8, *(g9 or ())):
        res["flags"].append("entailment PARTIAL")


def _demote(res: dict, gate: str, reason: str) -> None:
    res.update(label="UNSUPPORTED", gate=gate, reason=reason)
    if gate not in res["failed_gates"]:
        res["failed_gates"].append(gate)


def run_gate(store: RunStore, report: str, mode: str = "remove", strict_untagged: bool = False,
             fresh_policy: str = "label", min_overlap: float = MIN_OVERLAP, lang: str = "auto",
             verdicts: dict | None = None, entailment_hook=None, crossexam_hooks=None,
             annotate: bool = True) -> dict:
    """Gate a report against a run folder. Returns {"header", "sentences", "gated_report"}."""
    if not isinstance(report, str) or not report.strip():
        raise GateError("the report is empty")
    if len(report) > MAX_REPORT_CHARS:
        raise GateError(f"the report is longer than {MAX_REPORT_CHARS} characters")
    if mode not in ("remove", "mark"):
        raise GateError("mode must be 'remove' or 'mark'")
    if fresh_policy not in ("label", "fail"):
        raise GateError("fresh_policy must be 'label' or 'fail'")
    ctx = Context(store)
    header_lang = detect_lang(report) if lang == "auto" else lang
    units = split_report(report)
    if len(units) > MAX_SENTENCES:
        raise GateError(f"more than {MAX_SENTENCES} sentences; split the report")
    if verdicts is not None:
        check_verdicts(verdicts, len(units))
    results = []
    eligible = checked = 0
    for i, u in enumerate(units, 1):
        r = evaluate_sentence(ctx, u, i, lang, strict_untagged, fresh_policy, min_overlap)
        spans = r.pop("_spans", None)
        r.pop("_span_refs", None)
        v = (verdicts or {}).get(r["id"])
        if spans and r["label"] in ("SUPPORTED-BY-SPAN", "SINGLE-SOURCE"):
            eligible += 1
            if entailment_hook is not None or crossexam_hooks:
                v = dict(v or {})
                if entailment_hook is not None:
                    v["g8"] = _hook_verdict(entailment_hook, analysis_text(r["text"]), spans)
                if crossexam_hooks:
                    v["g9"] = [_hook_verdict(h, analysis_text(r["text"]), spans) for h in crossexam_hooks][:2]
            apply_entailment(r, v)
            if r["entailment"] != "not checked":
                checked += 1
        results.append(r)
    header = build_header(ctx, results, mode, header_lang, hooks_used=bool(entailment_hook or crossexam_hooks or verdicts),
                          eligible=eligible, checked=checked)
    gated = build_gated(report, results, header, mode, annotate)
    return {"header": header, "sentences": results, "gated_report": gated}


def _hook_verdict(hook, sentence: str, spans: list[str]) -> str:
    v = hook(sentence, spans)
    if v not in ("SUPPORTED", "PARTIAL", "NOT"):
        raise GateError("an entailment hook must return 'SUPPORTED', 'PARTIAL' or 'NOT'")
    return v


def judge_pack(store: RunStore, report: str, **kw) -> list[dict]:
    """Sentences that passed the deterministic gates, with their cited spans wrapped in delimited data blocks:
    what a judge (the host agent or a two-judge cross-examination) reads for G8/G9."""
    import aibf_research
    ctx = Context(store)
    lang = kw.get("lang", "auto")
    out = []
    for i, u in enumerate(split_report(report), 1):
        r = evaluate_sentence(ctx, u, i, lang, kw.get("strict_untagged", False), kw.get("fresh_policy", "label"),
                              kw.get("min_overlap", MIN_OVERLAP))
        spans = r.pop("_spans", None)
        refs = r.pop("_span_refs", None) or []
        if spans and r["label"] in ("SUPPORTED-BY-SPAN", "SINGLE-SOURCE"):
            blocks = [aibf_research.data_block_span(store, sid, a, b)["block"] for sid, a, b in refs]
            out.append({"id": r["id"], "sentence": analysis_text(r["text"]), "spans": blocks})
    return out


def build_header(ctx: Context, results: list[dict], mode: str, lang: str, hooks_used: bool,
                 eligible: int | None = None, checked: int | None = None) -> dict:
    labels = {k: 0 for k in LABELS}
    first = {g: 0 for g in GATES}
    hits = {g: 0 for g in GATES}
    for r in results:
        labels[r["label"]] += 1
        if r["label"] in ("UNSUPPORTED", "SINGLE-SOURCE", "CONTESTED") and r["gate"]:
            first[r["gate"]] = first.get(r["gate"], 0) + 1
        for g in r["failed_gates"]:
            hits[g] = hits.get(g, 0) + 1
    surviving = {}
    for r in results:
        if r["label"] in ("SUPPORTED-BY-SPAN", "SINGLE-SOURCE", "CONTESTED"):
            for q in r.get("subqs", []):
                surviving[q] = surviving.get(q, 0) + 1
    abstain = [{"subq": s["id"], "question": s["question"]} for s in ctx.plan if not surviving.get(s["id"])]
    unchecked_untagged = sum(1 for r in results if r["reason"] == UNTAGGED_REASON)
    removed = labels["UNSUPPORTED"] if mode == "remove" else 0
    marked = labels["UNSUPPORTED"] if mode == "mark" else 0
    origins = {}
    for s in ctx.store.source_ids():
        o = ctx.source_meta(s).get("origin", "engine-fetch")
        origins[o] = origins.get(o, 0) + 1
    if not hooks_used or not eligible or not checked:
        entailment = "entailment not checked"            # no judge, no sentence that reached G8/G9, or none of them answered
    elif checked < eligible:
        entailment = (f"partially checked by the supplied judges (G8/G9): {checked} of {eligible} sentences checked, "
                      f"{eligible - checked} not checked")
    else:
        entailment = "checked by the supplied judges (G8/G9)"
    return {"sentences": len(results), "factual": len(results) - labels["NON-FACTUAL"], "labels": labels,
            "first_failing_gate": first, "any_failing_gate": hits, "removed": removed, "marked": marked,
            "unchecked_untagged": unchecked_untagged,
            "abstentions": abstain, "language": lang, "source_origins": origins,
            "entailment": entailment,
            "notice": "This gate reduces unsupported sentences and reports how many it removed or marked. It does not "
                      "prove that the sources are right, that the reasoning between them is sound, or that no contrary "
                      "evidence exists."}


def render_header(h: dict) -> str:
    lb = h["labels"]
    lines = [f"Answer gate: {h['sentences']} sentences checked, {h['factual']} factual. "
             f"Supported by span: {lb['SUPPORTED-BY-SPAN']}. Single source: {lb['SINGLE-SOURCE']}. "
             f"Unsupported: {lb['UNSUPPORTED']} ({'removed' if h['removed'] else 'marked' if h['marked'] else 'none'}). "
             f"Contested: {lb['CONTESTED']}. Non-factual: {lb['NON-FACTUAL']}.",
             f"Not checked (no citation or tag): {h['unchecked_untagged']}." + (
                 " Run the gate with --strict-untagged to require a citation or a tag on every sentence."
                 if h["unchecked_untagged"] else ""),
             "First failing gate: " + ", ".join(f"{g} {n}" for g, n in h["first_failing_gate"].items() if n) + "." if any(h["first_failing_gate"].values()) else "No sentence failed a gate.",
             f"{h['entailment'].capitalize()}.", h["notice"]]
    return "\n".join(f"> {l}" for l in lines)


def _annotate(text: str, suffix: str) -> str:
    """Append a note to a sentence; inside the last cell when the sentence is a table row."""
    t = text.rstrip()
    if t.endswith("|"):
        return t[:-1].rstrip() + suffix + " |"
    return text + suffix


def build_gated(report: str, results: list[dict], header: dict, mode: str, annotate: bool = True) -> str:
    out = report
    for r in sorted(results, key=lambda r: r["start"], reverse=True):
        a, b = r["start"], r["end"]
        original = out[a:b]
        if r["label"] == "UNSUPPORTED" and mode == "remove":
            while a > 0 and out[a - 1] in " \t":          # take the space in front of the sentence with it
                a -= 1
            if a == 0 or out[a - 1] == "\n":                # sentence began the line: take the space behind it too
                while b < len(out) and out[b] in " \t":
                    b += 1
            out = out[:a] + out[b:]
            continue
        new = original
        if r["label"] == "UNSUPPORTED":
            new = f"[UNSUPPORTED {r['gate']}: {r['reason'][:120]}] {original}"
        elif r["label"] == "CONTESTED":
            new = _annotate(original, f" [contested: {r['reason'][:100]}]")
        elif annotate and r["label"] == "SINGLE-SOURCE":
            new = _annotate(original, " [single source]")
        fr = r.get("freshness")
        if annotate and fr and fr["status"] != "fresh" and r["label"] != "UNSUPPORTED":
            ds = [d for d in fr["source_dates"] if d != "unknown"]
            new = _annotate(new, f" [source dated {min(ds)}]" if ds else " [source date unknown]")
        out = out[:a] + new + out[b:]
    lines = []
    for ln in out.split("\n"):
        if re.fullmatch(r"\s*(?:[-*+\u2022]|\d{1,3}[.)])\s*", ln):
            continue                                        # a list item whose only sentence was removed
        lines.append(ln.rstrip())
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    tail = ""
    if header["abstentions"]:
        tail = "\n\nNot found in the fetched sources:\n" + "\n".join(f"- {a['question']}" for a in header["abstentions"])
    return render_header(header) + "\n\n" + body + tail + "\n"


# --------------------------------------------------------------------------- command line


def _read_text_file(path: str, cap: int) -> str:
    p = Path(path)
    try:
        if p.stat().st_size > cap * 4:
            raise GateError(f"{path} is larger than the cap")
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise GateError(f"cannot read {path}: {exc.strerror or exc}") from None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="aibf_gate",
        description="Answer gate G1-G7 (deterministic) with hooks for G8/G9. Output is JSON. "
                    "Exit codes: 0 ran, 1 ran and --fail-on-unsupported found unsupported sentences, "
                    "2 bad input, 3 internal error.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check", help="gate a report against a run folder")
    p.add_argument("--run", required=True)
    p.add_argument("--report", required=True, help="Markdown or plain text with [S#:e#] citation ids")
    p.add_argument("--mode", choices=["remove", "mark"], default="remove", help="what to do with unsupported sentences")
    p.add_argument("--strict-untagged", action="store_true",
                   help="require a citation or a tag on every sentence: an untagged declarative sentence without a citation is UNSUPPORTED (G2). Without it, a sentence with no citation, number, date, name or tag is labelled NON-FACTUAL and is not checked; the header counts those sentences")
    p.add_argument("--fresh-policy", choices=["label", "fail"], default="label")
    p.add_argument("--min-overlap", type=float, default=MIN_OVERLAP, help="content-word overlap between sentence and span (0 turns it off)")
    p.add_argument("--lang", choices=["auto", "en", "pl"], default="auto")
    p.add_argument("--verdicts", help='JSON {"s3": {"g8": "SUPPORTED", "g9": ["PARTIAL", "NOT"]}} from the host judges')
    p.add_argument("--out-report", help="write the gated report here")
    p.add_argument("--fail-on-unsupported", action="store_true")
    p = sub.add_parser("judge-pack", help="list the sentences and spans a G8/G9 judge should read")
    p.add_argument("--run", required=True)
    p.add_argument("--report", required=True)
    p.add_argument("--lang", choices=["auto", "en", "pl"], default="auto")
    return ap


def main(argv=None) -> int:
    aibf_store.setup_stdio()
    ap = build_parser()
    try:
        a = ap.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    try:
        store = RunStore.open(a.run)
        report = _read_text_file(a.report, MAX_REPORT_CHARS)
        if a.cmd == "judge-pack":
            print(json.dumps(judge_pack(store, report, lang=a.lang), ensure_ascii=False, indent=1))
            return 0
        verdicts = None
        if a.verdicts:
            try:
                verdicts = json.loads(_read_text_file(a.verdicts, 2_000_000))
            except (ValueError, RecursionError):
                raise GateError(f"{a.verdicts} is not valid JSON") from None
            if not isinstance(verdicts, dict):
                raise GateError("the verdicts file must be a JSON object keyed by sentence id")
        out = run_gate(store, report, a.mode, a.strict_untagged, a.fresh_policy, a.min_overlap, a.lang, verdicts)
        if a.out_report:
            Path(a.out_report).write_text(out["gated_report"], encoding="utf-8")
        print(json.dumps(out, ensure_ascii=False, indent=1))
        if a.fail_on_unsupported and out["header"]["labels"]["UNSUPPORTED"]:
            return 1
        return 0
    except (GateError, StoreError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc.strerror or exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - one clean line, no traceback
        print(f"internal error: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
