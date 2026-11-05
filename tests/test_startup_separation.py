"""Old deployment proposals must never control an ordinary open/cold start."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_startup_simple import setup, simple


@pytest.mark.parametrize('proposal', ['completed_then_changed', 'pending', 'corrupt', 'verifier_changed', 'absent'])
@pytest.mark.parametrize('missing', ['none', 'api', 'site', 'both'])
def test_main_starts_only_active_pair_regardless_of_workspace_or_proposal(setup, monkeypatch, proposal, missing):
    args, api, site, script, state, writes, boot, _ = setup
    root = args.root
    state.api = missing not in {'api', 'both'}
    state.site = missing not in {'site', 'both'}
    workspace = root / 'src/broken.py'
    workspace.parent.mkdir()
    workspace.write_text('this is not valid Python !')
    updater = root / 'scripts/startup-update.py'
    updater.parent.mkdir()
    updater.write_text('raise AssertionError("ordinary startup executed an updater")')
    record = root / '.local-data/startup/verified-update.json'
    record.parent.mkdir(parents=True, exist_ok=True)
    if proposal != 'absent':
        record.write_text('{invalid' if proposal == 'corrupt' else json.dumps({
            'id': 'c' * 32, 'manifest': {'digest': 'd' * 64},
            'inputs': {'src/broken.py': 'previous-verified-content'},
        }))
    if proposal == 'completed_then_changed':
        receipt = record.parent / 'updates' / ('c' * 32) / 'activated.json'
        receipt.parent.mkdir(parents=True)
        receipt.write_text('{"status":"activated"}')
    prior = {p: p.read_bytes() for p in (workspace, updater, record) if p.exists()}
    read = simple.read

    def active_only(path):
        path = Path(path)
        assert path not in {workspace, updater, record}, 'Ordinary startup read deployment/workspace input'
        return read(path)

    monkeypatch.setattr(simple, 'read', active_only)
    monkeypatch.setattr(simple, 'resolve', lambda root: (Path('bound-python.exe'), script))
    monkeypatch.setattr(simple.subprocess, 'call', lambda *a, **k: pytest.fail('No update/maintenance dispatch'))
    assert simple.main(['ensure', '--root', str(root), '--no-browser']) == 0
    assert len(state.starts) == (0 if missing == 'none' else 2 if missing == 'both' else 1)
    assert all(path.read_bytes() == content for path, content in prior.items())
    assert all(Path(path).name in {'startup-api-current.json', 'current.json'} for path, _ in writes)
    assert not (root / '.local-data/startup/pending-switch.json').exists()
    assert not (root / '.local-data/startup-maintenance.json').exists()


@pytest.mark.parametrize('maintenance', ['--restart', '--site-only', '--rebuild', '--dev'])
def test_explicit_maintenance_does_not_consume_unrelated_update(setup, monkeypatch, maintenance):
    args, _, _, script, *_ = setup
    proposal = args.root / '.local-data/startup/verified-update.json'
    proposal.parent.mkdir(parents=True, exist_ok=True)
    proposal.write_text('{unrelated broken update')
    calls = []
    read = simple.read

    def active_only(path):
        assert Path(path) != proposal
        return read(path)

    monkeypatch.setattr(simple, 'read', active_only)
    monkeypatch.setattr(simple, 'resolve', lambda root: (Path('bound-python.exe'), script))
    monkeypatch.setattr(simple.subprocess, 'call', lambda argv, **kw: calls.append(argv) or 0)
    assert simple.main(['ensure', '--root', str(args.root), '--no-browser', maintenance]) == 0
    assert len(calls) == 1 and str(script) in calls[0] and maintenance in calls[0]
    assert 'apply' not in calls[0]
    assert proposal.read_text() == '{unrelated broken update'


def test_plain_bootstrap_has_no_update_or_checkout_scan_code():
    source = (Path(__file__).resolve().parents[1] / 'scripts/start-active.py').read_text()
    assert 'verified-update.json' not in source
    assert 'startup-update.py' not in source
    assert 'def unregistered_changes' not in source
    assert 'os.walk(' not in source


def test_update_verification_always_includes_separation_regression():
    from tests.test_startup_update import update
    assert 'tests/test_startup_separation.py' in update.DEFAULT_TESTS
