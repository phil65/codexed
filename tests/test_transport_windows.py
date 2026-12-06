"""StdioTransport's Windows stop branch against a real exited subprocess."""

import sys
from typing import TYPE_CHECKING

from codexed import transport as transport_module
from codexed.transport import StdioTransport


if TYPE_CHECKING:
    from pathlib import Path

    import pytest


async def test_stopping_an_exited_server_on_windows_is_a_no_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping a transport after the server already exited succeeds when win32 skips killpg."""
    (tmp_path / "app-server").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    transport = StdioTransport(sys.executable)
    await transport.start()
    try:
        assert await transport.receive() is None
        monkeypatch.setattr(transport_module.sys, "platform", "win32")
        await transport.stop()
        assert not transport.is_connected
        # A second stop() must also be a safe no-op.
        await transport.stop()
    finally:
        await transport.stop()
