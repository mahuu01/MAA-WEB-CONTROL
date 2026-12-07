"""Dynamic MaaCore config.json overlay for viewport-aware minitouch coordinate mapping."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

OVERLAY_DIR_NAME = "minitouch_overlay"
DEFAULT_PROXY_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "minitouch_viewport_proxy.py"


def _source_config_path(core_dir: Path) -> Path | None:
    for candidate in (
        core_dir / "cache" / "resource" / "config.json",
        core_dir / "resource" / "config.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def build_minitouch_overlay_config(
    base_config: dict[str, Any],
    *,
    proxy_script: Path,
    python_executable: str,
) -> dict[str, Any]:
    """Return a copy of config.json with General minitouch routed through the viewport proxy."""
    data = json.loads(json.dumps(base_config))
    connections = data.get("connection")
    if not isinstance(connections, list):
        return data

    proxy_cmd = (
        f"\"{python_executable}\" -u \"{proxy_script}\" "
        "\"[Adb]\" \"[AdbSerial]\" \"/data/local/tmp/[minitouchWorkingFile]\""
    )
    for entry in connections:
        if isinstance(entry, dict) and entry.get("configName") == "General":
            entry["orientation"] = "[Adb] -s [AdbSerial] shell echo 0"
            entry["callMinitouch"] = proxy_cmd
            break
    return data


def ensure_minitouch_overlay(
    core_dir: Path,
    user_dir: Path,
    *,
    proxy_script: Path | None = None,
    python_executable: str | None = None,
) -> Path | None:
    """Materialize a MaaCore incremental resource overlay under user_dir without mutating core_dir."""
    if os.environ.get("MAA_DISABLE_MINITOUCH_VIEWPORT_PROXY", "").strip().lower() in {"1", "true", "yes"}:
        return None

    source_path = _source_config_path(core_dir)
    if source_path is None:
        return None

    script_path = (proxy_script or DEFAULT_PROXY_SCRIPT).resolve()
    if not script_path.is_file():
        return None

    try:
        base_config = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(base_config, dict):
        return None

    py_exe = python_executable or sys.executable
    overlay_config = build_minitouch_overlay_config(
        base_config,
        proxy_script=script_path,
        python_executable=py_exe,
    )

    overlay_root = user_dir / OVERLAY_DIR_NAME
    target_path = overlay_root / "resource" / "config.json"
    rendered = json.dumps(overlay_config, ensure_ascii=False, indent=4) + "\n"

    try:
        if target_path.is_file() and target_path.read_text(encoding="utf-8") == rendered:
            return overlay_root
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_suffix(".json.tmp")
        tmp_path.write_text(rendered, encoding="utf-8")
        tmp_path.replace(target_path)
    except OSError:
        return None
    return overlay_root
