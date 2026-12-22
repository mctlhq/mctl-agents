"""Metadata shared by the control worker and isolated jobs."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class WriteIntent:
    source_digest: str
    base: int
    content_digest: str


@dataclass(frozen=True)
class ProposalRef:
    source_digest: str
    version: int
    content_digest: str


type Action = Literal["pin", "prepare", "publish", "reconcile"]
