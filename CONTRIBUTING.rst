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
8. Open a `pull request <https://docs.github.com/en/pull-requests>`_. Give the pull request a descriptive title
   indicating what it changes. If it has a corresponding open issue, the issue number should be included in the title as
   well. For example a pull request that fixes issue ``bug: Increased stack size making it impossible to find needle #100``
   could be titled ``fix(#100): Make needles easier to find by applying fire to haystack``

.. tip:: Pull requests and commits all need to follow the
    `Conventional Commit format <https://www.conventionalcommits.org>`_

Selective continuous integration
++++++++++++++++++++++++++++++++

Pull requests use the changed files to choose the smallest safe test scope:

- A provider implementation or provider test change runs that provider on Python 3.12. Clientless import compatibility
  checks still run across Python 3.11 through 3.15 (with Python 3.15 marked non-blocking). A fast canary check
  (``Quality`` plus the Python 3.12 ``pytest>=9`` ``compatibility-canary`` job) passes before the remaining
  compatibility matrix cells and ``provider`` jobs run.
- ``embedded_postgres`` runs as a standalone provider lane (``image_required: false``, zero Docker image pulls), and
  ``scripts/ci/run_tests.py`` uses per-provider outer ``pytest-xdist`` ``-n`` worker parallelism for multi-worker
  providers.
- Adding or changing one provider entry in the CI manifest selects only that provider. Shared manifest settings and
  provider removal still fail closed by selecting every provider.
- Section-aware ``pyproject.toml`` and ``uv.lock`` diffing keeps version bumps and linter or documentation tool edits
  scoped to metadata or documentation checks, while runtime, build, or test dependency changes still escalate safely.
- Shared runtime, runtime dependency, or CI selector script changes run the affected scope on Python 3.12; workflow and
  CI selector script changes run the ``runtime`` provider along with quality, compatibility, and documentation checks.
- Documentation-only changes build the documentation and do not start containers or pull container images.
- An unrecognized path fails closed by running every provider on Python 3.12.

The ``Select provider tests`` job summary records the changed paths, selection reason, tests, images, and estimated job
and image-pull counts. This is the first place to look when a provider job did or did not run.

Add the ``ci:full`` label to a pull request to run every provider on Python 3.11 through 3.15. Adding or removing
``ci:full`` starts a new selection run. To run the full matrix on demand, trigger ``.github/workflows/ci-full.yml`` via
``workflow_dispatch`` with optional ``provider`` and ``python-version`` inputs.

``CI required`` is the stable required-check name. It verifies the selector, canary, and every job the selector
requested while allowing jobs that were intentionally out of scope to remain skipped.

Guidelines for writing code
----------------------------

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

The documentation is located in the ``/docs`` directory and is `ReST <https://docutils.sourceforge.io/rst.html>`_ and
`Sphinx <https://www.sphinx-doc.org/en/master/>`_. If you're unfamiliar with any of those,
`ReStructuredText primer <https://www.sphinx-doc.org/en/master/usage/restructuredtext/basics.html>`_ and
`Sphinx quickstart <https://www.sphinx-doc.org/en/master/lib/usage/quickstart.html>`_ are recommended reads.

Running the docs locally
++++++++++++++++++++++++

You can serve the documentation with ``make docs-serve``, or build them with ``make docs``.

Creating a new release
----------------------

1. Increment the version in `pyproject.toml <https://github.com/litestar-org/pytest-databases/blob/main/pyproject.toml>`_.
    .. note:: The version should follow `semantic versioning <https://semver.org/>`_ and `PEP 440 <https://www.python.org/dev/peps/pep-0440/>`_.
2. `Draft a new release <https://github.com/litestar-org/pytest-databases/releases/new>`_ on GitHub

   * Use ``vMAJOR.MINOR.PATCH`` (e.g. ``v1.2.3``) as both the tag and release title
   * Fill in the release description. You can use the "Generate release notes" function to get a draft for this
3. Commit your changes and push to ``main``
4. Publish the release
5. Go to `Actions <https://github.com/litestar-org/pytest-databases/actions>`_ and approve the release workflow
6. Check that the workflow runs successfully
