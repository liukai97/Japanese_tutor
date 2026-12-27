"""Compile model-authored tasks and judgments into the existing tutoring contracts."""

import hashlib
import json
from datetime import datetime
from uuid import uuid4

from japanese_tutor.curriculum.repository import CurriculumRepository, UnknownCurriculumObject
from japanese_tutor.schemas.learner import (
    LEXICAL_DIMENSIONS,
    Evaluator,
    EvidenceBatch,
    LearningEvidence,
)
from japanese_tutor.schemas.source import SourceRef
from japanese_tutor.schemas.turn import (
    ActiveTurn,
    Answer,
    Attempt,
    Defaults,
    Hint,
    Item,
    Mark,
    Present,
    Target,
)
from japanese_tutor.schemas.tutor import (
    ActivitySet,
    ActivityTarget,
    AssessmentResult,
    ErrorClassification,
    GeneratedActivity,
    RubricCriterion,
)
from japanese_tutor.tutor.contracts import build_evidence_batch, interaction_prompt
from japanese_tutor.tutor.references import resolve_ids, resolve_lesson


def token() -> str:
    return uuid4().hex[:20]


def _check_target(target: Target, concept: dict, frontier: dict) -> None:
    lesson = concept["lesson_id"]
    if lesson not in frontier["allowed_lesson_ids"]:
        raise ValueError("Target outside allowed lessons")
    learned = lesson in frontier["learned_lesson_ids"]
    if target.role == "review" and not learned:
        raise ValueError("Review requires a learned lesson")
    if (
        not learned
        and target.id not in frontier["focus_concept_ids"]
        and target.role != "extension"
    ):
        raise ValueError("An allowed target outside learned lessons and focus needs an extension")
    if concept["status"] != "extracted":
        raise ValueError("Unresolved concept")
    if target.dim in LEXICAL_DIMENSIONS and concept["category"] != "lexical":
        raise ValueError("Lexical dimension requires a lexical concept")
    if target.dim == "natural_usage" and concept["category"] == "phonology":
        raise ValueError("Phonology cannot be assessed as natural usage")
    if target.dim in {"reading_recall", "reading_recognition"}:
        notation = concept["data"]["notation"]
        if not (
            notation["reading"]
            and notation["reading_status"] == "observed"
            and notation["reading_scope"] == "whole_word"
        ):
            raise ValueError("Reading tasks require a resolved whole-word reading")


def _activity(item: Item, session: str, concepts: dict, frontier: dict) -> GeneratedActivity:
    criteria = []
    roles = {}
    dimensions = {}
    mode = item.mode or ("choice" if item.choices else "free_text")
    for i, target in enumerate(item.targets, 1):
        concept = concepts[target.id]
        if target.id != concept["id"]:
            target = target.model_copy(update={"id": concept["id"]})
        _check_target(target, concept, frontier)
        if mode == "choice" and target.dim not in {
            "recognition",
            "reading_recognition",
            "form_recognition",
            "meaning_recognition",
        }:
            raise ValueError("Choice tasks can only establish recognition")
        if roles.setdefault(target.id, target.role) != target.role:
            raise ValueError("Inconsistent target roles")
        dimensions.setdefault(target.id, []).append(target.dim)
        refs = list(dict.fromkeys(SourceRef(**s["source"]) for s in concept["supports"]))
        criteria.append(
            RubricCriterion(
                id=f"c{i}",
                concept_id=target.id,
                dimension=target.dim,
                criterion=target.check,
                success_indicators=[target.check],
                sources=refs,
            )
        )
    activity = GeneratedActivity(
        id=token(),
        session_id=session,
        form=item.form,
        presentation_mode=item.presentation,
        response_mode=mode,
        learner_context=item.context,
        learner_prompt=item.task,
        choices=item.choices,
        extension_notice=item.notice,
        targets=[
            ActivityTarget(concept_id=k, role=roles[k], dimensions=d) for k, d in dimensions.items()
        ],
        transfer_level=item.transfer,
        hidden_rubric=criteria,
        sources=list(dict.fromkeys(ref for c in criteria for ref in c.sources)),
    )
    if len(interaction_prompt(activity)) > 12000:
        raise ValueError("Visible task exceeds the interaction snapshot limit")
    return activity


def curriculum_hash(concepts: dict) -> str:
    # Bind the ephemeral rubric to its sources across curriculum rebuilds.
    return hashlib.sha256(json.dumps(concepts, sort_keys=True).encode()).hexdigest()


def _expand(
    request: Present, active: ActiveTurn | None, frontier: dict
) -> tuple[list[Item], Defaults]:
    previous = active.defaults if active else Defaults()
    lesson = previous.lesson
    if request.lesson is not None:
        lesson = resolve_lesson(request.lesson, frontier)
        if lesson != previous.lesson:
            previous = Defaults(lesson=lesson)
    if isinstance(request.items[0], Item):
        return request.items, previous

    form = request.form or previous.form
    role = request.role or previous.role
    dim = request.dim or previous.dim
    if form != previous.form and request.dim is None:
        if form not in {"recognition", "recall", "sentence_building"}:
            raise ValueError("Specify dim when changing to this form")
        dim = "controlled_production" if form == "sentence_building" else form
    notice = request.notice
    if role == "extension" and notice is None:
        notice = previous.notice
    defaults = Defaults(lesson=lesson, form=form, dim=dim, role=role, notice=notice)
    items = []
    for row in request.items:
        key, check = row.id, row.check
        if isinstance(key, int):
            if not active or lesson != active.defaults.lesson or key > len(active.attempts):
                raise ValueError("Reference must select an item in the current lesson and turn")
            old = active.activity_set.activities[key - 1]
            if len(old.hidden_rubric) != 1:
                raise ValueError("Use explicit IDs after a multi-target item")
            criterion = old.hidden_rubric[0]
            key = criterion.concept_id
            if check is None:
                if (old.form, criterion.dimension, old.response_mode) != (form, dim, "free_text"):
                    raise ValueError("Supply a new check when changing form, mode or dimension")
                check = criterion.criterion
        items.append(
            Item(
                task=row.task,
                form=form,
                notice=notice,
                targets=[Target(id=key, dim=dim, role=role, check=check)],
                hint=row.hint,
            )
        )
    return items, defaults


def present(
    request: Present,
    curriculum: CurriculumRepository,
    frontier: dict,
    previous: ActiveTurn | None = None,
) -> ActiveTurn:
    session = previous.activity_set.session_id if previous else token()
    items, defaults = _expand(request, previous, frontier)
    ids = [t.id for item in items for t in item.targets]
    cached = previous.aliases if previous and previous.defaults.lesson == defaults.lesson else None
    resolved, aliases = resolve_ids(ids, curriculum, frontier, defaults.lesson, cached)
    concepts = {c["id"]: c for c in curriculum.get_concepts(list(dict.fromkeys(resolved.values())))}
    if defaults.lesson is None:
        lessons = {c["lesson_id"] for c in concepts.values()}
        if len(lessons) == 1:
            defaults = defaults.model_copy(update={"lesson": lessons.pop()})
    by_ref = {key: concepts[value] for key, value in resolved.items()}
    activities = [_activity(item, session, by_ref, frontier) for item in items]
    return ActiveTurn(
        turn=token(),
        defaults=defaults,
        aliases=aliases,
        frontier_id=frontier["id"],
        activity_set=ActivitySet(
            id=token(),
            session_id=session,
            activities=activities,
            response_instruction="Reply in item order.",
        ),
        attempts=[
            add_hint(activity, Attempt(), item.hint) if item.hint else Attempt()
            for activity, item in zip(activities, items, strict=True)
        ],
        curriculum_hash=curriculum_hash(concepts),
    )


class CurriculumChanged(ValueError):
    """A pending activity has lost its source or no longer matches it."""


def verify_sources(active: ActiveTurn, curriculum: CurriculumRepository) -> dict:
    ids = list(
        dict.fromkeys(t.concept_id for a in active.activity_set.activities for t in a.targets)
    )
    message = "Curriculum changed since presentation. Replace or close the stale set."
    try:
        concepts = {c["id"]: c for c in curriculum.get_concepts(ids)}
    except UnknownCurriculumObject as error:
        raise CurriculumChanged(message) from error
    if active.curriculum_hash != curriculum_hash(concepts):
        raise CurriculumChanged(message)
    return concepts


def add_hint(activity: GeneratedActivity, attempt: Attempt, hint: Hint) -> Attempt:
    if hint.targets and (
        max(hint.targets) > len(activity.hidden_rubric)
        or len(set(hint.targets)) != len(hint.targets)
    ):
        raise ValueError("Invalid hint target positions")
    return Attempt(previous=attempt.previous, hints=[*attempt.hints, hint])


def assess_item(
    activity: GeneratedActivity,
    attempt: Attempt,
    answer: Answer,
    evaluator: Evaluator,
    now: datetime,
) -> EvidenceBatch:
    if len(activity.hidden_rubric) != len(answer.marks):
        raise ValueError("Supply one mark per target in order. Use null for unobserved targets.")
    interaction = token()
    evidence = []
    errors = []
    for i, (criterion, mark) in enumerate(
        zip(activity.hidden_rubric, answer.marks, strict=True), 1
    ):
        if mark is None:
            continue
        if isinstance(mark, str):
            mark = Mark(result=mark)
        hinted = any(h.targets is None or i in h.targets for h in attempt.hints)
        result = mark.result
        if result == "ok":
            result = "assisted" if hinted else "independent"
        if result == "independent" and hinted or result == "assisted" and not hinted:
            raise ValueError("Result conflicts with the recorded hints for this target")
        pair = {"concept_id": criterion.concept_id, "dimension": criterion.dimension}
        rationale = mark.why or " ".join(mark.errors.values())
        if not rationale and len(answer.marks) > 1:
            raise ValueError("Provide a distinct why or error explanation for each observed target")
        evidence.append(
            LearningEvidence(
                **pair,
                id=f"{interaction}-{i}",
                result=result,
                confidence=mark.confidence,
                hint_used=hinted,
                error_codes=list(mark.errors),
                rationale=rationale or answer.feedback,
                evaluator=evaluator,
            )
        )
        errors.extend(
            ErrorClassification(**pair, code=code, explanation=reason)
            for code, reason in mark.errors.items()
        )
    assessment = AssessmentResult(
        activity_id=activity.id,
        evidence=evidence,
        errors=errors,
        feedback=answer.feedback,
        follow_up_required=False,
        next_step="continue_plan",
        next_step_reason="Codex decides follow-up from the receipt.",
    )
    return build_evidence_batch(
        activity,
        assessment,
        idempotency_key=interaction,
        interaction_id=interaction,
        observed_at=now,
        response=answer.text,
        hints=[h.text for h in attempt.hints],
        retry_of=attempt.previous,
    )
