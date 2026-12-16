/** Zero-dependency Chinese/English fuzzy search helper matching backend/fuzzy_search.py semantics. */

const OR_SPLIT_RE = /[|｜,，、;；]+/;
const COMPACT_STRIP_RE = /[\s\-_./\\()（）\[\]【】:：·•+]+/g;
const ASCII_WORD_RE = /[a-z0-9]+/g;
const CAMEL_SPLIT_RE = /[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z]|\b)/g;
const CJK_RE = /[\u3400-\u9fff]/;

function levenshteinLe1(a: string, b: string): boolean {
  const la = a.length;
  const lb = b.length;
  if (Math.abs(la - lb) > 1) return false;
  if (a === b) return true;
  if (la === lb) {
    const diffs: number[] = [];
    for (let i = 0; i < la; i++) {
      if (a[i] !== b[i]) {
        diffs.push(i);
        if (diffs.length > 2) return false;
      }
    }
    if (diffs.length === 1) return true;
    if (diffs.length === 2) {
      const [i, j] = diffs;
      return j === i + 1 && a[i] === b[j] && a[j] === b[i];
    }
    return false;
  }
  const [shorter, longer] = la < lb ? [a, b] : [b, a];
  let i = 0;
  let j = 0;
  let skipped = false;
  while (i < shorter.length && j < longer.length) {
    if (shorter[i] === longer[j]) {
      i++;
      j++;
    } else if (!skipped) {
      skipped = true;
      j++;
    } else {
      return false;
    }
  }
  return true;
}

function tightSubsequence(needle: string, haystack: string, maxSpan: number): boolean {
  if (!needle || needle.length > haystack.length) return false;
  const first = needle[0];
  let start = 0;
  while (true) {
    const pos = haystack.indexOf(first, start);
    if (pos < 0) return false;
    let cur = pos;
    let ok = true;
    for (let k = 1; k < needle.length; k++) {
      const nxt = haystack.indexOf(needle[k], cur + 1);
      if (nxt < 0 || nxt - pos + 1 > maxSpan) {
        ok = false;
        break;
      }
      cur = nxt;
    }
    if (ok && cur - pos + 1 <= maxSpan) return true;
    start = pos + 1;
  }
}

function extractAcronyms(rawField: string): string[] {
  const out = new Set<string>();
  for (const chunk of rawField.split(/[/\\|,，;；\n]+/)) {
    const parts = chunk.match(CAMEL_SPLIT_RE) || [];
    if (parts.length >= 2) {
      const acr = parts.map((p) => p[0].toLowerCase()).join('');
      if (acr.length >= 2) out.add(acr);
    }
    const words = chunk.toLowerCase().match(ASCII_WORD_RE) || [];
    if (words.length >= 2) {
      const acr2 = words.map((w) => w[0]).join('');
      if (acr2.length >= 2) out.add(acr2);
    }
  }
  return Array.from(out);
}

export function fuzzyMatchScore(query: string, fields: Array<string | null | undefined>): number {
  const branches = String(query || '')
    .split(OR_SPLIT_RE)
    .map((b) =>
      b
        .trim()
        .split(/\s+/)
        .map((t) => t.trim().toLowerCase())
        .filter(Boolean)
    )
    .filter((b) => b.length > 0);
  if (branches.length === 0) return 1.0;

  const rawFields = fields.map((f) => String(f || '').trim()).filter(Boolean);
  if (rawFields.length === 0) return 0.0;

  const lowerFields = rawFields.map((f) => f.toLowerCase());
  const compactFields = lowerFields.map((f) => f.replace(COMPACT_STRIP_RE, ''));
  let wordsCache: string[] | null = null;
  let acronymsCache: string[] | null = null;

  const tokenScore = (tok: string): number => {
    for (const f of lowerFields) {
      if (f.includes(tok)) return 1.0;
    }
    const tokCompact = tok.replace(COMPACT_STRIP_RE, '');
    if (tokCompact) {
      for (const cf of compactFields) {
        if (cf.includes(tokCompact)) return 0.95;
      }
    }
    if (CJK_RE.test(tokCompact) && tokCompact.length >= 2) {
      const maxSpan = Math.max(tokCompact.length * 8, 36);
      for (const cf of compactFields) {
        if (tightSubsequence(tokCompact, cf, maxSpan)) return 0.8;
      }
    }
    if (/^[a-z0-9]+$/.test(tokCompact)) {
      if (tokCompact.length >= 2) {
        if (acronymsCache === null) {
          acronymsCache = rawFields.flatMap((rf) => extractAcronyms(rf));
        }
        if (acronymsCache.some((acr) => acr.includes(tokCompact))) return 0.75;
      }
      if (tokCompact.length >= 4) {
        if (wordsCache === null) {
          wordsCache = Array.from(new Set(lowerFields.flatMap((lf) => lf.match(ASCII_WORD_RE) || [])));
        }
        if (wordsCache.some((w) => w.length >= 4 && levenshteinLe1(tokCompact, w))) return 0.72;
      }
    }
    return 0.0;
  };

  let best = 0.0;
  for (const branch of branches) {
    let sum = 0.0;
    let ok = true;
    for (const tok of branch) {
      const sc = tokenScore(tok);
      if (sc <= 0) {
        ok = false;
        break;
      }
      sum += sc;
    }
    if (ok) {
      best = Math.max(best, sum / branch.length);
    }
  }
  return best;
}
