# Architecture work log

Use this file to track the implementation of the December 2026 architecture
review. Each item has a separate local commit. The entry for each decision
records the reason, the behavior to expect and how it was checked. Follow
`git log --oneline -- TODO.md` to see the sequence.

## Tree traversal · 2026-12-24

Branch `feature/tree-traversal` starts at `master` commit `1cb6423`
(FastBFF 0.4.0). All 435 baseline tests passed on Python 3.12.

- [x] T1 Measure how many owner lookups two sibling lists require and
  establish a reproducible goal for traversal.
- [x] T2 Traverse nested rows breadth-first. Share eligible entity lookups
  across sibling branches, then compute derived fields from the leaves up.
- [x] T3 Verify isolation, failures, retries, cycles, profiling and the
  existing limits on batching across different row shapes.
- [x] T4 Support explicit ancestor inputs for child calculations and
  parent aggregation over the completed children. Describe inputs in plans.
- [x] T4b Collect descendants through a declared field path. Validate it
  at registration and expose the path in the execution plan.
- [x] T5 Check the public APIs, FastAPI examples, package and compatibility
  matrix. Document execution order, migration implications and limits.
- [x] T6 Preserve semantic ID checks on inherited and collected values.
- [x] T7 Verify repeated input rows and deep recursive trees.

### Tree traversal decisions and evidence

#### T1 · Establish a baseline

Open tickets need owners 1 and 2, closed tickets need 2 and 3. The 0.4.0
renderer issued two calls in both modes. Resolve the union in one call
inside a single response plan. Keep batching local to the executor and
preserve validation and cache boundaries between independent queries.
The baseline uses synthetic examples. No new runtime dependency is needed.

#### T2 · Batch a level at a time

Snapshot the set of eligible query classes at plan compilation. Group
their fields across the active paths at each depth. Keep separate column
buffers so different fields and cardinalities cannot overwrite one another.
Attach each copied row in its original position, including repeated uses of
the same input under different parents. Retain the parent chain for cycle
checks. Run calculations from the deepest level upwards. A recursive model
test previously asserted that declaration order could load a grandchild
before the root. It now checks the new parent-first order.

All four new cases failed on 0.4.0. All 439 tests passed after the change,
with 95.63% overall coverage. The original comparison also passed with
only its expected batch count changed. Both modes loaded the three keys
once and repeated reads required no additional loader calls.

#### T3 · Verify batch boundaries and failure handling

Keep callable resolvers, opt-outs, constrained collections and queries
with extra inputs independent, even when two branches share the same DTO.
Two tenant defaults on the same ID produced different results as intended.
A failed or cancelled second chunk left all three IDs available for retry.
Each field kept its own event and error context. A failing parallel batch
waited for sibling cleanup and prevented work at the next level.

All 449 cases passed on the locked 3.12 and newer 3.14 environments.
The minimum stack passed 442 with 7 FastAPI feature skips.

#### T4 · Bind values to their enclosing rows

Use `Ancestor('name')` on a DTO field to keep calculation functions
independent of FastBFF. Check the nearest declaration on every route
through the finite model graph. Reject references to unfinished parent
calculations or nested branches. Reuse an inherited key for lookups and
show the dependency in the plan. Parent calculations can consume typed
lists of completed children.

A shared input produced the appropriate team name on each path. The
first version consumed a parent iterator and allowed conflicting semantic
IDs. Snapshot the iterator before reuse and check both the ancestor link
and the downstream entity query, including with untyped source rows.
All 464 tests passed on locked 3.12 and the newer stack. The minimum
stack passed 457 with the same 7 skips.

#### T4b · Collect through declared child fields

Use an explicit path so a parent chooses the branches it aggregates.
Children require no registration or back-reference to the parent. Compile
the path into validation keys and collection depths. Read only completed
values and preserve order and duplicates. Snapshot one-shot inputs when
necessary without changing the source mapping. Include the first path
segment in the same dependency graph as local calculations.

Seventeen focused cases passed on the locked, minimum and newer stacks.
A test for a late-bound child initially failed on Pydantic 2.0.2 because
the model retained a string inside a list annotation. Collection paths
now use the same type hint fallback as relation discovery.

#### T5 · Verify the public surface and distribution

The FastAPI board example in the README exercises both directions of
data flow in a real route. Its four tickets produced one batch for three
owners. The parent collected only open labels. A static contract checks
the query result, inherited field and collection element types.

All 482 tests passed on locked Python 3.12, 3.13 and 3.14 and on a
newer dependency stack. Coverage on 3.12 was 96.32%. The minimum
dependencies passed 475 with 7 expected skips for newer FastAPI features.
The lock check, Ruff, ty and all pre-commit hooks passed.

Both local archives contained the same 44 package files. All eight
README tests passed against an isolated wheel without SQLAlchemy.
Replaying the four comparison scenarios confirmed the change from two
sibling batches to one, with matching responses and no new dependencies.

#### T6 · Preserve semantic IDs between levels

New regression cases exposed three paths that accepted an unrelated ID
by reducing both declarations to integers. Verify homogeneous collection
elements before inheritance or collection. Inherited IDs must also agree
on collection depth. Heterogeneous tuple keys still support a single
lookup using all components. All 37 inheritance and collection tests
passed on the locked, minimum and newer environments.

#### T7 · Replay iterator inputs within one traversal

A reused iterator produced an empty second branch in five regression
cases. Keep one snapshot per consumed iterator for that traversal only.
This applies to child lists, relation keys, calculation inputs, ancestor
values and collected descendants. Each row still has its own output
mapping. A failing nested iterator now identifies the affected branch.

A raw chain of 1,101 nodes passed through both traversal directions.
Final Pydantic validation has separate recursion limits. A local
reference check with seed 2471 compared 250 generated pages in each
execution mode, including aliases of shared rows, missing IDs and children
at different depths. All responses and 1,503 loader calls per mode
matched, including the three-key limit and cached repeat reads.

All 494 tests passed on locked Python 3.12, 3.13 and 3.14 and on the
newer stack. The minimum stack passed 487 with 7 expected skips.
Coverage on locked 3.12 was 96.34%. Both rebuilt archives contained
45 package files. The wheel passed all eight README tests without
SQLAlchemy, the generated page check and the four comparison scenarios.

## Field composition · 2026-12-24

Branch `feature/field-composition` starts at `master` commit `f429dfd`.
The baseline passed 264 tests on Python 3.12. Keep reusable annotations
at the API boundary, batch across the page, and let the existing query
handlers own authorization and I/O. Use synthetic data for public examples.

- [x] F1 Distinguish a collection returned for one key from a sequence
  of independent lookups. Cover type discovery, nested rows and missing keys.
- [x] F2 Let a field read a shared source column without replacing the ID.
  Preserve alias safety, projection selection and SQL column restrictions.
- [x] F3 Declare typed calculations over sibling fields and private inputs.
  Compile dependencies, reject cycles and keep validation independent of
  declaration order.
- [x] F4 Exercise the combined design in a FastAPI application. Check the
  documented example, typing, compatibility matrix and migration behavior.
- [x] F5 Integrate the test conventions merged into master during development
  and repeat the final checks.
- [x] F6 Preserve composite keys when checking the number of input keys.

### Field composition decisions and evidence

#### F1 · One key can return a collection

Use the entity query's value type or the typed resolver mapping to tell
a group from a list of independent keys. Compare collection nesting so
a list of lists still reads multiple groups. Keep untyped resolvers on
the existing path. Missing groups and null keys produce empty lists.
Typed discovery matches the entire value for one semantic key. Report
`many_keys` separately from `collection` in the plan. Flatten mapping
values temporarily for nested resolution and restore their boundaries.

Six regression tests failed on the baseline and passed after the change,
including on Pydantic 2.0.2 and Python 3.14. The minimum AnyIO version
also attempted an unavailable Trio backend, so the shared test fixture
selects asyncio, which the executor uses. All 270 tests passed on Python
3.12. Ruff and the public typing checks passed with the locked tools.

#### F2 · Shared source columns

`Resolve(..., source='id')` reads a literal key from the original mapping.
The destination is the ordinary Pydantic validation key. A local field
can expose the same ID. Inputs used only to look up other values are
removed before validation, including for models that allow extras.
Keep P9's rejection of overlapping destination aliases and preserve
defaults based on original input presence. Snapshot one-shot iterators
when another field can read them.

The 12 new tests cover mixed prebuilt models and rows, validation aliases,
private columns, key type checks, query plans and SQL projection. A shared
key is selected once and can still be filtered and ordered. All 282 tests
passed on Python 3.12. Ruff and the consumer typing checks passed.

#### F3 · Order local calculations by dependency

`Derive(fn)` binds named parameters to siblings or raw columns. Compile
the signature, a Pydantic argument validator and a topological ordering
per response model. Reject cycles and asynchronous or ambiguous signatures
at registration. Keep I/O in the existing query graph. A calculation runs
once per row after the relation merge and before final model validation.
For values that require model defaults or validators, use a computed field.
Expose the ordered steps and their raw inputs through `explain()`.

Capture private inputs before merged values replace aliases. Snapshot
iterators shared by calculations and relations. A probe that counted
missing members originally read an exhausted iterator. Both alias and
explicit source variants now retain all keys. Test invalid calculations,
retry, defaults, private inputs, nested models and a shared intermediate.
All 302 Python 3.12 tests passed. The 20 calculation cases also
passed with the minimum dependencies and on Python 3.14. Ruff and the
public typing checks passed.

#### F4 · Combined behavior and packaging

Run the README roster example through FastAPI. It returns a public ID, a
list of members and a calculation using a private owner ID. A separate
SQLite example checks a sync endpoint and two independent routers with
sequential and parallel dispatch. The source selects just the two needed
columns and limits both batches to authorized IDs. Ordering by a calculated
field that shadows a SQL column is rejected.

In a local comparison using synthetic data, three reduced profile records
matched the previous transformer outputs for family members and both
counts. Each query ran once. The years and premium schedules for two
populated records and one missing ledger also matched. Sharing the
intermediate reduced interpolation calls from four to two. These checks
used the host application's DTOs and domain functions with in-memory
fixtures. They did not exercise a production database.

The 282- and 302-test interim results used the preceding dependency lock.
Recreated the 3.13 and 3.14 environments from the current lock and verified
3.12 against it. Before integrating the newer master tests, 306 tests passed
on each locked interpreter and the newer dependency stack. The minimum
stack passed 299 with 7 feature skips. Both archives contained all 42
package files and both README tests passed against an isolated wheel
without SQLAlchemy.

#### F5 · Align with the contributor test conventions

Merged master at `52065b5`. Retained its shared README and typing fixtures
and followed Arrange, Act, Assert in the new cases. All 433 tests passed
on each locked interpreter (3.12, 3.13 and 3.14) with overall coverage
between 95.43% and 95.56%. The newer stack passed 433 tests. The minimum
stack passed 426 and skipped 7 unavailable FastAPI features. The seven
README checks passed using an isolated wheel with no SQLAlchemy. Ruff and
both locked and newer consumer type checks passed. Repeated the local
profile and ledger comparisons with the same results.

#### F6 · Preserve composite keys

A tuple of typed IDs worked as one key on master. The new shape check
initially treated it as a series of independent keys. Check semantic key
shape only for loaders declaring a NewType key. Keep composite keys and
callable resolvers on their established validation paths. The two new
regressions failed before the fix and passed afterwards. The full suite
passed 435 tests on 3.12, 3.13, 3.14 and the newer stack. The minimum
stack passed 428 with the same 7 FastAPI feature skips.

## Projection planning · 2026-12-23

Branch `projection-planning` starts at `master` commit `45a0e44`, which
includes PR #13. All 194 baseline tests passed on Python 3.12. The plan
borrows [typed projections](https://orbitalhq.com/docs/querying/writing-queries/)
and [field lineage](https://orbitalhq.com/docs/querying/observability/)
from Orbital. Keep the public interface in Python. FastAPI must know the
selected dependencies before route registration, and Pydantic still owns
validation. No runtime service search or automatic failover.

P0 `13cea0f` recorded the initial seven steps. The combined review
identified P8–P10. Each action has a separate commit and regression tests.
The [verification results](#projection-verification) cover all ten changes.

- [x] P1 `e492526` Explain compiled query graphs without running application code.
  Show roots, handlers, dependency parameters, relation sources, dynamic
  boundaries and reverse dependencies. Test cycles and stable snapshots.
- [x] P2 `0b55a16` Check semantic IDs at compilation. Reject conflicting `NewType`
  keys in typed rows, including aliases and nested collections. Keep
  ordinary mappings and existing key normalization working.
- [x] P3 `5ac9fe4` Batch compatible sibling relations. Preserve order, duplicates,
  missing values, error context, cancellation and individual field events.
  Keep custom resolvers and distinct request contexts independent.
- [x] P4 `f61cc97` Compile reusable Pydantic projections over one source query.
  Verify independent FastAPI signatures for summary and detail views,
  typed sync and async execution, overrides, validation and cache isolation.
- [x] P5 `fd7a4ad` Infer one-hop relations from semantic keys and the view's allowed
  loaders. Require exactly one match. Keep explicit `Resolve` available
  for ambiguous roles, extra inputs and application-specific behavior.
- [x] P6 `b6b3875` Correlate actual query, cache and field work in a request profile.
  Test shared batches, concurrent requests, errors and payload privacy.
- [x] P7 `5469c34` Let capable sources do less work. Exercise column selection and
  filtering, ordering and pagination with SQLAlchemy and SQLite. Protect
  relation keys and reject unsafe operations on derived fields.
- [x] P8 `f938fe0` Preserve per-field minimum lengths when planning sibling batches.
- [x] P9 `474756f` Prevent conflicting writes to one raw column during relation loading.
- [x] P10 `8560f18` Enforce the compiled source and result type for projection stubs.

### Projection decisions and evidence

The local experiment compared three user IDs across all ordered pages
of zero to three teams. Combining owner and reviewer lookups preserved
the 820 outputs and saved a call on 480 pages. Use call counts for this
regression. They do not predict production latency.

#### P1 · Inspect the compiled graph

Keep the immutable execution plan beside the async and sync providers.
`explain` derives a read-only description from that snapshot. It lists
direct parameter names without dependency values and retains recursive
models as a finite set of links. Reverse lookup follows declared query
edges only. Functions receiving an executor carry a dynamic warning.
Registration order determines output even when roots are reordered.
Verified empty, recursive, scoped and full snapshots, JSON export,
resolver bindings and inspection before dispatch. All 196 tests passed
on Python 3.12. Ruff and the consumer typing checks passed.

#### P2 · Semantic ID validation

Compare distinct `NewType` key declarations before publishing a provider.
Use each pair of source row and output model once, so recursion terminates
and two different rows feeding one DTO both get checked. Keep plain and
untyped inputs on the existing validation path. This catches wiring errors
in annotations. Incorrectly labeled runtime values can still pass. The six new checks passed
on the minimum framework versions and Python 3.14. All 202 tests and
static checks passed on the locked Python 3.12 environment.

#### P3 · Shared sibling batches and backend limits

Compile groups in first-field order for identical ID-only entity queries
on one model. Keep extra inputs, length-constrained ID collections and
custom resolvers separate. A loader can set `batch_fields = False`.
Expose groups in the plan. Preserve per-field events, ordered duplicates,
optional defaults and negative cache entries. Updated the existing
mixed scalar and generator test to expect one union of keys.

`max_batch_size` chunks only misses, after reservation. Publish one cache
result once all chunks validate. Ignore rows belonging to other chunks.
Tests cover cancellation, failure, retry, the three opt-out cases and the
820-page experiment. All 215 tests passed on Python 3.12. Entity and
batching tests also passed on the minimum stack and Python 3.14.

#### P4 · Typed response views

`project(source, into=View)` compiles a separate provider snapshot over
the registered raw row handler. Keep its input object, handler injection
and cache identity. Only the selected view's top-level columns, relations
and validation run. This permits an existing mapping handler to serve a
smaller DTO. Put shared access checks in the handler or its dependencies.
Use a matching view and executor. Keep ordinary fetches and mock stubs
separate. Explicitly declare the query result type covariant because
automatic variance accepted a page overload for an optional single row.

Tests cover scalar rows, optional results, pages, cache isolation, retry,
strict mocks, custom resolvers, request headers and FastAPI overrides.
The locked suite passed all 222 tests. The documented routes and projection
tests passed on Python 3.14. Both consumer typing checks passed.

#### P5 · One-hop discovery

Use the raw column name or string validation alias to choose the role.
The type of the key alone cannot distinguish owners from reviewers.
Compare its exact semantic ID and the target type with the registered
`via` candidates. Require one eligible match and never select from all
registered handlers. An explicit `Resolve` wins. Independent dynamic
fetch roots still use `include`. Inference is limited to direct view
fields. Their loaders can use the existing explicit nested relations.

Verified ambiguous and missing matches, extra inputs, wrong ID types,
collection shape, duplicate candidates, plan markers, stable views and
OpenAPI isolation. All 227 locked tests passed on Python 3.12. Discovery
and the README examples also passed on the minimum framework versions.

#### P6 · Actual query and field work

`profile()` uses the current task context so callers can inspect individual
requests without replacing an observer. Each span holds one fetch or the
set of fields sharing a batch. Parent links capture dynamic fetches, too.
Count handler attempts at dispatch, including chunks and failures. A hit
or a shared waiter adds zero. This cannot count a handler's internal I/O.

Use relative timings and class names for export. Exclude inputs, entity
keys, results and error messages. Ignore late completions after scope
exit. Tested concurrent requests, nested scopes, sync routes, cancellation,
empty batches, privacy and the README example. All 233 tests passed on
Python 3.12. All 13 focused tests passed on Python 3.14 and the minimum
stack. Static checks passed.

#### P7 · Source selection and SQL pages

Use a typed `SourceSelection` handler argument. Keep it separate from
FastAPI dependencies and the query's cache key. The provider fixes the
view, and the query carries the changing page inputs. Include raw aliases
and relation keys. A defaulted field absent from a declared row needs no
column. Regular providers request the full row.

The optional SQLAlchemy helper builds a SELECT from a table, join or
explicit subquery with an allowlist. It leaves access predicates with
the handler. Apply equality filters, ordering and the page boundary in
SQL. Reject unavailable keys, resolved or computed names and nested
paths before executing. Require ordering for pagination. Callers must
choose a unique tie breaker. The statement has a dynamic column count,
so return `Select` across SQLAlchemy 2.0 and 2.1. The converter retains
typed rows with `row_type`.

SQLite executed the summary with just `id` and the detail with two more
ID columns. Tenant and region restrictions, ordering and offset produced
one detail batch of three IDs. Verified bound filters, NULL, repeated
page reads, defaults, computed fields and the runnable README examples.
All 255 tests passed on Python 3.12. All 27 focused checks passed on
Python 3.14 and the minimum stack. Both consumer typing checks passed.

#### P8 · Per-field validation after the combined review

A probe with one key per role satisfied a two-key minimum only when
the roles were pooled. Keep loaders with a declared minimum or maximum
length out of shared batches. The regression now fails validation on
the first role before invoking the loader. All 256 tests passed on
Python 3.12. All 14 batching tests passed on the minimum stack.

#### P9 · Protect validation aliases

The combined review reproduced two resolvers reading the same alias.
The second value replaced the first before validation, so both output
fields held that value. A local ID and its resolved object could collide
in the same way. Reject conflicting readers during compilation when
one field replaces the raw key. Keep two local readers legal. Require
a string alias for a transformed field. Supply separate keys when a
view needs both an ID and its resolved value.

Use Pydantic's name-validation setting for fallback. This prevents a
missing alias from silently taking another field's input. Typed source
selection, inference, rendering and plan inspection agree on the key.
Verified conflicts, missing aliases, local fields, nested models and
name fallback. All 264 tests passed on Python 3.12. All 25 focused
checks passed on the minimum stack.

#### P10 · Projection mock contracts

An intentionally invalid typing probe showed that a mock could accept
a single DTO where a projected page promised a list. Reuse the compiled
`TypeAdapter[Result]` when installing a stub. This keeps the result type
invariant and validates the complete response without running loaders.
Key stubs by source type and view. A wrong source cannot consume a stub,
and failed validation preserves an existing stub.

Both ty environments rejected the four negative examples for an invalid
source, wrong query, wrong fetch result and wrong stub shape. Valid list
and optional stubs type-check. All 264 tests passed on Python 3.12 and
the 13 focused tests passed on the minimum stack.

### Projection verification

The final implementation at `8560f18` passed the following local checks
on 2026-12-23. Coverage includes branches.

| FastAPI | Python | Pydantic | SQLAlchemy | Passed | Feature skips | Coverage |
| --- | --- | --- | --- | ---: | ---: | ---: |
| 0.168.4, locked | 3.12.13 | 2.13.1 | 2.0.49 | 264 | 0 | 95.18% |
| 0.168.4, locked | 3.13.11 | 2.13.1 | 2.0.49 | 264 | 0 | 95.18% |
| 0.168.4, locked | 3.14.10 | 2.13.1 | 2.0.49 | 264 | 0 | 95.05% |
| 0.168.4, current dependencies | 3.12.13 and 3.14.10 | 2.14.4 | 2.1.10 | 264 each | 0 | — |
| 0.141.1, review stack | 3.12.13 | 2.13.4 | 2.0.52 | 258 | 6 | — |
| 0.139.0, original lock plus Hypothesis | 3.12.13 | 2.13.1 | 2.0.49 | 258 | 6 | — |
| 0.100.0, minimum | 3.12.13 | 2.0.2 | 2.1.10 | 257 | 7 | — |

The older FastAPI versions lack lifespan dependencies and dependency
concurrency limits. FastAPI 0.100.0 also lacks yield scopes. These account
for every skip. Older environments emitted third-party deprecation warnings.

- Ruff lint and formatting, pre-commit, lock consistency and both consumer
  typing checks passed. Both ty versions accepted all 11 README code blocks.
- The frozen dependency export passed the same pip-audit check as CI.
  This branch leaves the project dependencies and lock unchanged.
- Installed the wheel without SQLAlchemy on Python 3.14 and ran the README
  routes and profile test. Installed the source archive with SQLAlchemy
  on Python 3.12 and ran 20 tests outside the checkout. Both distributions
  contain `py.typed` and exclude the test modules.

## Progress

- [x] A0 Restore the reviewed dependency and handler registration guarantees
- [x] A1 Prevent synchronous worker pool starvation
- [x] A2 Define resource ownership and make parallel resolution explicit
- [x] A3 Preserve cache identity and add custom keys
- [x] A4 Validate every query output separately from relation resolution
- [x] A5 Give SQLAlchemy callers truthful raw row types
- [x] A6 Keep entity keys consistent from planning through merge
- [x] A7 Isolate cancellations and detect recursive cache waits
- [x] A8 Reserve in-flight entities without holding locks across handlers
- [x] A9 Join sibling resolvers on errors and cancellation
- [x] A10 Make handler and router registration atomic
- [x] A11 Compile recursive response models without mutating DTO classes
- [x] A12a Capture concrete output types at generic specialization
- [x] A12 Freeze the execution plan and isolate the FastAPI adapter
- [x] A13 Scope dependency providers to endpoint queries
- [x] A14 Add strict mocks and reset semantics
- [x] A15 Add execution diagnostics and tracing hooks
- [x] A16 Organize internal modules and preserve public imports
- [x] A17 Exercise large batches, deep graphs and cache properties
- [x] A18a Preserve recursive fields on the oldest FastAPI combination
- [x] A18b Exercise new FastAPI dependency lifetimes and concurrency
- [x] A18 Verify FastAPI compatibility and expand CI coverage
- [x] A18c Close database and HTTP test resources on every path
- [x] A3b Separate declared fields from extras in cache identity
- [x] A6b Make entity ID inputs reusable and validate their shape
- [x] A4b Accept typed rows and constraints nested inside output containers
- [x] A12b Verify output types involving generic Pydantic response models
- [x] A9b Handle decorated asynchronous calls and malformed resolver results
- [x] A19a Keep the public type contracts under continuous checks
- [x] A5b Accept multi-column SQLAlchemy 2.1 selects in typed callers
- [x] A19 Update the public guide and verify distributions
- [x] A19b Check the installed wheel and current SQLAlchemy typing in CI
- [x] A20 Fix the locked dependency audit on PR #13

## Decisions and evidence

### Starting point · 2026-12-23

The checkout moved from the reviewed revision `bfc437a` to `master` at
`89a10f4`. Work starts on `architecture-hardening` from the latter so the
newer workflow changes survive. Port only the relevant registration and DI
fixes from the review baseline. Keep changes local and leave release tagging
and publishing to the maintainer.

On the original lockfile, Python 3.12.13 and FastAPI 0.139.0 passed 69 tests.
The reviewed branch used FastAPI 0.141.1. The newest stable version found
on PyPI was [0.168.4](https://github.com/fastapi/fastapi/releases/tag/0.168.4).
Use separate environments for the compatibility checks. Keep the public
query, executor, router and Resolve abstractions. Preserve FastAPI ownership
of request injection, dependency caching and teardown.

### A0 · Restore the review baseline

Ported the implementation and regression tests from `1416a43` and `bfc437a`.
Every dependency occurrence retains its FastAPI metadata. Explicit overrides
survive provider rebuilds, binds reach mounted hosts, and old providers keep
their registry snapshot. A handler with no query declaration fails at
registration. FastAPI 0.139.0 and 0.168.4 each passed all 93 tests on Python
3.12. Both warned about Starlette's transition from httpx to httpx2.

### A1 · Sync worker capacity

Sync handlers and resolvers share a separate AnyIO capacity limiter with
40 tokens per event loop. This bounds additional work across requests even
when synchronous endpoints hold all default worker slots. It does not pin
resources to a thread. A real ASGI request with a single default worker
now finishes without increasing that limit. All 94 locked tests passed.

### A2 · Resource ownership

Resolve siblings and nested batches run sequentially by default. Opt into
`FastBFF(parallel=True)` or `QueryExecutor.create(..., parallel=True)` for
independent resources. Batching still collects a whole page at a time.
Callers creating their own concurrent fetch tasks must provide safe
dependencies too. This avoids trying to infer resource safety from types
or locking across arbitrary user code. The shared-session and one-worker
review probes passed. The 96 locked tests include an opt-in rendezvous
and verification of session reuse and cleanup.

### A3 · Cache identity

Normalize the query's concrete type, field values and extras directly.
Nested Pydantic exclusions, serializers and dataclass conversion can lose
information, so the cache reads fields recursively and tags runtime types.
A custom `Query.cache_key()` stays namespaced by query type. For entity
queries it identifies the bucket and should omit ids. Include every relevant
discriminator. Recursive or unsupported keys raise `CacheKeyError`.
All 100 locked tests passed, including tenant isolation, serialization,
nested type distinctions, custom identity, and overlapping entity ids.

### A4 · Output contracts

Every successful handler result goes through a reusable Pydantic
`TypeAdapter` for the query output before it enters either cache. Relation
merging prepares mappings and leaves existing DTOs alone. This supports
plain, optional, list and keyed DTOs. Raw mapping annotations are allowed
only where the declared output has a corresponding model. Failures retain
Pydantic's field locations and can be retried. All 109 locked tests passed,
including wrong cardinality, constrained scalar results, mixed pages,
optional rows, and a failed multi-entity batch followed by a retry.

### A5 · SQLAlchemy row boundaries

Converter overloads return dictionaries by default. A keyword-only
`row_type=TeamRaw` validates the raw mapping and gives callers an accurate
return type. This keeps the old positional or keyword `return_type`
working with a deprecation warning, without pretending a raw dict is a DTO.
The sample uses a TypedDict with an integer owner column. All 111 locked
tests passed, including SQLite projections, malformed columns, empty
results, legacy calls, and one owner SELECT per page on both routes.

### A6 · Entity declarations and key normalization

Entity handlers must accept their query. Validate the named ids field or
require one unambiguous collection of K. Preserve the declared container
for partial batches. Query-form Resolve rejects unsatisfied required
parameters at finalization and normalizes raw keys before both collection
and merge. A field validator that changes the set must use a custom
resolver. Collection inputs are materialized once, retaining order and
duplicates. All 121 locked tests and the five relevant external probes
passed, including a string id resolved against an integer key.

### A7 · Call cache cancellation and cycles

Waiters shield the shared future, so cancelling a subscriber affects
only that subscriber. Cancelling the producer cancels its subscribers and
evicts the unfinished work. A retry can execute immediately. Track the
waits between producers using task-local context and live edges with
reference counts. Cycles, including those between independently started
queries, fail with `QueryCycleError` without exposing key data. All 126
locked tests passed, including sequential and concurrent cycles.

### A8 · Entity reservations

Claim missing ids synchronously and associate each with its batch's
producer. Disjoint recursive loads can proceed, overlapping calls join
each shared producer once, and genuine cycles fail. Successful batches
publish only requested ids and cache absences. Cancellation or failure
releases reservations. Typed id tokens distinguish separate calls for
Python-equal keys such as True and 1. All 132 locked tests passed, including
concurrent overlap, negative caching, retries and disjoint recursion.

### A9 · Structured resolver cleanup

Parallel relation batches use asyncio.TaskGroup. A single failure retains
its original type for FastAPI exception handlers. Simultaneous failures
remain grouped. A test showed that native task cancellation alone let
the session close before a sync worker stopped. Sync dispatch now shields
and joins its worker, including under repeated cancellation. A blocking
handler therefore needs its own I/O timeout. All 136 tests passed on
both the locked and newest FastAPI environments.

### A10 · Atomic configuration

QueryRouter owns one authoritative query-type index. A function set
checks uniqueness. Every candidate in a router merge is checked before
publication. A monotonic revision replaces the handler id tuple, so
registration through app.router also invalidates the provider without
rescanning the graph. The public read-only view stays live. All 138
locked tests passed, including a late conflict and a retry after a rejected
registration with dependencies.

### A11 · Response plans

Build a finite, read-only graph from Pydantic model_fields at finalization.
Reverse reachability retains only paths to relations, including mutual
recursion. Plans live on query definitions and never add attributes to
application models. Render in field order, preserve defaults, support
string validation aliases, and track row ancestors separately so shared
subtrees work and cyclic input fails. All 143 locked tests passed, including
plain trees, back edges, aliases, cycles and incomplete forward references.

### A12a · Generic contracts

Delegate specialization to BaseModel and capture the public Python type
arguments at subscription time. This removes the MRO scan of Pydantic's
private generic metadata. Reject unbound output types and handle Query[None],
ordinary inherited collections and reordered type parameters. Both test
environments passed 145 tests. Static checks also confirmed that decorators
preserve handler types and fetch infers model and entity mapping results.

### A12 · Compile a request-independent plan

The core compiler snapshots query declarations, validates invocations and
prepares adapters and relation plans. Both the registry and each handler's
argument slots are read-only. The FastAPI adapter alone translates dependency
markers to signature parameters. Each request gets fresh dependency values
and caches. Standalone create() still accepts the live registry for tests.
Missing inputs, generator handlers and invalid resolver signatures fail at
startup. Callable instances work with bound hints. Both environments passed
153 tests and both local type checkers passed.

### A13 · Route-specific providers

Pass executor_for(*queries) or sync_executor_for(*queries) directly to
Depends. Follow Resolve targets transitively, keep registration order, and
list dynamic fetches as additional roots. Append-only registration lets a
successfully selected root set keep one callable identity for FastAPI's
request cache. Different scopes have distinct executor caches. The original
mount and class-based injections still use the full registry. Direct
providers expose body, header and security requirements in OpenAPI. Use
FastAPI's overrides for the provider itself. Both environments passed 159
project tests plus the 13 review probes. Eleven probes run unchanged. The
two using the new controls request parallel=True for sibling cancellation
and executor_for(Number) for dependency isolation.

### A14 · Isolated tests and cache resets

QueryExecutorMock(strict=True) and its create(..., strict=True) factory
raise UnstubbedQueryError before a real handler can run. Keep the published
fall-through default for existing partial mocks despite the stricter default
sketched in ADR 0002. Replacing a stub drops rendered parent results.
reset_mock() clears stubs, positive and negative caches while preserving
strictness. Configure stubs between fetches. All 161 locked tests passed.

### A15 · Execution events and diagnostic context

FastBFF and standalone executors accept a synchronous on_event callback.
Frozen QueryEvent and ResolveEvent values describe durations, failure types,
distinct requested, missing and shared entity counts and relation batches.
Do not capture keys, inputs, outputs or exception messages. Callbacks run
on the loop and must return quickly. Log ordinary observer failures by
class and keep the original dispatch outcome. Add query and field names
as notes on the original exceptions. Both environments passed 167 tests,
including partial batches, negative hits, cancellations and observer errors.

### A16 · Module boundaries and import compatibility

Keep declarations, the registry and compilation in core. Execution owns
invocation, the request cache and dispatch. Composition uses a small
ResolutionContext protocol and imports no executor implementation.
Integrations owns the FastAPI and SQLAlchemy adapters. Standalone queries
load neither framework. Keep fastbff, fastbff.sqlalchemy and existing class
import paths as aliases to the same implementations. Internal reflection,
plan and DI helper signatures are not a supported API. Both environments
passed 169 tests plus the review probes, including a clean interpreter
test of the optional imports. Both local type checkers passed.

### A17 · Property and scale checks

Add Hypothesis only to the development group. Generated nested values test
cache identity, and overlapping batches test tenant separation, deduplication
and negative caching. Count backend work instead of setting CI time limits.
A 10,000-row page with duplicate keys and one missing key issued one batch
of 251 distinct IDs. An 80-level tree reused four entity results. A route
selecting two of 250 handlers invoked just those two dependencies in
registration order. Both environments passed 174 tests.

### A18a · Lower-bound compatibility

FastAPI 0.100.0 excludes Pydantic 2.0.0 and 2.0.1. On Python 3.12 with
Pydantic 2.0.2 and AnyIO 3.4.0, model_rebuild() left quoted collection
members in model_fields. This lost a nested Resolve edge and missed a
cycle. Fall back to get_type_hints only for unresolved members. The lower
bound passed 173 tests with one unsupported yield-scope test skipped.
Keep support for existing applications on that combination.

### A18b · FastAPI 0.168.4 dependency behavior

Verified the [current release notes](https://fastapi.tiangolo.com/release-notes/)
and exercised the installed package through public APIs. Both directly
declared providers and mount() initialize [lifespan dependencies](https://fastapi.tiangolo.com/advanced/lifespan/)
once at startup and release them at shutdown. Install overrides before
startup. A later bind takes effect at the next lifespan for those resources.
Request executors and result caches remain separate. TestClient must run as
a context manager.

[Dependency concurrency limits](https://fastapi.tiangolo.com/advanced/advanced-dependencies/#limit-dependency-concurrency)
are shared by reusing the same Depends marker within a worker loop. A
yielding resource holds its slot through cleanup. Postponed annotations
created a fresh limit for each compiled provider, so retain evaluated hints
for the lifetime of one FastBFF instance. A limit controls dependency use
across requests and cannot make a single session safe for parallel handlers.
All 180 tests passed on 0.168.4 with httpx2. The original lock passed 174
and skipped the six new checks for unavailable FastAPI features.

### A18 · CI matrix and development lock

Refresh FastAPI to 0.168.4 and Starlette to 1.11.2. Add httpx2 for
Starlette's TestClient and keep httpx for ASGI transport tests. The
declared FastAPI and AnyIO floors remain 0.100 and 3.4. Set the Pydantic
floor to the first compatible release, 2.0.2. Remove global type rule
downgrades and limit dynamic typing to the generated signature assignment.
Local lint, formatting and type checks passed. The locked Python 3.12,
3.13 and 3.14 jobs passed 180 tests with 93.82–93.97% combined line and
branch coverage. Five SQLite resource warnings on newer Python versions
led to A18c. Both new unlocked CI combinations passed uv pip check and
the suite. Minimum passed 173 with seven unsupported features skipped,
latest passed 180. FastAPI 0.139.0 and 0.141.1 each passed 174 and skipped
six. The workflow was validated locally, without running GitHub Actions.

### A18c · Test teardown

The five SQLite warnings came from converter unit tests that returned live
sessions with no cleanup. Close sessions, dispose engines, remove SQL event
listeners and use TestClient contexts. Make resource and unraisable
warnings test failures. Python 3.13 and 3.14 passed 180 tests without the
warnings. The minimum stack passed 173 with seven skips and third-party
deprecation warnings from the older HTTP stack.

### A3b · Alias and extra-field collisions

An alias can populate a field while an extra with the field's Python name
coexists. Merging both dictionaries let a fixed extra hide a changing
tenant. Preserve them as separate values for every nested model and handle
read-only mappings by content and type. All 35 cache and property tests
passed on the minimum stack and locked Python 3.12 and 3.14.

### A6b · Repeatable entity inputs

Pydantic returns a lazy validator for Iterable fields. Reading it during
the first fetch left no IDs on the next fetch of the same query. Materialize
Iterable fields of EntityQuery as tuples during field validation. Invalid
items now fail at construction and dispatch can reuse frozen inputs
across executors. The 13 entity tests passed on the minimum stack and
locked Python 3.12 and 3.14.

### A4b · Nested output annotations

Handler introspection strips Annotated recursively. Compare the underlying
types at each container position while retaining the complete query type
for validation. Check real Mapping subclasses so both standard and
typing_extensions TypedDict rows work. Keep mismatched shapes, keys and
Literal values invalid. All 15 output tests passed on the minimum stack
and locked Python 3.12 and 3.14.

### A12b · Pydantic response generics

A nested Pydantic generic may expose an empty __parameters__ tuple before
its type is fully bound. Specialize a temporary Pydantic field in the
query family's parameter order and read the concrete type from model_fields.
A tuple wrapper keeps Annotated constraints intact. No hidden fields appear
on user queries. Reuse Pydantic's specialized class and reject unbound
collection arguments at registration. All 18 output tests passed on the
minimum stack and locked Python 3.12 and 3.14.

### A9b · Decorated calls and resolver results

A synchronous wrapper can hide a coroutine function. Wait for the worker,
then await its result on the loop when appropriate. Close an unstarted
coroutine if cancellation wins. Require a mapping from a relation resolver
so an accidental list cannot silently drop keys. The eight invocation
and lifetime tests passed on the minimum stack and locked Python 3.12
and 3.14.

### A19a · Static API checks

Include a type-check-only consumer in the existing ty check. Assert
decorated signatures, async and sync DTO results, typed entity lookups,
mock factories and SQLAlchemy projections. Keep these assertions out of
the published package. All three locked interpreters and the newest ty
accepted them. A temporary incorrect fetch type was rejected as expected.

### A5b · Multi-column projections on SQLAlchemy 2.1

Checking the README against SQLAlchemy 2.1.10 exposed a type error.
Select[Any] describes a single selected value under its variadic typing.
Accept Select of any width while keeping the result overloads precise.
Static assertions now use a real two-column statement. All six README
examples type-check with both SQLAlchemy 2.0.49 and 2.1.10. All seven
projection and integration tests passed on both versions.

### A19 · Public guide and packaging

Show scoped async and sync routes as the quickstart. Cover existing class
injection, binding behavior, migration, sequential execution, resource
ownership, observer semantics, custom keys, typed rows and strict mocks.
Keep historical ADRs with links to this log. Refresh contributor guidance
and the development changelog. Exercise the quickstart directly in pytest.

Built a wheel from the source distribution with uv build. Both archives
contained all 35 package files including py.typed and excluded test modules.
Installed the base wheel without SQLAlchemy on Python 3.12 and the source
distribution with the SQLAlchemy extra on 3.14. Both served the expected
HTTP responses and OpenAPI from isolated interpreters. All six guide
examples ran against the extra, including a real SQLite projection.
The full pre-commit suite passed. No version bump, tag or publication.

### A19b · Repeatable package checks

The latest-dependencies CI job also runs the consumer type assertions.
Build the source and wheel packages, install the wheel in a separate
environment without the SQLAlchemy extra, check py.typed and run the README
test in isolated import mode. The local Python 3.14 reproduction passed.
Parsed the workflow YAML and checked its shell syntax. GitHub Actions and
release workflows were not triggered.

### A20 · Audit the dependency lock

The [first audit on PR #13](https://github.com/mikhaillazko/fastbff/actions/runs/51206312193/job/158161541720)
reported 63 advisories across four versions inherited from master. Update
the lock to AnyIO 4.16.0, certifi 2026.11.20, filelock 4.7.0 and virtualenv
21.19.0. Their requirements also move distlib, packaging, python-discovery
and typing-extensions. Keep the published version ranges, CI audit scope
and minimum-version compatibility tests unchanged.

The same frozen export and pip-audit command used in CI found no known
vulnerabilities locally, with no ignored advisories. After syncing the
new lock, all 194 tests passed on each of Python 3.12, 3.13 and 3.14.
Ruff, formatting and the package and consumer type checks also passed.

## Architecture review verification · 2026-12-23

| FastAPI | Python | Pydantic | Passed | Feature skips | Coverage |
| --- | --- | --- | ---: | ---: | ---: |
| 0.168.4, locked | 3.12.13 | 2.13.1 | 194 | 0 | 94.39% |
| 0.168.4, locked | 3.13.11 | 2.13.1 | 194 | 0 | 94.39% |
| 0.168.4, locked | 3.14.10 | 2.13.1 | 194 | 0 | 94.26% |
| 0.168.4, latest dependencies | 3.12.13 and 3.14.10 | 2.14.4 | 194 each | 0 | — |
| 0.141.1, review stack | 3.12.13 | 2.13.4 | 188 | 6 | — |
| 0.139.0, original lock plus Hypothesis | 3.12.13 | 2.13.1 | 188 | 6 | — |
| 0.100.0, minimum | 3.12.13 | 2.0.2 | 187 | 7 | — |

Coverage includes branches. The newest FastAPI stacks ran without warnings.
Older stacks emitted third-party deprecation warnings. Six checks require
lifespan dependencies or concurrency limits and one needs yield scopes.
All 13 review probes passed on Python 3.12 and 3.14 using the two explicit
options recorded under A13. Ruff, ty, pre-commit, lock consistency and
isolated installation checks passed.

## Other backlog

- Consider a separate documentation site for the cookbook and API reference.
- Keep the automated packaging checks and the manual TestPyPI dry run.
