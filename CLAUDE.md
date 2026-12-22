# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Principles

1. **Simplicity in DX.** Every feature is judged by what the end developer has to write. Prefer to move work into the framework over asking the user to spell it out. Boilerplate that the framework can derive should not exist in user code.
2. **Typing everywhere, no `type: ignore`.** Public surface and user-facing examples must type-check cleanly without ignores or casts. If an idiom requires `# type: ignore`, that is a signal the design is wrong — change the API, not the comment.
3. **Annotation + reflection over duplicated declaration.** When a fact is already encoded in a type annotation (return type, field type, `Annotated[...]` metadata), recover it via `typing.get_type_hints` / `get_args` / `get_origin` instead of asking the user to declare it a second time. The annotation is the source of truth.

## Commands

This project uses [uv](https://docs.astral.sh/uv/) for env + deps, [ruff](https://docs.astral.sh/ruff/) for lint/format, and [ty](https://docs.astral.sh/ty/) for type checking.

```bash
uv sync                                  # install project + dev deps into .venv
uv run pytest                            # full suite (unit + integration)
uv run pytest fastbff/core/registry_test.py     # one test module
uv run pytest fastbff/core/registry_test.py::test_query_type_registered_in_app   # one test
uv run ruff check . --fix                # lint + autofix
uv run ruff format .                     # format
uv run ty check                          # package and consumer contracts
uv run pre-commit run --all-files        # local hooks
```

CI matrix runs Python 3.12, 3.13, 3.14. The local pin is in `.python-version`.

## Test layout

`pytest` is configured (`pyproject.toml`) to discover `*_test.py` files under both `fastbff/` and the project root:

- **Unit tests** are colocated with the module they exercise (`fastbff/core/registry.py` → `fastbff/core/registry_test.py`).
- **Integration tests** live in `integration_tests/` and assemble a real FastBFF app on top of FastAPI + SQLAlchemy + SQLite (`integration_tests/sample_app.py` is the shared fixture; tests drive it via `TestClient`).
- Sdist/wheel builds exclude `**/*_test.py` (see `[tool.hatch.build.targets.*]`).

`conftest.py` provides `app`, `query_router`, and `query_executor` fixtures.

## Architecture

See [README.md](README.md) for user-facing behavior and [TODO.md](TODO.md)
for design decisions, progress and compatibility results.

- `fastbff/app.py` owns the composition root. `FastBFF.executor_for`
  builds a route-specific provider. `mount` installs full-registry
  overrides on each FastAPI host.
- `fastbff/core` owns typed queries, immutable definitions, registration,
  reflection and compilation. Registration is append-only. A provider
  captures a snapshot of the selected declarations and argument slots.
- `fastbff/composition` builds a cycle-safe graph of Pydantic response
  fields. The renderer collects relation keys, loads and merges batches,
  then the executor validates the complete result before caching it.
  Siblings are sequential by default. Opt-in parallelism uses TaskGroup.
- `fastbff/execution` owns request caches, dispatch and invocation.
  Identical calls share work. Entity queries reserve missing IDs and
  cache absences. A waiter can cancel without cancelling the producer.
  Sync handlers use a separate AnyIO worker allowance without thread
  affinity. The sync facade bridges from an endpoint worker to asyncio.
- `fastbff/integrations` contains the FastAPI signature adapter and
  optional SQLAlchemy projections. FastAPI owns dependency resolution,
  scopes, reuse and cleanup. The SQLAlchemy converter returns raw rows.
- `fastbff/events.py` defines completion events. `fastbff/testing.py`
  provides strict and partial mocks. Public exports are in `fastbff`
  and `fastbff.sqlalchemy`. The older module paths re-export classes.

## Conventions

- `ruff` is configured with `force-single-line = true` for imports and single-quote `format.quote-style`. Don't reformat into parenthesised import groups.
- `ty` checks the package and `integration_tests/typing_contracts.py`.
- Python 3.12+ is required (PEP 695 generics are used throughout: `class Foo[T]:`, `def f[F: Callable](...)`).
- The package ships with `py.typed`; runtime dependencies are defined in `pyproject.toml`.
