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


@unittest.skipUnless(os.name == "posix" and shutil.which("sh") and shutil.which("sed"),
                     "needs a POSIX shell and GNU sed (Linux or WSL)")
class BootConfigTest(unittest.TestCase):
    def setUp(self):
        self.boot = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.boot)

    def run_script(self, config: str, cmdline: str = STOCK_CMDLINE) -> tuple[str, str, str]:
        if config is not None:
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

    def test_camera_detection_added_when_missing(self):
        _, config, _ = self.run_script(STOCK_CONFIG.replace("camera_auto_detect=1\n", ""))
        self.assertIn("camera_auto_detect=1", lines(config))


if __name__ == "__main__":
    unittest.main()
