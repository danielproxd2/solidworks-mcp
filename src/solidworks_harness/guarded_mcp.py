"""FastMCP server that enforces the rules an agent should not be able to skip.

* Unknown arguments are rejected. FastMCP drops them silently, so a misspelled
  option used to run with its default and still report success.
* Run limits stop a long or failing streak of model changes until the agent has
  looked at the live model.

Both apply to calls arriving over MCP. Plan runners call tools in-process and
count as one call.
"""

from __future__ import annotations

import difflib
import time
from importlib.metadata import version
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from solidworks_harness.settings import PREFIX, setting
from solidworks_harness.tool_policy import LIVE_READS, MODEL, VERIFIERS, annotations_for


def _limit(name: str, default: float) -> float:
    """A numeric limit from the environment; <= 0 disables it."""
    raw = setting(name).strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{PREFIX}{name} must be a number; got {raw!r}") from None


class RunLimits:
    """Counts model changes since the last verification.

    A streak starts at the first model change and ends when a verification tool
    runs, or when nothing has changed the model for as long as the time limit.
    """

    def __init__(
        self,
        max_changes: float = 120,
        max_minutes: float = 60,
        max_failures: float = 6,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_changes = max_changes
        self.max_minutes = max_minutes
        self.max_failures = max_failures
        self._clock = clock
        self.reset()

    @classmethod
    def from_env(cls) -> RunLimits:
        return cls(
            max_changes=_limit("MUTATOR_CAP", 120),
            max_minutes=_limit("STREAK_MINUTES", 60),
            max_failures=_limit("CONSEC_FAIL_CAP", 6),
        )

    def reset(self) -> None:
        self.changes = 0
        self.failures = 0
        self._started: float | None = None
        self._last: float | None = None

    def check(self, tool: str) -> None:
        """Raise if ``tool`` would extend a streak that has hit a limit."""
        if tool not in MODEL:
            return
        now = self._clock()
        window = self.max_minutes * 60
        if 0 < window <= now - (self._last if self._last is not None else now):
            self.changes, self._started = 0, None

        if 0 < self.max_failures <= self.failures:
            raise ToolError(
                f"Not run: the last {self.failures} model changes failed. Read the live "
                "model first (get_feature_inventory, or get_active_assembly_info for an "
                "assembly) and find the cause before changing it again."
            )
        reason = None
        if 0 < self.max_changes <= self.changes:
            reason = f"{self.changes} model changes"
        elif self._started is not None and 0 < window <= now - self._started:
            reason = f"{self.max_minutes:g} minutes of model changes"
        if reason:
            raise ToolError(
                f"Not run: {reason} without a verification. Run verify_build_report "
                "(verify_assembly_report for an assembly), then continue."
            )

    def record(self, tool: str, ok: bool) -> None:
        if tool in MODEL:
            now = self._clock()
            if self._started is None:
                self._started = now
            self._last = now
            self.changes += 1
            self.failures = 0 if ok else self.failures + 1
        elif ok and tool in VERIFIERS:
            self.reset()
        elif ok and tool in LIVE_READS:
            self.failures = 0


class GuardedMCP(FastMCP):
    def __init__(self, *args: Any, limits: RunLimits | None = None, **kwargs: Any) -> None:
        self.limits = limits or RunLimits.from_env()
        super().__init__(*args, **kwargs)
        # FastMCP would otherwise introduce the server with the mcp library's version.
        self._mcp_server.version = version("solidworks-harness")

    def add_tool(self, fn, name=None, title=None, description=None, annotations=None, **kwargs):
        name = name or fn.__name__
        super().add_tool(
            fn, name=name, title=title, description=description,
            annotations=annotations or annotations_for(name), **kwargs,
        )
        # Publish the rule call_tool enforces, so clients can validate up front.
        self._tool_manager.get_tool(name).parameters["additionalProperties"] = False

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            raise ToolError(f"Unknown tool: {name}")
        preview = arguments.get("dry_run") is True  # never touches the model
        if not preview:
            self.limits.check(name)
        try:
            _reject_unknown_arguments(name, arguments, list(tool.parameters["properties"]))
            result = await self._tool_manager.call_tool(
                name, arguments, context=self.get_context(), convert_result=False,
            )
        except Exception:
            if not preview:
                self.limits.record(name, ok=False)
            raise
        report = result if isinstance(result, dict) else {}
        # "blocked" is a plan stopped at its own review gate: nothing changed.
        if not preview and not report.get("blocked"):
            # A verification that finds a problem has still done its job.
            self.limits.record(name, ok=name in VERIFIERS or report.get("ok") is not False)
        return tool.fn_metadata.convert_result(result)


def _reject_unknown_arguments(tool: str, arguments: dict[str, Any], accepted: list[str]) -> None:
    unknown = [arg for arg in arguments if arg not in accepted]
    if not unknown:
        return
    parts = []
    for arg in unknown:
        close = difflib.get_close_matches(arg, accepted, n=1)
        parts.append(f"{arg!r}" + (f" (did you mean {close[0]!r}?)" if close else ""))
    raise ToolError(
        f"{tool}: unknown argument(s) {', '.join(parts)}. Nothing was run. "
        f"Accepted: {', '.join(accepted) or 'none'}."
    )
