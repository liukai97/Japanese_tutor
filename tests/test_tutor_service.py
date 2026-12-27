"""End-to-end teaching through real curriculum and learner services, with disposable databases."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_curriculum_db import built  # noqa: F401
from test_learning_evidence import learner  # noqa: F401
from typer.testing import CliRunner

from japanese_tutor.cli import app
from japanese_tutor.schemas.learner import FrontierUpdate
from japanese_tutor.schemas.turn import AddHint, Lesson, Present, Query, Review, Submit, TurnRef
from japanese_tutor.tutor.references import resolve_lesson, short_ids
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


def test_lesson_cli_short_ids_sources_and_state(tutor):
    service, word, topic, _, _ = tutor
    runner = CliRunner()
    db = [
        "--learner-db",
        str(service.learner.database),
        "--curriculum-db",
        str(service.curriculum.database),
    ]

    def run(op, data):
        result = runner.invoke(app, ["tutor", op, data, *db])
        assert result.exit_code == 0, result.output
        assert "private-key" not in result.output
        return json.loads(result.stdout)

    context = run("lesson", "5")
    assert context == run("lesson", "sample:L05")
    assert context["frontier"] == service.learner.get_frontier()
    (core,) = context["core"]
    (vocab,) = context["vocabulary"]
    assert len(core["id"]) == len(vocab[0]) == 8
    assert core["id"] != vocab[0]
    original = service.lookup(Query(concepts=[word, topic]))["concepts"]
    assert context["sources"][vocab[5]] == original[0]["source"]
    assert vocab[1:5] == [original[0][k] for k in ("surface", "reading", "meaning", "pos")]
    assert context["sources"][core["source"]] == original[1]["source"]
    assert core["quote"] == original[1]["quote"]
    assert service.lookup(Query(lesson=5, concepts=[vocab[0], core["id"]]))["concepts"] == original
    assert "vocabulary" not in run("lesson", '{"lesson":5,"vocabulary":false}')
    with pytest.raises(ValueError, match="outside"):
        service.lesson(Lesson(lesson=6))
    payload = {"lesson": 5, "sentence_building": [[core["id"], "Prompt", "private-key"]]}
    turn = run("present", json.dumps(payload))["turn"]
    assert run("lesson", "5")["active"]["turn"] == turn
    answer_text = "  はい。\n "
    raw = json.dumps(
        {"turn": turn, "model": "test-model", "answers": [[answer_text, "Correct.", "ok"]]}
    )
    receipt = run("submit", raw)
    assert receipt == service.submit(submit(turn, answer(answer_text)))
    assert service.learner.get_recent_history()[0]["response"] == answer_text
    after = run("lesson", "5")
    assert after["active"] is None
    assert after["state"][core["id"]][0]["recent"] == ["independent"]
    assert receipt["delta"][0]["id"] == topic


def test_compact_session_inherits_overrides_and_retries(tutor, monkeypatch):
    service, word, topic, *_ = tutor
    context = service.lesson(Lesson(lesson=5))
    short = context["core"][0]["id"]
    row = [short, "Prompt", "private-key"]
    first = Present(lesson=5, extension=True, notice="Extension", sentence_building=[row] * 3)
    turn = service.present(first)["turn"]
    turn = service.hint(AddHint(turn=turn, item=1, text="Tip"))["turn"]
    mark = {"result": "partial", "errors": {"form": "Missing."}, "confidence": "insufficient"}
    request = submit(turn, ["1", "Correct.", "ok"], ["2", "Fix.", mark], None, next=[row])
    assert service.assess(request)["observations"] == 2
    assert service.learner.get_recent_history() == []
    receipt = service.submit(request)
    assert receipt["saved"] == 2 and receipt["items"] == 1
    evidence = service.learner.get_learning_evidence()
    assert {e["result"] for e in evidence} == {"assisted", "partial"}
    assert all(e["concept_id"] == topic for e in evidence)
    partial = next(e for e in evidence if e["result"] == "partial")
    assert partial["error_codes"] == ["form"] and partial["confidence"] == "insufficient"
    restarted = TutorService(service.learner.database, service.curriculum.database)
    monkeypatch.setattr(
        restarted.curriculum, "lesson_concept_ids", lambda _: pytest.fail("Rebuilt alias map")
    )
    resumed = restarted.resume()
    assert resumed["items"][0]["prompt"].startswith("Extension notice:\nExtension")
    assert resumed["defaults"] == {
        "lesson": "sample:L05",
        "role": "extension",
        "notice": "Extension",
        "form": "sentence_building",
        "dim": "controlled_production",
    }
    retry = restarted.submit(submit(resumed["turn"], answer(retry=True)))
    assert restarted.resume()["defaults"] == resumed["defaults"]
    next_word = [context["vocabulary"][0][0], "Word", "Meaning"]
    override = {"role": "review", "dim": "meaning_recall", "recall": [next_word]}
    new = restarted.submit(submit(retry["turn"], answer(), next=override))
    assert restarted.resume()["defaults"] == {
        "lesson": "sample:L05",
        "role": "review",
        "form": "recall",
        "dim": "meaning_recall",
    }
    last = restarted.submit(submit(new["turn"], answer(), next=[next_word]))
    restarted.submit(submit(last["turn"], ["2", "OK", "ok"]))
    history = service.learner.get_recent_history()
    assert len({i["session_id"] for i in history}) == 1
    assert history[0]["task_type"] == "recall"
    assert "Extension" not in history[0]["prompt"]
    assert service.learner.get_learning_evidence(word)[0]["dimension"] == "meaning_recall"


def test_short_reference_ambiguity_and_validation(tutor, monkeypatch):
    service, _, topic, *_ = tutor
    with pytest.raises(ValueError, match="Ambiguous"):
        resolve_lesson(5, {"allowed_lesson_ids": ["one:L05", "two:L05"]})
    colliding = [topic + "-1234abcd", topic + "-other-1234abcd"]
    assert short_ids(colliding) == {key: key for key in colliding}
    monkeypatch.setattr(service.curriculum, "lesson_concept_ids", lambda lessons: colliding)
    with pytest.raises(ValueError, match="ambiguous"):
        service.present(Present(items=[["1234abcd", "Q", "C"]]))
    with pytest.raises(ValueError, match="outside"):
        service.present(Present(lesson=6, items=[[topic, "Q", "C"]]))
    with pytest.raises(ValueError, match="notice"):
        service.present(Present(extension=True, items=[[topic, "Q", "C"]]))
    for data in [
        {"items": [[topic, "Q"]]},
        {"items": [[topic, "Q", "C"]] * 4},
        {"extension": "yes", "items": [[topic, "Q", "C"]]},
        {"recall": [[topic, "Q", "C"]], "items": [task(topic)]},
        {"role": "primary", "extension": True, "items": [[topic, "Q", "C"]]},
        {"role": "review", "items": [task(topic)]},
    ]:
        with pytest.raises(ValueError):
            Present.model_validate(data)
    assert service.resume() == {"turn": None}


def test_feedback_precedes_next_validation_and_failed_next_is_atomic(tutor):
    service, _, topic, outside, _ = tutor
    turn = service.present(Present(items=[task(topic)]))["turn"]
    events = []
    with pytest.raises(ValueError, match="outside"):
        service.submit(
            submit(turn, answer(), next=[[outside, "Q", "C"]]), on_feedback=events.append
        )
    assert events == [{"feedback": ["Correct."]}]
    assert service.learner.get_recent_history() == []
    assert service.resume()["turn"] == turn
    with pytest.raises(ValueError):
        service.submit(submit(turn, ["1", "Correct.", "assisted"]), on_feedback=events.append)
    assert len(events) == 1


def test_lesson_switch_replaces_aliases_and_resets_defaults(tutor):
    service, _, _, outside, second = tutor
    lessons = ["sample:L05", second]
    service.learner.record_frontier(
        FrontierUpdate(
            id="both", learned_lesson_ids=lessons, allowed_lesson_ids=lessons, reason="Both"
        )
    )
    first = service.lesson(Lesson(lesson=5))["core"][0]["id"]
    new = service.lesson(Lesson(lesson=6))["vocabulary"][0][0]
    turn = service.present(Present(lesson=5, role="review", recall=[[first, "Q", "C"]]))["turn"]
    request = submit(turn, answer(), next={"lesson": 6, "items": [[new, "Q2", "C2"]]})
    next_turn = service.submit(request)["turn"]
    assert service.resume()["defaults"] == {
        "lesson": second,
        "role": "primary",
        "form": "sentence_building",
        "dim": "controlled_production",
    }
    receipt = service.submit(submit(next_turn, answer()))
    assert receipt["delta"][0]["id"] == outside


def test_lesson_reads_all_pages_and_does_not_expose_draft(tutor, monkeypatch):
    service, _, topic, *_ = tutor
    service.present(Present(items=[task(topic)]))
    template = service.curriculum.get_concepts([topic])[0]
    rows = [{**template, "id": f"{topic}-{n:08x}"} for n in range(101)]
    monkeypatch.setattr(
        service.curriculum,
        "get_lesson_concepts",
        lambda lessons, limit, offset: rows[offset : offset + limit],
    )
    result = service.lesson(Lesson(lesson=5))
    assert [entry["id"] for entry in result["core"]] == [f"{n:08x}" for n in range(101)]
    assert len(result["sources"]) == 1
    assert result["active"]["items"] == 1 and "private-key" not in str(result)


def test_open_one_snapshot_and_atomic_restart(tutor, monkeypatch):
    service, _, topic, outside, _ = tutor
    runner = CliRunner()
    db = [
        "--learner-db",
        str(service.learner.database),
        "--curriculum-db",
        str(service.curriculum.database),
    ]

    def opened(*args):
        result = runner.invoke(app, ["tutor", "open", *args, "--timing", *db])
        assert result.exit_code == 0, result.output
        assert "private-key" not in result.output
        data = json.loads(result.stdout)
        assert "jt tutor submit" in data.pop("protocol")
        return data

    assert opened() == service.start(Query())
    assert opened("5") == service.lesson(Lesson(lesson=5))
    assert "vocabulary" not in opened('{"lesson":5,"vocabulary":false}')
    turn = service.present(Present(items=[task(topic, hint={"text": "Visible hint"})]))["turn"]
    visible = service.resume()
    with monkeypatch.context() as m:
        m.setattr(service.learner, "current", lambda: pytest.fail("Second read"))
        assert service.open(Lesson(lesson=5))["active"] == visible
    assert opened()["active"] == visible
    assert visible["items"][0]["hints"] == ["Visible hint"]
    with pytest.raises(ValueError, match="matching"):
        service.present(Present(replace="expired", items=[task(topic)]))
    with pytest.raises(ValueError, match="outside"):
        service.present(Present(replace=turn, items=[task(outside)]))
    assert service.resume() == visible
    service.learner.record_frontier(
        FrontierUpdate(
            id="later",
            learned_lesson_ids=["sample:L05"],
            allowed_lesson_ids=["sample:L05"],
            reason="Change scope",
        )
    )
    assert opened("5")["active"] == {"turn": turn, "stale": True}
    replacement = Present(replace=turn, items=[task(topic)])
    result = service.present(replacement)
    assert result["turn"] != turn and service.present(replacement) == result
    assert service.learner.get_recent_history() == []


def test_compact_three_to_three_and_committed_display(tutor):
    service, _, topic, *_ = tutor
    key = service.lesson(Lesson(lesson=5))["core"][0]["id"]
    turn = service.present(
        Present(
            lesson=5,
            items=[
                [key, "Old A", "check-A"],
                [key, "Old B", "check-B"],
                [key, "Old C", "check-C", "old tip"],
            ],
        )
    )["turn"]
    data = {
        "turn": turn,
        "model": "test-model",
        "answers": [["  exact\n ", "ok"], ["x", "partial", "form", "Missing form."], ["yes", "ok"]],
        "next": [[2, "New A"], [1, "New B", "private-key", "new tip"], [key, "New C", "check-D"]],
    }
    result = CliRunner().invoke(
        app,
        [
            "tutor",
            "submit",
            json.dumps(data),
            "--feedback-first",
            "--display",
            "--learner-db",
            str(service.learner.database),
            "--curriculum-db",
            str(service.curriculum.database),
        ],
    )
    assert result.exit_code == 0, result.output
    feedback, receipt = map(json.loads, result.stdout.splitlines())
    assert feedback == {"feedback": ["正确。", "Missing form.", "正确。"]}
    assert receipt["saved"] == receipt["items"] == 3
    view = receipt.pop("display")
    assert all(view.count(s) == 1 for s in ["New A", "New B", "New C", "new tip"])
    assert all(s not in view for s in ["old tip", topic, "check-", "private-key"])
    request = Submit.model_validate(data)
    assert service.submit(request) == receipt
    assert service.submit(request, display=True)["display"] == view
    assert len(service.learner.get_recent_history()) == 3
    assert any(h["response"] == "  exact\n " for h in service.learner.get_recent_history())
    evidence = {e["result"]: e for e in service.learner.get_learning_evidence()}
    assert set(evidence) == {"assisted", "independent", "partial"}
    assert evidence["partial"]["error_codes"] == ["form"]
    assert evidence["partial"]["rationale"] == "Missing form."
    new = receipt["turn"]
    assert [i["hints"] for i in service.resume()["items"]] == [[], ["new tip"], []]
    criteria = service.review(Review(turn=new, responses=["a", "b", "c"]))["criteria"]
    assert [c[0]["check"] for c in criteria] == ["check-B", "private-key", "check-D"]
    last = service.submit(submit(new, None, ["b", "ok"], None), display=True)
    assert "display" not in last and last["delta"][0]["recent"][-1] == "assisted"


def test_invalid_references_and_targeted_inline_help(tutor):
    service, word, topic, *_ = tutor
    with pytest.raises(ValueError, match="Reference"):
        service.present(Present(items=[[1, "Q"]]))
    turn = service.present(Present(items=[[topic, "Old", "Check"]]))["turn"]
    with pytest.raises(ValueError, match="replace"):
        submit(turn, answer(), next={"replace": turn, "items": [task(topic)]})
    for invalid in [
        [[2, "Q"]],
        {"form": "recall", "items": [[1, "Q"]]},
        [[1, "Q", None, {"text": "hint", "targets": [2]}]],
    ]:
        with pytest.raises(ValueError):
            service.submit(submit(turn, answer(), next=invalid), display=True)
    assert service.resume()["turn"] == turn and service.learner.get_recent_history() == []
    item = task(topic, hint={"text": "Word tip", "targets": [2]})
    item["targets"].append({"id": word, "dim": "meaning_recognition", "check": "Meaning"})
    new = service.submit(submit(turn, answer(), next=[item]))["turn"]
    marks = [{"result": "ok", "why": "Form."}, {"result": "ok", "why": "Meaning."}]
    with pytest.raises(ValueError, match="multi-target"):
        service.submit(submit(new, answer(marks=marks), next=[[1, "Q"]]))
    service.submit(submit(new, answer(marks=marks)))
    assert service.learner.get_learning_evidence(word)[0]["result"] == "assisted"
    assert all(e["result"] == "independent" for e in service.learner.get_learning_evidence(topic))


def test_watch_committed_versions_only(tutor, monkeypatch):
    service, _, topic, *_ = tutor
    polls = iter(range(5))

    def bounded_sleep(_):
        assert next(polls, None) is not None, "Watcher missed a commit"

    monkeypatch.setattr("japanese_tutor.learner.turns.time.sleep", bounded_sleep)
    stream = service.watch()
    try:
        waiting = next(stream)
        first = service.present(Present(items=[task(topic)]), display=True)
        assert next(stream) == first["display"]
        req = submit(first["turn"], answer(), next=[[topic, "Next", "private-key", "tip"]])
        with monkeypatch.context() as m:

            def fail(*args):
                raise ValueError("simulated failure")

            m.setattr(service.learner, "_record_evidence_set", fail)
            with pytest.raises(ValueError, match="simulated"):
                service.submit(req, display=True)
        assert service.resume()["turn"] == first["turn"]
        receipt = service.submit(req, display=True)
        assert next(stream) == receipt["display"]
        assert "private-key" not in receipt["display"] and "tip" in receipt["display"]
        service.close(TurnRef(turn=receipt["turn"]))
        assert next(stream) == waiting
    finally:
        stream.close()


def test_changed_sources_hide_pending_and_block_display_replay(tutor, monkeypatch):
    from japanese_tutor.curriculum.repository import UnknownCurriculumObject

    service, _, topic, *_ = tutor
    request = Present(items=[task(topic)])
    receipt = service.present(request)
    stale = {"turn": receipt["turn"], "stale": True}
    changed = service.curriculum.get_concepts([topic])
    changed[0]["summary"] = "Source changed."
    monkeypatch.setattr(service.curriculum, "get_concepts", lambda ids: changed)
    assert service.open(Lesson(lesson=5))["active"] == stale
    assert service.present(request) == receipt
    with pytest.raises(ValueError, match="Curriculum changed"):
        service.present(request, display=True)

    def removed(ids):
        raise UnknownCurriculumObject("Removed during rebuild")

    monkeypatch.setattr(service.curriculum, "get_concepts", removed)
    assert service.resume() == stale
    with pytest.raises(ValueError, match="Curriculum changed"):
        service.submit(submit(receipt["turn"], answer()))
    assert not service.learner.get_recent_history()
