"""Things a user may still have from when the project was called MCP_CAD."""

import sys
import types
from pathlib import Path

import pytest

from solidworks_harness import addin_client, server, settings
from solidworks_harness.part_index import INDEX_FILENAME, index_path


@pytest.fixture(autouse=True)
def fresh_warnings(monkeypatch):
    monkeypatch.setattr(settings, "_warned", set())
    for prefix in (settings.PREFIX, settings.LEGACY_PREFIX):
        monkeypatch.delenv(prefix + "RECEIPT", raising=False)


def test_old_variable_works_and_warns_once_on_stderr(monkeypatch, capsys):
    monkeypatch.setenv("MCP_CAD_RECEIPT", "0")
    assert settings.setting("RECEIPT", "1") == "0"
    settings.setting("RECEIPT", "1")
    out, err = capsys.readouterr()
    assert out == ""  # stdout carries the protocol
    assert err.count("use SOLIDWORKS_HARNESS_RECEIPT") == 1


def test_new_variable_wins(monkeypatch, capsys):
    monkeypatch.setenv("MCP_CAD_RECEIPT", "0")
    monkeypatch.setenv("SOLIDWORKS_HARNESS_RECEIPT", "1")
    assert settings.setting("RECEIPT") == "1"
    assert capsys.readouterr().err == ""


def test_old_command_starts_the_server(monkeypatch, capsys):
    started = []
    monkeypatch.setattr(server, "main", lambda: started.append(True))
    server.main_legacy()
    assert started and "deprecated" in capsys.readouterr().err


def test_existing_part_index_is_reused(tmp_path):
    assert index_path(tmp_path).name == INDEX_FILENAME
    (tmp_path / "mcp_cad_index.sqlite").touch()
    assert index_path(tmp_path).name == "mcp_cad_index.sqlite"
    (tmp_path / INDEX_FILENAME).touch()
    assert index_path(tmp_path).name == INDEX_FILENAME


def test_existing_macro_audit_log_is_continued(tmp_path, monkeypatch):
    monkeypatch.delenv("SOLIDWORKS_HARNESS_MACRO_AUDIT_LOG", raising=False)
    monkeypatch.delenv("MCP_CAD_MACRO_AUDIT_LOG", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    plan = types.SimpleNamespace(
        macro_job_id="m", intent="i", generated_source="Sub main()\nEnd Sub",
        provenance=types.SimpleNamespace(generated_by="test"),
    )
    old = tmp_path / ".mcp_cad" / "macro_audit.log"
    old.parent.mkdir()
    old.write_text("earlier\n")
    assert server._append_macro_audit(plan) == str(old)
    assert old.read_text().startswith("earlier\n===")


# --- add-in pipe ------------------------------------------------------------


@pytest.fixture
def windows(monkeypatch):
    """Fake pywin32: ``pipes`` maps a pipe path to the winerror of opening it."""
    class Error(Exception):
        def __init__(self, winerror):
            self.winerror = winerror

    pipes, tried = {}, []

    def create_file(path, *_):
        tried.append(path)
        code = pipes.get(path, 2)  # 2 = no such pipe
        if code:
            raise Error(code)
        return path

    monkeypatch.setitem(sys.modules, "pywintypes", types.SimpleNamespace(error=Error))
    monkeypatch.setitem(sys.modules, "win32file", types.SimpleNamespace(
        CreateFile=create_file, GENERIC_READ=1, GENERIC_WRITE=2, OPEN_EXISTING=3))
    monkeypatch.setitem(sys.modules, "win32pipe", types.SimpleNamespace(
        WaitNamedPipe=lambda *a: None, PIPE_READMODE_BYTE=0,
        SetNamedPipeHandleState=lambda *a: None))
    return types.SimpleNamespace(pipes=pipes, tried=tried, Error=Error)


NEW, OLD = addin_client._PIPE_PATH, addin_client._LEGACY_PIPE_PATH


@pytest.mark.parametrize("up, tried", [(NEW, [NEW]), (OLD, [NEW, OLD])])
def test_client_finds_an_addin_of_either_name(windows, up, tried):
    windows.pipes[up] = 0
    pipe = addin_client._PipeClient()
    pipe._open()
    assert (pipe._handle, pipe.generation, windows.tried) == (up, 1, tried)


def test_missing_and_refused_pipes_still_raise(windows):
    with pytest.raises(windows.Error) as missing:
        addin_client._PipeClient(connect_timeout_ms=60)._open()
    assert missing.value.winerror == 2
    windows.tried.clear()
    windows.pipes[NEW] = 5  # access denied: report it, don't look elsewhere
    with pytest.raises(windows.Error) as refused:
        addin_client._PipeClient(connect_timeout_ms=60)._open()
    assert refused.value.winerror == 5
    assert windows.tried == [NEW]


def test_addin_and_client_agree_on_the_pipe_name():
    source = Path(__file__).parents[1] / "addin" / "HarnessAddin.cs"
    assert f'PipeName = "{addin_client.PIPE_NAME}"' in source.read_text(encoding="utf-8")
