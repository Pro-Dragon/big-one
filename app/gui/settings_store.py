from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import tempfile

VALID_THEMES = ("system", "light", "dark")
VALID_LIMITS = (5, 10, 20, 50)
VALID_CLOSE_BEHAVIORS = ("close", "tray")


@dataclass
class GuiSettings:
    """User preferences stored separately from ``search.db``."""

    theme: str = "system"
    default_limit: int = 10
    close_behavior: str = "close"  # "close" (daemon keeps running) or "tray"
    auto_start_daemon: bool = True
    window_width: int = 980
    window_height: int = 680
    window_x: int | None = None
    window_y: int | None = None
    last_db_path: str | None = None

    def normalized(self) -> GuiSettings:
        theme = self.theme if self.theme in VALID_THEMES else "system"
        limit = self.default_limit if self.default_limit in VALID_LIMITS else 10
        close_behavior = (
            self.close_behavior
            if self.close_behavior in VALID_CLOSE_BEHAVIORS
            else "close"
        )
        width = max(720, min(3840, int(self.window_width or 980)))
        height = max(480, min(2160, int(self.window_height or 680)))
        return GuiSettings(
            theme=theme,
            default_limit=limit,
            close_behavior=close_behavior,
            auto_start_daemon=bool(self.auto_start_daemon),
            window_width=width,
            window_height=height,
            window_x=int(self.window_x) if self.window_x is not None else None,
            window_y=int(self.window_y) if self.window_y is not None else None,
            last_db_path=str(self.last_db_path) if self.last_db_path else None,
        )


def default_settings_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "BigOne" / "gui_settings.json"
    return Path.home() / ".bigone" / "gui_settings.json"


def load_settings(path: Path | None = None) -> GuiSettings:
    target = Path(path) if path is not None else default_settings_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return GuiSettings()
        return GuiSettings(
            theme=str(raw.get("theme", "system")),
            default_limit=int(raw.get("default_limit", 10)),
            close_behavior=str(raw.get("close_behavior", "close")),
            auto_start_daemon=bool(raw.get("auto_start_daemon", True)),
            window_width=int(raw.get("window_width", 980)),
            window_height=int(raw.get("window_height", 680)),
            window_x=int(raw["window_x"]) if raw.get("window_x") is not None else None,
            window_y=int(raw["window_y"]) if raw.get("window_y") is not None else None,
            last_db_path=str(raw["last_db_path"]) if raw.get("last_db_path") else None,
        ).normalized()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return GuiSettings()


def save_settings(settings: GuiSettings, path: Path | None = None) -> Path:
    target = Path(path) if path is not None else default_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = settings.normalized()
    payload = json.dumps(asdict(normalized), indent=2)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".gui_settings_",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target

