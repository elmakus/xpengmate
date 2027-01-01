# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from image_receipt import verify_oci, verify_receipts

REV = "1" * 40
TARGET = "ghcr.io/example/xpengmate"


def write_oci(path, architectures, rev=REV):
    with tarfile.open(path, "w") as tar:
        def write(name, obj):
            data = json.dumps(obj, sort_keys=True).encode()
            item = tarfile.TarInfo(name)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
        def blob(obj):
            digest = hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()
            write("blobs/sha256/" + digest, obj)
            return {"digest": "sha256:" + digest}
        manifests = []
        for architecture in architectures:
            config = blob({"os": "linux", "architecture": architecture,
                           "config": {"Labels": {"org.opencontainers.image.revision": rev}}})
            manifests.append(blob({"config": config}))
        write("index.json", {"manifests": manifests})


class ImageTests(unittest.TestCase):
    def test_verify_actual_oci_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "test.oci"
            write_oci(path, ["amd64", "arm64"])
            result = verify_oci(path, TARGET, REV, {"linux/amd64", "linux/arm64"})
            self.assertEqual(set(result["manifests"]), {"linux/amd64", "linux/arm64"})

    def test_missing_wrong_and_duplicate_platform(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "test.oci"
            for arches in (["amd64"], ["arm64", "arm64"], ["amd64", "s390x"]):
                with self.subTest(arches=arches):
                    write_oci(path, arches)
                    with self.assertRaises(ValueError):
                        verify_oci(path, TARGET, REV, {"linux/amd64", "linux/arm64"})

    def test_wrong_revision(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "test.oci"
            write_oci(path, ["amd64"], rev="2"*40)
            with self.assertRaises(ValueError):
                verify_oci(path, TARGET, REV, {"linux/amd64"})

    def test_matching_receipts_and_invalid_sets(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            def receipt(arch, digest, target=TARGET, revision=REV):
                path = root / ("single-digest-" + arch)
                path.mkdir(exist_ok=True)
                (path / "receipt.json").write_text(json.dumps({
                    "target": target, "revision": revision,
                    "manifests": {"linux/" + arch: digest}}))
            one = "sha256:" + "a"*64
            two = "sha256:" + "b"*64
            receipt("amd64", one)
            with self.assertRaises(ValueError):
                verify_receipts(root, TARGET, REV)
            receipt("arm64", two)
            verify_receipts(root, TARGET, REV)
            for digest, target, revision in [(one, TARGET, REV), ("bad", TARGET, REV),
                                             (two, TARGET+"/other", REV), (two, TARGET, "2"*40)]:
                receipt("arm64", digest, target, revision)
                with self.assertRaises(ValueError):
                    verify_receipts(root, TARGET, REV)
            receipt("arm64", two)
            receipt("s390x", two)
            with self.assertRaises(ValueError):
                verify_receipts(root, TARGET, REV)


if __name__ == "__main__":
    unittest.main()
