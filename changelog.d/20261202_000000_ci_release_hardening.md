### Fixed
- Validate Rust at the declared MSRV and find crate archives using Cargo's effective target directory.
- Preserve independent checks per push, verify incremental change ranges, and preserve artifact directories when downloading by pattern.
- Audit locked Cargo, npm and Python dependencies before publishing releases and run pre-commit hooks in CI.
- Require explicit opt-in for crates.io Trusted Publishing and verify the tool versions supplied by pinned installer actions.
