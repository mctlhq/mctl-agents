# Tasks: issue-656-w1b-task-11-revocation-and-connected-app

One PR in mctlhq/mctl-academy. The body uses `Refs #656`, `Refs #637` and `Refs #634`, never a closing keyword.

`ACADEMY_MCP` and `ACADEMY_MCP_AUTH` stay off everywhere. The implementer makes no GitOps, Vault, Portal or ZITADEL change and no deploy, registers no real client and issues no real token. Every client, user, session and token in the tests is synthetic, in a throwaway database (`tests/helpers/oauth-db.mjs`).

- [ ] 1. Migration `migrations/1755300000000_oauth-revocation.mjs`, with the `up`
  and `down` SQL of design.md section 1. — DoD:
  - The FK constraint name is looked up in `pg_constraint`, never assumed.
  - `down()` restores the previous schema exactly (compare schema dumps).
  - A header comment cites the 1.7.29 source lines the fence relies on
    (`createVerificationValue` value shape and identifier, `authorizationCodeId`
    through `createUserTokens` and rotation, `handleRefreshTokenGrant`,
    `invalidateRefreshFamily` TODO).
  - There is no cleanup or backfill: any consent or token row aborts the migration.
  - Existing tests that the migration or the new rules break are updated with no
    assertion dropped. Review ran the suite with the full SQL: 25 failures.
    Three come from adding any migration file (`oauth-migration` T1, which runs
    `down` once, and the tests reported as `T8` boot and `T17`); 17 are synthetic
    token rows in the bearer, `-me` and `-progress` suites, which now need a
    consent, a grant row and `authorizationCodeId`; 5 use `skipConsent: true`
    clients, which can no longer get a code. Verifier states that can no longer be
    stored are built with the guard disabled in that test only. Bearer T7(f) calls
    the now blocked `/oauth2/update-consent` and narrows in SQL instead.
    `oauth-migration` `EXPECTED_FKS` and T3-T5 follow the CASCADE change.
  - The PR body records the release preflight (zero rows in the three tables) as a
    precondition of any release. The implementer does not run it against any
    deployed database.
- [ ] 2. Block the provider consent endpoints (depends on nothing). — DoD:
  - `MCP_AUTH_INVARIANTS.blockedAuthPaths` in `server/academy/mcp-auth.mjs` gains `/oauth2/get-consent`, `/oauth2/get-consents`, `/oauth2/update-consent` and `/oauth2/delete-consent`, with a comment.
  - `/oauth2/consent` stays open.
  - The test that pins the blocked list asserts each new path answers the blocked response with the flag on.
  - The flag-off route table and probes (`tests/academy-mcp-auth-on.test.mjs`, `tests/auth-options-fingerprint.test.mjs`) are unchanged, or are regenerated only where the frozen invariants are fingerprinted, with the reason stated in the PR.
- [ ] 3. Route `server/routes/account-connections.mjs` with `createConnectionsRouter({ pool, getSession })` (depends on 1). — DoD:
  - `GET /` and `DELETE /:clientId` behave exactly as in requirements.md "List" and "Revoke": same-origin, rate limit on DELETE, 401, 400, one transaction, one retry on `40P01`/`40001`, 204 in every success case, 500 on failure.
  - The GET item mapper emits exactly `clientId`, `clientName`, `scopes` and `consentedAt`.
  - No input names a user.
  - The JSDoc states the field list and the idempotency contract.
- [ ] 4. Wiring in `server/app.mjs` (depends on 3). — DoD:
  - The connections router is mounted only when `mcpAuthConfig` is set, before `/api/account` and the catch-all.
  - `/api/sign-in-options` adds `connectedApps: true` only when the flag is on.
  - With the flag off the route table printed by `tests/helpers/print-app-routes.mjs` and the `/api/sign-in-options` body are byte-identical to 0.1.106.
- [ ] 5. Client "Connected apps" (depends on 4). — DoD:
  - `client/src/services/connectedApps.ts` (fetch, shape validation, revoke), `client/src/components/ConnectedAppsDialog.vue`, and the menu item in `client/src/components/UserNav.vue`, all as in design.md section 4.
  - No `v-html`, no inline style, no image.
  - States for loading, error with Retry, empty and list.
  - Revoke goes through `ConfirmDialog` and checks `res.ok`.
  - Vitest component tests sit next to the existing ones (`client/src/components/__tests__/`).
- [ ] 6. Test wiring (depends on 1-5). — DoD:
  - The new server test files are appended to the `test:server` list in `package.json`.
  - `playwright.client.config.ts` `testMatch` includes `connected-apps.spec.ts`.
  - `format:check`, `lint`, `typecheck`, the client tests, both Playwright configs and the full `test:server` list pass in CI with a database.
  - The PR body contains the revert matrix below.

## Tests

All server tests use a throwaway DB with every migration applied, the flag on in-process, and synthetic clients seeded server-side with their `oauthClientResource` link, as in `tests/helpers/mcp-oauth-flow.mjs`. "Usable" means `/mcp/me` accepts the access token, or `/api/auth/oauth2/token` with `grant_type=refresh_token` returns 200.

- [ ] T6 (#637, existing). Revocation through `/oauth2/revoke` still gives 401 for
  the access token, and revoking the refresh token kills the grant's access
  tokens, with the new triggers installed.
- [ ] R6. Token storage and fields: after a revoke and a new grant, no stored
  `token` equals a bearer value, and the raw GET body contains no bearer and no
  stored hash. With an injected pool that returns extra columns (a hash, a user
  id), the response still has exactly the four fields.
- [ ] T7. Next-use revocation through Connected apps:
  - Learner A completes a code flow with `offline_access` and holds access token AT1 and refresh token RT1.
  - `DELETE /api/account/connections/<client>` returns 204.
  - Then: AT1 gets 401 at `/mcp/me`; RT1 gets `invalid_grant`; the pair has no rows in `oauthConsent`, `oauthAccessToken` or `oauthRefreshToken`.
  - After A grants the same client again, RT1 and AT1 are **still** refused. This is the B3 revival case.
- [ ] R7d. Orphan sweep: with the guard disabled in this test, seed a refresh row
  of a pair that has no consent; the route's revoke removes it.
- [ ] R7b. B3 through paths other than the route: a direct `DELETE FROM "oauthConsent"` (standing in for the provider's `delete-consent`, which task 2 blocks) and a cascade from `oauthClient` deletion each leave RT1 is refused and the pair's tokens are gone. The same holds for a consent `UPDATE` that drops `academy:progress.read`. An `UPDATE` that only widens scopes keeps the tokens usable.
- [ ] R7c. The four provider consent endpoints return the blocked answer with the flag on.
- [ ] R8b. B4:
  - A direct `DELETE FROM "session"` deletes the access row bound to it, at once. Its next use is 401, with no TTL wait.
  - The `offline_access` refresh token survives with `sessionId` NULL.
  - A refresh yields an access token with `sessionId` NULL that is usable.
  - A real `POST /api/auth/sign-out` behaves the same way: the owner decision is unchanged.
- [ ] T9. Account deletion with OAuth rows: a learner with a consent, AT, RT, a
  pending code, and an unrelated `verification` row with a future `expiresAt` whose
  `value` is not JSON. `DELETE /api/account` returns 200. Every OAuth row of the
  learner and the pending code are gone; AT then gets 401 and RT `invalid_grant`.
  No row of another user is touched, and the non-JSON row remains.
- [ ] R10. Transactionality: an injected pool fails the query whose SQL text
  contains `academy_oauth_revoke_pair`, after the consent `DELETE` has run. The
  answer is 500 `revocation_failed`, and the consent, AT, RT and pending code are
  all still present; the pool client is released as broken.
- [ ] R11. Idempotency:
  - A double revoke gives 204 and 204.
  - Revoking an unknown `clientId` gives 204.
  - Revoking a client that only learner B has connected gives 204, and B's grant is still usable.
  - All three bodies are empty and byte-identical.
  - Two concurrent revokes of the same pair (`Promise.all`) both give 204 and leave no rows.
- [ ] R12. Held requests, through the real provider. The hold pauses the provider's
  statement in the test before it is sent (so it takes no database lock) and the
  test asserts it is paused before acting. For the code exchange hold before the
  session read, the code consume, the refresh insert and the access insert; for the
  refresh before the session read, the rotation update, the refresh insert and the
  access insert. Against each of: revoke; revoke then consent; revoke then a real
  new authorization flow; narrow; narrow then re-widen. In every case nothing is
  issued and no row of the old grant remains. Answers are `400 invalid_grant`, or
  `500` with an empty body when held before the refresh insert.
  - (a) refresh and (b) exchange are the cases above held before the refresh insert.
  - (c) Codes with `%00` in `state` or an extra parameter are never stored: the
    request answers 500, no code and no grant row exists, no user id is logged. A
    and B on one client, each putting the other's id in extra parameters: revoking A
    removes only A's code, B's still exchanges, and unrelated `verification` rows
    are unchanged.
  - (d) Authorize held before the code insert; revoke, then consent to a narrower
    scope; release: no code is stored.
  - (e) Code exchange without `offline_access`, held before the access insert,
    against revoke and against narrowing: no access row, no token.
  - (f) Residual, documented not fixed: authorize held before the code insert,
    revoke, covering consent, release. The test asserts today's outcome (a code is
    issued) and names the residual, so a change of behaviour is noticed.
- [ ] R22. Lock order. Each interleaving is forced by a test-only hold with a bounded
  statement and lock timeout. The test proves the second operation is waiting on a
  lock (from `pg_stat_activity` / `pg_locks`) before releasing, so a run in which
  the two never contend fails. With the fix no operation reports `40P01` and no
  account deletion, client deletion, revoke or sign-out fails. Each revert-matrix
  run shows the actual `40P01` (or the stated outcome), and the PR records the
  SQLSTATE and the HTTP or query outcome of both operations, with and without the
  fix.
  - (a) Account deletion against a token insert held **after** the guard has taken
    its locks (a late `BEFORE INSERT` or an `AFTER INSERT` trigger), and against a
    code insert held the same way.
  - (b) Client deletion against the same two held inserts.
  - (c) A narrowing, and separately a consent delete, held during its cascade,
    against account deletion; and account deletion against client deletion.
  - (d) Revoke, and separately narrowing, against a held sign-out, refresh-family
    delete and code-replay delete: this pins the refresh-first order.
  - (e) Sign-out while a token insert is held: not expected to block; it succeeds
    and no token row names the deleted session. Behaviour check only.
- [ ] R23. Registration: a code is stored only with a covering consent and creates
  one grant row; a rotation chain keeps the same `authorizationCodeId`; a token row
  naming a missing, foreign-user or foreign-client grant is rejected.
- [ ] R24. Flags off: plain sign-in, `%00` in `additionalData`, and state values
  forged to start with the code prefix are stored and behave as before, with no
  grant row; assorted non-code rows are stored untouched.
- [ ] R25. Migration fail-closed: a row in any one of the three tables aborts it,
  unrecorded, row kept, FK still `SET NULL`; a held read on `session` makes it fail
  on `lock_timeout`.
- [ ] R13. CSRF and session, for GET and DELETE:
  - A foreign `Origin` gets 403.
  - `Sec-Fetch-Site: cross-site` gets 403.
  - Missing `Origin` with no session gets 401.
  - Missing `Origin` with a session is accepted, which documents the account-deletion parity.
  - `POST`/`PUT`/`PATCH` with `text/plain`, `application/x-www-form-urlencoded` and `multipart/form-data` get the catch-all 404 and revoke nothing.
  - A malformed `clientId` gets 400.
- [ ] R20. Retry: an injected pool failing once with `40P01` gives 204; failing
  twice gives 500.
- [ ] R21. The DELETE rate limit (30 per 10 minutes), list ordering, one item per
  client for duplicate consents, `Cache-Control: no-store`, "Unnamed app",
  pending-code removal when a client is deleted, a consent `userId` or `clientId`
  change, and the accessible names of the list and buttons.
- [ ] R14. IDOR:
  - A's GET lists only A's connections, with exactly the four fields per item.
  - A's DELETE with B's `clientId`, with B's consent id, or with `?userId=`, `?user_id=` or a JSON body `{"userId":B}` leaves B's grant usable.
  - No B data appears in any response.
- [ ] R15. User isolation: revoking (A, C1) leaves (B, C1) and (A, C2) usable through both access and refresh.
- [ ] R16. Flag off:
  - GET and DELETE on `/api/account/connections` and `/api/account/connections/x` get 404 `{"error":"not_found"}`.
  - `/api/sign-in-options` is byte-identical to the 0.1.106 body.
  - `DELETE /api/account` is unchanged.
  - Security headers on these responses are unchanged.
- [ ] R17. List errors: an injected pool that throws on the GET query gets 500 `connections_unavailable`, never 200 `[]`.
- [ ] R18. Client unit tests (Vitest):
  - Shape validation rejects malformed bodies.
  - The dialog shows the error state, not the empty state, on a failed load.
  - The client name `<img src=x onerror=alert(1)>` renders as literal text.
  - The menu item is absent for a guest, for `connectedApps` absent, and for a failed `/api/sign-in-options`.
- [ ] R19. Playwright (`e2e/connected-apps.spec.ts`, client config, mocked `/api/*`):
  - Open the dialog from the account menu using the keyboard only.
  - The list shows the name, plain-language scopes and the consent time.
  - Disconnect asks for confirmation. Cancel keeps the item, and confirm sends DELETE and removes it.
  - A 500 on DELETE shows an alert and keeps the item.
  - A failed GET shows Retry.
  - The flag off (`/api/sign-in-options` without `connectedApps`) shows no item, and no request to `/api/account/connections` is observed.
  - Focus returns to the trigger on close.

### Revert matrix (in the PR body)

For each negative test, the PR lists the check that was removed and shows the resulting failure (test name plus assertion):

| Check removed | Test that must fail |
|---|---|
| Grant-row check in the token guard | R12 (revoke then consent, new flow, narrow then re-widen) |
| Grant delete in `academy_oauth_revoke_pair` | R12 (same actions) |
| Scope condition in `academy_oauth_lock_consent` | R12d |
| Consent check at code registration | R12d |
| `AFTER DELETE` trigger on the grant table | R12c (orphan code remains) |
| `AFTER DELETE` consent trigger | R7b, T9 (pending code) |
| `AFTER UPDATE` consent trigger | R7b (narrowing) |
| User lock in the guard | R22a |
| Client lock in the guard | R22b |
| `BEFORE DELETE` consent lock on `"user"` | R22c |
| `BEFORE DELETE` consent lock on `"oauthClient"` | R22b, R22c |
| `FOR SHARE` on consent (code insert held late against revoke: grant row without consent) | R22a |
| `FOR SHARE` on consent and grant together (token without grant row) | R22a |
| Refresh-first delete order | R22d |
| Identifier test in the `verification` trigger `WHEN` | R24 |
| Unreadable-value handler (`22P05` instead of `P0001`) | R12c |
| Fail-closed check in the migration | R25 |
| Retry on `40P01`/`40001` | R20 |
| `ON DELETE CASCADE` on `oauthAccessToken.sessionId` | R8b |
| Transaction (statements in autocommit) | R10 |
| Orphan sweep call in the route | R7d |
| `requireSameOrigin` on the router | R13 |
| `WHERE "userId" = $1` in GET or DELETE | R14, R15 |
| Field mapper (spread the row instead) | R6 (extra columns) |
| `res.ok` check in the client | R19 (500 on DELETE) |
| Text rendering (switch to `v-html`) | R18 |
| Flag gate on mount | R16 |
| Consent endpoints in `blockedAuthPaths` | R7c |

`FOR SHARE` on the grant row alone is redundant under the lock order and has no row.

## Rollback

- Revert the PR, or roll the image back to 0.1.106. Both are safe with the migration applied. With the flags off, 0.1.106 never writes the OAuth tables, so those triggers and the CASCADE FK are inert (the `verification` trigger still runs and ignores non-code rows). Its `initDb()` finds no pending migration and boots, as verified for #647.
- To remove the schema objects as well, run the migration's `down()`. It drops every trigger, function and the grant table the migration created and restores `oauthAccessToken.sessionId` to ON DELETE SET NULL. Rows deleted by revocations are not restored; those deletions were revocations by intent. Applying `up` again aborts if token rows exist by then.
- No configuration, GitOps or Vault state is changed by this task, so there is nothing else to undo.
