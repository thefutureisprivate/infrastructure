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

After all images publish, the workflow matches the scan receipts to the exact
digests served by the registry. It uploads one aggregate only when every image
has two valid reports from the matching image. When a vulnerability disappears
from every image, the next complete report can close its alert. When a scan or
build fails, the workflow leaves the previous snapshot in GitHub.

The GitHub-reviewed Advisory Database supplies CVE and GHSA aliases. Verified
aliases share one canonical identifier, with CVE preferred when available.
The identifier determines the alert fingerprint. The digest and package details
record what was affected in the latest snapshot. Use the raw JSON artifacts for
full scanner evidence.
