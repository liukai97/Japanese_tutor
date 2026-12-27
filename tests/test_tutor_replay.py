"""Opt-in local parity check. Use JT_REPLAY=1 with the project's old evidence exports.

This checks transport and projection, not grading. Historical exports have no hidden rubrics.
Use the union of each activity's observed pairs for a synthetic, test-only target list.
No real learner database is opened. Both disposable databases are removed on exit.
"""

import json
import os
from collections import defaultdict
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import pytest

from japanese_tutor.cli import DEFAULT_DATA_DIR
from japanese_tutor.learner.repository import LearnerRepository, initialize_learner_database
from japanese_tutor.schemas.learner import EvidenceBatchSet, FrontierUpdate
from japanese_tutor.schemas.turn import AddHint, Present, Submit
from japanese_tutor.tutor.service import TutorService


def _groups():
    groups = []
    for path in (DEFAULT_DATA_DIR / "tutor").glob("*.json"):
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if "interaction" in raw:
            raw = {"batches": [raw]}
        if "batches" in raw:
            group = EvidenceBatchSet.model_validate_json(json.dumps(raw))
            groups.append((group, len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")))))
    assert groups
    return sorted(groups, key=lambda g: g[0].batches[0].interaction.observed_at)


def _pair(e):
    return e.concept_id, e.dimension


def _payload(b, pairs):
    i = b.interaction
    mapped = {_pair(e): e for e in b.evidence}
    marks = []
    for pair in pairs:
        e = mapped.get(pair)
        marks.append(
            None
            if not e
            else {
                "result": e.result,
                "why": e.rationale,
                "confidence": e.confidence,
                "errors": dict.fromkeys(e.error_codes, e.rationale),
            }
        )
    return {"text": i.response, "feedback": i.feedback, "marks": marks}


def _rows(repository):
    records = []
    for offset in range(0, 10001, 100):
        page = repository.get_learning_evidence(limit=100, offset=offset)
        for row in page:
            for field in ("id", "recorded_at", "interaction_id"):
                row.pop(field)
            records.append(json.dumps(row, sort_keys=True, ensure_ascii=False))
        if len(page) < 100:
            break
    return sorted(records)


@pytest.mark.skipif(os.getenv("JT_REPLAY") != "1", reason="Requires local historical exports")
def test_local_replay():
    groups = _groups()
    all_batches = [b for group, _ in groups for b in group.batches]
    targets = defaultdict(dict)
    repeated = set()
    for b in all_batches:
        targets[b.interaction.activity_id].update(dict.fromkeys(_pair(e) for e in b.evidence))
        if b.interaction.retry_of:
            repeated.add(b.interaction.retry_of)
    all_ids = sorted({cid for pairs in targets.values() for cid, _ in pairs})
    with TemporaryDirectory() as work:
        new, old = [Path(work) / name for name in ("new.db", "old.db")]
        curriculum = DEFAULT_DATA_DIR / "curriculum.db"
        init = TutorService(new, curriculum)
        baseline = LearnerRepository(old, curriculum)
        lessons = sorted({c["lesson_id"] for c in init.curriculum.get_concepts(all_ids)})
        for repo in [init.learner, baseline]:
            initialize_learner_database(repo.database)
            repo.record_frontier(
                FrontierUpdate(
                    id="fixture",
                    allowed_lesson_ids=lessons,
                    learned_lesson_ids=lessons,
                    reason="Synthetic parity fixture",
                )
            )
        sizes = []
        times = []
        turn = None
        for group, length in groups:
            baseline.record_evidence_set(group)
            items = []
            answers = []
            hints = []
            model = None
            for index, b in enumerate(group.batches, 1):
                i = b.interaction
                # A zero-observation activity still needs a planned target. Its mark stays null.
                pairs = list(targets[i.activity_id]) or [(all_ids[0], "controlled_production")]
                items.append(
                    {
                        "task": i.prompt,
                        "form": "recognition" if i.task_type == "multiple_choice" else i.task_type,
                        "targets": [
                            {"id": cid, "dim": dim, "check": "Replay fixture"} for cid, dim in pairs
                        ],
                    }
                )
                answer = _payload(b, pairs)
                if i.id in repeated:
                    answer["retry"] = True
                answers.append(answer)
                for e in b.evidence:
                    model = model or e.evaluator.model
                    assert e.evaluator.model == model
                affected = [pairs.index(_pair(e)) + 1 for e in b.evidence if e.hint_used]
                for h in i.hints:
                    hints.append({"item": index, "text": h, "targets": affected})
            if turn is None:
                turn = init.present(Present(items=items))["turn"]
            else:
                assert all(b.interaction.retry_of for b in group.batches)
            for hint in hints:
                turn = init.hint(AddHint(turn=turn, **hint))["turn"]
            request = Submit(turn=turn, answers=answers, model=model or "replay")
            with patch("japanese_tutor.tutor.service.datetime") as clock:
                clock.now.return_value = group.batches[0].interaction.observed_at
                started = perf_counter()
                receipt = init.submit(request)
                times.append((perf_counter() - started) * 1000)
            assert receipt["saved"] == len(group.batches)
            turn = receipt.get("turn")
            if len(group.batches) == 3:
                sizes.append((length, len(request.model_dump_json(exclude_defaults=True))))
        assert turn is None
        assert _rows(baseline) == _rows(init.learner)
        states = baseline.get_concept_state(limit=100)
        assert states == init.learner.get_concept_state(limit=100)
        print(
            f"{len(groups)} groups, {len(all_batches)} interactions, "
            f"{len(_rows(baseline))} observations, {len(states)} states. "
            f"Three-item medians {median(old for old, _ in sizes)} -> "
            f"{median(new for _, new in sizes)} chars. Submit median {median(times):.1f} ms."
        )
