"""End-to-end teaching through real curriculum and learner services, with disposable databases."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_curriculum_db import built  # noqa: F401
from test_learning_evidence import learner  # noqa: F401
from typer.testing import CliRunner

from japanese_tutor.cli import app
from japanese_tutor.schemas.learner import FrontierUpdate
from japanese_tutor.schemas.turn import AddHint, Present, Query, Review, Submit, TurnRef
from japanese_tutor.tutor.service import TutorService


@pytest.fixture
def tutor(learner):  # noqa: F811
    repo, (word, topic), outside, lesson = learner
    service = TutorService(repo.database, repo.curriculum.database)
    return service, word, topic, outside, lesson


def task(topic, **extra):
    return {
        "form": "recognition",
        "task": "Choose one.",
        "choices": ["first", "second"],
        "targets": [{"id": topic, "dim": "recognition", "check": "private-key"}],
        **extra,
    }


def answer(text="1", **changes):
    return {"text": text, "feedback": "Correct.", "marks": ["ok"], **changes}


def submit(turn, *answers, **extra):
    return Submit(turn=turn, model="test-model", answers=list(answers), **extra)


def test_cli_inline_stdin_resume_and_combined_submission(tutor, tmp_path):
    service, _, topic, *_ = tutor
    runner = CliRunner()

    def run(operation, request=None, pipe=False):
        params = ["tutor", operation]
        data = json.dumps(request, ensure_ascii=False)
        if request is not None:
            params.append("-" if pipe else data)
        result = runner.invoke(
            app,
            [
                *params,
                "--learner-db",
                str(service.learner.database),
                "--curriculum-db",
                str(service.curriculum.database),
            ],
            input=data.encode() if pipe else None,
        )
        assert result.exit_code == 0, result.output
        assert "private-key" not in result.output
        return json.loads(result.stdout)

    files = set(tmp_path.rglob("*"))
    item = task(topic, context="选择语境", choices=["はい", "いいえ"])
    created = run("present", {"items": [item]})
    assert run("start")["active"]["turn"] == created["turn"]
    visible = run("resume")["items"][0]["prompt"]
    assert visible == "Context:\n选择语境\n\nTask:\nChoose one.\n\nChoices:\n1. はい\n2. いいえ"
    request = submit(created["turn"], answer("はい"), next=[task(topic)]).model_dump()
    assert run("assess", request) == {"saved": 0, "observations": 1, "feedback": ["Correct."]}
    assert service.learner.get_recent_history() == []
    receipt = run("submit", request, pipe=True)
    assert receipt == run("submit", request)  # Lost response and resend across processes
    assert receipt["saved"] == receipt["observations"] == 1
    assert receipt["delta"][0]["id"] == topic
    assert "private-key" not in str(receipt)
    assert receipt["turn"] != created["turn"]
    assert run("resume")["turn"] == receipt["turn"]
    history = service.learner.get_recent_history()
    assert len(history) == 1 and history[0]["prompt"] == visible
    assert history[0]["response"] == "はい"
    assert service.learner.get_learning_evidence()[0]["evaluator"]["model"] == "test-model"
    assert run("close", {"turn": receipt["turn"]}) == {"saved": 0}
    assert run("resume") == {"turn": None}
    assert files == set(tmp_path.rglob("*"))


def test_multi_target_hint_retry_and_stale_ref(tutor):
    service, word, topic, *_ = tutor
    item = task(topic)
    item["targets"].append({"id": word, "dim": "meaning_recognition", "check": "Meaning"})
    before = service.present(Present(items=[item, task(topic)]))["turn"]
    turn = service.hint(AddHint(turn=before, item=1, targets=[2], text="A hint"))["turn"]
    assert before != turn
    marks = [
        {"result": "partial", "errors": {"form": "Incomplete form."}},
        {"result": "ok", "why": "Gave meaning with hint."},
    ]
    first = answer(
        marks=marks, feedback="Check the form.", retry={"text": "Form tip", "targets": [1]}
    )
    with pytest.raises(ValueError, match="matching"):
        service.submit(submit(before, first, None))
    result = service.submit(submit(turn, first, None))
    assert result["saved"] == 1 and result["items"] == 1 and result["observations"] == 2
    assert service.resume()["items"][0]["hints"] == ["A hint", "Form tip"]
    rows = {r["concept_id"]: r for r in service.learner.get_learning_evidence()}
    assert rows[word]["result"] == "assisted"
    assert rows[topic]["result"] == "partial" and not rows[topic]["hint_used"]
    assert rows[topic]["error_codes"] == ["form"]
    retry = answer("2", marks=[{"result": "ok", "why": "Fixed the form."}, None])
    service.submit(submit(result["turn"], retry))
    history = service.learner.get_recent_history()
    assert history[0]["activity_id"] == history[1]["activity_id"]
    assert history[0]["retry_of"] == history[1]["id"]
    assert history[0]["hints"] == ["A hint", "Form tip"] and history[1]["hints"] == ["A hint"]
    state = service.learner.get_concept_state([topic])[0]
    assert state["recent_results"] == ["partial"] and state["effective_observation_count"] == 2


def test_skip_zero_evidence_and_unrelated_help(tutor):
    service, _, topic, *_ = tutor
    first = service.present(Present(items=[task(topic)]))
    assert service.submit(submit(first["turn"], None)) == {"saved": 0}
    assert service.learner.get_recent_history() == []
    turn = service.present(Present(items=[task(topic)] * 3))["turn"]
    turn = service.hint(AddHint(turn=turn, item=2, text="Context only", targets=[]))["turn"]
    result = service.submit(submit(turn, None, answer(), answer(marks=[None])))
    assert result["saved"] == 2 and result["observations"] == 1
    assert service.learner.get_learning_evidence()[0]["result"] == "independent"
    assert service.resume() == {"turn": None}


def test_rejection_does_not_consume_turn_or_partially_write(tutor, monkeypatch):
    service, _, topic, outside, _ = tutor
    created = service.present(Present(items=[task(topic)] * 2))
    turn = created["turn"]
    with pytest.raises(ValueError, match="active turn"):
        service.present(Present(items=[task(topic)]))
    for bad in [
        submit(turn, answer()),
        submit(turn, answer(), answer(marks=["assisted"])),
        submit(turn, answer(), answer(marks=["ok", "partial"])),
        submit(turn, answer(), answer(), next=[task(outside)]),
        submit(turn, answer(retry=True), answer(), next=[task(topic)]),
    ]:
        with pytest.raises(ValueError):
            service.submit(bad)
    original = service.learner._record_evidence_set

    def fail_after_rebuild(connection, batches):
        original(connection, batches)
        raise ValueError("simulated failure")

    with monkeypatch.context() as m:
        m.setattr(service.learner, "_record_evidence_set", fail_after_rebuild)
        with pytest.raises(ValueError, match="simulated"):
            service.submit(submit(turn, answer(), answer()))
    assert service.learner.get_recent_history() == []
    assert service.learner.get_concept_state() == []
    assert service.resume()["turn"] == turn
    assert service.submit(submit(turn, answer(), answer()))["saved"] == 2
    with pytest.raises(ValueError, match="matching"):
        service.submit(submit(turn, answer(), answer("2")))


def test_scope_and_compact_reads(tutor):
    service, word, topic, outside, lesson = tutor
    query = Query(lessons=["sample:L05"], limit=1, max_chars=1500)
    context = service.start(query)
    assert context["frontier"] == service.learner.get_frontier()
    assert len(json.dumps(context, ensure_ascii=False, separators=(",", ":"))) <= 1500
    assert context["offset_next"] == 1
    assert context["concepts"][0]["id"] == word
    page = service.lookup(query.model_copy(update={"offset": 1}))
    assert page["concepts"][0]["id"] == topic and page["offset_next"] is None
    assert "quote" in page["concepts"][0] and "supports" not in str(page)
    with pytest.raises(ValueError, match="outside"):
        service.present(Present(items=[task(outside)]))
    with pytest.raises(ValueError, match="outside"):
        service.lookup(Query(lessons=[lesson]))
    with pytest.raises(ValueError, match="Lexical"):
        service.present(
            Present(
                items=[
                    task(
                        topic, targets=[{"id": topic, "dim": "meaning_recall", "check": "Meaning"}]
                    )
                ]
            )
        )
    turn = service.present(Present(items=[task(topic)]))["turn"]
    service.learner.record_frontier(
        FrontierUpdate(id="scope-2", allowed_lesson_ids=[lesson], reason="Change focus")
    )
    with pytest.raises(ValueError, match="Frontier changed"):
        service.submit(submit(turn, answer()))
    assert service.resume()["stale"]
    service.close(TurnRef(turn=turn))
    with pytest.raises(ValueError, match="extension"):
        service.present(Present(items=[task(outside)]))
    item = task(outside, notice="Extension")
    item["targets"][0]["role"] = "extension"
    service.present(Present(items=[item]))
    assert service.resume()["items"][0]["prompt"].startswith("Extension notice:\nExtension")


def test_same_submit_concurrently_only_commits_once(tutor):
    service, _, topic, *_ = tutor
    turn = service.present(Present(items=[task(topic)]))["turn"]
    request = submit(turn, answer(), next=[task(topic)])
    with ThreadPoolExecutor(max_workers=2) as workers:
        a, b = workers.map(service.submit, [request, request])
    assert a == b
    assert len(service.learner.get_recent_history()) == 1
    assert service.resume()["turn"] == a["turn"]


def test_streaming_feedback_precedes_commit_and_is_not_replayed(tutor, monkeypatch):
    service, _, topic, *_ = tutor
    turn = service.present(Present(items=[task(topic)]))["turn"]
    request = submit(turn, answer())
    events = []
    original = service.learner._record_evidence_set

    def track(connection, batches):
        events.append("write")
        return original(connection, batches)

    monkeypatch.setattr(service.learner, "_record_evidence_set", track)
    with pytest.raises(ValueError):
        service.submit(submit(turn, answer(marks=["assisted"])), on_feedback=events.append)
    assert events == []
    receipt = service.submit(request, on_feedback=events.append)
    assert receipt == service.submit(request, on_feedback=events.append)
    assert events == [{"feedback": ["Correct."]}, "write"]


def test_cli_feedback_stream_and_inline_profile(tutor):
    service, _, topic, *_ = tutor
    runner = CliRunner()
    db = [
        "--learner-db",
        str(service.learner.database),
        "--curriculum-db",
        str(service.curriculum.database),
    ]
    result = runner.invoke(
        app, ["learner", "set-profile", "--data", '{"preferences":["短句"]}', *db]
    )
    assert result.exit_code == 0 and service.learner.get_profile()["preferences"] == ["短句"]
    turn = service.present(Present(items=[task(topic)]))["turn"]
    args = ["tutor", "submit", submit(turn, answer()).model_dump_json(), "--feedback-first", *db]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    feedback, receipt = map(json.loads, result.stdout.splitlines())
    assert feedback == {"feedback": ["Correct."]} and receipt["saved"] == 1
    assert json.loads(runner.invoke(app, args).stdout) == receipt


def test_recover_only_attempted_criteria_and_detect_source_drift(tutor, monkeypatch):
    service, _, topic, *_ = tutor
    turn = service.present(Present(items=[task(topic)] * 2))["turn"]
    resumed = TutorService(service.learner.database, service.curriculum.database)
    with pytest.raises(ValueError, match="submitted"):
        resumed.review(Review(turn=turn, responses=[None, None]))
    checks = resumed.review(Review(turn=turn, responses=[None, "1"]))["criteria"]
    assert checks[0] is None and checks[1][0]["check"] == "private-key"
    assert resumed.learner.get_recent_history() == []
    changed = resumed.curriculum.get_concepts([topic])
    changed[0]["summary"] = "Source changed."
    monkeypatch.setattr(resumed.curriculum, "get_concepts", lambda ids: changed)
    with pytest.raises(ValueError, match="Curriculum changed"):
        resumed.submit(submit(turn, None, answer()))
    assert resumed.learner.get_recent_history() == []
    resumed.close(TurnRef(turn=turn))


def test_non_observable_answer_and_confidence_not_scored_as_success(tutor):
    service, _, topic, *_ = tutor
    turn = service.present(Present(items=[task(topic)]))["turn"]
    receipt = service.submit(submit(turn, answer(marks=[None])))
    assert receipt == {"saved": 1, "observations": 0, "delta": []}
    assert service.learner.get_concept_state() == []
    turn = service.present(Present(items=[task(topic)]))["turn"]
    mark = {"result": "partial", "confidence": "insufficient", "why": "Unclear."}
    result = service.submit(submit(turn, answer(marks=[mark])))
    assert result["delta"][0]["uncertain"] and result["delta"][0]["recent"] == []


def test_choice_cannot_write_production_and_focus_budget_preserves_scope(tutor):
    service, _, topic, *_ = tutor
    item = task(topic)
    item["targets"][0]["dim"] = "controlled_production"
    with pytest.raises(ValueError, match="recognition"):
        service.present(Present(items=[item]))
    service.learner.record_frontier(
        FrontierUpdate(
            id="limited",
            allowed_lesson_ids=["sample:L05"],
            focus_concept_ids=[topic],
            reason="x" * 520,
        )
    )
    limited = service.start(Query(max_chars=1000))
    assert limited["frontier"] == service.learner.get_frontier()
    assert limited["offset_next"] == 0
    assert service.lookup(Query())["concepts"][0]["id"] == topic


def test_complete_registration_can_be_retried_but_never_replaces_new_scope(tutor):
    service, _, topic, *_ = tutor
    request = Present(items=[task(topic)])
    registered = service.present(request)
    assert service.present(request) == registered
    service.learner.record_frontier(
        FrontierUpdate(id="changed", allowed_lesson_ids=["sample:L05"], reason="Changed scope")
    )
    with pytest.raises(ValueError, match="Frontier changed"):
        service.present(request)
    assert service.close(TurnRef(turn=registered["turn"])) == {"saved": 0}
