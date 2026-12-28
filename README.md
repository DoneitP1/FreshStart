# FreshStart

**Catch broken Python wheels before your users do.**

A zero-runtime-dependency developer CLI to verify the exact package you ship:
validate wheel integrity, install it into a clean temporary Python environment,
smoke-test imports and command-line entry points, compare it with the
previous release, and enforce a version-controlled artifact contract.

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Tests](https://github.com/DoneitP1/FreshStart/actions/workflows/ci.yml/badge.svg)](https://github.com/DoneitP1/FreshStart/actions/workflows/ci.yml)

| Before release | FreshStart |
|---|---|
| Unit tests pass, but a wheel forgot a module. | Test the installed wheel from an empty consumer directory. |
| A command disappears between releases. | Compare old/new artifacts and flag removed console scripts. |
| A required package-data file is missing. | Enforce a declared release contract before running code. |
| ZIP or RECORD content was damaged. | Verify file sizes and hashes without executing code. |

## See it fail, then pass

These are abbreviated outputs from the included synthetic demo. Both wheels
install; only one imports successfully.

```text
FreshStart · freshstart-demo 0.1.0 [consumer]
PASS  integrity: verified 5 RECORD digests and sizes
PASS  install: exit 0
PASS  import freshstart_demo: exit 0
PASS  entrypoint freshstart-demo: exit 0
PASS
```

```text
FreshStart · freshstart-demo 0.2.0 [consumer]
PASS  install: exit 0
FAIL  import freshstart_demo: exit 1
ModuleNotFoundError: No module named 'freshstart_demo.missing'
Next: Check whether the missing module ships in the wheel or is declared as a runtime dependency.
FAIL
```

## Try it locally

Requires Python 3.10+ with standard-library `venv` and `ensurepip` modules.
No account, tokens or third-party runtime packages required.

```bash
git clone https://github.com/DoneitP1/FreshStart.git
cd FreshStart
python demo/run_demo.py
```

The demo generates two self-contained synthetic wheels, explicitly runs their
consumer checks in disposable virtual environments, then compares releases.
It expects two successful checks and three deliberately failing checks, and exits
zero only when the results match those expectations. Pip package-index access is
disabled. This demo does not publish anything.

Or run each smoke check directly:

```bash
python demo/make_wheels.py
python -m freshstart demo/dist/freshstart_demo-0.1.0-py3-none-any.whl --run --import freshstart_demo
python -m freshstart demo/dist/freshstart_demo-0.2.0-py3-none-any.whl --run --import freshstart_demo
```

## Use on your own project

Build a wheel with your project's normal build tool first (for example,
`python -m build --wheel`; this command is not part of FreshStart).

```bash
# Inspect only; no package code executes.
python -m freshstart dist/my_package-1.0.0-py3-none-any.whl

# Explicitly execute smoke checks on a trusted wheel.
python -m freshstart dist/my_package-1.0.0-py3-none-any.whl \
  --run --import my_package --entrypoint my-tool

# Local wheels for dependencies, JSON for CI.
python -m freshstart dist/my_package-1.0.0-py3-none-any.whl \
  --run --import my_package --wheelhouse ./dependency-wheels --json
```

Console scripts are tested with `--help` by default. When a command needs
different arguments, provide a JSON array for its named `--entrypoint`:

```bash
python -m freshstart dist/my_package-1.0.0-py3-none-any.whl \
  --run --entrypoint my-tool --entrypoint-args my-tool '["--version"]'
```

Each array item is passed as one argument directly to the command, without
a shell splitting or expanding it. Use `[]` to run with no arguments.
Repeat `--entrypoint-args NAME JSON` for different selected entrypoints;
it requires explicit `--run` and a matching `--entrypoint`. Use shell-appropriate
quoting for the JSON array.

To install the CLI itself locally:
```bash
python -m pip install .
freshstart --help
```

## Compare a release before publishing (new in v0.2)

```bash
python demo/make_wheels.py
python -m freshstart demo/dist/freshstart_demo-0.2.0-py3-none-any.whl \
  --compare demo/dist/freshstart_demo-0.1.0-py3-none-any.whl \
  --fail-on-removed-entrypoints --json
```

The synthetic old release includes a `freshstart-demo` command; the candidate
removes its module and command. The comparison lists added, removed and changed
payload files using verified content hashes. It also flags removed console scripts
and changed targets for commands that keep their names. The JSON field
`comparison.changed_entrypoints` lists each name and its previous and current
targets. A changed target is a warning even in strict mode. The opt-in strict
flag turns a removed command into a failure. An intentional breaking change can still be legitimate: review the
report, rather than treating every file removal as incompatible.
The two wheels must declare the same distribution. No previous-release wheel
code executes. The comparison uses only local files and excludes versioned
`dist-info` metadata from payload counts.

Use `--compare PREVIOUS_WHEEL --show-files` to see which payload files were
added, changed or removed in the text report. Each list shows the first 10
paths in alphabetical order and the number omitted. Removed files keep
their usual warning. `--json` always includes the complete lists.

## Release contracts (new in v0.3)

Keep a small JSON file in your repository that describes what a release artifact
must include. The contract never executes code and is evaluated only after
archive integrity passes.

```json
{
  "package": "my-package",
  "required_files": ["my_package/data/*.json", "*.dist-info/METADATA"],
  "forbidden_files": ["*.pyc", "*/__pycache__/*"],
  "required_entrypoints": ["my-tool"],
  "max_size_bytes": 10485760,
  "max_uncompressed_bytes": 52428800
}
```

```bash
python -m freshstart dist/my_package-1.0.0-py3-none-any.whl \
  --contract release-contract.json --json
```

Supported optional keys:

| Key | Meaning |
|---|---|
| `package` | Expected distribution name (case-insensitive, hyphens/underscores/dots normalized). |
| `version` | Exact metadata version string, if the release pipeline supplies one. |
| `required_files` | Each archive-relative glob must match at least one file. |
| `forbidden_files` | No archive file may match these globs. |
| `required_entrypoints` | Require declared console-script names without running them. |
| `max_size_bytes` | Maximum compressed wheel size, in bytes. |
| `max_uncompressed_bytes` | Maximum sum of members' uncompressed sizes, in bytes. |

Globs use Python's case-sensitive `fnmatch` syntax: `*` can match slash
characters; patterns are matched against stored archive paths, not the host
filesystem. Use actual wheel paths including `dist-info` when desired.
Unknown keys, duplicate keys and invalid rules produce CLI argument errors
(exit 2). Any contract failure produces exit 1 and blocks explicitly requested
consumer execution until fixed. A contract is not a security scanner; it checks
only the rules that you specify. JSON reports now use schema version 3 and include
the contract filename and measured compressed/uncompressed sizes.

Try the included contract against the good and deliberately broken demo wheels:

```bash
python demo/make_wheels.py
python -m freshstart demo/dist/freshstart_demo-0.1.0-py3-none-any.whl --contract demo/release-contract.json
python -m freshstart demo/dist/freshstart_demo-0.2.0-py3-none-any.whl --contract demo/release-contract.json
```

### Validate contracts in your editor

Use the [release contract schema](schemas/release-contract.schema.json) for
field completion and inline diagnostics. For example, from a checkout, add
this association to `.vscode/settings.json` (or merge it into `json.schemas`):

```json
{
  "json.schemas": [
    {
      "fileMatch": ["/release-contract.json", "/demo/release-contract.json"],
      "url": "./schemas/release-contract.schema.json"
    }
  ]
}
```

For another project, copy the schema locally and adjust those paths. Associate
the file **outside** the contract: putting `"$schema"` in the contract itself
would add an unknown key. All validation rules are in the schema file; there
are no remote schema references to resolve for the contract fields.

For example, `{"required_files": ["pkg/*.json"], "max_size_bytes": 1024}` is a
valid contract. `{"required_files": ["../pkg/*.json"], "max_size_bytes": "1024"}`
is not: file globs must be archive-relative without a `..` component, and the
limit must be an integer, not a quoted string.

Editor validation checks the parsed JSON, not the source bytes or the wheel.
The CLI also enforces the 64 KiB UTF-8 input limit, rejects repeated object
keys, and requires integer JSON literals for byte limits (`1.0` and `1e3`
are not accepted). A structurally valid contract can still fail if its package
name, globs, entry points or size budgets do not match the actual wheel.

### Inspect a whole release directory

When a release produces several platform wheels, check them together without
installing or executing any package:

```bash
python -m freshstart --batch dist/
python -m freshstart --batch dist/ --contract release-contract.json --json
```

Batch mode inspects regular `.whl` files directly in the selected local directory,
in filename order. It ignores other files and nested directories, refuses wheel
symlinks, and applies the same optional contract to each wheel. It does **not**
support runtime smoke checks or release comparisons.

The JSON report has `mode: "batch"`, a `summary` with `total`, `passed`, and
`failed` counts, and a `results` array of ordinary per-wheel static reports.
Exit status is 0 if all wheels pass, 1 if any wheel fails, or 2 for invalid or
empty input. All wheels are checked even when one fails.

## What it checks

- Static wheel structure, metadata and RECORD path coverage.
- The filename's compatibility tags must match the expanded `Tag` headers in
  `WHEEL`. This checks consistency only. A matching wheel may still be
  incompatible with the current interpreter or platform.
- **v0.2:** stream and verify each RECORD content hash and size before installation.
- **v0.2:** validate declared console script syntax and warn about missing target modules; dependencies may provide those modules.
- **v0.2:** optional local previous-release comparison and actionable failed-step hints.
- A fresh virtual environment with a temporary HOME and no user site packages.
- Installation from the exact local wheel, with pip's package index disabled.
- `pip check` for dependency conflicts/missing requirements.
- Explicit module imports and CLI smoke checks (default `--help` or supplied arguments).
- Exit status, bounded failure output, per-step timeout and JSON reporting.

No source checkout is added to the consumer's import path. The inspected wheel
is not modified. The temporary environment is removed after the run.
Exit codes: **0** checks passed; **1** check failed; **2** invalid CLI arguments.

## Trust boundary

**A virtual environment is not a security sandbox.** `--run` executes code from
the target wheel and dependencies under your OS user permissions, including
potential Python startup hooks. Only run trusted artifacts in an environment
where you are comfortable executing them. For untrusted code use a properly
isolated container/VM with filesystem and network restrictions.
FreshStart does not pass your ordinary shell environment into the smoke subprocesses.
It disables package-index lookup, rejects direct-reference wheel dependencies,
and accepts local dependency wheels. It does not enforce network isolation.
Failure output can contain data emitted by package code; review before sharing.
Static inspection checks archive structure and verifies the wheel's own RECORD
digests, not an independent digital signature or cryptographic authenticity.
An attacker can rewrite both a file and its RECORD. It cannot prove a package is
safe. v0.2 bounds compressed and uncompressed archive sizes to 512 MiB,
member count to 100,000, and individual metadata reads to 2 MiB.
It accepts the supported SHA-2/SHA-3/BLAKE2 hash algorithms, rejects missing
digests except RECORD itself and legacy signature sidecars, and is not a full
wheel-specification validator. Larger ML wheels are currently outside scope.
Explicit smoke checks are not inferred; choose representative imports/CLIs.

## CI

Run the command in a job after the trusted project's normal wheel build, e.g.:

```yaml
- name: Build wheel
  run: python -m build --wheel
- name: First-install smoke check
  run: |
    python -m freshstart dist/my_package-1.0.0-py3-none-any.whl \
      --run --import my_package --json
```

This assumes FreshStart is available in the job's working environment; install
it from a trusted local checkout or wheel. It does not require a GitHub token.

## Why this exists

Package-build failures are not hypothetical. For example, the Universal
Dependencies tools project reported [missing packaged JSON data](https://github.com/UniversalDependencies/tools/issues/164)
in a wheel built from a release tag. FreshStart is a complementary release
smoke-test tool, not a claim that it detects every packaging failure.
Use representative import/CLI checks for your own distribution.

## Development

```bash
python -m unittest discover -s tests -v
```

The optional schema parity test uses a Draft 2020-12 validator. To include it
in a development environment, install `jsonschema>=4.18,<5` there before
running the suite; the CLI does not depend on it.

This version targets Python wheels only. Not yet implemented: source-package
building, npm, container builds, Windows integration verification, package
signatures, or automatic GitHub publishing. Linux end-to-end tests are included.

## Version history

- v0.3.0: static release contract (required/forbidden paths, identity, CLI names, size budgets); structured measurements and blocked runtime after failed preflight.
- v0.2.0: verified RECORD integrity; local release comparison; removed-command
  guard; static entrypoint diagnostics; actionable runtime failure hints.
- v0.1.0: initial archive inspection and clean consumer smoke tests.

MIT licensed. Contributions welcome.
