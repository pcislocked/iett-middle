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
_HYPHEN_CODE_RE = re.compile(r"^([A-Za-zÇĞİÖŞÜçğıöşü]+)\s+(\d[A-Za-zÇĞİÖŞÜçğıöşü0-9]*)$")
_GLUED_CODE_RE = re.compile(r"^([A-Za-zÇĞİÖŞÜçğıöşü]{1,2})(\d[A-Za-zÇĞİÖŞÜçğıöşü0-9]*)$")
# Disjoint branches, strictly O(n): matches split route-code queries like 'e 3', 'e 58', '500 t', '14 m'.
_SPLIT_CODE_QUERY_RE = re.compile(r"^(?:[a-z]{1,2} \d[a-z0-9]*|\d+ [a-z]{1,2})$")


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


def extract_search_keys(code: str, name: str) -> tuple[str, str, list[str]]:
    """Compute (compact_code, compact_name, combined_tokens) in a single fold pass."""
    f_code = fold_turkish(code)
    f_name = fold_turkish(name)
    c_code = _NON_ALNUM_RE.sub("", f_code)
    c_name = _NON_ALNUM_RE.sub("", f_name)
    code_toks = [tok for tok in _NON_ALNUM_RE.split(f_code) if tok]
    name_toks = [tok for tok in _NON_ALNUM_RE.split(f_name) if tok]
    return (c_code, c_name, code_toks + name_toks)


def _is_split_code_query(q_tokens: list[str]) -> bool:
    """Return True for short split route-code queries (e.g. 'E-3', 'E 58', '500 T')."""
    if len(q_tokens) != 2:
        return False
    return bool(_SPLIT_CODE_QUERY_RE.match(f"{q_tokens[0]} {q_tokens[1]}"))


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
    c_name: str | None = None,
    hay_tokens: list[str] | None = None,
    q_compact: str | None = None,
    q_tokens: list[str] | None = None,
) -> tuple[int, int, str, str] | None:
    """Return a sortable relevance tuple (lower is better), or None if no match.

    Tiers:
        0: Exact compact code match (e.g. 'E 58' / 'E58' -> 'E-58')
        1: Compact code prefix match (e.g. '14' -> '14', '14M' before '114')
        2: Exact compact name match (e.g. 'kadikoy' -> 'KADIKÖY')
        3: Compact name prefix match (e.g. 'kadikoy' -> 'KADIKÖY RIHTIM')
        4: All query tokens match prefixes of target tokens (word-start match, any order)
        5: Compact substring match in code or name (never across code+name boundary)
        6: All query tokens appear in code or name (order-independent)
    """
    cq = q_compact if q_compact is not None else compact_key(query)
    if not cq:
        return None
    qtoks = q_tokens if q_tokens is not None else tokenize(query)

    if c_code is None or c_name is None or hay_tokens is None:
        ext_code, ext_name, ext_toks = extract_search_keys(code, name)
        cc = c_code if c_code is not None else ext_code
        cn = c_name if c_name is not None else ext_name
        htoks = hay_tokens if hay_tokens is not None else ext_toks
    else:
        cc = c_code
        cn = c_name
        htoks = hay_tokens

    split_code_q = _is_split_code_query(qtoks)

    if cc and cc == cq:
        return (0, len(cc), cc, cn)
    if cc and cc.startswith(cq):
        return (1, len(cc), cc, cn)
    if cn and cn == cq:
        return (2, len(cn), cn, cc)
    if cn and cn.startswith(cq):
        return (3, len(cn), cn, cc)
    if (
        not split_code_q
        and qtoks
        and all(
            any((ht == qt if len(qt) == 1 else ht.startswith(qt)) for ht in htoks) for qt in qtoks
        )
    ):
        return (4, len(cn), cn, cc)
    if (cc and cq in cc) or (cn and cq in cn):
        return (5, len(cn), cn, cc)
    if (
        not split_code_q
        and qtoks
        and all((qt in htoks if len(qt) == 1 else (qt in cc or qt in cn)) for qt in qtoks)
    ):
        return (6, len(cn), cn, cc)
    return None
