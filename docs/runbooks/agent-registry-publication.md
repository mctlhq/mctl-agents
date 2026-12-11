# Agent registry publication

DevLoopWorkflow pins each agent step to the image the agent registry resolves
(`orchestrator/temporal/activities/registry.py::resolve_agent_release`), which
overrides the CWFT default. This runbook covers how a release reaches the
registry, how a tag that skipped it is detected, and what to do about it.
Tracking issue: mctlhq/mctl-agents#1150 (slice 1 only).

## Why hotfix tags skipped the registry

The only automated writer of the registry is the "Refresh agent registry" step
of `.github/workflows/release-please.yml`, gated on `release_created`. While
`.github/release/hold.json` says `hold: true`, release-please cuts nothing, so a
hand-cut hotfix tag never reaches that step. Hotfix 1.117.5 was deployed to
workers and CWFTs through mctl-gitops while `resolve(issue-investigator,
production)` still returned 1.117.0. Nothing else calls the publisher.

## Paths, authority and failure modes

| Path | Authority | Failure modes |
|---|---|---|
| Release path (`tools/publish_agent_release.py` in the release job) | Vault role `mctl-agents-release`, registry-publisher token (POST-only: it cannot read the registry) | A 409 on a version is accepted without comparing the existing row. Promotion is gated per agent on the mctl-gitops binding. A refusal or failure fails the step. |
| Hand publication and promotion (`mctl_publish_agent_version`, `mctl_promote_agent`) | An admin | No record is left; the check stays red until acknowledged. |
| mctl-gitops deploy of an image (`release-deploy.yaml`, `gitops-bump.yaml`) | mctl-gitops | Moves workers and CWFTs only; the registry is untouched. |

A promotion to the already active version is a no-op and stores no `reason`.

## What the check does

On release, the publisher writes a record to `REGISTRY_RECEIPT_PATH` and the
workflow uploads it to the GitHub Release as `agent-registry-receipt.json`. It
holds `schema`, `tag`, `git_sha`, `environment`, `run_url`, `actor`,
`resolve_verified: false` and per agent `state`, `row` and `prompt_hash`. It
means "the publisher's POSTs were accepted", never that a version is active.
Every promotion sent by the release path carries the tag, SHA, actor and run URL
in its `reason`.

`tools/check_registry_receipts.py` runs every six hours and on manual dispatch
(`.github/workflows/agent-registry-publication.yml`, `main` only, `contents:
read`, no OIDC, no Vault, no mctl-api call). It checks every `X.Y.Z` tag above
the floor in `.github/release/registry-ack.json`, and any other tag starting with
a digit unless its leading `X.Y.Z` is below the floor.

## Verdicts and how to resolve each

| Verdict | Meaning | Resolution |
|---|---|---|
| `reported` | Record complete and matching (green). `refused_unbound` agents are printed as deliberately unbound. | None. |
| `acknowledged` | A reviewed ack entry matches tag and SHA (green). Changes nothing in the registry. | None. |
| `pending` | Bot-authored release under 60 minutes old, record not yet uploaded (green). | Wait; it turns `no_record` after an hour. |
| `no_record` | No release, or a release without the record. A GitHub Release alone is not evidence. | Verify or perform publication and any per-agent promotion under the existing authority, then add an ack entry. |
| `row_unverified` | A version POST returned 409; the existing row was not compared. | Compare the stored row with the tag, then acknowledge. |
| `record_mismatch` | Wrong uploader, schema, tag, SHA, environment, agent set, state or row. | Investigate (a moved tag, a stale record), then re-run publication or acknowledge. |
| `unrecognised_tag` | The tag name is not `X.Y.Z`. | Delete the tag if it is a mistake, otherwise acknowledge. |
| `unobserved` | The listing, an asset, git, the ack file or the floor tag could not be read. Exit 2. | Fix the read and re-run; never treat it as green or as absence. |

To acknowledge, open a reviewed PR adding to `registry-ack.json`:
`{"tag": "...", "sha": "<current tag commit>", "reason": "<what was checked and which agents were deliberately left behind>", "approved_by": "<login>"}`.
The entry matches only that tag at that SHA; a moved tag is red again. Hand
publication, even correct, stays red until acknowledged, because the publisher
cannot read the registry.

The held 1.118.0 release (PR #1003) will, if cut at its current commit, run a
tool that predates the record: the release stays green and the check reports
`no_record` until it is acknowledged. This is intended.

## What slice 1 does not detect

- Whether any version is active: a wrong or stale resolve, a later manual promotion or rollback, or a registry that accepted the POSTs and resolves something else.
- Whether a pre-existing row matches the source (it is only flagged).
- The image: digest, source revision, what CWFTs or workers declare, what a DevLoop ran.
- An image deployed with no `X.Y.Z` git tag here, a new tag numbered at or below the floor, or a deleted tag.
- A forged record: anyone with `contents: write` can upload the asset. This is a detector, not a security boundary.
- The check not running (schedule disabled or delayed); detection latency is up to about six hours and nothing blocks a deploy.

## Rollback

Today `mctl_rollback_agent` returns only to the `from_version` of the latest
promotion and fails when there is none. To roll back the check itself, revert
the PR that added it; uploaded assets are inert.

## Release checklist: four separate facts

Record each separately; none implies another.

1. Deployed image: what the workers and CWFTs in mctl-gitops declare.
2. Published version: a registry version row exists for the tag (the check's `reported` covers only that the POSTs were accepted).
3. Active binding: `resolve(<agent>, production)` returns that version.
4. Executed DevLoop image: a DevLoop started after promotion recorded that version and image.
