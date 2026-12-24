from __future__ import annotations

import json

from .process import run_gh
from .errors import GhManagementError
from .work_item_data import _safe_text


def run_gh_gh_json(args: list[str], *, timeout_s: float = 45.0) -> object:
    proc = run_gh(["gh", *args], timeout_s=timeout_s)
    if proc.returncode != 0:
        stderr = _safe_text(proc.stderr)
        stdout = _safe_text(proc.stdout)
        extra = stderr or stdout
        if extra:
            raise GhManagementError(f"gh command failed: {' '.join(args)}\n{extra}")
        raise GhManagementError(f"gh command failed: {' '.join(args)}")

    payload = _safe_text(proc.stdout)
    if not payload:
        return {}

    try:
        return json.loads(payload)
    except Exception as exc:
        raise GhManagementError(f"failed to parse gh json output for: {' '.join(args)}") from exc


def run_gh_gh(args: list[str], *, timeout_s: float = 45.0) -> None:
    proc = run_gh(["gh", *args], timeout_s=timeout_s)
    if proc.returncode == 0:
        return
    stderr = _safe_text(proc.stderr)
    stdout = _safe_text(proc.stdout)
    extra = stderr or stdout
    if extra:
        raise GhManagementError(f"gh command failed: {' '.join(args)}\n{extra}")
    raise GhManagementError(f"gh command failed: {' '.join(args)}")
