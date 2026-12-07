from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from app.minitouch_overlay import ensure_minitouch_overlay
from tools.minitouch_viewport_proxy import (
    DisplayViewport,
    TouchMapper,
    parse_legacy_orientation,
    parse_viewport_from_dumpsys,
)

ONEPLUS_8T_DUMPSYS = """
  Viewports:
    Viewport INTERNAL: displayId=0, uniqueId=local:4630946950956839809, port=129, orientation=1, logicalFrame=[0, 0, 1920, 1080], physicalFrame=[240, 0, 2160, 1080], deviceSize=[2400, 1080], isActive=[1]
"""


class MinitouchViewportProxyTests(unittest.TestCase):
    def test_parse_oneplus_8t_viewport_and_map_points(self) -> None:
        vp = parse_viewport_from_dumpsys(ONEPLUS_8T_DUMPSYS)
        self.assertIsNotNone(vp)
        assert vp is not None
        self.assertEqual(vp.orientation, 1)
        self.assertEqual((vp.landscape_width, vp.landscape_height), (1920, 1080))

        mapper = TouchMapper(vp, raw_max_x=1078, raw_max_y=2398)
        self.assertEqual(mapper.advertised_size(), (1920, 1080))

        # Empirically verified against `adb shell input tap 1560 180` -> (900, 1800)
        rx, ry = mapper.map_point(1560, 180)
        self.assertAlmostEqual(rx, 899, delta=1)
        self.assertAlmostEqual(ry, 1799, delta=1)

        # DS-4 "开始行动" button near right-bottom (1837, 975) must stay inside [240, 2160]
        rx2, ry2 = mapper.map_point(1837, 975)
        self.assertAlmostEqual(rx2, 105, delta=1)
        self.assertAlmostEqual(ry2, 2076, delta=1)
        self.assertGreaterEqual(ry2, 240)
        self.assertLessEqual(ry2, 2160)

        # Protocol command transformation
        self.assertEqual(
            mapper.transform_command_line("d 0 1560 180 50\n"),
            f"d 0 {rx} {ry} 50\n",
        )
        self.assertEqual(mapper.transform_command_line("u 0\n"), "u 0\n")
        self.assertEqual(mapper.transform_command_line("c\n"), "c\n")

    def test_reverse_landscape_and_unletterboxed_viewport(self) -> None:
        vp_full = DisplayViewport(
            orientation=1,
            logical_frame=(0, 0, 2400, 1080),
            physical_frame=(0, 0, 2400, 1080),
            device_size=(2400, 1080),
        )
        rx, ry = vp_full.map_logical_to_raw(1200, 540, 1078, 2398)
        self.assertAlmostEqual(rx, 540, delta=1)
        self.assertAlmostEqual(ry, 1200, delta=1)

        vp_rot3 = DisplayViewport(
            orientation=3,
            logical_frame=(0, 0, 1920, 1080),
            physical_frame=(240, 0, 2160, 1080),
            device_size=(2400, 1080),
        )
        # orientation=3: nx=py=180, ny=2400-(240+1560)=600
        rx3, ry3 = vp_rot3.map_logical_to_raw(1560, 180, 1078, 2398)
        self.assertAlmostEqual(rx3, 180, delta=1)
        self.assertAlmostEqual(ry3, 600, delta=1)

    def test_legacy_fallback_without_viewport(self) -> None:
        self.assertEqual(parse_legacy_orientation("  SurfaceOrientation: 1\n"), 1)
        mapper = TouchMapper(None, raw_max_x=1280, raw_max_y=720, legacy_orientation=0)
        self.assertEqual(mapper.advertised_size(), (1280, 720))
        self.assertEqual(mapper.map_point(640, 360), (640, 360))

    def test_ensure_minitouch_overlay_preserves_base_and_rewrites_general(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            core_dir = Path(tmp) / "core"
            user_dir = Path(tmp) / "user"
            # Missing config.json returns None cleanly
            self.assertIsNone(ensure_minitouch_overlay(core_dir, user_dir))

            (core_dir / "resource").mkdir(parents=True)
            base_cfg = {
                "version": "1.0",
                "options": {"taskDelay": 500},
                "connection": [
                    {
                        "configName": "General",
                        "orientation": "old-ori",
                        "callMinitouch": "old-call",
                    }
                ],
            }
            (core_dir / "resource" / "config.json").write_text(json.dumps(base_cfg), encoding="utf-8")

            overlay_root = ensure_minitouch_overlay(core_dir, user_dir)
            self.assertIsNotNone(overlay_root)
            assert overlay_root is not None
            written = json.loads((overlay_root / "resource" / "config.json").read_text(encoding="utf-8"))
            general = written["connection"][0]
            self.assertEqual(general["orientation"], "[Adb] -s [AdbSerial] shell echo 0")
            self.assertIn("minitouch_viewport_proxy.py", general["callMinitouch"])
            # Base config must remain untouched
            self.assertEqual(
                json.loads((core_dir / "resource" / "config.json").read_text(encoding="utf-8"))["connection"][0]["callMinitouch"],
                "old-call",
            )


if __name__ == "__main__":
    unittest.main()
