r"""In-process SolidWorks add-in backend — named-pipe IPC client.

`PipeAddinSolidWorksClient` is the third `SolidWorksClient` implementation,
alongside `MockSolidWorksClient` and `WinComSolidWorksClient`. It forwards the
constrained Protocol surface to the C# in-process add-in (see `addin/`) over a
LOCAL named pipe (``\\.\pipe\solidworks_harness_bridge``). The add-in holds the live
`ISldWorks` pointer and executes each operation in-process on SolidWorks' main
thread — no cross-process COM marshalling, and none of the pywin32 late-binding
DISPID workarounds the out-of-process driver needs.

Migration design (additive, never destructive):
  A method is routed over the pipe ONLY when it appears in BOTH
    * `_RESULT_ADAPTERS` — the Python side knows how to rehydrate its result, AND
    * the add-in's advertised ``capabilities`` handshake — the C# side implements it.
  Everything else transparently falls back to the out-of-process
  `WinComSolidWorksClient`, so the system runs correctly at every stage of the
  port. As each method is ported in C# (added to `SolidWorksOps.Implemented`) and
  given a Python adapter here, routing for it "turns on" automatically.

Selected at process start with ``SOLIDWORKS_HARNESS_USE_ADDIN=1`` (see `server.py`).

Units: the Protocol is mm / degrees and so is the pipe payload — the C# add-in
owns the mm<->m / deg<->rad conversion (mirroring `_M_PER_MM` in `solidworks.py`).
This client passes values through unchanged.
"""

from __future__ import annotations

import inspect
import itertools
import json
import threading
import time

from solidworks_harness.solidworks import (
    SolidWorksClient,
    AssemblyInfo,
    Component,
    Feature,
    GlobalVariable,
    Mate,
    PartInfo,
    SolidWorksConnectionError,
    SolidWorksError,
    WinComSolidWorksClient,
)

PIPE_NAME = "solidworks_harness_bridge"
_PIPE_PATH = r"\\.\pipe\solidworks_harness_bridge"
# An add-in built before the rename still listens here.
_LEGACY_PIPE_PATH = r"\\.\pipe\mcp_cad_bridge"


class PipeUnreachableError(SolidWorksConnectionError):
    """The request provably NEVER reached the add-in (write-phase failure after
    reconnect). Distinct from a lost RESPONSE: falling back to COM for this call
    cannot double-apply anything, so routing may transparently degrade."""


# --------------------------------------------------------------------------- #
# Named-pipe transport
# --------------------------------------------------------------------------- #
class _PipeClient:
    """Synchronous, newline-delimited JSON client over a Windows named pipe.

    One outstanding request at a time (the MCP server drives SolidWorks
    synchronously — SW COM is single-threaded regardless), guarded by a lock.
    The pipe handle is kept open across calls and reconnected once on a broken
    pipe (e.g. the add-in/SolidWorks was restarted).
    """

    def __init__(
        self,
        paths: tuple[str, ...] = (_PIPE_PATH, _LEGACY_PIPE_PATH),
        connect_timeout_ms: int = 4000,
    ) -> None:
        self._paths = paths
        self._connect_timeout_ms = connect_timeout_ms
        self._handle = None
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        # Bumped on every successful (re)connect. Lets the client detect that the
        # pipe reconnected (e.g. SolidWorks restarted with an upgraded add-in DLL)
        # and re-handshake capabilities instead of trusting a stale tool set.
        self.generation = 0
        # Perf instrumentation (Phase 0). Method-name + timing + counts ONLY —
        # never args, geometry, or file names (no telemetry of
        # customer work). In-memory, process-local, never persisted/synced.
        self.round_trips = 0
        self.total_wall_ms = 0.0
        self.by_tool: dict[str, dict[str, float]] = {}

    def _record(self, tool: str, wall_ms: float) -> None:
        self.round_trips += 1
        self.total_wall_ms += wall_ms
        slot = self.by_tool.get(tool)
        if slot is None:
            slot = {"count": 0, "ms": 0.0}
            self.by_tool[tool] = slot
        slot["count"] += 1
        slot["ms"] += wall_ms

    def is_open(self) -> bool:
        return self._handle is not None

    def _open(self) -> None:
        import time

        import pywintypes
        import win32file
        import win32pipe

        # Retry briefly: the single-instance pipe server has a small gap while it
        # recreates the listener after a previous client disconnects, and the
        # add-in may still be starting up. winerror 2 = pipe doesn't exist yet
        # (recreation gap / not up); 231 = all instances busy.
        deadline = time.monotonic() + (self._connect_timeout_ms / 1000.0)
        while True:
            for path in self._paths:
                try:
                    handle = self._connect(path, win32file, win32pipe)
                except pywintypes.error as exc:
                    failure = exc
                    if exc.winerror != 2:  # this pipe exists: don't try another
                        break
                    continue
                self._handle = handle
                # Each successful (re)connect advances the generation so the client
                # can detect a reconnect and re-handshake (the add-in DLL may have
                # changed across a SolidWorks restart).
                self.generation += 1
                return
            if failure.winerror in (2, 231) and time.monotonic() < deadline:
                time.sleep(0.05)
                continue
            raise failure

    @staticmethod
    def _connect(path: str, win32file, win32pipe):
        try:
            win32pipe.WaitNamedPipe(path, 1000)
        except Exception:
            # WaitNamedPipe errors when the pipe is already free OR truly
            # absent; let CreateFile give the authoritative result.
            pass
        handle = win32file.CreateFile(
            path,
            win32file.GENERIC_READ | win32file.GENERIC_WRITE,
            0,
            None,
            win32file.OPEN_EXISTING,
            0,
            None,
        )
        win32pipe.SetNamedPipeHandleState(
            handle, win32pipe.PIPE_READMODE_BYTE, None, None
        )
        return handle

    def _close(self) -> None:
        if self._handle is not None:
            try:
                import win32file

                win32file.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None

    def call(self, tool: str, args: dict) -> dict:
        """Send one request, block for the response, return the parsed envelope."""
        import win32file

        payload = (
            json.dumps(
                {"id": str(next(self._ids)), "tool": tool, "args": args or {}},
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")

        _t0 = time.monotonic()
        with self._lock:
            last_exc: Exception | None = None
            for _attempt in (0, 1):  # connect-or-reconnect once — WRITE phase only
                # WRITE phase: a failure here means the request was NOT delivered,
                # so it is safe to reconnect and resend.
                try:
                    if self._handle is None:
                        self._open()
                    win32file.WriteFile(self._handle, payload)
                except Exception as exc:  # noqa: BLE001 — broken pipe / not running
                    last_exc = exc
                    self._close()
                    continue

                # READ phase: the add-in has already received (and may have begun
                # or finished executing) a possibly-mutating op. If the response is
                # lost, do NOT resend — at-most-once semantics protect against
                # silently applying a geometry change twice (human-in-the-loop).
                try:
                    envelope = json.loads(self._read_line().decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    self._close()
                    raise SolidWorksConnectionError(
                        ("The operation reached the add-in but its response was "
                            f"lost; not retried, to avoid applying it twice: {exc}")
                    ) from exc
                self._record(tool, (time.monotonic() - _t0) * 1000.0)
                return envelope

            raise PipeUnreachableError(
                ("Could not reach the SolidWorks add-in over the named pipe "
                    f"(is SolidWorks open with the add-in loaded?): {last_exc}")
            ) from last_exc

    def _read_line(self) -> bytes:
        import win32file

        buf = bytearray()
        while not buf.endswith(b"\n"):
            _hr, chunk = win32file.ReadFile(self._handle, 65536)
            if not chunk:
                raise SolidWorksConnectionError(
                    "The add-in closed the connection."
                )
            buf.extend(chunk)
        return bytes(buf)


# --------------------------------------------------------------------------- #
# Error shape
# --------------------------------------------------------------------------- #
def _normalize_error(error) -> dict:
    """Return an add-in error as {"type", "message"} — the shape every backend
    uses. Compatibility shim: add-in DLLs built before the English-only switch
    send one text per language under two-letter keys; keep the English one."""
    err = dict(error) if isinstance(error, dict) else {}
    texts = {k: err.pop(k) for k in [k for k in err if len(k) == 2]}
    if "message" not in err and texts:
        err["message"] = texts.get("en") or next(iter(texts.values())) or "Error"
    err.setdefault("message", "Error")
    return err


# Compatibility shim, same lifetime as _normalize_error: a pre-switch DLL also
# returns two successful-result strings as "<other language> [en: <English>]" —
# get_mass_properties' `warning` and undo's `note`. Keep the English half. Only
# these top-level keys are covered (the error shape and the mate slot are
# handled separately); rebuilding + redeploying the add-in retires all three.
_LEGACY_BILINGUAL_RESULT_KEYS = ("warning", "note")
_LEGACY_EN_MARKER = "[en: "


def _english_half(text):
    """'<text> [en: <English>]' -> '<English>'; any other value is returned unchanged."""
    if not isinstance(text, str) or _LEGACY_EN_MARKER not in text:
        return text
    tail = text.split(_LEGACY_EN_MARKER, 1)[1].strip()
    if not tail.endswith("]"):
        return text
    en = tail[:-1].strip()
    return (en[:1].upper() + en[1:]) if en else text


# --------------------------------------------------------------------------- #
# Result adapters (JSON -> Protocol return type)
# --------------------------------------------------------------------------- #
def _identity(value):
    """For Protocol methods that already return a plain dict / list."""
    return value


def _as_feature(d: dict) -> Feature:
    return Feature(
        name=d["name"], type=d["type"], dimensions=dict(d.get("dimensions", {})),
        note=d.get("note"),
    )


def _as_part_info(d: dict) -> PartInfo:
    return PartInfo(
        name=d["name"],
        is_modified=d["is_modified"],
        features=[_as_feature(f) for f in d.get("features", [])],
        bodies=list(d.get("bodies", [])),
    )


def _as_global_variable(d: dict) -> GlobalVariable:
    return GlobalVariable(
        name=d["name"],
        value=d["value"],
        units=d["units"],
        equation=d["equation"],
        index=d["index"],
    )


def _as_component(d: dict) -> Component:
    return Component(
        name=d["name"],
        path=d.get("path", ""),
        suppressed=d.get("suppressed", False),
        state=d.get("state", "resolved"),
        origin_mm=d.get("origin_mm"),
        rotation_rows=d.get("rotation_rows"),
        # The C# add-in emits `fixed` from insert_component and
        # get_active_assembly_info but NOT from the suppression responses
        # (ComponentSuppressionDict) — default False covers that path;
        # verify_assembly_report tolerates a fixed-blind backend via its
        # presumed-skeleton fallback (see server.py).
        fixed=d.get("fixed", False),
    )


# A mate slot that references a top-level assembly plane/axis/origin reads
# "(assembly)" (COM driver + current add-in). Compatibility shim: add-in DLLs
# built before the English-only switch send that word in another language, also in
# parentheses, which no component name is.


def _as_mate(d: dict) -> Mate:
    comps = [
        "(assembly)" if str(c).startswith("(") and str(c).endswith(")") else c
        for c in (d.get("components") or ["?", "?"])
    ]
    return Mate(
        name=d["name"],
        type=d["type"],
        components=(comps[0], comps[1]),
        distance_mm=d.get("distance_mm"),
        angle_deg=d.get("angle_deg"),
        suppressed=d.get("suppressed", False),
    )


def _as_mate_list(value) -> list:
    return [_as_mate(m) for m in (value or [])]


def _as_component_list(value) -> list:
    return [_as_component(c) for c in (value or [])]


def _as_assembly_info(d: dict) -> AssemblyInfo:
    return AssemblyInfo(
        name=d["name"],
        is_modified=d["is_modified"],
        active_config=d["active_config"],
        configurations=list(d.get("configurations", [])),
        components=[_as_component(c) for c in d.get("components", [])],
        mates=[_as_mate(m) for m in d.get("mates", [])],
    )


# Presence here = "Python is ready to route this method" (one half of the dual
# gate; the other half is the add-in advertising it). Grow this in lockstep with
# `SolidWorksOps.Implemented` as each wave is ported. Identity for dict/list
# returners; a DTO rehydrator for dataclass returners.
_RESULT_ADAPTERS = {
    # Wave A — read/introspection:
    "get_active_part_info": _as_part_info,
    "get_bounding_box": _identity,
    "get_mass_properties": _identity,
    "list_edges": _identity,
    "list_faces": _identity,
    "describe_feature": _identity,
    "capture_views": _identity,
    # Wave B — document lifecycle (all return plain dicts):
    "new_part": _identity,
    "new_assembly": _identity,
    "open_document": _identity,
    "save_active_document": _identity,
    "save_as": _identity,
    "close_active_document": _identity,
    "undo": _identity,
    "rollback_to_feature": _identity,
    "rollback_to_end": _identity,
    # Wave C — sketch + base feature:
    "create_sketch": _identity,
    "create_rectangle": _identity,
    "create_circle": _identity,
    "extrude_sketch": _as_feature,  # returns a Feature dataclass
    "create_line": _identity,
    "create_arc": _identity,
    "create_slot": _identity,
    "edit_sketch": _identity,
    "set_sketch_exact_mode": _identity,
    "create_reference_axis": _identity,
    "revolve_sketch": _as_feature,  # returns a Feature dataclass
    "revolve_cut": _as_feature,     # returns a Feature dataclass
    # Wave C (4) — sketch constraints:
    "add_sketch_dimension": _identity,  # returns the dim name (str)
    "add_sketch_chamfer": _identity,    # returns a metadata dict
    "add_sketch_fillet": _identity,     # returns a metadata dict
    "add_sketch_relation": _identity,   # returns a metadata dict
    # Wave C (5) — sketch setup:
    "create_reference_plane": _identity,  # returns a dict
    "create_sketch_on_face": _identity,   # returns a dict (origin-setter: see _ORIGIN_SETTERS)
    # Wave C (6) — the cut (origin-consumer: see _ORIGIN_CONSUMERS):
    "extrude_cut": _as_feature,           # returns a Feature dataclass
    # Wave D (1) — edge features (chamfer + fillet):
    "chamfer": _as_feature,               # returns a Feature dataclass
    "fillet": _as_feature,                # returns a Feature dataclass
    # Wave D (2) — sweep features (boss + cut):
    "sweep_sketch": _as_feature,          # returns a Feature dataclass
    "sweep_cut": _as_feature,             # returns a Feature dataclass
    # Wave D (3) — shell (hollow out):
    "shell_part": _as_feature,            # returns a Feature dataclass
    # Wave D (4) — hole wizard (ISO tap / counterbore):
    # Wave E (1) — feature patterns (linear / circular / mirror):
    "linear_pattern": _as_feature,        # returns a Feature dataclass
    "circular_pattern": _as_feature,      # returns a Feature dataclass
    "mirror_feature": _as_feature,        # returns a Feature dataclass
    # Wave E (2) — document metadata (configurations + material):
    "create_configuration": _identity,    # returns the config name (str)
    "activate_configuration": _identity,  # returns the previous config name (str)
    "delete_configuration": _identity,    # returns the deleted config name (str)
    "set_material": _identity,            # returns a metadata dict
    # Wave E (3) — global variables (equation table):
    "add_global_variable": _as_global_variable,  # returns a GlobalVariable dataclass
    "set_global_variable": _as_global_variable,  # returns a GlobalVariable dataclass
    # Wave F (1) — assembly foundation (read + insert):
    "get_active_assembly_info": _as_assembly_info,  # returns an AssemblyInfo dataclass
    "insert_component": _as_component,              # returns a Component dataclass
    # Wave F (2) — mates (AddMate3 by entity name):
    "add_concentric_mate": _as_mate,   # returns a Mate dataclass
    "add_coincident_mate": _as_mate,   # returns a Mate dataclass
    "add_distance_mate": _as_mate,     # returns a Mate dataclass
    "add_angle_mate": _as_mate,        # returns a Mate dataclass
    # Wave F (3) — face-position mating + stacking:
    "add_mate_by_face_position": _as_mate,   # returns a Mate dataclass
    "stack_components": _as_mate_list,       # returns a list[Mate]
    # Wave F (4) — component suppression:
    "set_component_suppression": _as_component,        # returns a Component dataclass
    "set_components_suppression": _as_component_list,   # returns a list[Component]
    # Wave F (5) — mate suppression + dimension edit (completes the 61):
    "set_mate_suppression": _as_mate,    # returns a Mate dataclass
    "modify_dimension": _as_feature,     # returns a Feature dataclass
    # Wave F (6) — component posing (drag-equivalent, branch-safe mating):
    "move_component": _identity,         # returns a pose dict
    # Performance / batching (Phase 1-2) — all return plain dicts:
    "begin_batch": _identity,
    "end_batch": _identity,
    "execute_batch": _identity,
}

# Ops the COM driver must run even when the add-in advertises them, alone or in a
# batch. hole_wizard: the add-in drops one hole at the part origin and ignores
# positions_mm. Port _select_hole_points to C# before routing it again.
# The others are not ported to C# yet.
_COM_ONLY_OPS = {
    "hole_wizard", "create_spline", "loft_sketches", "sheet_metal_base", "sheet_metal_bend",
    "move_faces", "delete_faces", "combine_bodies", "move_body",
}
# Arguments the C# side does not know. It would ignore them and build the wrong
# shape without an error, so a call that uses one goes to the COM driver.
_COM_ONLY_ARGS = {
    "extrude_sketch": {"draft_deg", "start_offset_mm"},
    "extrude_cut": {"draft_deg"},
    "create_reference_plane": {"points_mm"},
    "fillet": {"skip_refused"},
    "chamfer": {"skip_refused"},
}


def _call_needs_com(name: str, kwargs: dict, args: tuple = ()) -> bool:
    if args:  # the server passes some arguments by position
        names = [n for n in inspect.signature(getattr(SolidWorksClient, name)).parameters if n != "self"]
        kwargs = {**dict(zip(names, args)), **kwargs}
    if name in _COM_ONLY_OPS or any(kwargs.get(k) for k in _COM_ONLY_ARGS.get(name, ())):
        return True
    if _args_need_com(name, kwargs):
        return True
    if name == "extrude_sketch":
        return kwargs.get("end_condition") in ("mid_plane", "up_to_next")
    if name in ("open_document", "save_as"):  # neutral files: import and export options live in COM
        return not str(kwargs.get("path", "")).lower().endswith((".sldprt", ".sldasm", ".slddrw"))
    return False


# Selector filter keys the C# resolver refuses. It only runs inside a batch: for a
# single call the server resolves the selector itself.
_COM_ONLY_EDGE_KEYS = {"within_mm", "closed"}
_COM_ONLY_FACE_KEYS = {"within_mm", "direction", "radius_mm", "radius_tol_mm"}


def _selector_needs_com(tool: str, args: dict) -> bool:
    flt = (args.get("selector") or {}).get("filter") if isinstance(args.get("selector"), dict) else None
    keys = _COM_ONLY_FACE_KEYS if tool == "create_sketch_on_face" else _COM_ONLY_EDGE_KEYS
    return isinstance(flt, dict) and not keys.isdisjoint(flt)


def _args_need_com(tool: str, args: dict) -> bool:
    """"$N" references, origin axes by letter, a cut to both sides, minor arcs."""
    if any(isinstance(x, str) and x[:1] == "$"
           for v in args.values() for x in (v if isinstance(v, list) else [v])):
        return True
    return (any(str(args.get(k, "")).lower() in ("x", "y", "z")
                for k in ("axis_name", "direction_reference"))
            or args.get("end_condition") == "through_all_both"
            or args.get("direction") == "minor")


def _batch_needs_com(ops) -> bool:
    return isinstance(ops, (list, tuple)) and any(
        isinstance(op, dict) and (
            _call_needs_com(op.get("tool"), op.get("args") or {})
            or _selector_needs_com(op.get("tool"), op.get("args") or {})
            or _args_need_com(op.get("tool"), op.get("args") or {})
        ) for op in ops
    )


# Sketch-origin single source of truth. The COM driver keeps _sketch_origin on one
# object, but once some sketch setters/readers route to the add-in and others stay
# on COM, that state SPLITS across two backends. The client therefore owns origin
# across both: setters record it; consumers read it (extrude_sketch via the add-in
# — injected into the pipe args; extrude_cut via the COM fallback — synced onto it)
# and then it resets. Without this, a face sketch created via COM then extruded via
# the add-in loses its "into the body" default direction silently.
_ORIGIN_SETTERS = {
    "create_sketch": "plane",
    "edit_sketch": "plane",
    "create_sketch_on_face": "face",
}
_ORIGIN_CONSUMERS = {"extrude_sketch", "extrude_cut", "revolve_sketch", "revolve_cut"}
# The subset of consumers whose extrude DIRECTION depends on the sketch origin
# (a face-anchored sketch flips the default cut/extrude direction). Only these get
# the tracked origin injected into the pipe args. revolve_* take their direction
# from the axis + reverse_direction and ignore origin, so injecting it would be
# inert — keep them out so the injection set stays a declared design fact, not a
# literal a future ported direction-consumer could silently miss.
_ORIGIN_DIRECTION_CONSUMERS = {"extrude_sketch", "extrude_cut"}


# --------------------------------------------------------------------------- #
# The backend
# --------------------------------------------------------------------------- #
class PipeAddinSolidWorksClient:
    """Routes ported Protocol methods to the in-process add-in; falls back to the
    out-of-process COM driver for everything not yet ported.

    Implementation note: this class deliberately does NOT define the Protocol
    methods. Any Protocol call therefore misses normal attribute lookup and lands
    in `__getattr__`, which decides — per method — whether to route over the pipe
    or delegate to the COM fallback. This keeps the routing table in one place
    (`_RESULT_ADAPTERS` ∩ the add-in handshake) instead of 61 hand-written
    overrides.
    """

    def __init__(self) -> None:
        self._pipe = _PipeClient()
        self._fallback = WinComSolidWorksClient()
        self._advertised: set[str] = set()
        self._sw_year: str | None = None
        self._handshake_error: str | None = None
        self._sig_cache: dict[str, inspect.Signature] = {}
        self._origin: str | None = None  # tracked sketch origin (see _ORIGIN_SETTERS)
        self._last_handshake = 0.0  # monotonic; set by _handshake (lazy retry)
        self._handshake_generation = -1  # pipe gen that produced _advertised; -1 = none yet
        self._handshake()

    def _handshake(self) -> None:
        self._last_handshake = time.monotonic()
        try:
            envelope = self._pipe.call("capabilities", {})
        except Exception as exc:  # noqa: BLE001 — add-in not up; COM fallback still works
            self._handshake_error = str(exc)
            return
        if envelope.get("ok"):
            result = envelope.get("result") or {}
            self._advertised = set(result.get("tools", []))
            self._sw_year = result.get("sw")
            self._handshake_error = None  # clear: the add-in is reachable now
            # Pin the capability set to the connection that produced it; a later
            # reconnect (gen advance) re-triggers the handshake in _maybe_rehandshake.
            self._handshake_generation = self._pipe.generation
        else:
            self._handshake_error = self._format_error(envelope.get("error"))

    def _maybe_rehandshake(self) -> None:
        """Re-attempt the capability handshake lazily so routing self-heals.

        Two triggers:
          * The startup handshake missed the add-in (SolidWorks still loading) and
            ``_advertised`` is still empty — retry so the session stops falling back
            to COM once the add-in comes up.
          * The pipe RECONNECTED since the last successful handshake (its generation
            advanced). SolidWorks may have restarted with an UPGRADED add-in DLL that
            advertises new tools; without re-handshaking, those tools would silently
            stay on the COM fallback for the life of this process.

        Throttled to once per 5 s so a genuinely-absent / still-loading add-in does
        not add the pipe connect-timeout to every call."""
        reconnected = bool(self._advertised) and (
            self._pipe.generation != self._handshake_generation
        )
        if self._advertised and not reconnected:
            return  # capability set still matches the live connection
        if time.monotonic() - self._last_handshake < 5.0:
            return  # throttle the absent-add-in / churning-reconnect retry path
        self._handshake()

    # --- routing -----------------------------------------------------------
    def __getattr__(self, name: str):
        # Reached only for attributes not defined on the instance/class — i.e.
        # the Protocol methods. Never recurse for internal/dunder attributes.
        if name.startswith("_"):
            raise AttributeError(name)
        # If the startup handshake missed the add-in (SW was still loading), try
        # again now so this call can route in-process instead of falling back to
        # COM for the rest of the session. Throttled; no-op once connected.
        self._maybe_rehandshake()
        # Sketch-origin-relevant methods go through an origin-aware wrapper that
        # keeps origin consistent across the add-in and COM backends.
        if name in _ORIGIN_SETTERS or name in _ORIGIN_CONSUMERS:
            def _origin_aware(*args, **kwargs):
                return self._origin_aware_call(name, args, kwargs)

            _origin_aware.__name__ = name
            return _origin_aware
        if name in _RESULT_ADAPTERS and name in self._advertised:
            def _routed(*args, **kwargs):
                if name == "execute_batch" and _batch_needs_com(
                    args[0] if args else kwargs.get("ops")
                ):
                    return self._fallback.execute_batch(*args, **kwargs)
                if _call_needs_com(name, kwargs, args):
                    return getattr(self._fallback, name)(*args, **kwargs)
                return self._route(name, args, kwargs)

            _routed.__name__ = name
            return _routed
        # Not ported (or add-in down): out-of-process COM does it.
        return getattr(self._fallback, name)

    def _origin_aware_call(self, name: str, args: tuple, kwargs: dict):
        """Dispatch a sketch-origin setter/consumer while keeping the tracked origin
        consistent across both backends. A consumer running on the COM fallback
        (extrude_cut) is given the tracked origin first, because the create_sketch*
        that set it may have run on the add-in (whose state COM can't see); the
        add-in consumer (extrude_sketch) gets it injected by _route instead."""
        routed = (name in _RESULT_ADAPTERS and name in self._advertised
                  and not _call_needs_com(name, kwargs, args))
        if name in _ORIGIN_CONSUMERS and not routed:
            try:
                self._fallback._sketch_origin = self._origin
            except Exception:  # noqa: BLE001
                pass
        result = self._route(name, args, kwargs) if routed else getattr(self._fallback, name)(*args, **kwargs)
        self._origin = _ORIGIN_SETTERS.get(name) if name in _ORIGIN_SETTERS else None
        return result

    def _route(self, name: str, args: tuple, kwargs: dict):
        # Bind positional/keyword args to parameter names using the fallback's
        # signature (it implements the Protocol), so the pipe always sends named
        # args that the C# side reads by the same names. Signatures are immutable
        # for the process lifetime, so cache them per method name.
        sig = self._sig_cache.get(name)
        if sig is None:
            sig = inspect.signature(getattr(self._fallback, name))
            self._sig_cache[name] = sig
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        arguments = dict(bound.arguments)
        for k in _COM_ONLY_ARGS.get(name, ()):  # at their defaults, or it had gone to COM
            arguments.pop(k, None)
        if name in _ORIGIN_DIRECTION_CONSUMERS:
            # H2: feed the add-in the authoritative origin — its own _sketchOrigin
            # field can't see a face sketch created via the COM fallback (or a setter
            # that ran on the other backend). Older add-in builds ignore this extra
            # arg (backward-compatible).
            arguments["sketch_origin"] = self._origin
        try:
            envelope = self._pipe.call(name, arguments)
        except PipeUnreachableError as exc:
            # The request never left this process (write-phase failure), so a
            # COM fallback cannot double-apply. Drop the stale capability set —
            # routing degrades to COM for the rest of the session and
            # _maybe_rehandshake re-advertises when the pipe comes back
            # (transparent-fallback design; an add-in unloaded mid-session must
            # not brick every ported tool for the life of the process).
            self._advertised = set()
            self._handshake_error = str(exc)
            if name in _ORIGIN_CONSUMERS:
                try:
                    self._fallback._sketch_origin = self._origin
                except Exception:  # noqa: BLE001
                    pass
            return getattr(self._fallback, name)(*args, **kwargs)
        if not envelope.get("ok", False):
            self._raise(envelope.get("error"))
        result = envelope.get("result")
        # An in-band failure (execute_batch's {ok: False, error: {...}}) gets the
        # same error shape as the mock/COM backends (see _normalize_error).
        if isinstance(result, dict):
            if isinstance(result.get("error"), dict):
                result["error"] = _normalize_error(result["error"])
            for key in _LEGACY_BILINGUAL_RESULT_KEYS:
                if key in result:
                    result[key] = _english_half(result[key])
        return _RESULT_ADAPTERS[name](result)

    def _raise(self, error) -> None:
        err = _normalize_error(error)
        msg = err["message"]
        etype = err.get("type", "SolidWorksError")
        if etype == "SolidWorksConnectionError":
            raise SolidWorksConnectionError(msg)
        if etype == "ValueError":
            raise ValueError(msg)
        raise SolidWorksError(msg)

    @staticmethod
    def _format_error(error) -> str:
        return _normalize_error(error)["message"]

    def routes_to_addin(self, name: str, ops=None) -> bool:
        """Whether Protocol method `name` would go over the pipe right now (vs
        the COM fallback) — e.g. server.execute_batch picks its pre-flight by it.
        `ops`: the op list, when `name` is execute_batch."""
        if _batch_needs_com(ops):
            return False
        self._maybe_rehandshake()
        return name in _RESULT_ADAPTERS and name in self._advertised

    # --- diagnostics (consumed by verify_setup) ----------------------------
    def backend_status(self) -> dict:
        """Snapshot of the add-in bridge state for `verify_setup`."""
        return {
            "backend": "in-process add-in (named pipe)",
            "pipe_connected": self._pipe.is_open(),
            "handshake_ok": self._handshake_error is None,
            "sw": self._sw_year,
            "advertised_tools": sorted(self._advertised),
            "routed_tools": sorted(self._advertised & set(_RESULT_ADAPTERS)),
            # The routing GAP: tools this client could route but the loaded
            # add-in DLL does not advertise (stale build) — they silently run
            # on the slower out-of-process COM fallback.
            "unrouted_tools": sorted(set(_RESULT_ADAPTERS) - self._advertised),
            "error": self._handshake_error,
            # Perf counters (Phase 0): method-name + timing + counts only,
            # in-memory; never customer geometry/file names.
            "round_trips": self._pipe.round_trips,
            "pipe_wall_clock_ms": round(self._pipe.total_wall_ms, 1),
            "by_tool": {
                t: {"count": int(v["count"]), "ms": round(v["ms"], 1)}
                for t, v in sorted(self._pipe.by_tool.items())
            },
        }
