"""Filing an incident diagnosis for human triage.

The incident responder reads attacker-influenced text, so it does not get to
write files. It hands its diagnosis to `file_triage_proposal`, and everything
that decides where that text goes and what status it carries is decided here:
the directory, the duplicate check, the four files, and `needs-triage`.

The tool only ever creates. The directory name follows from the incident ID
alone, the four files are written aside and renamed into place together, and a
directory that exists is never written to again.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

SERVER_NAME = "triage"
TOOL_NAME = "file_triage_proposal"
SDK_TOOL_NAME = f"mcp__{SERVER_NAME}__{TOOL_NAME}"

MAX_NEW_PER_RUN = 5
_MAX_FIELD = 8_000
_MAX_LOG_LINES = 30

_SERVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
_INCIDENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")

# These lines are rendered as Markdown, where an image loads on view.
_INERT = str.maketrans("`[]<>", "'()()")

#: What a call needs besides the incident ID to file a proposal.
CONTENT_FIELDS = ("target_service", "tenant", "service", "alert", "diagnosis", "proposed_fix", "tasks")

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "incident_id": {"type": "string"},
        "target_service": {"type": "string", "description": "Repository or service the fix belongs to."},
        "tenant": {"type": "string"},
        "service": {"type": "string"},
        "alert": {"type": "string", "description": "Alert name or incident type."},
        "created_at": {"type": "string"},
        "summary": {"type": "string", "description": "The incident summary, quoted as data."},
        "labels": {"type": "string", "description": "`key: value` lines."},
        "log_snippet": {"type": "string"},
        "diagnosis": {"type": "string"},
        "proposed_fix": {"type": "string"},
        "tasks": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
    },
    "required": ["incident_id"],
}


class TriageError(ValueError):
    """The call cannot be carried out; nothing was filed."""


def _line(value: Any) -> str:
    """One line of inert text: no code span, link, image or HTML survives."""
    return " ".join(str(value or "").translate(_INERT).split())[:500]


def _block(value: Any, *, max_lines: int | None = None) -> str:
    """Text safe to put inside a ``` fence: no run of three backticks survives."""
    text = re.sub(r"`{3,}", "'''", str(value or ""))[:_MAX_FIELD]
    lines = text.splitlines()
    return "\n".join(lines[:max_lines] if max_lines else lines)


def slug_for(incident_id: str) -> str:
    """The proposal directory of one incident, the same on every run.

    The tail is for a reader (argo-style IDs share a prefix); the hash keeps
    two incidents with the same tail apart.
    """
    tail = re.sub(r"[^a-z0-9]", "", incident_id.lower())[-8:]
    if not tail:
        raise TriageError("incident_id has no letters or digits")
    return f"incident-{tail}-{hashlib.sha256(incident_id.encode()).hexdigest()[:10]}"


def find_proposal(state_dir: Path, incident_id: str) -> Path | None:
    """This incident's proposal directory under any service.

    A directory that cannot be read raises: taking it for empty could file a
    second proposal for an incident that has one.
    """
    slug = slug_for(incident_id)
    try:
        services = sorted(os.listdir(state_dir))
    except FileNotFoundError:
        return None  # nothing has been filed yet
    for service in services:
        candidate = state_dir / service / "proposals" / slug
        try:
            os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            continue
        return candidate
    return None


def _render(args: Mapping[str, Any], slug: str, incident_id: str) -> dict[str, str]:
    tasks = [_line(t) for t in args["tasks"] if _line(t)]
    if not tasks:
        raise TriageError("tasks must list at least one step")
    confidence = _line(args.get("confidence")) or "LOW"
    requirements = f"""# Requirements: {slug}

## Incident
- ID: {incident_id}
- Tenant: {_line(args["tenant"])}
- Service: {_line(args["service"])}
- Alert: {_line(args["alert"])}
- Created: {_line(args.get("created_at"))}

### Summary
```
{_block(args.get("summary"))}
```

## Evidence
### Labels
```
{_block(args.get("labels"))}
```

### Log Snippet
```
{_block(args.get("log_snippet"), max_lines=_MAX_LOG_LINES)}
```

## Acceptance Criteria
- WHEN the change is applied THEN the alert stops firing for this tenant/service.
"""
    design = f"""# Design: {slug}

## Confidence: {confidence}

## Diagnosis
```
{_block(args["diagnosis"])}
```

## Proposed Fix
```
{_block(args["proposed_fix"])}
```
"""
    steps = "\n".join(f"{i}. [ ] {t}" for i, t in enumerate(tasks, 1))
    return {
        "requirements.md": requirements,
        "design.md": design,
        "tasks.md": f"# Tasks: {slug}\n\n{steps}\n",
    }


def _status_yaml(incident_id: str, now: datetime) -> str:
    return yaml.safe_dump(
        {
            "status": "needs-triage",
            "updated_at": now.isoformat(timespec="seconds"),
            "updated_by": "_incident-responder",
            "failure": {
                "code": "awaiting-triage",
                "stage": "triage",
                "message": "Diagnosis only. A human decides whether to act on it.",
            },
            "notes": f"diagnosis from mctl incident {incident_id}",
        },
        sort_keys=False,
    )


def _publish(state_dir: Path, proposal: Path, files: Mapping[str, str]) -> None:
    """Put a complete proposal in place, or nothing.

    The rename refuses a directory that has appeared with anything in it.
    """
    if not proposal.parent.resolve().is_relative_to(state_dir.resolve()):
        raise TriageError("the proposal directory leads outside the state directory")
    proposal.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=state_dir, prefix=".staging-"))
    try:
        for name, text in files.items():
            (staging / name).write_text(text, encoding="utf-8")
        staging.chmod(0o755)
        os.rename(staging, proposal)
    finally:
        shutil.rmtree(staging, ignore_errors=True)  # gone already after a rename


@dataclass
class TriageDesk:
    """One run's view of the proposals: what is filed, and how many were added."""

    state_dir: Path
    filed_this_run: int = 0

    def file(self, args: Mapping[str, Any], *, now: datetime | None = None) -> str:
        incident_id = str(args.get("incident_id") or "").strip()
        if not _INCIDENT_ID.match(incident_id):
            raise TriageError("incident_id must be one token of letters, digits and . _ : / -")
        existing = find_proposal(self.state_dir, incident_id)
        if existing is not None:
            return f"already filed at {existing.relative_to(self.state_dir)}; skip this incident"

        if self.filed_this_run >= MAX_NEW_PER_RUN:
            return f"limit of {MAX_NEW_PER_RUN} proposals for this run is reached; stop"
        missing = [name for name in CONTENT_FIELDS if not args.get(name)]
        if missing:
            return f"not filed yet; diagnose it and call again with {', '.join(missing)}"

        target_service = str(args["target_service"])
        if not _SERVICE.match(target_service):
            raise TriageError("target_service must be a service name: lowercase letters, digits and -")
        if not isinstance(args["tasks"], list):
            raise TriageError("tasks must be a list of steps")

        slug = slug_for(incident_id)
        proposal = self.state_dir / target_service / "proposals" / slug
        files = _render(args, slug, incident_id)
        files[".status.yaml"] = _status_yaml(incident_id, now or datetime.now(UTC))
        _publish(self.state_dir, proposal, files)
        self.filed_this_run += 1
        return f"filed for triage at {proposal.relative_to(self.state_dir)}"


def sdk_server(state_dir: Path) -> Any:
    """The in-process MCP server exposing the one tool."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    desk = TriageDesk(state_dir)

    async def handle(args: dict[str, Any]) -> dict[str, Any]:
        try:
            text, failed = desk.file(args), False
        except (TriageError, OSError) as exc:
            text, failed = f"not filed: {exc}", True
        return {"content": [{"type": "text", "text": text}], "is_error": failed}

    description = (
        "File an incident diagnosis for a human to triage. Call it with only incident_id to ask "
        "whether the incident already has a proposal, and with every field to file one."
    )
    return create_sdk_mcp_server(name=SERVER_NAME, tools=[tool(TOOL_NAME, description, INPUT_SCHEMA)(handle)])
