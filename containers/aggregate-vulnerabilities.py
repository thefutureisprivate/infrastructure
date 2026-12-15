#!/usr/bin/env python3
"""Build a GitHub Code Scanning snapshot from completed Trivy and Grype scans."""

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


SCANNERS = ("trivy", "grype")
SEVERITIES = ("UNKNOWN", "NEGLIGIBLE", "LOW", "MEDIUM", "HIGH", "CRITICAL")
GITHUB_SEVERITY = {
    "LOW": ("note", "1.0"),
    "MEDIUM": ("warning", "4.0"),
    "HIGH": ("error", "7.0"),
    "CRITICAL": ("error", "9.0"),
}
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
TARGET = r"[a-z0-9][a-z0-9-]*"
ARTIFACT = re.compile(rf"({TARGET})-vulnerability-reports-([1-9][0-9]*)")
CVE = re.compile(r"CVE-[0-9]{4}-[0-9]{4,}", re.IGNORECASE)
GHSA = re.compile(r"GHSA(?:-[23456789cfghjmpqrvwx]{4}){3}", re.IGNORECASE)
GO = re.compile(r"GO-[0-9]{4}-[0-9]{4,}", re.IGNORECASE)


def load(path):
    return json.loads(path.read_bytes())


def normalize(identifier):
    if CVE.fullmatch(identifier) or GO.fullmatch(identifier):
        return identifier.upper()
    if GHSA.fullmatch(identifier):
        return "GHSA-" + identifier[5:].lower()
    return identifier


def advisory_data(directory, go_index=None):
    """Use alias fields from reviewed GitHub advisories and the official Go database."""
    groups = {}
    descriptions = {}

    def representative(identifier):
        groups.setdefault(identifier, identifier)
        while groups[identifier] != identifier:
            groups[identifier] = groups[groups[identifier]]
            identifier = groups[identifier]
        return identifier

    def add_alias(identifier, alias):
        if CVE.fullmatch(alias) or GHSA.fullmatch(alias):
            first = representative(identifier)
            second = representative(normalize(alias))
            # The normalized order prefers CVE, then GHSA, then GO.
            groups[max(first, second)] = min(first, second)

    records = sorted(directory.rglob("GHSA-*.json"))
    if not records:
        raise ValueError("No reviewed advisory records are available")
    for path in records:
        record = load(path)
        identifier = record["id"]
        if record.get("withdrawn") or not GHSA.fullmatch(identifier):
            continue
        identifier = normalize(identifier)
        descriptions[identifier] = record.get("details") or record.get("summary") or ""
        for alias in record.get("aliases", []):
            add_alias(identifier, alias)

    if go_index is not None:
        go_records = load(go_index)
        if not isinstance(go_records, list) or not go_records:
            raise ValueError("No Go advisory records are available")
        for record in go_records:
            identifier = record["id"]
            if not GO.fullmatch(identifier):
                raise ValueError("Invalid Go advisory identifier")
            for alias in strings(record.get("aliases", [])):
                add_alias(normalize(identifier), alias)

    canonical = {identifier: representative(identifier) for identifier in groups}
    for identifier, description in sorted(descriptions.copy().items()):
        if description:
            descriptions.setdefault(canonical.get(identifier, identifier), description)
    return canonical, descriptions


@dataclass
class Finding:
    identifier: str
    package: str
    installed: str
    severity: str
    fixes: tuple
    description: str
    urls: tuple
    oracle_mysql_on_mariadb: bool = False


def oracle_mysql_on_mariadb(entry, package):
    # Syft can follow this compatibility link and assign the Oracle MySQL CPE
    # to the MariaDB client. Keep genuine MariaDB and independent MySQL matches.
    locations = package.get("locations", [])
    return (
        entry.get("namespace") == "nvd:cpe"
        and "Oracle MySQL" in (entry.get("description") or "")
        and package.get("type") == "binary"
        and package.get("name") == "mysql"
        and (package.get("purl") or "").startswith("pkg:generic/mysql@")
        and bool(package.get("cpes"))
        and all(isinstance(cpe, str) and cpe.startswith("cpe:2.3:a:oracle:mysql:") for cpe in package["cpes"])
        and bool(locations)
        and all(location.get("path") == "/usr/local/bin/mariadb"
                and location.get("accessPath") == "/usr/local/bin/mysql" for location in locations)
    )


def text_value(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty string in a scanner finding")
    return " ".join(value.split())


def strings(values):
    if not isinstance(values, list):
        raise ValueError("Expected an array of strings in a scanner finding")
    return tuple(text_value(value) for value in values)


def read_findings(scanner, report, allow_empty):
    if scanner == "trivy":
        if report["SchemaVersion"] != 2 or report["ArtifactType"] != "container_image":
            raise ValueError("Invalid Trivy image report")
        targets = report.get("Results")
        if (
            allow_empty and targets in (None, [])
            and report["Metadata"].get("OS") is None
            and text_value(report["ArtifactName"])
        ):
            return
        if not isinstance(targets, list) or not targets:
            raise ValueError("Missing Trivy scan targets")
        for target in targets:
            vulnerabilities = target.get("Vulnerabilities")
            if vulnerabilities is None:
                continue
            if not isinstance(vulnerabilities, list):
                raise ValueError("Invalid Trivy vulnerability list")
            for entry in vulnerabilities:
                fixes = entry.get("FixedVersion") or ""
                yield Finding(
                    text_value(entry["VulnerabilityID"]), text_value(entry["PkgName"]),
                    text_value(entry["InstalledVersion"]), text_value(entry["Severity"]),
                    tuple(fix.strip() for fix in fixes.split(",") if fix.strip()),
                    entry.get("Description") or entry.get("Title") or "",
                    (entry.get("PrimaryURL") or "",),
                )
        return

    if report["descriptor"]["name"] != "grype" or not isinstance(report["matches"], list):
        raise ValueError("Invalid Grype image report")
    for match in report["matches"]:
        entry, package = match["vulnerability"], match["artifact"]
        yield Finding(
            text_value(entry["id"]), text_value(package["name"]), text_value(package["version"]),
            text_value(entry["severity"]), strings(entry["fix"].get("versions") or []),
            entry.get("description") or "",
            (entry.get("dataSource") or "", *strings(entry.get("urls") or [])),
            oracle_mysql_on_mariadb(entry, package),
        )


def reports(directory, digest, allow_empty):
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("Invalid image manifest digest")
    receipt = {"digest": digest, "reports": {}}
    findings = {}
    for scanner in SCANNERS:
        report = (directory / f"{scanner}.json").read_bytes()
        receipt["reports"][scanner] = hashlib.sha256(report).hexdigest()
        findings[scanner] = list(read_findings(scanner, json.loads(report), allow_empty))
        for finding in findings[scanner]:
            if not isinstance(finding.description, str) or not all(isinstance(url, str) for url in finding.urls):
                raise ValueError("Invalid scanner advisory metadata")
    return receipt, findings


def snapshot(directory, images):
    if not isinstance(images, dict) or not images or any(not re.fullmatch(TARGET, target) for target in images):
        raise ValueError("Expected a nonempty map of published image names to digests")
    latest = {}
    for artifact in directory.iterdir():
        match = ARTIFACT.fullmatch(artifact.name)
        if not artifact.is_dir() or not match or match[1] not in images:
            raise ValueError(f"Unexpected scan artifact: {artifact.name}")
        target, attempt = match[1], int(match[2])
        if target not in latest or attempt > latest[target][0]:
            latest[target] = (attempt, artifact)
    if missing := images.keys() - latest.keys():
        raise ValueError("Missing scanner artifacts for: " + ", ".join(sorted(missing)))
    for target, digest in sorted(images.items()):
        artifact = latest[target][1]
        try:
            expected = load(artifact / "image-scan.json")
            actual, findings = reports(artifact, digest, target == "hardened-malloc")
            if expected != actual:
                raise ValueError("Scan receipt does not match the published digest and reports")
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise ValueError(f"{target}: {error}") from error
        yield target, digest, findings


@dataclass
class Occurrence:
    fixes: set = field(default_factory=set)
    scanners: set = field(default_factory=set)


@dataclass
class Vulnerability:
    severity: str = "UNKNOWN"
    description: str = ""
    url: str = ""
    affected: dict = field(default_factory=dict)

    def add(self, target, digest, scanner, finding):
        severity = finding.severity.upper()
        if severity in SEVERITIES and SEVERITIES.index(severity) > SEVERITIES.index(self.severity):
            self.severity = severity
        self.description = max(self.description, finding.description, key=len)
        if not self.url:
            for url in finding.urls:
                try:
                    parsed = urlsplit(url)
                except ValueError:
                    continue
                if parsed.scheme == "https" and parsed.hostname and not parsed.username:
                    self.url = url
                    break
        packages = self.affected.setdefault((target, digest), defaultdict(Occurrence))
        occurrence = packages[(finding.package, finding.installed)]
        occurrence.fixes.update(finding.fixes)
        occurrence.scanners.add(scanner.title())


def physical_location(path):
    return {"artifactLocation": {"uri": path, "uriBaseId": "%SRCROOT%"}, "region": {"startLine": 1}}


def sarif_text(value):
    # Only the link IDs produced below should be interpreted as related locations.
    return re.sub(r"([\\\[\]])", r"\\\1", " ".join(value.split()))


def render(vulnerabilities, descriptions):
    rules = []
    results = []
    for identifier, vulnerability in sorted(vulnerabilities.items()):
        severity = vulnerability.severity
        description = (
            descriptions.get(identifier) or vulnerability.description or "No description was supplied by the scanners."
        )
        if CVE.fullmatch(identifier):
            url = f"https://nvd.nist.gov/vuln/detail/{identifier}"
        elif GHSA.fullmatch(identifier):
            url = f"https://github.com/advisories/{identifier}"
        elif GO.fullmatch(identifier):
            url = f"https://pkg.go.dev/vuln/{identifier}"
        else:
            url = vulnerability.url

        level, score = GITHUB_SEVERITY.get(severity, ("note", None))
        rule = {
            "id": identifier,
            "shortDescription": {"text": f"{identifier} in container images"},
            "fullDescription": {"text": description},
            "defaultConfiguration": {"level": level},
            "properties": {"tags": ["security"]},
        }
        if url:
            rule["helpUri"] = url
            rule["help"] = {"text": f"{description}\n\nAdvisory: {url}"}
        if score:
            rule["properties"]["security-severity"] = score

        message = [f"{identifier} ({severity})", sarif_text(description)]
        if url:
            message.append(f"Advisory: {sarif_text(url)}")
        locations = []
        scanners = set()
        for link, ((target, digest), packages) in enumerate(sorted(vulnerability.affected.items()), start=1):
            locations.append({
                "id": link,
                "physicalLocation": physical_location(f"containers/{target}/Containerfile"),
            })
            message.append(f"[{target}]({link}) ({digest})")
            for (package, installed), occurrence in sorted(packages.items()):
                scanners.update(occurrence.scanners)
                fixes = sarif_text(", ".join(sorted(occurrence.fixes))) or "no fix reported"
                detectors = ", ".join(sorted(occurrence.scanners))
                message.append(
                    f"  {sarif_text(package)} {sarif_text(installed)}, fixed: {fixes} ({detectors})"
                )
        message.insert(2 if not url else 3, "Scanners: " + ", ".join(sorted(scanners)))
        results.append({
            "ruleId": identifier,
            "ruleIndex": len(rules),
            "level": level,
            "message": {"text": "\n".join(message)},
            "locations": [{"physicalLocation": physical_location("containers/SECURITY.md")}],
            "relatedLocations": locations,
            "partialFingerprints": {
                "primaryLocationLineHash": hashlib.sha256(identifier.encode()).hexdigest() + ":1",
            },
        })
        rules.append(rule)

    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "Container Vulnerability Scanner", "rules": rules}},
            "automationDetails": {"id": "container-vulnerabilities/"},
            "originalUriBaseIds": {"%SRCROOT%": {"uri": Path.cwd().as_uri() + "/"}},
            "results": results,
        }],
    }


def aggregate(directory, images, advisories, go_index=None):
    canonical, descriptions = advisory_data(advisories, go_index)
    vulnerabilities = defaultdict(Vulnerability)
    for target, digest, findings in snapshot(directory, images):
        for scanner, entries in findings.items():
            for finding in entries:
                if target == "mariadb" and finding.oracle_mysql_on_mariadb:
                    continue
                identifier = normalize(finding.identifier)
                vulnerabilities[canonical.get(identifier, identifier)].add(target, digest, scanner, finding)
    return render(vulnerabilities, descriptions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    receipt = commands.add_parser("receipt")
    receipt.add_argument("digest")
    receipt.add_argument("allow_empty_trivy", choices=("true", "false"))
    report = commands.add_parser("aggregate")
    report.add_argument("artifacts", type=Path)
    report.add_argument("images", type=Path)
    report.add_argument("advisories", type=Path)
    report.add_argument("output", type=Path)
    report.add_argument("--go-index", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "receipt":
            output, _ = reports(Path.cwd(), args.digest, args.allow_empty_trivy == "true")
            Path("image-scan.json").write_text(json.dumps(output) + "\n", encoding="utf-8")
        else:
            output = aggregate(args.artifacts, load(args.images), args.advisories, args.go_index)
            args.output.write_text(json.dumps(output, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Aggregated {len(output['runs'][0]['results'])} unique vulnerabilities.")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        parser.exit(1, f"Could not validate vulnerability scans: {error}\n")


if __name__ == "__main__":
    main()
