"""Windows pytest paths must not fall back to the mutable editable install."""
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest


def test_offline_infrastructure_resolves_its_own_source(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    calls = []
    monkeypatch.setattr(sys, 'argv', ['verify', '--output', str(tmp_path)])
    monkeypatch.setattr(subprocess, 'run', lambda command, **kwargs: calls.append((command, kwargs)) or SimpleNamespace(returncode=0))
    with pytest.raises(SystemExit) as done:
        runpy.run_path(str(root / 'scripts/verify-workbuddy-update-infrastructure.py'), run_name='__main__')
    assert done.value.code == 0 and len(calls) == 1
    command, kwargs = calls[0]
    override = command[command.index('-o') + 1].removeprefix('pythonpath=')
    assert shlex.split(override) == [root.as_posix(), (root / 'src').as_posix()]
    assert kwargs['cwd'] == root
    assert command[1:3] == ['-I', '-B']


def test_mcp_pid_reuse_filter_cannot_exempt_nonparticipants():
    root = Path(__file__).resolve().parents[1]
    controller = runpy.run_path(str(root / 'scripts/refresh-workbuddy-worker.py'))
    received = []
    control = SimpleNamespace(mcp_quiescent_pids=lambda repository, rows, source: received.extend(rows) or {row['ProcessId'] for row in rows})
    controller['constrain_mcp_participants']({'control': control})
    rows = [{'ProcessId': 1, 'Name': 'System'}, {'ProcessId': 2, 'Name': 'python.exe'},
            {'ProcessId': 3, 'Name': 'node.exe'}, {'ProcessId': 4, 'Name': 'powershell.exe'},
            {'ProcessId': 5, 'Name': 'PythonW.exe'}]
    assert control.mcp_quiescent_pids(root, rows, root) == {2, 5}
    assert len(rows) == 5  # The full inventory remains for assert_writers.
    assert [row['ProcessId'] for row in received] == [2, 5]
