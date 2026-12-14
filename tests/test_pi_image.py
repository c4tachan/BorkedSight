"""The Raspberry Pi image has the planetarium built in (issue #13).

deploy/image/build-image.sh installs the tarball the Planetarium workflow builds, as the
service user, where BorkedSight looks by default; tools/install-planetarium.sh installs
it, and can add the sky photos (which the image can't carry) afterwards.
"""
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from borkedsight.config import DEFAULTS
from tests.test_pi_boot_config import gnu_tools

ROOT = Path(__file__).resolve().parent.parent
BUILD_IMAGE = ROOT / "deploy" / "image" / "build-image.sh"
INSTALL = ROOT / "tools" / "install-planetarium.sh"
IMAGE_WORKFLOW = ROOT / ".github" / "workflows" / "image.yml"
PLANETARIUM_WORKFLOW = ROOT / ".github" / "workflows" / "planetarium.yml"


def shell_var(script: str, name: str) -> str:
    m = re.search(rf"^{name}=(\S+)", script, re.M)
    if not m:
        raise AssertionError(f"{name}= not found")
    return m.group(1)


class ImageBuildTest(unittest.TestCase):
    def setUp(self):
        self.script = BUILD_IMAGE.read_text(encoding="utf-8")

    def test_installs_into_the_service_users_default_data_dir(self):
        home = shell_var(self.script, "SVC_HOME")
        data = shell_var(self.script, "SVC_DATA").replace("$SVC_HOME", home)
        self.assertEqual(data, DEFAULTS["data_dir"].replace("~", home, 1))
        self.assertIn("--home-dir $SVC_HOME", self.script)
        provision = re.search(r'provision\.sh" <<EOF\n(.*?)^EOF$', self.script, re.M | re.S)
        self.assertIsNotNone(provision, "provision script not found")
        body = provision.group(1)
        self.assertRegex(body, r"TARBALL=\S+ DSS_ORDER=0 sh tools/install-planetarium\.sh "
                               r"\$SVC_DATA/planetarium")
        self.assertIn("chown -R $SVC_USER: $SVC_DATA/planetarium", body)
        # The data dir's parents too, or BorkedSight couldn't write its own data there
        self.assertIn("install -d -o $SVC_USER -g $SVC_USER $SVC_HOME/.local "
                      "$SVC_HOME/.local/share $SVC_DATA", body)

    def test_workflow_hands_the_tarball_to_the_build(self):
        wf = IMAGE_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("uses: ./.github/workflows/planetarium.yml", wf)
        self.assertRegex(wf, r"\n  image:\n    needs: planetarium\n")
        self.assertIn('PLANETARIUM_TARBALL="$PWD/planetarium/planetarium.tar.gz"', wf)
        self.assertIn("--preserve-env=BASE_URL,INDI_CACHE,PLANETARIUM_TARBALL", wf)
        pw = PLANETARIUM_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("\n  workflow_call:", pw)
        # The image job downloads the artifact on tag builds too
        upload = re.search(r"- name: Upload\n(.*?)\n\n", pw, re.S).group(1)
        self.assertNotIn("if:", upload)


@unittest.skipUnless(gnu_tools() and shutil.which("tar"), "needs a POSIX shell and tar (Linux or WSL)")
class InstallScriptTest(unittest.TestCase):
    FILES = ("stellarium-web-engine.js", "stellarium-web-engine.wasm", "skydata/stars/properties")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.dest = self.tmp / "data" / "planetarium"

    def run_script(self, **env):
        return subprocess.run(["sh", str(INSTALL), str(self.dest)], capture_output=True, text=True,
                              env={**os.environ, "DSS_ORDER": "0", **env})

    def make_tarball(self) -> Path:
        pkg = self.tmp / "pkg"
        for f in self.FILES:
            (pkg / f).parent.mkdir(parents=True, exist_ok=True)
            (pkg / f).write_text("x")
        tarball = self.tmp / "planetarium.tar.gz"
        with tarfile.open(tarball, "w:gz") as tar:
            tar.add(pkg, arcname=".")
        return tarball

    def test_installs_a_tarball(self):
        r = self.run_script(TARBALL=str(self.make_tarball()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for f in self.FILES:
            self.assertTrue((self.dest / f).exists(), f)

    def test_photos_only_needs_an_installed_engine(self):
        r = self.run_script(PHOTOS_ONLY="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("install it first", r.stdout)
        self.assertFalse(self.dest.exists())

    def test_photos_only_keeps_the_installed_engine(self):
        self.assertEqual(self.run_script(TARBALL=str(self.make_tarball())).returncode, 0)
        (self.dest / "stellarium-web-engine.js").write_text("installed")
        r = self.run_script(PHOTOS_ONLY="1")       # no TARBALL, no Docker: must not build
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Docker", r.stdout)
        self.assertEqual((self.dest / "stellarium-web-engine.js").read_text(), "installed")


if __name__ == "__main__":
    unittest.main()
