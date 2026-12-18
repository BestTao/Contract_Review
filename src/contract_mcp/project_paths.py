import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WORKSPACE_ROOT = PROJECT_ROOT / "runtime" / "workspace"


def workspace_root() -> Path:
    configured = os.getenv("CONTRACT_MCP_WORKSPACE")
    return Path(configured).expanduser().resolve() if configured else DEFAULT_WORKSPACE_ROOT.resolve()

