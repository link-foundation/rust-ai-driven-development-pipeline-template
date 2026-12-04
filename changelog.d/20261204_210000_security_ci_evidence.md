---
bump: patch
---

### Fixed

- Require successful code jobs from the current workflow attempt before shortening CI comparisons.
- Route Security scans by their changed inputs and retry outstanding scans on later pushes. Weekly and manual runs perform every scan.
- Disable CodeQL TRAP caching and fail the CodeQL gate when interpreter logs are missing or contain export errors, including errors absent from SARIF.
- Fail dependency graph checks when the comparison API remains inconclusive, and give administrators explicit instructions when the graph is disabled.
