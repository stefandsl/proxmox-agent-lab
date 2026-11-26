"""The gateway image build steps that can run without Docker.

Round 2 of the outside review found that the noVNC step of the Dockerfile was a `python -c` string with literal
"\\n" text in it: a syntax error, so no clean build could succeed. The step now runs guest/gateway/fetch_novnc.py.
Evidence level: PASS (fixture). The archive is a local file shaped like the noVNC release.
"""

import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATEWAY = os.path.join(REPO, "guest", "gateway")
TMP_ROOT = os.path.join(REPO, "tmp")


def _archive(path):
    root = "noVNC-63107bd"
    with tarfile.open(path, "w:gz") as tar:
        for name, text in ((root + "/core/rfb.js", "export default class RFB {}\n"),
                           (root + "/vendor/pako/lib/zlib/inflate.js", "// vendor\n"),
                           (root + "/LICENSE.txt", "MPL-2.0\n"),
                           (root + "/app/ui.js", "// not kept\n"),
                           (root + "/tests/test.rfb.js", "// not kept\n")):
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


class FetchNoVnc(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="novnc-", dir=TMP_ROOT)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.tar = os.path.join(self.dir, "novnc.tar.gz")
        self.digest = _archive(self.tar)
        self.url = "file:///" + self.tar.replace(os.sep, "/").lstrip("/")

    def run_script(self, digest, dest):
        return subprocess.run([sys.executable, "-I", os.path.join(GATEWAY, "fetch_novnc.py"), self.url, digest, dest],
                              capture_output=True, text=True, timeout=60)

    def test_keeps_only_core_vendor_and_license(self):
        dest = os.path.join(self.dir, "out")
        res = self.run_script(self.digest, dest)
        self.assertEqual(res.returncode, 0, res.stderr)
        found = sorted(os.path.relpath(os.path.join(d, f), dest).replace(os.sep, "/") for d, _, fs in os.walk(dest) for f in fs)
        self.assertEqual(found, ["LICENSE.txt", "core/rfb.js", "vendor/pako/lib/zlib/inflate.js"])

    def test_wrong_digest_unpacks_nothing(self):
        dest = os.path.join(self.dir, "out")
        res = self.run_script("0" * 64, dest)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("digest mismatch", res.stderr)
        self.assertFalse(os.path.exists(dest))


class DockerfileSteps(unittest.TestCase):
    def test_no_inline_python_and_the_script_is_copied(self):
        with open(os.path.join(GATEWAY, "Dockerfile"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn("python -I -c", text)
        self.assertNotRegex(text, r"\\n", "a literal \\n in a RUN line is a shell or Python syntax error")
        self.assertIn("COPY fetch_novnc.py /tmp/fetch_novnc.py", text)
        pinned = dict(re.findall(r"^ARG (NOVNC_URL|NOVNC_SHA256)=(\S+)$", text, re.M))
        self.assertRegex(pinned["NOVNC_SHA256"], r"^[0-9a-f]{64}$")
        self.assertRegex(pinned["NOVNC_URL"], r"^https://codeload\.github\.com/novnc/noVNC/tar\.gz/[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
