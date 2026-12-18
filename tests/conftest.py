import pytest


@pytest.fixture(autouse=True)
def _isolated_workspace_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTRACT_MCP_WORKSPACE", str(tmp_path / "mcp-workspace"))
