"""A single replaceable draft per learner, committed together with immutable evidence."""

import hashlib
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from japanese_tutor.learner.repository import LearnerRepository, _json, _now
from japanese_tutor.schemas.learner import EvidenceBatchSet
from japanese_tutor.schemas.source import Contract
from japanese_tutor.schemas.turn import ActiveTurn
from japanese_tutor.timing import phase

_SLOT = "tutor_turn_v1"


@dataclass(frozen=True)
class Change:
    active: ActiveTurn | None
    batches: EvidenceBatchSet | None = None


def brief_state(state: dict) -> dict:
    return {
        "id": state["concept_id"],
        "dim": state["dimension"],
        "status": state["status"],
        "recent": state["recent_results"],
        **({"errors": state["recent_errors"][:3]} if state["recent_errors"] else {}),
        **({"uncertain": True} if state["last_attempt_confidence"] == "insufficient" else {}),
    }


class TurnRepository(LearnerRepository):
    @staticmethod
    def _slot(connection) -> dict:
        row = connection.execute("SELECT value FROM metadata WHERE key=?", (_SLOT,)).fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def _active(slot: dict) -> ActiveTurn | None:
        return ActiveTurn.model_validate(slot["active"]) if slot.get("active") else None

    def current(self) -> tuple[ActiveTurn | None, dict]:
        with self._connect() as connection:
            return self._active(self._slot(connection)), self._frontier(connection)

    def changes(self) -> Iterator[None]:
        """Watch commits on one read-only connection without holding a read lock."""
        with self._connect() as connection:
            connection.rollback()  # End the schema check's snapshot before waiting.
            previous = None
            while True:
                version = connection.execute("PRAGMA data_version").fetchone()[0]
                if version != previous:
                    previous = version
                    yield
                time.sleep(0.25)

    def transition(
        self,
        request: Contract,
        prepare: Callable[[ActiveTurn | None, dict], Change],
        *,
        render: Callable[[ActiveTurn, bool], str] | None = None,
    ) -> dict:
        """Serialize concurrent callers. Replaying the latest command returns its receipt."""
        phase("transaction_open")
        data = _json([type(request).__name__, request.model_dump(mode="json")])
        digest = hashlib.sha256(data.encode()).hexdigest()
        with self._connect(write=True) as connection:
            slot = self._slot(connection)
            frontier = self._frontier(connection)
            if slot.get("digest") == digest:
                if slot.get("active") and slot["active"]["frontier_id"] != frontier.get("id"):
                    raise ValueError("Frontier changed. Check the current turn before continuing.")
                phase("replay")
                receipt = slot["receipt"]
                if render and (pending := self._active(slot)):
                    return {**receipt, "display": render(pending, True)}
                return receipt
            active = self._active(slot)
            phase("prepare")
            change = prepare(active, frontier)
            phase("commit")
            receipt = {"saved": 0}
            if change.batches:
                result = self._record_evidence_set(connection, change.batches)
                receipt = {
                    "saved": len(result["batch_receipts"]),
                    "observations": sum(len(b.evidence) for b in change.batches.batches),
                    "delta": [brief_state(d["state"]) for d in result["state_delta"]],
                }
            slot = {"digest": digest, "receipt": receipt}
            if change.active:
                slot["active"] = change.active.model_dump(mode="json")
                receipt["turn"] = change.active.turn
                receipt["items"] = len(change.active.activity_set.activities)
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key,value) VALUES (?,?)", (_SLOT, _json(slot))
            )
            # Render the exact snapshot, never a later writer's turn. The context
            # manager completes COMMIT before the caller can see this result.
            if render and change.active:
                return {**receipt, "display": render(change.active, False)}
            return receipt

    def summary(
        self,
        *,
        include_history: bool = True,
        include_review: bool = True,
        pending_view: Callable[[ActiveTurn, dict], dict] | None = None,
    ) -> dict:
        """Read a consistent snapshot, retaining full frontier even on a small budget."""
        with self._connect() as connection:
            frontier = self._frontier(connection)
            allowed = set(frontier["allowed_lesson_ids"])
            states = [s for s in self._states(connection) if s["lesson_id"] in allowed]
            grouped = {}
            for state in states:
                brief = brief_state(state)
                grouped.setdefault(brief.pop("id"), []).append(brief)
            result = {"frontier": frontier, "by_concept": grouped}
            if not include_history:
                return result
            profile = connection.execute(
                "SELECT data_json FROM learner_profile WHERE id=1"
            ).fetchone()
            active = self._active(self._slot(connection))
            if active and pending_view:
                result["pending"] = pending_view(active, frontier)
            recent = connection.execute(
                "SELECT task_type,observed_at FROM interactions "
                "ORDER BY observed_at DESC,id DESC LIMIT 6"
            ).fetchall()
            by_pair = (
                {(s["concept_id"], s["dimension"]): s for s in states} if include_review else {}
            )
            candidates = self._candidates(states, frontier, _now()) if include_review else []
            review = [
                {
                    **brief_state(by_pair[c["concept_id"], c["dimension"]]),
                    "reasons": c["reasons"],
                    "days": c["days_since_observation"],
                }
                for c in candidates[:6]
            ]
            return {
                **result,
                "profile": json.loads(profile[0]) if profile else {},
                "active": (
                    {
                        "turn": active.turn,
                        "items": len(active.activity_set.activities),
                        "stale": active.frontier_id != frontier.get("id"),
                    }
                    if active
                    else None
                ),
                "recent": [[r[0], r[1][:10]] for r in recent],
                "review": review,
                "review_count": len(candidates),
            }
