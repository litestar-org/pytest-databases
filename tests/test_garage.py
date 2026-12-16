"""Tests for Garage S3-compatible distributed object storage service fixtures."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker import garage as garage_mod
from pytest_databases.docker.garage import (
    DEFAULT_GARAGE_ACCESS_KEY,
    DEFAULT_GARAGE_ADMIN_TOKEN,
    DEFAULT_GARAGE_IMAGE,
    DEFAULT_GARAGE_REGION,
    DEFAULT_GARAGE_SECRET_KEY,
    DEFAULT_GARAGE_STARTUP_TIMEOUT,
    GarageService,
    garage_access_key,
    garage_admin_port,
    garage_admin_token,
    garage_default_bucket_name,
    garage_env,
    garage_image,
    garage_mem_limit,
    garage_platform,
    garage_port,
    garage_region,
    garage_secret_key,
    garage_service,
    garage_startup_timeout,
    garage_tmpfs,
    provide_garage_service,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from pathlib import Path


def test_plugin_imports_without_s3_clients(pytester: pytest.Pytester) -> None:
    """Verify the Garage plugin imports cleanly without optional S3 client libraries."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.garage",
        ("minio", "boto3", "botocore", "s3fs", "obstore"),
        expected_attrs=("GarageService", "garage_service"),
    )


def test_garage_default_credentials_and_image() -> None:
    """Verify Garage default credentials, region, and image fixture values."""
    assert unwrap_fixture(garage_access_key)() == DEFAULT_GARAGE_ACCESS_KEY
    assert unwrap_fixture(garage_secret_key)() == DEFAULT_GARAGE_SECRET_KEY
    assert unwrap_fixture(garage_admin_token)() == DEFAULT_GARAGE_ADMIN_TOKEN
    assert unwrap_fixture(garage_region)() == DEFAULT_GARAGE_REGION
    assert unwrap_fixture(garage_image)() == DEFAULT_GARAGE_IMAGE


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
def test_garage_default_bucket_name_isolates_xdist_workers(
    monkeypatch: pytest.MonkeyPatch,
    env_bucket: str | None,
    worker: str | None,
    isolation_level: str,
    expected: str,
) -> None:
    """Verify ``garage_default_bucket_name`` suffixes worker indices under ``database`` mode."""
    if env_bucket is None:
        monkeypatch.delenv("GARAGE_DEFAULT_BUCKET_NAME", raising=False)
    else:
        monkeypatch.setenv("GARAGE_DEFAULT_BUCKET_NAME", env_bucket)
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)

    assert unwrap_fixture(garage_default_bucket_name)(isolation_level) == expected


def test_garage_service_endpoint_and_region_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``GarageService`` exposes endpoint URLs and passes ``self.region`` to ``create_s3_bucket``."""
    captured: list[dict[str, object]] = []

    def _fake_create_bucket(endpoint_url: str, bucket_name: str, **kwargs: object) -> bool:
        captured.append({"endpoint_url": endpoint_url, "bucket_name": bucket_name, **kwargs})
        return True

    monkeypatch.setattr(garage_mod, "create_s3_bucket", _fake_create_bucket)
    service = GarageService(
        host="127.0.0.1",
        port=3900,
        container=MagicMock(),
        endpoint="127.0.0.1:3900",
        admin_endpoint="http://127.0.0.1:3903",
        access_key=DEFAULT_GARAGE_ACCESS_KEY,
        secret_key=DEFAULT_GARAGE_SECRET_KEY,
        admin_token=DEFAULT_GARAGE_ADMIN_TOKEN,
        region="eu-west-1",
        secure=False,
    )
    assert service.endpoint_url == "http://127.0.0.1:3900"
    assert service.admin_endpoint == "http://127.0.0.1:3903"
    service.ensure_bucket("team-bucket")
    assert captured == [
        {
            "endpoint_url": "http://127.0.0.1:3900",
            "bucket_name": "team-bucket",
            "access_key": DEFAULT_GARAGE_ACCESS_KEY,
            "secret_key": DEFAULT_GARAGE_SECRET_KEY,
            "region": "eu-west-1",
        }
    ]


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_fn", "expected"),
    [
        pytest.param("GARAGE_PORT", None, garage_port, None, id="port-unset"),
        pytest.param("GARAGE_PORT", "13900", garage_port, 13900, id="port-set"),
        pytest.param("GARAGE_ADMIN_PORT", "13903", garage_admin_port, 13903, id="admin-port-set"),
        pytest.param(
            "GARAGE_STARTUP_TIMEOUT", None, garage_startup_timeout, DEFAULT_GARAGE_STARTUP_TIMEOUT, id="timeout-default"
        ),
        pytest.param("GARAGE_STARTUP_TIMEOUT", "75", garage_startup_timeout, 75, id="timeout-custom"),
        pytest.param("GARAGE_STARTUP_TIMEOUT", "0", garage_startup_timeout, ValueError, id="timeout-zero"),
        pytest.param("GARAGE_MEM_LIMIT", " 512m ", garage_mem_limit, "512m", id="mem-set"),
        pytest.param("GARAGE_PLATFORM", " linux/arm64 ", garage_platform, "linux/arm64", id="platform-set"),
    ],
)
def test_garage_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_var: str,
    raw_value: str | None,
    fixture_fn: Any,
    expected: object,
) -> None:
    """Verify Garage tuning fixtures parse env overrides and forward config mounts to ``DockerService.run``."""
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
    assert unwrap_fixture(garage_tmpfs)() is None
    assert unwrap_fixture(garage_env)() is None

    monkeypatch.setattr(garage_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(garage_mod.GarageService, "ensure_bucket", lambda _self, _name: None)
    monkeypatch.setattr(garage_mod, "tcp_port_open", lambda _h, _p: True)
    monkeypatch.setattr(garage_mod, "http_get_ok", lambda url, **_kw: url == "http://127.0.0.1:23903/health")
    mock_docker = MagicMock()
    mock_docker.temp_dir = tmp_path
    mock_docker.resolve_port.return_value = 23903
    svc_container = ServiceContainer(host="127.0.0.1", port=23900, container=MagicMock())
    mock_docker.run.return_value.__enter__.return_value = svc_container

    service_gen: Any = unwrap_fixture(garage_service)(
        mock_docker,
        DEFAULT_GARAGE_ACCESS_KEY,
        DEFAULT_GARAGE_SECRET_KEY,
        DEFAULT_GARAGE_ADMIN_TOKEN,
        "us-east-1",
        "pytest-databases",
        "database",
        DEFAULT_GARAGE_IMAGE,
        23900,
        23903,
        75,
        {"/var/lib/garage/data": "size=64m"},
        "512m",
        MappingProxyType({"GARAGE_LOG": "info"}),
        "linux/arm64",
    )
    svc = next(service_gen)
    assert svc.port == 23900
    assert svc.admin_endpoint == "http://127.0.0.1:23903"
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["command"] == ["/garage", "server", "--single-node", "--default-bucket"]
    assert run_kwargs["container_port"] == 3900
    assert run_kwargs["extra_ports"] == {3903: 23903}
    assert run_kwargs["host_port"] == 23900
    assert run_kwargs["timeout"] == 75
    assert run_kwargs["tmpfs"] == {"/var/lib/garage/data": "size=64m"}
    assert run_kwargs["mem_limit"] == "512m"
    assert run_kwargs["platform"] == "linux/arm64"
    assert run_kwargs["volumes"] == {str(tmp_path / "garage_garage.toml"): {"bind": "/etc/garage.toml", "mode": "ro"}}
    assert (tmp_path / "garage_garage.toml").read_text(encoding="utf-8").find('s3_region = "us-east-1"') != -1
    assert run_kwargs["env"]["GARAGE_DEFAULT_BUCKET"] == "pytest-databases"
    assert run_kwargs["env"]["GARAGE_LOG"] == "info"
    assert run_kwargs["check"](svc_container) is True


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"timeout": 0}, "timeout must be a positive integer"),
        ({"timeout": -5}, "timeout must be a positive integer"),
        ({"timeout": True}, "timeout must be a positive integer"),
        ({"region": 'bad"region'}, "Invalid Garage region"),
    ],
)
def test_provide_garage_service_rejects_invalid_inputs(kwargs: dict[str, Any], message: str) -> None:
    """Verify ``provide_garage_service`` rejects invalid timeouts and region strings."""
    mock_docker = MagicMock()
    with (
        pytest.raises(ValueError, match=message),
        provide_garage_service(mock_docker, **kwargs),
    ):
        pass
    mock_docker.run.assert_not_called()


def test_garage_service_fixture(pytester: pytest.Pytester) -> None:
    """Verify live ``garage_service`` starts, answers ``/health``, and serves S3 bucket requests."""
    pytester.makepyfile("""
    from pytest_databases.docker.garage import GarageService
    from pytest_databases.helpers import build_bucket_request, http_request, send_http_request

    pytest_plugins = ["pytest_databases.docker.garage"]

    def _head_bucket(service: GarageService, bucket: str) -> int:
        req = build_bucket_request(
            "HEAD",
            service.endpoint_url,
            bucket,
            access_key=service.access_key,
            secret_key=service.secret_key,
            region=service.region,
        )
        status, _headers, _body = send_http_request(req)
        return status

    def test_garage_live(garage_service: GarageService, garage_default_bucket_name: str) -> None:
        status, _body = http_request(f"{garage_service.admin_endpoint}/health", method="GET")
        assert status == 200
        assert _head_bucket(garage_service, garage_default_bucket_name) == 200
        garage_service.ensure_bucket("extra-garage-bucket")
        assert _head_bucket(garage_service, "extra-garage-bucket") == 200
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_xdist_isolate_database(pytester: pytest.Pytester) -> None:
    """Verify database-isolated ``garage_service`` suffixes bucket names per xdist worker."""
    pytester.makepyfile("""
    from pytest_databases.docker.garage import GarageService
    from pytest_databases.helpers import build_bucket_request, get_xdist_worker_num, send_http_request

    pytest_plugins = ["pytest_databases.docker.garage"]

    def _head_bucket(service: GarageService, bucket: str) -> int:
        req = build_bucket_request(
            "HEAD",
            service.endpoint_url,
            bucket,
            access_key=service.access_key,
            secret_key=service.secret_key,
            region=service.region,
        )
        status, _headers, _body = send_http_request(req)
        return status

    def test_one(garage_service: GarageService, garage_default_bucket_name: str) -> None:
        assert garage_default_bucket_name == f"pytest-databases-{get_xdist_worker_num()}"
        assert _head_bucket(garage_service, garage_default_bucket_name) == 200

    def test_two(garage_service: GarageService, garage_default_bucket_name: str) -> None:
        assert garage_default_bucket_name == f"pytest-databases-{get_xdist_worker_num()}"
        assert _head_bucket(garage_service, garage_default_bucket_name) == 200
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)
