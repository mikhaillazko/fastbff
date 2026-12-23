"""Run the documented quickstart through FastAPI, including the sync facade."""

import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope='module')
def quickstart(tmp_path_factory):
    readme = Path(__file__).parents[1] / 'README.md'
    section = readme.read_text().split('## Quickstart\n', 1)[1]
    code = section.split('```python\n', 1)[1].split('\n```', 1)[0]
    projection = section.split('## Project one handler into different responses\n', 1)[1]
    routes = projection.split('```python\n', 1)[1].split('\n```', 1)[0]
    example = tmp_path_factory.mktemp('quickstart') / 'example.py'
    discovery = projection.split('### Discover one-hop relations\n', 1)[1]
    cards = discovery.split('```python\n', 1)[1].split('\n```', 1)[0]
    profiling = section.split('### Profile a request\n', 1)[1]
    check = profiling.split('```python\n', 1)[1].split('\n```', 1)[0]
    example.write_text('\n\n'.join((code, routes, cards, check)))
    return runpy.run_path(str(example))


@pytest.fixture(scope='module')
def quickstart_client(quickstart):
    with TestClient(quickstart['api']) as client:
        yield client


@pytest.mark.anyio
async def test_readme_card_profile(quickstart):
    # Arrange
    check_cards = quickstart['check_cards']

    # Act
    trace = await check_cards()

    # Assert
    assert trace.spans[-1].events[0].cache == 'hit'


@pytest.mark.parametrize('path', ['/teams', '/teams-sync', '/team-details'])
def test_readme_quickstart(quickstart_client, path):
    # Arrange
    expected = [{'id': i, 'owner': {'id': key, 'name': f'user-{key}'}} for i, key in enumerate((10, 20, 10), 1)]

    # Act
    response = quickstart_client.get(path)

    # Assert
    assert response.status_code == 200
    assert response.json() == expected


def test_readme_card_roles(quickstart_client):
    # Arrange
    path = '/cards'

    # Act
    response = quickstart_client.get(path)

    # Assert
    assert response.status_code == 200
    assert response.json() == [{'owner': {'id': 10, 'name': 'user-10'}, 'reviewer': {'id': 20, 'name': 'user-20'}}]


def test_readme_team_summaries(quickstart_client):
    # Arrange
    path = '/team-summaries'

    # Act
    response = quickstart_client.get(path)

    # Assert
    assert response.status_code == 200
    assert response.json() == [{'id': 1}, {'id': 2}, {'id': 3}]
