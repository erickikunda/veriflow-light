# PR scan language setup

The packaged catalog supports Java, C#, Python, JavaScript, TypeScript, Go, Rust, C and C++.
All packaged profile descriptors, query files, evidence gates and parser dependencies are
included. `veriflow cwes` lists the current language/CWE routes. Kotlin is not supported.

## Local tools

Use the pinned Joern distribution and JDK. See `containers/joern-toolchain.json` for Linux
ARM64 pins and `scripts/joern/release.json` for the upstream macOS archive. Verify archive
hashes before extraction. Keep trusted tools outside the state directory and scanned source.

- Java, Python, JavaScript, TypeScript, Go, C and C++ use the Joern frontends directly.
- C# requires the repair described in `scripts/joern/csharp-repair/README.md`. The builder
  and pinned source manifest are included. Pass `--joern-repair-dir <repair-output>`.
- Rust requires the pinned compiler, Cargo and Rust source component. See
  `scripts/joern/rust-toolchain.json` (macOS) or `rust-linux-toolchain.json` (Linux).
  Pass `--rust-home <toolchain-root>`. Scans do not build the submitted application.

For the API, set `joern_home`, `joern_repair_dir` and `rust_home` in the operator config.
Missing tools must remain a scan failure or coverage gap, never a successful empty scan.

## Linux ARM64 image with all languages

Place these operator inputs in the ignored `work/container-inputs/` directory:

- `jdk-linux-arm64.tar.gz` and `joern-linux-arm64.zip`, with the toolchain manifest hashes.
- `rust-linux-arm64.tar.xz` and `rust-src.tar.xz`, with the Rust Linux manifest hashes.
- `AstCreator.scala`, from the URL and hash in the C# repair manifest.

The Docker recipes verify the archive hashes. The C# builder verifies both source hashes.
No credentials or runtime state belong in these inputs.

```sh
uv build --wheel
docker build -f containers/Containerfile.joern -t veriflow-light:joern-base .
docker build -f containers/Containerfile.languages -t veriflow-light:languages .
docker build -f containers/Containerfile.pr-scan-api \
  --build-arg BASE=veriflow-light:languages -t veriflow-light:api .
```

The all-language layer uses the pinned UBI 10 runtime because the Rust frontend requires
newer glibc than UBI 9 provides. Configure the API with:

```json
{
  "joern_home": "/opt/joern-cli",
  "joern_repair_dir": "/opt/veriflow/csharp-repair",
  "rust_home": "/opt/rust"
}
```

These fields are part of the full operator configuration, not a complete configuration.
See [the API guide](pr-scan-api.md) for host credentials, callers and model settings.
The language layer supplies tools; it does not establish full language coverage or
production qualification. Native PR fixture scripts record bounded expectations. Build the test layer and run:

```sh
docker build -f containers/Containerfile.acceptance -t veriflow-light:acceptance .
uv run python scripts/validate_container.py work/language-acceptance \
  --suite pr-scan-languages --image veriflow-light:acceptance
uv run python scripts/validate_container.py work/api-acceptance \
  --suite pr-scan-api --image veriflow-light:api
```

Acceptance disables external networking and runs as an arbitrary non-root UID.
