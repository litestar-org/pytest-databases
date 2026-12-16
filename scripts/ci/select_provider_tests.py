"""Select the smallest safe provider test scope for a Git diff.

Git is invoked exclusively with a resolved executable and fixed argument vector.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

PROJECT_ROOT = Path(__file__).parents[2]
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / ".github" / "ci" / "provider-groups.json"
MANIFEST_REPOSITORY_PATH = ".github/ci/provider-groups.json"
GIT_EXECUTABLE = shutil.which("git")
PROVIDER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
SUPPORTED_CI_PYTHON_VERSIONS = ["3.11", "3.12", "3.13", "3.14", "3.15"]
DEFAULT_PROVIDER_WORKERS = 2

_PYPROJECT_METADATA_PROJECT_KEYS: frozenset[str] = frozenset({
    "version",
    "description",
    "readme",
    "keywords",
    "classifiers",
    "authors",
    "maintainers",
    "urls",
    "license",
})
_PYPROJECT_METADATA_TOOL_TABLES: frozenset[str] = frozenset({
    "bumpversion",
    "ruff",
    "mypy",
    "pyright",
    "codespell",
    "slotscheck",
})
_PYPROJECT_METADATA_DEP_GROUPS: frozenset[str] = frozenset({"lint", "build"})
_PYPROJECT_ALLOWED_TOP_KEYS: frozenset[str] = frozenset({"project", "tool", "dependency-groups"})
_DEPENDENCY_DIFF_PATHS: frozenset[str] = frozenset({"pyproject.toml", "uv.lock"})

DependencyClassification = Literal["metadata", "doc", "runtime"]
PyprojectClassification = Literal["metadata", "doc", "runtime"]
UvLockClassification = Literal["metadata", "runtime"]


class ManifestValidationError(ValueError):
    """Raised when provider ownership does not match the repository."""


def load_manifest(path: Path = DEFAULT_MANIFEST_PATH) -> dict[str, Any]:
    """Load the provider ownership manifest."""
    return json.loads(path.read_text(encoding="utf-8"))


def validate_manifest(manifest: Mapping[str, Any], *, project_root: Path = PROJECT_ROOT) -> None:
    """Reject manifest schema, ownership, and repository inventory drift."""
    if manifest.get("schema_version") != 1:
        message = f"unsupported schema_version: {manifest.get('schema_version')!r}"
        raise ManifestValidationError(message)
    if manifest.get("supported_python_versions") != SUPPORTED_CI_PYTHON_VERSIONS:
        message = "supported_python_versions must match the declared Python 3.11-3.15 CI matrix range"
        raise ManifestValidationError(message)
    providers = manifest.get("providers")
    if not isinstance(providers, Mapping) or not providers:
        message = "providers must be a non-empty mapping"
        raise ManifestValidationError(message)
    dep_paths = manifest.get("provider_scoped_dependency_paths")
    if not isinstance(dep_paths, list) or not dep_paths:
        message = "provider_scoped_dependency_paths must be a non-empty list"
        raise ManifestValidationError(message)
    for path in dep_paths:
        _validate_relative_path(path)

    known_extras = _load_known_extras(project_root)
    owned_sources: list[str] = []
    owned_tests: list[str] = []
    for provider_id, provider in providers.items():
        _validate_provider_entry(provider_id, provider, known_extras=known_extras)
        owned_sources.extend(provider["source_globs"])
        owned_tests.extend(provider["test_paths"])

    _validate_ownership(owned_sources, owned_tests, project_root=project_root)

    for path in manifest.get("compatibility_test_paths", []):
        _validate_relative_path(path)
        file_path = path.split("::", maxsplit=1)[0]
        if not (project_root / file_path).is_file():
            message = f"missing compatibility test path: {file_path}"
            raise ManifestValidationError(message)

    _validate_tracked_coverage(manifest, project_root)


def build_matrix(
    manifest: Mapping[str, Any],
    provider_ids: Sequence[str],
    *,
    full: bool,
    python_versions: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build selective or full provider/Python matrix cells."""
    providers = manifest["providers"]
    resolved_versions = (
        list(python_versions)
        if python_versions is not None
        else (manifest["supported_python_versions"] if full else ["3.12"])
    )
    return {
        "include": [
            {
                "provider": provider_id,
                "python-version": python_version,
                "test_paths": providers[provider_id]["test_paths"],
                "extras": list(providers[provider_id].get("extras", [])),
            }
            for provider_id in provider_ids
            for python_version in resolved_versions
        ]
    }


def classify_pyproject_diff(base_text: str, head_text: str) -> PyprojectClassification:
    """Classify a ``pyproject.toml`` diff as metadata, doc, or runtime-impacting."""
    try:
        base_data = tomllib.loads(base_text)
        head_data = tomllib.loads(head_text)
    except tomllib.TOMLDecodeError:
        return "runtime"

    if base_data == head_data:
        return "metadata"

    for key in set(base_data) | set(head_data):
        base_value = base_data.get(key)
        head_value = head_data.get(key)
        if base_value == head_value:
            continue
        if key not in _PYPROJECT_ALLOWED_TOP_KEYS:
            return "runtime"

    project_result = _classify_pyproject_section(
        base_data.get("project", {}),
        head_data.get("project", {}),
        allowed_keys=_PYPROJECT_METADATA_PROJECT_KEYS,
    )
    if project_result == "runtime":
        return "runtime"

    tool_result = _classify_pyproject_section(
        base_data.get("tool", {}),
        head_data.get("tool", {}),
        allowed_keys=_PYPROJECT_METADATA_TOOL_TABLES,
    )
    if tool_result == "runtime":
        return "runtime"

    return _classify_pyproject_dep_groups(
        base_data.get("dependency-groups", {}),
        head_data.get("dependency-groups", {}),
    )


def classify_uv_lock_diff(base_text: str, head_text: str) -> UvLockClassification:
    """Classify a ``uv.lock`` diff as metadata-only or runtime-impacting."""
    try:
        base_data = tomllib.loads(base_text)
        head_data = tomllib.loads(head_text)
    except tomllib.TOMLDecodeError:
        return "runtime"

    base_meta = {key: value for key, value in base_data.items() if key != "package"}
    head_meta = {key: value for key, value in head_data.items() if key != "package"}
    if base_meta != head_meta:
        return "runtime"

    base_packages = base_data.get("package")
    head_packages = head_data.get("package")
    if not isinstance(base_packages, list) or not isinstance(head_packages, list):
        return "runtime"
    if len(base_packages) != len(head_packages):
        return "runtime"

    for base_pkg, head_pkg in zip(base_packages, head_packages, strict=True):
        if not isinstance(base_pkg, Mapping) or not isinstance(head_pkg, Mapping):
            return "runtime"
        if base_pkg == head_pkg:
            continue
        if not _is_editable_root_version_only_change(base_pkg, head_pkg):
            return "runtime"
    return "metadata"


def classify_dependency_file_diffs(
    base_ref: str,
    changed_paths: Sequence[str],
    *,
    cwd: Path = PROJECT_ROOT,
) -> dict[str, DependencyClassification]:
    """Classify changed ``pyproject.toml`` and ``uv.lock`` files against ``base_ref``."""
    classifications: dict[str, DependencyClassification] = {}
    for raw_path in changed_paths:
        path = _normalize_changed_path(raw_path)
        if path not in _DEPENDENCY_DIFF_PATHS or path in classifications:
            continue
        base_text = _read_git_file(base_ref, path, cwd=cwd)
        if base_text is None:
            classifications[path] = "runtime"
            continue
        try:
            head_text = (cwd / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            classifications[path] = "runtime"
            continue
        if path == "pyproject.toml":
            classifications[path] = classify_pyproject_diff(base_text, head_text)
        else:
            classifications[path] = classify_uv_lock_diff(base_text, head_text)
    return classifications


def select_providers(
    manifest: Mapping[str, Any],
    changed_paths: Sequence[str],
    *,
    full: bool = False,
    full_reason: str | None = None,
    manifest_provider_ids: Sequence[str] | None = (),
    dependency_classifications: Mapping[str, DependencyClassification] | None = None,
    provider_filter: Sequence[str] | None = None,
    python_versions: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Map changed paths to provider groups, failing closed for unknown paths."""
    paths = _deduplicate(normalized for path in changed_paths if (normalized := _normalize_changed_path(path)))
    providers = manifest["providers"]
    validated_filter = _validate_provider_filter(provider_filter, providers)
    validated_pythons = _validate_python_versions(python_versions, manifest["supported_python_versions"])

    if full:
        selected_ids = sorted(providers)
        mode = "full"
        reason = full_reason or "full execution was explicitly requested"
        run_docs = True
    else:
        selected_ids, mode, reason, run_docs = _classify_non_full_selection(
            manifest,
            paths,
            manifest_provider_ids=manifest_provider_ids,
            dependency_classifications=dependency_classifications,
        )

    if validated_filter is not None:
        filter_set = set(validated_filter)
        selected_ids = [provider_id for provider_id in selected_ids if provider_id in filter_set]

    images = sorted({image for provider_id in selected_ids for image in providers[provider_id]["images"]})
    provider_images = {provider_id: providers[provider_id]["images"] for provider_id in selected_ids}
    test_paths = sorted({path for provider_id in selected_ids for path in providers[provider_id]["test_paths"]})
    matrix = build_matrix(manifest, selected_ids, full=full, python_versions=validated_pythons)
    return {
        "mode": mode,
        "reason": reason,
        "changed_paths": paths,
        "providers": selected_ids,
        "images": images,
        "provider_images": provider_images,
        "test_paths": test_paths,
        "provider_matrix": matrix,
        "provider_job_count": len(matrix["include"]),
        "image_pull_count": sum(len(providers[cell["provider"]]["images"]) for cell in matrix["include"]),
        "cost_budgets": _compute_cost_budgets(manifest),
        "compatibility_test_paths": manifest["compatibility_test_paths"],
        "run_compatibility": bool(selected_ids),
        "run_docs": run_docs,
        "run_quality": bool(selected_ids) or mode == "metadata-only",
    }


def changed_manifest_provider_ids(
    base_ref: str, manifest: Mapping[str, Any], *, cwd: Path = PROJECT_ROOT
) -> list[str] | None:
    """Return provider entries changed from the base, or ``None`` for shared schema changes."""
    if GIT_EXECUTABLE is None:
        message = "git executable was not found"
        raise RuntimeError(message)
    result = subprocess.run(
        [GIT_EXECUTABLE, "show", f"{base_ref}:{MANIFEST_REPOSITORY_PATH}"],
        cwd=cwd,
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    base_manifest = json.loads(result.stdout)
    provider_scoped_keys = {"providers", "compatibility_test_paths"}
    base_shared = {key: value for key, value in base_manifest.items() if key not in provider_scoped_keys}
    head_shared = {key: value for key, value in manifest.items() if key not in provider_scoped_keys}
    if base_shared != head_shared:
        return None
    base_providers = base_manifest.get("providers", {})
    head_providers = manifest["providers"]
    changed = sorted(
        provider_id
        for provider_id in set(base_providers) | set(head_providers)
        if base_providers.get(provider_id) != head_providers.get(provider_id)
    )
    if any(provider_id not in head_providers for provider_id in changed):
        return None
    base_compatibility = set(base_manifest.get("compatibility_test_paths", []))
    head_compatibility = set(manifest.get("compatibility_test_paths", []))
    if base_compatibility - head_compatibility:
        return None
    changed_provider_ids = set(changed)
    for compatibility_path in head_compatibility - base_compatibility:
        test_file = compatibility_path.split("::", maxsplit=1)[0]
        owners = {
            provider_id for provider_id, provider in head_providers.items() if test_file in provider["test_paths"]
        }
        if len(owners) != 1:
            return None
        changed_provider_ids.update(owners)
    return sorted(changed_provider_ids)


def parse_name_status(output: bytes) -> list[str]:
    """Return old and new paths from NUL-delimited ``git diff --name-status`` output."""
    fields = output.decode().split("\0")
    paths: list[str] = []
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        status, separator, first_path = field.partition("\t")
        if not separator:
            status = field
            if index >= len(fields) or not fields[index]:
                message = f"Missing path for git diff record: {field!r}"
                raise ValueError(message)
            first_path = fields[index]
            index += 1
        paths.append(first_path)
        if status.startswith(("R", "C")):
            if index >= len(fields) or not fields[index]:
                message = f"Missing destination path for git diff record: {field!r}"
                raise ValueError(message)
            paths.append(fields[index])
            index += 1
    return _deduplicate(paths)


def changed_files_for_range(base: str, head: str, *, cwd: Path = PROJECT_ROOT) -> list[str]:
    """Read changed paths for a Git range, retaining both sides of renames."""
    if GIT_EXECUTABLE is None:
        message = "git executable was not found"
        raise RuntimeError(message)
    result = subprocess.run(
        [GIT_EXECUTABLE, "diff", "--name-status", "-z", "-M", f"{base}...{head}"],
        cwd=cwd,
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        result = subprocess.run(
            [GIT_EXECUTABLE, "diff", "--name-status", "-z", "-M", base, head],
            cwd=cwd,
            check=True,
            capture_output=True,
            timeout=30,
        )
    return parse_name_status(result.stdout)


def write_github_outputs(path: Path, selection: Mapping[str, Any]) -> None:
    """Write compact, single-line values to a GitHub Actions output file."""
    outputs = {
        "matrix": json.dumps(selection["provider_matrix"], separators=(",", ":")),
        "providers": json.dumps(selection["providers"], separators=(",", ":")),
        "run_provider_tests": str(bool(selection["providers"])).lower(),
        "run_compatibility": str(selection["run_compatibility"]).lower(),
        "run_docs": str(selection["run_docs"]).lower(),
        "run_quality": str(selection["run_quality"]).lower(),
        "mode": selection["mode"],
    }
    with path.open("a", encoding="utf-8") as output_file:
        for key, value in outputs.items():
            output_file.write(f"{key}={value}\n")


def render_summary(selection: Mapping[str, Any], *, manifest: Mapping[str, Any] | None = None) -> str:
    """Render a concise selection audit for the workflow summary.

    Args:
        selection: Provider selection payload emitted by ``select_providers``.
        manifest: Optional preloaded provider manifest used when ``selection`` omits ``cost_budgets``.

    Returns:
        Markdown summary table and selection metadata for ``GITHUB_STEP_SUMMARY``.
    """
    raw_budgets = selection.get("cost_budgets")
    if isinstance(raw_budgets, Mapping):
        cost_budgets = raw_budgets
    else:
        resolved_manifest = load_manifest() if manifest is None else manifest
        cost_budgets = _compute_cost_budgets(resolved_manifest)
    providers = ", ".join(selection["providers"]) or "none"
    changed_paths = "\n".join(f"- `{path}`" for path in selection["changed_paths"]) or "- none"
    test_paths = "\n".join(f"- `{path}`" for path in selection["test_paths"]) or "- none"
    images = "\n".join(f"- `{image}`" for image in selection["images"]) or "- none"
    provider_images = (
        "\n".join(
            f"- **{provider_id}**: {', '.join(f'`{image}`' for image in owned_images) or 'none'}"
            for provider_id, owned_images in selection["provider_images"].items()
        )
        or "- none"
    )
    return "\n".join([
        "## Provider-aware CI selection",
        "",
        f"- Mode: `{selection['mode']}`",
        f"- Providers: {providers}",
        f"- Provider jobs: {selection['provider_job_count']}",
        f"- Image pulls: {selection['image_pull_count']}",
        f"- Reason: {selection['reason']}",
        f"- Event: `{selection.get('event_name', 'local')}`",
        f"- Base: `{selection.get('base_ref') or 'not available'}`",
        f"- Head: `{selection.get('head_ref') or 'not available'}`",
        "",
        "### Changed paths",
        "",
        changed_paths,
        "",
        "### Selected tests",
        "",
        test_paths,
        "",
        "### Required images",
        "",
        images,
        "",
        "### Images by provider",
        "",
        provider_images,
        "",
        "### Cost budgets",
        "",
        "| Scenario | Provider jobs | Image pulls |",
        "| --- | ---: | ---: |",
        "| Docs-only target | 0 | 0 |",
        "| Single-provider target | 1 | provider-owned only |",
        f"| Shared runtime target | {cost_budgets['shared_runtime_jobs']} | {cost_budgets['shared_runtime_pulls']} |",
        f"| Manual/label full target | {cost_budgets['full_jobs']} | {cost_budgets['full_pulls']} |",
        "",
        "Add or remove the `ci:full` label to request or cancel a full pull-request matrix.",
    ])


def main(argv: Sequence[str] | None = None) -> int:
    """Run provider selection and emit JSON plus optional Actions outputs."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--changed-file", action="append", default=[])
    parser.add_argument("--base-ref")
    parser.add_argument("--head-ref")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--full-reason")
    parser.add_argument("--provider", action="append", default=[])
    parser.add_argument("--python-version", action="append", default=[])
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    validate_manifest(manifest, project_root=PROJECT_ROOT)

    changed_paths = args.changed_file
    if args.base_ref or args.head_ref:
        if not args.base_ref or not args.head_ref:
            parser.error("--base-ref and --head-ref must be provided together")
        changed_paths = changed_files_for_range(args.base_ref, args.head_ref)

    manifest_provider_ids: Sequence[str] | None = ()
    if MANIFEST_REPOSITORY_PATH in changed_paths:
        manifest_provider_ids = (
            changed_manifest_provider_ids(args.base_ref, manifest) if args.base_ref is not None else None
        )
    dependency_classifications = (
        classify_dependency_file_diffs(args.base_ref, changed_paths)
        if args.base_ref is not None and _has_dependency_changes(manifest, changed_paths)
        else None
    )
    provider_filter = _parse_csv_options(args.provider) or None
    python_versions = _parse_csv_options(args.python_version) or None
    try:
        selection = select_providers(
            manifest,
            changed_paths,
            full=args.full,
            full_reason=args.full_reason,
            manifest_provider_ids=manifest_provider_ids,
            dependency_classifications=dependency_classifications,
            provider_filter=provider_filter,
            python_versions=python_versions,
        )
    except ManifestValidationError as exc:
        parser.error(str(exc))

    selection["event_name"] = os.environ.get("GITHUB_EVENT_NAME", "local")
    selection["base_ref"] = args.base_ref
    selection["head_ref"] = args.head_ref
    sys.stdout.write(f"{json.dumps(selection, indent=2, sort_keys=True)}\n")
    _emit_action_files(selection, github_output=args.github_output, summary=args.summary)
    return 0


def _load_known_extras(project_root: Path) -> set[str] | None:
    pyproject_path = project_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return None
    pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    optional_deps = pyproject_data.get("project", {}).get("optional-dependencies", {})
    if not isinstance(optional_deps, Mapping):
        return set()
    return set(optional_deps)


def _validate_provider_entry(provider_id: Any, provider: Any, *, known_extras: set[str] | None) -> None:
    if not isinstance(provider_id, str) or PROVIDER_ID_PATTERN.fullmatch(provider_id) is None:
        message = f"invalid provider ID: {provider_id!r}"
        raise ManifestValidationError(message)
    if not isinstance(provider, Mapping):
        message = f"provider {provider_id} must be a mapping"
        raise ManifestValidationError(message)
    image_required = provider.get("image_required", True)
    if not isinstance(image_required, bool):
        message = f"provider {provider_id} image_required must be a boolean"
        raise ManifestValidationError(message)
    for key in ("source_globs", "test_paths", "images", "docs_globs"):
        values = provider.get(key)
        allow_empty = key == "images" and not image_required
        if (
            not isinstance(values, list)
            or (not values and not allow_empty)
            or not all(isinstance(value, str) for value in values)
        ):
            message = (
                f"provider {provider_id} must own at least one image"
                if key == "images"
                else f"provider {provider_id} must define non-empty {key}"
            )
            raise ManifestValidationError(message)
        for value in values:
            _validate_relative_path(value)
    _validate_provider_optional_fields(provider_id, provider, known_extras=known_extras)


def _validate_provider_optional_fields(
    provider_id: str,
    provider: Mapping[str, Any],
    *,
    known_extras: set[str] | None,
) -> None:
    if "workers" in provider:
        workers = provider["workers"]
        if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
            message = f"provider {provider_id} workers must be a positive integer"
            raise ManifestValidationError(message)
    if "extras" in provider:
        extras = provider["extras"]
        if not isinstance(extras, list) or not all(isinstance(extra, str) and bool(extra) for extra in extras):
            message = f"provider {provider_id} extras must be a list of strings"
            raise ManifestValidationError(message)
        if known_extras is not None:
            for extra in extras:
                if extra not in known_extras:
                    message = f"provider {provider_id} references unknown extra: {extra}"
                    raise ManifestValidationError(message)
    if "trigger_globs" in provider:
        trigger_globs = provider["trigger_globs"]
        if not isinstance(trigger_globs, list) or not all(
            isinstance(value, str) and bool(value) for value in trigger_globs
        ):
            message = f"provider {provider_id} trigger_globs must be a list of strings"
            raise ManifestValidationError(message)
        for value in trigger_globs:
            _validate_relative_path(value)


def _validate_ownership(owned_sources: Sequence[str], owned_tests: Sequence[str], *, project_root: Path) -> None:
    for label, values in (("source", owned_sources), ("test", owned_tests)):
        duplicates = sorted({path for path in values if values.count(path) > 1})
        if duplicates:
            message = f"duplicate {label} ownership: {', '.join(duplicates)}"
            raise ManifestValidationError(message)

    discovered_sources, discovered_tests = _discover_provider_files(project_root)
    for label, owned_set, discovered_set in (
        ("source", set(owned_sources), discovered_sources),
        ("test", set(owned_tests), discovered_tests),
    ):
        missing = sorted(discovered_set - owned_set)
        if missing:
            message = f"unowned provider {label}: {', '.join(missing)}"
            raise ManifestValidationError(message)
        extra = sorted(owned_set - discovered_set)
        if extra:
            message = f"missing provider {label} path: {', '.join(extra)}"
            raise ManifestValidationError(message)


def _classify_pyproject_section(
    base_section: Any,
    head_section: Any,
    *,
    allowed_keys: frozenset[str],
) -> Literal["metadata", "runtime"]:
    if not isinstance(base_section, Mapping) or not isinstance(head_section, Mapping):
        return "runtime"
    for key in set(base_section) | set(head_section):
        if (
            (key in base_section) != (key in head_section) or base_section.get(key) != head_section.get(key)
        ) and key not in allowed_keys:
            return "runtime"
    return "metadata"


def _classify_pyproject_dep_groups(base_groups: Any, head_groups: Any) -> PyprojectClassification:
    if not isinstance(base_groups, Mapping) or not isinstance(head_groups, Mapping):
        return "runtime"
    saw_doc = False
    for key in set(base_groups) | set(head_groups):
        if (key in base_groups) != (key in head_groups) or base_groups.get(key) != head_groups.get(key):
            if key == "doc":
                saw_doc = True
            elif key not in _PYPROJECT_METADATA_DEP_GROUPS:
                return "runtime"
    return "doc" if saw_doc else "metadata"


def _is_editable_root_version_only_change(base_pkg: Mapping[str, Any], head_pkg: Mapping[str, Any]) -> bool:
    if base_pkg.get("name") != "pytest-databases" or head_pkg.get("name") != "pytest-databases":
        return False
    if base_pkg.get("source") != {"editable": "."} or head_pkg.get("source") != {"editable": "."}:
        return False
    if not isinstance(base_pkg.get("version"), str) or not isinstance(head_pkg.get("version"), str):
        return False
    base_rest = {key: value for key, value in base_pkg.items() if key != "version"}
    head_rest = {key: value for key, value in head_pkg.items() if key != "version"}
    return base_rest == head_rest


def _read_git_file(base_ref: str, path: str, *, cwd: Path) -> str | None:
    if not base_ref or GIT_EXECUTABLE is None:
        return None
    result = subprocess.run(
        [GIT_EXECUTABLE, "show", f"{base_ref}:{path}"],
        cwd=cwd,
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    try:
        return result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _validate_provider_filter(provider_filter: Sequence[str] | None, providers: Mapping[str, Any]) -> list[str] | None:
    if provider_filter is None:
        return None
    deduped = _deduplicate(provider_filter)
    for provider_id in deduped:
        if provider_id not in providers:
            message = f"unknown provider: {provider_id}"
            raise ManifestValidationError(message)
    return deduped


def _validate_python_versions(
    python_versions: Sequence[str] | None,
    supported_versions: Sequence[str],
) -> list[str] | None:
    if python_versions is None:
        return None
    deduped = _deduplicate(python_versions)
    if not deduped:
        message = "python_versions must not be empty"
        raise ManifestValidationError(message)
    supported = set(supported_versions)
    for python_version in deduped:
        if python_version not in supported:
            message = f"unsupported python version: {python_version}"
            raise ManifestValidationError(message)
    return deduped


def _classify_non_full_selection(
    manifest: Mapping[str, Any],
    paths: Sequence[str],
    *,
    manifest_provider_ids: Sequence[str] | None,
    dependency_classifications: Mapping[str, DependencyClassification] | None,
) -> tuple[list[str], str, str, bool]:
    all_provider_ids = sorted(manifest["providers"])
    if not paths:
        return all_provider_ids, "fail-closed", "no usable changed paths were available", False

    dep_classes = dependency_classifications or {}
    docs_globs = manifest["docs_only_globs"]
    metadata_globs = manifest["metadata_only_globs"]
    dep_globs = manifest["provider_scoped_dependency_paths"]

    docs_matched = any(_matches(path, docs_globs) for path in paths)
    dep_paths = {path for path in paths if _matches(path, dep_globs)}
    doc_dep_paths = {path for path in dep_paths if dep_classes.get(path, "runtime") == "doc"}
    metadata_dep_paths = {path for path in dep_paths if dep_classes.get(path, "runtime") == "metadata"}
    runtime_dep_paths = dep_paths - doc_dep_paths - metadata_dep_paths
    non_runtime_dep_paths = doc_dep_paths | metadata_dep_paths

    if all(
        _matches(path, docs_globs) or _matches(path, metadata_globs) or path in non_runtime_dep_paths for path in paths
    ):
        if any(_matches(path, metadata_globs) for path in paths) or non_runtime_dep_paths:
            return (
                [],
                "metadata-only",
                "changed paths are allowlisted metadata and require quality checks only",
                docs_matched or bool(doc_dep_paths),
            )
        return [], "docs-only", "all changed paths are documentation", True

    if MANIFEST_REPOSITORY_PATH in paths and manifest_provider_ids is None:
        return (
            all_provider_ids,
            "all-providers",
            "shared provider manifest settings changed",
            docs_matched or bool(doc_dep_paths),
        )
    if any(_matches(path, manifest["shared_all_provider_paths"]) for path in paths):
        return (
            all_provider_ids,
            "all-providers",
            "a shared runtime, dependency, or CI path changed",
            docs_matched or bool(doc_dep_paths),
        )

    selected_ids, mode, reason = _resolve_selected_providers(
        manifest,
        paths,
        manifest_provider_ids=manifest_provider_ids,
        runtime_dependency_paths=runtime_dep_paths,
    )
    return selected_ids, mode, reason, docs_matched or bool(doc_dep_paths)


def _resolve_selected_providers(
    manifest: Mapping[str, Any],
    paths: Sequence[str],
    *,
    manifest_provider_ids: Sequence[str] | None,
    runtime_dependency_paths: set[str],
) -> tuple[list[str], str, str]:
    providers = manifest["providers"]
    all_provider_ids = sorted(providers)
    selected = {
        provider_id
        for provider_id, provider in providers.items()
        if any(
            _matches(path, [*provider["source_globs"], *provider["test_paths"], *provider.get("trigger_globs", ())])
            for path in paths
        )
    }
    selected.update(manifest_provider_ids or ())
    known_paths = {
        path
        for path in paths
        if any(
            _matches(
                path,
                [
                    *provider["source_globs"],
                    *provider["test_paths"],
                    *provider["docs_globs"],
                    *provider.get("trigger_globs", ()),
                ],
            )
            for provider in providers.values()
        )
        or path == MANIFEST_REPOSITORY_PATH
        or _matches(path, manifest["docs_only_globs"])
        or _matches(path, manifest["metadata_only_globs"])
        or _matches(path, manifest["provider_scoped_dependency_paths"])
    }
    unknown_paths = sorted(set(paths) - known_paths)
    if unknown_paths:
        return all_provider_ids, "fail-closed", f"unknown runtime-impacting paths changed: {', '.join(unknown_paths)}"
    if runtime_dependency_paths and len(selected) != 1:
        return all_provider_ids, "all-providers", "dependency metadata changed without exactly one provider owner"
    selected_ids = sorted(selected)
    return selected_ids, "selective", f"selected providers owning changed paths: {', '.join(selected_ids)}"


def _parse_csv_options(values: Sequence[str]) -> list[str]:
    parsed: list[str] = []
    for raw in values:
        for item in raw.split(","):
            stripped = item.strip()
            if stripped:
                parsed.append(stripped)
    return _deduplicate(parsed)


def _has_dependency_changes(manifest: Mapping[str, Any], changed_paths: Sequence[str]) -> bool:
    return any(
        _matches(normalized, manifest["provider_scoped_dependency_paths"])
        for path in changed_paths
        if (normalized := _normalize_changed_path(path))
    )


def _emit_action_files(
    selection: Mapping[str, Any],
    *,
    github_output: Path | None,
    summary: Path | None,
) -> None:
    output_path = github_output or (Path(os.environ["GITHUB_OUTPUT"]) if "GITHUB_OUTPUT" in os.environ else None)
    if output_path is not None:
        write_github_outputs(output_path, selection)
    summary_path = summary or (Path(os.environ["GITHUB_STEP_SUMMARY"]) if "GITHUB_STEP_SUMMARY" in os.environ else None)
    if summary_path is not None:
        with summary_path.open("a", encoding="utf-8") as summary_file:
            summary_file.write(f"{render_summary(selection)}\n")


def _compute_cost_budgets(manifest: Mapping[str, Any]) -> dict[str, int]:
    """Compute shared-runtime and full-matrix CI budget counts from a manifest.

    Args:
        manifest: Parsed provider manifest mapping.

    Returns:
        Dictionary containing ``shared_runtime_jobs``, ``shared_runtime_pulls``,
        ``full_jobs``, and ``full_pulls`` integer counts.
    """
    providers = manifest["providers"]
    python_count = len(manifest["supported_python_versions"])
    shared_runtime_jobs = len(providers)
    shared_runtime_pulls = sum(len(provider["images"]) for provider in providers.values())
    return {
        "shared_runtime_jobs": shared_runtime_jobs,
        "shared_runtime_pulls": shared_runtime_pulls,
        "full_jobs": shared_runtime_jobs * python_count,
        "full_pulls": shared_runtime_pulls * python_count,
    }


def _validate_relative_path(path: str) -> None:
    candidate = Path(path.split("::", maxsplit=1)[0])
    if candidate.is_absolute() or ".." in candidate.parts:
        message = f"unsafe path in provider manifest: {path}"
        raise ManifestValidationError(message)


def _discover_provider_files(project_root: Path) -> tuple[set[str], set[str]]:
    sources = {
        path.relative_to(project_root).as_posix()
        for package in ("docker", "embedded")
        for path in (project_root / "src" / "pytest_databases" / package).glob("*.py")
        if path.name != "__init__.py"
    }
    sources.add("src/pytest_databases/_service.py")
    if (project_root / ".github" / "workflows" / "ci.yaml").is_file():
        sources.add(".github/workflows/ci.yaml")
    sources.update(path.relative_to(project_root).as_posix() for path in (project_root / "scripts" / "ci").glob("*.py"))
    tests = {
        path.relative_to(project_root).as_posix()
        for path in (project_root / "tests").glob("test_*.py")
        if not path.name.startswith("test_ci_")
    }
    return sources, tests


def _validate_tracked_coverage(manifest: Mapping[str, Any], project_root: Path) -> None:
    coverage_patterns = _manifest_coverage_patterns(manifest)
    unmapped_tracked = sorted(
        path for path in _tracked_repository_files(project_root) if not _matches(path, coverage_patterns)
    )
    if unmapped_tracked:
        message = f"unmapped tracked repository files: {', '.join(unmapped_tracked)}"
        raise ManifestValidationError(message)


def _manifest_coverage_patterns(manifest: Mapping[str, Any]) -> list[str]:
    patterns = [
        MANIFEST_REPOSITORY_PATH,
        *manifest.get("shared_all_provider_paths", ()),
        *manifest.get("provider_scoped_dependency_paths", ()),
        *manifest.get("docs_only_globs", ()),
        *manifest.get("metadata_only_globs", ()),
    ]
    for provider in manifest["providers"].values():
        patterns.extend(provider["source_globs"])
        patterns.extend(provider["test_paths"])
        patterns.extend(provider["docs_globs"])
    return _deduplicate(patterns)


def _tracked_repository_files(project_root: Path) -> list[str]:
    if GIT_EXECUTABLE is None:
        return []
    result = subprocess.run(
        [GIT_EXECUTABLE, "ls-files", "-z"],
        cwd=project_root,
        check=False,
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        return []
    return [path for path in result.stdout.decode().split("\0") if path]


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _deduplicate(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _normalize_changed_path(path: str) -> str:
    normalized = path.strip("/")
    if any(ord(character) < 32 or ord(character) == 127 for character in normalized):
        message = f"changed path contains control characters: {path!r}"
        raise ValueError(message)
    return normalized


if __name__ == "__main__":
    raise SystemExit(main())
