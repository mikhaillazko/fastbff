"""A sync FastAPI endpoint dispatches an async handler through the worker bridge."""

from typing import Annotated

from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from fastbff import Query
from fastbff import SyncQueryExecutor


class _UserDTO(BaseModel):
    id: int
    name: str


class _FetchUser(Query[_UserDTO]):
    user_id: int


def test_sync_endpoint_bridges_async_handler(app) -> None:
    # Arrange
    fastapi_app = FastAPI()

    @app.queries
    async def fetch_user(query: _FetchUser) -> _UserDTO:
        return _UserDTO(id=query.user_id, name=f'u{query.user_id}')

    @fastapi_app.get('/user/{user_id}')
    def get_user(
        user_id: int,
        sync_query_executor: Annotated[SyncQueryExecutor, Depends(SyncQueryExecutor)],
    ) -> _UserDTO:
        return sync_query_executor.fetch(_FetchUser(user_id=user_id))

    app.mount(fastapi_app)

    # Act
    with TestClient(fastapi_app) as client:
        response = client.get('/user/7')

    # Assert
    assert response.status_code == 200
    assert response.json() == {'id': 7, 'name': 'u7'}
