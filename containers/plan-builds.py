"""Plan PR checks against the base tree and releases against the live image tags."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import apk_refresh


ALLOCATOR = "hardened-malloc"
CATALOG = "containers/images.json"
SHARED = (
    ".github/workflows/containers.yml", ".github/workflows/container-image.yml",
    ".github/workflows/container-builds.yml", ".github/workflows/actions.lock",
    ".github/actions/scan-image/", "containers/smoke-test", "containers/check-vulnerabilities",
    "containers/aggregate-vulnerabilities.py", "containers/reuse-image.py", "containers/apk_refresh.py",
)
REPOSITORY = "thefutureisprivate/infrastructure"


def tree(revision):
    """Include modes and object IDs, so renames, deletions and chmod are significant."""
    result = subprocess.check_output(["git", "ls-tree", "-rz", revision])
    files = {}
    for entry in result.split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            files[os.fsdecode(name)] = metadata.decode()
    return files


def inventory(files, images, tag, series):
    if not re.fullmatch(r"[a-f0-9]{40}", tag) or not re.fullmatch(r"[0-9]{10}", series):
        raise ValueError("Invalid hardened_malloc release")
    allocator = {"image": ALLOCATOR, "series": series, "tag": tag, "inputs": [
        "containers/common/check-elf", "containers/common/grapheneos-allowed-signers",
    ]}
    result = {}
    for spec in [allocator, *images]:
        name = spec["image"]
        if (name in result or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name)
                or not re.fullmatch(r"[0-9]+(\.[0-9]+)*", spec["series"])):
            raise ValueError(f"Invalid or duplicate release: {name}")
        directory = f"containers/{name}/"
        if directory + "Containerfile" not in files:
            raise ValueError(f"Missing Containerfile for {name}")
        paths = [*SHARED, directory, *spec.get("inputs", [])]
        if "context" not in spec:
            paths.extend(["containers/.dockerignore", "containers/.containerignore"])
        prefixes = tuple(path for path in paths if path.endswith("/"))
        tracked = {p: obj for p, obj in files.items() if p in paths or p.startswith(prefixes)}
        dependency = result[ALLOCATOR]["key"] if spec.get("allocator") else None
        data = json.dumps([spec, tracked, dependency], sort_keys=True).encode()
        result[name] = {**spec, "key": hashlib.sha256(data).hexdigest()}
        result[name].pop("inputs", None)
    return result


def inspect(image, *, selecting=False):
    ref = f"docker://ghcr.io/{REPOSITORY}/{image['image']}:{image['series']}"
    result = subprocess.run(["skopeo", "inspect", "--retry-times", "3", "--no-tags", ref],
                            capture_output=True, text=True, timeout=100)
    if result.returncode == 2:
        return None  # The release tag does not exist yet.
    # A new GHCR package can deny the anonymous pull token before the first
    # manifest exists. This is a cache miss for build selection only. The
    # authenticated promotion and final digest checks must still succeed.
    if (selecting and result.returncode == 1
            and "Requesting bearer token: received unexpected HTTP status: 403 Forbidden" in result.stderr):
        print(f"::notice::No anonymous pull token for {ref}. Building from source.", file=sys.stderr)
        return None
    if result.returncode:
        raise RuntimeError(f"Cannot inspect {ref}: {result.stderr}")
    info = json.loads(result.stdout)
    labels = info["Labels"] or {}
    if (labels.get("io.napiany.build-target") != image["image"]
            or labels.get("io.napiany.release-series") != image["series"]):
        raise ValueError(f"Unexpected image at {ref}")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", info["Digest"]):
        raise ValueError(f"Invalid registry digest for {ref}")
    return info


def published(image, probe=None):
    info = inspect(image, selecting=True)
    if info and info["Labels"].get("io.napiany.build-inputs") == image["key"]:
        if probe:
            updates = apk_refresh.available_updates(info["Labels"].get(apk_refresh.LABEL), probe)
            if updates:
                print(f"{image['image']}: {len(updates)} Alpine package updates available", file=sys.stderr)
                return None
        return info["Digest"]
    return None


def plan(images, base=None, probe=None, *, rebuild_all=False):
    """On releases, the registry is the checkpoint even after a partial or superseded run."""
    unchanged = {}
    if rebuild_all:
        selected = set(images)
    elif base is None:
        def lookup(image):
            return published(image, probe) if probe else published(image)

        with ThreadPoolExecutor(max_workers=5) as pool:
            for name, digest in zip(images, pool.map(lookup, images.values()), strict=True):
                if digest:
                    unchanged[name] = digest
        selected = images.keys() - unchanged.keys()
    else:
        selected = {name for name, spec in images.items() if spec != base.get(name)}
        if ALLOCATOR not in selected and any(images[name].get("allocator") for name in selected):
            digest = published(images[ALLOCATOR])
            if digest:
                unchanged[ALLOCATOR] = digest
            else:
                selected.add(ALLOCATOR)

    builds = [spec for name, spec in images.items() if name in selected and name != ALLOCATOR]
    return {
        "allocator": ALLOCATOR in selected,
        "allocator-spec": images[ALLOCATOR],
        "allocator-digest": unchanged.get(ALLOCATOR, ""),
        "releases": [image for image in builds if not image.get("allocator")],
        "allocator-releases": [image for image in builds if image.get("allocator")],
        "rescan": [{"image": name, "series": images[name]["series"], "digest": digest}
                   for name, digest in unchanged.items()] if base is None else [],
    }


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPOSITORY}/{path}"], timeout=30))


def candidates(sha, tree_id):
    """Bind the archive to GitHub's tested merge tree, not a revision supplied by the PR."""
    for pr in api(f"commits/{sha}/pulls"):
        head = pr["head"]
        if (not pr["merged_at"] or pr["merge_commit_sha"] != sha or pr["base"]["ref"] != "main"
                or (head["repo"] or {}).get("full_name") != REPOSITORY):
            continue
        return archives(pr["number"], head["sha"], tree_id)
    return {}


def reusable_targets(current, previous, catalog):
    """Only allow differences in unrelated recipe directories or documentation."""
    recipes = {entry["image"] for entry in catalog}
    eligible = recipes | {ALLOCATOR}
    for path in current.keys() | previous.keys():
        if current.get(path) == previous.get(path):
            continue
        parts = path.split("/")
        if parts[0] == "containers" and len(parts) >= 3 and parts[1] in recipes:
            eligible.discard(parts[1])
        elif path not in {"SECURITY.md", "containers/SECURITY.md", "README.md"}:
            return set()
    return eligible


def archives(number, head_sha, tree_id, files=None, catalog=None):
    runs = api("actions/workflows/containers.yml/runs?event=pull_request&status=success"
               f"&head_sha={head_sha}")["workflow_runs"]
    for run in runs:
        if (run["event"] != "pull_request" or run["conclusion"] != "success"
                or run["head_sha"] != head_sha or run["path"] != ".github/workflows/containers.yml"
                or (run["head_repository"] or {}).get("full_name") != REPOSITORY):
            continue
        details = api(f"actions/runs/{run['id']}")
        if details["conclusion"] != "success" or details["run_attempt"] != run["run_attempt"]:
            continue
        # The PR head alone does not identify what checkout actually built.
        refs = [ref["sha"] for ref in details.get("referenced_workflows", [])
                if ref.get("ref") == f"refs/pull/{number}/merge"
                and ref["path"] == f"{REPOSITORY}/.github/workflows/container-image.yml@{ref['sha']}"]
        if len(refs) != 1:
            continue
        tested = api(f"git/commits/{refs[0]}")["tree"]["sha"]
        eligible = None
        if tested != tree_id:
            # Publication requires the entire tree. Within one PR, also allow edits
            # to unrelated recipes, but never trust a different producer workflow.
            if files is None:
                continue
            prior = api(f"git/trees/{tested}?recursive=1")
            if prior["truncated"]:
                continue
            old = {e["path"]: f"{e['mode']} {e['type']} {e['sha']}" for e in prior["tree"]
                   if e["type"] != "tree"}
            eligible = reusable_targets(files, old, catalog)
            if not eligible:
                continue
        artifacts = api(f"actions/runs/{run['id']}/artifacts?per_page=100")["artifacts"]
        suffix = f"-oci-{run['run_attempt']}"
        return {a["name"].removesuffix(suffix): {
            "id": a["id"], "run": run["id"], "number": run["run_number"],
            "attempt": run["run_attempt"], "revision": refs[0],
        } for a in artifacts if a["name"].endswith(suffix) and not a["expired"]
                and (eligible is None or a["name"].removesuffix(suffix) in eligible)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", a.get("digest") or "")}
    return {}


def verify(plan, catalog, revision, run):
    """Require every current series, including images from previous releases."""
    releases = plan["releases"] + plan["allocator-releases"]
    if plan["allocator"]:
        releases.append(plan["allocator-spec"])
    entries = releases + plan["rescan"]
    expected = {item["image"]: item["series"] for item in catalog}
    expected[ALLOCATOR] = plan["allocator-spec"]["series"]
    if len(entries) != len(expected) or {e["image"]: e["series"] for e in entries} != expected:
        raise ValueError("Incomplete or duplicate release inventory")

    def resolve(image):
        info = inspect(image)
        if not info:
            raise ValueError(f"Missing release: {image['image']}")
        labels = info["Labels"]
        if "digest" in image:
            if info["Digest"] != image["digest"]:
                raise ValueError(f"Tag changed during scan: {image['image']}")
        elif (labels.get("io.napiany.build-inputs") != image["key"]
              or labels.get("io.napiany.build-run-number") != run
              or labels.get("org.opencontainers.image.revision") != revision):
            raise ValueError(f"Release does not match this build: {image['image']}")
        return image["image"], info["Digest"]

    with ThreadPoolExecutor(max_workers=5) as pool:
        return dict(pool.map(resolve, entries))


def main():
    catalog = json.loads(Path(CATALOG).read_text())
    if sys.argv[1:] == ["verify"]:
        outputs = json.loads(os.environ["PLAN"])
        keys = ["releases", "allocator-releases", "allocator", "allocator-spec", "rescan"]
        planned = {name: json.loads(outputs[name]) for name in keys}
        print(json.dumps(verify(planned, catalog, os.environ["GITHUB_SHA"], os.environ["GITHUB_RUN_NUMBER"])))
        return
    event = os.environ["GITHUB_EVENT_NAME"]
    release = (event != "pull_request" and os.environ["GITHUB_REF"] == "refs/heads/main"
               and os.environ["GITHUB_REPOSITORY"] == REPOSITORY)
    tag, series = subprocess.check_output(["sh", "containers/hardened-malloc/select-release"], text=True).split()
    files = tree("HEAD")
    images = inventory(files, catalog, tag, series)
    base = None if release else {}
    if event == "pull_request":
        parent = tree("HEAD^1")
        if CATALOG in parent:
            specs = json.loads(subprocess.check_output(["git", "show", f"HEAD^1:{CATALOG}"]))
            base = inventory(parent, specs, tag, series)
    probe = None
    if release and event == "workflow_dispatch":
        probe = apk_refresh.probe_image()
        subprocess.run(["podman", "pull", "--retry", "3", probe], check=True, timeout=120)
    result = plan(images, base, probe, rebuild_all=release and event == "schedule")
    if ((release and event == "push") or event == "pull_request") and (
            result["allocator"] or result["releases"] or result["allocator-releases"]):
        tree_id = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip()
        available = {}
        try:
            if release:
                available = candidates(os.environ["GITHUB_SHA"], tree_id)
            else:
                payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
                head = payload["pull_request"]["head"]
                if (os.environ["GITHUB_REPOSITORY"] == REPOSITORY
                        and head["repo"]["full_name"] == REPOSITORY and payload["action"] != "opened"):
                    previous = payload.get("before") or head["sha"]
                    available = archives(payload["number"], previous, tree_id, files, catalog)
        except (subprocess.SubprocessError, KeyError, TypeError, ValueError):
            print("::notice::PR build lookup failed. Building selected images from source.")
            available = {}
        for spec in [result["allocator-spec"], *result["releases"], *result["allocator-releases"]]:
            if spec["image"] in available:
                spec["candidate"] = available[spec["image"]]
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        for name, value in result.items():
            encoded = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
            print(f"{name}={encoded}", file=output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
