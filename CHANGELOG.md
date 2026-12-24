# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

## [0.5.0] - 2026-12-24

### Added

- `Ancestor('name')` supplies a child field from the nearest enclosing
  model declaring `name`. Inherited values are available to lookups and
  calculations, and appear in `explain()`.
- `Collect('sprints.tickets.label')` gathers completed descendant values
  for each parent without extra queries. Paths are checked at setup,
  appear in `explain()` and can feed `Derive`.
- FastBFF checks that semantic IDs agree when `Ancestor` and `Collect`
  pass values between models.

### Changed

- Load relations breadth-first within each response. Compatible ID-only
  queries now share a batch across nested branches at the same depth.
  Parent relations run before child relations regardless of declaration
  order. Calculations run from the leaves up.

### Fixed

- Multiple branches can read the same iterator within one traversal
  without the first branch exhausting it for the others.

## [0.4.0] - 2026-12-24

### Added

- `Resolve(..., source='id')` lets several fields read the same raw column
  while keeping the original ID available on the response. Columns used
  only for lookups stay private.
- A list-valued entity query or typed resolver can load a whole group from
  one key. A missing group or null key produces `[]`. Nested relations batch
  across groups and preserve group boundaries.
- `Derive(fn)` calculates a field from named siblings and private raw inputs
  after relation loading. FastBFF orders calculations by dependency and
  rejects cycles when building the provider.
- `explain()` shows source columns, whether a relation reads one key or many,
  and the order and inputs of field calculations.

## [0.3.0] - 2026-12-24

This release introduces **breaking changes** to the executor and relation
APIs. See the [migration guide](docs/migration/0.2-to-0.3.md).

### Added

- **Async-native `QueryExecutor`.** Async endpoints use
  `await query_executor.fetch(query)`. Async handlers run directly on the
  event loop and sync handlers run in AnyIO workers.
- **`SyncQueryExecutor`** bridges sync endpoints to the event loop. Inject
  `Annotated[SyncQueryExecutor, Depends(SyncQueryExecutor)]` and call
  `sync_query_executor.fetch(query)`.
- **`Resolve`** replaces validator-driven transformers. Use
  `Annotated[T, Resolve(SomeEntityQuery)]` or `Resolve(resolver=fn)` to
  declare a relation. The executor batches and merges rows before model
  validation. FastBFF discovers resolver dependencies from response models.
- **`EntityQuery[K, V]`** opts into entity-level caching. A plain
  `Query[dict[K, V]]` gets call-level caching only. Concurrent identical
  calls share in-flight work.
- `FastBFF.explain()` exposes immutable query plans with JSON export and
  reverse dependency lookup.
- Provider compilation detects conflicting `NewType` IDs on typed raw
  columns and their entity queries.
- `FastBFF.project` creates typed response views over a raw row handler.
  Each view has scoped sync and async providers, plan inspection and
  independent mock stubs validated against the view.
- `project(..., via=(Loader,))` discovers one-hop relations from semantic
  IDs and marks inferred fields in the execution plan.
- `executor_for` and `sync_executor_for` expose a route's query graph to
  FastAPI and OpenAPI. Add any dynamically fetched queries as explicit
  roots. Existing `mount` and class-based injection still load the full graph.
- `Query.cache_key()` supports custom identities. `QueryCycleError`
  diagnoses cyclic waits, and `ResolveError` identifies invalid relations.
- `QueryExecutorMock(strict=True)` blocks unstubbed calls. Resetting or
  changing stubs clears cached results.
- Optional `on_event` observers receive `QueryEvent` and `ResolveEvent`.
- `profile()` links fields to actual fetches and counts query handler
  calls, including shared batches, cache hits and split requests.
- SQLAlchemy `row_type=` validates projected rows and infers their type.
- Handlers can request `SourceSelection` for the active view. The optional
  SQLAlchemy `select_page` helper selects the required columns and applies
  local filters, ordering and pagination before relation loading.

### Changed

- `QueryCache` uses a single async implementation on the event loop.
- Sibling fields using the same ID-only entity query share a lookup.
  Collections with declared length bounds keep per-field validation.
  Set `batch_fields = False` on the loader to preserve separate calls.
- `EntityQuery.max_batch_size` can bound backend requests for missing IDs.
- **Sibling relations run sequentially by default.** Choose
  `FastBFF(parallel=True)` only when all dependencies used concurrently
  support it. Sync workers have separate capacity and no thread affinity.
- All query results undergo Pydantic output validation before caching.
  Annotate raw DTO rows with a mapping or `TypedDict`. Invalid scalar,
  entity and collection results can now raise `ValidationError`.
- An entity handler must take its query and declare a compatible ID
  collection. Resolve targets must be constructible from their IDs.
  Iterable entity inputs are materialized during validation.
- The minimum Pydantic version is 2.0.2. FastAPI 0.100 remains supported.
  The development lock uses FastAPI 0.168.4.

### Fixed

- Reject conflicting input aliases at compilation when a relation would
  replace another field's value before validation.
- Preserve FastAPI dependency markers, security scopes and concurrency
  limits. Propagate `bind` to mounted hosts and preserve explicit overrides.
- Keep each provider's registrations and dependency graph together.
  Remount each host to pick up newly registered handlers.
- Handle recursive DTOs, generic output models, aliases, duplicate IDs
  and missing rows without attaching execution state to application models.
- Separate typed cache identities, isolate waiter cancellation and
  reserve overlapping ID batches without holding locks around handlers.
- Join cancelled siblings and active sync workers before dependency cleanup.
- Reject invalid handlers and router merges before publishing a new plan.
  Handlers without a query parameter must declare the query type in the
  decorator.

### Deprecated

- The SQLAlchemy converter's `return_type` argument still returns
  dictionaries and emits `DeprecationWarning`. Omit it for dictionaries
  or pass `row_type=` for validated raw rows.

### Removed

- **`@app.transformer` / `@router.transformer`, `BatchArg`,
  `build_transform_annotated`, `TransformerAnnotation`, `transformer_metadata`,
  `validate_batch`** — replaced by `Resolve`.
- **`QueryExecutor.afetch`** — `fetch` is async; sync endpoints use
  `SyncQueryExecutor`.
- **`AsyncDispatchError`, `BatchContextMissingError`,
  `TransformerRegistrationError`** — these failure modes no longer exist.
  `ResolveRegistrationError` is added for mis-declared `Resolve` fields.
- Shape-based entity-cache detection (a `dict[K, V]` return plus any iterable
  field). Use `EntityQuery[K, V]`.

## [0.2.0] - 2026-07-12

### Added

- **Async handlers and transformers.** `async def` query handlers and
  transformers are supported. Async FastAPI endpoints call
  `await query_executor.afetch(query)`; sync endpoints need no extra code and
  call `fetch` as before. Async handlers (and any nested `afetch` they await)
  run directly on the event loop, so async composition never exhausts the
  worker-thread pool, while a sync handler's whole subtree stays confined to one
  worker thread (preserving thread affinity for request-scoped resources such as
  a DB session). `anyio` is now a runtime dependency.
- **`fastbff.sqlalchemy.SqlalchemyConverter`** extension for turning SQLAlchemy
  result rows into DTOs (opt-in via the `sqlalchemy` extra).
- **`@queries(QueryType)`** decorator form for parameterless handlers.
- **Automatic result wrapping** through `validate_batch` when a handler's
  declared return type is a Pydantic model (or `list` thereof) with transformer
  fields — end users no longer call `validate_batch` directly.
- **`__version__`** on the package, read from installed metadata.
- **`AsyncDispatchError`** and **`CacheKeyError`** are re-exported from the
  package root.
- The package ships `py.typed`.

### Changed

- **Dependency injection** now uses FastAPI-native resolution; the offline-DI
  `@app.entrypoint` path was removed.
- **Cache keys hardened.** Pydantic models, dataclasses, and natively-hashable
  scalars are normalised into stable keys; an unhashable `Query` field raises
  `CacheKeyError` with guidance instead of a bare `TypeError` from cache
  internals.
- **Transformer fetch targets are validated at finalize/mount.** Fetching an
  unregistered query raises `TransformerRegistrationError` at composition time
  rather than surfacing as a request-time error (best-effort static discovery).
- Duplicate `@transformer` registration now raises, matching the `@queries` rule.
- `FastBFF.query_annotations` is exposed as a read-only view.
- Development status promoted to Beta.
- The publish workflow verifies the release tag matches the project version
  before building/publishing.

### Fixed

- **Entity-level cache correctness.** The cache bucket key now includes every
  `Query` field except the ids field, so two entity fetches that differ only in
  a discriminating field (e.g. `tenant_id`) no longer cross-serve each other's
  cached entries within a request.
- **Async dispatch safety.** A callable that hides an async body from
  `iscoroutinefunction` (e.g. an `async def __call__` object) now raises
  `AsyncDispatchError` instead of caching an unawaited coroutine.
- String / PEP 563 annotations are resolved, so modules using
  `from __future__ import annotations` work.
- Transformer fields are discovered on model subclasses.

## [0.1.0] - 2026-04-16

- Initial public release.

[0.5.0]: https://github.com/mikhaillazko/fastbff/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/mikhaillazko/fastbff/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/mikhaillazko/fastbff/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/mikhaillazko/fastbff/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/mikhaillazko/fastbff/releases/tag/v0.1.0
