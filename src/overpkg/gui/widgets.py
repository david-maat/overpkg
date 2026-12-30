"""Reusable widgets that implement the overpkg Figma design.

Every widget styles itself through dynamic properties picked up by `theme.stylesheet`;
widgets that draw icons or paint themselves re-render on `theme_manager().changed`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar, override

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFont, QKeySequence, QPainter, QPaintEvent, QShortcut
from PySide6.QtWidgets import (
    QAbstractButton,
    QBoxLayout,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QStyleOptionComboBox,
    QStylePainter,
    QVBoxLayout,
    QWidget,
)

from overpkg.gui import theme
from overpkg.gui.theme import Palette, manager_tone, palette, theme_manager

type ColorRef = str | Callable[[Palette], str]  # a palette attribute name or a picker


def resolve_color(color: ColorRef) -> str:
    p = palette()
    if callable(color):
        return color(p)
    if color.startswith("#"):
        return color
    return getattr(p, color)


def repolish(widget: QWidget) -> None:
    """Re-apply the stylesheet after a dynamic property changed."""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def set_prop(widget: QWidget, name: str, value: object) -> None:
    if widget.property(name) != value:
        widget.setProperty(name, value)
        repolish(widget)


def label(
    text: str = "", role: str = "body", *, wrap: bool = False, parent: QWidget | None = None
) -> QLabel:
    """A QLabel styled by `role` (see theme.stylesheet)."""
    lbl = QLabel(text, parent)
    lbl.setProperty("role", role)
    lbl.setWordWrap(wrap)
    if wrap:
        lbl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    lbl.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
    return lbl


def hbox(
    *items: QWidget | int | None,
    spacing: int = 8,
    margins: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> QHBoxLayout:
    """A horizontal layout. Ints add stretch of that factor; None adds stretch 1."""
    layout = QHBoxLayout()
    layout.setSpacing(spacing)
    layout.setContentsMargins(*margins)
    _fill(layout, items)
    return layout


def vbox(
    *items: QWidget | int | None,
    spacing: int = 8,
    margins: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> QVBoxLayout:
    layout = QVBoxLayout()
    layout.setSpacing(spacing)
    layout.setContentsMargins(*margins)
    _fill(layout, items)
    return layout


def _fill(layout: QBoxLayout, items: tuple[QWidget | int | None, ...]) -> None:
    for item in items:
        if item is None:
            layout.addStretch(1)
        elif isinstance(item, int):
            layout.addStretch(item)
        else:
            layout.addWidget(item)


class IconLabel(QLabel):
    """A fixed-size SVG icon that follows the theme. `color` is a palette attribute name,
    a `#rrggbb` string, or a function of the palette."""

    def __init__(
        self,
        name: str,
        color: ColorRef = "text_muted",
        size: int = 14,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._name = name
        self._color = color
        self._size = size
        self.setFixedSize(size, size)
        self.setStyleSheet("background: transparent; border: none;")
        theme_manager().changed.connect(self._render)
        self._render()

    def set_icon(self, name: str, color: ColorRef | None = None) -> None:
        self._name = name
        if color is not None:
            self._color = color
        self._render()

    def _render(self) -> None:
        self.setPixmap(theme.pixmap(self._name, resolve_color(self._color), self._size))


class Badge(QLabel):
    """A small mono pill. `tone` is a key of `Palette.tones` (managers included)."""

    def __init__(
        self, text: str = "", tone: str = "neutral", parent: QWidget | None = None
    ) -> None:
        super().__init__(text, parent)
        self.setProperty("role", "badge")
        self.setProperty("tone", tone)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def set_tone(self, tone: str) -> None:
        set_prop(self, "tone", tone)

    def set_badge(self, text: str, tone: str) -> None:
        self.setText(text)
        self.set_tone(tone)


def manager_badge(manager: str | None, parent: QWidget | None = None) -> Badge:
    return Badge(manager or "unowned", manager_tone(manager), parent)


class Button(QPushButton):
    """A design-system button: variant is secondary | panel | primary | ghost | link.

    `icon` is drawn in the variant's text colour; `trailing=True` puts it after the text.
    """

    def __init__(
        self,
        text: str = "",
        variant: str = "secondary",
        *,
        icon: str | None = None,
        trailing: bool = False,
        small: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self.setProperty("variant", variant)
        if small:
            self.setProperty("small", True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._icon_name = icon
        if trailing:
            self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setIconSize(QSize(14, 14))
        theme_manager().changed.connect(self._render_icon)
        self._render_icon()

    def set_icon_name(self, name: str | None) -> None:
        self._icon_name = name
        self._render_icon()

    def _render_icon(self) -> None:
        if not self._icon_name:
            return
        p = palette()
        if not self.isEnabled():
            color = p.text_faint
        elif self.property("variant") == "primary":
            color = p.primary_text
        else:
            color = p.text_body
        self.setIcon(theme.icon(self._icon_name, color, 14))

    @override
    def changeEvent(self, e: QEvent) -> None:
        super().changeEvent(e)
        if e.type() == QEvent.Type.EnabledChange:
            self._render_icon()


class FilterCombo(QComboBox):
    """The filter dropdown from the toolbar: optional leading icon, chevron at the end."""

    def __init__(
        self,
        leading_icon: str | None = None,
        *,
        variant: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._leading = leading_icon
        if variant:
            self.setProperty("variant", variant)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    @override
    def paintEvent(self, e: QPaintEvent) -> None:
        painter = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        if self._leading:
            opt.currentIcon = theme.icon(self._leading, palette().text_body, 14)
            opt.iconSize = QSize(14, 14)
        painter.drawComplexControl(painter.style().ComplexControl.CC_ComboBox, opt)
        painter.drawControl(painter.style().ControlElement.CE_ComboBoxLabel, opt)

    @override
    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(hint.width() + (22 if self._leading else 0), hint.height())


class SearchField(QFrame):
    """Search box with a magnifier and a `/` hint. Pressing `/` in the window focuses it."""

    def __init__(
        self, placeholder: str, object_name: str = "search", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "search")
        self.edit = QLineEdit(self)
        self.edit.setObjectName(object_name)
        self.edit.setPlaceholderText(placeholder)
        self.edit.setClearButtonEnabled(True)
        layout = hbox(
            IconLabel("search", "text_muted", 15), self.edit, spacing=9, margins=(12, 0, 8, 0)
        )
        self.kbd = label("/", "kbd")
        layout.addWidget(self.kbd, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.setLayout(layout)
        self.edit.textChanged.connect(lambda t: self.kbd.setVisible(not t))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(40)

    def install_shortcut(self, scope: QWidget) -> None:
        """Make `/` focus this field while `scope` (the page) is visible."""
        shortcut = QShortcut(QKeySequence("/"), scope)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(lambda: (self.edit.setFocus(), self.edit.selectAll()))


class PageHeader(QWidget):
    """The 31px page title with optional actions on the right."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.title = label(title, "page-title")
        font = self.title.font()
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, -1)
        self.title.setFont(font)
        self._layout = hbox(self.title, None, spacing=12)
        self.setLayout(self._layout)
        self.setFixedHeight(40)

    def add_action(self, widget: QWidget) -> None:
        self._layout.addWidget(widget)


def frame(role: str, parent: QWidget | None = None) -> QFrame:
    f = QFrame(parent)
    f.setProperty("role", role)
    return f


def divider(role: str = "divider") -> QFrame:
    return frame(role)


class Tile(QFrame):
    """The square accent tile with an icon (36px in panels)."""

    def __init__(
        self, icon_name: str, size: int = 36, icon_size: int = 19, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "tile")
        self.setFixedSize(size, size)
        self.icon = IconLabel(icon_name, "accent", icon_size)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.icon, alignment=Qt.AlignmentFlag.AlignCenter)


class PanelHero(QWidget):
    """Tile + 19px title + muted subtitle: the top section of every inspector panel."""

    def __init__(self, icon_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.tile = Tile(icon_name)
        self.title = label("", "hero-title")
        self.subtitle = label("", "muted", wrap=True)
        text = QWidget()
        text.setLayout(vbox(self.title, self.subtitle, spacing=3))
        row = hbox(self.tile, text, spacing=10)
        row.setAlignment(self.tile, Qt.AlignmentFlag.AlignTop)
        self.setLayout(row)

    def set_text(self, title: str, subtitle: str = "") -> None:
        self.title.setText(title)
        self.subtitle.setText(subtitle)
        self.subtitle.setVisible(bool(subtitle))


class KeyValue(QWidget):
    """`label ............ value` row used in panels. `mono` styles the value as code."""

    def __init__(
        self, key: str, value: str = "", *, mono: bool = False, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.key = label(key, "kv-label")
        self.value = label(value, "kv-mono" if mono else "kv-value")
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setLayout(hbox(self.key, None, self.value, spacing=8))

    def set_value(self, value: str) -> None:
        self.value.setText(value)
        self.value.setToolTip(value if len(value) > 32 else "")


class Callout(QFrame):
    """Warm callout box with an icon, a title and body text."""

    def __init__(
        self,
        title: str = "",
        body: str = "",
        icon_name: str = "info",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "callout")
        self.icon = IconLabel(icon_name, "callout_icon", 14)
        self.title = label(title, "callout-title")
        self.body = label(body, "callout-body", wrap=True)
        layout = vbox(spacing=8, margins=(12, 13, 12, 13))
        layout.addLayout(hbox(self.icon, self.title, None, spacing=7))
        layout.addWidget(self.body)
        self.setLayout(layout)

    def set_text(self, title: str, body: str) -> None:
        self.title.setText(title)
        self.body.setText(body)


class NoteBar(QFrame):
    """Single-line note strip (icon + text), e.g. the migration safety note."""

    def __init__(
        self, text: str = "", icon_name: str = "info", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "note")
        self.text = label(text, "note", wrap=True)
        self.setLayout(
            hbox(
                IconLabel(icon_name, "callout_icon", 15),
                self.text,
                spacing=9,
                margins=(16, 14, 16, 14),
            )
        )

    def set_text(self, text: str) -> None:
        self.text.setText(text)


class CheckItem(QWidget):
    """Icon + text line for checklists. state: ok (check) | pending (clock) | fail (close)."""

    _ICONS: ClassVar[dict[str, tuple[str, ColorRef]]] = {
        "ok": ("check", lambda p: p.tone("success")[1]),
        "pending": ("clock", "callout_icon"),
        "fail": ("close", lambda p: p.tone("error")[1]),
    }

    def __init__(self, text: str, state: str = "ok", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        name, color = self._ICONS.get(state, self._ICONS["ok"])
        self.icon = IconLabel(name, color, 14)
        self.text = label(text, "body", wrap=True)
        self.text.setStyleSheet("font-size: 11px;")
        self.setLayout(hbox(self.icon, self.text, spacing=7))


class Panel(QFrame):
    """Inspector panel (318px column): header with icon, title and optional close button,
    then sections separated by dividers."""

    close_requested = Signal()

    def __init__(
        self, title: str, icon_name: str, *, closable: bool = False, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "panel")
        self._layout = vbox(spacing=0)
        self.setLayout(self._layout)
        self.title = label(title, "panel-title")
        self.header_icon = IconLabel(icon_name, "text_muted", 15)
        header = QWidget()
        header.setFixedHeight(53)
        header_layout = hbox(self.header_icon, self.title, None, spacing=8, margins=(18, 0, 18, 0))
        if closable:
            close = Button("", "ghost", icon="close")
            close.setObjectName("panel_close")
            close.setFixedSize(18, 18)
            close.setToolTip("Close")
            close.clicked.connect(self.close_requested)
            header_layout.addWidget(close)
        header.setLayout(header_layout)
        self._layout.addWidget(header)
        self._sections: list[QWidget] = []

    def add_section(self, *widgets: QWidget, spacing: int = 14) -> QWidget:
        """Append a divider and a padded section holding `widgets`; returns the section."""
        line = divider()
        section = QWidget()
        section.setLayout(vbox(*widgets, spacing=spacing, margins=(18, 21, 18, 21)))
        self._layout.addWidget(line)
        self._layout.addWidget(section)
        section.setProperty("_divider", line)
        self._sections.append(section)
        return section

    def set_section_visible(self, section: QWidget, visible: bool) -> None:
        section.setVisible(visible)
        line = section.property("_divider")
        if isinstance(line, QWidget):
            line.setVisible(visible)

    def finish(self) -> None:
        """Call after the last section so the panel hugs its content."""
        self._layout.addStretch(0)


class ToggleSwitch(QAbstractButton):
    """40x22 switch from the Settings screen."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(40, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        theme_manager().changed.connect(self.update)

    @override
    def paintEvent(self, e: QPaintEvent) -> None:
        p = palette()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        on = self.isChecked()
        from PySide6.QtGui import QColor

        painter.setBrush(QColor(p.primary if on else p.nav_active))
        painter.drawRoundedRect(QRectF(0, 0, 40, 22), 11, 11)
        painter.setBrush(QColor(p.primary_text if on else p.text_muted))
        x = 21 if on else 3
        painter.drawEllipse(QRectF(x, 3, 16, 16))

    @override
    def sizeHint(self) -> QSize:
        return QSize(40, 22)


class NavButton(QPushButton):
    """Sidebar entry: icon, label and an optional mono count."""

    def __init__(
        self,
        key: str,
        text: str,
        icon_name: str,
        *,
        small: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.key = key
        self.setObjectName(f"nav_{key}")
        self.setProperty("variant", "nav")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(text)
        self.icon_label = IconLabel(icon_name, self._icon_color, 15)
        self.text_label = label(text, "nav-label")
        if small:
            self.text_label.setProperty("small", True)
        self.count = label("", "nav-count")
        self.count.hide()
        self.setLayout(
            hbox(
                self.icon_label, self.text_label, None, self.count, spacing=9, margins=(8, 0, 8, 0)
            )
        )
        self.toggled.connect(self._on_toggled)

    def _icon_color(self, p: Palette) -> str:
        return p.text_strong if self.isChecked() else p.text_faint

    def _on_toggled(self, checked: bool) -> None:
        set_prop(self.text_label, "active", checked)
        self.icon_label.set_icon(self.icon_label._name)

    def set_count(self, value: int | None, *, accent: bool = False) -> None:
        self.count.setVisible(value is not None)
        self.count.setText("" if value is None else str(value))
        set_prop(self.count, "accent", accent and bool(value))


def machine_description() -> str:
    """The distribution name from /etc/os-release, e.g. "Ubuntu 24.04 LTS"."""
    import platform

    try:
        info = platform.freedesktop_os_release()
    except OSError:
        return platform.system() or "Unknown system"
    pretty = info.get("PRETTY_NAME") or ""
    short = " ".join(x for x in (info.get("NAME"), info.get("VERSION_ID")) if x)
    if pretty and (len(pretty) <= 22 or not short):
        return pretty
    return short or "Linux"


class Sidebar(QFrame):
    """Brand, machine card, workspace navigation and the Settings entry."""

    navigate = Signal(str)

    NAV = (
        ("installed", "Installed", "layers"),
        ("updates", "Updates", "up"),
        ("duplicates", "Duplicates", "copy"),
        ("migrate", "Migrate", "swap"),
        ("releases", "Releases", "tag"),
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setFixedWidth(224)
        layout = vbox(spacing=14, margins=(12, 14, 12, 14))
        self.setLayout(layout)

        mark = QFrame()
        mark.setObjectName("brand_mark")
        mark.setFixedSize(26, 26)
        mark_layout = QHBoxLayout(mark)
        mark_layout.setContentsMargins(5, 5, 5, 5)
        mark_layout.addWidget(IconLabel("box", "accent", 16))
        name = QLabel("overpkg")
        name.setObjectName("brand_name")
        brand = QWidget()
        brand.setLayout(hbox(mark, name, None, spacing=9, margins=(8, 9, 12, 9)))
        layout.addWidget(brand)

        machine = QFrame()
        machine.setObjectName("machine_card")
        title = QLabel("Local machine")
        title.setObjectName("machine_title")
        self.machine_detail = QLabel(machine_description())
        self.machine_detail.setObjectName("machine_detail")
        self.machine_detail.setToolTip(self.machine_detail.text())
        identity = QWidget()
        identity.setLayout(vbox(title, self.machine_detail, spacing=3))
        machine.setLayout(
            hbox(
                IconLabel("monitor", "text_muted", 17),
                identity,
                None,
                IconLabel("status-dot", "success", 6),
                spacing=9,
                margins=(9, 8, 9, 8),
            )
        )
        layout.addWidget(machine)

        views = QWidget()
        views_layout = vbox(spacing=3)
        section = QLabel("Workspace")
        section.setObjectName("nav_section")
        views_layout.addWidget(section)
        self.buttons: dict[str, NavButton] = {}
        for key, text, icon_name in self.NAV:
            button = NavButton(key, text, icon_name)
            views_layout.addWidget(button)
            self.buttons[key] = button
        views.setLayout(views_layout)
        layout.addWidget(views)
        layout.addStretch(1)

        line = QFrame()
        line.setObjectName("sidebar_divider")
        layout.addWidget(line)
        settings = NavButton("settings", "Settings", "settings", small=True)
        self.buttons["settings"] = settings
        layout.addWidget(settings)
        layout.setSpacing(14)

        for key, button in self.buttons.items():
            button.clicked.connect(lambda _=False, k=key: self._on_clicked(k))

    def _on_clicked(self, key: str) -> None:
        self.set_current(key)
        self.navigate.emit(key)

    def set_current(self, key: str) -> None:
        for k, button in self.buttons.items():
            button.setChecked(k == key)

    def set_count(self, key: str, value: int | None, *, accent: bool = False) -> None:
        self.buttons[key].set_count(value, accent=accent)


class ClickableFrame(QFrame):
    """A QFrame that emits `clicked` on a left-button release inside it."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    @override
    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.MouseButtonRelease:
            from PySide6.QtGui import QMouseEvent

            if (
                isinstance(e, QMouseEvent)
                and e.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(e.position().toPoint())
            ):
                self.clicked.emit()
                return True
        return super().event(e)


def clear_layout(layout: QBoxLayout) -> None:
    """Remove and delete every item of `layout` (widgets and nested layouts)."""
    while layout.count():
        item = layout.takeAt(0)
        if item is None:
            break
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        child = item.layout()
        if isinstance(child, QBoxLayout):
            clear_layout(child)
