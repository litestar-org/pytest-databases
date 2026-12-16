Contribution guide
==================

Setting up the environment
--------------------------

1. ``make install``

Code contributions
------------------

Workflow
++++++++

1. `Fork <https://github.com/litestar-org/pytest-databases/fork>`_ the `Pytest Databases repository <https://github.com/litestar-org/pytest-databases>`_
2. Clone your fork locally with git
3. `Set up the environment <#setting-up-the-environment>`_
4. Make your changes
5. (Optional) Run ``make lint`` to run linters, type checks, and security checks.
6. Commit your changes to git
7. Push the changes to your fork
8. Open a `pull request <https://docs.github.com/en/pull-requests>`_ with a descriptive title.
   Include the issue number when closing an open issue. For example, a fix for issue ``#100`` could be titled
   ``fix(#100): Make needles easier to find by applying fire to haystack``.

.. tip:: Pull requests and commits follow the
    `Conventional Commit format <https://www.conventionalcommits.org>`_.

Selective continuous integration
++++++++++++++++++++++++++++++++

Pull requests use changed files to choose the smallest safe test scope:

- A provider implementation or test change runs that provider on Python 3.12. Clientless import checks still run across
  Python 3.11 through 3.15 (Python 3.15 is non-blocking). A canary check (``Quality`` plus the Python 3.12
  ``pytest>=9`` ``compatibility-canary`` job) passes before the remaining matrix and ``provider`` jobs start.
- ``embedded_postgres`` runs in its own CI lane (``image_required: false``) with no Docker image pulls.
  ``scripts/ci/run_tests.py`` runs multi-worker providers with outer ``pytest-xdist`` ``-n`` workers.
- Adding or editing one provider entry in the CI manifest selects only that provider. Shared manifest edits and provider
  removals still select every provider.
- Section-aware ``pyproject.toml`` and ``uv.lock`` diffs keep version bumps and linter or doc tool edits scoped to
  metadata or docs checks. Runtime, build, and test dependency changes still run the broader scope.
- Shared runtime code or runtime dependency changes run the affected scope on Python 3.12. Workflow and CI selector
  script changes run the ``runtime`` provider plus quality, compatibility, and docs checks.
- Documentation-only changes build the docs without starting containers or pulling images.
- Unrecognized paths fail closed and run every provider on Python 3.12.

The ``Select provider tests`` job summary lists changed paths, selection reasons, tests, images, and estimated job and
image-pull counts. Check it first when a provider job does or does not run.

Add the ``ci:full`` label to a pull request to run every provider on Python 3.11 through 3.15. Adding or removing the
label starts a new selection run. To run the full matrix on demand, trigger ``.github/workflows/ci-full.yml`` with
``workflow_dispatch`` and optional ``provider`` and ``python-version`` inputs.

``CI required`` is the stable required-check name. It verifies the selector, the canary, and every requested job, while
allowing out-of-scope jobs to stay skipped.

Guidelines for writing code
---------------------------

- All code should be fully `typed <https://peps.python.org/pep-0484/>`_. This is enforced via
  `mypy <https://mypy.readthedocs.io/en/stable/>`_ and `pyright <https://github.com/microsoft/pyright>`_.
- Shipped package behavior should be tested. Package tests are enforced via `pytest <https://docs.pytest.org/en/stable/>`_.
- All code should be properly formatted and linted via `Ruff <https://docs.astral.sh/ruff/>`_.

Writing and running tests
+++++++++++++++++++++++++

Run fast offline unit tests without a container runtime:

.. code-block:: bash

   uv run pytest tests/test_runtime.py tests/test_docker_service.py tests/test_service_ownership.py tests/test_ci_provider_groups.py -o addopts="" -q
   uv run python -m scripts.ci.run_tests --compatibility

Run a single provider suite against a live Docker or Podman daemon:

.. code-block:: bash

   uv run python -m scripts.ci.run_tests --provider postgres

Project documentation
---------------------

The documentation lives in ``docs/`` and uses `ReST <https://docutils.sourceforge.io/rst.html>`_ and
`Sphinx <https://www.sphinx-doc.org/en/master/>`_. If you are new to either tool, read the
`ReStructuredText primer <https://www.sphinx-doc.org/en/master/usage/restructuredtext/basics.html>`_ and the
`Sphinx quickstart <https://www.sphinx-doc.org/en/master/lib/usage/quickstart.html>`_.

Running the docs locally
++++++++++++++++++++++++

Serve the docs with ``make docs-serve``, or build them with ``make docs``.

Creating a new release
----------------------

1. Run ``make release bump=<major|minor|patch>`` for a stable release, or
   ``make pre-release version=<X.Y.Z-alpha.N|beta.N|rc.N>`` for a pre-release. These targets run ``bump-my-version`` to
   update both version fields in ``pyproject.toml``, refresh ``uv.lock``, and build the package. ``make release`` also
   builds the docs.

   .. note:: Versions follow `semantic versioning <https://semver.org/>`_ and
       `PEP 440 <https://www.python.org/dev/peps/pep-0440/>`_.

2. `Draft a new release <https://github.com/litestar-org/pytest-databases/releases/new>`_ on GitHub.

   * Use ``vMAJOR.MINOR.PATCH`` (for example ``v1.2.3``) as both the tag and release title.
   * Fill in the release description, or start from "Generate release notes".

3. Commit your changes and push to ``main``.
4. Publish the release.
5. Open `Actions <https://github.com/litestar-org/pytest-databases/actions>`_ and approve the release workflow.
6. Confirm that the workflow succeeds.
