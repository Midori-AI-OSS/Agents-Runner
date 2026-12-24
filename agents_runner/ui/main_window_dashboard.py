from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agents_runner.ui._mixin_hints import MainWindowHints
else:
    MainWindowHints = object


from agents_runner.log_format import prettify_log_line
from agents_runner.persistence import deserialize_task
from agents_runner.persistence import tasks_done_dir
from agents_runner.task_archives import DoneTaskArchiveSnapshot
from agents_runner.task_archives import DoneTaskPage
from agents_runner.ui.task_model import Task
from agents_runner.ui.utils import stain_color


PAST_TASK_PAGE_SIZE = 10


class MainWindowDashboardMixin(MainWindowHints):
    def _refresh_task_rows(self) -> None:
        for task in self._tasks.values():
            env = self._environments.get(task.environment_id)
            stain = env.color if env else None
            spinner = stain_color(env.color) if env else None
            self._dashboard.upsert_task(task, stain=stain, spinner_color=spinner)

    def _tick_dashboard_elapsed(self) -> None:
        if not self._dashboard.isVisible():
            return
        for task in self._tasks.values():
            if not task.is_active():
                continue
            env = self._environments.get(task.environment_id)
            stain = env.color if env else None
            spinner = stain_color(env.color) if env else None
            self._dashboard.upsert_task(task, stain=stain, spinner_color=spinner)

    def _load_past_tasks_batch(self, offset: int, limit: int) -> DoneTaskPage:
        """Load a batch of past tasks.

        Args:
            offset: Starting offset for loading.
            limit: Maximum number of tasks to load.

        Returns:
            Loaded task payloads and the next archive cursor.
        """
        try:
            offset = max(0, int(offset))
        except Exception:
            offset = 0

        try:
            limit = max(1, int(limit))
        except Exception:
            limit = PAST_TASK_PAGE_SIZE

        if offset == 0 or self._past_task_archive_snapshot is None:
            self._past_task_archive_snapshot = DoneTaskArchiveSnapshot(tasks_done_dir(self._state_path))

        page = self._past_task_archive_snapshot.load_page(offset, limit)
        for item in page.payloads:
            if not isinstance(item, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                continue
            try:
                task = deserialize_task(Task, item)
            except Exception:
                continue
            if not task.task_id:
                continue
            if task.logs:
                task.logs = [prettify_log_line(line) for line in task.logs if isinstance(line, str)]
            env = self._environments.get(task.environment_id)
            stain = env.color if env else None
            self._dashboard.upsert_past_task(task, stain=stain)

        return page
