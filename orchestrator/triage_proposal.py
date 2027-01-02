"""Filing an incident diagnosis for human triage.

The incident responder reads attacker-influenced text, so it does not get to
write files. It hands its diagnosis to `file_triage_proposal`, and everything
that decides where that text goes and what status it carries is decided here:
the directory, the duplicate check, the four files, and `needs-triage`.

A proposal with a `.status.yaml` is filed and is never touched again. The status
file is written last, so a run that is cut off leaves an unfiled proposal that
the next run completes.
"""
from __future__ import annotations

import os
import re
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
_ID_LINE = re.compile(r"^- ID: (.*)$", re.MULTILINE)
_NOTE_ID = re.compile(r"diagnosis from mctl incident ([A-Za-z0-9._:/-]+)")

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
    """One line of inert text."""
    return " ".join(str(value or "").replace("`", "'").split())[:500]


def _block(value: Any, *, max_lines: int | None = None) -> str:
    """Text safe to put inside a ``` fence: no run of three backticks survives."""
    text = re.sub(r"`{3,}", "'''", str(value or ""))[:_MAX_FIELD]
    lines = text.splitlines()
    return "\n".join(lines[:max_lines] if max_lines else lines)


def slug_base(incident_id: str) -> str:
    """`incident-` plus the last 8 letters and digits: argo-style IDs share a prefix."""
    tail = re.sub(r"[^a-z0-9]", "", incident_id.lower())[-8:]
    if not tail:
        raise TriageError("incident_id has no letters or digits")
    return f"incident-{tail}"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _recorded_id(proposal: Path) -> str | None:
    # The ID is the first `- ID:` line under `## Incident`, above any quoted text.
    match = _ID_LINE.search(_read(proposal / "requirements.md").partition("## Incident")[2])
    if match:
        return match.group(1).strip()
    # A filed proposal that lost its requirements still names the incident here.
    note = _NOTE_ID.search(_read(proposal / ".status.yaml"))
    return note.group(1) if note else None


def _is_filed(proposal: Path) -> bool:
    # lexists: any .status.yaml entry counts, including a broken link.
    return os.path.lexists(proposal / ".status.yaml")


def _proposal_dirs(state_dir: Path) -> list[Path]:
    """Every proposal of every service.

    A directory that cannot be listed raises: skipping it, as a glob would,
    could file a second proposal for an incident that has one.
    """
    found: list[Path] = []
    try:
        services = sorted(os.listdir(state_dir))
    except FileNotFoundError:
        return found  # nothing has been filed yet
    for service in services:
        proposals = state_dir / service / "proposals"
        try:
            names = os.listdir(proposals)
        except (FileNotFoundError, NotADirectoryError):
            continue
        found.extend(proposals / name for name in sorted(names))
    return found


def find_proposal(state_dir: Path, incident_id: str) -> Path | None:
    """This incident's proposal under any service, a filed one first."""
    base = slug_base(incident_id)
    matches = [
        p for p in _proposal_dirs(state_dir)
        if p.name.startswith(base) and _recorded_id(p) == incident_id
    ]
    return next((p for p in matches if _is_filed(p)), matches[0] if matches else None)


def _inside(state_dir: Path, path: Path) -> None:
    if not path.resolve().is_relative_to(state_dir.resolve()):
        raise TriageError("the proposal directory leads outside the state directory")


def _claim_directory(state_dir: Path, target_service: str, incident_id: str) -> Path:
    """Create a directory nobody has yet; an exclusive mkdir settles a race."""
    base = state_dir / target_service / "proposals" / slug_base(incident_id)
    _inside(state_dir, base.parent)
    base.parent.mkdir(parents=True, exist_ok=True)
    candidate, n = base, 1
    while True:
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            n += 1
            candidate = base.with_name(f"{base.name}-{n}")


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


def _replace(path: Path, text: str) -> None:
    """Write through a new file and a rename, so no link is ever written through."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".triage-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _linked_to(state_dir: Path, proposal: Path, names: list[str]) -> bool:
    """Whether another proposal reaches one of these files through a link."""
    # The paths themselves, not where they lead: a write replaces the entry.
    directory = os.path.realpath(proposal)
    targets = {os.path.join(directory, name) for name in names}
    for other in _proposal_dirs(state_dir):
        if not other.is_dir():
            continue
        for name in os.listdir(other):
            link = other / name
            if link.is_symlink() and os.path.realpath(link) in targets:
                return True
    return False


def _write(state_dir: Path, proposal: Path, files: Mapping[str, str], status: str) -> None:
    _inside(state_dir, proposal)
    if _linked_to(state_dir, proposal, [*files, ".status.yaml"]):
        raise TriageError("another proposal links to these files; a human has to look")
    for name, text in files.items():
        _replace(proposal / name, text)
    # The status file appears complete or not at all, and a link refuses to
    # replace one that somebody else wrote in the meantime. A truncated file
    # would mark the proposal as filed for good.
    staged = proposal / ".status.yaml.staged"
    _replace(staged, status)
    try:
        os.link(staged, proposal / ".status.yaml")
    finally:
        staged.unlink(missing_ok=True)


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
        if existing is not None and _is_filed(existing):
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

        # Rendered once before a directory is claimed, so a bad call leaves none.
        _render(args, slug_base(incident_id), incident_id)
        proposal = existing or _claim_directory(self.state_dir, target_service, incident_id)
        files = _render(args, proposal.name, incident_id)
        _write(self.state_dir, proposal, files, _status_yaml(incident_id, now or datetime.now(UTC)))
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
