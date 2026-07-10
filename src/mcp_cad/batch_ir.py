"""Batch-job helpers for the cross-file AUTOMATION lane (the third
record→review→run plan type, after FeaturePlan and AssemblyPlan).

The analog of `assembly_ir.py` / `drawing_ir.py` for batch automation: captures
a FILESET + ONE deterministic operation in a structured, auditable form BEFORE
any SolidWorks mutation. Deliberately local and dependency-free — no solidworks
import; validation raises ValueError.

The planner authors the job via `record_batch_job`, which also runs a DRY-RUN
preview (per-file old→new diff); that preview IS the human-in-the-loop approval
adapted to scale (CLAUDE.md constraint #3 — you cannot approve 70k files one by
one, so you approve verb + scope + the diff). `run_batch_job` consumes the
recorded plan and executes it file-by-file with a complete manifest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mcp_cad.verification import has_unresolved_placeholder


# Deterministic verbs a BatchJob may run over a fileset. Explicit ALLOW-list
# (constrained surface, CLAUDE.md #2): the AI chooses verb + args + scope, never
# code, never a raw COM method. Kept SEPARATE from the part/assembly allow-lists
# on purpose — the batch lane's rollback/safety story differs (no feature-tree
# rollback across saved files; the manifest + dry-run preview are the safety net).
BATCH_OP_VERBS = frozenset({
    "set_custom_property",   # Tier 1 — pure metadata
    "export_document",       # Tier 2 — writes a SEPARATE file
    "force_rebuild",         # Tier 4 — health
    "check_interference",    # Tier 4 — health (read-only, assembly)
    "get_bom",               # Tier 5 — reporting (read-only → CSV sidecar)
})

# Verbs that WRITE the source document in place. They drive save-before-close in
# the engine and the "irreversible-without-save" advisory here. Export writes a
# separate file; rebuild/interference/BOM only read — so none of those is here.
# Single source of truth: the server-side handlers import this to set their
# `mutates_source` flag, so the IR and the engine never drift.
SOURCE_MUTATING_VERBS = frozenset({"set_custom_property"})

_GO_LADDER = ("unrated", "go", "go_with_caution", "partial_or_handback")


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _coerce_confidence(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10:
        raise ValueError(f"{field_name} must be an integer 0-10 or None")
    return value


def _coerce_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{field_name} must be a list of strings or None")
    return [v.strip() for v in value]


def _is_network_path(path: Any) -> bool:
    """A UNC (\\\\server\\share) or POSIX-style network root (//host/share)."""
    return isinstance(path, str) and (path.startswith("\\\\") or path.startswith("//"))


@dataclass
class BatchOp:
    """One deterministic operation (verb + args) to run over the fileset."""

    verb: str
    params: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    @classmethod
    def from_payload(cls, payload: Any, where: str = "operation") -> "BatchOp":
        if not isinstance(payload, dict):
            raise ValueError(f"{where} must be a dict; got {payload!r}")
        verb = _require_text(payload.get("verb"), f"{where}.verb")
        if verb not in BATCH_OP_VERBS:
            raise ValueError(
                f"{where}.verb {verb!r} is not an allowed batch verb; "
                f"use one of: {sorted(BATCH_OP_VERBS)}"
            )
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError(f"{where}.params must be a dict; got {params!r}")
        note = payload.get("note") or ""
        if not isinstance(note, str):
            raise ValueError(f"{where}.note must be a string")
        return cls(verb=verb, params=dict(params), note=note)

    def to_dict(self) -> dict:
        return {"verb": self.verb, "params": self.params, "note": self.note}


@dataclass
class FilesetSpec:
    """The set of documents a batch op runs over: a folder (+glob/recurse) or an
    explicit path list. Resolving it is path-metadata only — no geometry is read
    or transmitted at scope time (constraint #1)."""

    root: str = ""
    glob: str = ""
    recurse: bool = False
    paths: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    confidence: int | None = None
    note: str = ""

    @classmethod
    def from_payload(cls, payload: Any, where: str = "fileset") -> "FilesetSpec":
        if not isinstance(payload, dict):
            raise ValueError(f"{where} must be a dict; got {payload!r}")
        root = payload.get("root") or ""
        if not isinstance(root, str):
            raise ValueError(f"{where}.root must be a string")
        glob = payload.get("glob") or ""
        if not isinstance(glob, str):
            raise ValueError(f"{where}.glob must be a string")
        note = payload.get("note") or ""
        if not isinstance(note, str):
            raise ValueError(f"{where}.note must be a string")
        return cls(
            root=root.strip(),
            glob=glob.strip(),
            recurse=bool(payload.get("recurse", False)),
            paths=_coerce_str_list(payload.get("paths"), f"{where}.paths"),
            exclude=_coerce_str_list(payload.get("exclude"), f"{where}.exclude"),
            confidence=_coerce_confidence(payload.get("confidence"), f"{where}.confidence"),
            note=note,
        )

    def is_empty(self) -> bool:
        return not self.root and not self.paths

    def label(self) -> str:
        if self.root:
            return self.root
        if self.paths:
            return f"{len(self.paths)} rutas"
        return "<sin fileset>"

    def to_dict(self) -> dict:
        return {
            "root": self.root,
            "glob": self.glob,
            "recurse": self.recurse,
            "paths": self.paths,
            "exclude": self.exclude,
            "confidence": self.confidence,
            "note": self.note,
        }


@dataclass
class BatchJobPlan:
    """A reviewable, data-driven batch job: ONE deterministic op over a fileset.

    record_batch_job builds it (+ a dry-run preview); run_batch_job executes it
    file-by-file with a complete manifest — every skip reported (silent
    truncation is the cardinal sin). One op per job keeps the preview diff
    legible; multi-op batching is a later concern."""

    batch_job_id: str
    intent: str
    fileset: FilesetSpec
    op: BatchOp
    continue_on_error: bool = True
    save_after: bool = True
    out_dir: str = ""
    assumptions: list[str] = field(default_factory=list)
    confidence: int | None = None
    warnings: list[str] = field(default_factory=list)
    go_recommendation: str = "unrated"
    risky: list[str] = field(default_factory=list)

    @classmethod
    def from_payload(
        cls,
        batch_job_id: str,
        intent: Any,
        fileset: Any,
        operation: Any,
        continue_on_error: bool = True,
        save_after: bool = True,
        out_dir: Any = "",
        assumptions: Any = None,
        confidence: Any = None,
    ) -> "BatchJobPlan":
        intent = _require_text(intent, "intent")
        fileset_spec = FilesetSpec.from_payload(fileset, "fileset")
        op = BatchOp.from_payload(operation, "operation")
        if out_dir is None:
            out_dir = ""
        if not isinstance(out_dir, str):
            raise ValueError("out_dir must be a string")
        plan = cls(
            batch_job_id=batch_job_id,
            intent=intent,
            fileset=fileset_spec,
            op=op,
            continue_on_error=bool(continue_on_error),
            save_after=bool(save_after),
            out_dir=out_dir.strip(),
            assumptions=_coerce_str_list(assumptions, "assumptions"),
            confidence=_coerce_confidence(confidence, "confidence"),
        )
        plan._derive_gates()
        return plan

    def _derive_gates(self) -> None:
        """Compute warnings, the advisory `risky` list, and go_recommendation.
        Mirrors AssemblyPlan._derive_gates: blocking gates → run-blockers caught
        by has_required_sentinels(); advisory gates → overridable; then the
        shared confidence→recommendation ladder."""
        blocking: list[str] = []
        risky: list[str] = []

        # Run-blocking gates (also reported by has_required_sentinels) ---------
        if self.fileset.is_empty():
            blocking.append(
                "fileset vacío (sin root ni paths) — bloquea run_batch_job. "
                "[en: empty fileset blocks the run.]"
            )
        if (has_unresolved_placeholder(self.fileset.root)
                or has_unresolved_placeholder(self.fileset.paths)
                or has_unresolved_placeholder(self.op.params)):
            blocking.append(
                "contiene '<required>' sin resolver — bloquea run_batch_job "
                "siempre (nunca se inventa un valor). [en: unresolved <required> "
                "sentinel always blocks the run.]"
            )

        # Advisory warnings (overridable via override_warnings) ----------------
        if self.op.verb in SOURCE_MUTATING_VERBS and not self.save_after:
            risky.append(
                f"{self.op.verb} modifica el documento pero save_after=False — "
                "el cambio se descarta al cerrar. [en: source-mutating verb with "
                "save_after=False discards the change on close.]"
            )
        if _is_network_path(self.fileset.root):
            risky.append(
                "ruta de red/UNC en el ORIGEN — archivos PDM/protegidos pueden "
                "estar bloqueados o de solo lectura; revisa antes de aplicar. "
                "[en: UNC/network SOURCE root — PDM/checked-out files may be "
                "read-only.]"
            )
        # Output destination residency (constraint #1): exporting / BOM / manifest
        # to a network share writes geometry-DERIVED data off-host. The dest can
        # come from plan.out_dir OR op.params['out_dir'] — check both.
        out_targets = [self.out_dir, self.op.params.get("out_dir")]
        if any(_is_network_path(t) for t in out_targets):
            risky.append(
                "destino de SALIDA en red/UNC — exportar/BOM/manifiesto ahí SACA "
                "datos derivados de geometría del host (roza la restricción #1); "
                "confirma que el destino es local. [en: UNC/network OUTPUT dir — "
                "export/BOM/manifest would write geometry-derived data off-host "
                "(brushes constraint #1); confirm the destination is on-host.]"
            )

        # go_recommendation — deterministic confidence→recommendation ladder.
        fs_conf = self.fileset.confidence
        if self.confidence is None:
            go = "unrated"
        else:
            low_entry = fs_conf if fs_conf is not None else self.confidence
            if self.confidence >= 8 and low_entry >= 6:
                go = "go"
            elif self.confidence < 6 or low_entry < 4:
                go = "partial_or_handback"
            else:
                go = "go_with_caution"

        self.warnings = blocking + risky
        self.risky = risky
        self.go_recommendation = go

    def has_required_sentinels(self) -> bool:
        """Never-overridable blockers: an empty fileset or an unresolved
        '<required>' anywhere in scope or params. run_batch_job RAISES on these
        (never invents a value), distinct from the overridable advisory list."""
        return (
            self.fileset.is_empty()
            or has_unresolved_placeholder(self.fileset.root)
            or has_unresolved_placeholder(self.fileset.paths)
            or has_unresolved_placeholder(self.op.params)
        )

    def to_dict(self) -> dict:
        return {
            "batch_job_id": self.batch_job_id,
            "intent": self.intent,
            "fileset": self.fileset.to_dict(),
            "op": self.op.to_dict(),
            "continue_on_error": self.continue_on_error,
            "save_after": self.save_after,
            "out_dir": self.out_dir,
            "assumptions": self.assumptions,
            "confidence": self.confidence,
            "warnings": self.warnings,
            "go_recommendation": self.go_recommendation,
            "risky": self.risky,
        }
