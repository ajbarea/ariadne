from __future__ import annotations

import json

import pytest

from ariadne.provenance.citations import validate_citations
from ariadne.provenance.governance import audit_read_only
from ariadne.provenance.ledger import ProvenanceLedger
from ariadne.provenance.tradecraft import lint_estimative_language
from ariadne.report.note import write_outputs


def test_write_outputs_creates_all_three_files(tmp_path) -> None:
    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    note = "Finding [cite:g1]."
    report = validate_citations(note, led)

    write_outputs(tmp_path, entity="Alpha", note=note, ledger=led, report=report)

    assert (tmp_path / "note.md").read_text() == note
    assert (tmp_path / "provenance.jsonl").read_text().strip()
    citations = json.loads((tmp_path / "citations.json").read_text())
    assert citations["ok"] is True
    assert citations["cited"] == ["g1"]
    assert citations["entity"] == "Alpha"
    assert not (tmp_path / "tradecraft.json").exists()  # not written unless provided
    assert not (tmp_path / "governance.json").exists()  # not written unless provided


def test_write_outputs_writes_governance_when_provided(tmp_path) -> None:
    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "MATCH (n) RETURN n"}, "r")
    note = "Finding [cite:g1]."
    report = validate_citations(note, led)
    governance = audit_read_only(led.entries)

    write_outputs(
        tmp_path, entity="Alpha", note=note, ledger=led, report=report, governance=governance
    )

    gov = json.loads((tmp_path / "governance.json").read_text())
    assert gov["ok"] is True
    assert gov["write_attempts"] == []


def test_write_outputs_writes_tradecraft_when_provided(tmp_path) -> None:
    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    note = "Halberd is likely the cell lead [cite:g1]."
    report = validate_citations(note, led)
    tradecraft = lint_estimative_language(note)

    write_outputs(
        tmp_path, entity="Alpha", note=note, ledger=led, report=report, tradecraft=tradecraft
    )

    tc = json.loads((tmp_path / "tradecraft.json").read_text())
    assert ["likely", "55-80%"] in tc["standard_terms"]


def test_governance_json_records_profile(tmp_path) -> None:
    from ariadne.profiles import Envelope, Profile

    ledger = ProvenanceLedger()
    gov = audit_read_only(ledger.entries)
    report = validate_citations("", ledger)
    prof = Profile(
        name="fast-local",
        model="fast-local",
        egress="none",
        envelope=Envelope(max_turns=12, max_thinking_tokens=0),
    )
    write_outputs(
        tmp_path, entity="X", note="", ledger=ledger, report=report, governance=gov, profile=prof
    )
    payload = json.loads((tmp_path / "governance.json").read_text())
    assert payload["profile"]["name"] == "fast-local"
    assert payload["profile"]["egress"] == "none"
    assert payload["profile"]["max_turns"] == 12
    assert payload["profile"]["max_thinking_tokens"] == 0


def test_write_outputs_folds_a_governance_verdict(tmp_path) -> None:
    # When all four signals are present, governance.json carries the folded,
    # weakest-link assurance verdict (status + ok + per-axis model-card sections).
    from ariadne.profiles import Envelope, Profile
    from ariadne.provenance.citations import citation_coverage

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "MATCH (n) RETURN n"}, "r")
    note = "Halberd is likely the cell lead [cite:g1]. Low confidence overall."
    report = validate_citations(note, led)
    governance = audit_read_only(led.entries)
    tradecraft = lint_estimative_language(note)
    prof = Profile(name="default", model="m", egress="enclave", envelope=Envelope(max_turns=None))

    write_outputs(
        tmp_path,
        entity="Halberd",
        note=note,
        ledger=led,
        report=report,
        tradecraft=tradecraft,
        governance=governance,
        profile=prof,
        coverage_after=citation_coverage(note),
    )

    verdict = json.loads((tmp_path / "governance.json").read_text())["verdict"]
    assert verdict["status"] in ("pass", "advisory", "fail")
    assert verdict["ok"] is True  # read-only + citations both clean here
    keys = {a["key"] for a in verdict["axes"]}
    assert {"read_only", "citations", "tradecraft", "egress"} == keys
    egress_axis = next(a for a in verdict["axes"] if a["key"] == "egress")
    assert egress_axis["status"] == "enclave"


def test_write_outputs_persists_repair_coverage_gain(tmp_path) -> None:
    # The repair loop's measured gain lands in citations.json (ADR-0023): raw G-Cite
    # baseline -> post-repair coverage, the Δ, and the covered/total counts + passes.
    from ariadne.provenance.citations import citation_coverage

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    note = "Finding [cite:g1]. A second grounded point [cite:g1]."
    report = validate_citations(note, led)
    before = citation_coverage("Finding [cite:g1]. A second point with no cite.")
    after = citation_coverage(note)

    write_outputs(
        tmp_path,
        entity="Alpha",
        note=note,
        ledger=led,
        report=report,
        coverage_before=before,
        coverage_after=after,
        repair_passes=1,
    )

    cov = json.loads((tmp_path / "citations.json").read_text())["coverage"]
    assert cov["before"] == before.fraction == 0.5
    assert cov["after"] == after.fraction == 1.0
    assert cov["gain"] == 0.5
    assert (cov["covered"], cov["total"]) == (after.covered, after.total)
    assert cov["passes"] == 1


def test_write_outputs_coverage_gain_is_null_without_repair(tmp_path) -> None:
    # --no-repair persists a single coverage with gain=null (repair did not run),
    # distinct from gain=0.0 (repair ran, found nothing to fix).
    from ariadne.provenance.citations import citation_coverage

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    note = "Finding [cite:g1]."
    report = validate_citations(note, led)

    write_outputs(
        tmp_path,
        entity="Alpha",
        note=note,
        ledger=led,
        report=report,
        coverage_after=citation_coverage(note),
    )

    cov = json.loads((tmp_path / "citations.json").read_text())["coverage"]
    assert cov["after"] == 1.0
    assert cov["before"] is None
    assert cov["gain"] is None
    assert cov["passes"] is None


def test_write_outputs_keeps_existing_note_when_disk_is_full(tmp_path, monkeypatch) -> None:
    import errno
    from pathlib import Path

    import pytest

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    draft = "Existing draft [cite:g1]."
    note_path = tmp_path / "note.md"
    note_path.write_text(draft, encoding="utf-8")
    report = validate_citations("New note [cite:g1].", led)

    real_open = Path.open

    class _FullDisk:
        def __init__(self, inner):
            self._inner = inner

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    def failing_open(self, mode="r", *args, **kwargs):
        fh = real_open(self, mode, *args, **kwargs)
        if "note.md" in self.name and any(m in mode for m in ("w", "x")):
            return _FullDisk(fh)
        return fh

    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(OSError, match="No space left on device"):
        write_outputs(
            tmp_path, entity="Alpha", note="New note [cite:g1].", ledger=led, report=report
        )

    assert note_path.read_text(encoding="utf-8") == draft
    # The folder already says "unchecked", and no half-written file is left behind.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["citations.json", "note.md"]


def test_write_outputs_keeps_existing_provenance_when_disk_is_full(tmp_path, monkeypatch) -> None:
    import errno
    from pathlib import Path

    import pytest

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    existing = '{"id": "g0"}\n'
    prov_path = tmp_path / "provenance.jsonl"
    prov_path.write_text(existing, encoding="utf-8")
    report = validate_citations("Finding [cite:g1].", led)

    real_open = Path.open

    class _FullDisk:
        def __init__(self, inner):
            self._inner = inner

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    def failing_open(self, mode="r", *args, **kwargs):
        fh = real_open(self, mode, *args, **kwargs)
        if "provenance.jsonl" in self.name and any(m in mode for m in ("w", "x")):
            return _FullDisk(fh)
        return fh

    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(OSError, match="No space left on device"):
        write_outputs(
            tmp_path, entity="Alpha", note="Finding [cite:g1].", ledger=led, report=report
        )

    assert prov_path.read_text(encoding="utf-8") == existing
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize("held", ["nothing", "a checked run"])
def test_a_save_stopped_at_any_file_never_looks_checked(tmp_path, monkeypatch, held) -> None:
    from ariadne.cli import _run_governance
    from ariadne.report import note as note_module
    from ariadne.runs import IncompleteRun, require_finished

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    real_write = note_module._write_atomic

    def save(folder, text) -> None:
        write_outputs(
            folder,
            entity="Alpha",
            note=text,
            ledger=led,
            report=validate_citations(text, led),
            tradecraft=lint_estimative_language(text),
            governance=audit_read_only(led.entries),
        )

    names: list[str] = []
    monkeypatch.setattr(
        note_module,
        "_write_atomic",
        lambda path, text: (names.append(path.name), real_write(path, text)),
    )
    save(tmp_path / "count", "First [cite:g1].")
    assert names[0] == names[-1] == "citations.json" and len(names) == 6

    for stop_at in range(1, len(names)):
        folder = tmp_path / str(stop_at)
        monkeypatch.setattr(note_module, "_write_atomic", real_write)
        if held == "a checked run":
            save(folder, "First [cite:g1].")
            require_finished(folder)
        done: list[str] = []

        def stopping(path, text, done=done, stop_at=stop_at) -> None:
            if len(done) == stop_at:
                raise KeyboardInterrupt
            done.append(path.name)
            real_write(path, text)

        monkeypatch.setattr(note_module, "_write_atomic", stopping)
        with pytest.raises(KeyboardInterrupt):
            save(folder, "Second [cite:g1].")
        with pytest.raises(IncompleteRun):
            require_finished(folder)
        assert _run_governance(str(folder)) != 0, f"stopped after {done}"


def test_write_outputs_stopped_during_draft_save_leaves_run_refused(tmp_path, monkeypatch) -> None:
    import errno
    from pathlib import Path

    import pytest

    from ariadne.cli import _run_governance
    from ariadne.provenance.citations import CitationReport
    from ariadne.runs import IncompleteRun, require_finished

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    unchecked = CitationReport(ok=False, cited=[], dangling=[], unused=[], unchecked=True)

    real_open = Path.open

    def failing_open(self, mode="r", *args, **kwargs):
        if "provenance.jsonl" in self.name and any(m in mode for m in ("w", "x")):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(OSError, match="No space left on device"):
        write_outputs(
            tmp_path, entity="Alpha", note="Draft [cite:g1].", ledger=led, report=unchecked
        )

    assert (tmp_path / "citations.json").is_file()
    with pytest.raises(IncompleteRun):
        require_finished(tmp_path)
    assert _run_governance(str(tmp_path)) != 0


def test_write_outputs_stopped_during_final_write_keeps_unchecked_citations(
    tmp_path, monkeypatch
) -> None:
    import errno
    from pathlib import Path

    import pytest

    from ariadne.cli import _run_governance
    from ariadne.provenance.citations import CitationReport
    from ariadne.runs import IncompleteRun, require_finished

    led = ProvenanceLedger()
    led.record("mcp__neo4j__read_neo4j_cypher", {"query": "Q"}, "r")
    unchecked = CitationReport(ok=False, cited=[], dangling=[], unused=[], unchecked=True)
    write_outputs(tmp_path, entity="Alpha", note="Draft [cite:g1].", ledger=led, report=unchecked)

    real_open = Path.open

    def failing_open(self, mode="r", *args, **kwargs):
        if "tradecraft.json" in self.name and any(m in mode for m in ("w", "x")):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    report = validate_citations("Final [cite:g1].", led)
    with pytest.raises(OSError, match="No space left on device"):
        write_outputs(
            tmp_path,
            entity="Alpha",
            note="Final [cite:g1].",
            ledger=led,
            report=report,
            tradecraft=lint_estimative_language("Final [cite:g1]."),
        )

    with pytest.raises(IncompleteRun):
        require_finished(tmp_path)
    assert _run_governance(str(tmp_path)) == 1
