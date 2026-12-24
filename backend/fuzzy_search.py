"""Zero-dependency Chinese/English fuzzy search helper (OR branches, AND terms, CJK tight-span subsequence, acronyms, 1-edit typo tolerance)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable

_OR_SPLIT_RE = re.compile(r"[|｜,，、;；]+")
_COMPACT_STRIP_RE = re.compile(r"[\s\-_./\\()（）\[\]【】:：·•+]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z]|\b)")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_SENTENCE_SPLIT_RE = re.compile(r"[\n。！？!?]+")
_LITERAL_ID_RE = re.compile(r"^[a-z][a-z0-9_-]+:.+")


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


@dataclass(frozen=True, slots=True)
class CompiledTerm:
    raw: str
    compact: str
    is_cjk: bool
    max_span: int
    is_ascii_alnum: bool
    is_literal_id: bool


@dataclass(frozen=True, slots=True)
class CompiledQuery:
    branches: tuple[tuple[CompiledTerm, ...], ...]


def _compile_term(tok: str) -> CompiledTerm:
    compact = _COMPACT_STRIP_RE.sub("", tok)
    is_cjk = bool(compact and len(compact) >= 2 and _has_cjk(compact))
    return CompiledTerm(
        raw=tok,
        compact=compact,
        is_cjk=is_cjk,
        max_span=max(len(compact) * 8, 36) if is_cjk else 0,
        is_ascii_alnum=bool(compact and compact.isascii() and compact.isalnum()),
        is_literal_id=bool(_LITERAL_ID_RE.match(tok)),
    )


@lru_cache(maxsize=512)
def compile_query(query: str) -> CompiledQuery:
    """Compile a search string once into reusable normalized OR-of-AND branches."""
    branches: list[tuple[CompiledTerm, ...]] = []
    for raw_branch in _OR_SPLIT_RE.split(str(query or "")):
        toks = [t.strip().lower() for t in raw_branch.split() if t.strip()]
        if toks:
            branches.append(tuple(_compile_term(t) for t in toks))
    return CompiledQuery(branches=tuple(branches))


@dataclass(slots=True)
class PreparedField:
    name: str
    raw: str
    lower: str
    compact: str
    has_cjk: bool
    cjk_slices: tuple[str, ...]
    _acronyms: frozenset[str] | None = field(default=None, repr=False)
    _words_by_len: dict[int, tuple[str, ...]] | None = field(default=None, repr=False)

    def get_acronyms(self) -> frozenset[str]:
        if self._acronyms is None:
            self._acronyms = frozenset(_extract_acronyms(self.raw)) if len(self.raw) <= 100 else frozenset()
        return self._acronyms

    def get_words_by_len(self) -> dict[int, tuple[str, ...]]:
        if self._words_by_len is None:
            buckets: dict[int, set[str]] = {}
            for w in _ASCII_WORD_RE.findall(self.lower):
                lw = len(w)
                if lw >= 4:
                    buckets.setdefault(lw, set()).add(w)
            self._words_by_len = {k: tuple(v) for k, v in buckets.items()}
        return self._words_by_len


@dataclass(slots=True)
class PreparedDoc:
    fields: tuple[PreparedField, ...]
    joined_lower: str
    joined_compact: str
    any_cjk: bool
    _acronyms: frozenset[str] | None = field(default=None, repr=False)
    _words_by_len: dict[int, tuple[str, ...]] | None = field(default=None, repr=False)

    def get_acronyms(self) -> frozenset[str]:
        if self._acronyms is None:
            acrs: set[str] = set()
            for f in self.fields:
                if len(f.raw) <= 100:
                    acrs.update(f.get_acronyms())
            self._acronyms = frozenset(acrs)
        return self._acronyms

    def get_words_by_len(self) -> dict[int, tuple[str, ...]]:
        if self._words_by_len is None:
            buckets: dict[int, set[str]] = {}
            for f in self.fields:
                for lw, ws in f.get_words_by_len().items():
                    buckets.setdefault(lw, set()).update(ws)
            self._words_by_len = {k: tuple(v) for k, v in buckets.items()}
        return self._words_by_len


def prepare_doc(named_fields: Iterable[tuple[str, str | None]]) -> PreparedDoc:
    """Pre-normalize fields once so repeated fuzzy searches avoid regex & allocation overhead."""
    prepared: list[PreparedField] = []
    lowers: list[str] = []
    compacts: list[str] = []
    any_cjk = False
    for name, raw_val in named_fields:
        if not raw_val:
            continue
        raw = str(raw_val).strip()
        if not raw:
            continue
        lower = raw.lower()
        compact = _COMPACT_STRIP_RE.sub("", lower)
        has_cjk = _has_cjk(compact)
        if has_cjk:
            any_cjk = True
        if has_cjk and len(compact) > 400:
            slices = tuple(seg[:240] for seg in _SENTENCE_SPLIT_RE.split(compact) if seg)
        else:
            slices = ()
        prepared.append(PreparedField(name=name, raw=raw, lower=lower, compact=compact, has_cjk=has_cjk, cjk_slices=slices))
        lowers.append(lower)
        compacts.append(compact)
    return PreparedDoc(
        fields=tuple(prepared),
        joined_lower="\n".join(lowers),
        joined_compact="\n".join(compacts),
        any_cjk=any_cjk,
    )


def _score_term_on_field(term: CompiledTerm, f: PreparedField) -> float:
    if term.raw in f.lower:
        return 1.0
    if term.compact and term.compact in f.compact:
        return 0.95
    if term.is_cjk and f.has_cjk:
        if len(f.compact) <= 400:
            if _tight_subsequence(term.compact, f.compact, term.max_span):
                return 0.80
        else:
            for seg in f.cjk_slices:
                if _tight_subsequence(term.compact, seg, term.max_span):
                    return 0.78
    if term.is_ascii_alnum:
        tlen = len(term.compact)
        if tlen >= 2:
            for acr in f.get_acronyms():
                if term.compact == acr or (tlen >= 3 and term.compact in acr):
                    return 0.75
        if tlen >= 4:
            by_len = f.get_words_by_len()
            for candidate_len in (tlen - 1, tlen, tlen + 1):
                for w in by_len.get(candidate_len, ()):
                    if _levenshtein_le1(term.compact, w):
                        return 0.72
    return 0.0


def _score_term_on_doc(term: CompiledTerm, doc: PreparedDoc) -> float:
    if term.raw in doc.joined_lower:
        return 1.0
    if term.compact and term.compact in doc.joined_compact:
        return 0.95
    if term.is_cjk and doc.any_cjk:
        for f in doc.fields:
            if not f.has_cjk:
                continue
            if len(f.compact) <= 400:
                if _tight_subsequence(term.compact, f.compact, term.max_span):
                    return 0.80
            else:
                for seg in f.cjk_slices:
                    if _tight_subsequence(term.compact, seg, term.max_span):
                        return 0.78
    if term.is_ascii_alnum:
        tlen = len(term.compact)
        if tlen >= 2:
            for acr in doc.get_acronyms():
                if term.compact == acr or (tlen >= 3 and term.compact in acr):
                    return 0.75
        if tlen >= 4:
            by_len = doc.get_words_by_len()
            for candidate_len in (tlen - 1, tlen, tlen + 1):
                for w in by_len.get(candidate_len, ()):
                    if _levenshtein_le1(term.compact, w):
                        return 0.72
    return 0.0


def match_compiled_doc(compiled: CompiledQuery, doc: PreparedDoc) -> float:
    """Fast fuzzy match score in [0.0, 1.0] using pre-compiled query and pre-normalized doc."""
    if not compiled.branches:
        return 1.0
    if not doc.fields:
        return 0.0
    best = 0.0
    for branch in compiled.branches:
        total = 0.0
        matched = True
        for term in branch:
            sc = _score_term_on_doc(term, doc)
            if sc <= 0.0:
                matched = False
                break
            total += sc
        if matched:
            best = max(best, total / len(branch))
    return best


def match_compiled_with_evidence(compiled: CompiledQuery, doc: PreparedDoc) -> list[dict[str, Any]]:
    """Return one complete AND branch with strongest field evidence per term (exact _task_match semantics)."""
    if not compiled.branches or not doc.fields:
        return []
    for branch in compiled.branches:
        # Platform-prefixed task IDs require literal substring match (no typo drift).
        literal_ok = True
        for term in branch:
            if term.is_literal_id and term.raw not in doc.joined_lower:
                literal_ok = False
                break
        if not literal_ok:
            continue

        # Fast whole-doc check before computing per-field breakdown.
        branch_ok = True
        for term in branch:
            if _score_term_on_doc(term, doc) <= 0.0:
                branch_ok = False
                break
        if not branch_ok:
            continue

        evidence: list[dict[str, Any]] = []
        for term in branch:
            best_score = -1.0
            best_field: PreparedField = doc.fields[0]
            for f in doc.fields:
                sc = _score_term_on_field(term, f)
                if sc > best_score:
                    best_score = sc
                    best_field = f
                    if sc >= 1.0:
                        break
            hit: dict[str, Any] = {"term": term.raw, "field": best_field.name, "score": max(0.0, best_score)}
            if best_field.name == "model":
                hit["model"] = best_field.raw
            evidence.append(hit)
        return evidence
    return []


def match_query(query: str, fields: Iterable[str | None]) -> float:
    """Return fuzzy relevance score in [0.0, 1.0] (0.0 means no match)."""
    compiled = compile_query(query)
    if not compiled.branches:
        return 1.0
    doc = prepare_doc(("f", val) for val in fields)
    return match_compiled_doc(compiled, doc)
