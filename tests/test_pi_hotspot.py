"""deploy/pi/setup-pi.sh: the hotspot's NetworkManager profile.

With protected management frames on NetworkManager's default, the Pi Zero 2 W's Wi-Fi chip
fails the WPA2 handshake in hotspot mode and phones say the password is wrong, so the
profile must have pmf=1 (off), and running the script again must fix older profiles.
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.test_pi_boot_config import gnu_tools

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "pi" / "setup-pi.sh"

# A hotspot profile as earlier versions of setup-pi.sh wrote it
OLD_PROFILE = """\
[connection]
id=BorkedSight-Hotspot
type=wifi
interface-name=wlan0
autoconnect=false

[wifi]
mode=ap
band=bg
ssid=BorkedSight

[wifi-security]
key-mgmt=wpa-psk
proto=rsn
pairwise=ccmp
group=ccmp
psk=borkedsight

[ipv4]
method=shared
"""


def section(text: str, name: str) -> list[str]:
    """The lines of one [section] of a keyfile."""
    m = re.search(rf"^\[{re.escape(name)}\]\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
    return m.group(1).split("\n") if m else []


class HotspotProfileTest(unittest.TestCase):
    def setUp(self):
        self.script = SCRIPT.read_text(encoding="utf-8")

    def test_new_profile_turns_pmf_off(self):
        m = re.search(r'tee "\$NMFILE" >/dev/null\) <<EOF\n(.*?)^EOF$', self.script, re.M | re.S)
        self.assertIsNotNone(m, "hotspot keyfile here-document not found")
        self.assertIn("pmf=1", section(m.group(1), "wifi-security"))

    @unittest.skipUnless(gnu_tools(), "needs a POSIX shell and GNU sed (Linux or WSL)")
    def test_rerun_fixes_an_older_profile(self):
        m = re.search(r"^\s*sudo (sed -i '[^']*pmf=1' )\"\$NMFILE\"$", self.script, re.M)
        self.assertIsNotNone(m, "the line that adds pmf=1 to an existing profile is missing")
        # Only a profile with a password, and only once
        self.assertIn("if sudo grep -q '^\\[wifi-security\\]' \"$NMFILE\" && ! sudo grep -q '^pmf=' "
                      "\"$NMFILE\"", self.script)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "BorkedSight-Hotspot.nmconnection"
            path.write_text(OLD_PROFILE, encoding="utf-8", newline="\n")
            subprocess.run(f'{m.group(1)}"{path.as_posix()}"', shell=True, check=True)
            fixed = path.read_text(encoding="utf-8")
        self.assertIn("pmf=1", section(fixed, "wifi-security"))
        self.assertEqual(fixed.count("pmf="), 1)
        self.assertNotIn("pmf=1", section(fixed, "wifi"))


if __name__ == "__main__":
    unittest.main()
