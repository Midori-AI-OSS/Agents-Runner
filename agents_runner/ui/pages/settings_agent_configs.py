from __future__ import annotations

from typing import TYPE_CHECKING, cast

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import QListWidget
from PySide6.QtWidgets import QListWidgetItem
from PySide6.QtWidgets import QMessageBox
from PySide6.QtWidgets import QSizePolicy
from PySide6.QtWidgets import QToolButton
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget

from agents_runner.agent_configs.model import AgentConfig
from agents_runner.agent_configs.storage import count_envs_referencing_configs
from agents_runner.agent_configs.storage import delete_agent_config
from agents_runner.agent_configs.storage import find_envs_referencing_config
from agents_runner.agent_configs.storage import load_agent_configs
from agents_runner.agent_configs.storage import save_agent_config
from agents_runner.cli import get_opencode_cli_overrides
from agents_runner.persistence import default_state_path
from agents_runner.ui.constants import BUTTON_ROW_SPACING
from agents_runner.ui.dialogs.agent_config_dialog import AgentConfigDialog

type ConfigCounts = dict[str, int] | None


class SettingsAgentConfigsMixin:
    if TYPE_CHECKING:
        _agent_configs: list[AgentConfig]
        _agent_configs_by_id: dict[str, AgentConfig]
        _agent_configs_list: QListWidget
        _agent_configs_add: QToolButton
        _agent_configs_edit: QToolButton
        _agent_configs_delete: QToolButton

    def _build_agent_config_controls(self) -> None:
        self._agent_configs = []
        self._agent_configs_by_id = {}
        self._agent_configs_list = QListWidget()
        self._agent_configs_list.setToolTip("Saved agent configurations.")
        self._agent_configs_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._agent_configs_list.currentRowChanged.connect(self._on_agent_configs_row_changed)
        self._agent_configs_list.itemDoubleClicked.connect(self._on_agent_configs_item_double_clicked)
        self._agent_configs_list.setStyleSheet(
            "QListWidget::item:selected { background-color: rgba(148, 163, 184, 50); }"
        )

        self._agent_configs_add = QToolButton()
        self._agent_configs_add.setText("Add")
        self._agent_configs_add.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._agent_configs_add.clicked.connect(self._on_agent_configs_add_clicked)

        self._agent_configs_edit = QToolButton()
        self._agent_configs_edit.setText("Edit")
        self._agent_configs_edit.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._agent_configs_edit.clicked.connect(self._on_agent_configs_edit_clicked)

        self._agent_configs_delete = QToolButton()
        self._agent_configs_delete.setText("Delete")
        self._agent_configs_delete.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._agent_configs_delete.clicked.connect(self._on_agent_configs_delete_clicked)
        self._sync_agent_configs_actions()

    def _build_agent_configs_page(self, body: QVBoxLayout) -> None:
        body.addWidget(self._agent_configs_list, 1)
        actions = QHBoxLayout()
        actions.setSpacing(BUTTON_ROW_SPACING)
        actions.addWidget(self._agent_configs_add)
        actions.addWidget(self._agent_configs_edit)
        actions.addWidget(self._agent_configs_delete)
        actions.addStretch(1)
        body.addLayout(actions)

    def _resolve_state_path(self) -> str:
        state_path = str(getattr(self, "_state_path", "") or "").strip()
        if state_path:
            return state_path
        window = getattr(self, "window", lambda: None)()
        state_path = str(getattr(window, "_state_path", "") or "").strip()
        if state_path:
            return state_path
        return default_state_path()

    def _agent_config_usage_counts(self, configs: list[AgentConfig]) -> dict[str, int]:
        state_path = self._resolve_state_path()
        config_ids = {str(cfg.config_id or "").strip() for cfg in configs}
        config_ids.discard("")
        try:
            return count_envs_referencing_configs(state_path, config_ids)
        except Exception:
            return dict.fromkeys(config_ids, 0)

    def _refresh_agent_configs_list(self, *, select_config_id: str = "") -> None:
        if not hasattr(self, "_agent_configs_list"):
            return

        selected = str(select_config_id or "").strip()
        if not selected:
            selected = str(self._agent_configs_selected_config_id() or "").strip()

        try:
            configs = load_agent_configs(self._resolve_state_path())
        except Exception:
            configs = []
        configs.sort(key=lambda cfg: str(getattr(cfg, "config_id", "") or "").lower())

        self._agent_configs = list(configs)
        self._agent_configs_by_id = {
            str(cfg.config_id or "").strip(): cfg for cfg in configs if str(getattr(cfg, "config_id", "") or "").strip()
        }

        usage_counts = self._agent_config_usage_counts(configs)

        self._agent_configs_list.clear()
        if not configs:
            empty = QListWidgetItem("No agent configs saved.")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self._agent_configs_list.addItem(empty)
            self._sync_agent_configs_actions()
            return

        chosen_row = -1
        for index, config in enumerate(configs):
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, str(config.config_id or ""))
            widget = self._create_agent_config_row_widget(config, usage_counts=usage_counts)
            item.setSizeHint(widget.sizeHint())
            self._agent_configs_list.addItem(item)
            self._agent_configs_list.setItemWidget(item, widget)
            if selected and str(config.config_id or "").strip() == selected:
                chosen_row = index

        if chosen_row >= 0:
            self._agent_configs_list.setCurrentRow(chosen_row)
        elif self._agent_configs_list.count() > 0:
            self._agent_configs_list.setCurrentRow(0)
        self._sync_agent_configs_actions()

    def _agent_configs_selected_config_id(self) -> str:
        item = cast(QListWidgetItem | None, self._agent_configs_list.currentItem())
        if item is None:
            return ""
        return str(item.data(Qt.ItemDataRole.UserRole) or "").strip()

    def _selected_agent_config(self) -> AgentConfig | None:
        config_id = self._agent_configs_selected_config_id()
        if not config_id:
            return None
        return self._agent_configs_by_id.get(config_id)

    def _sync_agent_configs_actions(self) -> None:
        selected = self._selected_agent_config() is not None
        if hasattr(self, "_agent_configs_edit"):
            self._agent_configs_edit.setEnabled(selected)
        if hasattr(self, "_agent_configs_delete"):
            self._agent_configs_delete.setEnabled(selected)

    def _on_agent_configs_row_changed(self, _row: int) -> None:
        self._sync_agent_configs_actions()

    def _on_agent_configs_item_double_clicked(self, _item: QListWidgetItem) -> None:
        self._on_agent_configs_edit_clicked()

    def _create_agent_config_row_widget(self, config: AgentConfig, *, usage_counts: ConfigCounts = None) -> QWidget:
        row = QWidget(self._agent_configs_list)
        layout = QVBoxLayout(row)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(2)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(0)

        config_id = str(getattr(config, "config_id", "") or "").strip()
        title = QLabel(config_id)
        title.setStyleSheet("font-size: 12px; font-weight: 650; color: rgba(237, 239, 245, 230);")

        count = (usage_counts or {}).get(config_id, 0)
        if count > 0:
            usage = QLabel(f"{count} Env")
            usage.setStyleSheet("font-size: 10px; color: rgba(129, 199, 132, 220);")
        else:
            usage = QLabel("0 Env")
            usage.setStyleSheet("font-size: 10px; color: rgba(255, 183, 77, 220);")
        usage.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        title_row.addWidget(title)
        title_row.addWidget(usage, 1)

        agent_cli = str(getattr(config, "agent_cli", "") or "").strip()
        config_dir = str(getattr(config, "config_dir", "") or "").strip()
        cli_flags = str(getattr(config, "cli_flags", "") or "").strip()
        agent = str(getattr(config, "agent", "") or "").strip()
        model = str(getattr(config, "model", "") or "").strip()
        variant = str(getattr(config, "variant", "") or "").strip()

        parts = [f"Agent CLI: {agent_cli}" if agent_cli else "Agent CLI: —"]
        if config_dir:
            parts.append(f"Config Dir: {config_dir}")
        if cli_flags:
            parts.append(f"CLI Flags: {cli_flags}")
        if agent:
            parts.append(f"Agent: {agent}")
        if model:
            parts.append(f"Model: {model}")
        if variant:
            parts.append(f"Variant: {variant}")

        detail = QLabel("\n".join(parts))
        detail.setObjectName("SettingsPaneSubtitle")
        detail.setWordWrap(True)

        layout.addLayout(title_row)
        layout.addWidget(detail)
        return row

    def _on_agent_configs_add_clicked(self) -> None:
        overrides = get_opencode_cli_overrides()
        dialog = AgentConfigDialog(
            cast(QWidget, self),
            initial_agent=overrides.get("agent", ""),
            initial_model=overrides.get("model", ""),
            initial_variant=overrides.get("variant", ""),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        config = dialog.agent_config()
        if config is None:
            return
        try:
            save_agent_config(self._resolve_state_path(), config)
        except Exception as exc:
            QMessageBox.warning(cast(QWidget, self), "Save failed", str(exc))
            return
        self._refresh_agent_configs_list(select_config_id=str(config.config_id or ""))

    def _on_agent_configs_edit_clicked(self) -> None:
        selected = self._selected_agent_config()
        if selected is None:
            return
        dialog = AgentConfigDialog(cast(QWidget, self), config=selected)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = dialog.agent_config()
        if updated is None:
            return
        try:
            save_agent_config(self._resolve_state_path(), updated)
        except Exception as exc:
            QMessageBox.warning(cast(QWidget, self), "Save failed", str(exc))
            return
        self._refresh_agent_configs_list(select_config_id=str(updated.config_id or ""))

    def _on_agent_configs_delete_clicked(self) -> None:
        selected = self._selected_agent_config()
        if selected is None:
            return
        config_id = str(getattr(selected, "config_id", "") or "").strip()
        if not config_id:
            return

        state_path = self._resolve_state_path()
        referenced: list[str] = []
        try:
            referenced = find_envs_referencing_config(state_path, config_id)
        except Exception:
            referenced = []

        referenced = [str(item or "").strip() for item in referenced if str(item or "").strip()]
        referenced.sort(key=str.casefold)

        if referenced:
            prompt = (
                f"This config is referenced by {len(referenced)} environment(s): {', '.join(referenced)}\n\n"
                "Deleting it will remove this config ID from those environments."
            )
            result = QMessageBox.warning(
                cast(QWidget, self),
                "Delete agent config?",
                prompt,
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if result != QMessageBox.StandardButton.Ok:
                return

        try:
            delete_agent_config(state_path, config_id)
        except Exception as exc:
            QMessageBox.warning(cast(QWidget, self), "Delete failed", str(exc))
            return
        self._refresh_agent_configs_list()
