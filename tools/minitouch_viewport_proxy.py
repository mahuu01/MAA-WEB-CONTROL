#!/usr/bin/env python3
"""Host-side minitouch proxy that compensates for Android display orientation and wm size letterboxing.

MaaCore queries `dumpsys input | grep SurfaceOrientation` (removed on Android 11+) and assumes
minitouch hardware axes map 1:1 to the full logical screen. On devices with `wm size` override
(e.g. 1080x1920 letterboxed inside 1080x2400 with 240px black bars on each side), raw minitouch
coordinates miss buttons near the edges or fall outside the active viewport entirely.

This proxy advertises the logical landscape canvas (e.g. 1920x1080) to MaaCore (paired with
orientation=0 in config.json) and maps incoming logical (x, y) events into the exact physical
evdev coordinates expected by Android TouchInputMapper, using live `dumpsys input` Viewport data.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import signal
import subprocess
import sys
import threading
import time
from typing import TextIO

_VIEWPORT_RE = re.compile(
    r"Viewport\s+INTERNAL:.*?displayId=(\d+).*?"
    r"orientation=(\d+).*?"
    r"logicalFrame=\[(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\].*?"
    r"physicalFrame=\[(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\].*?"
    r"deviceSize=\[(\d+),\s*(\d+)\]"
    r"(?:.*?isActive=\[(\d+)\])?"
)
_SURFACE_ORIENTATION_RE = re.compile(r"SurfaceOrientation:\s*(\d+)")
_HEADER_PROPS_RE = re.compile(r"^\^\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$")
_TOUCH_CMD_RE = re.compile(r"^([dm])\s+(\d+)\s+(-?\d+)\s+(-?\d+)\s+(\d+)(.*)$")


@dataclass(frozen=True)
class DisplayViewport:
    orientation: int
    logical_frame: tuple[int, int, int, int]
    physical_frame: tuple[int, int, int, int]
    device_size: tuple[int, int]

    @property
    def logical_width(self) -> int:
        return max(1, self.logical_frame[2] - self.logical_frame[0])

    @property
    def logical_height(self) -> int:
        return max(1, self.logical_frame[3] - self.logical_frame[1])

    @property
    def landscape_width(self) -> int:
        return max(self.logical_width, self.logical_height)

    @property
    def landscape_height(self) -> int:
        return min(self.logical_width, self.logical_height)

    def map_logical_to_raw(self, lx: int, ly: int, raw_max_x: int, raw_max_y: int) -> tuple[int, int]:
        l0, l1, l2, l3 = self.logical_frame
        p0, p1, p2, p3 = self.physical_frame
        dev_w, dev_h = self.device_size
        lw = max(1, l2 - l0)
        lh = max(1, l3 - l1)
        pw = max(1, p2 - p0)
        ph = max(1, p3 - p1)

        px = p0 + (lx - l0) * pw / lw
        py = p1 + (ly - l1) * ph / lh

        ori = self.orientation % 4
        if ori == 0:
            nat_w, nat_h = dev_w, dev_h
            nx, ny = px, py
        elif ori == 1:
            nat_w, nat_h = dev_h, dev_w
            nx, ny = dev_h - py, px
        elif ori == 2:
            nat_w, nat_h = dev_w, dev_h
            nx, ny = dev_w - px, dev_h - py
        else:  # ori == 3
            nat_w, nat_h = dev_h, dev_w
            nx, ny = py, dev_w - px

        nat_w = max(1, nat_w)
        nat_h = max(1, nat_h)
        raw_x = int(round(nx * (raw_max_x + 1) / nat_w))
        raw_y = int(round(ny * (raw_max_y + 1) / nat_h))
        raw_x = max(0, min(raw_max_x, raw_x))
        raw_y = max(0, min(raw_max_y, raw_y))
        return raw_x, raw_y


def parse_viewport_from_dumpsys(text: str) -> DisplayViewport | None:
    best: DisplayViewport | None = None
    best_rank = -1
    for line in text.splitlines():
        m = _VIEWPORT_RE.search(line)
        if not m:
            continue
        display_id = int(m.group(1))
        orientation = int(m.group(2))
        logical = (int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6)))
        physical = (int(m.group(7)), int(m.group(8)), int(m.group(9)), int(m.group(10)))
        dev_size = (int(m.group(11)), int(m.group(12)))
        is_active = m.group(13) == "1"
        rank = (2 if display_id == 0 else 0) + (1 if is_active else 0)
        if rank > best_rank:
            best_rank = rank
            best = DisplayViewport(
                orientation=orientation,
                logical_frame=logical,
                physical_frame=physical,
                device_size=dev_size,
            )
    return best


def parse_legacy_orientation(text: str) -> int | None:
    m = _SURFACE_ORIENTATION_RE.search(text)
    return int(m.group(1)) % 4 if m else None


def query_dumpsys_input(adb_path: str, adb_serial: str, timeout: float = 5.0) -> str:
    try:
        proc = subprocess.run(
            [adb_path, "-s", adb_serial, "shell", "dumpsys input"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


class TouchMapper:
    def __init__(
        self,
        viewport: DisplayViewport | None,
        raw_max_x: int,
        raw_max_y: int,
        legacy_orientation: int = 0,
    ) -> None:
        self.viewport = viewport
        self.raw_max_x = raw_max_x
        self.raw_max_y = raw_max_y
        self.legacy_orientation = legacy_orientation % 4

    def advertised_size(self) -> tuple[int, int]:
        if self.viewport is not None:
            return self.viewport.landscape_width, self.viewport.landscape_height
        return self.raw_max_x, self.raw_max_y

    def map_point(self, x: int, y: int) -> tuple[int, int]:
        if self.viewport is not None:
            return self.viewport.map_logical_to_raw(x, y, self.raw_max_x, self.raw_max_y)
        ori = self.legacy_orientation
        if ori == 0:
            nx, ny = x, y
        elif ori == 1:
            nx, ny = self.raw_max_x - y, x
        elif ori == 2:
            nx, ny = self.raw_max_x - x, self.raw_max_y - y
        else:
            nx, ny = y, self.raw_max_y - x
        return max(0, min(self.raw_max_x, nx)), max(0, min(self.raw_max_y, ny))

    def transform_command_line(self, line: str) -> str:
        stripped = line.rstrip("\r\n")
        ending = line[len(stripped):] or "\n"
        m = _TOUCH_CMD_RE.match(stripped)
        if not m:
            return line
        cmd, contact, x_str, y_str, pressure, rest = m.groups()
        rx, ry = self.map_point(int(x_str), int(y_str))
        return f"{cmd} {contact} {rx} {ry} {pressure}{rest}{ending}"


def _forward_stream(src: TextIO, dst: TextIO) -> None:
    try:
        while True:
            line = src.readline()
            if not line:
                break
            dst.write(line)
            dst.flush()
    except (OSError, ValueError):
        pass


def run_proxy(adb_path: str, adb_serial: str, remote_minitouch_path: str) -> int:
    dumpsys_text = query_dumpsys_input(adb_path, adb_serial)
    viewport = parse_viewport_from_dumpsys(dumpsys_text)
    legacy_ori = parse_legacy_orientation(dumpsys_text) or 0

    proc = subprocess.Popen(
        [adb_path, "-s", adb_serial, "shell", f"\"{remote_minitouch_path}\" -i"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    def _cleanup(graceful: bool = True) -> None:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None and graceful:
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()

    signal.signal(signal.SIGTERM, lambda *a: (_cleanup(graceful=False), sys.exit(0)))
    signal.signal(signal.SIGINT, lambda *a: (_cleanup(graceful=False), sys.exit(0)))

    assert proc.stdout is not None and proc.stdin is not None and proc.stderr is not None

    mapper_holder: dict[str, TouchMapper | None] = {"mapper": None}
    banner_ready = threading.Event()

    def _pump(src: TextIO, dst: TextIO) -> None:
        try:
            while True:
                line = src.readline()
                if not line:
                    break
                m = _HEADER_PROPS_RE.match(line.strip())
                if m:
                    contacts, raw_max_x, raw_max_y, max_pressure = (int(g) for g in m.groups())
                    mapper = TouchMapper(viewport, raw_max_x, raw_max_y, legacy_orientation=legacy_ori)
                    mapper_holder["mapper"] = mapper
                    adv_w, adv_h = mapper.advertised_size()
                    dst.write(f"^ {contacts} {adv_w} {adv_h} {max_pressure}\n")
                    dst.flush()
                    continue
                dst.write(line)
                dst.flush()
                if line.startswith("$"):
                    banner_ready.set()
        except (OSError, ValueError):
            pass
        finally:
            if mapper_holder["mapper"] is not None:
                banner_ready.set()

    stdout_thread = threading.Thread(target=_pump, args=(proc.stdout, sys.stdout), daemon=True)
    stderr_thread = threading.Thread(target=_pump, args=(proc.stderr, sys.stderr), daemon=True)
    stdout_thread.start()
    stderr_thread.start()

    banner_ready.wait(timeout=3.0)

    last_refresh = time.monotonic()
    try:
        while True:
            cmd_line = sys.stdin.readline()
            if not cmd_line:
                break
            mapper = mapper_holder["mapper"]
            if mapper is not None:
                # If connected while phone was still in portrait (before game launched), refresh once game rotates.
                if (
                    mapper.viewport is not None
                    and mapper.viewport.orientation in (0, 2)
                    and cmd_line.startswith("d ")
                    and (time.monotonic() - last_refresh) >= 2.0
                ):
                    last_refresh = time.monotonic()
                    refreshed = parse_viewport_from_dumpsys(query_dumpsys_input(adb_path, adb_serial, timeout=2.0))
                    if refreshed is not None:
                        mapper.viewport = refreshed
                out_line = mapper.transform_command_line(cmd_line)
            else:
                out_line = cmd_line
            proc.stdin.write(out_line)
            proc.stdin.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        _cleanup()
    return proc.returncode or 0


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        sys.stderr.write("Usage: minitouch_viewport_proxy.py <adb_path> <adb_serial> <remote_minitouch_path>\n")
        return 2
    return run_proxy(argv[1], argv[2], argv[3])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
