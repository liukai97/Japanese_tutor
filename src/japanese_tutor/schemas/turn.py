"""Small, strict command payloads. Targets and observations are positional within an item."""

from typing import Annotated, Literal, Self, get_args

from pydantic import Field, field_validator, model_validator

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
LessonRef = Identifier | Annotated[int, Field(ge=1, le=9999)]


class Lesson(Contract):
    lesson: LessonRef
    vocabulary: bool = True


class Query(Contract):
    lessons: list[Identifier] = Field(default_factory=list, max_length=100)
    concepts: list[Identifier] = Field(default_factory=list, max_length=100)
    lesson: LessonRef | None = None  # Disambiguate short IDs in a concept lookup.
    category: Identifier | None = None
    limit: int = Field(default=8, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10000)
    max_chars: int = Field(default=5000, ge=1000, le=64000)


class Target(Contract):
    id: Identifier
    dim: Dimension
    check: Text
    role: TargetRole = "primary"


class Hint(Contract):
    text: Text
    targets: list[Index] | None = Field(default=None, max_length=50)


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
    hint: Hint | None = Field(default=None, exclude_if=lambda v: v is None)


class ShortItem(Contract):
    # An integer explicitly references a single target in the preceding set.
    id: Identifier | Annotated[int, Field(ge=1, le=3)]
    task: str = Field(pattern=r"\S", max_length=8000)
    check: Text | None = None
    hint: Hint | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="before")
    @classmethod
    def unpack(cls, value):
        if isinstance(value, list) and 2 <= len(value) <= 4:
            row = dict(zip(("id", "task", "check", "hint"), value, strict=False))
            if isinstance(row.get("hint"), str):
                row["hint"] = {"text": row["hint"]}
            return row
        return value

    @model_validator(mode="after")
    def require_check(self) -> Self:
        if self.check is None and not isinstance(self.id, int):
            raise ValueError("A new concept requires an explicit check")
        return self


Items = Annotated[list[Item], Field(min_length=1, max_length=3)]
ShortItems = Annotated[list[ShortItem], Field(min_length=1, max_length=3)]


class Defaults(Contract):
    """Shared session settings. Reusing an individual criterion needs an explicit reference."""

    lesson: Identifier | None = None
    form: ActivityForm = "sentence_building"
    dim: Dimension = "controlled_production"
    role: TargetRole = "primary"
    notice: Text | None = None


class Present(Contract):
    items: Items | ShortItems
    replace: Identifier | None = Field(default=None, exclude_if=lambda v: v is None)
    lesson: LessonRef | None = Field(default=None, exclude_if=lambda v: v is None)
    form: ActivityForm | None = Field(default=None, exclude_if=lambda v: v is None)
    dim: Dimension | None = Field(default=None, exclude_if=lambda v: v is None)
    role: TargetRole | None = Field(default=None, exclude_if=lambda v: v is None)
    notice: Text | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="before")
    @classmethod
    def shorthand(cls, value):
        if not isinstance(value, dict):
            return value
        data = dict(value)
        forms = data.keys() & set(get_args(ActivityForm))
        if forms:
            if len(forms) != 1 or "items" in data or "form" in data:
                raise ValueError("Supply exactly one activity form and item list")
            form = forms.pop()
            data.update(form=form, items=data.pop(form))
        if "extension" in data:
            if type(data["extension"]) is not bool or "role" in data:
                raise ValueError("Use a boolean extension or an explicit role")
            data["role"] = "extension" if data.pop("extension") else "primary"
        return data

    @model_validator(mode="after")
    def shared_fields(self) -> Self:
        if isinstance(self.items[0], Item) and any((self.form, self.dim, self.role, self.notice)):
            raise ValueError("Use shared fields only with single-target shorthand")
        return self


class TurnRef(Contract):
    turn: Identifier


class Review(TurnRef):
    """Recover only the criteria for submitted answers after a context interruption."""

    responses: list[Annotated[str, Field(pattern=r"\S", max_length=12000)] | None] = Field(
        min_length=1, max_length=3
    )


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

    @model_validator(mode="before")
    @classmethod
    def unpack(cls, value):
        if not isinstance(value, list):
            return value
        if len(value) == 2 and value[1] == "ok":
            return {"text": value[0], "feedback": "正确。", "marks": ["ok"]}
        if len(value) == 4 and value[1] in ("partial", "unsuccessful"):
            text, result, code, reason = value
            if not isinstance(code, str):
                raise ValueError("Expected an error code")
            mark = {"result": result, "errors": {code: reason}}
            return {"text": text, "feedback": reason, "marks": [mark]}
        if len(value) == 3:
            return {"text": value[0], "feedback": value[1], "marks": [value[2]]}
        return value


class Submit(TurnRef):
    model: str = Field(pattern=r"\S", max_length=200)
    answers: list[Answer | None] = Field(min_length=1, max_length=3)
    next: Items | Present | None = None

    @field_validator("next", mode="before")
    @classmethod
    def compact_next(cls, value):
        if isinstance(value, list) and value and isinstance(value[0], list):
            return {"items": value}
        return value

    @field_validator("next")
    @classmethod
    def no_replace(cls, value):
        if isinstance(value, Present) and value.replace is not None:
            raise ValueError("replace is only valid on present")
        return value


class Attempt(Contract):
    previous: Identifier | None = None
    hints: list[Hint] = Field(default_factory=list, max_length=20)


class ActiveTurn(TurnRef):
    """Private, replaceable state. Only the current set survives between CLI calls."""

    frontier_id: Identifier
    activity_set: ActivitySet
    attempts: list[Attempt] = Field(min_length=1, max_length=3)
    curriculum_hash: str
    defaults: Defaults = Field(default_factory=Defaults)
    aliases: dict[Identifier, Identifier] = Field(default_factory=dict)
