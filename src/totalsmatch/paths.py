# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
import os
from pathlib import Path

#: the folder with data/, dbt/, evals/ (the repo checkout, or /app in the container)
HOME = Path(os.environ.get("TM_HOME", Path(__file__).resolve().parents[2]))


def audit_path(out: Path | None = None) -> Path:
    """The audit log: ``TM_AUDIT``, else ``audit.db`` in the output folder. The console, the CLI, the pipeline and
    the MCP server all ask here, so they read the same one."""
    given = os.environ.get("TM_AUDIT", "")
    return Path(given) if given else (out or HOME / "out") / "audit.db"


def uploads_path(audit: Path) -> Path:
    """Files people uploaded to the real books: kept beside the log that lists them."""
    given = os.environ.get("TM_UPLOADS", "")
    return Path(given) if given else audit.parent / "uploads"
