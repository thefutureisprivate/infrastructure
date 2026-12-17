#!/usr/bin/env python3
"""Exercise report coverage, verified aliases, and stable SARIF identity."""

import hashlib
import importlib
import json
from pathlib import Path
import tempfile
import unittest


scanner = importlib.import_module("aggregate-vulnerabilities")
CVE = "CVE-2099-10001"
GHSA = "GHSA-2222-3333-4444"
OTHER = "CVE-2099-10002"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


class AggregateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.artifacts = root / "artifacts"
        self.artifacts.mkdir()
        self.advisories = root / "advisories"
        self.advisories.mkdir()
        write_json(self.advisories / f"{GHSA}.json", {
            "id": GHSA, "aliases": [CVE], "related": [OTHER], "details": "Reviewed description",
        })
        other_ghsa = "GHSA-5555-6666-7777"
        write_json(self.advisories / f"{other_ghsa}.json", {
            "id": other_ghsa, "aliases": [CVE, OTHER], "withdrawn": "2099-01-01T00:00:00Z",
        })

    def record(self, target, digest, *, trivy=(), grype=(), attempt=1):
        path = self.artifacts / f"{target}-vulnerability-reports-{attempt}"
        path.mkdir()
        trivy_report = {
            "SchemaVersion": 2, "ArtifactType": "container_image", "ArtifactName": target,
            "Metadata": {},
        }
        if target != "hardened-malloc":
            trivy_report["Results"] = [{"Vulnerabilities": [{
                "VulnerabilityID": identifier, "PkgName": "example", "InstalledVersion": "1.0",
                "Severity": severity, "FixedVersion": fixed, "Description": "Trivy description",
            } for identifier, severity, fixed in trivy]}]
        grype_report = {"descriptor": {"name": "grype"}, "matches": [{
            "vulnerability": {
                "id": identifier, "severity": severity, "description": "Grype description",
                "fix": {"versions": fixed},
            },
            "artifact": {"name": "example", "version": "1.0"},
            "relatedVulnerabilities": [{"id": CVE}],
        } for identifier, severity, fixed in grype]}
        write_json(path / "trivy.json", trivy_report)
        write_json(path / "grype.json", grype_report)
        receipt, _ = scanner.reports(path, digest, target == "hardened-malloc")
        write_json(path / "image-scan.json", receipt)
        return path

    def aggregate(self, **images):
        return scanner.aggregate(self.artifacts, images, self.advisories)["runs"][0]

    def test_merges_verified_aliases_and_keeps_unfixed_findings(self):
        self.record("nginx", DIGEST_A, trivy=[(CVE, "MEDIUM", "1.1, 1.2")],
                    grype=[(OTHER, "Low", []), (GHSA, "Critical", ["1.2"])])
        self.record("alloy", DIGEST_B, grype=[(GHSA.upper(), "Unknown", [])])
        run = self.aggregate(nginx=DIGEST_A, alloy=DIGEST_B)
        self.assertEqual("Container Vulnerability Scanner", run["tool"]["driver"]["name"])
        self.assertEqual("container-vulnerabilities/", run["automationDetails"]["id"])
        merged, low = run["results"]
        self.assertEqual([CVE, OTHER], [merged["ruleId"], low["ruleId"]])
        message = merged["message"]["text"]
        for detail in ("CRITICAL", "Reviewed description", "https://nvd.nist.gov/", "[alloy](1)",
                       "[nginx](2)", DIGEST_A, DIGEST_B, "example 1.0", "1.1, 1.2", "Grype, Trivy"):
            self.assertIn(detail, message)
        self.assertEqual(
            ["containers/alloy/Containerfile", "containers/nginx/Containerfile"],
            [location["physicalLocation"]["artifactLocation"]["uri"] for location in merged["relatedLocations"]],
        )
        self.assertIn("LOW", low["message"]["text"])
        self.assertIn("no fix reported", low["message"]["text"])

    def test_official_go_alias_keeps_the_cve_fingerprint(self):
        index = self.artifacts.parent / "go.json"
        go_id = "GO-2099-1001"
        write_json(index, [{"id": go_id, "aliases": [CVE], "related": [OTHER]}])
        self.record("grafana", DIGEST_A, trivy=[(CVE, "HIGH", "1.1")],
                    grype=[(go_id, "Medium", ["1.2"]), (OTHER, "Low", [])])
        report = scanner.aggregate(self.artifacts, {"grafana": DIGEST_A}, self.advisories, index)
        first, second = report["runs"][0]["results"]
        self.assertEqual([CVE, OTHER], [first["ruleId"], second["ruleId"]])
        self.assertIn("1.1, 1.2 (Grype, Trivy)", first["message"]["text"])
        self.assertEqual(hashlib.sha256(CVE.encode()).hexdigest() + ":1",
                         first["partialFingerprints"]["primaryLocationLineHash"])
        write_json(index, [])
        with self.assertRaisesRegex(ValueError, "No Go advisory records"):
            scanner.aggregate(self.artifacts, {"grafana": DIGEST_A}, self.advisories, index)

    def test_only_the_mariadb_compatibility_link_is_excluded(self):
        path = self.record("mariadb", DIGEST_A, grype=[(CVE, "High", ["1.2"])])
        report = scanner.load(path / "grype.json")
        false_match = report["matches"][0]
        false_match["vulnerability"].update(namespace="nvd:cpe", description="Oracle MySQL Server")
        false_match["artifact"] = {
            "name": "mysql", "version": "13.1.2", "type": "binary", "purl": "pkg:generic/mysql@13.1.2",
            "cpes": ["cpe:2.3:a:oracle:mysql:13.1.2:*:*:*:*:*:*:*"],
            "locations": [{"path": "/usr/local/bin/mariadb", "accessPath": "/usr/local/bin/mysql"}],
        }

        def save():
            write_json(path / "grype.json", report)
            receipt, _ = scanner.reports(path, DIGEST_A, False)
            write_json(path / "image-scan.json", receipt)

        save()
        self.assertEqual([], self.aggregate(mariadb=DIGEST_A)["results"])
        self.assertEqual(1, len(scanner.load(path / "grype.json")["matches"]))
        false_match["artifact"]["locations"][0]["path"] = "/usr/local/bin/mysql"
        save()
        self.assertEqual(CVE, self.aggregate(mariadb=DIGEST_A)["results"][0]["ruleId"])
        false_match["artifact"]["locations"][0]["path"] = "/usr/local/bin/mariadb"
        false_match["vulnerability"]["description"] = "MariaDB Server is affected"
        save()
        self.assertEqual(CVE, self.aggregate(mariadb=DIGEST_A)["results"][0]["ruleId"])

    def test_identity_survives_changes_and_empty_snapshots(self):
        self.record("nginx", DIGEST_A, trivy=[(CVE, "MEDIUM", "")])
        self.record("alloy", DIGEST_B)
        initial, = self.aggregate(nginx=DIGEST_A, alloy=DIGEST_B)["results"]
        self.record("alloy", DIGEST_A, grype=[(GHSA, "High", ["2.0"])], attempt=2)
        updated, = self.aggregate(nginx=DIGEST_A, alloy=DIGEST_A)["results"]
        self.record("nginx", DIGEST_B, attempt=2)
        reduced, = self.aggregate(nginx=DIGEST_B, alloy=DIGEST_A)["results"]
        self.record("alloy", DIGEST_B, attempt=3)
        self.assertEqual([], self.aggregate(nginx=DIGEST_B, alloy=DIGEST_B)["results"])
        self.record("alloy", DIGEST_A, grype=[(GHSA, "Negligible", [])], attempt=4)
        reintroduced, = self.aggregate(nginx=DIGEST_B, alloy=DIGEST_A)["results"]
        expected = hashlib.sha256(CVE.encode()).hexdigest() + ":1"
        for result in (initial, updated, reduced, reintroduced):
            self.assertEqual(CVE, result["ruleId"])
            self.assertEqual(expected, result["partialFingerprints"]["primaryLocationLineHash"])
            self.assertEqual("containers/SECURITY.md",
                             result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"])
        self.assertNotEqual(initial["message"], updated["message"])
        self.assertNotIn("[nginx]", reduced["message"]["text"])
        self.assertIn("NEGLIGIBLE", reintroduced["message"]["text"])

    def test_rejects_missing_stale_and_mutated_reports(self):
        self.record("nginx", DIGEST_A)
        with self.assertRaisesRegex(ValueError, "Missing scanner artifacts"):
            self.aggregate(nginx=DIGEST_A, alloy=DIGEST_B)
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.aggregate(nginx=DIGEST_B)
        path = self.record("nginx", DIGEST_A, attempt=2)
        (path / "grype.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.aggregate(nginx=DIGEST_A)
        (path / "grype.json").unlink()
        with self.assertRaisesRegex(ValueError, "grype.json"):
            self.aggregate(nginx=DIGEST_A)

    def test_qualified_empty_scratch_scan(self):
        self.record("hardened-malloc", DIGEST_A)
        self.assertEqual([], self.aggregate(**{"hardened-malloc": DIGEST_A})["results"])


if __name__ == "__main__":
    unittest.main()
