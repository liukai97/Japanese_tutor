"""Small, strict command payloads. Targets and observations are positional within an item."""

from typing import Annotated, Literal

from pydantic import Field

from japanese_tutor.schemas.learner import Dimension, Identifier, Result
from japanese_tutor.schemas.source import Contract
from japanese_tutor.schemas.tutor import (
    ActivityForm,
    ActivitySet,
    PresentationMode,
    ResponseMode,
    TargetRole,
)

Text = Annotated[str, Field(pattern=r"\S", max_length=1000)]
Index = Annotated[int, Field(ge=1, le=50)]


class Query(Contract):
    lessons: list[Identifier] = Field(default_factory=list, max_length=100)
    concepts: list[Identifier] = Field(default_factory=list, max_length=100)
    category: Identifier | None = None
    limit: int = Field(default=8, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10000)
    max_chars: int = Field(default=5000, ge=1000, le=64000)


class Target(Contract):
    id: Identifier
    dim: Dimension
    check: Text
    role: TargetRole = "primary"


class Item(Contract):
    task: str = Field(pattern=r"\S", max_length=8000)
    form: ActivityForm
    targets: list[Target] = Field(min_length=1, max_length=50)
    context: str | None = Field(default=None, pattern=r"\S", max_length=8000)
    choices: list[Text] = Field(default_factory=list, max_length=20)
    notice: Text | None = None
    mode: ResponseMode | None = None
    presentation: PresentationMode = "chat_text"
    transfer: Literal["same_context", "varied_context", "novel_context"] = "varied_context"


Items = Annotated[list[Item], Field(min_length=1, max_length=3)]


class Present(Contract):
    items: Items


class TurnRef(Contract):
    turn: Identifier


class Review(TurnRef):
    """Recover only the criteria for submitted answers after a context interruption."""

    responses: list[Annotated[str, Field(pattern=r"\S", max_length=12000)] | None] = Field(
        min_length=1, max_length=3
    )


class Hint(Contract):
    text: Text
    targets: list[Index] | None = Field(default=None, max_length=50)


class AddHint(TurnRef, Hint):
    item: int = Field(ge=1, le=3)


Outcome = Result | Literal["ok"]


class Mark(Contract):
    result: Outcome
    why: Text | None = None
    errors: dict[Identifier, Text] = Field(default_factory=dict, max_length=20)
    confidence: Literal["sufficient", "insufficient"] = "sufficient"


class Answer(Contract):
    text: str = Field(pattern=r"\S", max_length=12000)
    feedback: str = Field(pattern=r"\S", max_length=4000)
    marks: list[Outcome | Mark | None] = Field(min_length=1, max_length=50)
    retry: bool | Hint = False


class Submit(TurnRef):
    model: str = Field(pattern=r"\S", max_length=200)
    answers: list[Answer | None] = Field(min_length=1, max_length=3)
    next: Items | None = None


class Attempt(Contract):
    previous: Identifier | None = None
    hints: list[Hint] = Field(default_factory=list, max_length=20)


class ActiveTurn(TurnRef):
    """Private, replaceable state. Only the current set survives between CLI calls."""

    frontier_id: Identifier
    activity_set: ActivitySet
    attempts: list[Attempt] = Field(min_length=1, max_length=3)
    curriculum_hash: str
