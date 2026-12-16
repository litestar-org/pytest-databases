"""Run manifest-owned pytest nodes without shell interpolation.

Test commands use the active Python interpreter and a fixed argument vector.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from typing import TYPE_CHECKING

from scripts.ci.select_provider_tests import DEFAULT_PROVIDER_WORKERS, load_manifest, validate_manifest

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import Any


def build_compatibility_command(
    manifest: Mapping[str, Any],
    *,
    coverage: bool = False,
    workers: int | str = "auto",
) -> list[str]:
    """Build the engine-free compatibility pytest command."""
    dist = "load" if _uses_xdist(workers) else None
    return [
        *_pytest_prefix(coverage=coverage, workers=workers, dist=dist),
        *manifest["compatibility_test_paths"],
    ]


def build_provider_command(manifest: Mapping[str, Any], provider_id: str, *, coverage: bool = False) -> list[str]:
    """Build a pytest command for exactly one validated provider group."""
    providers = manifest["providers"]
    if provider_id not in providers:
        message = f"unknown provider: {provider_id}"
        raise ValueError(message)
    workers = int(providers[provider_id].get("workers", DEFAULT_PROVIDER_WORKERS))
    dist = "load" if workers > 1 else None
    return [
        *_pytest_prefix(coverage=coverage, workers=workers, dist=dist),
        *providers[provider_id]["test_paths"],
    ]


def main(argv: Sequence[str] | None = None) -> int:
    """Run a validated manifest test scope."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--compatibility", action="store_true")
    parser.add_argument("--provider")
    parser.add_argument("--coverage", action="store_true")
    args = parser.parse_args(argv)
    if args.compatibility == bool(args.provider):
        parser.error("select exactly one of --compatibility or --provider")

    manifest = load_manifest()
    validate_manifest(manifest)
    command = (
        build_compatibility_command(manifest, coverage=args.coverage)
        if args.compatibility
        else build_provider_command(manifest, args.provider, coverage=args.coverage)
    )
    result = subprocess.run(command, check=False)
    return result.returncode


def _pytest_prefix(
    *,
    coverage: bool,
    workers: int | str | None = None,
    dist: str | None = None,
) -> list[str]:
    command = [sys.executable, "-m", "pytest"]
    if _uses_xdist(workers):
        command.extend(["-n", str(workers)])
    if dist is not None:
        command.append(f"--dist={dist}")
    if coverage:
        command.extend(["--cov=pytest_databases", "--cov-report="])
    return command


def _uses_xdist(workers: int | str | None) -> bool:
    if workers is None or isinstance(workers, bool):
        return False
    if isinstance(workers, int):
        return workers > 1
    return workers not in {"", "0", "1"}


if __name__ == "__main__":
    raise SystemExit(main())
