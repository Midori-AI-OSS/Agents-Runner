from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtCore import QEvent
from PySide6.QtCore import QPoint
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel
from PySide6.QtGui import QEnterEvent
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QWidget
from PySide6.QtGui import QResizeEvent
from PySide6.QtCore import QEasingCurve
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QSizePolicy
from PySide6.QtWidgets import QToolButton
from PySide6.QtCore import QPropertyAnimation
from PySide6.QtCore import QParallelAnimationGroup
from PySide6.QtWidgets import QGraphicsOpacityEffect

from agents_runner.ui.utils import stain_color
from agents_runner.ui.lucide_icons import lucide_icon
from agents_runner.gh.work_items import GitHubWorkItem
from agents_runner.ui.widgets import BouncingLoadingBar


class GitHubWorkRow(QWidget):
    _ACTION_PANEL_HIDDEN_OFFSET = 14
    _ACTION_PANEL_WIDTH = 86

    clicked = Signal(object)
    primary_requested = Signal(object)
    open_requested = Signal(object)

    def __init__(self, *, item_type: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._item = None
        self._item_type = str(item_type or "issue").strip().lower()

        self.setObjectName("TaskRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("stain", "slate")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(56)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(10)

        self._title = QLabel("—")
        self._title.setStyleSheet("font-weight: 650; color: rgba(237, 239, 245, 235);")
        self._title.setMinimumWidth(260)

        self._meta = QLabel("—")
        self._meta.setStyleSheet("color: rgba(237, 239, 245, 160);")

        self._actions_host = QWidget(self)
        self._actions_host.setFixedWidth(self._ACTION_PANEL_WIDTH)
        self._actions_host.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._actions_panel = QWidget(self._actions_host)
        actions_layout = QHBoxLayout(self._actions_panel)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(8)

        self._btn_primary = QToolButton()
        self._btn_primary.setObjectName("RowTrash")
        self._btn_primary.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._btn_primary.clicked.connect(lambda: self.primary_requested.emit(self._item))

        self._btn_open = QToolButton()
        self._btn_open.setObjectName("RowTrash")
        self._btn_open.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._btn_open.clicked.connect(lambda: self.open_requested.emit(self._item))

        actions_layout.addWidget(self._btn_primary, 0, Qt.AlignmentFlag.AlignRight)
        actions_layout.addWidget(self._btn_open, 0, Qt.AlignmentFlag.AlignRight)

        layout.addWidget(self._title, 6)
        layout.addWidget(self._meta, 5)
        layout.addWidget(self._actions_host, 0)

        self._actions_animation: QParallelAnimationGroup | None = None
        self._actions_visible = False
        self._configure_actions()
        self._set_actions_visible(False, animate=False)

    def _configure_actions(self) -> None:
        if self._item_type == "pr":
            self._btn_primary.setIcon(lucide_icon("git-pull-request"))
            self._btn_primary.setToolTip("Review PR")
        else:
            self._btn_primary.setIcon(lucide_icon("bug"))
            self._btn_primary.setToolTip("Fix Issue")

        self._btn_open.setIcon(lucide_icon("eye"))
        self._btn_open.setToolTip("Open workroom")

    def _actions_opacity_effect(self) -> QGraphicsOpacityEffect:
        effect = self._actions_panel.graphicsEffect()
        if isinstance(effect, QGraphicsOpacityEffect):
            return effect
        effect = QGraphicsOpacityEffect(self._actions_panel)
        effect.setOpacity(1.0 if self._actions_visible else 0.0)
        self._actions_panel.setGraphicsEffect(effect)
        return effect

    def _layout_actions_panel(self) -> None:
        panel_width = int(self._actions_host.width())
        panel_height = int(self._actions_host.height())
        self._actions_panel.resize(panel_width, panel_height)
        x = 0 if self._actions_visible else self._ACTION_PANEL_HIDDEN_OFFSET
        self._actions_panel.move(x, 0)

    def _set_actions_visible(self, visible: bool, *, animate: bool = True) -> None:
        target_visible = bool(visible)
        self._actions_visible = target_visible

        if self._actions_animation is not None:
            self._actions_animation.stop()
            self._actions_animation = None

        effect = self._actions_opacity_effect()
        target_x = 0 if target_visible else self._ACTION_PANEL_HIDDEN_OFFSET
        target_opacity = 1.0 if target_visible else 0.0

        self._actions_panel.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not target_visible)

        if not animate:
            current_y = int(self._actions_panel.pos().y())
            self._actions_panel.move(target_x, current_y)
            effect.setOpacity(target_opacity)
            return

        start_pos = QPoint(int(self._actions_panel.pos().x()), int(self._actions_panel.pos().y()))
        end_pos = QPoint(target_x, int(self._actions_panel.pos().y()))
        start_opacity = float(effect.opacity())

        pos_anim = QPropertyAnimation(self._actions_panel, b"pos", self)
        pos_anim.setDuration(180)
        pos_anim.setStartValue(start_pos)
        pos_anim.setEndValue(end_pos)
        pos_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

        opacity_anim = QPropertyAnimation(effect, b"opacity", self)
        opacity_anim.setDuration(180)
        opacity_anim.setStartValue(start_opacity)
        opacity_anim.setEndValue(target_opacity)
        opacity_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

        group = QParallelAnimationGroup(self)
        group.addAnimation(pos_anim)
        group.addAnimation(opacity_anim)

        def _on_finished() -> None:
            self._actions_animation = None
            if not self._actions_visible:
                self._actions_panel.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        group.finished.connect(_on_finished)
        group.start()
        self._actions_animation = group

    def set_stain(self, stain: str) -> None:
        value = str(stain or "slate").strip().lower() or "slate"
        if str(self.property("stain") or "") == value:
            return
        self.setProperty("stain", value)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def set_item(self, item: GitHubWorkItem, *, meta_text: str) -> None:
        self._item = item
        prefix = "PR" if item.item_type == "pr" else "Issue"
        self._title.setText(f"{prefix} #{item.number}: {item.title}")
        self._meta.setText(meta_text)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self._item)
            event.accept()
            return
        try:
            super().mousePressEvent(event)
        except RuntimeError:
            # Row teardown can race with queued click delivery.
            event.accept()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._layout_actions_panel()

    def enterEvent(self, event: QEnterEvent) -> None:
        self._set_actions_visible(True, animate=True)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._set_actions_visible(False, animate=True)
        super().leaveEvent(event)


class GitHubWorkSkeletonRow(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TaskRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("stain", "slate")
        self.setFixedHeight(56)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(0)
        self._pulse = BouncingLoadingBar(width=240, height=40, chunk_fraction=0.40)
        self._pulse.set_mode("shimmer_sweep")
        self._pulse.start()
        layout.addWidget(self._pulse, 1)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._pulse.setFixedWidth(max(120, int(self.width()) - 24))

    def set_stain(self, stain: str) -> None:
        value = str(stain or "slate").strip().lower() or "slate"
        if str(self.property("stain") or "") != value:
            self.setProperty("stain", value)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()
        tint = stain_color(value)
        self._pulse.set_color(tint)

    def stop(self) -> None:
        self._pulse.stop()
