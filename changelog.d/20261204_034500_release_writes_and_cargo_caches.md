---
bump: patch
---

### Fixed

- Report Docker Hub upload cancellation separately from the verified write probe, and send cleanup credentials only to a safe same-origin URL.
- Publish the version commit and its annotated tag in one Git transaction. An advanced branch with a different tree needs its own CI validation before releasing.
- Keep Cargo dependency downloads in the CI caches without archiving build targets.
