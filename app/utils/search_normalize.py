"""Turkish-aware text folding, compact sanitization, and relevance scoring for transit search."""

from __future__ import annotations

import re
import unicodedata

# Explicit Turkish character folding BEFORE NFKD so İ/I/ı/i all collapse cleanly to 'i'.
_TR_FOLD_TABLE = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "i": "i",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ş": "s",
        "ş": "s",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_HYPHEN_CODE_RE = re.compile(r"^([A-Za-zÇĞİÖŞÜçğıöşü]+)\s+(\d+[A-Za-zÇĞİÖŞÜçğıöşü0-9]*)$")
_GLUED_CODE_RE = re.compile(r"^([A-Za-zÇĞİÖŞÜçğıöşü]{1,2})(\d+[A-Za-zÇĞİÖŞÜçğıöşü0-9]*)$")


def turkish_upper(text: str) -> str:
    """Uppercase preserving Turkish dotted/dotless I (i -> İ, ı -> I)."""
    return text.replace("i", "İ").replace("ı", "I").upper()


def fold_turkish(text: str) -> str:
    """Fold Turkish characters and diacritics to lowercase ASCII."""
    if not text:
        return ""
    folded = text.translate(_TR_FOLD_TABLE).lower()
    decomposed = unicodedata.normalize("NFKD", folded)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def compact_key(text: str) -> str:
    """Strip all spaces, hyphens, and punctuation after Turkish folding.

    Examples:
        "E-3 SABİHA GÖKÇEN - LEVENT" -> "e3sabihagokcenlevent"
        "Sabıha Gökçen İİİİ"         -> "sabihagokceniiii"
        "E 58" / "E-58" / "E58"      -> "e58"
    """
    return _NON_ALNUM_RE.sub("", fold_turkish(text))


def tokenize(text: str) -> list[str]:
    """Split folded text into lowercase alphanumeric tokens."""
    folded = fold_turkish(text)
    return [tok for tok in _NON_ALNUM_RE.split(folded) if tok]


def route_query_variants(query: str) -> list[str]:
    """Generate upstream Mobiett LIKE query variants for fallback when catalog is unavailable.

    E.g. 'E 58' or 'E58' -> ['E 58', 'E-58', 'E58'] (Turkish-uppercased, deduplicated).
    """
    raw = query.strip()
    if not raw:
        return []
    candidates: list[str] = [turkish_upper(raw)]
    m_space = _HYPHEN_CODE_RE.match(raw)
    if m_space:
        prefix, rest = m_space.group(1), m_space.group(2)
        candidates.append(turkish_upper(f"{prefix}-{rest}"))
        candidates.append(turkish_upper(f"{prefix}{rest}"))
    else:
        m_glued = _GLUED_CODE_RE.match(raw)
        if m_glued:
            prefix, rest = m_glued.group(1), m_glued.group(2)
            candidates.append(turkish_upper(f"{prefix}-{rest}"))
    seen: set[str] = set()
    out: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def score_match(
    query: str,
    code: str,
    name: str,
    *,
    c_code: str | None = None,
    c_full: str | None = None,
    hay_tokens: list[str] | None = None,
    q_compact: str | None = None,
    q_tokens: list[str] | None = None,
) -> tuple[int, int, str, str] | None:
    """Return a sortable relevance tuple (lower is better), or None if no match.

    Tiers:
        0: Exact compact code match (e.g. 'E 58' / 'E58' -> 'E-58')
        1: Compact code prefix match (e.g. '14' -> '14', '14M' before '114')
        2: All query tokens match prefixes of target tokens (word-start match, any order)
        3: Compact substring match in code+name (e.g. 'sabihagokcen' in 'e3sabihagokcenlevent')
        4: All query tokens appear anywhere in compact code+name (order-independent)
    """
    cq = q_compact if q_compact is not None else compact_key(query)
    if not cq:
        return None
    qtoks = q_tokens if q_tokens is not None else tokenize(query)

    cc = c_code if c_code is not None else compact_key(code)
    cf = c_full if c_full is not None else (cc + compact_key(name))
    htoks = hay_tokens if hay_tokens is not None else (tokenize(code) + tokenize(name))

    if cc and cc == cq:
        tier = 0
    elif cc and cc.startswith(cq):
        tier = 1
    elif qtoks and all(any(ht.startswith(qt) for ht in htoks) for qt in qtoks):
        tier = 2
    elif cq in cf:
        tier = 3
    elif qtoks and all(qt in cf for qt in qtoks):
        tier = 4
    else:
        return None

    return (tier, len(cc), cc, cf)
