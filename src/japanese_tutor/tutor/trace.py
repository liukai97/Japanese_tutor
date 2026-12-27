"""Offline timings from local Codex events. Never export messages or tool payloads."""

import json
import os
import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import median

from japanese_tutor.timing import OPERATIONS

_COMMAND = re.compile(
    r"(?:^|[;|&\n])\s*(?:jt(?:\.exe)?|python(?:\.exe)? -m japanese_tutor\.cli)"
    rf"\s+tutor\s+({'|'.join(OPERATIONS)})\b",
    re.I,
)
_CALLS = {"function_call", "custom_tool_call"}
_OUTPUTS = {"function_call_output", "custom_tool_call_output"}
_METRICS = {
    "setup_ms",
    "parse_ms",
    "dispatch_ms",
    "transaction_open_ms",
    "prepare_ms",
    "query_ms",
    "assessment_ms",
    "feedback_ms",
    "feedback_at_ms",
    "prepare_next_ms",
    "commit_ms",
    "replay_ms",
    "output_ms",
    "total_ms",
}


def _milliseconds(timestamp: str) -> int:
    stamp = datetime.fromisoformat(timestamp)
    if not stamp.tzinfo:
        raise ValueError("Missing timezone")
    return round(stamp.timestamp() * 1000)


def _command(item: dict) -> dict:
    argv = item.get("command", [])
    text = argv
    if isinstance(argv, list):
        shell = len(argv) >= 2 and argv[-2].lower() in {"-command", "-c", "-lc", "/c"}
        text = argv[-1] if shell else " ".join(argv)
    matches = _COMMAND.findall(text)
    result = {
        "operation": matches[0].lower() if len(matches) == 1 else "other",
        "exit_code": item.get("exit_code"),
    }
    if not matches:
        return result
    for line in (item.get("aggregated_output") or "").splitlines():
        if not line.startswith(('{"jt_timing":', '{"saved":')):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        timing = obj.get("jt_timing")
        if isinstance(timing, dict) and timing.get("operation") == result["operation"]:
            result["cli"] = {
                k: v
                for k, v in timing.items()
                if k in _METRICS and type(v) in (float, int) and 0 <= v < 86400000
            }
        if result["operation"] in {"submit", "present"}:
            for key in ("saved", "items"):
                value = obj.get(key)
                if type(value) is int and 0 <= value <= 3:
                    result[key] = value
    return result


def _model_windows(events, start, end, usage):
    """Only estimate serial, fully paired calls. Missing events must not imply zero cost."""
    if not events:
        return None, None
    cursor = start
    windows = []
    pending = None
    tool_ms = 0
    for kind, at, call_id in events:
        if not call_id or not cursor <= at <= end:
            return None, None
        if kind in _CALLS:
            if pending is not None:
                return None, None
            windows.append((cursor, at))
            pending = call_id
        else:
            if pending != call_id:
                return None, None
            tool_ms += at - cursor
            pending = None
        cursor = at
    if pending is not None:
        return None, None
    windows.append((cursor, end))
    if len(windows) != len(usage):
        return None, tool_ms
    return [
        {"start_ms": a - start, "end_ms": b - start, "estimated_ms": b - a, **tokens}
        for (a, b), tokens in zip(windows, usage, strict=True)
    ], tool_ms


def _turn(start, events, complete):
    commands, tools, usage = [], [], []
    user = commentary = final = final_end = None
    models = []
    for at, kind, payload in events:
        typ = payload.get("type")
        if kind == "event_msg" and typ == "item_completed":
            item = payload.get("item") or {}
            begin = payload.get("started_at_ms")
            finish = payload.get("completed_at_ms")
            if type(begin) is not int or type(finish) is not int or not start <= begin <= finish:
                continue
            if item.get("type") == "CommandExecution":
                commands.append(
                    {**_command(item), "start_ms": begin - start, "duration_ms": finish - begin}
                )
            elif item.get("type") == "UserMessage":
                user = begin
            elif item.get("type") == "AgentMessage":
                if item.get("phase") == "commentary" and commentary is None:
                    commentary = begin
                if item.get("phase") == "final_answer":
                    final, final_end = begin, finish
        elif kind == "response_item" and typ in _CALLS | _OUTPUTS:
            tools.append((typ, at, payload.get("call_id")))
        elif kind == "token_usage_record":
            tokens = payload.get("usage") or {}
            model = payload.get("model")
            if (
                isinstance(model, str)
                and re.fullmatch(r"[a-zA-Z0-9._/-]{1,120}", model)
                and model not in models
            ):
                models.append(model)
            usage.append(
                {
                    k: tokens[k]
                    for k in ("input_tokens", "cached_input_tokens", "output_tokens")
                    if type(tokens.get(k)) is int
                }
            )
    tutor = [c for c in commands if c["operation"] != "other"]
    if not tutor:
        return None
    calls, tool_ms = _model_windows(tools, start, final_end, usage) if final_end else (None, None)
    successful = [c for c in tutor if c["exit_code"] == 0]
    saved = [c["saved"] for c in successful if c["operation"] == "submit" and "saved" in c]
    sizes = [c["items"] for c in successful if "items" in c]
    failed = sum(c["exit_code"] != 0 for c in commands)
    replay = any("replay_ms" in c.get("cli", {}) for c in tutor)
    return {
        "started_at": datetime.fromtimestamp(start / 1000)
        .astimezone()
        .isoformat(timespec="milliseconds"),
        "operations": [c["operation"] for c in tutor],
        "models": models,
        "saved": sum(saved) if saved else None,
        "next_items": sizes[-1] if sizes else None,
        "failed_commands": failed,
        "replay": replay,
        "total_ms": complete.get("duration_ms"),
        "first_token_ms": complete.get("time_to_first_token_ms"),
        "first_commentary_ms": commentary - start if commentary else None,
        "final_start_ms": final - start if final else None,
        "commentary_to_final_start_ms": final - commentary
        if final and commentary and final >= commentary
        else None,
        "user_to_commentary_ms": commentary - user
        if user and commentary and commentary >= user
        else None,
        "user_to_final_ms": final_end - user if user and final_end and final_end >= user else None,
        "tool_ms": tool_ms,
        "estimated_model_ms": sum(c["estimated_ms"] for c in calls) if calls else None,
        "model_calls": calls,
        "commands": commands,
    }


def read_trace(path: Path, project: Path) -> list[dict]:
    """Only inspect completed turns in this workspace. An in-progress tail is normal."""
    rows = []
    with path.open(encoding="utf-8-sig") as file:
        header = json.loads(file.readline())
        cwd = header.get("payload", {}).get("cwd")
        if (
            header.get("type") != "session_meta"
            or not cwd
            or Path(cwd).resolve() != project.resolve()
        ):
            return []
        start = None
        events = []
        for line in file:
            try:
                entry = json.loads(line)
            except ValueError:
                if not line.endswith("\n"):
                    break
                raise
            kind = entry.get("type")
            if kind not in {"event_msg", "response_item", "token_usage_record"}:
                continue
            p = entry["payload"]
            typ = p.get("type")
            if kind == "event_msg" and typ == "task_started":
                start = _milliseconds(entry["timestamp"])
                turn_id = p.get("turn_id")
                events = []
            elif start is not None and p.get("turn_id", turn_id) == turn_id:
                if kind == "event_msg" and typ == "task_complete":
                    row = _turn(start, events, p)
                    if row:
                        rows.append(row)
                    start = None
                    events = []
                elif (
                    kind == "token_usage_record"
                    or typ in _CALLS | _OUTPUTS
                    or (
                        typ == "item_completed"
                        and p["item"].get("type")
                        in {"CommandExecution", "UserMessage", "AgentMessage"}
                    )
                ):
                    events.append((_milliseconds(entry["timestamp"]), kind, p))
    return rows


def report(project: Path, day: date, trace: Path | None, summary: bool) -> dict:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    paths = (
        [trace]
        if trace
        else sorted((home / "sessions" / day.strftime("%Y/%m/%d")).glob("rollout-*.jsonl"))
    )
    rows = []
    invalid = 0
    for path in paths:
        try:
            rows.extend(read_trace(path, project))
        except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
            if trace:
                raise ValueError("Cannot read this session's timing metadata") from None
            invalid += 1
    rows.sort(key=lambda r: r["started_at"])
    groups = defaultdict(list)
    for row in rows:
        if row["failed_commands"] or row["replay"] or row["total_ms"] is None:
            continue
        key = (tuple(row["operations"]), tuple(row["models"]), row["saved"], row["next_items"])
        groups[key].append(row)
    medians = []
    for (ops, models, saved, items), group in groups.items():
        stats = {
            "operations": list(ops),
            "models": list(models),
            "saved": saved,
            "next_items": items,
            "n": len(group),
        }
        for key in (
            "total_ms",
            "first_commentary_ms",
            "user_to_commentary_ms",
            "commentary_to_final_start_ms",
            "final_start_ms",
            "tool_ms",
            "estimated_model_ms",
        ):
            values = [r[key] for r in group if r[key] is not None]
            stats[key] = median(values) if values else None
        # Sum repeated phases per turn before comparing turns. Ignore missing samples.
        phases = defaultdict(list)
        for row in group:
            totals = defaultdict(float)
            for command in row["commands"]:
                for key, value in command.get("cli", {}).items():
                    if key != "feedback_at_ms":
                        totals[key] += value
            for key, value in totals.items():
                phases[key].append(value)
        if phases:
            stats["cli"] = {key: round(median(values), 3) for key, values in phases.items()}
        medians.append(stats)
    return {
        "turn_count": len(rows),
        "skipped_files": invalid,
        "medians": medians,
        **({} if summary else {"turns": rows}),
    }
