import pytest


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch, tmp_path):
    """Keep tests off the real lock file and away from the user's SPD3303X_* settings."""
    import os

    for k in list(os.environ):
        if k.startswith("SPD3303X_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("SPD3303X_LOCK_FILE", str(tmp_path / "spd3303x.lock"))
    monkeypatch.delenv("CLAUDECODE", raising=False)  # the CLI refuses power commands under Claude Code
