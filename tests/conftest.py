"""Shared pytest configuration and plugin registration for test suites.

All pytester tests in this project use ``runpytest_subprocess()`` instead of ``runpytest()``
because ``pytest-xdist`` requires subprocess execution, native C extensions in database
drivers can fault during in-process interpreter shutdown, and pytest 9+ plugin discovery
is isolated cleanly in subprocesses.
"""

from __future__ import annotations

import json
import platform
import textwrap
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

pytest_plugins = [
    "pytest_databases.docker",
    "pytester",
]

PLATFORM_PROCESSOR = platform.processor()
_XDIST_ENV_VARS = ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_TESTRUNUID", "PYTEST_XDIST_WORKER_COUNT")


def scrub_xdist_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove parent pytest-xdist environment variables before spawning nested subprocesses."""
    for name in _XDIST_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolate_nested_xdist_env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Scrub outer xdist variables and default nested pytester -n runs to --dist=load."""
    scrub_xdist_env(monkeypatch)
    if "pytester" not in request.fixturenames:
        return
    pytester_inst = request.getfixturevalue("pytester")
    original_run = pytester_inst.runpytest_subprocess

    def _wrapped_runpytest_subprocess(*args: Any, **kwargs: Any) -> Any:
        has_xdist = any(isinstance(arg, str) and arg.startswith("-n") for arg in args)
        has_dist = any(isinstance(arg, str) and (arg == "--dist" or arg.startswith("--dist=")) for arg in args)
        if has_xdist and not has_dist:
            args = (*args, "--dist=load")
        return original_run(*args, **kwargs)

    monkeypatch.setattr(pytester_inst, "runpytest_subprocess", _wrapped_runpytest_subprocess)


def assert_plugin_imports_without(
    pytester: pytest.Pytester,
    plugin_module: str,
    blocked_prefixes: Sequence[str],
    *,
    expected_attrs: Sequence[str] = (),
) -> None:
    """Assert ``plugin_module`` imports cleanly in a subprocess when ``blocked_prefixes`` raise ``ImportError``."""
    pytester.makepyfile(
        test_clientless=textwrap.dedent(
            f"""
            import builtins
            import importlib
            import sys

            BLOCKED = {tuple(blocked_prefixes)!r}
            ORIGINAL_IMPORT = builtins.__import__


            def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
                if any(name == prefix or name.startswith(f"{{prefix}}.") for prefix in BLOCKED):
                    raise ImportError(f"Blocked optional driver import: {{name}}")
                return ORIGINAL_IMPORT(name, globals, locals, fromlist, level)


            def test_import_without_driver():
                for key in list(sys.modules):
                    if key == {plugin_module!r} or any(
                        key == prefix or key.startswith(f"{{prefix}}.") for prefix in BLOCKED
                    ):
                        sys.modules.pop(key, None)
                builtins.__import__ = guarded_import
                try:
                    module = importlib.import_module({plugin_module!r})
                finally:
                    builtins.__import__ = ORIGINAL_IMPORT
                for attr in {tuple(expected_attrs)!r}:
                    assert hasattr(module, attr), f"Missing attribute {{attr!r}} on {plugin_module}"
            """
        )
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        result = pytester.runpytest_subprocess("-p", "pytest_databases._service", "test_clientless.py")
    result.assert_outcomes(passed=1)


def unwrap_fixture(fixture_def: Any) -> Callable[..., Any]:
    """Return the underlying callable wrapped by a pytest fixture definition."""
    return fixture_def.__wrapped__


def run_recording_deprecations(pytester: pytest.Pytester, source: str) -> list[str]:
    """Run ``source`` as a single passing pytester test module and return the DeprecationWarning messages recorded.

    A generated ``conftest.py`` records every ``DeprecationWarning`` pytest reports during the session, so callers can
    assert how many warnings fixture setup emitted and what they say.
    """
    pytester.makeconftest(
        textwrap.dedent("""
        import json

        recorded = []

        def pytest_warning_recorded(warning_message, when, nodeid, location):
            if issubclass(warning_message.category, DeprecationWarning):
                recorded.append(str(warning_message.message))

        def pytest_sessionfinish(session):
            with open("deprecations.json", "w") as handle:
                json.dump(recorded, handle)
        """)
    )
    pytester.makepyfile(textwrap.dedent(source))
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        result = pytester.runpytest_subprocess("-p", "pytest_databases._service", "-W", "always::DeprecationWarning")
    result.assert_outcomes(passed=1)
    return json.loads((pytester.path / "deprecations.json").read_text())


def assert_legacy_platform_handling(
    pytester: pytest.Pytester,
    plugin: str,
    fixture_name: str,
    default: str | None,
    mode: str,
) -> None:
    """Check how ``<backend>_platform`` and the deprecated bare ``platform`` fixture behave for ``plugin``.

    ``mode`` is ``"default"`` (no override, no warning), ``"override"`` (a test-module ``platform`` override is
    honored with one warning), or ``"legacy"`` (requesting bare ``platform`` warns once and returns
    ``linux/x86_64``).
    """
    requested = "platform" if mode == "legacy" else fixture_name
    expected = {"default": default, "override": "linux/arm64", "legacy": "linux/x86_64"}[mode]
    override = (
        '@pytest.fixture(scope="session")\ndef platform():\n    return "linux/arm64"\n' if mode == "override" else ""
    )
    recorded = run_recording_deprecations(
        pytester,
        f"import pytest\n\npytest_plugins = [{plugin!r}]\n\n{override}\n"
        f"def test_platform({requested}):\n    assert {requested} == {expected!r}\n",
    )
    if mode == "default":
        assert recorded == []
        return
    assert len(recorded) == 1, recorded
    assert "v1.0.0" in recorded[0]
    if mode == "override":
        assert f"Override '{fixture_name}'" in recorded[0]
    else:
        assert fixture_name in recorded[0]
