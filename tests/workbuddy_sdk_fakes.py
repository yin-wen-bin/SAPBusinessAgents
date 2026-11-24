"""Explicit SDK transport doubles for worker tests without vendor or process I/O."""
import sys
from types import SimpleNamespace


class FakeSubprocessTransport:
    """Minimal transport interface; simulated clients never connect it."""

    def __init__(self, options):
        self.options = options

    def _get_cli_path(self):
        return self.options.codebuddy_code_path

    def _build_args(self):
        return []

    async def connect(self):
        raise AssertionError("fake_sdk_transport_must_not_connect")


def install_fake_sdk(monkeypatch, sdk):
    """Install both explicit doubles without bypassing the worker client factory."""
    monkeypatch.setitem(sys.modules, "codebuddy_agent_sdk", sdk)
    monkeypatch.setitem(sys.modules, "codebuddy_agent_sdk.transport", SimpleNamespace(
        SubprocessTransport=FakeSubprocessTransport))
