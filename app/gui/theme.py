from __future__ import annotations


def _detect_windows_dark_mode() -> bool:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _regtype = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(value) == 0
    except OSError:
        return False


def resolve_theme_mode(preference: str) -> str:
    pref = (preference or "system").lower()
    if pref in ("light", "dark"):
        return pref
    return "dark" if _detect_windows_dark_mode() else "light"


def build_stylesheet(preference: str = "system") -> str:
    mode = resolve_theme_mode(preference)
    if mode == "dark":
        c = {
            "bg": "#111827",
            "surface": "#1f2937",
            "surface_alt": "#162032",
            "border": "#374151",
            "text": "#f3f4f6",
            "muted": "#9ca3af",
            "accent": "#3b82f6",
            "accent_hover": "#2563eb",
            "accent_soft": "#1e3a5f",
            "ok_bg": "#064e3b",
            "ok_fg": "#6ee7b7",
            "info_bg": "#1e3a8a",
            "info_fg": "#93c5fd",
            "warn_bg": "#78350f",
            "warn_fg": "#fcd34d",
            "err_bg": "#7f1d1d",
            "err_fg": "#fca5a5",
            "sel_bg": "#1e3a5f",
        }
    else:
        c = {
            "bg": "#f8fafc",
            "surface": "#ffffff",
            "surface_alt": "#f1f5f9",
            "border": "#cbd5e1",
            "text": "#0f172a",
            "muted": "#475569",
            "accent": "#2563eb",
            "accent_hover": "#1d4ed8",
            "accent_soft": "#dbeafe",
            "ok_bg": "#dcfce7",
            "ok_fg": "#166534",
            "info_bg": "#dbeafe",
            "info_fg": "#1d4ed8",
            "warn_bg": "#fef3c7",
            "warn_fg": "#92400e",
            "err_bg": "#fee2e2",
            "err_fg": "#991b1b",
            "sel_bg": "#eff6ff",
        }

    return f"""
QWidget {{
    background-color: {c["bg"]};
    color: {c["text"]};
    font-family: "Segoe UI Variable Text", "Segoe UI", sans-serif;
    font-size: 13px;
}}
QDialog, QMainWindow {{
    background-color: {c["bg"]};
}}
QFrame#card, QGroupBox {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 10px;
}}
QGroupBox {{
    margin-top: 12px;
    padding-top: 10px;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: {c["muted"]};
}}
QLineEdit, QComboBox, QSpinBox, QTableWidget, QListWidget, QPlainTextEdit {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
    padding: 6px 10px;
    selection-background-color: {c["accent_soft"]};
    selection-color: {c["text"]};
}}
QLineEdit#searchInput {{
    font-size: 15px;
    padding: 10px 14px;
    border-radius: 10px;
    border: 1.5px solid {c["border"]};
}}
QLineEdit#searchInput:focus {{
    border-color: {c["accent"]};
}}
QListWidget::item {{
    background-color: {c["surface"]};
    border: 1px solid transparent;
    border-radius: 8px;
    margin: 2px 0;
    padding: 2px;
}}
QListWidget::item:selected {{
    background-color: {c["sel_bg"]};
    border: 1px solid {c["accent"]};
}}
QPushButton {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 7px;
    padding: 6px 12px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {c["surface_alt"]};
    border-color: {c["accent"]};
}}
QPushButton:disabled {{
    color: {c["muted"]};
    background-color: {c["surface_alt"]};
}}
QPushButton#primaryButton {{
    background-color: {c["accent"]};
    border-color: {c["accent"]};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#primaryButton:hover {{
    background-color: {c["accent_hover"]};
}}
QPushButton#dangerButton {{
    background-color: {c["err_bg"]};
    border-color: {c["err_fg"]};
    color: {c["err_fg"]};
    font-weight: 600;
}}
QPushButton#pillButton {{
    border-radius: 13px;
    padding: 4px 12px;
    font-size: 12px;
    background-color: {c["surface_alt"]};
}}
QPushButton#pillButton:checked {{
    background-color: {c["accent"]};
    border-color: {c["accent"]};
    color: #ffffff;
}}
QLabel#mutedLabel {{
    color: {c["muted"]};
    font-size: 12px;
}}
QLabel#sectionHeader {{
    color: {c["muted"]};
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.5px;
    padding: 4px 2px;
}}
QLabel[badgeTone="ok"] {{
    background-color: {c["ok_bg"]};
    color: {c["ok_fg"]};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 700;
}}
QLabel[badgeTone="info"] {{
    background-color: {c["info_bg"]};
    color: {c["info_fg"]};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 700;
}}
QLabel[badgeTone="warn"] {{
    background-color: {c["warn_bg"]};
    color: {c["warn_fg"]};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 700;
}}
QLabel[badgeTone="error"] {{
    background-color: {c["err_bg"]};
    color: {c["err_fg"]};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 700;
}}
QLabel[badgeTone="muted"] {{
    background-color: {c["surface_alt"]};
    color: {c["muted"]};
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 700;
}}
QFrame#bannerWarn {{
    background-color: {c["warn_bg"]};
    border: 1px solid {c["warn_fg"]};
    border-radius: 8px;
}}
QFrame#bannerWarn QLabel {{
    background: transparent;
    color: {c["warn_fg"]};
}}
QFrame#bannerInfo {{
    background-color: {c["info_bg"]};
    border: 1px solid {c["info_fg"]};
    border-radius: 8px;
}}
QFrame#bannerInfo QLabel {{
    background: transparent;
    color: {c["info_fg"]};
}}
QFrame#bannerError {{
    background-color: {c["err_bg"]};
    border: 1px solid {c["err_fg"]};
    border-radius: 8px;
}}
QFrame#bannerError QLabel {{
    background: transparent;
    color: {c["err_fg"]};
}}
QStatusBar {{
    background-color: {c["surface"]};
    border-top: 1px solid {c["border"]};
}}
QHeaderView::section {{
    background-color: {c["surface_alt"]};
    border: none;
    border-bottom: 1px solid {c["border"]};
    padding: 6px;
    font-weight: 600;
}}
QTabWidget::pane {{
    border: 1px solid {c["border"]};
    border-radius: 8px;
    background-color: {c["surface"]};
}}
QTabBar::tab {{
    padding: 7px 14px;
    border: 1px solid transparent;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}}
QTabBar::tab:selected {{
    background-color: {c["surface"]};
    border-color: {c["border"]};
    border-bottom-color: {c["surface"]};
    font-weight: 600;
}}
"""

