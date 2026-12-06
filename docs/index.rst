:layout: landing
:description: Clientless database, broker, object-storage, and cloud-emulator fixtures for pytest.

.. title:: Pytest Databases

.. container::
    :name: home-head

    .. raw:: html

        <div class="pd-hero">
           <img src="_static/banner-inline-light.svg" alt="Pytest Databases" class="pd-hero-banner pd-hero-banner--light" width="760" height="184" />
           <img src="_static/banner-inline-dark.svg" alt="Pytest Databases" class="pd-hero-banner pd-hero-banner--dark" width="760" height="184" />
        </div>

    .. container:: badges
       :name: badges

        .. image:: https://img.shields.io/pypi/v/pytest-databases?labelColor=202235&color=edb641&logo=python&logoColor=edb641
           :alt: PyPI Version
           :target: https://pypi.org/project/pytest-databases/

        .. image:: https://img.shields.io/pypi/pyversions/pytest-databases?labelColor=202235&color=edb641&logo=python&logoColor=edb641
           :alt: Supported Python Versions
           :target: https://pypi.org/project/pytest-databases/

        .. image:: https://github.com/litestar-org/pytest-databases/actions/workflows/ci.yaml/badge.svg
           :alt: CI Status
           :target: https://github.com/litestar-org/pytest-databases/actions/workflows/ci.yaml

        .. image:: https://img.shields.io/badge/license-MIT-202235.svg?labelColor=202235&color=edb641
           :alt: MIT License
           :target: https://github.com/litestar-org/pytest-databases/blob/main/LICENSE

.. rst-class:: lead

   Clientless database, broker, storage, and cloud emulator fixtures for pytest.

Manage ephemeral Docker, Podman, and Embedded PostgreSQL services with deterministic session ownership, ``pytest-xdist`` isolation, and zero required database drivers in the base package.

.. container:: buttons wrap

   .. raw:: html

      <a href="getting-started/index.html" class="pd-btn pd-btn--primary btn-no-wrap">Get Started</a>
      <a href="supported-databases/index.html" class="pd-btn pd-btn--secondary btn-no-wrap">Supported Providers</a>
      <a href="getting-started/configuration.html" class="pd-btn pd-btn--secondary btn-no-wrap">Configuration</a>
      <a href="reference/index.html" class="pd-btn pd-btn--secondary btn-no-wrap">API Reference</a>

.. grid:: 1 1 2 2
    :padding: 0
    :gutter: 3

    .. grid-item-card:: :octicon:`zap` Clientless & Zero-Sidecar
      :link: getting-started/installation
      :link-type: doc

      Service fixtures verify readiness with Python's standard library or in-container CLIs. Bring only the driver your application already uses.

    .. grid-item-card:: :octicon:`database` 30+ Services & Emulators
      :link: supported-databases/index
      :link-type: doc

      PostgreSQL, MySQL, MariaDB, Oracle, SQL Server, Db2, Spanner, BigQuery, Snowflake, MongoDB, Redis, Elasticsearch, MinIO, RustFS, Floci, and more.

    .. grid-item-card:: :octicon:`container` Docker, Podman & Embedded PostgreSQL
      :link: getting-started/configuration
      :link-type: doc

      Auto-discovers Docker and rootless or rootful Podman with per-checkout container leases, or runs local PostgreSQL binaries without a container runtime.

    .. grid-item-card:: :octicon:`git-branch` Parallel xdist & Template Cloning
      :link: supported-databases/postgres
      :link-type: doc

      Built-in database, server, and PostgreSQL file-level template isolation keeps parallel ``pytest-xdist`` workers fast and conflict-free.

.. toctree::
   :caption: Getting Started
   :hidden:

   getting-started/index

.. toctree::
   :caption: Supported Providers
   :hidden:

   supported-databases/index

.. toctree::
   :caption: API Reference
   :hidden:

   reference/index

.. toctree::
   :titlesonly:
   :caption: Project
   :hidden:

   changelog
   contribution-guide
   GitHub Issues <https://github.com/litestar-org/pytest-databases/issues>
   Code of Conduct <https://github.com/litestar-org/.github?tab=coc-ov-file#readme>
