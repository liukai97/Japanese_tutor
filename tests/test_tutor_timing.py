"""Exercise actual command boundaries with disposable databases and synthetic host metadata."""

import json
from datetime import UTC, datetime

import pytest
from test_curriculum_db import built  # noqa: F401
from test_learning_evidence import learner  # noqa: F401
from typer.testing import CliRunner

from japanese_tutor.cli import PROJECT_ROOT, app
from japanese_tutor.tutor.trace import read_trace


def test_timed_three_item_continuation(learner, monkeypatch):  # noqa: F811
    repo, (_, topic), _, _ = learner
    runner = CliRunner()
    db = ["--learner-db", str(repo.database), "--curriculum-db", str(repo.curriculum.database)]
    monkeypatch.delenv("JT_TIMING", raising=False)

    def run(*args, **kwargs):
        result = runner.invoke(app, ["tutor", *args, *db], **kwargs)
        assert result.exit_code == 0, result.output
        return result

    plain = run("lesson", "5")
    assert plain.stderr == ""
    timed = run("lesson", "5", env={"JT_TIMING": "1"})
    assert timed.stdout == plain.stdout
    assert json.loads(timed.stderr)["jt_timing"]["query_ms"] >= 0
    key = json.loads(plain.stdout)["core"][0]["id"]
    triples = [[key, f"Task {i}", "private-check"] for i in range(3)]
    result = run("present", json.dumps({"lesson": 5, "sentence_building": triples}), "--timing")
    receipt = json.loads(result.stdout)
    assert receipt["items"] == 3
    assert "private-check" not in result.output
    answers = [["private-response", "private-feedback", "ok"]] * 3
    data = json.dumps(
        {"turn": receipt["turn"], "model": "test", "answers": answers, "next": triples}
    )
    response = run("submit", data, "--feedback-first", "--timing")
    feedback, saved = map(json.loads, response.stdout.splitlines())
    assert feedback["feedback"] == ["private-feedback"] * 3
    assert saved["saved"] == saved["items"] == 3
    assert len(json.loads(run("resume").stdout)["items"]) == 3
    assert saved["delta"][0]["id"] == topic
    timing = json.loads(response.stderr)["jt_timing"]
    assert timing["status"] == "ok" and timing["operation"] == "submit"
    assert datetime.fromisoformat(timing["started_at"]).utcoffset() is not None
    assert "private" not in response.stderr and receipt["turn"] not in response.stderr
    for phase in ("query", "assessment", "prepare_next", "commit", "feedback", "output"):
        assert timing[phase + "_ms"] >= 0
    assert timing["feedback_at_ms"] <= timing["total_ms"] - timing["commit_ms"] + 0.002
    phases = [
        v
        for k, v in timing.items()
        if k.endswith("_ms") and k not in {"total_ms", "feedback_at_ms"}
    ]
    assert sum(phases) == pytest.approx(timing["total_ms"], abs=0.01)
    replay = run("submit", data, "--timing", "--feedback-first")
    assert json.loads(replay.stdout) == saved
    fields = json.loads(replay.stderr)["jt_timing"]
    assert "replay_ms" in fields and "commit_ms" not in fields and "feedback_ms" not in fields
    assert len(repo.get_recent_history()) == 3


def test_failed_timing_stays_private_and_does_not_change_turn(learner):  # noqa: F811
    repo, (_, topic), _, _ = learner
    params = ["--learner-db", str(repo.database), "--curriculum-db", str(repo.curriculum.database)]
    runner = CliRunner()
    data = json.dumps({"items": [[topic, "visible", "private-check"]], "extension": True})
    failure = runner.invoke(app, ["tutor", "present", data, "--timing", *params])
    assert failure.exit_code == 1 and not failure.stdout
    assert "private-check" not in failure.output
    metrics = json.loads(failure.stderr.splitlines()[-1])["jt_timing"]
    assert metrics["status"] == "error" and "commit_ms" not in metrics
    assert json.loads(runner.invoke(app, ["tutor", "resume", *params]).stdout) == {"turn": None}


def _session(project, count=3, *, failed=False, missing=False, replay=False):
    base = 1800000000000
    records = [{"type": "session_meta", "payload": {"cwd": str(project)}}]

    def event(offset, kind, **payload):
        ts = datetime.fromtimestamp((base + offset) / 1000, UTC).isoformat()
        records.append({"timestamp": ts, "type": kind, "payload": payload})

    def item(a, b, name, **extra):
        event(
            b,
            "event_msg",
            type="item_completed",
            started_at_ms=base + a,
            completed_at_ms=base + b,
            item={"type": name, **extra},
        )

    event(0, "event_msg", type="task_started", turn_id="one")
    item(100, 100, "UserMessage", content="private")
    item(400, 500, "AgentMessage", phase="commentary", content="private")
    event(1000, "response_item", type="custom_tool_call", call_id="a", input="private")
    event(1010, "token_usage_record", model="test-model", usage={"output_tokens": 123})
    metrics = {"operation": "submit", "total_ms": 20, "commit_ms": 5, "unknown": "private"}
    if replay:
        metrics["replay_ms"] = 1
    output = (
        json.dumps({"saved": count, "items": count, "turn": "private"})
        + "\n"
        + json.dumps({"jt_timing": metrics})
    )
    item(
        1100,
        1300,
        "CommandExecution",
        command=["pwsh", "-Command", "jt tutor submit private --timing"],
        aggregated_output=output,
        exit_code=int(failed),
    )
    event(1350, "response_item", type="custom_tool_call_output", call_id="a", output="private")
    item(1800, 2200, "AgentMessage", phase="final_answer", content="private")
    if not missing:
        event(2210, "token_usage_record", model="test-model", usage={"input_tokens": 456})
    event(
        2230,
        "event_msg",
        type="task_complete",
        turn_id="one",
        duration_ms=2230,
        time_to_first_token_ms=395,
    )
    return "".join(json.dumps(record) + "\n" for record in records)


def test_timing_report_grouping_serial_windows_privacy_and_failures(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    folder = tmp_path / "sessions" / "2026" / "12" / "27"
    folder.mkdir(parents=True)
    for i, options in enumerate([{}, {"count": 1}, {"failed": True}, {"replay": True}]):
        (folder / f"rollout-{i}.jsonl").write_text(
            _session(PROJECT_ROOT, **options), encoding="utf-8"
        )
    (folder / "rollout-other.jsonl").write_text(_session(tmp_path), encoding="utf-8")
    runner = CliRunner()
    args = ["timing", "--date", "2026-12-27"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0 and "private" not in result.output
    report = json.loads(result.stdout)
    assert report["turn_count"] == 4
    first = report["turns"][0]
    assert first["first_token_ms"] == 395 and first["user_to_commentary_ms"] == 300
    assert first["tool_ms"] == 350 and first["estimated_model_ms"] == 1850
    assert first["model_calls"][1] == {
        "start_ms": 1350,
        "end_ms": 2200,
        "estimated_ms": 850,
        "input_tokens": 456,
    }
    assert first["commands"][0]["duration_ms"] == 200
    assert first["commands"][0]["cli"] == {"total_ms": 20, "commit_ms": 5}
    assert {(g["saved"], g["next_items"], g["n"]) for g in report["medians"]} == {
        (3, 3, 1),
        (1, 1, 1),
    }
    assert report["medians"][0]["cli"]["commit_ms"] == 5
    assert "turns" not in json.loads(runner.invoke(app, [*args, "--summary"]).stdout)


def test_partial_or_mismatched_host_events_are_not_model_measurements(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(_session(PROJECT_ROOT, missing=True) + '{"incomplete":', encoding="utf-8")
    (row,) = read_trace(path, PROJECT_ROOT)
    assert row["model_calls"] is None and row["estimated_model_ms"] is None
    assert row["tool_ms"] == 350
    assert read_trace(path, tmp_path) == []
