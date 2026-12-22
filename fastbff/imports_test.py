"""Public import identities and framework boundaries."""

import subprocess
import sys
import textwrap

import fastbff


def test_public_types_are_the_same_in_existing_modules():
    from fastbff.query_executor import Query
    from fastbff.query_executor import QueryExecutor
    from fastbff.query_executor import QueryExecutorMock
    from fastbff.query_executor.query import EntityQuery
    from fastbff.query_executor.query_executor import SyncQueryExecutor
    from fastbff.query_executor.query_executor_mock import QueryExecutorMock as LegacyMock
    from fastbff.resolve import Resolve
    from fastbff.router import QueryRouter
    from fastbff.sqlalchemy import SqlalchemyConverter
    from fastbff.sqlalchemy.converter import SqlalchemyConverter as LegacyConverter

    assert Query is fastbff.Query
    assert EntityQuery is fastbff.EntityQuery
    assert QueryExecutor is fastbff.QueryExecutor
    assert QueryExecutorMock is LegacyMock is fastbff.QueryExecutorMock
    assert SyncQueryExecutor is fastbff.SyncQueryExecutor
    assert Resolve is fastbff.Resolve
    assert QueryRouter is fastbff.QueryRouter
    assert SqlalchemyConverter is LegacyConverter


def test_standalone_execution_does_not_load_framework_adapters():
    # A fresh interpreter avoids relying on pytest module collection order.
    script = """
        import asyncio
        import sys
        from fastbff import FastBFF, Query, QueryExecutor

        class Ping(Query[int]):
            pass

        app = FastBFF()

        @app.queries(Ping)
        async def ping() -> int:
            return 42

        executor = QueryExecutor.create(app.query_annotations)
        assert asyncio.run(executor.fetch(Ping())) == 42
        assert 'fastapi' not in sys.modules
        assert 'sqlalchemy' not in sys.modules
        assert 'fastbff.integrations.fastapi' not in sys.modules
        assert 'fastbff.integrations.sqlalchemy' not in sys.modules
    """
    subprocess.run([sys.executable, '-c', textwrap.dedent(script)], check=True)
