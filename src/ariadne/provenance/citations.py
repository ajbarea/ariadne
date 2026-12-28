"""Citation extraction and coverage validation.

The analytic note cites retrieved facts, from any store, as ``[cite:gN]``. A note PASSES validation
only when all of these hold:

- **Something was written** — a note with no text has no uncited claim, so the
  checks below would all pass it.
- **Precision (no dangling)** — every ``[cite:gN]`` resolves to a ledger entry
  (no fabricated sources).
- **Recall (coverage)** — every asserted claim carries a citation; a note may
  not assert a fact it did not retrieve.
- **Precision (entailment, Stage 2, optional)** — the cited ledger evidence
  actually *supports* the claim, checked by an injected ``EntailmentVerifier``.
  Skipped when no verifier is supplied, so the default path stays hermetic.

Recall and entailment are the two numbers ALCE (Gao et al., EMNLP 2023,
arXiv:2305.14627) calls citation *recall* and *precision*.
``# research(2026-06): ALCE citation precision/recall + HHEM entailment.``

Citable sections require a citation per claim; the note template marks **Gaps &
caveats** as "citations optional" and **Provenance** echoes raw ledger queries,
so both are exempt.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import pysbd

from ariadne.provenance.tradecraft import (
    is_analytic_caveat as _is_analytic_caveat,
    is_analytic_judgment as _is_analytic_judgment,
    is_estimative as _is_estimative,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from ariadne.provenance.ledger import ProvenanceLedger

_CITE_RE = re.compile(r"\[cite:(g\d+)\]")
_HEADER_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
_BULLET_RE = re.compile(r"^[\s>*+\-]+")
_NUMBERED_RE = re.compile(r"^\d+\.\s+")
_HAS_LETTER_RE = re.compile(r"[A-Za-z]")

# research(2026-06): pysbd rule-based SBD is abbreviation-aware (i.e./e.g./U.S.)
# and dependency-free, so it won't split a cited sentence on an internal "." the
# way a naive `(?<=[.!?])\s+` regex did (ADR-0022; arXiv:2010.09657).
_SEGMENTER = pysbd.Segmenter(language="en", clean=False)

# Sections whose claims do not require a citation. Matched case-insensitively as
# a substring of the section header text.
_EXEMPT_SECTION_KEYWORDS = ("gaps", "provenance")


class EntailmentVerifier(Protocol):
    """Checks whether ``evidence`` supports ``claim``. Implemented by HHEM et al."""

    def entails(self, claim: str, evidence: str) -> bool: ...


@dataclass(frozen=True)
class CitationReport:
    """Result of validating a note's citations against a ledger."""

    ok: bool
    cited: list[str]
    dangling: list[str]  # cited in the note but absent from the ledger (failure)
    unused: list[str]  # in the ledger but never cited (informational)
    uncited: list[str] = field(default_factory=list)  # asserted claims with no citation (failure)
    unsupported: list[str] = field(
        default_factory=list
    )  # claims the cited evidence does not entail
    empty: bool = False  # the note has no text outside its headings (failure)
    incomplete: bool = False  # the agent run stopped before it finished the note (failure)
    unchecked: bool = False  # the citation check has not run yet (failure)

    @property
    def problems(self) -> list[str]:
        """What failed, one short phrase each; empty when the note passed."""
        found: list[str] = []
        if self.unchecked:
            found.append("the citations were not checked")
        if self.empty:
            found.append("the note is empty")
        if self.incomplete:
            found.append("the agent run stopped before the note was finished")
        if self.uncited:
            found.append(f"{len(self.uncited)} uncited claim(s)")
        if self.dangling:
            found.append(f"citations to nothing in the ledger: {', '.join(self.dangling)}")
        if self.unsupported:
            found.append(f"{len(self.unsupported)} unsupported claim(s)")
        return found

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> CitationReport:
        """The report a run recorded in ``citations.json``; a key it lacks reads as none found."""
        return cls(
            ok=payload.get("ok", False),
            cited=payload.get("cited", []),
            dangling=payload.get("dangling", []),
            unused=payload.get("unused", []),
            uncited=payload.get("uncited", []),
            unsupported=payload.get("unsupported", []),
            empty=payload.get("empty", False),
            incomplete=payload.get("incomplete", False),
            unchecked=payload.get("unchecked", False),
        )


@dataclass(frozen=True)
class CoverageStats:
    """Claim-level structural citation coverage of a note (ADR-0023).

    ``covered`` citable claims carry — or are covered by — an in-segment
    ``[cite:gN]``; ``total`` is the recall gate's full citable-claim universe
    (``covered`` + uncited), so ``fraction`` is ``1.0`` exactly when
    ``find_uncited_claims`` is empty. ``fraction`` is ``None`` when a note has no
    citable claim (undefined, not zero). This is the measurement the P-Cite repair
    loop moves; precision (entailment) is a separate axis. ``# research(2026-06):
    Coverage = proportion of attribution present, P-Cite > G-Cite (arXiv:2509.21557).``
    """

    covered: int
    total: int
    fraction: float | None


def is_empty_note(note: str) -> bool:
    """Has the note no text at all outside headings, code-fence markers and citations?"""
    return not any(
        any(c.isalnum() for c in _CITE_RE.sub("", line))
        for kind, line in _iter_lines(note, ())
        if kind not in ("header", "fence")
    )


def extract_citations(note: str) -> list[str]:
    """Return unique ``gN`` ids in first-seen order."""
    seen: dict[str, None] = {}
    for match in _CITE_RE.finditer(note):
        seen.setdefault(match.group(1), None)
    return list(seen)


# research(2026-12): a fence is three or more backticks, and the info string after it "may not
# contain any backtick characters", else inline code would open a block; the closing fence is at
# least as long and has no info string (CommonMark 0.31.2, 4.5,
# https://spec.commonmark.org/0.31.2/#fenced-code-blocks)
_FENCE_RE = re.compile(r"(`{3,})([^`]*)")


def _iter_lines(note: str, exempt_keywords: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    """Yield ``(kind, line)`` for each line that is not blank.

    ``kind`` is ``fence`` (a code-fence marker), ``code``, ``header``, ``exempt`` (a line in an
    exempt section), ``table`` or ``prose``. Only prose can carry claims.

    A fence follows CommonMark, except that it may be indented by any amount, because in a list the
    indent counts from the item's text, and that a tilde fence is read as prose, so its claims are
    still checked.
    """
    in_exempt = False
    opened = ""  # the backticks that opened the code block we are in
    for raw in note.splitlines():
        stripped = raw.strip()
        fence = _FENCE_RE.fullmatch(stripped)
        if fence and not opened:
            opened = fence[1]
            yield "fence", raw
        elif fence and len(fence[1]) >= len(opened) and not fence[2]:
            opened = ""
            yield "fence", raw
        elif not stripped:
            continue
        elif opened:
            yield "code", raw
        elif header := _HEADER_RE.match(raw):
            in_exempt = any(k in header.group(1).lower() for k in exempt_keywords)
            yield "header", raw
        elif in_exempt:
            yield "exempt", raw
        elif stripped.startswith("|"):  # markdown table row/separator — not a prose claim
            yield "table", raw
        else:
            yield "prose", raw


def _segment(raw: str) -> tuple[list[str], int]:
    """Split a prose line into ``(sentences, last_cited_index)``, its list marker stripped.

    ``last_cited_index`` is the index of the last sentence carrying a ``[cite:gN]`` (-1 if none)
    — a trailing citation covers everything up to it, since notes cite a multi-sentence bullet
    once at the end.
    """
    line = _NUMBERED_RE.sub("", _BULLET_RE.sub("", raw)).strip()
    sentences = [s.strip() for s in _SEGMENTER.segment(line) if s.strip()]
    last_cited = max((i for i, s in enumerate(sentences) if _CITE_RE.search(s)), default=-1)
    return sentences, last_cited


def _iter_claim_segments(
    note: str, exempt_keywords: tuple[str, ...]
) -> Iterator[tuple[list[str], int]]:
    """Yield ``_segment``'s ``(sentences, last_cited_index)`` for each line that may carry claims."""
    for kind, raw in _iter_lines(note, exempt_keywords):
        if kind == "prose":
            yield _segment(raw)


def _judge(
    sentences: list[str],
    last_cited: int,
    is_judgment: Callable[[str], bool] = _is_analytic_judgment,
    is_caveat: Callable[[str], bool] = _is_analytic_caveat,
) -> Iterator[tuple[str, bool | None]]:
    """Yield each sentence with ``covered``; ``None`` marks one that is not a citable claim."""
    for i, s in enumerate(sentences):
        if not _HAS_LETTER_RE.search(s) or s.rstrip().endswith(":") or is_caveat(s):
            yield s, None
        else:
            yield s, (i <= last_cited or (last_cited >= 0 and is_judgment(s)))


def _iter_citable_claims(
    note: str,
    exempt_keywords: tuple[str, ...],
    is_judgment: Callable[[str], bool],
    is_caveat: Callable[[str], bool],
) -> Iterator[tuple[str, bool]]:
    """Yield ``(sentence, covered)`` for each *citable* claim sentence in the note.

    A citable claim asserts something that needs a citation, so non-claims are
    excluded: headers / blanks / fenced code / exempt sections (upstream in
    ``_iter_claim_segments``), plus table rows, colon lead-ins, and ICD-206
    evidential-limit caveats. ``covered`` is True when the sentence carries or is
    covered by an in-segment ``[cite:gN]`` — including a trailing analytic judgment
    grounded by a cite earlier in its segment (ICD-206) — else False (uncited).

    The single source of truth for both the recall gate (``find_uncited_claims``)
    and the coverage metric (``citation_coverage``), so the two cannot diverge.
    """
    for sentences, last_cited in _iter_claim_segments(note, exempt_keywords):
        for s, covered in _judge(sentences, last_cited, is_judgment, is_caveat):
            if covered is not None:
                yield s, covered


def find_uncited_claims(
    note: str,
    *,
    exempt_keywords: tuple[str, ...] = _EXEMPT_SECTION_KEYWORDS,
    is_judgment: Callable[[str], bool] = _is_analytic_judgment,
    is_caveat: Callable[[str], bool] = _is_analytic_caveat,
) -> list[str]:
    """Return the asserted claim sentences that carry no ``[cite:gN]`` (recall).

    Only prose sentences *after* a segment's last citation (or in a segment with no
    citation at all) count as uncited; a trailing citation covers the sentences
    before it. Analytic judgments trailing a segment that ALREADY carries a citation
    are exempt (ICD-206 — they rest on evidence cited in the same segment); facts,
    and any claim in an uncited segment, are flagged regardless.
    """
    claims = _iter_citable_claims(note, exempt_keywords, is_judgment, is_caveat)
    return [s for s, covered in claims if not covered]


def citation_coverage(
    note: str,
    *,
    exempt_keywords: tuple[str, ...] = _EXEMPT_SECTION_KEYWORDS,
    is_judgment: Callable[[str], bool] = _is_analytic_judgment,
    is_caveat: Callable[[str], bool] = _is_analytic_caveat,
) -> CoverageStats:
    """Structural citation coverage: covered citable claims / total citable claims.

    The claim universe is exactly the one ``find_uncited_claims`` walks (both derive
    from ``_iter_citable_claims``), so coverage is ``1.0`` iff that gate is clean.
    ``fraction`` is ``None`` when the note has no citable claim (undefined, not 0).
    The measurement the P-Cite repair loop moves; precision is a separate axis. ADR-0023.
    """
    covered = total = 0
    for _s, is_covered in _iter_citable_claims(note, exempt_keywords, is_judgment, is_caveat):
        total += 1
        covered += int(is_covered)
    return CoverageStats(covered, total, covered / total if total else None)


def find_unsupported_claims(
    note: str,
    ledger: ProvenanceLedger,
    verifier: EntailmentVerifier,
    *,
    exempt_keywords: tuple[str, ...] = _EXEMPT_SECTION_KEYWORDS,
    is_estimative: Callable[[str], bool] = _is_estimative,
) -> list[str]:
    """Return cited claims whose cited ledger evidence does not entail them (precision).

    Only the *cited* portion of a segment (sentences up to its last citation) is
    checked — trailing uncited sentences are a recall failure, not an entailment
    one. The claim text (cite markers stripped) is checked by ``verifier`` against
    the concatenated excerpts of the ledger entries it cites.

    Estimative claims (analytic judgments with ICD-203 hedging) are exempt: an
    entailment model would reject a calibrated inference the evidence does not
    *literally* state, so they are governed by the tradecraft calibration lint, not
    here. They still must be cited (the recall gate applies).
    """
    excerpts = {e["id"]: e["response_excerpt"] for e in ledger.entries}
    unsupported: list[str] = []
    for sentences, last_cited in _iter_claim_segments(note, exempt_keywords):
        if last_cited < 0:
            continue
        cited_text = " ".join(sentences[: last_cited + 1])
        claim = _CITE_RE.sub("", cited_text).strip()
        if not _HAS_LETTER_RE.search(claim) or is_estimative(claim):
            continue
        cites = _CITE_RE.findall(cited_text)
        evidence = "\n".join(excerpts[c] for c in cites if c in excerpts)
        if not verifier.entails(claim, evidence):
            unsupported.append(claim)
    return unsupported


def _plain(text: str) -> str:
    """``text`` without its citations, spacing and emphasis, the parts a revision may move."""
    return re.sub(r"[\s*]+", "", _CITE_RE.sub("", text))


# What starts a line of each kind but prose in ``_plain_text``: a Unicode noncharacter, which text
# does not hold, so a sentence that starts with a backtick, a "#" or a "|" is still a sentence.
_LINE_MARKS = {
    kind: chr(0xFDD0 + i) for i, kind in enumerate(("fence", "code", "header", "exempt", "table"))
}
_SENT_MARK = chr(0xFDD0 + len(_LINE_MARKS))


def _plain_text(note: str, *, cut: bool = False) -> list[str]:
    """The note's plain text in one piece, or with ``cut``, in pieces split at each uncited claim.

    Each line starts with a newline and the mark of its kind, so text that moves into a heading, a
    table or a code block no longer matches. A line that ends in an unflagged piece also ends with a
    newline, so a blank after it cannot alter the end of that line. Every unflagged sentence is
    wrapped in ``_SENT_MARK`` so a blank next to it on the same line cannot merge into it.
    """
    pieces = [""]
    for kind, raw in _iter_lines(note, _EXEMPT_SECTION_KEYWORDS):
        if kind != "prose":
            line = _BULLET_RE.sub("", raw) if kind == "exempt" else raw
            pieces[-1] += "\n" + _LINE_MARKS[kind]
            pieces[-1] += (raw.strip() if kind == "code" else _plain(line)) + "\n"
        else:
            kept = [
                (text, blank)
                for s, covered in _judge(*_segment(raw))
                for text, blank in [(_plain(s), cut and covered is False)]
                if text or blank
            ]
            if any(not blank for _, blank in kept):
                pieces[-1] += "\n"
            for text, blank in kept:
                if blank:
                    pieces.append("")
                else:
                    pieces[-1] += _SENT_MARK + text + _SENT_MARK
            if kept and not kept[-1][1]:
                pieces[-1] += "\n"
    return pieces


def _claims(note: str) -> tuple[Counter[str], Counter[str]]:
    """The note's citable claims as plain text, counted: ``(covered, uncited)``."""
    found: tuple[Counter[str], Counter[str]] = (Counter(), Counter())
    for s, covered in _iter_citable_claims(
        note, _EXEMPT_SECTION_KEYWORDS, _is_analytic_judgment, _is_analytic_caveat
    ):
        if plain := _plain(s):
            found[0 if covered else 1][plain] += 1
    return found


def is_revision_of(draft: str, revised: str) -> bool:
    """Is ``revised`` still ``draft``, changed only where a citation repair may change it?

    A repair may add or change citations, and may reword or delete an uncited claim. So the draft
    is a form whose uncited claims are its only blanks: everything else must be there, in order,
    and a claim that was cited must still be. A blank takes prose only. A draft that made claims
    must still make one.

    This compares structure, not meaning, so the caller keeps the draft (``run_workup``).
    """
    covered, uncited = _claims(draft)
    now_covered, now_uncited = _claims(revised)
    if (covered or uncited) and not (now_covered or now_uncited):
        return False
    if any(now_uncited[claim] > uncited[claim] for claim in covered):
        return False
    [text] = _plain_text(revised)
    first, *rest = _plain_text(draft, cut=True)
    if not rest:
        return text == first
    if not text.startswith(first):
        return False
    *middle, last = rest
    at = len(first)
    blanks: list[str] = []
    for piece in middle:
        found = text.find(piece, at)
        if found < 0:
            return False
        blanks.append(text[at:found])
        at = found + len(piece)
    end = len(text) - len(last)
    if end < at or not text.endswith(last):
        return False
    blanks.append(text[at:end])
    return not any(mark in blank for blank in blanks for mark in _LINE_MARKS.values())


def validate_citations(
    note: str, ledger: ProvenanceLedger, verifier: EntailmentVerifier | None = None
) -> CitationReport:
    """Validate a note: it says something, precision (no dangling), recall (no uncited),
    and — when a ``verifier`` is supplied — entailment (no unsupported)."""
    cited = extract_citations(note)
    ledger_ids = [e["id"] for e in ledger.entries]
    dangling = [c for c in cited if not ledger.has(c)]
    unused = [i for i in ledger_ids if i not in cited]
    uncited = find_uncited_claims(note)
    unsupported = find_unsupported_claims(note, ledger, verifier) if verifier is not None else []
    empty = is_empty_note(note)
    return CitationReport(
        ok=not empty and not dangling and not uncited and not unsupported,
        cited=cited,
        dangling=dangling,
        unused=unused,
        uncited=uncited,
        unsupported=unsupported,
        empty=empty,
    )
