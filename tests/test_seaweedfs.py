"""Tests for SeaweedFS S3-compatible object storage service fixtures."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker import seaweedfs as seaweedfs_mod
from pytest_databases.docker.seaweedfs import (
    DEFAULT_SEAWEEDFS_STARTUP_TIMEOUT,
    SEAWEEDFS_IMAGE,
    SeaweedFSService,
    provide_seaweedfs_service,
    seaweedfs_access_key,
    seaweedfs_default_bucket_name,
    seaweedfs_env,
    seaweedfs_image,
    seaweedfs_mem_limit,
    seaweedfs_platform,
    seaweedfs_port,
    seaweedfs_secret_key,
    seaweedfs_service,
    seaweedfs_startup_timeout,
    seaweedfs_tmpfs,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, unwrap_fixture


def test_plugin_imports_without_s3_clients(pytester: pytest.Pytester) -> None:
    """Verify the SeaweedFS plugin imports cleanly without optional S3 client libraries."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.seaweedfs",
        ("minio", "boto3", "botocore", "s3fs", "obstore"),
        expected_attrs=("SeaweedFSService", "seaweedfs_service"),
    )


def test_seaweedfs_default_credentials_and_image() -> None:
    """Verify SeaweedFS default credentials and image fixture values."""
    assert unwrap_fixture(seaweedfs_access_key)() == "pytest-databases-seaweedfs"
    assert unwrap_fixture(seaweedfs_secret_key)() == "pytest-databases-seaweedfs-secret"
    assert unwrap_fixture(seaweedfs_image)() == SEAWEEDFS_IMAGE


@pytest.mark.parametrize(
    ("env_bucket", "worker", "isolation_level", "expected"),
    [
        (None, None, "database", "pytest-databases"),
        ("custom-env", None, "database", "custom-env"),
        (None, "gw1", "database", "pytest-databases-1"),
        (None, "gw1", "server", "pytest-databases-1"),
        ("custom-env", "gw1", "database", "custom-env-1"),
        ("custom-env", "gw1", "server", "custom-env"),
        ("", "gw2", "database", "pytest-databases-2"),
    ],
)
def test_seaweedfs_default_bucket_name_isolates_xdist_workers(
    monkeypatch: pytest.MonkeyPatch,
    env_bucket: str | None,
    worker: str | None,
    isolation_level: str,
    expected: str,
) -> None:
    """Verify ``seaweedfs_default_bucket_name`` suffixes worker indices under ``database`` mode."""
    if env_bucket is None:
        monkeypatch.delenv("SEAWEEDFS_DEFAULT_BUCKET_NAME", raising=False)
    else:
        monkeypatch.setenv("SEAWEEDFS_DEFAULT_BUCKET_NAME", env_bucket)
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)

    assert unwrap_fixture(seaweedfs_default_bucket_name)(isolation_level) == expected


@pytest.mark.parametrize(
    ("secure", "expected"),
    [(False, "http://127.0.0.1:8333"), (True, "https://127.0.0.1:8333")],
)
def test_seaweedfs_service_endpoint_url_and_kwargs(secure: bool, expected: str) -> None:
    """Verify ``SeaweedFSService`` exposes clientless S3 endpoint, fsspec, and obstore configuration."""
    service = SeaweedFSService(
        host="127.0.0.1",
        port=8333,
        container=MagicMock(),
        endpoint="127.0.0.1:8333",
        access_key="key",
        secret_key="secret",
        secure=secure,
    )
    assert service.endpoint_url == expected
    assert service.fsspec_kwargs == {
        "endpoint_url": expected,
        "key": "key",
        "secret": "secret",
        "use_ssl": secure,
        "client_kwargs": {"endpoint_url": expected, "verify": False},
        "config_kwargs": {"s3": {"addressing_style": "path"}},
    }
    assert service.obstore_kwargs == {
        "aws_endpoint": expected,
        "aws_access_key_id": "key",
        "aws_secret_access_key": "secret",
        "aws_virtual_hosted_style_request": False,
        "client_options": {"allow_http": not secure},
    }


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_fn", "expected"),
    [
        pytest.param("SEAWEEDFS_PORT", None, seaweedfs_port, None, id="port-unset"),
        pytest.param("SEAWEEDFS_PORT", "8334", seaweedfs_port, 8334, id="port-set"),
        pytest.param(
            "SEAWEEDFS_STARTUP_TIMEOUT",
            None,
            seaweedfs_startup_timeout,
            DEFAULT_SEAWEEDFS_STARTUP_TIMEOUT,
            id="timeout-default",
        ),
        pytest.param("SEAWEEDFS_STARTUP_TIMEOUT", "45", seaweedfs_startup_timeout, 45, id="timeout-custom"),
        pytest.param("SEAWEEDFS_STARTUP_TIMEOUT", "0", seaweedfs_startup_timeout, ValueError, id="timeout-zero"),
        pytest.param("SEAWEEDFS_MEM_LIMIT", " 512m ", seaweedfs_mem_limit, "512m", id="mem-set"),
        pytest.param("SEAWEEDFS_PLATFORM", " linux/arm64 ", seaweedfs_platform, "linux/arm64", id="platform-set"),
    ],
)
def test_seaweedfs_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_fn: Any,
    expected: object,
) -> None:
    """Verify SeaweedFS tuning fixtures parse env overrides and forward options to ``DockerService.run``."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    unwrapped = unwrap_fixture(fixture_fn)
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            unwrapped()
        return
    assert unwrapped() == expected
    assert unwrap_fixture(seaweedfs_tmpfs)() is None
    assert unwrap_fixture(seaweedfs_env)() is None

    monkeypatch.setattr(seaweedfs_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(seaweedfs_mod.SeaweedFSService, "ensure_bucket", lambda _self, _name: None)
    monkeypatch.setattr(seaweedfs_mod, "tcp_port_open", lambda _h, _p: True)
    monkeypatch.setattr(seaweedfs_mod, "http_get_ok", lambda *_a, **_kw: True)
    mock_docker = MagicMock()
    svc_container = ServiceContainer(host="127.0.0.1", port=18333, container=MagicMock())
    mock_docker.run.return_value.__enter__.return_value = svc_container

    service_gen: Any = unwrap_fixture(seaweedfs_service)(
        mock_docker,
        "access",
        "secret",
        False,
        "pytest-databases",
        "database",
        SEAWEEDFS_IMAGE,
        18333,
        75,
        {"/data": "size=64m"},
        "512m",
        MappingProxyType({"S3_CUSTOM": "enabled"}),
        "linux/arm64",
    )
    svc = next(service_gen)
    assert svc.port == 18333
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["command"] == ["mini", "-dir=/data", "-ip.bind=0.0.0.0"]
    assert run_kwargs["container_port"] == 8333
    assert run_kwargs["host_port"] == 18333
    assert run_kwargs["timeout"] == 75
    assert run_kwargs["tmpfs"] == {"/data": "size=64m"}
    assert run_kwargs["mem_limit"] == "512m"
    assert run_kwargs["platform"] == "linux/arm64"
    assert run_kwargs["env"]["AWS_ACCESS_KEY_ID"] == "access"
    assert run_kwargs["env"]["AWS_SECRET_ACCESS_KEY"] == "secret"
    assert run_kwargs["env"]["S3_CUSTOM"] == "enabled"
    assert run_kwargs["check"](svc_container) is True


@pytest.mark.parametrize("bad_timeout", [0, -10, True])
def test_provide_seaweedfs_service_rejects_invalid_timeout(bad_timeout: Any) -> None:
    """Verify ``provide_seaweedfs_service`` rejects non-positive or boolean startup timeouts."""
    mock_docker = MagicMock()
    with (
        pytest.raises(ValueError, match="timeout must be a positive integer"),
        provide_seaweedfs_service(
            mock_docker,
            access_key="seaweedfs",
            secret_key="secret",
            secure=False,
            default_bucket_name="pytest-databases",
            isolation_level="database",
            timeout=bad_timeout,
        ),
    ):
        pass
    mock_docker.run.assert_not_called()


def test_seaweedfs_service_fixture(pytester: pytest.Pytester) -> None:
    """Verify live ``seaweedfs_service`` starts, answers ``/readyz``, and creates buckets."""
    pytester.makepyfile("""
    from pytest_databases.docker.seaweedfs import SeaweedFSService
    from pytest_databases.helpers import build_bucket_request, http_request, send_http_request

    pytest_plugins = ["pytest_databases.docker.seaweedfs"]

    def _head_bucket(service: SeaweedFSService, bucket: str) -> int:
        req = build_bucket_request(
            "HEAD", service.endpoint_url, bucket, access_key=service.access_key, secret_key=service.secret_key
        )
        status, _headers, _body = send_http_request(req)
        return status

    def test_seaweedfs_live(seaweedfs_service: SeaweedFSService, seaweedfs_default_bucket_name: str) -> None:
        status, _body = http_request(f"{seaweedfs_service.endpoint_url}/readyz", method="GET")
        assert status == 200
        assert _head_bucket(seaweedfs_service, seaweedfs_default_bucket_name) == 200
        seaweedfs_service.ensure_bucket("extra-seaweed-bucket")
        assert _head_bucket(seaweedfs_service, "extra-seaweed-bucket") == 200
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_xdist_isolate_database(pytester: pytest.Pytester) -> None:
    """Verify database-isolated ``seaweedfs_service`` suffixes bucket names per xdist worker."""
    pytester.makepyfile("""
    from pytest_databases.docker.seaweedfs import SeaweedFSService
    from pytest_databases.helpers import build_bucket_request, get_xdist_worker_num, send_http_request

    pytest_plugins = ["pytest_databases.docker.seaweedfs"]

    def _head_bucket(service: SeaweedFSService, bucket: str) -> int:
        req = build_bucket_request(
            "HEAD", service.endpoint_url, bucket, access_key=service.access_key, secret_key=service.secret_key
        )
        status, _headers, _body = send_http_request(req)
        return status

    def test_one(seaweedfs_service: SeaweedFSService, seaweedfs_default_bucket_name: str) -> None:
        assert seaweedfs_default_bucket_name == f"pytest-databases-{get_xdist_worker_num()}"
        assert _head_bucket(seaweedfs_service, seaweedfs_default_bucket_name) == 200

    def test_two(seaweedfs_service: SeaweedFSService, seaweedfs_default_bucket_name: str) -> None:
        assert seaweedfs_default_bucket_name == f"pytest-databases-{get_xdist_worker_num()}"
        assert _head_bucket(seaweedfs_service, seaweedfs_default_bucket_name) == 200
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)
