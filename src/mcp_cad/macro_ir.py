"""Macro-job helpers for the optional AI-authored VBA lane.

Unlike the batch lane's fixed verb allow-list, a macro job carries arbitrary VBA
source executed via SOLIDWORKS `RunMacro2`. This is inherently dangerous and is
disabled by default at the server execution layer.

The implementation provides review and traceability controls:
  - record→review of the generated source BEFORE run (record_macro_job is
    advisory — it returns the source + entry point; run_macro_job is the
    explicit second call that executes);
  - an on-host audit log of the source that actually ran;
  - the macro is materialized to a temporary `.swb` and deleted after the run.

These controls and the heuristic scanner are not a sandbox and do not prove the
source safe.

Deliberately local and dependency-free — no solidworks import; validation
raises ValueError. Mirrors assembly_ir.py / batch_ir.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# `.swb` (plain-text SWBasic/VBA7) is the ONLY format an AI can author by
# writing a string to a file — `.swp` is a binary project, `.dll` needs a .NET
# compile. The lane generates `.swb` exclusively.
MACRO_LANGUAGES = frozenset({"vba"})

# Where a macro's source came from (audit/provenance, not a gate).
MACRO_SOURCE_KINDS = frozenset({"authored", "template", "recorded"})

_GO_LADDER = ("unrated", "go", "go_with_caution", "partial_or_handback")

# Selected network-egress signals: VBA that can send data off-host (HTTP, binary
# stream, download, UNC / network path). A match is a hard block, like the
# '<required>' sentinel. High-precision tokens only (a false block can't be
# waived). NB: a mapped network DRIVE (e.g. Z:\) is indistinguishable from a
# local drive by static text, so it is NOT caught here.
_EXFIL_TOKENS = (
    "xmlhttp",            # msxml2.xmlhttp.* / *.serverxmlhttp
    "winhttp",            # WinHttp.WinHttpRequest
    "adodb.stream",       # stream a binary body to a sink
    "urldownloadtofile",  # urlmon download
    "urlmon",
    "http://", "https://", "ftp://",
    "\\\\",               # UNC root (\\server\share) — VBA has no backslash escaping
    "//",                 # POSIX/URL-style network path
)

# Filesystem / shell signals: local but worth a human look (could clobber files
# or chain into egress). ADVISORY only — surfaced in `risky`, cleared by the
# same override_warnings the standing #2 note already requires.
_HAZARD_TOKENS = (
    "shell(", "shell ", "kill ", "filesystemobject", "scripting.filesystemobject",
    "mkdir", "rmdir", "createobject(\"wscript", "environ", "getobject(",
    "open ", " as #", "name ",
)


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


@dataclass
class Provenance:
    """Where a macro's source came from — audit metadata, not a gate."""

    source_kind: str = "authored"
    template_id: str = ""
    generated_by: str = ""
    notes: str = ""

    @classmethod
    def from_payload(cls, payload: Any, where: str = "provenance") -> "Provenance":
        if payload is None:
            return cls()
        if not isinstance(payload, dict):
            raise ValueError(f"{where} must be a dict or None; got {payload!r}")
        kind = payload.get("source_kind") or "authored"
        if kind not in MACRO_SOURCE_KINDS:
            raise ValueError(
                f"{where}.source_kind {kind!r} must be one of "
                f"{sorted(MACRO_SOURCE_KINDS)}"
            )
        for key in ("template_id", "generated_by", "notes"):
            v = payload.get(key)
            if v is not None and not isinstance(v, str):
                raise ValueError(f"{where}.{key} must be a string")
        return cls(
            source_kind=kind,
            template_id=(payload.get("template_id") or "").strip(),
            generated_by=(payload.get("generated_by") or "").strip(),
            notes=payload.get("notes") or "",
        )

    def to_dict(self) -> dict:
        return {
            "source_kind": self.source_kind,
            "template_id": self.template_id,
            "generated_by": self.generated_by,
            "notes": self.notes,
        }


@dataclass
class MacroJobPlan:
    """A reviewable AI-authored macro: VBA source + entry point + provenance.

    record_macro_job builds it (advisory — returns the source for review);
    run_macro_job materializes a temp `.swb` and executes it via RunMacro2.
    Crosses constraint #2 by design; the human review of `generated_source` is
    the approval."""

    macro_job_id: str
    intent: str
    generated_source: str
    language: str = "vba"
    proc_name: str = "main"
    provenance: Provenance = field(default_factory=Provenance)
    assumptions: list[str] = field(default_factory=list)
    confidence: int | None = None
    warnings: list[str] = field(default_factory=list)
    go_recommendation: str = "unrated"
    risky: list[str] = field(default_factory=list)
    exfil_signals: list[str] = field(default_factory=list)

    @classmethod
    def from_payload(
        cls,
        macro_job_id: str,
        intent: Any,
        generated_source: Any,
        language: Any = "vba",
        proc_name: Any = "main",
        provenance: Any = None,
        assumptions: Any = None,
        confidence: Any = None,
    ) -> "MacroJobPlan":
        intent = _require_text(intent, "intent")
        source = _require_text(generated_source, "generated_source")
        language = (language or "vba")
        if language not in MACRO_LANGUAGES:
            raise ValueError(
                f"language {language!r} must be one of {sorted(MACRO_LANGUAGES)} "
                "(.swb plain-text VBA is the only AI-writable format)"
            )
        proc = _require_text(proc_name or "main", "proc_name")
        plan = cls(
            macro_job_id=macro_job_id,
            intent=intent,
            generated_source=source,
            language=language,
            proc_name=proc,
            provenance=Provenance.from_payload(provenance, "provenance"),
            assumptions=_coerce_str_list(assumptions, "assumptions"),
            confidence=_coerce_confidence(confidence, "confidence"),
        )
        plan._derive_gates()
        return plan

    def _derive_gates(self) -> None:
        """Hard blocks (never overridable): unresolved '<required>', and any
        selected network-egress signal. Advisory
        (`risky`): a standing constraint-#2 note plus any filesystem/shell
        hazard token. Then the shared confidence ladder."""
        blocking: list[str] = []
        risky: list[str] = []
        low = self.generated_source.lower()

        # Substring check (NOT has_unresolved_placeholder's whole-string equality):
        # in a macro BODY the '<required>' sentinel is embedded in the code, not
        # the entire value as it is for a param.
        if "<required>" in self.generated_source:
            blocking.append(
                "Unresolved <required> in the source always blocks the run."
            )

        # Geometry-EXFIL → HARD block (constraint #1, NOT overridable, unlike #2).
        exfil = sorted({t for t in _EXFIL_TOKENS if t in low})
        if exfil:
            blocking.append(
                f"Source has selected network-egress indicators ({exfil}); "
                "rewrite it without network, HTTP, or UNC access. This scanner "
                "is heuristic and does not establish safety."
            )

        # Standing advisory: the whole lane runs arbitrary VBA (crosses #2).
        risky.append(
            "AI-authored VBA can call arbitrary SOLIDWORKS and operating-system "
            "APIs (#2); review the complete .swb source before running."
        )
        hazard = sorted({t.strip() for t in _HAZARD_TOKENS if t in low})
        if hazard:
            risky.append(
                f"Source may access the filesystem or shell (indicators: {hazard}); "
                "review carefully."
            )

        if self.confidence is None:
            go = "unrated"
        elif self.confidence >= 8:
            go = "go"
        elif self.confidence < 6:
            go = "partial_or_handback"
        else:
            go = "go_with_caution"

        self.warnings = blocking + risky
        self.risky = risky
        self.exfil_signals = exfil
        self.go_recommendation = go

    def has_required_sentinels(self) -> bool:
        """Never-overridable blocker: an unresolved '<required>' anywhere in the
        source (substring — the sentinel is embedded in the code body)."""
        return "<required>" in self.generated_source

    def has_exfil_signals(self) -> bool:
        """Never-overridable blocker: network-EGRESS signals in the source.
        A match cannot be overridden. This remains a heuristic, not a sandbox."""
        return bool(self.exfil_signals)

    def source_preview(self, max_chars: int = 1200) -> str:
        """The source, truncated for the record response (the full source is in
        to_dict() / the audit log)."""
        src = self.generated_source
        if len(src) <= max_chars:
            return src
        return src[:max_chars] + f"\n… (+{len(src) - max_chars} chars)"

    def to_dict(self) -> dict:
        return {
            "macro_job_id": self.macro_job_id,
            "intent": self.intent,
            "generated_source": self.generated_source,
            "language": self.language,
            "proc_name": self.proc_name,
            "provenance": self.provenance.to_dict(),
            "assumptions": self.assumptions,
            "confidence": self.confidence,
            "warnings": self.warnings,
            "go_recommendation": self.go_recommendation,
            "risky": self.risky,
            "exfil_signals": self.exfil_signals,
        }
