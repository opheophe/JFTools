"""Filename cleaning and title/year matching for Movie Match.

Jellyfin reports a title and year; the file on disk carries release tags. These
helpers strip the noise and score how likely the two describe the same thing.
"""
from __future__ import annotations

import difflib
import re
from pathlib import Path

_RELEASE_TOKENS = re.compile(
    r"\b("
    r"2160p|1080p|720p|480p|4k|uhd|hdr10\+?|hdr|dv|dolby\s?vision|sdr|"
    r"bluray|blu-?ray|brrip|bdrip|bd-?remux|remux|webrip|web-?dl|webdl|web|hdrip|dvdrip|dvd|hdtv|camrip|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|xvid|divx|10bit|8bit|hi10p|"
    r"aac|ac3|eac3|ddp?\d?(?:\.\d)?|dd\+|dts(?:-hd)?(?:\s?ma)?|truehd|atmos|flac|mp3|"
    r"\d+ch|5\.1|7\.1|2\.0|"
    r"yts|yify|rarbg|ntg|orarbg|uindex|psa|evo|cmrg|framestor|"
    r"internal|proper|repack|extended|unrated|remastered|multi|dual\s?audio|"
    r"amzn|nf|dsnp|hmax|atvp|hulu|itunes"
    r")\b",
    re.IGNORECASE,
)

_NUM_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20",
}

_ROMAN_RE = re.compile(
    r"^(?=[mdclxvi])m{0,4}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$"
)
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}

# Only multi-character Roman numerals up to XX are read as numbers. Single
# letters stay as-is ("X-Men", "I Am Legend") and larger forms ("dc", "cm",
# "mm") are left alone so real words never gain phantom digits.
_ROMAN_SEQUEL_MAX = 20


def _roman_to_int(token: str):
    """Arabic value of a canonical Roman numeral token, else None."""
    if not token or not _ROMAN_RE.match(token):
        return None
    total = 0
    prev = 0
    for ch in reversed(token):
        val = _ROMAN_VALUES[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total


def clean_release_tags(name: str) -> str:
    """Strip file extensions, separators and common release/quality tags."""
    s = str(name or "")
    s = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", s)
    s = re.sub(r"[._]+", " ", s)
    s = _RELEASE_TOKENS.sub(" ", s)
    s = re.sub(r"[\[\]\(\)\{\}]", " ", s)
    s = re.sub(r"[^A-Za-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm(s: str) -> str:
    s = str(s or "").lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    out = []
    for t in s.split():
        t = _NUM_WORDS.get(t, t)
        if not t.isdigit() and len(t) >= 2:
            rv = _roman_to_int(t)
            if rv is not None and 2 <= rv <= _ROMAN_SEQUEL_MAX:
                t = str(rv)
        out.append(t)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def _lcs_frac(short: str, long: str) -> float:
    if not short or not long:
        return 0.0
    sm = difflib.SequenceMatcher(None, short, long)
    m = sm.find_longest_match(0, len(short), 0, len(long))
    return m.size / len(short)


def _year_tokens(tokens):
    return {t for t in tokens if re.fullmatch(r"(19|20)\d{2}", t)}


def name_match_score(disc_name: str, jf_name: str, jf_year=None) -> int:
    """Score how well a (cleaned) file name matches Jellyfin's title (0-100).

    The year is ignored here — it is scored separately via year_match_category().
    """
    a = _norm(disc_name)
    b = _norm(jf_name)
    if not a or not b:
        return 0
    if a == b:
        return 100

    a_toks = a.split()
    b_toks = b.split()

    if jf_year:
        jy = str(int(jf_year))
        a_core_toks = [t for t in a_toks if t != jy]
        b_core_toks = [t for t in b_toks if t != jy]
    else:
        a_core_toks, b_core_toks = a_toks, b_toks

    if b_core_toks and len(b_core_toks) <= len(a_core_toks):
        small, large = b_core_toks, a_core_toks
    else:
        small, large = a_core_toks, b_core_toks
    if small:
        large_set = set(large)
        coverage = sum(1 for t in small if t in large_set) / len(small)
    else:
        coverage = 0.0

    a_core = " ".join(a_core_toks)
    b_core = " ".join(b_core_toks)
    short, long = (b_core, a_core) if len(b_core) <= len(a_core) else (a_core, b_core)
    partial = _lcs_frac(short, long)

    score = 0.55 * coverage + 0.45 * partial
    if a_core != b_core:
        score = min(score, 0.95)

    # A Jellyfin digit is missing only when the file side has neither the same
    # digit nor an equivalent Roman numeral ("2" matches both "2" and "II").
    disc_nums = set()
    for t in a_core_toks:
        if t.isdigit():
            disc_nums.add(int(t))
        else:
            rv = _roman_to_int(t)
            if rv is not None:
                disc_nums.add(rv)
    for t in b_core_toks:
        if t.isdigit() and int(t) not in disc_nums:
            score = min(score, 0.20)
            break

    return max(1, round(score * 100))


def _path_years(path: str) -> list[int]:
    """All standalone/[year]/(year) years found in the filename and folder."""
    p = Path(path)
    years = []
    for s in (p.name, p.parent.name):
        for m in re.findall(r"\b((?:19|20)\d{2})\b", s):
            yv = int(m)
            if 1900 <= yv <= 2100:
                years.append(yv)
    return years


def year_match_category(path: str, jf_year) -> str:
    """Classify how the path's years compare to Jellyfin's year.

    Jellyfin-first: check whether Jellyfin's year appears in the path, rather
    than guessing which number in the filename is the year. Returns one of
    "Correct", "+/-1 year", "Mismatch" or "No year".
    """
    if jf_year is None:
        return "No year"
    jf = int(jf_year)
    years = _path_years(path)
    if jf in years:
        return "Correct"
    if not years:
        return "No year"
    closest = min(years, key=lambda y: abs(y - jf))
    if abs(closest - jf) == 1:
        return "+/-1 year"
    return "Mismatch"
