from __future__ import annotations

from typing import Any
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtCore import QUrl
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import QWidget
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QScrollArea
from PySide6.QtWidgets import QToolButton
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtGui import QDesktopServices
from midori_ai_logger import MidoriAiLogger

from agents_runner.ui.utils import stain_color
from agents_runner.environments import Environment
from agents_runner.ui.lucide_icons import lucide_icon
from agents_runner.gh.work_items import GitHubWorkItem
from agents_runner.ui.pages.github_work_rows import GitHubWorkRow
from agents_runner.environments import resolve_environment_github_repo
from agents_runner.ui.pages.github_work_rows import GitHubWorkSkeletonRow
from agents_runner.prompts.github_prompting import GitHubWorkItemPromptContext
from agents_runner.prompts.github_prompting import build_github_work_item_prompt
from agents_runner.ui.dialogs.github_workroom_dialog import GitHubWorkroomDialog
from agents_runner.ui.pages.github_work_coordinator import GitHubWorkCoordinator

logger = MidoriAiLogger(channel=None, name=__name__)


class GitHubWorkListPage(QWidget):
    environment_changed = Signal(str)
    prompt_append_requested = Signal(str, str, object)

    def __init__(
        self,
        *,
        item_type: str,
        coordinator: GitHubWorkCoordinator,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        normalized = str(item_type or "").strip().lower()
        self._item_type = "pr" if normalized == "pr" else "issue"
        self._coordinator = coordinator

        self._environments: dict[str, Environment] = {}
        self._active_env_id = ""
        self._pane_active = False
        self._prefer_browser = False
        self._confirmation_mode = "always"
        self._active_stain = ""
        self._last_fetch_issue = ""

        self._rows: dict[int, GitHubWorkRow] = {}
        self._skeleton_rows: list[GitHubWorkSkeletonRow] = []
        self._initial_load_seen_keys: set[str] = set()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        self._refresh = QToolButton()
        self._refresh.setIcon(lucide_icon("refresh-cw"))
        self._refresh.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._refresh.setToolTip("Refresh")
        self._refresh.clicked.connect(self.refresh)

        card = QWidget()
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 12, 0, 12)
        card_layout.setSpacing(8)

        columns = QWidget()
        columns_layout = QHBoxLayout(columns)
        columns_layout.setContentsMargins(12, 0, 12, 0)
        columns_layout.setSpacing(12)

        c1 = QLabel("Item")
        c1.setStyleSheet("color: rgba(237, 239, 245, 150); font-weight: 650;")
        c1.setMinimumWidth(260)
        c3 = QLabel("Info")
        c3.setStyleSheet("color: rgba(237, 239, 245, 150); font-weight: 650;")
        self._column_labels = (c1, c3)

        columns_layout.addWidget(c1, 6)
        columns_layout.addWidget(c3, 5)
        columns_layout.addWidget(self._refresh, 0, Qt.AlignmentFlag.AlignRight)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setObjectName("TaskScroll")

        self._list = QWidget()
        self._list.setObjectName("TaskList")
        self._list_layout = QVBoxLayout(self._list)
        self._list_layout.setContentsMargins(12, 8, 12, 8)
        self._list_layout.setSpacing(6)
        self._list_layout.addStretch(1)
        self._scroll.setWidget(self._list)

        card_layout.addWidget(columns)
        card_layout.addWidget(self._scroll, 1)
        root.addWidget(card, 1)

        self._coordinator.cache_updated.connect(self._on_cache_updated)
        self._apply_environment_tints("")

    def set_settings_data(self, settings_data: dict[str, Any]) -> None:
        settings: dict[str, Any] = dict(settings_data or {})
        self._prefer_browser = bool(settings.get("github_workroom_prefer_browser") or False)
        self._confirmation_mode = str(settings.get("github_write_confirmation_mode") or "always").strip().lower()
        self._sync_refresh_visibility()

    def set_polling_enabled(self, enabled: bool) -> None:
        self.set_pane_active(enabled)

    def set_pane_active(self, active: bool) -> None:
        self._pane_active = bool(active)
        if self._pane_active:
            self._sync_from_cache(show_loading_if_missing=True)

    def set_environments(self, envs: dict[str, Environment], active_id: str) -> None:
        self._environments = dict(envs or {})
        desired = str(active_id or "").strip()

        if desired and desired not in self._environments:
            desired = ""
        if not desired and self._environments:
            ordered = sorted(
                self._environments.values(),
                key=lambda e: (str(e.name or e.env_id).lower(), str(e.env_id).lower()),
            )
            if ordered:
                desired = str(ordered[0].env_id or "").strip()

        self._active_env_id = desired
        self._sync_environment_stain()
        self._sync_refresh_visibility()
        self._sync_from_cache(show_loading_if_missing=self._pane_active)

    def set_active_environment_id(self, env_id: str) -> None:
        desired = str(env_id or "").strip()
        if not desired:
            return
        if desired not in self._environments:
            return
        if desired == self._active_env_id:
            return
        self._active_env_id = desired
        self._sync_environment_stain()
        self._sync_refresh_visibility()
        self._sync_from_cache(show_loading_if_missing=self._pane_active)

    def set_environment_stain(self, stain: str) -> None:
        normalized = str(stain or "").strip().lower()
        if normalized == self._active_stain:
            return
        self._active_stain = normalized
        self._apply_environment_tints(normalized)

    def refresh(self) -> None:
        env_id = str(self._active_env_id or "").strip()
        if not env_id:
            self._clear_rows()
            self._last_fetch_issue = ""
            return

        load_key = self._first_load_key(env_id)
        entry = self._coordinator.get_cache_entry(item_type=self._item_type, env_id=env_id)  # pyright: ignore[reportUnknownVariableType]
        if entry is None and load_key not in self._initial_load_seen_keys:
            self._initial_load_seen_keys.add(load_key)
            self._render_loading_rows(stain=self._current_stain())

        self._coordinator.request_refresh(
            item_type=self._item_type,
            env_id=env_id,
            force=True,
        )

    def _on_cache_updated(self, item_type: str, env_id: str) -> None:
        if str(item_type or "").strip().lower() != self._item_type:
            return
        if str(env_id or "").strip() != str(self._active_env_id or "").strip():
            return
        self._sync_from_cache(show_loading_if_missing=False)

    def _sync_from_cache(self, *, show_loading_if_missing: bool) -> None:
        env_id = str(self._active_env_id or "").strip()
        if not env_id:
            self._clear_rows()
            self._last_fetch_issue = ""
            return

        entry = self._coordinator.get_cache_entry(item_type=self._item_type, env_id=env_id)  # pyright: ignore[reportUnknownVariableType]
        if entry is None:
            if show_loading_if_missing:
                load_key = self._first_load_key(env_id)
                if load_key not in self._initial_load_seen_keys:
                    self._initial_load_seen_keys.add(load_key)
                    self._render_loading_rows(stain=self._current_stain())
            if self._pane_active:
                # Pane/manual refresh trigger that still uses shared coordinator fetches.
                self._coordinator.request_refresh(
                    item_type=self._item_type,
                    env_id=env_id,
                    force=False,
                )
            return

        env = self._environments.get(self._active_env_id)
        stain = self._active_stain or str(getattr(env, "color", "slate") or "").strip().lower()
        if not stain:
            stain = "slate"

        if entry.error:
            self._log_fetch_issue_once(
                (f"[github-{self._item_type}] Load failed for environment '{self._active_env_id}': {entry.error}"),
                mode="error",
            )
            if not entry.items:
                self._clear_rows()
                return
        else:
            self._last_fetch_issue = ""

        if entry.repo_context is None:
            if entry.items:
                self._render_rows(list(entry.items), stain=stain)
            else:
                self._clear_rows()
                self._log_fetch_issue_once(
                    (f"[github-{self._item_type}] GitHub is unavailable for environment '{self._active_env_id}'."),
                    mode="warn",
                )
            return

        self._render_rows(list(entry.items), stain=stain)
        if self._pane_active:
            self._coordinator.request_refresh_if_stale(
                item_type=self._item_type,
                env_id=env_id,
            )

    def _format_time(self, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            return "—"
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return text

    def _clear_rows(self) -> None:
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            widget = item.widget()  # pyright: ignore[reportOptionalMemberAccess]
            if widget is not None:
                if isinstance(widget, GitHubWorkSkeletonRow):
                    widget.stop()
                widget.deleteLater()
        self._rows.clear()
        self._skeleton_rows.clear()

    def _render_loading_rows(self, *, stain: str) -> None:
        self._clear_rows()
        for _ in range(6):
            row = GitHubWorkSkeletonRow()
            row.set_stain(stain)
            self._list_layout.insertWidget(self._list_layout.count() - 1, row)
            self._skeleton_rows.append(row)

    def _render_rows(self, items: list[GitHubWorkItem], *, stain: str) -> None:
        self._clear_rows()

        for item in items:
            row = GitHubWorkRow(item_type=self._item_type)
            row.set_stain(stain)
            row.set_item(
                item,
                meta_text=(f"by {item.author or 'unknown'}  |  updated {self._format_time(item.updated_at)}"),
            )
            row.clicked.connect(self._open_item)
            row.open_requested.connect(self._open_item)
            row.primary_requested.connect(self._request_prompt_from_item)
            self._list_layout.insertWidget(self._list_layout.count() - 1, row)
            self._rows[item.number] = row

    def _open_item(self, item: object) -> None:
        if not isinstance(item, GitHubWorkItem):
            return
        self._open_item_dialog(item, focus_comment=False)

    def _open_item_dialog(self, item: GitHubWorkItem, *, focus_comment: bool) -> None:
        if self._prefer_browser and item.url:
            QDesktopServices.openUrl(QUrl(item.url))
            return

        repo_context = resolve_environment_github_repo(self._environments.get(self._active_env_id))
        if repo_context is None:
            return

        dialog = GitHubWorkroomDialog(
            repo_owner=repo_context.repo_owner,
            repo_name=repo_context.repo_name,
            item_type=item.item_type,
            number=item.number,
            item_url=item.url,
            confirmation_mode=self._confirmation_mode,
            environment_stain=self._current_stain(),
            focus_comment=bool(focus_comment),
            parent=self,
        )
        dialog.prompt_requested.connect(
            lambda prompt: self.prompt_append_requested.emit(self._active_env_id, prompt, None)
        )
        dialog.exec()

    def _request_prompt_from_item(self, item: object) -> None:
        if not isinstance(item, GitHubWorkItem):
            return

        repo_context = resolve_environment_github_repo(self._environments.get(self._active_env_id))
        repo_owner = str(getattr(repo_context, "repo_owner", "") or "")
        repo_name = str(getattr(repo_context, "repo_name", "") or "")
        pr_context: dict[str, Any] | None = None
        if item.item_type == "pr":
            pr_context = {
                "repo_owner": repo_owner,
                "repo_name": repo_name,
                "pr_head_ref": str(getattr(item, "head_ref", "") or ""),
                "pr_base_ref": str(getattr(item, "base_ref", "") or ""),
                "pr_head_repo_owner": str(getattr(item, "head_repo_owner", "") or ""),
                "pr_head_repo_name": str(getattr(item, "head_repo_name", "") or ""),
                "pr_is_cross_repo": bool(getattr(item, "is_cross_repo", False)),
            }

        prompt = build_github_work_item_prompt(
            GitHubWorkItemPromptContext(
                item_type=item.item_type,
                repo_owner=repo_owner,
                repo_name=repo_name,
                number=item.number,
                url=item.url,
                title=item.title,
                mention_text="",
            )
        )

        if not prompt:
            return

        self.prompt_append_requested.emit(self._active_env_id, prompt, pr_context)

    def _sync_refresh_visibility(self) -> None:
        hide_refresh = self._coordinator.is_polling_effective_for_env(str(self._active_env_id or "").strip())  # pyright: ignore[reportUnknownVariableType]
        self._refresh.setVisible(not hide_refresh)

    def _current_stain(self) -> str:
        env = self._environments.get(self._active_env_id)
        stain = self._active_stain or str(getattr(env, "color", "") or "").strip().lower()
        if not stain:
            return "slate"
        return stain

    def _first_load_key(self, env_id: str) -> str:
        normalized_env_id = str(env_id or "").strip().lower()
        return f"{self._item_type}:{normalized_env_id}"

    def _sync_environment_stain(self) -> None:
        env = self._environments.get(self._active_env_id)
        stain = str(getattr(env, "color", "") or "").strip().lower()
        self.set_environment_stain(stain)

    def _apply_environment_tints(self, stain: str) -> None:
        stain = str(stain or "").strip().lower()
        if not stain:
            self._refresh.setStyleSheet("")
            self._list.setStyleSheet("")
            return

        tint = stain_color(stain)
        r = int(tint.red())
        g = int(tint.green())
        b = int(tint.blue())

        self._refresh.setStyleSheet(
            "\n".join(
                [
                    "QToolButton {",
                    f"  background-color: rgba({r}, {g}, {b}, 28);",
                    f"  border: 1px solid rgba({r}, {g}, {b}, 110);",
                    "  border-radius: 0px;",
                    "}",
                    "QToolButton:hover {",
                    f"  background-color: rgba({r}, {g}, {b}, 42);",
                    f"  border: 1px solid rgba({r}, {g}, {b}, 150);",
                    "}",
                    "QToolButton:pressed {",
                    f"  background-color: rgba({r}, {g}, {b}, 68);",
                    f"  border: 1px solid rgba({r}, {g}, {b}, 176);",
                    "}",
                ]
            )
        )
        self._list.setStyleSheet("")
        for row in self._rows.values():
            row.set_stain(stain)
        for row in self._skeleton_rows:
            row.set_stain(stain)

    def _log_fetch_issue_once(self, message: str, *, mode: str) -> None:
        text = str(message or "").strip()
        if not text or text == self._last_fetch_issue:
            return
        self._last_fetch_issue = text
        logger.rprint(text, mode=mode)
