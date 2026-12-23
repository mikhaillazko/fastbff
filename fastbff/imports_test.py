"""Public import identities and framework boundaries."""

import json
import subprocess
import sys
import textwrap


def test_public_types_are_the_same_in_existing_modules():
    # Arrange
    import fastbff

    # Act
    from fastbff.query_executor import Query
    from fastbff.query_executor import QueryExecutor
    from fastbff.query_executor import QueryExecutorMock
    from fastbff.query_executor.query import EntityQuery
    from fastbff.query_executor.query_executor import SyncQueryExecutor
    from fastbff.query_executor.query_executor_mock import QueryExecutorMock as LegacyMock
    from fastbff.resolve import Resolve
    from fastbff.router import QueryRouter

    # Assert
    assert Query is fastbff.Query
    assert EntityQuery is fastbff.EntityQuery
    assert QueryExecutor is fastbff.QueryExecutor
    assert QueryExecutorMock is LegacyMock is fastbff.QueryExecutorMock
    assert SyncQueryExecutor is fastbff.SyncQueryExecutor
    assert Resolve is fastbff.Resolve
    assert QueryRouter is fastbff.QueryRouter


def test_sqlalchemy_converter_is_reexported_from_the_existing_module():
    # Arrange
    from fastbff.sqlalchemy import SqlalchemyConverter

    # Act
    from fastbff.sqlalchemy.converter import SqlalchemyConverter as LegacyConverter

    # Assert
    assert SqlalchemyConverter is LegacyConverter


def test_standalone_execution_does_not_load_framework_adapters():
    # Arrange
    # A fresh interpreter avoids relying on pytest module collection order.
    script = """
        import asyncio
        import json
        import sys
        from fastbff import FastBFF, Query, QueryExecutor

        class Ping(Query[int]):
            pass

        app = FastBFF()

        @app.queries(Ping)
        async def ping() -> int:
            return 42

        executor = QueryExecutor.create(app.query_annotations)

        result = asyncio.run(executor.fetch(Ping()))
        print(json.dumps([result, list(sys.modules)]))
    """
    command = [sys.executable, '-c', textwrap.dedent(script)]

    # Act
    completed = subprocess.run(command, check=True, capture_output=True, text=True)
    result, modules = json.loads(completed.stdout)

    # Assert
    assert result == 42
    assert 'fastapi' not in modules
    assert 'sqlalchemy' not in modules
    assert 'fastbff.integrations.fastapi' not in modules
    assert 'fastbff.integrations.sqlalchemy' not in modules
