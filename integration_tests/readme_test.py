"""Run the documented quickstart through FastAPI, including the sync facade."""

import runpy
from pathlib import Path

from fastapi.testclient import TestClient


def test_readme_quickstart(tmp_path):
    readme = Path(__file__).parents[1] / 'README.md'
    section = readme.read_text().split('## Quickstart\n', 1)[1]
    code = section.split('```python\n', 1)[1].split('\n```', 1)[0]
    example = tmp_path / 'example.py'
    example.write_text(code)
    api = runpy.run_path(str(example))['api']

    with TestClient(api) as client:
        for path in ('/teams', '/teams-sync'):
            response = client.get(path)
            assert response.status_code == 200
            assert response.json() == [
                {'id': index, 'owner': {'id': key, 'name': f'user-{key}'}} for index, key in enumerate((10, 20, 10), 1)
            ]
