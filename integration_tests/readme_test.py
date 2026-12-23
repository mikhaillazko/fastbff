"""Run the documented quickstart through FastAPI, including the sync facade."""

import asyncio
import runpy
from pathlib import Path

from fastapi.testclient import TestClient


def test_readme_quickstart(tmp_path):
    readme = Path(__file__).parents[1] / 'README.md'
    section = readme.read_text().split('## Quickstart\n', 1)[1]
    code = section.split('```python\n', 1)[1].split('\n```', 1)[0]
    projection = section.split('## Project one handler into different responses\n', 1)[1]
    routes = projection.split('```python\n', 1)[1].split('\n```', 1)[0]
    example = tmp_path / 'example.py'
    discovery = projection.split('### Discover one-hop relations\n', 1)[1]
    cards = discovery.split('```python\n', 1)[1].split('\n```', 1)[0]
    profiling = section.split('### Profile a request\n', 1)[1]
    check = profiling.split('```python\n', 1)[1].split('\n```', 1)[0]
    example.write_text('\n\n'.join((code, routes, cards, check)))
    module = runpy.run_path(str(example))
    asyncio.run(module['check_cards']())
    api = module['api']

    with TestClient(api) as client:
        assert client.get('/cards').json() == [
            {'owner': {'id': 10, 'name': 'user-10'}, 'reviewer': {'id': 20, 'name': 'user-20'}}
        ]
        assert client.get('/team-summaries').json() == [{'id': 1}, {'id': 2}, {'id': 3}]
        for path in ('/teams', '/teams-sync', '/team-details'):
            response = client.get(path)
            assert response.status_code == 200
            assert response.json() == [
                {'id': index, 'owner': {'id': key, 'name': f'user-{key}'}} for index, key in enumerate((10, 20, 10), 1)
            ]
