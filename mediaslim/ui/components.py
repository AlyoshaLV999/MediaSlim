"""Shared Apple-HIG inspired PySide6 UI components for MediaSlim."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLayoutItem,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from mediaslim.ui.theme import (
    ThemePalette,
    apply_themed_icon,
    apply_themed_pixmap,
    button_glyph,
    current_palette,
    repolish,
    text_button,
    text_label,
    theme_manager,
)


class FlowLayout(QLayout):
    """Wrap child widgets cleanly across rows when horizontal space is tight."""

    def __init__(
        self,
        parent: QWidget | None = None,
        margin: int = 0,
        h_spacing: int = 6,
        v_spacing: int = 6,
    ) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        margins = self.contentsMargins()
        total_w = 0
        max_h = 0
        visible = 0
        for item in self._items:
            widget = item.widget()
            if widget is not None and widget.isHidden():
                continue
            hint = item.sizeHint()
            if visible > 0:
                total_w += self._h_spacing
            total_w += hint.width()
            max_h = max(max_h, hint.height())
            visible += 1
        return QSize(
            total_w + margins.left() + margins.right(),
            max_h + margins.top() + margins.bottom(),
        )

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            widget = item.widget()
            if widget is not None and widget.isHidden():
                continue
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        left, top, right, bottom = self.getContentsMargins()
        effective = rect.adjusted(left, top, -right, -bottom)
        max_w = max(1, effective.width())
        limit_x = effective.x() + effective.width()
        x = effective.x()
        y = effective.y()
        line_height = 0
        for item in self._items:
            widget = item.widget()
            if widget is not None and widget.isHidden():
                continue
            item_size = item.sizeHint()
            w = min(item_size.width(), max_w)
            next_x = x + w + self._h_spacing
            if next_x - self._h_spacing > limit_x and line_height > 0:
                x = effective.x()
                y += line_height + self._v_spacing
                next_x = x + w + self._h_spacing
                line_height = 0
            h = (
                item.heightForWidth(w)
                if item.hasHeightForWidth() and w < item_size.width()
                else item_size.height()
            )
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), QSize(w, h)))
            x = next_x
            line_height = max(line_height, h)
        return y + line_height - rect.y() + bottom


class PageHeader(QWidget):
    """Consistent page title, optional subtitle, and optional right-aligned actions."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        actions: Sequence[QWidget] = (),
        *,
        compact: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        labels = QVBoxLayout()
        labels.setContentsMargins(0, 0, 0, 0)
        labels.setSpacing(1 if compact else 2)
        self.title_label = text_label(title, "pageTitle")
        labels.addWidget(self.title_label)
        self.subtitle_label = text_label(subtitle, "muted", wrap=True)
        if not subtitle:
            self.subtitle_label.hide()
        labels.addWidget(self.subtitle_label)
        outer.addLayout(labels, 1)

        self.actions_layout = QHBoxLayout()
        self.actions_layout.setContentsMargins(0, 0, 0, 0)
        self.actions_layout.setSpacing(8)
        for action in actions:
            self.actions_layout.addWidget(action)
        outer.addLayout(self.actions_layout, 0)

    def add_action(self, widget: QWidget) -> None:
        self.actions_layout.addWidget(widget)


class SurfaceCard(QFrame):
    """Unified elevated surface card replacing QGroupBox and ad-hoc panel builders."""

    def __init__(
        self,
        title: str = "",
        *,
        object_name: str = "panel",
        margins: tuple[int, int, int, int] = (14, 12, 14, 12),
        spacing: int = 8,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        self.body_layout = QVBoxLayout(self)
        self.body_layout.setContentsMargins(*margins)
        self.body_layout.setSpacing(spacing)
        self.title_label: QLabel | None = None
        if title:
            self.title_label = text_label(title, "sectionTitle")
            self.body_layout.addWidget(self.title_label)


class SegmentedControl(QFrame):
    """Mutually exclusive segmented pill/button group with keyboard & theme support."""

    valueChanged = Signal(object)

    def __init__(
        self,
        options: Sequence[tuple[Any, str, str]],
        *,
        wrap: bool = False,
        use_value_as_id: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("segmented")
        if wrap:
            policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
            policy.setHeightForWidth(True)
            self.setSizePolicy(policy)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: dict[Any, QPushButton] = {}
        self._id_to_value: dict[int, Any] = {}

        if wrap:
            layout: QLayout = FlowLayout(self, margin=3, h_spacing=3, v_spacing=3)
        else:
            row = QHBoxLayout(self)
            row.setContentsMargins(3, 3, 3, 3)
            row.setSpacing(3)
            layout = row

        for idx, (value, label, tooltip) in enumerate(options):
            btn = QPushButton(label)
            btn.setObjectName("segmentBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if tooltip:
                btn.setToolTip(tooltip)
            btn_id = int(value) if use_value_as_id else idx
            self.group.addButton(btn, btn_id)
            self.buttons[value] = btn
            self._id_to_value[btn_id] = value
            layout.addWidget(btn)

        if options:
            self.buttons[options[0][0]].setChecked(True)
        self.group.idClicked.connect(self._emit_value)

    def _emit_value(self, button_id: int) -> None:
        if button_id in self._id_to_value:
            self.valueChanged.emit(self._id_to_value[button_id])

    def current_value(self) -> Any:
        checked_id = self.group.checkedId()
        return self._id_to_value.get(checked_id)

    def set_value(self, value: Any) -> bool:
        btn = self.buttons.get(value)
        if btn is None:
            return False
        btn.setChecked(True)
        return True

    def button(self, value: Any) -> QPushButton | None:
        return self.buttons.get(value)


class EmptyState(QFrame):
    """Consistent empty-state card with live-themed vector icon and clear CTA."""

    def __init__(
        self,
        icon_name: str,
        title: str,
        subtitle: str = "",
        actions: Sequence[QWidget] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("emptyState")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.icon_label = QLabel()
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        apply_themed_pixmap(self.icon_label, icon_name, size=28, accent=True)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self.title_label = text_label(title, "sectionTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self.subtitle_label = text_label(subtitle, "muted", wrap=True)
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle_label.setMaximumWidth(460)
        if not subtitle:
            self.subtitle_label.hide()
        layout.addWidget(self.subtitle_label, 0, Qt.AlignmentFlag.AlignHCenter)

        if actions:
            row = QHBoxLayout()
            row.setSpacing(8)
            row.setAlignment(Qt.AlignmentFlag.AlignCenter)
            for action in actions:
                row.addWidget(action)
            layout.addLayout(row)


class _TableEmptyOverlaySync(QObject):
    """Keep an EmptyState overlay sized to the viewport while keeping the table laid out."""

    def __init__(self, table: QTableWidget, empty_state: EmptyState) -> None:
        super().__init__(table)
        self.table = table
        self.empty_state = empty_state
        self._alive = True
        viewport = table.viewport()
        empty_state.setParent(viewport)
        viewport.installEventFilter(self)
        table.destroyed.connect(self._mark_destroyed)
        model = table.model()
        if model is not None:
            model.rowsInserted.connect(self.sync)
            model.rowsRemoved.connect(self.sync)
            model.modelReset.connect(self.sync)
        self.sync()

    def _mark_destroyed(self, *_args: object) -> None:
        self._alive = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if not self._alive:
            return False
        try:
            if watched is self.table.viewport() and event.type() in (
                QEvent.Type.Resize,
                QEvent.Type.Show,
            ):
                self.empty_state.setGeometry(self.table.viewport().rect())
        except RuntimeError:
            self._alive = False
        return False

    def sync(self, *_args: object) -> None:
        if not self._alive:
            return
        try:
            has_rows = self.table.rowCount() > 0
            self.empty_state.setVisible(not has_rows)
            if not has_rows:
                self.empty_state.setGeometry(self.table.viewport().rect())
                self.empty_state.raise_()
        except RuntimeError:
            self._alive = False


def attach_table_empty_state(table: QTableWidget, empty_state: EmptyState) -> None:
    """Display an EmptyState inside an empty QTableWidget without collapsing table geometry."""
    empty_state.setProperty("embedded", True)
    repolish(empty_state)
    _TableEmptyOverlaySync(table, empty_state)


class StepperControl(QWidget):
    """Accessible spinbox paired with >=28x28 vector stepper buttons that mirror enabled state."""

    def __init__(
        self,
        spinbox: QSpinBox,
        label: str = "最大并发数",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.spinbox = spinbox
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)

        spinbox.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        spinbox.setSuffix("")
        spinbox.setFixedWidth(52)
        spinbox.setMinimumHeight(28)
        spinbox.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(spinbox)

        self.up_button = self._make_button("chevron_up", f"增加{label}", spinbox.stepUp)
        self.down_button = self._make_button("chevron_down", f"减少{label}", spinbox.stepDown)
        row.addWidget(self.up_button)
        row.addWidget(self.down_button)

        spinbox.installEventFilter(self)
        spinbox.valueChanged.connect(self.sync_state)
        self.sync_state()

    def _make_button(
        self,
        icon_name: str,
        hint: str,
        action: Callable[[], None],
    ) -> QToolButton:
        button = QToolButton(self)
        button.setToolTip(hint)
        button.setAccessibleName(hint)
        button.setFixedSize(28, 28)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(action)
        apply_themed_icon(button, icon_name, size=14)
        return button

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        try:
            if watched is self.spinbox and event.type() == QEvent.Type.EnabledChange:
                self.sync_state()
        except RuntimeError:
            pass
        return False

    def sync_state(self, *_args: object) -> None:
        try:
            enabled = self.spinbox.isEnabled()
            val = self.spinbox.value()
            self.up_button.setEnabled(enabled and val < self.spinbox.maximum())
            self.down_button.setEnabled(enabled and val > self.spinbox.minimum())
        except RuntimeError:
            pass


class CollapsibleSection(QWidget):
    """Progressive-disclosure container with live-themed chevron header."""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        *,
        expanded: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._title = title
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        self.header_button = QPushButton(title)
        self.header_button.setObjectName("disclosureHeader")
        self.header_button.setCheckable(True)
        self.header_button.setChecked(expanded)
        self.header_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header_button.setIconSize(QSize(14, 14))
        outer.addWidget(self.header_button)

        self.content = QFrame()
        self.content.setObjectName("panel")
        self.body_layout = QVBoxLayout(self.content)
        self.body_layout.setContentsMargins(12, 10, 12, 10)
        self.body_layout.setSpacing(6)
        outer.addWidget(self.content)

        self.content.setVisible(expanded)
        self.header_button.toggled.connect(self._on_toggled)
        theme_manager().register(self, self._refresh_icon, invoke_now=True)

    def _refresh_icon(self, p: ThemePalette) -> None:
        icon_name = "chevron_down" if self.header_button.isChecked() else "chevron_right"
        self.header_button.setIcon(button_glyph(icon_name, p.accent_text, p.disabled_text))

    def _on_toggled(self, expanded: bool) -> None:
        self.content.setVisible(expanded)
        self._refresh_icon(current_palette())
        self.toggled.emit(expanded)

    def set_expanded(self, expanded: bool) -> None:
        self.header_button.setChecked(expanded)

    def is_expanded(self) -> bool:
        return self.header_button.isChecked()


def confirm_destructive(
    parent: QWidget | None,
    title: str,
    message: str,
    confirm_label: str,
    *,
    cancel_label: str = "取消",
) -> bool:
    """Show a non-default destructive confirmation dialog with concrete action verbs."""
    box = QMessageBox(
        QMessageBox.Icon.Warning,
        title,
        message,
        QMessageBox.StandardButton.NoButton,
        parent,
    )
    box.setTextFormat(Qt.TextFormat.PlainText)
    confirm_btn = box.addButton(confirm_label, QMessageBox.ButtonRole.DestructiveRole)
    cancel_btn = box.addButton(cancel_label, QMessageBox.ButtonRole.RejectRole)
    confirm_btn.setObjectName("dangerButton")
    for btn in (confirm_btn, cancel_btn):
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setAutoDefault(False)
        btn.setDefault(False)
    box.setEscapeButton(cancel_btn)
    box.setDefaultButton(None)  # type: ignore[arg-type]
    box.exec()
    return box.clickedButton() is confirm_btn


def remove_row_button(
    accessible_name: str,
    tooltip: str,
    on_click: Callable[[], None],
) -> QWidget:
    """Create a centered >=28x28 vector close button cell for queue tables."""
    button = text_button("", "dangerButton", "close", icon_size=14)
    button.setFixedSize(28, 28)
    button.setAccessibleName(accessible_name)
    button.setToolTip(tooltip)
    button.clicked.connect(lambda _checked=False: on_click())

    cell = QWidget()
    layout = QHBoxLayout(cell)
    layout.setContentsMargins(2, 2, 2, 2)
    layout.addWidget(button, 0, Qt.AlignmentFlag.AlignCenter)
    return cell


class NumericTableItem(QTableWidgetItem):
    """Table item sorting numerically via UserRole while displaying formatted text."""

    def __init__(self, display: str, sort_value: int | float) -> None:
        super().__init__(display)
        self.setData(Qt.ItemDataRole.UserRole, sort_value)
        self.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        mine = self.data(Qt.ItemDataRole.UserRole)
        theirs = other.data(Qt.ItemDataRole.UserRole)
        if isinstance(mine, (int, float)) and isinstance(theirs, (int, float)):
            return mine < theirs
        return super().__lt__(other)


class _FileDropFilter(QObject):
    """Accept local file/folder drops and forward valid paths to a callback."""

    def __init__(
        self,
        owner: QWidget,
        on_drop: Callable[[list[Path]], None],
        *,
        accept_files: bool,
        accept_dirs: bool,
        extensions: frozenset[str] | None,
    ) -> None:
        super().__init__(owner)
        self.on_drop = on_drop
        self.accept_files = accept_files
        self.accept_dirs = accept_dirs
        self.extensions = extensions

    def _valid_paths(self, event: QDragEnterEvent | QDropEvent) -> list[Path]:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return []
        paths: list[Path] = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.is_dir() and self.accept_dirs:
                paths.append(path)
            elif path.is_file() and self.accept_files:
                if self.extensions is None or path.suffix.lower() in self.extensions:
                    paths.append(path)
        return paths

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if etype in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
            if isinstance(event, QDropEvent) and self._valid_paths(event):
                event.acceptProposedAction()
                return True
        elif etype == QEvent.Type.Drop:
            if isinstance(event, QDropEvent):
                paths = self._valid_paths(event)
                if paths:
                    event.acceptProposedAction()
                    self.on_drop(paths)
                    return True
        return False


def enable_file_drop(
    widget: QWidget,
    on_drop: Callable[[list[Path]], None],
    *,
    accept_files: bool = True,
    accept_dirs: bool = True,
    extensions: frozenset[str] | None = None,
    extra_targets: Sequence[QWidget] = (),
) -> None:
    """Enable drag-and-drop file/folder import on a panel and its inner viewports."""
    filt = _FileDropFilter(
        widget,
        on_drop,
        accept_files=accept_files,
        accept_dirs=accept_dirs,
        extensions=extensions,
    )
    for target in (widget, *extra_targets):
        target.setAcceptDrops(True)
        target.installEventFilter(filt)


class _InteractiveTableBalancer(QObject):
    """Keep all columns Interactive while fitting available width until user resizes."""

    def __init__(
        self,
        table: QTableWidget,
        column_widths: dict[int, int],
        stretch_columns: tuple[int, ...],
    ) -> None:
        super().__init__(table)
        self.table = table
        self.column_widths = column_widths
        self.stretch_columns = stretch_columns
        self._user_resized = False
        self._programmatic = False
        self._alive = True
        self._viewport = table.viewport()
        table.destroyed.connect(self._mark_destroyed)
        table.horizontalHeader().sectionResized.connect(self._on_section_resized)
        self._viewport.installEventFilter(self)

    def _mark_destroyed(self, *_args: object) -> None:
        self._alive = False

    def _on_section_resized(self, *_args: object) -> None:
        if not self._programmatic:
            self._user_resized = True

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if not self._alive:
            return False
        try:
            if (
                watched is self._viewport
                and event.type() == QEvent.Type.Resize
                and not self._user_resized
            ):
                self._balance()
        except RuntimeError:
            self._alive = False
        return False

    def _balance(self) -> None:
        if not self.stretch_columns:
            return
        viewport_w = self.table.viewport().width()
        if viewport_w <= 0:
            return
        fixed_total = sum(
            self.column_widths.get(col, self.table.columnWidth(col))
            for col in range(self.table.columnCount())
            if col not in self.stretch_columns
        )
        remaining = max(0, viewport_w - fixed_total - 2)
        per_col = remaining // len(self.stretch_columns)
        self._programmatic = True
        try:
            for col, width in self.column_widths.items():
                if col not in self.stretch_columns:
                    self.table.setColumnWidth(col, width)
            for idx, col in enumerate(self.stretch_columns):
                extra = remaining - per_col * len(self.stretch_columns) if idx == 0 else 0
                self.table.setColumnWidth(col, max(80, per_col + extra))
        finally:
            self._programmatic = False


def setup_interactive_table(
    table: QTableWidget,
    *,
    column_widths: dict[int, int],
    stretch_columns: tuple[int, ...],
) -> None:
    """Configure alternating row colors and user-resizable Interactive columns."""
    table.setAlternatingRowColors(True)
    header = table.horizontalHeader()
    header.setStretchLastSection(False)
    for col in range(table.columnCount()):
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        if col in column_widths:
            table.setColumnWidth(col, column_widths[col])
    _InteractiveTableBalancer(table, column_widths, stretch_columns)
