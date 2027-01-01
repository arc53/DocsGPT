"""The research prompts are UTF-8 whatever the locale's default encoding is."""

import builtins
from functools import partial

import docsgpt.agents.research_agent as research_agent


def test_load_prompt_reads_utf8_on_a_gbk_locale(tmp_path, monkeypatch):
    text = "Step query: {step_query} — 回答"
    (tmp_path / "step.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(research_agent, "_PROMPTS_DIR", str(tmp_path))
    # What open() does without an explicit encoding on a Chinese-locale Windows.
    monkeypatch.setattr(research_agent, "open", partial(builtins.open, encoding="gbk"), raising=False)

    assert research_agent._load_prompt("step.txt") == text
