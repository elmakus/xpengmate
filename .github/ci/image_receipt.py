# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private CI local OCI qualification; never contact a registry."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import tarfile

SHA = re.compile(r"sha256:[0-9a-f]{64}")
REV = re.compile(r"[0-9a-f]{40}")
PLATFORMS = {"linux/amd64", "linux/arm64"}


def verify_oci(archive, target, revision, expected):
    if not REV.fullmatch(revision):
        raise ValueError("invalid checkout revision")
    with tarfile.open(archive) as tar:
        def load_object(digest):
            if not SHA.fullmatch(digest):
                raise ValueError("invalid digest")
            data = tar.extractfile("blobs/sha256/" + digest[7:]).read()
            if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("blob digest mismatch")
            return json.loads(data)
        manifests = json.load(tar.extractfile("index.json"))["manifests"]
        found = {}
        def visit(descriptor):
            digest = descriptor["digest"]
            obj = load_object(digest)
            if "manifests" in obj:
                for item in obj["manifests"]:
                    visit(item)
                return
            config = load_object(obj["config"]["digest"])
            platform = config["os"] + "/" + config["architecture"]
            if platform not in expected or platform in found:
                raise ValueError("unexpected/duplicate platform")
            if config["config"]["Labels"]["org.opencontainers.image.revision"] != revision:
                raise ValueError("image revision mismatch")
            found[platform] = digest
        for descriptor in manifests:
            visit(descriptor)
        if set(found) != expected or len(set(found.values())) != len(expected):
            raise ValueError("missing platform or duplicate digest")
        return {"target": target, "revision": revision, "manifests": found}


def verify_receipts(directory, target, revision):
    receipts = sorted(Path(directory).glob("single-digest-*"))
    expected_names = {"single-digest-amd64", "single-digest-arm64"}
    if {p.name for p in receipts} != expected_names:
        raise ValueError("wrong receipt set")
    files = sorted(Path(directory).rglob("*"))
    if {p.relative_to(directory).as_posix() for p in files} != expected_names | {
        name + "/receipt.json" for name in expected_names
    }:
        raise ValueError("unexpected receipt content")
    digests = set()
    for receipt in receipts:
        platform = "linux/" + receipt.name.removeprefix("single-digest-")
        obj = json.loads((receipt / "receipt.json").read_text())
        if obj["target"] != target or obj["revision"] != revision or set(obj["manifests"]) != {platform}:
            raise ValueError("incorrect image identity")
        digest = obj["manifests"][platform]
        if not SHA.fullmatch(digest) or digest in digests:
            raise ValueError("invalid or duplicate manifest digest")
        digests.add(digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["oci", "merge"])
    parser.add_argument("path")
    parser.add_argument("target")
    parser.add_argument("revision")
    parser.add_argument("--platform", choices=sorted(PLATFORMS), action="append")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.mode == "oci":
        receipt = verify_oci(args.path, args.target, args.revision, set(args.platform or PLATFORMS))
        args.output.write_text(json.dumps(receipt, sort_keys=True) + "\n")
    else:
        verify_receipts(args.path, args.target, args.revision)
