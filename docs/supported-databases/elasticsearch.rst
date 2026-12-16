Elasticsearch
=============

Integration with `Elasticsearch <https://www.elastic.co/elasticsearch/>`_ using the official `Elasticsearch Docker Image <https://hub.docker.com/_/elasticsearch>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Startup checks poll ``/_cluster/health`` over HTTP using Python's standard library, so no Elasticsearch client is needed to start the container. The ``elasticsearch7`` and ``elasticsearch8`` extras are empty for compatibility. Install the client your application uses, such as ``elasticsearch``, directly.

Usage Example
-------------

.. code-block:: python

    import json
    import urllib.request
    from pytest_databases.docker.elastic_search import ElasticsearchService

    pytest_plugins = ["pytest_databases.docker.elastic_search"]

    def test_elasticsearch(elasticsearch_service: ElasticsearchService) -> None:
        url = f"{elasticsearch_service.scheme}://{elasticsearch_service.host}:{elasticsearch_service.port}/"
        with urllib.request.urlopen(url, timeout=5) as response:
            info = json.loads(response.read().decode("utf-8"))
        assert "version" in info

Available Fixtures
------------------

* ``elasticsearch_service_memory_limit``: Container memory limit (default: ``"1g"``).
* ``elasticsearch_service``: Default Elasticsearch service (aliases ``elasticsearch_8_service``).
* ``elasticsearch_7_image``, ``elasticsearch_7_service``: Elasticsearch 7 container service (default: ``"elasticsearch:7.17.28"``).
* ``elasticsearch_8_image``, ``elasticsearch_8_service``: Elasticsearch 8 container service (default: ``"elasticsearch:8.19.26"``).
* ``elasticsearch_9_image``, ``elasticsearch_9_service``: Elasticsearch 9 container service (default: ``"elasticsearch:9.5.7"``).
* ``xdist_elasticsearch_isolation_level``: Worker isolation mode: ``"server"`` (default, one container per worker) or ``"database"`` (shared container).

Service API
-----------

.. automodule:: pytest_databases.docker.elastic_search
   :members:
   :undoc-members:
   :show-inheritance:
