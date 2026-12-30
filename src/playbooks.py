"""What each kind of call needs. Given to the owner's own assistant, which does the asking."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import Field

from .domain import Contract


class Playbook(Contract):
    name: str
    description: str
    they_will_ask: list[str]
    settle_first: list[str]
    usually_shared: list[str] = Field(default_factory=list)  # Profile field names, never a grant.
    on_the_call: str  # The only part the phone agent sees.


@lru_cache
def playbooks() -> dict[str, Playbook]:
    return {path.stem: Playbook.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
            for path in sorted((Path(__file__).parent / "playbooks").glob("*.yaml"))}
