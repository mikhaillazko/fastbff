"""Run the documented quickstart through FastAPI, including the sync facade."""

import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fastbff import profile


@pytest.fixture(scope='module')
def quickstart(tmp_path_factory):
    readme = Path(__file__).parents[1] / 'README.md'
    section = readme.read_text().split('## Quickstart\n', 1)[1]
    code = section.split('```python\n', 1)[1].split('\n```', 1)[0]
    fields = section.split('### Calculate fields from other values\n', 1)[1]
    roster = fields.split('```python\n', 1)[1].split('\n```', 1)[0]
    nested = fields.split('### Run a nested board through FastAPI\n', 1)[1]
    board = nested.split('```python\n', 1)[1].split('\n```', 1)[0]
    projection = section.split('## Project one handler into different responses\n', 1)[1]
    routes = projection.split('```python\n', 1)[1].split('\n```', 1)[0]
    example = tmp_path_factory.mktemp('quickstart') / 'example.py'
    discovery = projection.split('### Discover one-hop relations\n', 1)[1]
    cards = discovery.split('```python\n', 1)[1].split('\n```', 1)[0]
    profiling = section.split('### Profile a request\n', 1)[1]
    check = profiling.split('```python\n', 1)[1].split('\n```', 1)[0]
    example.write_text('\n\n'.join((code, roster, board, routes, cards, check)))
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


def test_readme_rosters_use_only_the_grouped_loader(quickstart, quickstart_client):
    # Arrange
    plan = quickstart['rosters'].explain()
    loader = quickstart['MembersByTeam']

    # Act
    with profile() as trace:
        response = quickstart_client.get('/rosters')

    # Assert
    assert response.status_code == 200
    assert response.json() == [
        {'id': 1, 'owner_is_member': True, 'members': [{'id': 10, 'name': 'Ana'}]},
        {'id': 2, 'owner_is_member': False, 'members': [{'id': 30, 'name': 'Lee'}]},
        {'id': 3, 'owner_is_member': False, 'members': []},
    ]
    assert trace.calls_for(loader) == 1
    assert quickstart['FetchUsers'] not in {query.query_type for query in plan.queries}


def test_readme_board_batches_owners_and_collects_only_open_labels(quickstart, quickstart_client):
    # Arrange
    owners = quickstart['FetchUsers']
    ticket = quickstart['Ticket']

    # Act
    with profile() as trace:
        response = quickstart_client.get('/board')
    board = response.json()
    batches = trace.queries_for(ticket, 'owner')

    # Assert
    assert response.status_code == 200
    assert board['open_labels'] == ['Support / user-10', 'Support / user-20']
    assert [item['owner']['id'] for item in board['open']] == [10, 20]
    assert [item['owner']['id'] for item in board['closed']] == [20, 30]
    assert all('board' not in item and 'owner_id' not in item for item in board['open'] + board['closed'])
    assert len(batches) == 1
    assert batches[0].requested == 3
    assert trace.calls_for(owners) == 1
