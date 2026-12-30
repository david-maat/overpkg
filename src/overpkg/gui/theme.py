# ruff: noqa: E501  (the stylesheet reads best with one rule per line)
"""Design tokens, the application stylesheet and recolourable SVG icons.

The palette values come from the overpkg Figma file (dark theme); the light theme mirrors
them. Widgets pick styles through Qt dynamic properties (`variant`, `role`, `tone`) so a
theme switch only has to re-apply one stylesheet; painted widgets and icons listen to
`theme_manager().changed`.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QObject, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFont, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

ICON_DIR = Path(__file__).with_name("icons")

SANS = ["Inter", "Noto Sans", "Cantarell", "DejaVu Sans"]
MONO = ["IBM Plex Mono", "JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono"]

type Tone = tuple[str, str]  # (background, foreground)


@dataclass(frozen=True, slots=True)
class Palette:
    name: str
    window: str
    sidebar: str
    sidebar_border: str
    surface: str  # cards, panels
    surface_alt: str  # nested cards (machine card, queued items, copies)
    surface_sunken: str  # tables, coming-soon cards
    border: str
    border_strong: str
    divider: str
    nav_active: str
    text_strong: str  # titles
    text: str  # row titles
    text_body: str  # button labels, values
    text_muted: str  # subtitles
    text_faint: str  # section labels
    accent: str  # brand box, accent icons
    accent_tile: str  # tile behind panel hero icon
    accent_text: str  # update versions, update counts
    success: str  # status dot, "already installed"
    button: str
    button_border: str
    button_hover: str
    panel_button: str
    panel_button_border: str
    primary: str
    primary_hover: str
    primary_text: str
    input: str
    input_border: str
    kbd: str
    table_header: str
    row_border: str
    row_selected: str
    row_hover: str
    checkbox: str
    checkbox_border: str
    callout: str
    callout_border: str
    callout_title: str
    callout_body: str
    callout_icon: str
    note: str
    note_border: str
    note_text: str
    group_border: str
    scrollbar: str
    tones: dict[str, Tone] = field(default_factory=dict)

    def tone(self, name: str) -> Tone:
        return self.tones.get(name, self.tones["neutral"])


MANAGERS = (
    "apt",
    "flatpak",
    "pipx",
    "pip",
    "brew",
    "npm",
    "cargo",
    "uv-tool",
    "snap",
    "go",
    "mise",
    "localbin",
)

DARK = Palette(
    name="dark",
    window="#090909",
    sidebar="#0e0e0e",
    sidebar_border="#202020",
    surface="#121212",
    surface_alt="#171717",
    surface_sunken="#101010",
    border="#272727",
    border_strong="#343434",
    divider="#282828",
    nav_active="#232323",
    text_strong="#f1f1f1",
    text="#ebebeb",
    text_body="#d6d6d6",
    text_muted="#a4a4a4",
    text_faint="#979797",
    accent="#e8ac86",
    accent_tile="#29231f",
    accent_text="#e7b491",
    success="#78ba9f",
    button="#151515",
    button_border="#2a2a2a",
    button_hover="#1c1c1c",
    panel_button="#191919",
    panel_button_border="#343434",
    primary="#e6e4e2",
    primary_hover="#f4f2f0",
    primary_text="#171717",
    input="#121212",
    input_border="#292929",
    kbd="#242424",
    table_header="#161616",
    row_border="#242424",
    row_selected="#1b1b1b",
    row_hover="#161616",
    checkbox="#141414",
    checkbox_border="#474747",
    callout="#211b16",
    callout_border="#372b22",
    callout_title="#e5c0a8",
    callout_body="#cdb9aa",
    callout_icon="#dbac8d",
    note="#161411",
    note_border="#32271e",
    note_text="#dbc5b6",
    group_border="#35312d",
    scrollbar="#2c2c2c",
    tones={
        "neutral": ("#262626", "#b9b9b9"),
        "count": ("#222222", "#b9b9b9"),
        "update": ("#34281f", "#e7b491"),
        "duplicate": ("#30263b", "#bfabe7"),
        "success": ("#23322b", "#acd4c1"),
        "active": ("#26382e", "#b6dac7"),
        "step": ("#252525", "#b5b5b5"),
        "step-active": ("#30251d", "#e8ba9e"),
        "error": ("#3a1f1f", "#f0a3a3"),
        "apt": ("#33231e", "#e7a692"),
        "flatpak": ("#202d40", "#9cbdeb"),
        "pipx": ("#2c2338", "#c3a7ea"),
        "pip": ("#2c2338", "#c3a7ea"),
        "brew": ("#342a1d", "#ebc28a"),
        "npm": ("#342025", "#f29b9b"),
        "cargo": ("#36261c", "#eab38b"),
        "uv-tool": ("#1d302c", "#93d3c5"),
        "snap": ("#26301d", "#b8d68f"),
        "go": ("#1b2d34", "#8fd0e2"),
        "mise": ("#33202f", "#e6a0d2"),
        "localbin": ("#262626", "#c4c4c4"),
    },
)

LIGHT = Palette(
    name="light",
    window="#f7f6f5",
    sidebar="#efeeec",
    sidebar_border="#e1dfdc",
    surface="#ffffff",
    surface_alt="#f6f5f3",
    surface_sunken="#fbfbfa",
    border="#e3e1de",
    border_strong="#d3d0cc",
    divider="#e7e5e2",
    nav_active="#e2e0dd",
    text_strong="#141414",
    text="#1c1c1c",
    text_body="#2b2b2b",
    text_muted="#6a6a6a",
    text_faint="#777777",
    accent="#c0703f",
    accent_tile="#f6e8de",
    accent_text="#a8582a",
    success="#3f9b74",
    button="#ffffff",
    button_border="#dcd9d5",
    button_hover="#f3f2f0",
    panel_button="#ffffff",
    panel_button_border="#d3d0cc",
    primary="#1d1d1d",
    primary_hover="#333333",
    primary_text="#f6f6f6",
    input="#ffffff",
    input_border="#dcd9d5",
    kbd="#efeeec",
    table_header="#f5f4f2",
    row_border="#ecebe8",
    row_selected="#f1efec",
    row_hover="#f7f6f4",
    checkbox="#ffffff",
    checkbox_border="#b9b6b2",
    callout="#fbf3ec",
    callout_border="#efdccd",
    callout_title="#8a4d27",
    callout_body="#6e5646",
    callout_icon="#b8703f",
    note="#fbf6f1",
    note_border="#efe1d5",
    note_text="#6e5646",
    group_border="#e6dcd2",
    scrollbar="#d3d0cc",
    tones={
        "neutral": ("#efeeec", "#555555"),
        "count": ("#efeeec", "#555555"),
        "update": ("#f8e9dc", "#9a5424"),
        "duplicate": ("#eee6f8", "#6a4aa3"),
        "success": ("#e2f2ea", "#2e7656"),
        "active": ("#e2f2ea", "#2e7656"),
        "step": ("#efeeec", "#555555"),
        "step-active": ("#f8e9dc", "#9a5424"),
        "error": ("#fbe4e4", "#a33a3a"),
        "apt": ("#f8e6df", "#9c4a2f"),
        "flatpak": ("#e3ecf8", "#33609c"),
        "pipx": ("#eee6f8", "#6a4aa3"),
        "pip": ("#eee6f8", "#6a4aa3"),
        "brew": ("#f8eedc", "#8a6020"),
        "npm": ("#f9e3e6", "#a13a45"),
        "cargo": ("#f8e9dc", "#9a5424"),
        "uv-tool": ("#dff2ee", "#2a7466"),
        "snap": ("#e8f2dc", "#4d7426"),
        "go": ("#ddf0f5", "#2a6e80"),
        "mise": ("#f6e1f0", "#93397a"),
        "localbin": ("#efeeec", "#555555"),
    },
)

THEMES = {"dark": DARK, "light": LIGHT}


def manager_tone(manager: str | None) -> str:
    """The badge tone for a manager id; unknown managers get the neutral tone."""
    return manager if manager in MANAGERS else "neutral"


# --- theme state ------------------------------------------------------------------------


class ThemeManager(QObject):
    """Holds the active palette and density; emits `changed` when either changes."""

    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.palette: Palette = DARK
        self.compact = False

    def set_palette(self, palette: Palette) -> None:
        if palette is not self.palette:
            self.palette = palette
            self.changed.emit()

    def set_compact(self, compact: bool) -> None:
        if compact != self.compact:
            self.compact = compact
            self.changed.emit()


@cache
def theme_manager() -> ThemeManager:
    return ThemeManager()


def palette() -> Palette:
    """The active palette."""
    return theme_manager().palette


def resolve_theme(choice: str) -> Palette:
    """Map a settings choice ("dark", "light", "system") to a palette."""
    if choice == "system":
        from PySide6.QtGui import QGuiApplication

        hints = QGuiApplication.styleHints() if QGuiApplication.instance() else None
        if hints is not None and hints.colorScheme() == Qt.ColorScheme.Light:
            return LIGHT
        return DARK
    return THEMES.get(choice, DARK)


# --- fonts ------------------------------------------------------------------------------


def sans_font(size: float = 12, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    font = QFont()
    font.setFamilies(SANS)
    font.setPointSizeF(size * 0.75)  # design px -> pt at 96 dpi
    font.setWeight(weight)
    return font


def mono_font(size: float = 11) -> QFont:
    font = QFont()
    font.setFamilies(MONO)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPointSizeF(size * 0.75)
    return font


# --- icons ------------------------------------------------------------------------------

_COLOR_ATTR = re.compile(r'(stroke|fill)="#[0-9A-Fa-f]{3,8}"')


@cache
def _svg_source(name: str) -> str:
    return (ICON_DIR / f"{name}.svg").read_text(encoding="utf-8")


@cache
def svg_data(name: str, color: str) -> bytes:
    """The icon's SVG with every stroke/fill colour replaced by `color`."""
    return _COLOR_ATTR.sub(lambda m: f'{m.group(1)}="{color}"', _svg_source(name)).encode()


def pixmap(name: str, color: str, size: int, ratio: float = 2.0) -> QPixmap:
    """Render icon `name` in `color` at `size` logical pixels."""
    renderer = QSvgRenderer(QByteArray(svg_data(name, color)))
    pm = QPixmap(QSize(round(size * ratio), round(size * ratio)))
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    renderer.render(painter, QRectF(0, 0, pm.width(), pm.height()))
    painter.end()
    pm.setDevicePixelRatio(ratio)
    return pm


def icon(name: str, color: str, size: int = 14) -> QIcon:
    return QIcon(pixmap(name, color, size))


@cache
def _icon_cache_dir() -> Path:
    path = Path(tempfile.gettempdir()) / f"overpkg-icons-{os.getuid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def icon_url(name: str, color: str) -> str:
    """A file path for the recoloured icon, for `image: url(...)` in the stylesheet."""
    target = _icon_cache_dir() / f"{name}-{color.lstrip('#')}.svg"
    data = svg_data(name, color)
    if not target.exists() or target.read_bytes() != data:
        target.write_bytes(data)
    return target.as_posix()


# --- stylesheet -------------------------------------------------------------------------


def _font_family(families: list[str]) -> str:
    return ", ".join(f'"{f}"' for f in families)


def stylesheet(p: Palette) -> str:
    """The window-wide stylesheet for palette `p`."""
    sans = _font_family(SANS)
    mono = _font_family(MONO)
    check = icon_url("check", p.primary_text)
    down = icon_url("down", p.text_body)

    tone_rules = "\n".join(
        f'QLabel[role="badge"][tone="{name}"] {{ background: {bg}; color: {fg}; }}'
        for name, (bg, fg) in p.tones.items()
    )

    return f"""
* {{ font-family: {sans}; }}
QMainWindow, QWidget#central, QStackedWidget#pages > QWidget, QScrollArea#page_scroll,
QScrollArea#page_scroll > QWidget > QWidget {{ background: {p.window}; color: {p.text}; }}
QWidget {{ color: {p.text}; font-size: 12px; }}
QToolTip {{ background: {p.surface_alt}; color: {p.text}; border: 1px solid {p.border_strong};
    padding: 4px 6px; border-radius: 4px; }}

/* --- sidebar --- */
QFrame#sidebar {{ background: {p.sidebar}; border: none; border-right: 1px solid {p.sidebar_border}; }}
QLabel#brand_name {{ color: {p.text_strong}; font-size: 16px; font-weight: 600; }}
QFrame#brand_mark {{ background: {p.accent_tile}; border-radius: 6px; }}
QFrame#machine_card {{ background: {p.surface_alt}; border: 1px solid {p.border};
    border-radius: 7px; }}
QLabel#machine_title {{ color: {p.text}; font-size: 12px; font-weight: 500; }}
QLabel#machine_detail {{ color: {p.text_faint}; font-size: 10px; font-family: {mono}; }}
QLabel#nav_section {{ color: {p.text_faint}; font-size: 11px; font-weight: 500; padding: 7px 8px; }}
QFrame#sidebar_divider {{ background: {p.sidebar_border}; max-height: 1px; min-height: 1px; }}
QPushButton[variant="nav"] {{ background: transparent; border: none; border-radius: 6px;
    min-height: 34px; max-height: 34px; text-align: left; padding: 0; }}
QPushButton[variant="nav"]:hover {{ background: {p.button_hover}; }}
QPushButton[variant="nav"]:checked {{ background: {p.nav_active}; }}
QLabel[role="nav-label"] {{ color: {p.text_body}; font-size: 13px; background: transparent; }}
QLabel[role="nav-label"][active="true"] {{ color: {p.text_strong}; font-weight: 500; }}
QLabel[role="nav-label"][small="true"] {{ font-size: 12px; }}
QLabel[role="nav-count"] {{ color: {p.text_muted}; font-size: 11px; font-family: {mono};
    background: transparent; }}
QLabel[role="nav-count"][accent="true"] {{ color: {p.accent_text}; }}

/* --- text roles --- */
QLabel[role="page-title"] {{ color: {p.text_strong}; font-size: 31px; font-weight: 600; }}
QLabel[role="meta"] {{ color: {p.text_muted}; font-size: 11px; font-family: {mono}; }}
QLabel[role="muted"] {{ color: {p.text_muted}; font-size: 11px; }}
QLabel[role="body"] {{ color: {p.text_body}; font-size: 12px; }}
QLabel[role="card-title"] {{ color: {p.text}; font-size: 14px; font-weight: 600; }}
QLabel[role="row-title"] {{ color: {p.text}; font-size: 13px; font-weight: 500; }}
QLabel[role="row-subtitle"] {{ color: {p.text_muted}; font-size: 11px; }}
QLabel[role="mono"] {{ color: {p.text_body}; font-size: 11px; font-family: {mono}; }}
QLabel[role="mono-muted"] {{ color: {p.text_muted}; font-size: 11px; font-family: {mono}; }}
QLabel[role="mono-accent"] {{ color: {p.accent_text}; font-size: 11px; font-family: {mono}; }}
QLabel[role="success"] {{ color: {p.tone("success")[1]}; font-size: 11px; }}
QLabel[role="panel-title"] {{ color: {p.text_body}; font-size: 12px; font-weight: 500; }}
QLabel[role="hero-title"] {{ color: {p.text_strong}; font-size: 19px; font-weight: 600; }}
QLabel[role="kv-label"] {{ color: {p.text_muted}; font-size: 12px; }}
QLabel[role="kv-value"] {{ color: {p.text_body}; font-size: 12px; font-weight: 500; }}
QLabel[role="kv-mono"] {{ color: {p.text_body}; font-size: 11px; font-family: {mono}; }}
QLabel[role="section-label"] {{ color: {p.text_muted}; font-size: 10px; font-family: {mono}; }}
QLabel[role="callout-title"] {{ color: {p.callout_title}; font-size: 12px; font-weight: 500; }}
QLabel[role="callout-body"] {{ color: {p.callout_body}; font-size: 11px; }}
QLabel[role="note"] {{ color: {p.note_text}; font-size: 12px; }}
QLabel[role="setting-title"] {{ color: {p.text}; font-size: 15px; font-weight: 500; }}
QLabel[role="setting-body"] {{ color: {p.text_muted}; font-size: 13px; }}
QLabel[role="setting-section"] {{ color: {p.text}; font-size: 15px; font-weight: 600; }}
QLabel[role="disabled-title"] {{ color: {p.text_faint}; font-size: 15px; font-weight: 500; }}
QLabel[role="kbd"] {{ background: {p.kbd}; color: {p.text_muted}; font-size: 11px;
    font-family: {mono}; border-radius: 5px; padding: 3px 7px; }}
QLabel[role="badge"] {{ font-size: 11px; font-family: {mono}; border-radius: 5px;
    padding: 3px 7px; }}
{tone_rules}

/* --- surfaces --- */
QFrame[role="card"] {{ background: {p.surface}; border: 1px solid {p.border}; border-radius: 8px; }}
QFrame[role="panel"] {{ background: {p.surface}; border: 1px solid {p.border}; border-radius: 10px; }}
QFrame[role="subcard"] {{ background: {p.surface_alt}; border: 1px solid {p.border};
    border-radius: 7px; }}
QFrame[role="sunken"] {{ background: {p.surface_sunken}; border: 1px solid {p.border};
    border-radius: 8px; }}
QFrame[role="group"] {{ background: {p.surface}; border: 1px solid {p.group_border};
    border-radius: 8px; }}
QFrame[role="group"][selected="true"] {{ border: 1px solid {p.accent}; }}
QFrame[role="tile"] {{ background: {p.accent_tile}; border: none; border-radius: 7px; }}
QFrame[role="callout"] {{ background: {p.callout}; border: 1px solid {p.callout_border};
    border-radius: 7px; }}
QFrame[role="note"] {{ background: {p.note}; border: 1px solid {p.note_border}; border-radius: 7px; }}
QFrame[role="divider"] {{ background: {p.divider}; border: none; min-height: 1px; max-height: 1px; }}
QFrame[role="row-divider"] {{ background: {p.row_border}; border: none; min-height: 1px;
    max-height: 1px; }}
QFrame[role="card"] QLabel, QFrame[role="panel"] QLabel, QFrame[role="subcard"] QLabel,
QFrame[role="group"] QLabel, QFrame[role="callout"] QLabel, QFrame[role="note"] QLabel,
QFrame[role="sunken"] QLabel, QFrame#machine_card QLabel {{ border: none; }}
QFrame[role="card"] QLabel:!enabled {{ color: {p.text_faint}; }}

/* --- buttons --- */
QPushButton {{ font-size: 12px; font-weight: 500; border-radius: 6px; padding: 0 12px; }}
QPushButton[variant="secondary"] {{ background: {p.button}; color: {p.text_body};
    border: 1px solid {p.button_border}; min-height: 38px; }}
QPushButton[variant="secondary"][small="true"] {{ min-height: 27px; max-height: 29px; padding: 0 10px; }}
QPushButton[variant="secondary"]:hover {{ background: {p.button_hover}; }}
QPushButton[variant="panel"] {{ background: {p.panel_button}; color: {p.text_body};
    border: 1px solid {p.panel_button_border}; min-height: 40px; }}
QPushButton[variant="panel"]:hover {{ background: {p.button_hover}; }}
QPushButton[variant="primary"] {{ background: {p.primary}; color: {p.primary_text}; border: none;
    min-height: 42px; }}
QPushButton[variant="primary"]:hover {{ background: {p.primary_hover}; }}
QPushButton[variant="ghost"] {{ background: transparent; border: none; padding: 0;
    min-height: 0; color: {p.text_muted}; }}
QPushButton[variant="ghost"]:hover {{ color: {p.text}; }}
QPushButton[variant="link"] {{ background: transparent; border: none; padding: 0;
    min-height: 0; color: {p.text_muted}; font-family: {mono}; font-size: 11px; font-weight: 400; }}
QPushButton[variant="link"]:hover {{ color: {p.text}; }}
QPushButton:disabled {{ color: {p.text_faint}; }}
QPushButton[variant="primary"]:disabled {{ background: {p.nav_active}; color: {p.text_faint}; }}

/* --- inputs --- */
QFrame[role="search"] {{ background: {p.input}; border: 1px solid {p.input_border};
    border-radius: 6px; min-height: 38px; max-height: 40px; }}
QFrame[role="search"] QLineEdit {{ background: transparent; border: none; color: {p.text};
    font-size: 12px; selection-background-color: {p.nav_active}; padding: 0; }}
QLineEdit {{ background: {p.input}; border: 1px solid {p.input_border}; border-radius: 6px;
    color: {p.text}; padding: 6px 10px; }}
QComboBox {{ background: {p.button}; color: {p.text_body}; border: 1px solid {p.button_border};
    border-radius: 6px; min-height: 38px; padding: 0 12px; font-size: 12px; font-weight: 500; }}
QComboBox:hover {{ background: {p.button_hover}; }}
QComboBox[variant="select"] {{ background: {p.panel_button}; border: 1px solid {p.panel_button_border};
    min-height: 40px; }}
QComboBox:disabled {{ color: {p.text_faint}; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox::down-arrow {{ image: url("{down}"); width: 13px; height: 13px; }}
QComboBox QAbstractItemView {{ background: {p.surface_alt}; color: {p.text};
    border: 1px solid {p.border_strong}; selection-background-color: {p.nav_active};
    selection-color: {p.text_strong}; outline: none; padding: 4px; }}

QCheckBox {{ color: {p.text_body}; spacing: 8px; }}
QCheckBox::indicator, QTableView::indicator {{ width: 13px; height: 13px;
    border: 1px solid {p.checkbox_border}; border-radius: 4px; background: {p.checkbox}; }}
QCheckBox::indicator:checked, QTableView::indicator:checked {{ background: {p.primary};
    border-color: {p.primary}; image: url("{check}"); }}

/* --- tables, trees, logs --- */
QTableView, QTreeView, QListView {{ background: {p.surface_sunken}; color: {p.text};
    border: 1px solid {p.border}; border-radius: 8px; gridline-color: transparent;
    selection-background-color: {p.row_selected}; selection-color: {p.text};
    alternate-background-color: {p.surface_sunken}; outline: none; }}
QTableView::item, QTreeView::item {{ border: none; border-bottom: 1px solid {p.row_border};
    padding: 0 8px; }}
QTableView::item:selected, QTreeView::item:selected {{ background: {p.row_selected}; }}
QTableView::item:hover, QTreeView::item:hover {{ background: {p.row_hover}; }}
QHeaderView {{ background: {p.table_header}; border: none; border-top-left-radius: 8px;
    border-top-right-radius: 8px; }}
QHeaderView::section {{ background: {p.table_header}; color: {p.text_muted}; border: none;
    border-bottom: 1px solid {p.row_border}; padding: 0 8px 0 0; min-height: 40px; font-size: 11px;
    font-weight: 500; }}
QHeaderView::up-arrow, QHeaderView::down-arrow {{ width: 0; height: 0; }}
QTableCornerButton::section {{ background: {p.table_header}; border: none; }}
QPlainTextEdit, QTextBrowser {{ background: {p.surface_sunken}; color: {p.text_body}; border: 1px solid {p.border};
    border-radius: 8px; font-family: {mono}; font-size: 11px; padding: 8px;
    selection-background-color: {p.nav_active}; }}
QTextBrowser#changelog {{ background: transparent; border: none; padding: 0; font-family: {sans};
    font-size: 12px; }}

/* --- scrolling --- */
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background: {p.scrollbar}; border-radius: 3px; min-height: 24px; min-width: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* --- status bar and dialogs --- */
QStatusBar {{ background: {p.sidebar}; color: {p.text_muted}; border-top: 1px solid {p.sidebar_border};
    font-size: 11px; font-family: {mono}; }}
QStatusBar::item {{ border: none; }}
QDialog {{ background: {p.window}; color: {p.text}; }}
QDialog QLabel {{ color: {p.text_body}; }}
QDialogButtonBox QPushButton {{ background: {p.button}; color: {p.text_body};
    border: 1px solid {p.button_border}; min-height: 34px; min-width: 80px; }}
QDialogButtonBox QPushButton:default {{ background: {p.primary}; color: {p.primary_text}; border: none; }}
QDialogButtonBox QPushButton:disabled {{ background: {p.nav_active}; color: {p.text_faint}; }}
QMessageBox {{ background: {p.window}; }}
"""
