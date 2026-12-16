"""Zero-dependency Chinese/English fuzzy search helper (OR branches, AND terms, CJK tight-span subsequence, acronyms, 1-edit typo tolerance)."""
from __future__ import annotations

import re
from typing import Iterable

_OR_SPLIT_RE = re.compile(r"[|｜,，、;；]+")
_COMPACT_STRIP_RE = re.compile(r"[\s\-_./\\()（）\[\]【】:：·•+]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z]|\b)")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _levenshtein_le1(a: str, b: str) -> bool:
    """Fast O(n) check whether edit distance (including 1 adjacent transposition) between a and b is <= 1."""
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if a == b:
        return True
    if la == lb:
        diffs = [i for i in range(la) if a[i] != b[i]]
        if len(diffs) == 1:
            return True
        if len(diffs) == 2:
            i, j = diffs
            return j == i + 1 and a[i] == b[j] and a[j] == b[i]
        return False
    # Make a the shorter string
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif not skipped:
            skipped = True
            j += 1
        else:
            return False
    return True


def _tight_subsequence(needle: str, haystack: str, max_span: int) -> bool:
    """Return True if all characters of needle appear in order within a contiguous window <= max_span."""
    if not needle or len(needle) > len(haystack):
        return False
    first = needle[0]
    start = 0
    nlen = len(needle)
    while True:
        pos = haystack.find(first, start)
        if pos < 0:
            return False
        cur = pos
        ok = True
        for ch in needle[1:]:
            nxt = haystack.find(ch, cur + 1)
            if nxt < 0 or (nxt - pos + 1) > max_span:
                ok = False
                break
            cur = nxt
        if ok and (cur - pos + 1) <= max_span:
            return True
        start = pos + 1


def _extract_acronyms(raw_field: str) -> set[str]:
    """Extract lowercase word-initial & CamelCase acronyms (e.g. 'Agent Usage Hub' -> 'auh', 'MyWorkSpace' -> 'mws')."""
    out: set[str] = set()
    for chunk in re.split(r"[/\\|,，;；\n]+", raw_field):
        parts = _CAMEL_SPLIT_RE.findall(chunk)
        if len(parts) >= 2:
            initials = "".join(p[0].lower() for p in parts if p)
            if len(initials) >= 2:
                out.add(initials)
        words = _ASCII_WORD_RE.findall(chunk.lower())
        if len(words) >= 2:
            initials2 = "".join(w[0] for w in words if w)
            if len(initials2) >= 2:
                out.add(initials2)
    return out


def parse_query_branches(query: str) -> list[list[str]]:
    """Parse query into OR branches of whitespace-separated AND tokens."""
    branches: list[list[str]] = []
    for raw_branch in _OR_SPLIT_RE.split(str(query or "")):
        toks = [t.strip().lower() for t in raw_branch.split() if t.strip()]
        if toks:
            branches.append(toks)
    return branches


def match_query(query: str, fields: Iterable[str | None]) -> float:
    """Return fuzzy relevance score in [0.0, 1.0] (0.0 means no match)."""
    branches = parse_query_branches(query)
    if not branches:
        return 1.0

    raw_fields = [str(f).strip() for f in fields if f and str(f).strip()]
    if not raw_fields:
        return 0.0

    lower_fields = [f.lower() for f in raw_fields]
    compact_fields = [_COMPACT_STRIP_RE.sub("", f) for f in lower_fields]
    words_cache: set[str] | None = None
    acronyms_cache: set[str] | None = None

    def _token_score(tok: str) -> float:
        nonlocal words_cache, acronyms_cache
        # Tier 1: Exact case-insensitive substring
        for f in lower_fields:
            if tok in f:
                return 1.0
        # Tier 1b: Punctuation/space-stripped substring (e.g. 'myworkspace' -> 'My Work Space')
        tok_compact = _COMPACT_STRIP_RE.sub("", tok)
        if tok_compact and tok_compact != tok:
            for cf in compact_fields:
                if tok_compact in cf:
                    return 0.95
        elif tok_compact:
            for cf in compact_fields:
                if tok_compact in cf:
                    return 0.95

        # Tier 2: CJK tight-span ordered subsequence (e.g. '光伏模型' -> '光伏产业...成本模型')
        if _has_cjk(tok_compact) and len(tok_compact) >= 2:
            max_span = max(len(tok_compact) * 8, 36)
            for cf in compact_fields:
                if len(cf) <= 400 and _tight_subsequence(tok_compact, cf, max_span):
                    return 0.80
                elif len(cf) > 400:
                    # Check sentence/line slices on long blobs to avoid cross-sentence noise
                    for seg in re.split(r"[\n。！？!?]+", cf):
                        if seg and _tight_subsequence(tok_compact, seg[:240], max_span):
                            return 0.78

        # Tier 3: ASCII acronym & 1-edit typo tolerance
        if tok_compact.isascii() and tok_compact.isalnum():
            if len(tok_compact) >= 2:
                if acronyms_cache is None:
                    acronyms_cache = set()
                    for rf in raw_fields:
                        if len(rf) <= 100:
                            acronyms_cache.update(_extract_acronyms(rf))
                for acr in acronyms_cache:
                    if tok_compact == acr or (len(tok_compact) >= 3 and tok_compact in acr):
                        return 0.75
            if len(tok_compact) >= 4:
                if words_cache is None:
                    words_cache = set()
                    for lf in lower_fields:
                        words_cache.update(_ASCII_WORD_RE.findall(lf))
                for w in words_cache:
                    if len(w) >= 4 and _levenshtein_le1(tok_compact, w):
                        return 0.72
        return 0.0

    best = 0.0
    for branch in branches:
        total = 0.0
        matched = True
        for tok in branch:
            sc = _token_score(tok)
            if sc <= 0.0:
                matched = False
                break
            total += sc
        if matched:
            best = max(best, total / len(branch))
    return best
