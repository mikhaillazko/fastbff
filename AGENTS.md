# FastBFF

FastBFF builds typed Pydantic responses from batched queries in FastAPI.
See the [README](README.md) for user-facing behavior and the
[work log](TODO.md) for design decisions and compatibility results.

## Design principles

- Keep application code small. Let the framework derive boilerplate.
- Type-check public APIs and examples without casts or `# type: ignore`.
  Fix the API when callers cannot express a valid use cleanly.
- Derive types and metadata from annotations. Use `get_type_hints`,
  `get_origin` and `get_args` to avoid asking users to declare a fact twice.

## Architecture

- `fastbff/app.py` is the composition root. `executor_for` selects a route's
  queries. `mount` installs the full registry on each FastAPI host.
- `fastbff/core/` reflects on typed queries and compiles immutable definitions.
  Registration is append-only. Providers retain the snapshot they compiled.
- `fastbff/composition/` plans response fields, handles cycles and batches
  relation lookups. Siblings run sequentially by default. Opt-in parallelism
  uses `asyncio.TaskGroup`.
- `fastbff/execution/` validates results before caching them per request.
  Identical calls share work. Entity queries reserve missing IDs and cache
  absences. Cancelling one waiter must preserve the shared producer.
  Sync handlers use a separate AnyIO worker limit without thread affinity.
  The sync facade bridges an endpoint worker back to the asyncio loop.
- `fastbff/integrations/` adapts FastAPI signatures and optional SQLAlchemy
  projections. Keep dependency resolution, scopes and cleanup in FastAPI.
  SQLAlchemy returns raw rows.
- `fastbff/events.py` defines completion events. `fastbff/testing.py` provides
  strict and partial mocks. Public exports live in `fastbff` and
  `fastbff.sqlalchemy`. Preserve compatibility re-exports and `py.typed`.

## Development

Use Python 3.12+ and uv. The local pin is in `.python-version`.
Use PEP 695 generics, single quotes and one import per line.

```bash
uv sync --locked
uv run pytest fastbff/core/registry_test.py  # example focused run
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pre-commit run --all-files
```

Add a regression test for behavior changes. Put unit tests beside their
module as `*_test.py` and end-to-end cases in `integration_tests/`.
`conftest.py` provides `app`, `query_router` and `query_executor`.
Check public types in `integration_tests/typing_contracts.py` and README
examples in `integration_tests/readme_test.py`. See [CONTRIBUTING.md](CONTRIBUTING.md)
for the CI matrix, coverage and changelog conventions.

## Test style

Use **Arrange, Act, Assert (AAA)** in every test, including async tests,
parametrized tests and static type checks. Start each phase with its own
standalone comment, in order, and leave a blank line between phases.

1. `# Arrange` prepares inputs, dependencies and initial state. Use fixtures for
   shared setup and keep case-specific values visible in the test.
2. `# Act` exercises one behavior and captures the result. A sequence of calls can
   form one action when the sequence itself matters, as in a cache test.
3. `# Assert` checks the result and related side effects together. Keep the action
   out of assertions. For expected failures, wrap only the failing operation in
   `pytest.raises` under `# Act`, then check the error details or resulting
   state under `# Assert`.

Split independent behaviors into separate tests. Parametrize the same
behavior over different inputs. For async tests, use `@pytest.mark.anyio`
and await the action directly. `conftest.py` selects the asyncio backend.

## GitHub workflows

Read the relevant skill when working on [pull requests](.claude/skills/fastbff-pr/SKILL.md)
or [releases](.claude/skills/fastbff-release/SKILL.md). The examples use
`gh` for `mikhaillazko/fastbff`. If this clone has a repository-specific
`git gh` alias, use it in place of `gh`. Verify the API account with
`gh api user --jq .login` and check the Git push destination separately.
If credentials appear missing in a sandbox, check access to the system
credential store before requesting another login.

Only publish a release when explicitly requested. Release creation can
publish to PyPI.
