"""Settings page: theme, table density and scan-on-launch, stored with QSettings."""

from __future__ import annotations

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtWidgets import QComboBox, QFrame, QSizePolicy, QVBoxLayout, QWidget

from overpkg.gui.widgets import (
    Badge,
    FilterCombo,
    PageHeader,
    ToggleSwitch,
    divider,
    frame,
    hbox,
    label,
    vbox,
)

THEME_CHOICES = (("Dark", "dark"), ("Light", "light"), ("System", "system"))
DENSITY_CHOICES = (("Comfortable", "comfortable"), ("Compact", "compact"))


def app_settings() -> QSettings:
    """The user's overpkg settings (an INI file under the XDG config directory)."""
    return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "overpkg", "overpkg")


def _bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("1", "true", "yes")


class SettingsPage(QWidget):
    theme_changed = Signal(str)  # "dark" | "light" | "system"
    density_changed = Signal(bool)  # True when compact

    def __init__(self, settings: QSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings

        self.theme_combo = self._select("theme_combo", THEME_CHOICES, self.theme)
        self.density_combo = self._select(
            "density_combo", DENSITY_CHOICES, "compact" if self.compact else "comfortable"
        )
        self.scan_switch = ToggleSwitch()
        self.scan_switch.setObjectName("scan_switch")
        self.scan_switch.setChecked(self.scan_on_launch)
        self.scan_switch.setAccessibleName("Scan on launch")

        appearance = self._card(
            "Appearance",
            self._row("Theme", "Choose the color theme for the workspace.", self.theme_combo),
            self._row(
                "Table density",
                "Adjust row spacing in package and update lists.",
                self.density_combo,
            ),
        )
        inventory = self._card(
            "Inventory",
            self._row(
                "Scan on launch",
                "Refresh installed packages when you open overpkg.",
                self.scan_switch,
            ),
        )
        soon = frame("sunken")
        soon.setFixedHeight(84)
        soon.setLayout(
            hbox(
                label("Machine config", "disabled-title"),
                None,
                Badge("Coming soon", "count"),
                spacing=12,
                margins=(24, 0, 24, 0),
            )
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 28, 28, 24)
        layout.setSpacing(24)
        layout.addWidget(PageHeader("Settings"))
        layout.addWidget(appearance)
        layout.addWidget(inventory)
        layout.addWidget(soon)
        layout.addStretch(1)

        self.theme_combo.currentIndexChanged.connect(self._on_theme)
        self.density_combo.currentIndexChanged.connect(self._on_density)
        self.scan_switch.toggled.connect(self._on_scan)

    # --- stored values ------------------------------------------------------------------

    @property
    def theme(self) -> str:
        value = str(self.settings.value("appearance/theme", "dark"))
        return value if value in {v for _, v in THEME_CHOICES} else "dark"

    @property
    def compact(self) -> bool:
        return str(self.settings.value("appearance/density", "comfortable")) == "compact"

    @property
    def scan_on_launch(self) -> bool:
        return _bool(self.settings.value("inventory/scan_on_launch"), True)

    # --- building blocks ----------------------------------------------------------------

    def _select(self, name: str, choices: tuple[tuple[str, str], ...], current: str) -> QComboBox:
        combo = FilterCombo(variant="select")
        combo.setObjectName(name)
        for text, value in choices:
            combo.addItem(text, value)
        combo.setCurrentIndex(max(combo.findData(current), 0))
        combo.setFixedWidth(202)
        return combo

    def _row(self, title: str, body: str, control: QWidget) -> QWidget:
        row = QWidget()
        row.setFixedHeight(96)
        text = QWidget()
        text.setLayout(vbox(label(title, "setting-title"), label(body, "setting-body"), spacing=6))
        text.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout = hbox(text, None, control, spacing=18, margins=(24, 0, 24, 0))
        layout.setAlignment(text, Qt.AlignmentFlag.AlignVCenter)
        row.setLayout(layout)
        return row

    def _card(self, title: str, *rows: QWidget) -> QFrame:
        card = frame("card")
        layout = vbox(spacing=0)
        heading = QWidget()
        heading.setFixedHeight(56)
        heading.setLayout(hbox(label(title, "setting-section"), None, margins=(24, 0, 24, 0)))
        layout.addWidget(heading)
        for row in rows:
            layout.addWidget(divider())
            layout.addWidget(row)
        card.setLayout(layout)
        return card

    # --- changes ------------------------------------------------------------------------

    def _on_theme(self, _index: int) -> None:
        value = str(self.theme_combo.currentData())
        self.settings.setValue("appearance/theme", value)
        self.theme_changed.emit(value)

    def _on_density(self, _index: int) -> None:
        compact = self.density_combo.currentData() == "compact"
        self.settings.setValue("appearance/density", "compact" if compact else "comfortable")
        self.density_changed.emit(compact)

    def _on_scan(self, checked: bool) -> None:
        self.settings.setValue("inventory/scan_on_launch", checked)
