"""Budgeted teaching reads. The full textbook and evidence APIs remain available."""

import json

from japanese_tutor.curriculum.repository import CurriculumRepository
from japanese_tutor.learner.turns import TurnRepository
from japanese_tutor.schemas.turn import Lesson, Query
from japanese_tutor.tutor.references import resolve_ids, resolve_lesson, short_ids


def _size(data: dict) -> int:
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def _entry(concept: dict) -> dict:
    support = concept["supports"][0]
    ref = support["source"]
    data = concept["data"]
    result = {
        "id": concept["id"],
        "title": concept["title"],
        "category": concept["category"],
        "summary": concept["summary"],
        "source": [ref["document_id"], ref["section_id"], ref["page"]],
        "quote": support["quote"],
    }
    if concept["status"] != "extracted":
        result["status"] = concept["status"]
    if data["kind"] == "lexical":
        notation = data["notation"]
        result.update(
            surface=notation["surface"],
            meaning=data["meaning"],
            pos=data["part_of_speech"],
            reading=notation["reading"]
            if (
                notation["reading_status"] == "observed"
                and notation["reading_scope"] == "whole_word"
            )
            else None,
        )
    elif data["kind"] == "topic":
        result["forms"] = data["forms"]
        result["notes"] = [
            note["text"] for note in data["notes"] if note["text"] != concept["summary"]
        ]
    else:
        result.update({k: v for k, v in data.items() if k != "kind" and v})
    return result


def _concepts(curriculum: CurriculumRepository, frontier: dict, query: Query) -> tuple[list, bool]:
    if query.lesson is not None and not query.concepts:
        raise ValueError("Use lesson with concepts, or lessons for a list of lessons")
    if query.lessons:
        if query.concepts:
            raise ValueError("Query by lessons or by concept IDs")
        if not set(query.lessons) <= set(frontier["allowed_lesson_ids"]):
            raise ValueError("Lesson outside frontier. Use textbook for scope planning.")
        rows = curriculum.get_lesson_concepts(
            query.lessons, query.category, min(query.limit + 1, 100), query.offset
        )
        more = len(rows) > query.limit
        if query.limit == len(rows) == 100 and query.offset < 9901:
            more = bool(
                curriculum.get_lesson_concepts(query.lessons, query.category, 1, query.offset + 100)
            )
    else:
        if query.category:
            raise ValueError("Category filtering requires lessons")
        ids = list(dict.fromkeys(query.concepts or frontier["focus_concept_ids"]))
        lesson = resolve_lesson(query.lesson, frontier) if query.lesson is not None else None
        resolved, _ = resolve_ids(ids, curriculum, frontier, lesson)
        ids = list(dict.fromkeys(resolved.values()))
        page = ids[query.offset : query.offset + query.limit]
        rows = curriculum.get_concepts(page) if page else []
        if any(c["lesson_id"] not in frontier["allowed_lesson_ids"] for c in rows):
            raise ValueError("Concept outside frontier")
        more = query.offset + query.limit < len(ids)
    return rows[: query.limit], more


def lesson_context(
    learner: TurnRepository,
    curriculum: CurriculumRepository,
    query: Lesson,
    *,
    snapshot: dict | None = None,
) -> dict:
    """Return one lesson, including every page, without unrelated review candidates."""
    if snapshot is None:
        snapshot = learner.summary(include_review=False)
    frontier = snapshot["frontier"]
    lesson = resolve_lesson(query.lesson, frontier)
    rows = []
    while True:
        page = curriculum.get_lesson_concepts([lesson], limit=100, offset=len(rows))
        rows.extend(page)
        if len(page) < 100:
            break
    aliases = short_ids([row["id"] for row in rows])
    sources = {}
    core, vocabulary = [], []
    state = {}
    for row in rows:
        if row["category"] == "lexical" and not query.vocabulary:
            continue
        key = aliases[row["id"]]
        if row["id"] in snapshot["by_concept"]:
            state[key] = snapshot["by_concept"][row["id"]]
        entry = _entry(row)
        source = tuple(entry["source"])
        ref = sources.setdefault(source, len(sources))
        if row["category"] == "lexical":
            word = [key, entry["surface"], entry["reading"], entry["meaning"], entry["pos"], ref]
            if "status" in entry:
                word.append(entry["status"])
            vocabulary.append(word)
        else:
            core.append({**entry, "id": key, "source": ref})
    result = {
        "lesson": lesson,
        "frontier": frontier,
        "focus": [aliases[k] for k in frontier["focus_concept_ids"] if k in aliases],
        "active": snapshot["active"],
        "profile": snapshot["profile"],
        "recent": snapshot["recent"],
        "core": core,
        "state": state,
        "sources": [list(source) for source in sources],
    }
    if query.vocabulary:
        result["vocabulary"] = vocabulary
    return result


def compact_context(
    learner: TurnRepository,
    curriculum: CurriculumRepository,
    query: Query,
    *,
    start: bool,
    snapshot: dict | None = None,
) -> dict:
    if snapshot is None:
        snapshot = learner.summary(include_history=start)
    frontier = snapshot["frontier"]
    rows, more = _concepts(curriculum, frontier, query)
    result = {"concepts": [], "offset_next": None}
    if start:
        result.update(
            frontier=frontier,
            active=snapshot["active"],
            review=[],
            recent=[],
            omitted={"review": snapshot["review_count"], "recent": len(snapshot["recent"])},
        )
        if _size(result) > query.max_chars:
            raise ValueError("Budget cannot fit complete frontier. Increase max_chars.")
        if snapshot["profile"]:
            result["profile"] = snapshot["profile"]
            if _size(result) > query.max_chars - 20:
                del result["profile"]
                result["profile_omitted"] = True

    def append(key, value):
        result[key].append(value)
        if _size(result) > query.max_chars - 12:
            result[key].pop()
            return False
        return True

    if start:
        for value in snapshot["recent"]:
            if not append("recent", value):
                break
            result["omitted"]["recent"] -= 1
        for value in snapshot["review"][:3]:
            if _size(result) > query.max_chars // 2 or not append("review", value):
                break
            result["omitted"]["review"] -= 1

    if rows:
        states = snapshot["by_concept"]
        for row in rows:
            entry = _entry(row)
            if row["id"] in states:
                entry["state"] = states[row["id"]]
            if not append("concepts", entry):
                more = True
                break
        if not start and not result["concepts"]:
            raise ValueError("Budget cannot fit first concept. Increase max_chars.")
    if more:
        result["offset_next"] = query.offset + len(result["concepts"])
    if start:
        for value in snapshot["review"][len(result["review"]) : 6]:
            if not append("review", value):
                break
            result["omitted"]["review"] -= 1
    if _size(result) > query.max_chars:
        raise ValueError("Budget cannot fit context metadata. Increase max_chars.")
    return result
