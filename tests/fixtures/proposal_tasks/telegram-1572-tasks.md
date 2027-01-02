# Tasks: issue-1572-perf-test-make-internal-pa-tests-faster

- [ ] 1. Profile on main with `go test -race -json -count=1 ./internal/pa`.
  Record package wall time and per-test durations (top-level tests and
  subtests). Classify the 30 slowest tests as sleep/poll, real timer, fixture
  setup or compute. Pull the matching CI numbers from a recent `test` job log.
  — DoD: a "before (measured)" table and the classification are drafted for
  the PR body.
- [ ] 2. In `internal/pa/webhook_test.go` `newStore`, replace
  `db.Migrate(ctx, conn)` with `db.MigrateCached(ctx, conn)`. Apply the same
  change to any SQLite-only `db.Migrate` call in `internal/pa` tests. Leave the
  Postgres helpers (`newPostgresStore` in `outbox_probe_test.go`,
  `postgresStore` in `dispatch_acceptance_test.go`, and the Postgres path in
  `conversation_race_test.go`) unchanged. (depends on 1) — DoD: package passes
  under `-race`, and a re-measurement is recorded as "after step 2 (measured)".
- [ ] 3. For tests that are still slow and classed sleep/poll or timer:
  - replace fixed sleeps that wait for an event with `waitFor` on the existing
    recorders, or with recorder signals;
  - replace "nothing more happens" sleeps (`streaming_test.go:259,564,601,709,726,805,995`,
    `typing_test.go` `settled`, `streaming_e2e_test.go`,
    `streaming_tools_e2e_test.go`) with a wait for N further typing/refresher
    ticks, but only if a behaviour-preserving, nil-by-default tick hook can be
    added. Otherwise keep the sleep and list it as kept on purpose.

  (depends on 2) — DoD: every assertion is unchanged, every production-code
  change (if any) is a nil-by-default hook called out in the PR, and a
  re-measurement is recorded.
- [ ] 4. Add `t.Parallel()` to qualifying tests and their subtests, starting
  with the slowest after task 3. A test qualifies when it builds its own store
  and harness, writes no package-level variable (not `botAPITimeout`), has no
  `t.Setenv`/`os.Setenv`, is not a Postgres variant, and is not an AST/source
  guard test. (depends on 2) — DoD: a list of every parallelised test with its
  justification, the rest left serial, and a re-measurement recorded.
- [ ] 5. If task 4 surfaces `SQLITE_LOCKED` or a flake from concurrent
  `MigrateCached` applies, serialise the apply in `newStore` with a test-only
  `sync.Mutex`. (depends on 4) — DoD: `-count=5` is clean, or the issue is
  reported in the PR.
- [ ] 6. Write the PR body. (depends on 1-5) — DoD: it contains
  - the before/after table of package wall time (local and CI) and of the 20
    slowest tests, all labelled measured;
  - the parallelised-test list;
  - the list of sleeps kept on purpose;
  - `-count=5` evidence;
  - the link to the scratch race proof;
  - an explicit statement that `.github/workflows/**` is unchanged.

## Tests

- [ ] T1. `go test -race -count=1 ./internal/pa` passes after each of tasks 2,
  3 and 4.
- [ ] T2. `go test -race -count=5 ./internal/pa` passes locally, and one CI run
  passes. Any flake is reported with its log.
- [ ] T3. `go test -race ./internal/db -run TestMigrateCachedMatchesMigrate`
  passes, which confirms the template is still equivalent to `db.Migrate`.
- [ ] T4. Scratch commit, dropped before merge: two `t.Parallel()` tests write
  to one shared harness or map without synchronisation. The run fails under
  `-race`, and the log is linked in the PR.
- [ ] T5. The CI `test` job is unchanged and green: the PA S1 gate (`./docs -run
  S1Manifest`) passes, and the "postgres-backed tests must not skip" step
  reports no SKIP.
- [ ] T6. The test count does not drop. Compare the `-json` "pass" events per
  test name before and after; no test name disappears and none becomes "skip".

## Rollback

All changes are confined to `internal/pa` test files, plus at most one
nil-by-default hook. Revert the PR's merge commit, or revert a single step:
remove the `t.Parallel()` lines, restore `db.Migrate` in `newStore`, or restore
a sleep. No data, schema or deployed configuration is affected.
