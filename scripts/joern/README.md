# Pinned PR scan tools

`release.json` pins the macOS Joern archive. `rust-toolchain.json` and
`rust-linux-toolchain.json` pin the Rust compiler and source archives.
`csharp-repair/manifest.json` pins the C# frontend source and the repair.

Use the setup instructions in [language setup](../../docs/guides/languages.md).
The production query files are packaged under `src/veriflow/queries/`.
Native PR acceptance uses `scripts/validate_pr_scan_languages.py` in a restricted container.
