"""deploy/pi/boot-config.sh: the boot partition edits setup-pi.sh makes (run on a copy)."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "pi" / "boot-config.sh"

# Trimmed from Raspberry Pi OS Lite (trixie)
STOCK_CONFIG = """\
# For more options and information see
# http://rptl.io/configtxt

# Uncomment some or all of these to enable the optional hardware interfaces
#dtparam=i2c_arm=on
#dtparam=i2s=on
#dtparam=spi=on

# Enable audio (loads snd_bcm2835)
dtparam=audio=on

# Automatically load overlays for detected cameras
camera_auto_detect=1

# Automatically load overlays for detected DSI displays
display_auto_detect=1

# Enable DRM VC4 V3D driver
dtoverlay=vc4-kms-v3d
max_framebuffers=2

[cm5]
dtoverlay=dwc2,dr_mode=host

[all]
"""
STOCK_CMDLINE = "console=serial0,115200 console=tty1 root=PARTUUID=0-02 rootfstype=ext4 rootwait\n"

# What an older setup-pi.sh left behind, on a card that also had camera detection off
OLD_BORKEDSIGHT_CONFIG = """\
dtparam=i2c_arm=on
#dtparam=spi=on
camera_auto_detect=0
display_auto_detect=0
#dtoverlay=vc4-kms-v3d  # headless (BorkedSight)

[all]

# BorkedSight: headless, GPS on GPIO 14/15 (PL011 UART)
gpu_mem=16
enable_uart=1
dtoverlay=disable-bt
"""


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines()]


def gnu_tools() -> bool:
    """The script runs on Raspberry Pi OS: sh plus GNU sed (sed -i), as on Linux or WSL."""
    if os.name != "posix" or not shutil.which("sh") or not shutil.which("sed"):
        return False
    try:
        return subprocess.run(["sed", "--version"], capture_output=True).returncode == 0
    except OSError:
        return False


@unittest.skipUnless(gnu_tools(), "needs a POSIX shell and GNU sed (Linux or WSL)")
class BootConfigTest(unittest.TestCase):
    def setUp(self):
        self.boot = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.boot)

    def run_script(self, config: str, cmdline: str = STOCK_CMDLINE) -> tuple[str, str, str]:
        (self.boot / "config.txt").write_text(config)
        (self.boot / "cmdline.txt").write_text(cmdline)
        return self.rerun()

    def rerun(self) -> tuple[str, str, str]:
        out = subprocess.run(["sh", str(SCRIPT), str(self.boot)], capture_output=True, text=True,
                             check=True).stdout
        return (out, (self.boot / "config.txt").read_text(), (self.boot / "cmdline.txt").read_text())

    def test_stock_card(self):
        out, config, cmdline = self.run_script(STOCK_CONFIG)
        cfg = lines(config)
        self.assertIn("#dtoverlay=vc4-kms-v3d  # headless (BorkedSight)", cfg)
        self.assertIn("#dtparam=audio=on", cfg)
        self.assertIn("display_auto_detect=0", cfg)
        self.assertIn("enable_uart=1", cfg)
        self.assertIn("dtoverlay=disable-bt", cfg)
        self.assertIn("dtparam=i2c_arm=on", cfg)
        self.assertIn("dtparam=spi=on", cfg)
        self.assertNotIn("#dtparam=spi=on", cfg)
        self.assertIn("camera_auto_detect=1", cfg)
        self.assertFalse(any(line.startswith("gpu_mem") for line in cfg),
                         "gpu_mem=16 would load firmware without the camera's image processor")
        self.assertNotIn("console=serial0", cmdline)
        self.assertIn("console=tty1", cmdline)
        self.assertEqual((self.boot / "config.txt.orig").read_text(), STOCK_CONFIG)
        self.assertEqual((self.boot / "cmdline.txt.orig").read_text(), STOCK_CMDLINE)
        self.assertIn("reboot to apply", out)

    def test_second_run_changes_nothing(self):
        _, config, cmdline = self.run_script(STOCK_CONFIG)
        out, config2, cmdline2 = self.rerun()
        self.assertEqual(out, "")
        self.assertEqual(config2, config)
        self.assertEqual(cmdline2, cmdline)
        self.assertEqual((self.boot / "config.txt.orig").read_text(), STOCK_CONFIG)

    def test_card_set_up_by_an_older_version_gets_the_camera_working(self):
        out, config, _ = self.run_script(OLD_BORKEDSIGHT_CONFIG,
                                         "console=tty1 root=PARTUUID=0-02 rootwait\n")
        cfg = lines(config)
        self.assertNotIn("gpu_mem=16", cfg)
        self.assertIn("#gpu_mem=16  # cut-down firmware has no camera ISP", cfg)
        self.assertIn("camera_auto_detect=1", cfg)
        self.assertNotIn("camera_auto_detect=0", cfg)
        self.assertIn("dtparam=spi=on", cfg)
        self.assertEqual(sum(line.startswith("# BorkedSight") for line in cfg), 1)
        self.assertIn("gpu_mem=16 removed", out)
        self.assertIn("camera detection turned on", out)
        # Already set up, and no serial console: no backups made
        self.assertFalse((self.boot / "config.txt.orig").exists())
        self.assertFalse((self.boot / "cmdline.txt.orig").exists())

    def test_lines_added_after_a_model_section_apply_to_every_model(self):
        # A hand-edited card ending in [pi4]: lines added below it would only count on a Pi 4
        _, config, _ = self.run_script(STOCK_CONFIG + "\n[pi4]\narm_boost=1\n")
        cfg = lines(config)
        tail = cfg[cfg.index("arm_boost=1") + 1:]
        self.assertEqual(tail[0], "[all]")
        self.assertIn("enable_uart=1", tail)
        self.assertEqual(cfg.count("[all]"), lines(STOCK_CONFIG).count("[all]") + 1)
        self.assertEqual(self.rerun()[0], "")

    def test_camera_detection_added_when_missing(self):
        out, config, _ = self.run_script(STOCK_CONFIG.replace("camera_auto_detect=1\n", ""))
        self.assertIn("camera_auto_detect=1", lines(config))
        self.assertIn("camera detection turned on", out)
        self.assertEqual(self.rerun()[0], "")

    def test_a_later_camera_detection_off_is_turned_on(self):
        # config.txt's last setting wins, so a stray =0 below the stock =1 turns it off
        _, config, _ = self.run_script(STOCK_CONFIG + "camera_auto_detect=0\n")
        cfg = lines(config)
        self.assertNotIn("camera_auto_detect=0", cfg)
        self.assertIn("camera_auto_detect=1", cfg)

    def test_hand_set_camera_overlay_left_alone(self):
        # Arducam and other non-Raspberry Pi cameras need detection off and their own overlay
        for overlay in ("dtoverlay=imx519", "dtoverlay=ov9281,cam0", "dtoverlay=arducam-pivariety"):
            with self.subTest(overlay=overlay):
                config = STOCK_CONFIG.replace("camera_auto_detect=1", f"camera_auto_detect=0\n{overlay}")
                out, result, _ = self.run_script(config)
                cfg = lines(result)
                self.assertIn("camera_auto_detect=0", cfg)
                self.assertNotIn("camera_auto_detect=1", cfg)
                self.assertIn(overlay, cfg)
                self.assertNotIn("camera detection", out)
                for f in self.boot.iterdir():
                    f.unlink()

    def test_config_without_a_final_newline(self):
        out, config, _ = self.run_script(STOCK_CONFIG.rstrip("\n"))
        cfg = lines(config)
        self.assertIn("[all]", cfg)            # not glued to what was appended
        self.assertIn("# BorkedSight: headless, GPS on GPIO 14/15 (PL011 UART)", cfg)
        self.assertIn("enable_uart=1", cfg)


if __name__ == "__main__":
    unittest.main()
