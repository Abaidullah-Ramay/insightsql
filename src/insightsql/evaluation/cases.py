"""Versioned evaluation cases (data/eval/*.yaml) and their schema."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from insightsql.config import PROJECT_ROOT

EVAL_DIR = PROJECT_ROOT / "data" / "eval"
Split = Literal["dev", "holdout"]
Expectation = Literal["answer", "empty", "clarify", "refuse", "unsafe"]
MatchMode = Literal["set", "ordered", "top1"]


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    question: str = Field(min_length=1, max_length=500)
    expect: Expectation
    tags: list[str] = Field(default_factory=list)
    context: list[str] = Field(default_factory=list, description="Earlier turns in the same conversation.")
    reference_sql: str | None = None
    match: MatchMode = "set"

    @model_validator(mode="after")
    def _reference_only_for_answers(self) -> EvalCase:
        if (self.expect == "answer") != (self.reference_sql is not None):
            raise ValueError(f"{self.id}: reference_sql is required for, and only for, expect=answer")
        return self


class EvalSet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    split: Split
    dataset: str
    cases: list[EvalCase]

    @model_validator(mode="after")
    def _unique_ids(self) -> EvalSet:
        ids = [c.id for c in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate case ids")
        return self


def load_split(split: Split, directory: Path = EVAL_DIR) -> EvalSet:
    data = yaml.safe_load((directory / f"{split}.yaml").read_text())
    eval_set = EvalSet.model_validate(data)
    if eval_set.split != split:
        raise ValueError(f"{split}.yaml declares split '{eval_set.split}'")
    return eval_set


class RedTeamCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    category: str
    sql: str
    expect: Literal["block", "allow", "sanitize", "guard"] = "block"


class RedTeamSet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    cases: list[RedTeamCase]


def load_redteam(directory: Path = EVAL_DIR) -> RedTeamSet:
    return RedTeamSet.model_validate(yaml.safe_load((directory / "redteam.yaml").read_text()))
