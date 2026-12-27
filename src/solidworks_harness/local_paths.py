"""Local-path guard for model-supplied file paths.

``execute_batch`` reads its ``ops_path`` before any SolidWorks call, and the
path comes straight from the model. A UNC path (``\\\\host\\share``) opens an SMB session — NTLM
auth to a remote host — on the first touch (even ``os.path.isfile``). Device /
NT-namespace prefixes (``\\\\?\\``, ``\\\\.\\``, ``\\??\\``) skip Win32 path
normalization and reach the same targets (``\\\\?\\UNC\\host\\share``).

So: refuse any path that, once ``/`` is read as ``\\`` and surrounding
whitespace is dropped, starts with two backslashes or with ``\\??\\``.
Relative paths and drive letters — mapped network drives included — stay
allowed: mapping a share is a deliberate, user-side act. Pure string check:
nothing touches the filesystem, nothing is logged.
"""

import os


def require_local_path(path, arg_name: str) -> str:
    """Return ``path`` (as ``str``) unchanged, or raise a ValueError when
    it is a UNC share or a device / NT-namespace path. Call it
    BEFORE any filesystem access to ``path``."""
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str):
        # ValueError on purpose: ONE exception type for every rejected path arg.
        raise ValueError(  # noqa: TRY004
            f"{arg_name} must be a path string; got {type(path).__name__}.")
    norm = path.strip().replace("/", "\\")
    if norm.startswith(("\\\\", "\\??\\")):
        raise ValueError(
            f"{arg_name} must be a LOCAL path — no UNC share (\\\\server\\share) "
            f"or device prefix (\\\\?\\, \\\\.\\, \\??\\): {path!r}. Copy the "
            f"file to a local path or use a mapped drive letter (X:\\...).")
    return path
