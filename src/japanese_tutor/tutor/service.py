"""Fixed teaching operations. Only the caller supplies tasks, judgments and follow-ups."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from japanese_tutor.learner.turns import Change, TurnRepository
from japanese_tutor.schemas.learner import Evaluator, EvidenceBatchSet
from japanese_tutor.schemas.turn import (
    ActiveTurn,
    AddHint,
    Attempt,
    Hint,
    Lesson,
    Present,
    Query,
    Review,
    Submit,
    TurnRef,
)
from japanese_tutor.timing import feedback_flushed, phase
from japanese_tutor.tutor.activities import (
    CurriculumChanged,
    add_hint,
    assess_item,
    curriculum_hash,
    present,
    token,
    verify_sources,
)
from japanese_tutor.tutor.context import compact_context, lesson_context
from japanese_tutor.tutor.contracts import display_text, interaction_prompt


def _visible_items(active: ActiveTurn) -> list[dict]:
    return [
        {"prompt": interaction_prompt(a), "hints": [h.text for h in attempt.hints]}
        for a, attempt in zip(active.activity_set.activities, active.attempts, strict=True)
    ]


def _match(active: ActiveTurn | None, ref: TurnRef, frontier: dict) -> ActiveTurn:
    if active is None or active.turn != ref.turn:
        raise ValueError("No matching active turn. Resume before making changes.")
    if active.frontier_id != frontier.get("id"):
        raise ValueError("Frontier changed. Close the stale turn before presenting another.")
    return active


class TutorService:
    def __init__(self, learner_db: Path, curriculum_db: Path):
        self.learner = TurnRepository(learner_db, curriculum_db)
        self.curriculum = self.learner.curriculum

    def start(self, query: Query) -> dict:
        return compact_context(self.learner, self.curriculum, query, start=True)

    def lesson(self, query: Lesson) -> dict:
        return lesson_context(self.learner, self.curriculum, query)

    def lookup(self, query: Query) -> dict:
        return compact_context(self.learner, self.curriculum, query, start=False)

    def open(self, query: Lesson | Query) -> dict:
        """One teaching read. Pending prompts and context share one learner snapshot."""
        protocol = (Path(__file__).resolve().parents[3] / "TUTOR.md").read_text(encoding="utf-8")
        snapshot = self.learner.summary(
            include_review=isinstance(query, Query), pending_view=self._visible
        )
        if isinstance(query, Lesson):
            context = lesson_context(self.learner, self.curriculum, query, snapshot=snapshot)
        else:
            context = compact_context(
                self.learner, self.curriculum, query, start=True, snapshot=snapshot
            )
        return {"protocol": protocol, **context, "active": snapshot.get("pending")}

    def _visible(self, active: ActiveTurn, frontier: dict) -> dict:
        if active.frontier_id != frontier.get("id"):
            return {"turn": active.turn, "stale": True}
        try:
            verify_sources(active, self.curriculum)
        except CurriculumChanged:
            return {"turn": active.turn, "stale": True}
        return {
            "turn": active.turn,
            "defaults": active.defaults.model_dump(exclude_none=True),
            "items": _visible_items(active),
        }

    def _display(self, active: ActiveTurn, replay: bool) -> str:
        if replay:
            verify_sources(active, self.curriculum)
        return display_text(_visible_items(active))

    def resume(self) -> dict:
        active, frontier = self.learner.current()
        return self._visible(active, frontier) if active else {"turn": None}

    def watch(self) -> Iterator[str]:
        """Yield only committed prompts and hints for a standalone learner display."""
        previous = None
        for _ in self.learner.changes():
            view = self.resume()
            key = (view["turn"], view.get("stale"))
            if key != previous:
                previous = key
                yield display_text(view["items"]) if "items" in view else "等待新题…"

    def present(self, request: Present, *, display: bool = False) -> dict:
        def prepare(active, frontier):
            if request.replace is not None:
                if not active or request.replace != active.turn:
                    raise ValueError("No matching active turn to replace")
            elif active:
                raise ValueError("An active turn exists. Resume, submit or close it first.")
            phase("prepare_next")
            return Change(present(request, self.curriculum, frontier))

        return self.learner.transition(request, prepare, render=self._display if display else None)

    def review(self, request: Review) -> dict:
        """Recover internal checks after an actual answer, never for a skipped item."""
        active, frontier = self.learner.current()
        turn = _match(active, request, frontier)
        verify_sources(turn, self.curriculum)
        if len(request.responses) != len(turn.attempts) or not any(request.responses):
            raise ValueError("Provide submitted answers in order and null for skipped items")
        return {
            "criteria": [
                [
                    {"id": c.concept_id, "dim": c.dimension, "check": c.criterion}
                    for c in activity.hidden_rubric
                ]
                if response
                else None
                for activity, response in zip(
                    turn.activity_set.activities, request.responses, strict=True
                )
            ]
        }

    def close(self, request: TurnRef) -> dict:
        def prepare(active, frontier):
            if not active or request.turn != active.turn:
                raise ValueError("No matching active turn")
            return Change(None)

        return self.learner.transition(request, prepare)

    def hint(self, request: AddHint) -> dict:
        def prepare(active, frontier):
            turn = _match(active, request, frontier)
            verify_sources(turn, self.curriculum)
            if request.item > len(turn.attempts):
                raise ValueError("Invalid item number")
            i = request.item - 1
            attempts = list(turn.attempts)
            attempts[i] = add_hint(
                turn.activity_set.activities[i],
                attempts[i],
                Hint(text=request.text, targets=request.targets),
            )
            return Change(turn.model_copy(update={"turn": token(), "attempts": attempts}))

        return self.learner.transition(request, prepare)

    def _evaluate(
        self,
        active: ActiveTurn | None,
        frontier: dict,
        request: Submit,
        on_feedback: Callable[[dict], None] | None = None,
    ) -> Change:
        phase("query")
        turn = _match(active, request, frontier)
        source = verify_sources(turn, self.curriculum)
        phase("assessment")
        group = turn.activity_set
        if len(request.answers) != len(group.activities):
            raise ValueError("Supply one answer per item in order. Use null to skip an item.")
        evaluator = Evaluator(kind="llm", model=request.model, rubric_version="stage6-v1")
        now = datetime.now(UTC)
        batches = []
        retries = []
        attempts = []
        for activity, attempt, answer in zip(
            group.activities, turn.attempts, request.answers, strict=True
        ):
            if answer is None:
                continue
            batch = assess_item(activity, attempt, answer, evaluator, now)
            batches.append(batch)
            if answer.retry:
                following = Attempt(previous=batch.interaction.id, hints=attempt.hints)
                if isinstance(answer.retry, Hint):
                    following = add_hint(activity, following, answer.retry)
                retries.append(activity)
                attempts.append(following)
        if retries and request.next:
            raise ValueError("Use retries or a new set, not both")
        evidence = EvidenceBatchSet(batches=batches) if batches else None
        if on_feedback and evidence:
            # Only the current assessment is ready. The next set and commit can still fail.
            phase("feedback")
            on_feedback({"feedback": [a.feedback if a else None for a in request.answers]})
            feedback_flushed()
        pending = None
        if retries or request.next:
            phase("prepare_next")
        if retries:
            pending = ActiveTurn(
                turn=token(),
                defaults=turn.defaults,
                aliases=turn.aliases,
                frontier_id=turn.frontier_id,
                activity_set=group.model_copy(update={"id": token(), "activities": retries}),
                attempts=attempts,
                curriculum_hash=curriculum_hash(
                    {t.concept_id: source[t.concept_id] for a in retries for t in a.targets}
                ),
            )
        elif request.next:
            spec = request.next
            if isinstance(spec, list):
                spec = Present(items=spec)
            pending = present(spec, self.curriculum, frontier, turn)
        return Change(pending, evidence)

    def assess(self, request: Submit) -> dict:
        """Optional read-only validation. Normal submissions assess and commit in one call."""
        active, frontier = self.learner.current()
        change = self._evaluate(active, frontier, request)
        return {
            "saved": 0,
            "feedback": [a.feedback if a else None for a in request.answers],
            "observations": sum(len(b.evidence) for b in change.batches.batches)
            if change.batches
            else 0,
        }

    def submit(
        self,
        request: Submit,
        *,
        on_feedback: Callable[[dict], None] | None = None,
        display: bool = False,
    ) -> dict:
        def prepare(active, frontier):
            return self._evaluate(active, frontier, request, on_feedback)

        return self.learner.transition(request, prepare, render=self._display if display else None)
