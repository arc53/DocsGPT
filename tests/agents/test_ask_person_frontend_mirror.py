"""The builder's hand-kept copies of the Ask a Person and tool approval rules agree with the backend's.

The frontend checks a step or the approvals setting before saving, with
constants copied from ``docsgpt/agents/workflows/schemas.py`` (and the
identifier rule in ``workflows/routes.py``). Nothing else connects the copies:
an agent type the backend added but the builder did not (``react``) has
already drifted into a bug. Only the values are compared, not the rules.
"""

import re
from pathlib import Path

import pytest

from docsgpt.agents.unattended_approvals import ASKING_AGENT_TYPES
from docsgpt.agents.workflows.schemas import (
    ASK_FIELD_TYPES,
    ASK_MODES,
    ASK_PERSON_MAX_ANSWERS,
    ASK_PERSON_RESERVED_KEYS,
    ASK_ROLES,
    DEFAULT_WAIT,
    NO_ANSWER_HANDLE,
    WAIT_SECONDS,
    AskPersonNodeConfig,
)
from docsgpt.api.user.workflows.routes import _IDENTIFIER_RE
from docsgpt.guardrails.config import MAX_UNATTENDED_PEOPLE

FRONTEND_AGENTS = Path(__file__).resolve().parents[2] / "frontend/src/agents"
ASK_PERSON_CONFIG = FRONTEND_AGENTS / "workflow/askPersonConfig.ts"
WORKFLOW_TYPES = FRONTEND_AGENTS / "types/workflow.ts"
UNATTENDED_APPROVALS = FRONTEND_AGENTS / "unattendedApprovals.ts"


def _source(path: Path) -> str:
    if not path.exists():
        pytest.skip("frontend sources not present in this checkout")
    return path.read_text(encoding="utf-8")


def _match(source: str, pattern: str, name: str) -> str:
    match = re.search(pattern, source, re.DOTALL)
    assert match, f"{name} not found in the frontend source"
    return match.group(1)


def _strings(text: str) -> set:
    return set(re.findall(r"'([^']*)'", text))


@pytest.mark.unit
def test_the_step_constants_match():
    source = _source(ASK_PERSON_CONFIG)

    assert _match(source, r"export const NO_ANSWER_HANDLE = '([^']+)'", "NO_ANSWER_HANDLE") == NO_ANSWER_HANDLE
    assert int(_match(source, r"export const MAX_ANSWERS = (\d+)", "MAX_ANSWERS")) == ASK_PERSON_MAX_ANSWERS
    assert _match(source, r"export const DEFAULT_WAIT: AskPersonWait = '([^']+)'", "DEFAULT_WAIT") == DEFAULT_WAIT
    wait_options = _strings(_match(source, r"export const WAIT_OPTIONS: AskPersonWait\[\] = \[(.*?)\]", "WAIT_OPTIONS"))
    assert wait_options == set(WAIT_SECONDS)
    field_types = _strings(_match(source, r"export const FIELD_TYPES: AskPersonFieldType\[\] = \[(.*?)\]", "FIELD_TYPES"))
    assert field_types == set(ASK_FIELD_TYPES)
    modes = _strings(_match(source, r"const ASK_MODES: AskPersonAsk\['mode'\]\[\] = \[(.*?)\]", "ASK_MODES"))
    assert modes == set(ASK_MODES)
    reserved = _strings(_match(source, r"export const ASK_PERSON_RESERVED_KEYS = \[(.*?)\]", "ASK_PERSON_RESERVED_KEYS"))
    assert reserved == set(ASK_PERSON_RESERVED_KEYS)
    assert _match(source, r"const IDENTIFIER = /(.+?)/;", "IDENTIFIER") == _IDENTIFIER_RE.pattern


@pytest.mark.unit
def test_a_new_step_has_the_same_default_answers():
    source = _source(ASK_PERSON_CONFIG)
    defaults = _match(source, r"export function createDefaultAskPersonConfig\(.*?answers: \[(.*?)\]", "answers")
    handles = re.findall(r"sourceHandle: '([^']+)'", defaults)

    assert handles == [answer.source_handle for answer in AskPersonNodeConfig().answers]


@pytest.mark.unit
def test_the_step_types_match():
    source = _source(WORKFLOW_TYPES)

    assert _strings(_match(source, r"export type AskPersonWait = ([^;]+);", "AskPersonWait")) == set(WAIT_SECONDS)
    field_types = _strings(_match(source, r"export type AskPersonFieldType = ([^;]+);", "AskPersonFieldType"))
    assert field_types == set(ASK_FIELD_TYPES)
    ask = _match(source, r"export interface AskPersonAsk \{(.*?)\}", "AskPersonAsk")
    assert _strings(_match(ask, r"mode: ([^;]+);", "AskPersonAsk.mode")) == set(ASK_MODES)
    assert _strings(_match(ask, r"role: ([^;]+);", "AskPersonAsk.role")) == set(ASK_ROLES)


@pytest.mark.unit
def test_the_approvals_setting_constants_match():
    source = _source(UNATTENDED_APPROVALS)

    # The frontend's '' is an unset type, which the backend reads as classic.
    agent_types = _strings(_match(source, r"const ASKING_AGENT_TYPES = new Set\(\[(.*?)\]\)", "ASKING_AGENT_TYPES"))
    assert agent_types - {""} == set(ASKING_AGENT_TYPES)
    modes = _strings(_match(source, r"export const UNATTENDED_ASK_MODES: UnattendedAskMode\[\] = \[(.*?)\]", "modes"))
    assert modes == set(ASK_MODES)
    people = int(_match(source, r"export const MAX_UNATTENDED_PEOPLE = (\d+)", "MAX_UNATTENDED_PEOPLE"))
    assert people == MAX_UNATTENDED_PEOPLE
