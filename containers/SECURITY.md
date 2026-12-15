# Container vulnerabilities

GitHub Code Scanning shows one alert per canonical vulnerability across the
published image collection. Each alert lists the affected Containerfiles,
packages, installed and fixed versions, detecting scanners, and image digests.
It uses the highest severity reported by either scanner. Unfixed findings and
findings at every severity are included.

Trivy and Grype scan each candidate OCI image before publication. Their raw JSON
reports are kept as workflow artifacts for 30 days. Vulnerability findings
generate warnings and allow publication. A failing scanner, invalid report,
failed gVisor qualification, or missing build evidence blocks publication.

After publication, the workflow matches the scan receipts to the exact
digests served by the registry. It uploads one aggregate only when every image
has two valid reports from the matching image. When a vulnerability disappears
from every image, the next complete report can close its alert. When a scan or
build fails, the workflow leaves the previous snapshot in GitHub.

The GitHub-reviewed Advisory Database and the official Go vulnerability
database supply aliases. Verified CVE, GHSA, and Go aliases share one
canonical identifier, with CVE preferred when available.
The identifier determines the alert fingerprint. The digest and package details
record what was affected in the latest snapshot. Use the raw JSON artifacts for
full scanner evidence. The aggregate excludes the Grype Oracle MySQL matches
identified by MariaDB’s `mysql` compatibility link. MariaDB advisories
and findings on independent MySQL binaries remain in scope.

## When images rebuild

Each published image records a hash of its recipe directory, release settings,
shared workflow and action files, and declared inputs in `containers/images.json`.
Changes to the hardened_malloc tag or build inputs also affect its consumers.
List any new shared build input in the catalog when a recipe starts using it.

PR checks compare these inputs with the base commit. Marking a draft ready
does not start another build. Successful same-repository checks retain OCI
archives for seven days. A subsequent PR update can reuse an archive if only
other recipes or documentation changed. On merge, the release workflow checks
GitHub's recorded PR merge tree against the complete tree on main. Forks,
missing evidence, expired archives and mismatches fall back to source builds.

The read-only build job checks the archive's origin, target, series, inputs
and allocator layers. It updates the release labels, repeats the smoke test
and both scans, and generates a new SBOM. Only the main publication job can
attest, sign and advance a release tag.

Pushes to main, scheduled checks and manual runs compare each series with
GHCR. Missing or outdated images are built or promoted from a matching PR.
Unchanged images are scanned again by digest. A complete snapshot includes
both groups. This also catches missed releases after an interrupted run.

Each Alpine build records its installed APK package versions and official
stable repositories in its image metadata. The daily and manual workflows
compare that inventory with signed Alpine indexes using APK. If an installed
package has a newer version, the workflow rebuilds that image from its recipe
and applies the usual qualification, scanning and signing. A repository change
for an unrelated package leaves the image on the digest-based rescan path.
The check covers runtime packages. Dependabot still updates pinned build
inputs, and embedded runtimes and language packages follow their own pins.
