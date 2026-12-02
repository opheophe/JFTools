"""Subtitle language classification (ported from Subber).

Turns container tags and filenames into display names, decides which tracks
"Smart mark" would delete, and builds the Search filter flags.
"""
from __future__ import annotations

import re
import unicodedata

from .config import config
from .languages import (
    language_code,
    language_family,
    language_name,
    language_prefix_name,
)

# Name tokens that carry no language information. File extensions and release
# tags are here because Smart mark and external subtitle detection also read
# filenames ("Movie.Unknown.srt", "Movie.English.DTS.srt"); without them the
# ISO 639-3 codes "srt" (Sauri), "aac" (Ari) and "dts" (Toro So Dogon) would
# look like languages.
_SUBTITLE_NOISE_TOKENS = {
    "forced", "sdh", "cc", "hi", "default", "full", "normal",
    "srt", "ass", "ssa", "sub", "subs", "vtt", "sup", "idx", "sbv", "ttml",
    "mkv", "mp4", "m4v", "avi", "mov", "txt",
    "aac", "ac3", "eac3", "dts", "truehd", "atmos", "flac", "opus", "mp3",
    "x264", "x265", "h264", "h265", "hevc", "av1", "avc",
    "web", "web-dl", "webdl", "webrip", "bluray", "brrip", "bdrip",
    "hdrip", "dvdrip", "remux", "uhd", "hdr", "dv", "sdr",
    "repack", "proper", "extended", "uncut", "multi", "dual",
    "ai", "dub", "dubbed", "subbed", "commentary",
}


# ---- classification (ported from Subber) -----------------------------------


def _subtitle_lang_name(code: str) -> str:
    """Resolve an ISO code, full name, or BCP 47 tag to a display name."""
    return language_name(code)


def _language_token(value: str) -> str:
    """One language token, lowercased and stripped of a region suffix."""
    token = re.split(r"[-_]", (value or "").strip(), maxsplit=1)[0].lower()
    return re.sub(r"[^a-z0-9]", "", token)


def _language_parts(raw: str) -> list[str]:
    """Split a Settings value without breaking multi-word language names.

    ``"English, Swedish"`` and ``"en,sv"`` both become one part per language,
    but ``"Norwegian Bokmål"`` stays whole instead of turning into two codes.
    """
    parts: list[str] = []
    for chunk in re.split(r"[,;]+", raw or ""):
        chunk = chunk.strip()
        if not chunk:
            continue
        if _subtitle_lang_name(chunk) != "Unknown":
            parts.append(chunk)
        else:
            parts.extend(p for p in re.split(r"\s+", chunk) if p)
    return parts


def normalize_language_codes(raw: str) -> str:
    """Settings input -> comma-separated codes, accepting full names too.

    OpenSubtitles expects codes, while the Settings field is friendlier if
    ``English, Swedish`` works as well as ``en,sv``. Unknown tokens are kept
    as-is so a code we do not know still reaches the search API.
    """
    codes: list[str] = []
    for part in _language_parts(raw):
        code = language_code(part) or _language_token(part)
        if code and code not in codes:
            codes.append(code)
    return ",".join(codes)


def preferred_language_names(raw: str | None = None) -> list[str]:
    """Canonical display names from the preferred-languages setting."""
    if raw is None:
        raw = config.settings.opensubtitles_languages
    if not (raw or "").strip():
        raw = "en"
    names: list[str] = []
    for part in _language_parts(raw):
        name = _subtitle_lang_name(part)
        if name != "Unknown" and name not in names:
            names.append(name)
    return names


def _text_tokens(lowered: str) -> list[str]:
    """The words of ``lowered``, keeping letters and combining marks.

    A plain ``\\w+`` regex splits Indic words at their virama and vowel signs
    (those are marks, not word characters): "ಕನ್ನಡ" would come out as "ಕನ" +
    "ನಡ" and never match the language table. Keeping mark characters makes
    every script read as one word.
    """
    cleaned = "".join(
        c if unicodedata.category(c)[0] in ("L", "M") else " "
        for c in lowered
    )
    return cleaned.split()


def _language_from_text(text: str) -> str:
    """Best-effort language from a subtitle title, used only when the tag is
    missing/unknown.

    The language is often carried in parentheses — ``Unknown (Català)`` is
    Catalan — so those words count just like the rest of the title. Full names
    and 3-letter codes are safe anywhere; a 2-letter code is only trusted when
    it is the sole meaningful token, so titles like "No" do not turn into
    Norwegian by accident."""
    lowered = (text or "").lower()
    plain = " ".join(_text_tokens(lowered))
    # Two-word names whose first word alone would point at the wrong language:
    # "Bahasa Melayu" is Malay, "Bahasa Indonesia" is Indonesian.
    if "melayu" in lowered:
        return "Malay"
    if "bahasa indonesia" in plain or "indonesia" in lowered or "indonesian" in lowered:
        return "Indonesian"
    # Keep the dialect when the title says it, instead of collapsing both to
    # the generic "Norwegian" via the first token. ``plain`` also matches
    # titles such as "Norwegian (Bokmål)".
    if (
        "norsk bokmål" in plain
        or "norsk bokmal" in plain
        or "norwegian bokmål" in plain
        or "norwegian bokmal" in plain
    ):
        return "Norwegian Bokmål"
    if "nynorsk" in plain:
        return "Norwegian Nynorsk"
    tokens = [
        t for t in plain.split()
        if t not in _SUBTITLE_NOISE_TOKENS and t != "unknown"
    ]
    for token in tokens:
        if len(token) < 3:
            continue
        name = _subtitle_lang_name(token)
        if name != "Unknown":
            return name
        # A title like "English SDH" or "Catalan forced" runs the language and
        # the noise token together after filename punctuation is stripped.
        for end in range(3, len(token)):
            name = language_prefix_name(token[:end])
            if name == "Unknown":
                continue
            rest = token[end:]
            if not rest or rest in _SUBTITLE_NOISE_TOKENS:
                return name
    if len(tokens) == 1 and len(tokens[0]) == 2:
        name = _subtitle_lang_name(tokens[0])
        return "" if name == "Unknown" else name
    return ""


def _subtitle_label(code: str, title: str = "") -> tuple[str, str]:
    """``(lang, display name)`` for an embedded subtitle stream.

    The container tag wins. When it is missing or ``und``, a title such as
    ``English SDH`` is still useful, so use it as a fallback and display the
    title as-is instead of repeating the language twice.
    """
    lang = _subtitle_lang_name(code)
    title = (title or "").strip()
    if lang == "Unknown" and title:
        derived = _language_from_text(title)
        if derived:
            return derived, title
    name = lang if (not title or title.lower() == lang.lower()) else f"{lang} ({title})"
    return lang, name


def smart_subtitle_marks(
    subtitles: list[dict], raw: str | None = None
) -> tuple[list[int], list[str]]:
    """Indices of subtitles Smart mark would delete: non-preferred and forced.

    ``Unknown`` non-forced tracks are deliberately left unmarked: deleting a
    track whose language could not be read is the one mistake Smart mark must
    not make. Forced tracks are different: they are normally disposable when a
    full subtitle is available, so they are marked even when their language is
    preferred. Audio marks are handled by the dialog and are never touched here.
    """
    preferred = preferred_language_names(raw)
    if not preferred:
        return [], []
    wanted = {language_family(name) for name in preferred}
    marks: list[int] = []
    for track in subtitles:
        index = track.get("index")
        if index is None:
            continue
        if track.get("forced"):
            marks.append(index)
            continue
        lang = track.get("lang") or "Unknown"
        if lang == "Unknown":
            lang = _language_from_text(str(track.get("name") or ""))
        if lang and lang != "Unknown" and language_family(lang) not in wanted:
            marks.append(index)
    return marks, preferred


def external_smart_marks(external: list[dict], preferred: list[str]) -> list[str]:
    """External subtitle files Smart mark would delete.

    The same policy as :func:`smart_subtitle_marks`: every forced file, plus
    every file whose language is not preferred. A file whose language could
    not be read is left alone unless its name says otherwise.
    """
    wanted = {language_family(name) for name in preferred}
    marks: list[str] = []
    for entry in external:
        if entry.get("forced"):
            marks.append(entry["file"])
            continue
        lang = entry.get("lang") or "Unknown"
        if lang == "Unknown":
            lang = _language_from_text(entry["file"])
        if lang and lang != "Unknown" and language_family(lang) not in wanted:
            marks.append(entry["file"])
    return marks


def _classify_tracks(
    internal: list[dict],
    external: list[dict],
    preferred: list[str] | None = None,
) -> dict:
    """Classify a file's subtitle tracks for the Search filters.

    ``internal`` tracks are ``{lang, name, forced, codec}``; ``external``
    entries are ``{file, lang, forced, ai, tiny}``. ``preferred`` is the
    Settings language list; when omitted it is read from the current settings.

    Every returned flag is independent so the four Search filter groups can
    each be exhaustive when all of their options are selected:

    - ``preferred`` / ``foreign`` / ``unknown`` describe the language of every
      track, including forced and tiny ones.
    - ``good`` is any normal subtitle (not forced, not tiny) in any language,
      AI or otherwise.
    - ``acceptable`` is a normal, non-AI subtitle in a preferred language;
      ``acceptable_ai`` is a normal AI-generated one in a preferred language.
    - ``unknown_normal`` is a normal subtitle whose language is unknown, so the
      Search page can treat those separately from forced/tiny ones.
    - ``forced`` and ``tiny`` are the two special kinds that are not ``good``.
    - ``nosubs`` means the file has no subtitle tracks at all.
    """
    if preferred is None:
        preferred = preferred_language_names()
    wanted = {language_family(name) for name in preferred}

    tracks: list[dict] = []
    for t in internal:
        tracks.append({
            "lang": t.get("lang") or "Unknown",
            "forced": bool(t.get("forced")),
            "tiny": False,
            "ai": False,
        })
    for e in external:
        tracks.append({
            "lang": e.get("lang") or "Unknown",
            "forced": bool(e.get("forced")),
            "tiny": bool(e.get("tiny")),
            "ai": bool(e.get("ai")),
        })

    normal = [t for t in tracks if not t["forced"] and not t["tiny"]]
    preferred_normal = [t for t in normal if language_family(t["lang"]) in wanted]
    return {
        "preferred": any(language_family(t["lang"]) in wanted for t in tracks),
        "foreign": any(
            language_family(t["lang"]) not in wanted and t["lang"] != "Unknown"
            for t in tracks
        ),
        "unknown": any(t["lang"] == "Unknown" for t in tracks),
        "unknown_normal": any(t["lang"] == "Unknown" for t in normal),
        "good": bool(normal),
        "acceptable": any(not t["ai"] for t in preferred_normal),
        "acceptable_ai": any(t["ai"] for t in preferred_normal),
        "ai": any(t["ai"] for t in tracks),
        "forced": any(t["forced"] for t in tracks),
        "tiny": any(t["tiny"] for t in tracks),
        "nosubs": not tracks,
    }
