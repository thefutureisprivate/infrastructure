"""Regression tests for incremental builds, PR handoff and complete snapshots."""

from contextlib import redirect_stdout
import hashlib
import importlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
from unittest.mock import patch


planner = importlib.import_module("plan-builds")
reuse = importlib.import_module("reuse-image")
TAG = "a" * 40
SERIES = "2026121000"
DIGEST = "sha256:" + "b" * 64
CATALOG = json.loads(Path(planner.CATALOG).read_text())
ALLOCATOR = planner.ALLOCATOR


def builds(plan):
    names = {r["image"] for r in plan["releases"] + plan["allocator-releases"]}
    if plan["allocator"]:
        names.add(ALLOCATOR)
    return names


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.files = planner.tree("HEAD")
        self.base = planner.inventory(self.files, CATALOG, TAG, SERIES)
        self.consumers = {spec["image"] for spec in CATALOG if spec.get("allocator")}

    def change(self, path):
        return planner.inventory({**self.files, path: "modified"}, CATALOG, TAG, SERIES)

    def test_clickhouse_only_on_pr_and_merge(self):
        images = self.change("containers/clickhouse/Containerfile")
        self.assertEqual(builds(planner.plan(images, self.base)), {"clickhouse"})
        with patch.object(planner, "published", lambda spec: DIGEST if spec == self.base[spec["image"]] else None):
            release = planner.plan(images)
        self.assertEqual(builds(release), {"clickhouse"})
        self.assertEqual({r["image"] for r in release["rescan"]}, images.keys() - {"clickhouse"})

    def test_ghcr_denied_anonymous_token_rebuilds_but_never_verifies(self):
        image = self.base["bulwark"]
        error = "Requesting bearer token: received unexpected HTTP status: 403 Forbidden"
        with patch.object(planner.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", error)):
            self.assertIsNone(planner.published(image))
            with self.assertRaisesRegex(RuntimeError, "403 Forbidden"):
                planner.inspect(image)

    def test_unrelated_registry_errors_still_stop_selection(self):
        for error in ("reading manifest: 403 Forbidden", "TLS verification failed", "502 Bad Gateway"):
            with self.subTest(error=error), patch.object(
                planner.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", error)
            ):
                with self.assertRaisesRegex(RuntimeError, "Cannot inspect"):
                    planner.published(self.base["bulwark"])

    def test_no_op_and_unpublished_changes(self):
        self.assertFalse(builds(planner.plan(self.change("containers/SECURITY.md"), self.base)))
        with patch.object(planner, "published", return_value=DIGEST):
            release = planner.plan(self.base)
        self.assertFalse(builds(release))
        self.assertEqual(len(release["rescan"]), len(self.base))
        with patch.object(planner, "published", lambda spec: None if spec["image"] == "paperless" else DIGEST):
            self.assertEqual(builds(planner.plan(self.base)), {"paperless"})

    def test_daily_run_rebuilds_all_images_without_reusing_layers(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "outputs"
            env = {
                "GITHUB_EVENT_NAME": "schedule",
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_REPOSITORY": planner.REPOSITORY,
                "GITHUB_OUTPUT": str(output),
            }
            with patch.dict(planner.os.environ, env), patch.object(
                    planner.subprocess, "check_output", return_value=f"{TAG} {SERIES}"), patch.object(
                    planner, "tree", return_value=self.files), patch.object(
                    planner, "published") as published, patch.object(
                    planner, "candidates") as candidates, patch.object(
                    planner.apk_refresh, "probe_image") as probe, redirect_stdout(io.StringIO()):
                planner.main()
            result = {}
            for line in output.read_text().splitlines():
                name, value = line.split("=", 1)
                result[name] = value if name == "allocator-digest" else json.loads(value)

        self.assertEqual(builds(result), set(self.base))
        self.assertEqual(result["rescan"], [])
        self.assertEqual(result["allocator-digest"], "")
        self.assertTrue(all("candidate" not in build for build in
                            [result["allocator-spec"], *result["releases"], *result["allocator-releases"]]))
        published.assert_not_called()
        candidates.assert_not_called()
        probe.assert_not_called()

    def test_shared_and_targeted_inputs(self):
        cases = {
            "containers/common/upgrade-alpine": {"home-assistant", "invoice-ninja"},
            "containers/common/fetch-go-release": {"crowdsec", "step-ca"},
            "containers/common/check-elf": {ALLOCATOR, "nginx"} | self.consumers,
            ".github/workflows/actions.lock": set(self.base),
            "containers/.dockerignore": self.base.keys() - {
                "bulwark", "certbot", "emdash", "ente-server", "ente-web", "garage", "postgres",
            },
            "containers/ente-server/Containerfile": {"ente-server"},
            "containers/ente-web/Containerfile": {"ente-web"},
            "containers/garage/Containerfile": {"garage"},
            "containers/postgres/Containerfile": {"postgres"},
            "containers/bulwark/Containerfile": {"bulwark"},
            "containers/hardened-malloc/select-release": {ALLOCATOR} | self.consumers,
        }
        with patch.object(planner, "published", return_value=DIGEST):
            for path, names in cases.items():
                with self.subTest(path=path):
                    self.assertEqual(builds(planner.plan(self.change(path), self.base)), names)

    def test_allocator_tag_and_consumer_only(self):
        newer = planner.inventory(self.files, CATALOG, "c" * 40, SERIES)
        self.assertEqual(builds(planner.plan(newer, self.base)), {ALLOCATOR} | self.consumers)
        with patch.object(planner, "published", return_value=DIGEST):
            selected = planner.plan(self.change("containers/mosquitto/Containerfile"), self.base)
        self.assertEqual(builds(selected), {"mosquitto"})
        self.assertEqual(selected["allocator-digest"], DIGEST)

    def test_series_change_is_local_to_image(self):
        catalog = [dict(s, series=s["series"] + ".999") if s["image"] == "paperless" else s for s in CATALOG]
        updated = planner.inventory(self.files, catalog, TAG, SERIES)
        self.assertEqual(builds(planner.plan(updated, self.base)), {"paperless"})

    def test_snapshot_requires_full_inventory_and_exact_releases(self):
        with patch.object(planner, "published", lambda spec: None if spec["image"] == "clickhouse" else DIGEST):
            selected = planner.plan(self.base)
        labels = {"io.napiany.build-inputs": self.base["clickhouse"]["key"],
                  "io.napiany.build-run-number": "45", "org.opencontainers.image.revision": "main-sha"}
        with patch.object(planner, "inspect", return_value={"Digest": DIGEST, "Labels": labels}):
            self.assertEqual(planner.verify(selected, CATALOG, "main-sha", "45").keys(), self.base.keys())
            with self.assertRaisesRegex(ValueError, "does not match"):
                planner.verify(selected, CATALOG, "main-sha", "46")
            selected["rescan"][0]["digest"] = "sha256:" + "1" * 64
            with self.assertRaisesRegex(ValueError, "Tag changed"):
                planner.verify(selected, CATALOG, "main-sha", "45")
            selected["rescan"].pop()
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                planner.verify(selected, CATALOG, "main-sha", "45")


class AlpineRefreshTest(unittest.TestCase):
    def make_inventory(self, root):
        for path, data in {
            "etc/apk/repositories": "# stable\nhttp://cdn.alpinelinux.org/v3.25/main\n"
                                    "@extra https://dl-cdn.alpinelinux.org/alpine/v3.25/community\n"
                                    "https://example.net/v3.25/main\n",
            "lib/apk/db/installed": "C:Q1ZnBnBbh18PoQFtCiO2J4K4Cemv4=\nP:busybox\nV:1.0-r0\n"
                                    "A:x86_64\nS:1\nI:1\nF:bin\n\n",
        }.items():
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(data)
        return planner.apk_refresh.record(root)

    def test_checks_only_official_signed_repositories(self):
        with tempfile.TemporaryDirectory() as folder:
            inventory = self.make_inventory(Path(folder))
        apk = subprocess.CompletedProcess([], 0, "Installed: Available:\nbusybox-1.0-r0 < 1.1-r0\n", "")
        with patch.object(planner.apk_refresh.subprocess, "run", return_value=apk) as run:
            self.assertEqual(["busybox-1.0-r0 < 1.1-r0"], planner.apk_refresh.available_updates(inventory, "probe"))
        self.assertIn("https://cdn.alpinelinux.org/v3.25/main", run.call_args.args[0])
        self.assertIn("https://dl-cdn.alpinelinux.org/alpine/v3.25/community", run.call_args.args[0])
        self.assertNotIn("https://example.net/v3.25/main", run.call_args.args[0])
        self.assertNotIn("F:bin", run.call_args.kwargs["input"])
        apk.returncode = 1
        apk.stderr = "BAD signature"
        with patch.object(planner.apk_refresh.subprocess, "run", return_value=apk):
            with self.assertRaisesRegex(RuntimeError, "BAD signature"):
                planner.apk_refresh.available_updates(inventory, "probe")

    def test_only_stale_alpine_targets_rebuild(self):
        selection = SelectionTest()
        selection.setUp()

        def registry(image, *, selecting):
            self.assertTrue(selecting)
            labels = {"io.napiany.build-inputs": image["key"]}
            if image["image"] in {"nginx", "grafana"}:
                labels[planner.apk_refresh.LABEL] = image["image"]
            return {"Digest": DIGEST, "Labels": labels}

        def updates(label, probe):
            return ["openssl"] if label == "grafana" else []

        with patch.object(planner, "inspect", side_effect=registry), patch.object(
                planner.apk_refresh, "available_updates", side_effect=updates):
            self.assertFalse(builds(planner.plan(selection.base)))
            plan = planner.plan(selection.base, probe="probe")
            self.assertEqual({"grafana"}, builds(plan))
            self.assertEqual(DIGEST, plan["allocator-digest"])
            self.assertEqual(selection.base.keys() - {"grafana"}, {r["image"] for r in plan["rescan"]})


class HandoffTest(unittest.TestCase):
    def setUp(self):
        repo = {"full_name": planner.REPOSITORY}
        self.pr = {"merged_at": "today", "merge_commit_sha": "main", "number": 23,
                   "base": {"ref": "main"}, "head": {"repo": repo, "sha": "head"}}
        self.run = {"event": "pull_request", "conclusion": "success", "head_sha": "head",
                    "head_repository": repo, "path": ".github/workflows/containers.yml",
                    "id": 13, "run_number": 10, "run_attempt": 2, "referenced_workflows": [{
                        "ref": "refs/pull/23/merge", "sha": "tested",
                        "path": f"{planner.REPOSITORY}/.github/workflows/container-image.yml@tested"}]}
        self.artifact = {"name": "paperless-oci-2", "id": 33, "expired": False, "digest": DIGEST}

    def lookup(self, tree_id="tree"):
        responses = [[self.pr], {"workflow_runs": [self.run]}, self.run,
                     {"tree": {"sha": "tree"}}, {"artifacts": [self.artifact]}]
        with patch.object(planner, "api", side_effect=responses):
            return planner.candidates("main", tree_id)

    def test_only_exact_successful_merge_tree(self):
        self.assertEqual(self.lookup()["paperless"], {
            "id": 33, "run": 13, "number": 10, "attempt": 2, "revision": "tested"})
        self.assertFalse(self.lookup("different"))
        self.run["conclusion"] = "failure"
        self.assertFalse(self.lookup())
        self.run["conclusion"] = "success"
        self.run["referenced_workflows"][0]["ref"] = "refs/pull/42/merge"
        self.assertFalse(self.lookup())

    def test_pr_update_excludes_changed_recipe_and_requires_the_same_producer(self):
        new = {"containers/clickhouse/Containerfile": "changed"}
        eligible = planner.reusable_targets(new, {}, CATALOG)
        self.assertIn("paperless", eligible)
        self.assertNotIn("clickhouse", eligible)
        for path in ("containers/hardened-malloc/select-release", ".github/workflows/container-image.yml",
                     "containers/plan-builds.py", "containers/images.json"):
            self.assertFalse(planner.reusable_targets({path: "changed"}, {}, CATALOG))

    def test_no_forks_or_stale_artifacts(self):
        for change in ({"expired": True}, {"name": "paperless-oci-1"}, {"digest": None}):
            with patch.dict(self.artifact, change):
                self.assertFalse(self.lookup())
        self.pr["head"]["repo"] = {"full_name": "fork/infrastructure"}
        self.assertFalse(self.lookup())

    def test_relabel_only_changes_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            layout = Path(folder)
            blobs = layout / "blobs" / "sha256"
            blobs.mkdir(parents=True)

            def write(data):
                data = json.dumps(data).encode()
                digest = hashlib.sha256(data).hexdigest()
                (blobs / digest).write_bytes(data)
                return {"digest": "sha256:" + digest, "size": len(data)}

            def read(ref):
                return json.loads((blobs / ref["digest"][7:]).read_bytes())

            config = write({"config": {"Labels": {"rev": "pr"}, "User": "1000:1000"}})
            manifest = write({"config": config, "layers": [{"digest": DIGEST}]})
            index = layout / "index.json"
            index.write_text(json.dumps({"manifests": [manifest]}))
            with self.assertRaises(ValueError):
                reuse.relabel(layout, {"rev": "other"}, {})
            reuse.relabel(layout, {"rev": "pr"}, {"rev": "main"})
            updated = read(json.loads(index.read_bytes())["manifests"][0])
            self.assertEqual(updated["layers"], read(manifest)["layers"])
            self.assertEqual(read(updated["config"])["config"], {"Labels": {"rev": "main"}, "User": "1000:1000"})


if __name__ == "__main__":
    unittest.main()
