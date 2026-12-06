"""Sphinx documentation configuration for pytest-databases."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

DOCS_DIR = Path(__file__).resolve().parent
REPO_ROOT = DOCS_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pytest_databases.__metadata__ import __project__, __version__

if TYPE_CHECKING:
    from sphinx.application import Sphinx

current_year = datetime.now(tz=UTC).year

project = __project__
project_copyright = f"{current_year}, Litestar Organization"
author = "Litestar Organization"
release = __version__

extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.autosectionlabel",
    "sphinx.ext.githubpages",
    "sphinx.ext.intersphinx",
    "sphinx.ext.napoleon",
    "sphinx.ext.viewcode",
    "sphinx_copybutton",
    "sphinx_design",
    "sphinxcontrib.mermaid",
]

exclude_patterns = ["_build", "Thumbs.db", ".DS_Store"]

autosectionlabel_prefix_document = True
autosectionlabel_maxdepth = 2
viewcode_follow_imported_members = False

napoleon_google_docstring = True
napoleon_numpy_docstring = False
napoleon_include_special_with_doc = False
napoleon_use_admonition_for_examples = True
napoleon_use_admonition_for_notes = True
napoleon_use_admonition_for_references = False
napoleon_attr_annotations = True
napoleon_use_ivar = True
napoleon_use_param = True
napoleon_use_rtype = True
napoleon_preprocess_types = True

autoclass_content = "class"
autodoc_class_signature = "mixed"
autodoc_default_options = {
    "members": True,
    "show-inheritance": True,
    "special-members": False,
    "exclude-members": "__weakref__",
}
autodoc_member_order = "bysource"
autodoc_typehints = "description"
autodoc_typehints_format = "short"
autodoc_typehints_description_target = "documented_params"
autodoc_preserve_defaults = True
python_maximum_signature_line_length = 68
python_use_unqualified_type_names = True
python_display_short_literal_types = True
toc_object_entries = False

autodoc_type_aliases = {
    "Container": "docker.models.containers.Container",
    "DockerClient": "docker.DockerClient",
}

autodoc_mock_imports = [
    "adbc_driver_flightsql",
    "azure",
    "google",
    "oracledb",
    "psycopg",
    "pymongo",
    "redis",
]

copybutton_prompt_text = r">>> |\.\.\. |\$ "
copybutton_prompt_is_regexp = True
copybutton_line_continuation_character = "\\"

mermaid_version = "11.4.1"
mermaid_init_js = """
mermaid.initialize({
    startOnLoad: true,
    theme: "base",
    flowchart: { curve: "basis", padding: 14, nodeSpacing: 42, rankSpacing: 48 },
    themeVariables: {
        fontFamily: "system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif",
        fontSize: "14px",
        primaryColor: "#fef9ec",
        primaryTextColor: "#202235",
        primaryBorderColor: "#edb641",
        lineColor: "#64748b",
        secondaryColor: "#eff6ff",
        secondaryTextColor: "#202235",
        secondaryBorderColor: "#93c5fd",
        tertiaryColor: "#ecfdf5",
        tertiaryTextColor: "#202235",
        tertiaryBorderColor: "#86efac",
        clusterBkg: "#f8fafc",
        clusterBorder: "#cbd5e1",
        edgeLabelBackground: "#ffffff"
    }
});
"""

html_theme = "shibuya"
html_title = "Pytest Databases"
html_short_title = "pytest-databases"
pygments_style = "default"
html_static_path = ["_static"]
html_css_files = ["custom.css", "syntax-highlighting.css"]
html_favicon = "_static/favicon.svg"
html_show_sourcelink = True
html_copy_source = True

html_meta = {
    "description": "Clientless pytest database, broker, object-storage, and cloud-emulator fixtures for Docker, Podman, and Embedded PostgreSQL.",
    "keywords": "pytest, database, fixtures, docker, podman, postgres, mysql, oracle, mssql, redis, spanner, bigquery",
    "author": "Litestar Organization",
    "og:title": "Pytest Databases Documentation",
    "og:type": "website",
    "og:description": "Clientless pytest database, broker, object-storage, and cloud-emulator fixtures for Docker, Podman, and Embedded PostgreSQL.",
    "og:site_name": "Pytest Databases",
    "twitter:card": "summary_large_image",
}

html_context = {
    "source_type": "github",
    "source_user": "litestar-org",
    "source_repo": "pytest-databases",
    "current_version": "latest",
    "version": release,
}

html_theme_options = {
    "accent_color": "amber",
    "github_url": "https://github.com/litestar-org/pytest-databases",
    "discord_url": "https://discord.gg/litestar",
    "navigation_with_keys": True,
    "globaltoc_expand_depth": 1,
    "light_logo": "_static/logo.svg",
    "dark_logo": "_static/logo.svg",
    "nav_links": [
        {
            "title": "Learn",
            "url": "getting-started/index",
            "children": [
                {
                    "title": "Installation",
                    "url": "getting-started/installation",
                    "summary": "Install pytest-databases and optional embedded PostgreSQL binaries",
                },
                {
                    "title": "Enabling Plugins",
                    "url": "getting-started/enabling-plugins",
                    "summary": "Register provider plugins statically or dynamically per test directory",
                },
                {
                    "title": "Basic Usage",
                    "url": "getting-started/basic-usage",
                    "summary": "Inject typed *_service fixtures into tests and application pools",
                },
                {
                    "title": "Configuration",
                    "url": "getting-started/configuration",
                    "summary": "Docker/Podman runtimes, session ownership, xdist isolation, and helpers",
                },
            ],
        },
        {
            "title": "Providers",
            "url": "supported-databases/index",
        },
        {
            "title": "Reference",
            "url": "reference/index",
            "children": [
                {
                    "title": "Overview",
                    "url": "reference/index",
                    "summary": "Top-level exports and plugin registration API",
                },
                {
                    "title": "Container Service",
                    "url": "reference/service",
                    "summary": "ContainerService lifecycle, ownership leases, and teardown helpers",
                },
                {
                    "title": "Runtime Discovery",
                    "url": "reference/runtime",
                    "summary": "Docker and Podman endpoint resolution",
                },
                {
                    "title": "Types & Transfers",
                    "url": "reference/types",
                    "summary": "ServiceContainer, PostgresServiceProtocol, and tar transfer helpers",
                },
                {
                    "title": "Helpers",
                    "url": "reference/helpers",
                    "summary": "Proxy-free HTTP/S3, TCP probes, URL builders, and template helpers",
                },
            ],
        },
        {
            "title": "Project",
            "children": [
                {
                    "title": "Changelog",
                    "url": "changelog",
                    "summary": "Release history and upgrade notes",
                },
                {
                    "title": "Contributing",
                    "url": "contribution-guide",
                    "summary": "Development workflow and selective CI guide",
                },
                {
                    "title": "GitHub Issues",
                    "url": "https://github.com/litestar-org/pytest-databases/issues",
                    "summary": "Report bugs or request provider fixtures",
                },
                {
                    "title": "GitHub Discussions",
                    "url": "https://github.com/litestar-org/pytest-databases/discussions",
                    "summary": "Ask questions and share testing patterns",
                },
                {
                    "title": "Litestar Organization",
                    "url": "https://litestar.dev/about/organization",
                    "summary": "Learn about the Litestar ecosystem",
                },
                {
                    "title": "Sponsor",
                    "url": "https://github.com/sponsors/litestar-org",
                    "icon": "heart",
                },
            ],
        },
    ],
}

intersphinx_mapping = {
    "python": ("https://docs.python.org/3", None),
    "pytest": ("https://docs.pytest.org/en/latest", None),
}

linkcheck_ignore = [
    r"https://discord\.gg/.*",
    r"https://img\.shields\.io/.*",
    r"https://github\.com/sponsors/.*",
]


def setup(app: Sphinx) -> dict[str, bool]:
    """Initialize Sphinx theme extension."""
    app.setup_extension("shibuya")
    return {"parallel_read_safe": True, "parallel_write_safe": True}
