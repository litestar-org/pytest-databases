"""Unit tests for diff-aware CI provider selection, image pulling, and required-job gates."""

from __future__ import annotations

import copy
import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from scripts.ci import check_required_jobs, pull_images, select_provider_tests
from scripts.ci.check_required_jobs import evaluate_required_jobs
from scripts.ci.pull_images import (
    DEFAULT_GHCR_MIRROR_REPO,
    UnknownProviderError,
    encode_mirror_tag,
    mirror_image_reference,
    pull_provider_images,
    resolve_pull_candidates,
    split_image_reference,
    sync_mirror_images,
)
from scripts.ci.run_tests import build_compatibility_command, build_provider_command
from scripts.ci.select_provider_tests import (
    GIT_EXECUTABLE,
    MANIFEST_REPOSITORY_PATH,
    PROJECT_ROOT,
    ManifestValidationError,
    changed_files_for_range,
    changed_manifest_provider_ids,
    classify_dependency_file_diffs,
    classify_pyproject_diff,
    classify_uv_lock_diff,
    load_manifest,
    main,
    parse_name_status,
    render_summary,
    select_providers,
    validate_manifest,
    write_github_outputs,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from typing import Any


_DEFAULT_COMPATIBILITY_PATHS = [
    "tests/test_minio.py::test_plugin_imports_without_minio",
    "tests/test_postgres.py::test_plugin_imports_without_psycopg",
]


def test_live_manifest_validates_against_repository_inventory() -> None:
    """Verify .github/ci/provider-groups.json matches the repository source and test tree."""
    manifest = load_manifest()
    validate_manifest(manifest, project_root=PROJECT_ROOT)
    assert manifest["supported_python_versions"] == ["3.11", "3.12", "3.13", "3.14", "3.15"]
    assert len(manifest["providers"]) == 40
    assert sum(len(provider["images"]) for provider in manifest["providers"].values()) == 81
    assert manifest["providers"]["garage"]["images"] == ["dxflrs/garage:v2.6.0"]
    assert manifest["providers"]["maildotnull"]["images"] == ["maildotnull/maildotnull:0.1.18"]
    assert manifest["providers"]["minio"]["images"] == ["cgr.dev/chainguard/minio:latest"]
    assert manifest["providers"]["seaweedfs"]["images"] == ["chrislusf/seaweedfs:latest"]
    assert manifest["providers"]["spanner"]["images"] == ["gcr.io/cloud-spanner-emulator/emulator:latest"]
    assert manifest["providers"]["bigquery"]["images"] == ["ghcr.io/goccy/bigquery-emulator:0.8.1"]
    assert manifest["providers"]["duckdb"]["extras"] == ["duckdb"]
    assert manifest["providers"]["embedded_postgres"]["extras"] == ["embedded-postgres"]
    assert manifest["providers"]["mariadb"]["images"] == [
        "mariadb:11.3",
        "mariadb:11.4",
        "mariadb:11.8",
        "mariadb:12.3",
        "mariadb:13.0",
        "mariadb:13.1",
    ]
    assert manifest["providers"]["pgbouncer"]["images"] == ["edoburu/pgbouncer:v1.26.1-p1", "postgres:19"]
    assert manifest["providers"]["pgbouncer"]["image_required"] is True


def test_validate_manifest_rejects_invalid_schema_and_unsafe_paths() -> None:
    """Verify validate_manifest rejects schema drift, Python version drift, and traversal paths."""
    base = load_manifest()

    bad_schema = copy.deepcopy(base)
    bad_schema["schema_version"] = 2
    with pytest.raises(ManifestValidationError, match="unsupported schema_version"):
        validate_manifest(bad_schema, project_root=PROJECT_ROOT)

    bad_py = copy.deepcopy(base)
    bad_py["supported_python_versions"] = ["3.9", "3.10"]
    with pytest.raises(ManifestValidationError, match="supported_python_versions"):
        validate_manifest(bad_py, project_root=PROJECT_ROOT)

    unsafe_path = copy.deepcopy(base)
    unsafe_path["provider_scoped_dependency_paths"] = ["../outside.toml"]
    with pytest.raises(ManifestValidationError, match="unsafe path"):
        validate_manifest(unsafe_path, project_root=PROJECT_ROOT)


def test_select_providers_single_provider_change() -> None:
    """Verify changing a single provider module selects only that provider on Python 3.12."""
    manifest = load_manifest()
    selection = select_providers(manifest, ["src/pytest_databases/docker/minio.py"])

    assert selection["mode"] == "selective"
    assert selection["providers"] == ["minio"]
    assert selection["provider_job_count"] == 1
    assert selection["image_pull_count"] == 1
    assert selection["images"] == ["cgr.dev/chainguard/minio:latest"]
    assert selection["provider_matrix"] == {
        "include": [
            {
                "provider": "minio",
                "python-version": "3.12",
                "test_paths": ["tests/test_minio.py"],
                "extras": [],
            }
        ]
    }
    assert "workers" not in selection["provider_matrix"]["include"][0]
    assert selection["run_compatibility"] is True
    assert selection["run_docs"] is False
    assert selection["run_quality"] is True


def test_select_providers_docs_only_change() -> None:
    """Verify docs-only changes build docs without pulling images or running provider jobs."""
    manifest = load_manifest()
    selection = select_providers(manifest, ["docs/supported-databases/minio.rst"])

    assert selection["mode"] == "docs-only"
    assert selection["providers"] == []
    assert selection["provider_job_count"] == 0
    assert selection["image_pull_count"] == 0
    assert selection["run_docs"] is True
    assert selection["run_compatibility"] is False
    assert selection["run_quality"] is False


def test_select_providers_metadata_only_change() -> None:
    """Verify metadata, Makefile, and CI unit test changes run quality checks without starting containers."""
    manifest = load_manifest()
    selection = select_providers(
        manifest,
        [".pre-commit-config.yaml", "Makefile", "tests/test_ci_provider_groups.py"],
    )

    assert selection["mode"] == "metadata-only"
    assert selection["providers"] == []
    assert selection["provider_job_count"] == 0
    assert selection["run_quality"] is True
    assert selection["run_docs"] is False
    assert selection["run_compatibility"] is False


def test_select_providers_ci_plumbing_routes_to_runtime() -> None:
    """Verify CI workflow and selector script changes run the lightweight runtime provider instead of all providers."""
    manifest = load_manifest()
    selection = select_providers(
        manifest,
        [".github/workflows/ci.yaml", "scripts/ci/select_provider_tests.py"],
    )

    assert selection["mode"] == "selective"
    assert selection["providers"] == ["runtime"]
    assert selection["provider_job_count"] == 1
    assert selection["images"] == ["busybox:latest"]
    assert selection["run_quality"] is True
    assert selection["run_compatibility"] is True


def test_changed_files_for_range_uses_merge_base(tmp_path: Path) -> None:
    """Verify changed_files_for_range diffs against the merge-base when base advances ahead of branch."""
    assert GIT_EXECUTABLE is not None
    _init_git_repo(tmp_path)

    (tmp_path / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run([GIT_EXECUTABLE, "add", "base.txt"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([GIT_EXECUTABLE, "commit", "-m", "initial"], cwd=tmp_path, check=True, capture_output=True)

    subprocess.run([GIT_EXECUTABLE, "checkout", "-b", "feature"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "feature.txt").write_text("feature\n", encoding="utf-8")
    subprocess.run([GIT_EXECUTABLE, "add", "feature.txt"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([GIT_EXECUTABLE, "commit", "-m", "feature"], cwd=tmp_path, check=True, capture_output=True)

    subprocess.run([GIT_EXECUTABLE, "checkout", "main"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "upstream.txt").write_text("upstream\n", encoding="utf-8")
    subprocess.run([GIT_EXECUTABLE, "add", "upstream.txt"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([GIT_EXECUTABLE, "commit", "-m", "upstream"], cwd=tmp_path, check=True, capture_output=True)

    assert changed_files_for_range("main", "feature", cwd=tmp_path) == ["feature.txt"]


def test_select_providers_shared_runtime_and_full_matrix() -> None:
    """Verify shared runtime changes select all providers on 3.12 and full=True expands 3.11-3.15."""
    manifest = load_manifest()
    all_providers = sorted(manifest["providers"])

    shared_selection = select_providers(manifest, ["src/pytest_databases/_service.py"])
    assert shared_selection["mode"] == "all-providers"
    assert shared_selection["providers"] == all_providers
    assert shared_selection["provider_job_count"] == len(all_providers)

    full_selection = select_providers(manifest, ["src/pytest_databases/docker/minio.py"], full=True)
    assert full_selection["mode"] == "full"
    assert full_selection["providers"] == all_providers
    assert full_selection["provider_job_count"] == len(all_providers) * 5
    assert full_selection["run_docs"] is True


def test_select_providers_fail_closed_and_dependency_scoping() -> None:
    """Verify unknown paths fail closed while single-provider dependency changes stay scoped."""
    manifest = load_manifest()
    all_providers = sorted(manifest["providers"])

    unknown = select_providers(manifest, ["src/pytest_databases/unmapped_module.py"])
    assert unknown["mode"] == "fail-closed"
    assert unknown["providers"] == all_providers

    scoped_dep = select_providers(manifest, ["pyproject.toml", "src/pytest_databases/docker/minio.py"])
    assert scoped_dep["mode"] == "selective"
    assert scoped_dep["providers"] == ["minio"]

    global_dep = select_providers(manifest, ["pyproject.toml"])
    assert global_dep["mode"] == "all-providers"
    assert global_dep["providers"] == all_providers


def test_parse_name_status_and_output_rendering(tmp_path: Path) -> None:
    """Verify NUL-delimited git diff parsing, GitHub output writing, and summary rendering."""
    raw = b"M\x00src/pytest_databases/docker/minio.py\x00R100\x00old/path.py\x00new/path.py\x00"
    assert parse_name_status(raw) == [
        "src/pytest_databases/docker/minio.py",
        "old/path.py",
        "new/path.py",
    ]

    manifest = load_manifest()
    selection = select_providers(manifest, ["src/pytest_databases/docker/minio.py"])
    output_file = tmp_path / "github_output.txt"
    write_github_outputs(output_file, selection)
    content = output_file.read_text(encoding="utf-8")
    assert "mode=selective\n" in content
    assert 'providers=["minio"]\n' in content
    assert "run_provider_tests=true\n" in content

    summary = render_summary(selection)
    assert "## Provider-aware CI selection" in summary
    assert "`cgr.dev/chainguard/minio:latest`" in summary


def test_pull_provider_images_retries_and_reports_failures() -> None:
    """Verify pull_provider_images retries transient failures with jittered backoff and raises on unknown providers."""
    manifest = load_manifest()
    call_counts: dict[str, int] = {}
    sleeps: list[float] = []

    def flaky_runner(command: list[str]) -> bool:
        if command[1:3] == ["image", "inspect"]:
            return False
        image = command[-1]
        call_counts[image] = call_counts.get(image, 0) + 1
        return call_counts[image] >= 2

    failures = pull_provider_images(
        manifest,
        "minio",
        run_command=flaky_runner,
        sleep=sleeps.append,
        jitter=lambda span: span,
        attempts=3,
    )
    assert failures == []
    assert sleeps == [7.5]

    with pytest.raises(UnknownProviderError, match="unknown provider"):
        pull_provider_images(manifest, "nonexistent", run_command=flaky_runner)


def test_build_commands_and_evaluate_required_jobs() -> None:
    """Verify pytest command construction and required-job status evaluation."""
    manifest = load_manifest()
    compat_cmd = build_compatibility_command(manifest)
    assert compat_cmd[1:6] == ["-m", "pytest", "-n", "auto", "--dist=load"]
    for nodeid in manifest["compatibility_test_paths"]:
        assert nodeid in compat_cmd

    compat_cov_cmd = build_compatibility_command(manifest, coverage=True)
    assert compat_cov_cmd[1:8] == [
        "-m",
        "pytest",
        "-n",
        "auto",
        "--dist=load",
        "--cov=pytest_databases",
        "--cov-report=",
    ]

    compat_serial_cmd = build_compatibility_command(manifest, workers=1)
    assert "-n" not in compat_serial_cmd
    assert "--dist=load" not in compat_serial_cmd

    compat_serial_str_cmd = build_compatibility_command(manifest, workers="1")
    assert "-n" not in compat_serial_str_cmd
    assert "--dist=load" not in compat_serial_str_cmd

    postgres_cmd = build_provider_command(manifest, "postgres", coverage=True)
    assert postgres_cmd[1:8] == [
        "-m",
        "pytest",
        "-n",
        "4",
        "--dist=load",
        "--cov=pytest_databases",
        "--cov-report=",
    ]
    assert postgres_cmd[-1] == "tests/test_postgres.py"

    minio_cmd = build_provider_command(manifest, "minio", coverage=True)
    assert minio_cmd[1:8] == [
        "-m",
        "pytest",
        "-n",
        "2",
        "--dist=load",
        "--cov=pytest_databases",
        "--cov-report=",
    ]
    assert minio_cmd[-1] == "tests/test_minio.py"

    oracle_cmd = build_provider_command(manifest, "oracle", coverage=False)
    assert "-n" not in oracle_cmd
    assert "--dist=load" not in oracle_cmd
    assert oracle_cmd[-1] == "tests/test_oracle.py"

    with pytest.raises(ValueError, match="unknown provider"):
        build_provider_command(manifest, "nonexistent")

    ok_failures = evaluate_required_jobs(
        {
            "select": "success",
            "quality": "success",
            "compatibility-canary": "skipped",
            "compatibility": "skipped",
            "docs": "success",
            "provider": "skipped",
            "coverage": "skipped",
        },
        expected={
            "quality": True,
            "compatibility-canary": False,
            "compatibility": False,
            "docs": True,
            "provider": False,
            "coverage": False,
        },
    )
    assert ok_failures == []

    bad_failures = evaluate_required_jobs(
        {
            "select": "success",
            "quality": "success",
            "compatibility-canary": "success",
            "compatibility": "skipped",
            "docs": "failure",
            "provider": "skipped",
            "coverage": "skipped",
        },
        expected={
            "quality": True,
            "compatibility-canary": True,
            "compatibility": True,
            "docs": True,
            "provider": False,
            "coverage": False,
        },
    )
    assert bad_failures == [
        "compatibility was skipped but selection required it",
        "docs was failure",
    ]


@pytest.mark.parametrize(
    ("statuses", "expected", "expected_failures", "expected_exit_code"),
    [
        (
            {
                "select": "success",
                "quality": "success",
                "compatibility-canary": "success",
                "compatibility": "success",
                "docs": "skipped",
                "provider": "success",
                "coverage": "success",
            },
            {
                "quality": True,
                "compatibility-canary": True,
                "compatibility": True,
                "docs": False,
                "provider": True,
                "coverage": True,
            },
            [],
            0,
        ),
        (
            {
                "select": "success",
                "quality": "success",
                "compatibility-canary": "failure",
                "compatibility": "skipped",
                "docs": "skipped",
                "provider": "skipped",
                "coverage": "skipped",
            },
            {
                "quality": True,
                "compatibility-canary": True,
                "compatibility": True,
                "docs": False,
                "provider": True,
                "coverage": True,
            },
            [
                "compatibility-canary was failure",
                "compatibility was skipped but selection required it",
                "provider was skipped but selection required it",
                "coverage was skipped but selection required it",
            ],
            1,
        ),
        (
            {
                "select": "success",
                "quality": "success",
                "compatibility-canary": "skipped",
                "compatibility": "skipped",
                "docs": "skipped",
                "provider": "skipped",
                "coverage": "skipped",
            },
            {
                "quality": True,
                "compatibility-canary": True,
                "compatibility": False,
                "docs": False,
                "provider": False,
                "coverage": False,
            },
            ["compatibility-canary was skipped but selection required it"],
            1,
        ),
        (
            {
                "select": "success",
                "quality": "skipped",
                "compatibility-canary": "skipped",
                "compatibility": "skipped",
                "docs": "success",
                "provider": "skipped",
                "coverage": "skipped",
            },
            {
                "quality": False,
                "compatibility-canary": False,
                "compatibility": False,
                "docs": True,
                "provider": False,
                "coverage": False,
            },
            [],
            0,
        ),
        (
            {
                "select": "success",
                "quality": "success",
                "compatibility-canary": "skipped",
                "compatibility": "skipped",
                "docs": "skipped",
                "provider": "skipped",
                "coverage": "skipped",
            },
            {
                "quality": True,
                "compatibility-canary": False,
                "compatibility": False,
                "docs": False,
                "provider": False,
                "coverage": False,
            },
            [],
            0,
        ),
    ],
    ids=[
        "canary_success",
        "canary_failure_propagates_to_downstream",
        "canary_required_skip_failure",
        "docs_only_expected_skip",
        "metadata_only_expected_skip",
    ],
)
def test_evaluate_required_jobs_and_cli_canary(
    capsys: pytest.CaptureFixture[str],
    statuses: dict[str, str],
    expected: dict[str, bool],
    expected_failures: list[str],
    expected_exit_code: int,
) -> None:
    """Verify compatibility-canary evaluation and CLI flag mapping across selection modes."""
    assert evaluate_required_jobs(statuses, expected=expected) == expected_failures

    argv = [f"--{job}={status}" for job, status in statuses.items()]
    argv.extend(f"--expect-{job}={str(flag).lower()}" for job, flag in expected.items())
    assert check_required_jobs.main(argv) == expected_exit_code

    stderr = capsys.readouterr().err
    if expected_failures:
        assert stderr == "\n".join(expected_failures) + "\n"
    else:
        assert stderr == ""


def test_validate_manifest_and_pull_images_allow_image_optional_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify image_required=false allows empty images in validation, summary rendering, and image pulls."""
    manifest = load_manifest()
    assert manifest["providers"]["teradata"]["images"] == []
    assert manifest["providers"]["teradata"]["image_required"] is False

    selection = select_providers(manifest, ["src/pytest_databases/docker/teradata.py"])
    assert selection["providers"] == ["teradata"]
    assert selection["image_pull_count"] == 0
    assert selection["images"] == []
    summary = render_summary(selection, manifest=manifest)
    assert "- **teradata**: none" in summary

    pull_calls: list[list[str]] = []

    def _record_pull(cmd: list[str]) -> bool:
        pull_calls.append(cmd)
        return True

    assert pull_provider_images(manifest, "teradata", run_command=_record_pull) == []
    assert pull_calls == []

    monkeypatch.setattr(pull_images.shutil, "which", lambda _name: None)
    assert pull_images.main(["--provider", "teradata"]) == 0

    missing_required_images = copy.deepcopy(manifest)
    missing_required_images["providers"]["minio"]["images"] = []
    with pytest.raises(ManifestValidationError, match="must own at least one image"):
        validate_manifest(missing_required_images, project_root=PROJECT_ROOT)

    invalid_flag = copy.deepcopy(manifest)
    invalid_flag["providers"]["teradata"]["image_required"] = "no"
    with pytest.raises(ManifestValidationError, match="image_required must be a boolean"):
        validate_manifest(invalid_flag, project_root=PROJECT_ROOT)


@pytest.mark.parametrize(
    ("use_live", "include_cost_budgets", "pass_manifest", "expected_load_calls"),
    [
        (True, True, False, 0),
        (False, True, False, 0),
        (False, False, True, 0),
        (False, False, False, 1),
    ],
    ids=[
        "live_manifest",
        "selection_cost_budgets",
        "explicit_manifest",
        "legacy_fallback",
    ],
)
def test_render_summary_dynamic_cost_budgets(
    monkeypatch: pytest.MonkeyPatch,
    use_live: bool,
    include_cost_budgets: bool,
    pass_manifest: bool,
    expected_load_calls: int,
) -> None:
    """Verify render_summary computes dynamic cost budgets without hidden disk reads.

    Args:
        monkeypatch: Pytest fixture for patching module attributes.
        use_live: Whether to run against the checked-in repository manifest.
        include_cost_budgets: Whether selection includes computed ``cost_budgets``.
        pass_manifest: Whether to pass ``manifest=`` explicitly to ``render_summary``.
        expected_load_calls: Expected count of fallback ``load_manifest`` calls.
    """
    if use_live:
        manifest = load_manifest()
        provider_count = len(manifest["providers"])
        image_count = sum(len(provider["images"]) for provider in manifest["providers"].values())
        python_count = len(manifest["supported_python_versions"])
        expected_budgets = {
            "shared_runtime_jobs": provider_count,
            "shared_runtime_pulls": image_count,
            "full_jobs": provider_count * python_count,
            "full_pulls": image_count * python_count,
        }
    else:
        manifest = _synthetic_budget_manifest()
        expected_budgets = {
            "shared_runtime_jobs": 2,
            "shared_runtime_pulls": 3,
            "full_jobs": 4,
            "full_pulls": 6,
        }

    load_calls = 0

    def _mock_load_manifest() -> dict[str, Any]:
        nonlocal load_calls
        load_calls += 1
        if expected_load_calls == 0:
            message = "load_manifest must not be called when budgets or manifest are supplied"
            raise AssertionError(message)
        return manifest

    monkeypatch.setattr(select_provider_tests, "load_manifest", _mock_load_manifest)

    if include_cost_budgets:
        selection = select_providers(manifest, ["README.md"])
        assert selection["cost_budgets"] == expected_budgets
    else:
        selection = _minimal_selection_without_budgets()

    summary = render_summary(selection, manifest=manifest) if pass_manifest else render_summary(selection)

    assert load_calls == expected_load_calls
    assert "| Docs-only target | 0 | 0 |" in summary
    assert "| Single-provider target | 1 | provider-owned only |" in summary
    assert (
        f"| Shared runtime target | {expected_budgets['shared_runtime_jobs']} | "
        f"{expected_budgets['shared_runtime_pulls']} |" in summary
    )
    assert (
        f"| Manual/label full target | {expected_budgets['full_jobs']} | {expected_budgets['full_pulls']} |" in summary
    )


@pytest.mark.parametrize(
    "missing_key",
    [
        "shared_runtime_jobs",
        "shared_runtime_pulls",
        "full_jobs",
        "full_pulls",
    ],
)
def test_render_summary_rejects_malformed_cost_budgets_without_disk_read(
    monkeypatch: pytest.MonkeyPatch,
    missing_key: str,
) -> None:
    """Verify partial cost_budgets mappings fail with KeyError without calling load_manifest.

    Args:
        monkeypatch: Pytest fixture for patching module attributes.
        missing_key: Budget key omitted from the selection payload.
    """

    def _forbid_load_manifest() -> dict[str, Any]:
        message = "load_manifest must not be called when selection supplies cost_budgets"
        raise AssertionError(message)

    monkeypatch.setattr(select_provider_tests, "load_manifest", _forbid_load_manifest)

    budgets = {
        "shared_runtime_jobs": 2,
        "shared_runtime_pulls": 3,
        "full_jobs": 4,
        "full_pulls": 6,
    }
    budgets.pop(missing_key)
    selection = _minimal_selection_without_budgets()
    selection["cost_budgets"] = budgets

    with pytest.raises(KeyError, match=missing_key):
        render_summary(selection)


@pytest.mark.parametrize(
    ("base_overrides", "head_overrides", "base_ref", "expected"),
    [
        ({}, {}, "main", []),
        (
            {},
            {"provider_updates": {"minio": {"images": ["cgr.dev/chainguard/minio:v2"]}}},
            "main",
            ["minio"],
        ),
        (
            {
                "removed_providers": ("minio",),
                "compatibility_paths": ["tests/test_postgres.py::test_plugin_imports_without_psycopg"],
            },
            {
                "provider_updates": {"postgres": {"images": ["postgres:17"]}},
                "compatibility_paths": ["tests/test_postgres.py::test_plugin_imports_without_psycopg"],
            },
            "main",
            ["minio", "postgres"],
        ),
        (
            {},
            {
                "provider_updates": {
                    "minio": {"images": ["cgr.dev/chainguard/minio:v2"]},
                    "rustfs": {"images": ["rustfs/rustfs:v2"]},
                }
            },
            "main",
            ["minio", "rustfs"],
        ),
        (
            {},
            {"shared_updates": {"metadata_only_globs": ["Makefile", "LICENSE"]}},
            "main",
            None,
        ),
        (
            {},
            {"shared_updates": {"supported_python_versions": ["3.12"]}},
            "main",
            None,
        ),
        (
            {},
            {"removed_providers": ("rustfs",)},
            "main",
            None,
        ),
        (
            {},
            {"compatibility_paths": ["tests/test_minio.py::test_plugin_imports_without_minio"]},
            "main",
            None,
        ),
        (
            {},
            {"compatibility_paths": [*_DEFAULT_COMPATIBILITY_PATHS, "tests/test_minio.py::test_new"]},
            "main",
            ["minio"],
        ),
        (
            {},
            {"compatibility_paths": [*_DEFAULT_COMPATIBILITY_PATHS, "tests/test_unowned.py::test_x"]},
            "main",
            None,
        ),
        (
            {
                "provider_updates": {
                    "minio": {"test_paths": ["tests/test_shared.py"]},
                    "rustfs": {"test_paths": ["tests/test_shared.py"]},
                }
            },
            {
                "provider_updates": {
                    "minio": {"test_paths": ["tests/test_shared.py"]},
                    "rustfs": {"test_paths": ["tests/test_shared.py"]},
                },
                "compatibility_paths": [*_DEFAULT_COMPATIBILITY_PATHS, "tests/test_shared.py::test_x"],
            },
            "main",
            None,
        ),
        ({}, {}, "missing-ref", None),
    ],
    ids=[
        "unchanged",
        "single_provider_edit",
        "multiple_providers_edited_and_added",
        "multiple_existing_providers_edited",
        "shared_metadata_globs_changed",
        "shared_python_versions_changed",
        "provider_removed",
        "compatibility_entry_removed",
        "compatibility_entry_added_single_owner",
        "compatibility_entry_added_unowned",
        "compatibility_entry_added_multi_owner",
        "missing_base_ref",
    ],
)
def test_changed_manifest_provider_ids_branches(
    tmp_path: Path,
    base_overrides: dict[str, Any],
    head_overrides: dict[str, Any],
    base_ref: str,
    expected: list[str] | None,
) -> None:
    """Verify changed_manifest_provider_ids classification across manifest diff branches.

    Args:
        tmp_path: Temporary directory for the isolated git repository.
        base_overrides: Overrides passed to ``_manifest_with`` for the committed base manifest.
        head_overrides: Overrides passed to ``_manifest_with`` for the candidate head manifest.
        base_ref: Git reference name queried against the temporary repository.
        expected: Expected sorted provider list or ``None`` when all-providers escalation is required.
    """
    base_manifest = _manifest_with(**base_overrides)
    head_manifest = _manifest_with(**head_overrides)
    _commit_base_manifest(tmp_path, base_manifest)
    assert changed_manifest_provider_ids(base_ref, head_manifest, cwd=tmp_path) == expected


def test_changed_manifest_provider_ids_missing_git_executable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify changed_manifest_provider_ids raises RuntimeError when git is unavailable.

    Args:
        monkeypatch: Pytest fixture for patching module attributes.
        tmp_path: Temporary directory passed as repository root.
    """
    monkeypatch.setattr(select_provider_tests, "GIT_EXECUTABLE", None)
    with pytest.raises(RuntimeError, match="git executable was not found"):
        changed_manifest_provider_ids("main", _manifest_with(), cwd=tmp_path)


_BASE_PYPROJECT_TOML = """
[build-system]
build-backend = "hatchling.build"
requires = ["hatchling"]

[project]
name = "pytest-databases"
version = "0.21.0"
dependencies = ["pytest", "filelock", "docker"]

[project.optional-dependencies]
duckdb = ["duckdb"]

[dependency-groups]
build = ["bump-my-version"]
doc = ["shibuya"]
lint = ["ruff"]
test = ["pytest"]

[tool.bumpversion]
current_version = "0.21.0"

[tool.ruff]
line-length = 120

[tool.mypy]
pretty = true

[tool.pytest.ini_options]
addopts = "--dist=loadgroup"
"""


@pytest.mark.parametrize(
    ("head_toml", "expected"),
    [
        (
            _BASE_PYPROJECT_TOML.replace('version = "0.21.0"', 'version = "0.22.0"'),
            "metadata",
        ),
        (
            _BASE_PYPROJECT_TOML
            .replace('current_version = "0.21.0"', 'current_version = "0.22.0"')
            .replace("line-length = 120", "line-length = 100")
            .replace("pretty = true", "pretty = false"),
            "metadata",
        ),
        (
            _BASE_PYPROJECT_TOML.replace('doc = ["shibuya"]', 'doc = ["shibuya", "sphinx>=8.0"]'),
            "doc",
        ),
        (
            _BASE_PYPROJECT_TOML.replace('lint = ["ruff"]', 'lint = ["ruff", "mypy"]'),
            "metadata",
        ),
        (
            _BASE_PYPROJECT_TOML.replace(
                'dependencies = ["pytest", "filelock", "docker"]',
                'dependencies = ["pytest", "filelock", "docker", "httpx"]',
            ),
            "runtime",
        ),
        (
            _BASE_PYPROJECT_TOML.replace('duckdb = ["duckdb"]', 'duckdb = ["duckdb>=1.0"]'),
            "runtime",
        ),
        (
            _BASE_PYPROJECT_TOML.replace('test = ["pytest"]', 'test = ["pytest", "cryptography"]'),
            "runtime",
        ),
        (
            _BASE_PYPROJECT_TOML.replace('addopts = "--dist=loadgroup"', 'addopts = "-q"'),
            "runtime",
        ),
        (
            f"{_BASE_PYPROJECT_TOML}\n[tool.unknown]\nflag = true\n",
            "runtime",
        ),
        (
            "[project\nbroken =",
            "runtime",
        ),
    ],
    ids=[
        "version_bump",
        "ruff_mypy_bumpversion_edit",
        "dependency_groups_doc",
        "dependency_groups_lint",
        "project_dependencies",
        "project_optional_dependencies",
        "dependency_groups_test",
        "tool_pytest",
        "unknown_tool_table",
        "invalid_toml",
    ],
)
def test_classify_pyproject_diff(head_toml: str, expected: str) -> None:
    """Verify section-aware pyproject.toml diff classification and fail-closed defaults."""
    assert classify_pyproject_diff(_BASE_PYPROJECT_TOML, head_toml) == expected


_BASE_UV_LOCK = """
version = 1
revision = 5
requires-python = ">=3.11"

[[package]]
name = "pytest-databases"
version = "0.21.0"
source = { editable = "." }
dependencies = [
    { name = "docker" },
    { name = "filelock" },
    { name = "pytest" },
]

[[package]]
name = "pytest"
version = "9.2.0"
source = { registry = "https://pypi.org/simple" }
"""


@pytest.mark.parametrize(
    ("head_lock", "expected"),
    [
        (
            _BASE_UV_LOCK.replace('version = "0.21.0"', 'version = "0.22.0"'),
            "metadata",
        ),
        (
            _BASE_UV_LOCK.replace('version = "9.2.0"', 'version = "9.2.1"'),
            "runtime",
        ),
        (
            _BASE_UV_LOCK.replace(
                '{ name = "pytest" },\n]',
                '{ name = "pytest" },\n    { name = "cryptography" },\n]',
            ),
            "runtime",
        ),
        (
            _BASE_UV_LOCK.replace("revision = 5", "revision = 6"),
            "runtime",
        ),
        (
            "[[package\nbroken =",
            "runtime",
        ),
    ],
    ids=[
        "editable_version_only_bump",
        "third_party_package_bump",
        "editable_dependency_list_change",
        "top_level_revision_change",
        "malformed_toml",
    ],
)
def test_classify_uv_lock_diff(head_lock: str, expected: str) -> None:
    """Verify uv.lock diffing allows editable root version bumps and fails closed otherwise."""
    assert classify_uv_lock_diff(_BASE_UV_LOCK, head_lock) == expected


@pytest.mark.parametrize(
    ("changed_path", "expected_providers", "expected_pull_count", "expected_extras"),
    [
        (
            "src/pytest_databases/embedded/postgres.py",
            ["embedded_postgres"],
            0,
            ["embedded-postgres"],
        ),
        (
            "src/pytest_databases/embedded/_pgwire.py",
            ["embedded_postgres", "postgres"],
            24,
            ["embedded-postgres"],
        ),
        (
            "src/pytest_databases/docker/postgres.py",
            ["embedded_postgres", "postgres"],
            24,
            ["embedded-postgres"],
        ),
    ],
    ids=["embedded_postgres_only", "pgwire_triggers_both", "docker_postgres_triggers_both"],
)
def test_embedded_postgres_split_and_trigger_globs(
    changed_path: str,
    expected_providers: list[str],
    expected_pull_count: int,
    expected_extras: list[str],
) -> None:
    """Verify embedded_postgres runs isolated without Docker pulls while shared wire changes trigger both."""
    manifest = load_manifest()
    selection = select_providers(manifest, [changed_path])
    assert selection["mode"] == "selective"
    assert selection["providers"] == expected_providers
    assert selection["image_pull_count"] == expected_pull_count
    cells_by_provider = {cell["provider"]: cell for cell in selection["provider_matrix"]["include"]}
    assert cells_by_provider["embedded_postgres"]["extras"] == expected_extras


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("workers", True, "workers must be a positive integer"),
        ("workers", 0, "workers must be a positive integer"),
        ("workers", -1, "workers must be a positive integer"),
        ("extras", ["nonexistent-extra"], "references unknown extra"),
        ("extras", "duckdb", "extras must be a list of strings"),
        ("trigger_globs", ["../escape.py"], "unsafe path in provider manifest"),
        ("trigger_globs", ["/abs/path.py"], "unsafe path in provider manifest"),
    ],
    ids=[
        "bool_workers",
        "zero_workers",
        "negative_workers",
        "unknown_extra",
        "non_list_extras",
        "traversal_trigger_glob",
        "absolute_trigger_glob",
    ],
)
def test_validate_manifest_rejects_invalid_provider_metadata(
    field: str,
    value: Any,
    match: str,
) -> None:
    """Verify validate_manifest rejects invalid workers, unknown extras, and unsafe trigger_globs."""
    manifest = load_manifest()
    manifest["providers"]["minio"][field] = value
    with pytest.raises(ManifestValidationError, match=match):
        validate_manifest(manifest, project_root=PROJECT_ROOT)


@pytest.mark.parametrize(
    ("dependency_classifications", "expected_mode", "expected_docs", "expected_quality"),
    [
        ({"pyproject.toml": "metadata", "uv.lock": "metadata"}, "metadata-only", False, True),
        ({"pyproject.toml": "doc", "uv.lock": "metadata"}, "metadata-only", True, True),
    ],
    ids=["metadata_only_deps", "doc_dep_enables_docs_and_quality"],
)
def test_select_providers_uses_dependency_classifications(
    dependency_classifications: dict[str, Any],
    expected_mode: str,
    expected_docs: bool,
    expected_quality: bool,
) -> None:
    """Verify metadata and doc dependency diffs avoid full provider escalation."""
    manifest = load_manifest()
    selection = select_providers(
        manifest,
        ["pyproject.toml", "uv.lock"],
        dependency_classifications=dependency_classifications,
    )
    assert selection["mode"] == expected_mode
    assert selection["providers"] == []
    assert selection["run_docs"] is expected_docs
    assert selection["run_quality"] is expected_quality
    assert selection["run_compatibility"] is False


def test_classify_dependency_file_diffs_from_git_repo(tmp_path: Path) -> None:
    """Verify classify_dependency_file_diffs reads base_ref from git and fails closed on missing refs."""
    assert GIT_EXECUTABLE is not None
    _init_git_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(_BASE_PYPROJECT_TOML, encoding="utf-8")
    (tmp_path / "uv.lock").write_text(_BASE_UV_LOCK, encoding="utf-8")
    subprocess.run(
        [GIT_EXECUTABLE, "add", "pyproject.toml", "uv.lock"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run([GIT_EXECUTABLE, "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)

    (tmp_path / "pyproject.toml").write_text(
        _BASE_PYPROJECT_TOML.replace('version = "0.21.0"', 'version = "0.22.0"'),
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        _BASE_UV_LOCK.replace('version = "0.21.0"', 'version = "0.22.0"'),
        encoding="utf-8",
    )

    assert classify_dependency_file_diffs("HEAD", ["pyproject.toml", "uv.lock", "README.md"], cwd=tmp_path) == {
        "pyproject.toml": "metadata",
        "uv.lock": "metadata",
    }
    assert classify_dependency_file_diffs("missing-ref", ["pyproject.toml", "uv.lock"], cwd=tmp_path) == {
        "pyproject.toml": "runtime",
        "uv.lock": "runtime",
    }


def test_main_full_provider_and_python_version_filters(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify --full --provider postgres --python-version 3.12 emits one matrix cell and rejects invalid filters."""
    exit_code = main(["--full", "--provider", "postgres", "--python-version", "3.12"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "full"
    assert payload["providers"] == ["postgres"]
    assert payload["provider_job_count"] == 1
    assert payload["provider_matrix"] == {
        "include": [
            {
                "provider": "postgres",
                "python-version": "3.12",
                "test_paths": ["tests/test_postgres.py"],
                "extras": [],
            }
        ]
    }

    with pytest.raises(SystemExit) as bad_provider:
        main(["--full", "--provider", "nonexistent"])
    assert bad_provider.value.code != 0

    with pytest.raises(SystemExit) as bad_python:
        main(["--full", "--python-version", "3.9"])
    assert bad_python.value.code != 0


@pytest.mark.parametrize(
    ("image", "expected_split", "expected_tag"),
    [
        pytest.param("postgres:19", (None, "library/postgres", ":19"), "library--postgres--19", id="official-tagged"),
        pytest.param(
            "busybox", (None, "library/busybox", ":latest"), "library--busybox--latest", id="official-default"
        ),
        pytest.param(
            "docker.io/library/redis:latest",
            (None, "library/redis", ":latest"),
            "library--redis--latest",
            id="explicit-docker-io",
        ),
        pytest.param(
            "dolthub/dolt-sql-server:latest",
            (None, "dolthub/dolt-sql-server", ":latest"),
            "dolthub--dolt-sql-server--latest",
            id="org-tagged",
        ),
        pytest.param(
            "eqalpha/keydb",
            (None, "eqalpha/keydb", ":latest"),
            "eqalpha--keydb--latest",
            id="org-default-tag",
        ),
        pytest.param(
            "cgr.dev/chainguard/minio:latest",
            ("cgr.dev", "chainguard/minio", ":latest"),
            "chainguard--minio--latest",
            id="non-docker-hub",
        ),
        pytest.param(
            "localhost:5000/team/app:v1",
            ("localhost:5000", "team/app", ":v1"),
            "team--app--v1",
            id="localhost-port-registry",
        ),
    ],
)
def test_split_image_reference_and_mirror_tag(
    image: str,
    expected_split: tuple[str | None, str, str],
    expected_tag: str,
) -> None:
    """Verify image reference normalization and deterministic GHCR mirror tag encoding."""
    assert split_image_reference(image) == expected_split
    assert encode_mirror_tag(image) == expected_tag


@pytest.mark.parametrize(
    ("image", "mirror_repo", "expected_candidates"),
    [
        pytest.param(
            "postgres:19",
            DEFAULT_GHCR_MIRROR_REPO,
            [
                f"{DEFAULT_GHCR_MIRROR_REPO}:library--postgres--19",
                "mirror.gcr.io/library/postgres:19",
                "public.ecr.aws/docker/library/postgres:19",
                "postgres:19",
            ],
            id="official-with-ghcr-mirror",
        ),
        pytest.param(
            "elasticsearch:9.5.7",
            None,
            [
                "docker.elastic.co/elasticsearch/elasticsearch:9.5.7",
                "mirror.gcr.io/library/elasticsearch:9.5.7",
                "public.ecr.aws/docker/library/elasticsearch:9.5.7",
                "elasticsearch:9.5.7",
            ],
            id="official-with-upstream-alias",
        ),
        pytest.param(
            "gvenzl/oracle-free:23-slim-faststart",
            DEFAULT_GHCR_MIRROR_REPO,
            [
                f"{DEFAULT_GHCR_MIRROR_REPO}:gvenzl--oracle-free--23-slim-faststart",
                "ghcr.io/gvenzl/oracle-free:23-slim-faststart",
                "mirror.gcr.io/gvenzl/oracle-free:23-slim-faststart",
                "gvenzl/oracle-free:23-slim-faststart",
            ],
            id="org-with-ghcr-alias-and-mirror",
        ),
        pytest.param(
            "dolthub/dolt-sql-server:latest",
            None,
            [
                "mirror.gcr.io/dolthub/dolt-sql-server:latest",
                "dolthub/dolt-sql-server:latest",
            ],
            id="org-without-alias",
        ),
        pytest.param(
            "cgr.dev/chainguard/minio:latest",
            DEFAULT_GHCR_MIRROR_REPO,
            ["cgr.dev/chainguard/minio:latest"],
            id="non-docker-hub-unchanged",
        ),
    ],
)
def test_resolve_pull_candidates_orders_mirrors_before_docker_hub(
    image: str,
    mirror_repo: str | None,
    expected_candidates: list[str],
) -> None:
    """Verify resolve_pull_candidates tries mirrors before Docker Hub and leaves other registries untouched."""
    assert resolve_pull_candidates(image, mirror_repo=mirror_repo) == expected_candidates


def test_pull_provider_images_tags_mirror_hit_and_skips_local_cache() -> None:
    """Verify mirrored pulls retag back to the canonical image and already-local images skip pulling."""
    manifest = _manifest_with(
        provider_updates={"postgres": {"images": ["postgres:18"]}},
    )
    commands: list[list[str]] = []

    def mirror_runner(cmd: list[str]) -> bool:
        commands.append(cmd)
        if cmd[1:3] == ["image", "inspect"]:
            return False
        if cmd[1] == "pull":
            return cmd[2] == "mirror.gcr.io/library/postgres:18"
        return True

    failures = pull_provider_images(
        manifest,
        "postgres",
        run_command=mirror_runner,
        jitter=lambda _: 0.0,
        mirror_repo=DEFAULT_GHCR_MIRROR_REPO,
    )
    assert failures == []
    assert commands == [
        ["docker", "image", "inspect", "postgres:18"],
        ["docker", "pull", f"{DEFAULT_GHCR_MIRROR_REPO}:library--postgres--18"],
        ["docker", "pull", "mirror.gcr.io/library/postgres:18"],
        ["docker", "tag", "mirror.gcr.io/library/postgres:18", "postgres:18"],
        ["docker", "rmi", "mirror.gcr.io/library/postgres:18"],
    ]

    cached_commands: list[list[str]] = []

    def cached_runner(cmd: list[str]) -> bool:
        cached_commands.append(cmd)
        return cmd[1:3] == ["image", "inspect"]

    assert (
        pull_provider_images(
            manifest,
            "postgres",
            run_command=cached_runner,
            mirror_repo=DEFAULT_GHCR_MIRROR_REPO,
        )
        == []
    )
    assert cached_commands == [["docker", "image", "inspect", "postgres:18"]]


def test_sync_mirror_images_skips_current_copies_changed_and_falls_back_to_v2s2(tmp_path: Path) -> None:
    """Verify sync_mirror_images only mirrors Docker Hub images, skips matching digests, and retries v2s2."""
    authfile = str(tmp_path / "docker-config.json")
    manifest = _manifest_with(
        provider_updates={
            "minio": {"images": ["cgr.dev/chainguard/minio:latest"]},
            "postgres": {"images": ["postgres:18"]},
            "rustfs": {"images": ["rustfs/rustfs:latest"]},
        },
    )
    pg_dest = mirror_image_reference("postgres:18", DEFAULT_GHCR_MIRROR_REPO)
    rustfs_dest = mirror_image_reference("rustfs/rustfs:latest", DEFAULT_GHCR_MIRROR_REPO)
    assert pg_dest is not None
    assert rustfs_dest is not None

    digests: dict[str, str | None] = {
        pg_dest: "sha256:same",
        "mirror.gcr.io/library/postgres:18": "sha256:same",
        rustfs_dest: "sha256:old",
        "ghcr.io/rustfs/rustfs:latest": "sha256:new",
    }
    skopeo_calls: list[list[str]] = []

    def fake_skopeo(cmd: list[str]) -> bool:
        skopeo_calls.append(cmd)
        return "--format" in cmd

    copied, skipped, failed = sync_mirror_images(
        manifest,
        mirror_repo=DEFAULT_GHCR_MIRROR_REPO,
        run_command=fake_skopeo,
        inspect_digest=digests.get,
        jitter=lambda _: 0.0,
        attempts=2,
        authfile=authfile,
    )
    assert copied == ["rustfs/rustfs:latest"]
    assert skipped == ["postgres:18"]
    assert failed == []
    assert skopeo_calls == [
        [
            "skopeo",
            "copy",
            "--all",
            "--retry-times",
            "3",
            "--authfile",
            authfile,
            "docker://ghcr.io/rustfs/rustfs:latest",
            f"docker://{rustfs_dest}",
        ],
        [
            "skopeo",
            "copy",
            "--format",
            "v2s2",
            "--retry-times",
            "3",
            "--authfile",
            authfile,
            "docker://ghcr.io/rustfs/rustfs:latest",
            f"docker://{rustfs_dest}",
        ],
    ]

    with pytest.raises(UnknownProviderError, match="unknown provider"):
        sync_mirror_images(manifest, provider_ids=["missing"], run_command=fake_skopeo, inspect_digest=digests.get)


def test_mirror_images_workflow_is_metadata_only_and_tags_within_oci_limit() -> None:
    """Verify mirror-images.yml routes to metadata-only and every manifest Docker Hub image encodes cleanly."""
    manifest = load_manifest()
    selection = select_providers(manifest, [".github/workflows/mirror-images.yml"])
    assert selection["mode"] == "metadata-only"
    assert selection["providers"] == []

    encoded_tags: set[str] = set()
    normalized_refs: set[tuple[str, str]] = set()
    for provider in manifest["providers"].values():
        for image in provider["images"]:
            registry, repo_path, ref_suffix = split_image_reference(image)
            if registry is not None:
                continue
            tag = encode_mirror_tag(image)
            assert len(tag) <= 128
            encoded_tags.add(tag)
            normalized_refs.add((repo_path, ref_suffix))
    assert len(encoded_tags) == len(normalized_refs) > 0


def _synthetic_budget_manifest() -> dict[str, Any]:
    """Return a two-provider, two-Python manifest for deterministic budget testing."""
    return {
        "schema_version": 1,
        "supported_python_versions": ["3.12", "3.13"],
        "shared_all_provider_paths": [],
        "provider_scoped_dependency_paths": ["pyproject.toml"],
        "docs_only_globs": ["*.md"],
        "metadata_only_globs": ["Makefile"],
        "compatibility_test_paths": [],
        "providers": {
            "alpha": {
                "source_globs": ["src/alpha.py"],
                "test_paths": ["tests/test_alpha.py"],
                "images": ["alpha:1"],
                "docs_globs": ["docs/alpha.rst"],
            },
            "beta": {
                "source_globs": ["src/beta.py"],
                "test_paths": ["tests/test_beta.py"],
                "images": ["beta:1", "beta:2"],
                "docs_globs": ["docs/beta.rst"],
            },
        },
    }


def _minimal_selection_without_budgets() -> dict[str, Any]:
    """Return a synthetic selection payload omitting ``cost_budgets``."""
    return {
        "mode": "selective",
        "providers": ["alpha"],
        "provider_job_count": 1,
        "image_pull_count": 1,
        "reason": "selected providers owning changed paths: alpha",
        "changed_paths": ["src/alpha.py"],
        "test_paths": ["tests/test_alpha.py"],
        "images": ["alpha:1"],
        "provider_images": {"alpha": ["alpha:1"]},
    }


def _manifest_with(
    *,
    shared_updates: Mapping[str, Any] | None = None,
    provider_updates: Mapping[str, Mapping[str, Any]] | None = None,
    removed_providers: tuple[str, ...] = (),
    compatibility_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Build a synthetic provider manifest with targeted overrides.

    Args:
        shared_updates: Top-level manifest key overrides.
        provider_updates: Per-provider field overrides merged into ``providers``.
        removed_providers: Provider IDs to remove from ``providers``.
        compatibility_paths: Replacement list for ``compatibility_test_paths``.

    Returns:
        Copy of the base synthetic manifest with requested overrides applied.
    """
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "supported_python_versions": ["3.11", "3.12", "3.13", "3.14", "3.15"],
        "shared_all_provider_paths": ["src/pytest_databases/_service.py"],
        "provider_scoped_dependency_paths": ["pyproject.toml", "uv.lock"],
        "docs_only_globs": ["*.md", "docs/**"],
        "metadata_only_globs": ["Makefile"],
        "compatibility_test_paths": list(_DEFAULT_COMPATIBILITY_PATHS),
        "providers": {
            "minio": {
                "source_globs": ["src/pytest_databases/docker/minio.py"],
                "test_paths": ["tests/test_minio.py"],
                "images": ["cgr.dev/chainguard/minio:latest"],
                "docs_globs": ["docs/supported-databases/minio.rst"],
            },
            "postgres": {
                "source_globs": ["src/pytest_databases/docker/postgres.py"],
                "test_paths": ["tests/test_postgres.py"],
                "images": ["postgres:18"],
                "docs_globs": ["docs/supported-databases/postgres.rst"],
            },
            "rustfs": {
                "source_globs": ["src/pytest_databases/docker/rustfs.py"],
                "test_paths": ["tests/test_rustfs.py"],
                "images": ["rustfs/rustfs:latest"],
                "docs_globs": ["docs/supported-databases/rustfs.rst"],
            },
        },
    }
    if shared_updates:
        manifest.update(copy.deepcopy(dict(shared_updates)))
    if compatibility_paths is not None:
        manifest["compatibility_test_paths"] = list(compatibility_paths)
    if provider_updates:
        for provider_id, updates in provider_updates.items():
            manifest["providers"][provider_id].update(copy.deepcopy(dict(updates)))
    for provider_id in removed_providers:
        manifest["providers"].pop(provider_id, None)
    return manifest


def _init_git_repo(repo_path: Path) -> None:
    """Initialize a temporary git repository with unsigned test commits enabled.

    Args:
        repo_path: Root path of the temporary git repository.
    """
    assert GIT_EXECUTABLE is not None
    subprocess.run([GIT_EXECUTABLE, "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run([GIT_EXECUTABLE, "config", "user.name", "Test"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(
        [GIT_EXECUTABLE, "config", "user.email", "test@example.com"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [GIT_EXECUTABLE, "config", "commit.gpgsign", "false"],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )


def _commit_base_manifest(repo_path: Path, manifest: Mapping[str, Any]) -> None:
    """Create a temporary git repository containing a committed base manifest.

    Args:
        repo_path: Root path of the temporary git repository.
        manifest: Manifest dictionary to write and commit on ``main``.
    """
    assert GIT_EXECUTABLE is not None
    _init_git_repo(repo_path)
    manifest_path = repo_path / MANIFEST_REPOSITORY_PATH
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    subprocess.run([GIT_EXECUTABLE, "add", MANIFEST_REPOSITORY_PATH], cwd=repo_path, check=True, capture_output=True)
    subprocess.run([GIT_EXECUTABLE, "commit", "-m", "base manifest"], cwd=repo_path, check=True, capture_output=True)
