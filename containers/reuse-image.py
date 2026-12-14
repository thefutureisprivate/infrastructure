"""Rebind a verified PR image to the current run without running the Containerfile or changing layers."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def relabel(layout, expected, updates):
    def read(descriptor):
        digest = descriptor["digest"]
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
            raise ValueError("Invalid OCI descriptor")
        content = (layout / "blobs" / "sha256" / digest[7:]).read_bytes()
        if len(content) != descriptor["size"] or hashlib.sha256(content).hexdigest() != digest[7:]:
            raise ValueError("Invalid OCI blob")
        return json.loads(content)

    def replace(descriptor, value):
        data = json.dumps(value, separators=(",", ":")).encode()
        digest = hashlib.sha256(data).hexdigest()
        (layout / "blobs" / "sha256" / digest).write_bytes(data)
        descriptor.update(size=len(data), digest=f"sha256:{digest}")

    index = json.loads((layout / "index.json").read_bytes())
    entry, = index["manifests"]
    manifest = read(entry)
    config = read(manifest["config"])
    labels = config["config"]["Labels"]
    for key, value in expected.items():
        if labels.get(key) != value:
            raise ValueError(f"PR image does not match {key}")
    labels.update(updates)
    replace(manifest["config"], config)
    replace(entry, manifest)
    (layout / "index.json").write_text(json.dumps(index))


def main():
    env = os.environ
    source = json.loads(env["PR_BUILD"])
    expected = {
        "org.opencontainers.image.source": f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}",
        "org.opencontainers.image.revision": source["revision"],
        "io.napiany.build-run-number": str(source["number"]),
        "io.napiany.build-run-attempt": str(source["attempt"]),
        "io.napiany.build-target": env["TARGET"],
        "io.napiany.release-series": env["RELEASE_SERIES"],
        "io.napiany.build-inputs": env["BUILD_KEY"],
    }
    if env.get("ALLOCATOR_LAYERS"):
        expected["io.napiany.allocator-layers"] = env["ALLOCATOR_LAYERS"]
    updates = {
        "org.opencontainers.image.revision": env["GITHUB_SHA"],
        "io.napiany.build-run-number": env["GITHUB_RUN_NUMBER"],
        "io.napiany.build-run-attempt": env["GITHUB_RUN_ATTEMPT"],
        "io.napiany.pr-build": f"{source['run']}/{source['attempt']}",
    }
    archive = Path(env["RUNNER_TEMP"]) / "pr-build" / "image.tar"
    with tempfile.TemporaryDirectory(dir=env["RUNNER_TEMP"]) as folder:
        layout = Path(folder) / "oci"
        subprocess.run(["skopeo", "copy", "--preserve-digests", f"oci-archive:{archive}",
                        f"oci:{layout}:candidate"], check=True)
        relabel(layout, expected, updates)
        image = subprocess.check_output(["podman", "pull", "--quiet", f"oci:{layout}:candidate"],
                                        text=True).strip()
        subprocess.run(["podman", "tag", image, env["CANDIDATE"]], check=True)


if __name__ == "__main__":
    main()
