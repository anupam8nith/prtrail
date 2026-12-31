"""Pin a finding's quoted code to exact lines, deterministically.

The model quotes code; this module finds that quote in the file at the head
commit. Matching ignores whitespace differences; when no exact match exists a
difflib fallback accepts close matches (ratio >= 0.86). When several places
match, the one nearest the hint (the step's range) wins. A quote that cannot be
found leaves the finding unanchored, and unanchored findings are demoted.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Optional

FUZZY_MIN = 0.86


@dataclass
class AnchorResult:
    line: Optional[int]
    end_line: Optional[int]
    method: str            # exact | normalized | substring | fuzzy | none
    score: float = 0.0

    @property
    def anchored(self) -> bool:
        return self.line is not None


def _norm(s: str) -> str:
    s = s.strip()
    s = re.sub(r"\s+#.*$", "", s) if "#" in s and not s.startswith("#") else s
    return re.sub(r"\s+", "", s)


def _quote_lines(quote: str) -> list[str]:
    lines = [l for l in quote.replace("\r", "").split("\n")]
    # drop "  58 | " style prefixes the model may copy from numbered context
    cleaned = []
    for l in lines:
        m = re.match(r"^\s*\d+\s*\|\s?(.*)$", l)
        cleaned.append(m.group(1) if m else l)
    cleaned = [l for l in cleaned if l.strip() and l.strip() not in ("...", "…")]
    return cleaned


def _closest(cands: list[int], hint: Optional[tuple[int, int]]) -> int:
    if not hint:
        return cands[0]
    a, b = hint

    def dist(x: int) -> int:
        return 0 if a <= x <= b else min(abs(x - a), abs(x - b))
    return min(cands, key=dist)


def anchor_quote(file_text: Optional[str], quote: str, hint: Optional[tuple[int, int]] = None) -> AnchorResult:
    if not file_text or not quote or not quote.strip():
        return AnchorResult(None, None, "none")
    flines = file_text.splitlines()
    qlines = _quote_lines(quote)
    if not qlines:
        return AnchorResult(None, None, "none")
    nf = [_norm(l) for l in flines]
    nq = [_norm(l) for l in qlines]
    nq = [l for l in nq if l]
    if not nq:
        return AnchorResult(None, None, "none")
    k = len(nq)

    # 1. contiguous match of normalized lines (blank file lines skipped inside the window)
    nonblank = [i for i, l in enumerate(nf) if l]
    seq = [nf[i] for i in nonblank]
    starts = []
    for j in range(0, len(seq) - k + 1):
        if seq[j:j + k] == nq:
            starts.append(j)
    if starts:
        pick = _closest([nonblank[j] + 1 for j in starts], hint)
        j = [nonblank[s] + 1 for s in starts].index(pick)
        end = nonblank[starts[j] + k - 1] + 1
        return AnchorResult(pick, end, "normalized", 1.0)

    # 2. single-line quote as a substring of one line
    if k == 1 and len(nq[0]) >= 6:
        hits = [i + 1 for i, l in enumerate(nf) if nq[0] in l]
        if hits:
            pick = _closest(hits, hint)
            return AnchorResult(pick, pick, "substring", 0.95)

    # 3. multi-line quote whose first and last lines both match in order
    if k >= 2:
        firsts = [i for i, l in enumerate(nf) if l == nq[0] or (len(nq[0]) >= 8 and nq[0] in l)]
        best = None
        for f in firsts:
            for e in range(f + 1, min(len(nf), f + k * 3 + 5)):
                if nf[e] == nq[-1] or (len(nq[-1]) >= 8 and nq[-1] in nf[e]):
                    window = [l for l in nf[f:e + 1] if l]
                    r = difflib.SequenceMatcher(None, "\n".join(window), "\n".join(nq)).ratio()
                    if r >= FUZZY_MIN and (best is None or r > best[2]):
                        best = (f + 1, e + 1, r)
                    break
        if best:
            return AnchorResult(best[0], best[1], "fuzzy", best[2])

    # 4. fuzzy sliding window over non-blank lines
    target = "\n".join(nq)
    best = None
    if len(seq) <= 20000:
        for j in range(0, max(1, len(seq) - k + 1)):
            window = "\n".join(seq[j:j + k])
            if abs(len(window) - len(target)) > max(20, len(target) // 2):
                continue
            r = difflib.SequenceMatcher(None, window, target).ratio()
            if r >= FUZZY_MIN:
                line = nonblank[j] + 1
                if best is None or r > best[2] + 1e-9 or (abs(r - best[2]) < 1e-9 and hint and
                                                           _closest([line, best[0]], hint) == line):
                    best = (line, nonblank[min(j + k - 1, len(nonblank) - 1)] + 1, r)
    if best:
        return AnchorResult(best[0], best[1], "fuzzy", best[2])
    return AnchorResult(None, None, "none")
