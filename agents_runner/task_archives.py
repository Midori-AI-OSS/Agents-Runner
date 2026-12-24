from __future__ import annotations

import os

from typing import Any

import tomli

from pydantic import BaseModel


class DoneTaskPage(BaseModel):
    payloads: list[dict[str, Any]]
    next_offset: int
    has_more: bool


class DoneTaskArchiveSnapshot:
    def __init__(self, done_directory: str) -> None:
        self._done_directory = str(done_directory or "")
        self._names = self._list_done_task_names()

    def _list_done_task_names(self) -> list[str]:
        candidates: list[tuple[str, float]] = []
        try:
            with os.scandir(self._done_directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(".toml"):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        modified_at = float(entry.stat().st_mtime)
                    except OSError:
                        modified_at = 0.0
                    candidates.append((entry.name, modified_at))
        except OSError:
            return []

        candidates.sort(key=lambda item: (-item[1], item[0]))
        return [name for name, _modified_at in candidates]

    def load_page(self, offset: int, limit: int) -> DoneTaskPage:
        try:
            cursor = max(0, int(offset))
        except Exception:
            cursor = 0
        try:
            page_size = max(1, int(limit))
        except Exception:
            page_size = 10

        payloads: list[dict[str, Any]] = []
        while cursor < len(self._names) and len(payloads) < page_size:
            path = os.path.join(self._done_directory, self._names[cursor])
            cursor += 1
            try:
                if not os.path.isfile(path):
                    continue
                with open(path, "rb") as task_file:
                    payload = tomli.load(task_file)
            except Exception:
                continue
            payloads.append(payload)

        return DoneTaskPage(payloads=payloads, next_offset=cursor, has_more=cursor < len(self._names))
