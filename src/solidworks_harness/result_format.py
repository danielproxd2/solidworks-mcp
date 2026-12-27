"""Compact JSON for tool-result TEXT content (token economy).

FastMCP (verified on mcp 1.27.0) renders every non-string, non-image tool
result to TEXT through ONE module-level converter,
``mcp.server.fastmcp.utilities.func_metadata._convert_to_content``, which calls
``pydantic_core.to_json(result, fallback=str, indent=2)``. On solidworks-harness's
dict-heavy results 29-39% of that text is indentation/newlines, and a tool
result stays in the model's context for every later turn of the session.

Interception point, chosen deliberately: that converter, replaced once at
server import. It is the single choke point for the TEXT rendering of every
tool (``FuncMetadata.convert_result`` looks it up as a module global, and the
list branch recurses through the same global, so list items are covered too).
Everything else is untouched by construction:

- ``tools/list`` (name/description/inputSchema/outputSchema) is derived at
  registration and never consults the converter -> byte-identical;
- ``structuredContent`` is ``output_model.model_dump(mode="json")``, computed
  separately in ``convert_result`` -> unchanged;
- str / ContentBlock / Image / Audio / None and list/tuple dispatch are
  delegated to the ORIGINAL converter -> image results unchanged.

Wrapping each tool at registration instead would have to re-render text for
tools that also emit structured output, i.e. duplicate FastMCP's result
plumbing per tool; the one-function swap keeps FastMCP's behaviour except the
``indent``. If a future mcp release moves the function, ``install`` degrades
to a no-op (pretty JSON again) rather than breaking the server.
"""

from __future__ import annotations

import pydantic_core

_MARK = "_solidworks_harness_compact_json"


def install_compact_json() -> bool:
    """Swap FastMCP's result->TEXT converter for a compact-JSON one.

    Idempotent. Returns True when the compact converter is active, False when
    the private FastMCP hook was not found (server keeps working, pretty JSON).
    """
    try:
        from mcp.server.fastmcp.utilities import func_metadata as fm
    except ImportError:  # pragma: no cover — mcp missing: nothing to patch
        return False
    original = getattr(fm, "_convert_to_content", None)
    if original is None:
        return False
    if getattr(original, _MARK, False):
        return True
    passthrough = tuple(
        t for t in (getattr(fm, "Image", None), getattr(fm, "Audio", None)) if t is not None
    )
    content_block = getattr(fm, "ContentBlock", None)
    text_content = fm.TextContent

    def _compact_convert_to_content(result):
        # Same dispatch as FastMCP's converter; only the final JSON branch is
        # ours (no indent -> no whitespace between tokens).
        if (
            result is None
            or isinstance(result, (str, list, tuple))
            or (passthrough and isinstance(result, passthrough))
            or (content_block is not None and isinstance(result, content_block))
        ):
            return original(result)
        text = pydantic_core.to_json(result, fallback=str).decode()
        return [text_content(type="text", text=text)]

    setattr(_compact_convert_to_content, _MARK, True)
    _compact_convert_to_content.__wrapped__ = original
    fm._convert_to_content = _compact_convert_to_content
    return True
