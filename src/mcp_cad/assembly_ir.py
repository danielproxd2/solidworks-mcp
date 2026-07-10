"""Assembly-plan helpers for data-driven assembly builds.

The analog of `drawing_ir.py` for assemblies: captures the SKELETON →
PARTS LIST → MATE PLAN reading (see ASSEMBLY_DESIGN.md) in a structured,
auditable form BEFORE any SolidWorks mutation happens. Deliberately local
and dependency-free — no solidworks import; validation raises ValueError.

There is no perception leg here (post-pivot, assemblies come from verbal
intent + library parts), so the plan is authored directly by the planner
via `record_assembly_plan` — no spec→compile two-step.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mcp_cad.verification import has_unresolved_placeholder


# Mate tools a plan's MateStep may name. The structured model already fixes
# insert/verify/save, so only mate steps are tool-dispatched. An explicit
# ALLOW-list (constrained surface): anything else is rejected at record time.
MATE_STEP_TOOLS = frozenset({
    "add_coincident_mate",
    "add_concentric_mate",
    "add_distance_mate",
    "add_angle_mate",
    "add_mate_by_face_position",
    "stack_components",
    "place_and_mate",
})

# Mates with two solver solutions (the bistable-branch hazard). Naming them
# bare — outside place_and_mate's pose-then-mate recipe — earns a warning.
_BISTABLE_MATE_TOOLS = frozenset({"add_distance_mate", "add_angle_mate"})

# Mates addressed by raw SW entity-name strings (locale/modeling-order
# sensitive). Allowed, but warned: prefer position/composite mates.
_ENTITY_NAME_MATE_TOOLS = frozenset({
    "add_coincident_mate", "add_concentric_mate",
    "add_distance_mate", "add_angle_mate",
})

# Placeholders the executor substitutes with LIVE instance names at run time
# (instance numbering like "Pieza1-3" is unknowable at record time).
THIS_PLACEHOLDER = "<this>"
SKELETON_PLACEHOLDER = "<skeleton>"

_GO_LADDER = ("unrated", "go", "go_with_caution", "partial_or_handback")


def _params_contain(value: Any, needle: str) -> bool:
    if isinstance(value, str):
        return needle in value
    if isinstance(value, dict):
        return any(_params_contain(v, needle) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_params_contain(v, needle) for v in value)
    return False


def substitute_placeholders(value: Any, this_name: str, skeleton_name: str) -> Any:
    """Replace `<this>` / `<skeleton>` inside any string param (including
    inside entity-name strings like 'Cara<1>@<this>@assy') with the live
    instance names captured from insert_component at execution time."""
    if isinstance(value, str):
        return (value
                .replace(THIS_PLACEHOLDER, this_name)
                .replace(SKELETON_PLACEHOLDER, skeleton_name))
    if isinstance(value, dict):
        return {k: substitute_placeholders(v, this_name, skeleton_name)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [substitute_placeholders(v, this_name, skeleton_name) for v in value]
    return value


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _coerce_xyz(value: Any, field_name: str) -> list[float]:
    if value is None:
        return [0.0, 0.0, 0.0]
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{field_name} must be [x, y, z] in mm")
    try:
        return [float(v) for v in value]
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must hold three numbers; got {value!r}")


def _coerce_confidence(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10:
        raise ValueError(f"{field_name} must be an integer 0-10 or None")
    return value


@dataclass
class MateStep:
    """One mate operation on a just-inserted component."""

    tool: str
    params: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    @classmethod
    def from_payload(cls, payload: Any, where: str) -> "MateStep":
        if not isinstance(payload, dict):
            raise ValueError(f"{where}: each mate must be a dict; got {payload!r}")
        tool = _require_text(payload.get("tool"), f"{where}.tool")
        if tool not in MATE_STEP_TOOLS:
            raise ValueError(
                f"{where}.tool {tool!r} is not an allowed mate tool; "
                f"use one of: {sorted(MATE_STEP_TOOLS)}"
            )
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError(f"{where}.params must be a dict; got {params!r}")
        note = payload.get("note") or ""
        if not isinstance(note, str):
            raise ValueError(f"{where}.note must be a string")
        return cls(tool=tool, params=dict(params), note=note)

    def to_dict(self) -> dict:
        return {"tool": self.tool, "params": self.params, "note": self.note}


@dataclass
class ComponentPlanEntry:
    """One component to insert + the mates that constrain it."""

    file_path: str
    insert_xyz_mm: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    config_name: str = ""
    mates: list[MateStep] = field(default_factory=list)
    confidence: int | None = None
    note: str = ""

    @classmethod
    def from_payload(cls, payload: Any, where: str, *, is_skeleton: bool = False) -> "ComponentPlanEntry":
        if not isinstance(payload, dict):
            raise ValueError(f"{where} must be a dict; got {payload!r}")
        file_path = payload.get("file_path")
        if file_path is None:
            file_path = ""
        if not isinstance(file_path, str):
            raise ValueError(f"{where}.file_path must be a string")
        file_path = file_path.strip()
        raw_mates = payload.get("mates") or []
        if not isinstance(raw_mates, list):
            raise ValueError(f"{where}.mates must be a list")
        mates = [
            MateStep.from_payload(m, f"{where}.mates[{i}]")
            for i, m in enumerate(raw_mates)
        ]
        if is_skeleton and mates:
            raise ValueError(
                f"{where}: the skeleton is the FIXED base (auto-fixed first "
                "insert) and must carry NO mates; use insert_xyz_mm for placement"
            )
        config_name = payload.get("config_name") or ""
        if not isinstance(config_name, str):
            raise ValueError(f"{where}.config_name must be a string")
        note = payload.get("note") or ""
        if not isinstance(note, str):
            raise ValueError(f"{where}.note must be a string")
        return cls(
            file_path=file_path,
            insert_xyz_mm=_coerce_xyz(payload.get("insert_xyz_mm"), f"{where}.insert_xyz_mm"),
            config_name=config_name,
            mates=mates,
            confidence=_coerce_confidence(payload.get("confidence"), f"{where}.confidence"),
            note=note,
        )

    def label(self) -> str:
        return self.file_path or "<sin ruta>"

    def to_dict(self) -> dict:
        return {
            "file_path": self.file_path,
            "insert_xyz_mm": self.insert_xyz_mm,
            "config_name": self.config_name,
            "mates": [m.to_dict() for m in self.mates],
            "confidence": self.confidence,
            "note": self.note,
        }


@dataclass
class AssemblyPlan:
    """A reviewable, data-driven assembly build: skeleton + ordered
    component blocks, each block = insert + its mates (never
    insert-all-then-mate — the pairing is structural)."""

    assembly_plan_id: str
    intent: str
    skeleton: ComponentPlanEntry
    components: list[ComponentPlanEntry]
    save_path: str = ""
    use_active_assembly: bool = True
    assumptions: list[str] = field(default_factory=list)
    confidence: int | None = None
    warnings: list[str] = field(default_factory=list)
    go_recommendation: str = "unrated"
    unmated_components: list[str] = field(default_factory=list)

    @classmethod
    def from_payload(
        cls,
        assembly_plan_id: str,
        intent: Any,
        skeleton: Any,
        components: Any,
        save_path: Any = "",
        use_active_assembly: bool = True,
        assumptions: Any = None,
        confidence: Any = None,
    ) -> "AssemblyPlan":
        intent = _require_text(intent, "intent")
        skeleton_entry = ComponentPlanEntry.from_payload(
            skeleton, "skeleton", is_skeleton=True
        )
        if not isinstance(components, list):
            raise ValueError("components must be a list of component entries")
        entries = [
            ComponentPlanEntry.from_payload(c, f"components[{i}]")
            for i, c in enumerate(components)
        ]
        if save_path is None:
            save_path = ""
        if not isinstance(save_path, str):
            raise ValueError("save_path must be a string")
        if assumptions is None:
            assumptions = []
        if not isinstance(assumptions, list) or not all(
            isinstance(a, str) for a in assumptions
        ):
            raise ValueError("assumptions must be a list of strings or None")
        plan = cls(
            assembly_plan_id=assembly_plan_id,
            intent=intent,
            skeleton=skeleton_entry,
            components=entries,
            save_path=save_path.strip(),
            use_active_assembly=bool(use_active_assembly),
            assumptions=list(assumptions),
            confidence=_coerce_confidence(confidence, "confidence"),
        )
        plan._derive_gates()
        return plan

    def _derive_gates(self) -> None:
        """Compute warnings, the unmated gate, and go_recommendation —
        mirrors compile_feature_plan's record-time gates for parts."""
        warnings: list[str] = []
        unmated: list[str] = []

        # Run-blocking gates ------------------------------------------------
        for where, entry in [("skeleton", self.skeleton)] + [
            (f"components[{i}]", e) for i, e in enumerate(self.components)
        ]:
            if not entry.file_path:
                warnings.append(
                    f"{where}: file_path vacío — bloquea run_assembly_plan. "
                    "[en: empty file_path blocks the run.]"
                )
            if has_unresolved_placeholder(entry.file_path) or any(
                has_unresolved_placeholder(m.params) for m in entry.mates
            ):
                warnings.append(
                    f"{where}: contiene '<required>' — bloquea run_assembly_plan "
                    "siempre (nunca se inventa un valor). [en: unresolved "
                    "<required> sentinel always blocks the run.]"
                )
        for i, entry in enumerate(self.components):
            if not entry.mates:
                unmated.append(entry.label())
                warnings.append(
                    f"components[{i}] ({entry.label()}): SIN mates — un componente "
                    "flotante es ensamble incompleto (mate-or-incomplete). "
                    "[en: no mates — floating component, incomplete assembly.]"
                )

        # Advisory warnings -------------------------------------------------
        for i, entry in enumerate(self.components):
            for j, m in enumerate(entry.mates):
                where = f"components[{i}].mates[{j}]"
                if m.tool in _ENTITY_NAME_MATE_TOOLS:
                    warnings.append(
                        f"{where}: {m.tool} usa nombres de entidad crudos — "
                        "sensibles a locale/orden de modelado; cópialos verbatim "
                        "de get_active_assembly_info, o prefiere "
                        "add_mate_by_face_position / stack_components."
                    )
                if m.tool in _BISTABLE_MATE_TOOLS:
                    warnings.append(
                        f"{where}: {m.tool} es biestable (dos soluciones) — "
                        "envuélvelo en place_and_mate (pose exacta primero) para "
                        "capturar la rama correcta."
                    )
                if not _params_contain(m.params, THIS_PLACEHOLDER):
                    warnings.append(
                        f"{where}: ningún parámetro referencia '<this>' — el mate "
                        "no parece restringir al componente recién insertado. "
                        "[en: mate does not reference the inserted component.]"
                    )

        # go_recommendation — deterministic confidence→recommendation ladder.
        entry_confs = [e.confidence for e in self.components if e.confidence is not None]
        if self.confidence is None:
            go = "unrated"
        else:
            low_entry = min(entry_confs) if entry_confs else self.confidence
            if self.confidence >= 8 and low_entry >= 6:
                go = "go"
            elif self.confidence < 6 or low_entry < 4:
                go = "partial_or_handback"
            else:
                go = "go_with_caution"

        self.warnings = warnings
        self.unmated_components = unmated
        self.go_recommendation = go

    def has_required_sentinels(self) -> bool:
        return any(
            has_unresolved_placeholder(e.file_path)
            or any(has_unresolved_placeholder(m.params) for m in e.mates)
            for e in [self.skeleton] + self.components
        ) or not self.skeleton.file_path or any(
            not e.file_path for e in self.components
        )

    def to_dict(self) -> dict:
        return {
            "assembly_plan_id": self.assembly_plan_id,
            "intent": self.intent,
            "skeleton": self.skeleton.to_dict(),
            "components": [e.to_dict() for e in self.components],
            "save_path": self.save_path,
            "use_active_assembly": self.use_active_assembly,
            "assumptions": self.assumptions,
            "confidence": self.confidence,
            "warnings": self.warnings,
            "go_recommendation": self.go_recommendation,
            "unmated_components": self.unmated_components,
        }
