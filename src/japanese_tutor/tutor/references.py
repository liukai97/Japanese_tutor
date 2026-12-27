"""Short references are scoped views of canonical curriculum identities."""

import hashlib
import re
from collections import Counter

from japanese_tutor.curriculum.repository import CurriculumRepository
from japanese_tutor.schemas.turn import LessonRef


def resolve_lesson(ref: LessonRef, frontier: dict) -> str:
    allowed = frontier["allowed_lesson_ids"]
    if ref in allowed:
        return ref
    if re.fullmatch(r"[0-9]{1,4}", str(ref)):
        matches = [key for key in allowed if key.endswith(f":L{int(ref):02d}")]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValueError("Ambiguous lesson number. Specify a full lesson ID.")
    raise ValueError("Lesson outside frontier. Use textbook for scope planning.")


def short_ids(ids: list[str]) -> dict[str, str]:
    # Older imports may predate the eight-character object_id suffix.
    aliases = {}
    for key in ids:
        suffix = key.rsplit("-", 1)[-1]
        aliases[key] = (
            suffix
            if re.fullmatch("[a-f0-9]{8}", suffix)
            else hashlib.sha256(key.encode()).hexdigest()[:8]
        )
    counts = Counter(aliases.values())
    return {key: alias if counts[alias] == 1 else key for key, alias in aliases.items()}


def resolve_ids(
    ids: list[str],
    curriculum: CurriculumRepository,
    frontier: dict,
    lesson: str | None,
    aliases: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Keep only a single lesson's short-to-full ID map in the active draft."""
    result = {key: key for key in ids}
    short = [key for key in result if re.fullmatch("[a-f0-9]{8}", key)]
    aliases = aliases or {}
    if short:
        if not aliases:
            scope = [lesson] if lesson else frontier["allowed_lesson_ids"]
            names = short_ids(curriculum.lesson_concept_ids(scope))
            aliases = {alias: key for key, alias in names.items() if key != alias}
        for key in short:
            if key not in aliases:
                raise ValueError("Unknown or ambiguous short ID. Specify lesson or full ID.")
            result[key] = aliases[key]
    return result, aliases if lesson else {}
