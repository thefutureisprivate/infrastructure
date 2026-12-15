"""Track published Alpine package versions and check signed repositories for upgrades."""

import base64
import gzip
import io
import json
from pathlib import Path
import re
import subprocess
import sys


LABEL = "io.napiany.apk-state"
PROBE_FILE = Path("containers/common/apk-probe/Containerfile")
REPOSITORY = re.compile(
    r"https://(?:cdn\.alpinelinux\.org|dl-cdn\.alpinelinux\.org/alpine)/v3\.[0-9]+/(?:main|community)"
)
PROBE = """\
set -eu
root=/tmp/apk-refresh
apk --root "$root" --initdb --no-network add >/dev/null
mkdir -p "$root/etc/apk/keys" "$root/var/cache/apk"
cp /etc/apk/keys/* "$root/etc/apk/keys/"
for repository do
    printf '%s\\n' "$repository"
done >"$root/etc/apk/repositories"
cat >"$root/lib/apk/db/installed"
apk --root "$root" update >&2
apk --root "$root" --no-network version -l '<'
"""


def repositories(text):
    official = set()
    for line in text.splitlines():
        # A tagged stable repository still supplies a package version for this check.
        parts = line.partition("#")[0].split()
        if parts and parts[0].startswith("@"):
            parts = parts[1:]
        if len(parts) != 1:
            continue
        url = parts[0].replace("http://", "https://", 1).rstrip("/")
        if REPOSITORY.fullmatch(url):
            official.add(url)
    return sorted(official)


def package_db(text):
    records = []
    for package in text.strip().split("\n\n"):
        fields = {}
        for line in package.splitlines():
            field, _, value = line.partition(":")
            if field in {"C", "P", "V", "A", "S", "I"}:
                fields[field] = value
        name = fields.get("P", "")
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+:-]*", name) and all(f in fields for f in "CPVASI"):
            records.append("\n".join(f"{f}:{fields[f]}" for f in "CPVASI"))
    return "\n\n".join(records) + "\n\n" if records else ""


def record(root):
    root = root.resolve()

    def read(path):
        resolved = (root / path).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"{path} resolves outside the image")
        return resolved.read_text(encoding="utf-8") if resolved.is_file() else ""

    repos = repositories(read("etc/apk/repositories"))
    installed = package_db(read("lib/apk/db/installed"))
    if not repos or not installed:
        return ""
    payload = json.dumps([repos, installed], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(gzip.compress(payload, mtime=0)).decode("ascii")


def probe_image():
    instruction, reference = PROBE_FILE.read_text().split()
    if instruction != "FROM" or not re.fullmatch(
            r"docker\.io/library/alpine:3\.[0-9]+(?:\.[0-9]+)?@sha256:[a-f0-9]{64}", reference):
        raise ValueError("Expected a digest-pinned official Alpine probe image")
    return reference


def available_updates(label, image=None):
    if not label:
        return []
    if len(label) > 65536:
        raise ValueError("Alpine package inventory is too large")
    compressed = base64.b64decode(label, altchars=b"-_", validate=True)
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        payload = stream.read(524289)
    if len(payload) > 524288:
        raise ValueError("Expanded Alpine package inventory is too large")
    repos, installed = json.loads(payload)
    if (not isinstance(repos, list) or not repos or len(repos) > 12
            or any(not isinstance(url, str) or not REPOSITORY.fullmatch(url) for url in repos)
            or not isinstance(installed, str) or not installed or installed != package_db(installed)):
        raise ValueError("Invalid Alpine package inventory")
    result = subprocess.run(
        ["podman", "run", "--rm", "--pull=never", "--interactive", "--entrypoint", "/bin/sh",
         "--security-opt=no-new-privileges", image or probe_image(), "-ec", PROBE, "apk-refresh", *repos],
        input=installed, capture_output=True, text=True, timeout=100, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Cannot check signed Alpine package indexes: {result.stderr.strip()}")
    return [line for line in result.stdout.splitlines() if " < " in line]


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "record":
        sys.exit("Usage: apk_refresh.py record IMAGE_ROOT")
    print(record(Path(sys.argv[2])))
