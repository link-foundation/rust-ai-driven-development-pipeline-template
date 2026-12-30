---
bump: patch
---

### Fixed
- Preserve complete Lychee autolinks and distinguish internal Rust CodeQL counters from analysis warnings.
- Reject stale or mixed runner retries, diagnose assigned timeouts and rotate portable macOS test images on automated retries.
- Install the pinned audit toolchain explicitly and isolate Codecov signer trust.
- Compile the locked package before versioning, surface publish verification errors and reject yanked releases.
