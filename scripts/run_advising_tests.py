"""Run multi-turn advising scenarios against the real chat stack.

Example:
  python scripts/run_advising_tests.py --scenario incoming_chemistry_student
  python scripts/run_advising_tests.py --all --model google/gemini-3.5-flash-lite
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.config import database_path
from server.llm import tools as tools_module
from server.routes.chat import Message
from server.services.chat import stream_chat

SCENARIOS_PATH = ROOT / "benchmarks" / "scenarios.json"
RESULTS_DIR = ROOT / "benchmarks" / "results"
ENV_PATH = ROOT / "server" / ".env"


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines into os.environ without overriding existing values."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def load_scenarios(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    scenarios = data.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise SystemExit(f"No scenarios found in {path}")
    return scenarios


def select_scenarios(scenarios: list[dict], scenario_id: str | None, run_all: bool) -> list[dict]:
    if run_all:
        return scenarios
    if not scenario_id:
        raise SystemExit("Pass --scenario <id> or --all")
    matched = [s for s in scenarios if s.get("id") == scenario_id]
    if not matched:
        known = ", ".join(s.get("id", "?") for s in scenarios)
        raise SystemExit(f"Unknown scenario {scenario_id!r}. Known: {known}")
    return matched


def evaluate_turn(expected: dict, reply_text: str, tool_names: list[str], had_error: bool) -> dict:
    required = list(expected.get("tools") or [])
    forbidden = list(expected.get("tools_forbidden") or [])
    must_mention = list(expected.get("must_mention") or [])
    must_not_mention = list(expected.get("must_not_mention") or [])
    lower_reply = reply_text.lower()
    called = set(tool_names)

    missing_tools = [name for name in required if name not in called]
    forbidden_hit = [name for name in forbidden if name in called]
    missing_mentions = [s for s in must_mention if s.lower() not in lower_reply]
    forbidden_mentions = [s for s in must_not_mention if s.lower() in lower_reply]

    routing_pass = not missing_tools and not forbidden_hit and not had_error
    mention_pass = not missing_mentions and not forbidden_mentions

    return {
        "routing_pass": routing_pass,
        "mention_pass": mention_pass,
        "missing_tools": missing_tools,
        "forbidden_tools_called": forbidden_hit,
        "missing_mentions": missing_mentions,
        "forbidden_mentions_found": forbidden_mentions,
        "had_error": had_error,
    }


def run_turn(history: list[Message], user_text: str, db_path: Path) -> dict:
    history.append(Message(role="user", content=user_text))
    tool_calls = []
    tool_results = []
    course_events = []
    text_parts = []
    had_error = False
    error_message = None

    original_execute = tools_module.execute_tool

    def capturing_execute(name, arguments, *, db_path):
        result = original_execute(name, arguments, db_path=db_path)
        tool_results.append({
            "name": name,
            "arguments": arguments,
            "result": result,
        })
        return result

    # Clients import execute_tool by name; patch both call sites.
    with (
        patch("server.llm.gemini_client.execute_tool", side_effect=capturing_execute),
        patch("server.llm.openrouter_client.execute_tool", side_effect=capturing_execute),
    ):
        for event in stream_chat(history, db_path=db_path):
            event_type = event.get("type")
            if event_type == "text":
                text_parts.append(event.get("text") or "")
            elif event_type == "tool":
                tool_calls.append({
                    "name": event.get("name"),
                    "arguments": event.get("arguments") or {},
                })
            elif event_type == "courses":
                course_events.append(event.get("courses") or [])
            elif event_type == "error":
                had_error = True
                error_message = event.get("message")

    reply_text = "".join(text_parts)
    history.append(Message(role="assistant", content=reply_text or "(empty reply)"))
    return {
        "assistant": reply_text,
        "tools_called": tool_calls,
        "tool_results": tool_results,
        "courses": course_events,
        "had_error": had_error,
        "error_message": error_message,
    }


def run_scenario(scenario: dict, db_path: Path) -> dict:
    history: list[Message] = []
    turn_results = []
    for index, turn in enumerate(scenario.get("turns") or [], start=1):
        user_text = turn["user"]
        expected = turn.get("expected") or {}
        print(f"  [{scenario['id']}] turn {index}: {user_text[:72]}{'…' if len(user_text) > 72 else ''}")
        outcome = run_turn(history, user_text, db_path)
        evaluation = evaluate_turn(
            expected,
            outcome["assistant"],
            [call["name"] for call in outcome["tools_called"]],
            outcome["had_error"],
        )
        turn_results.append({
            "index": index,
            "user": user_text,
            "assistant": outcome["assistant"],
            "tools_called": outcome["tools_called"],
            "tool_results": outcome["tool_results"],
            "courses": outcome["courses"],
            "expected": expected,
            "evaluation": evaluation,
            "error_message": outcome["error_message"],
            "review_notes": None,
        })
        status = "PASS" if evaluation["routing_pass"] and evaluation["mention_pass"] else "FAIL"
        print(
            f"    -> {status} tools={[c['name'] for c in outcome['tools_called']]} "
            f"routing={evaluation['routing_pass']} mention={evaluation['mention_pass']}"
        )

    routing_passes = sum(1 for t in turn_results if t["evaluation"]["routing_pass"])
    mention_passes = sum(1 for t in turn_results if t["evaluation"]["mention_pass"])
    return {
        "id": scenario.get("id"),
        "description": scenario.get("description"),
        "persona": scenario.get("persona"),
        "turns": turn_results,
        "summary": {
            "turn_count": len(turn_results),
            "routing_passes": routing_passes,
            "mention_passes": mention_passes,
            "routing_all_pass": routing_passes == len(turn_results),
            "mention_all_pass": mention_passes == len(turn_results),
        },
    }


def write_result(payload: dict) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    scenario_id = payload["scenarios"][0]["id"] if len(payload["scenarios"]) == 1 else "all"
    path = RESULTS_DIR / f"{scenario_id}_{stamp}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run advising chatbot scenario benchmarks.")
    parser.add_argument("--scenario", help="Scenario id from benchmarks/scenarios.json")
    parser.add_argument("--all", action="store_true", help="Run every scenario")
    parser.add_argument("--model", help="Override OPENROUTER_MODEL or MODEL for the selected provider")
    parser.add_argument(
        "--provider",
        choices=("openrouter", "gemini"),
        help="Override LLM_PROVIDER",
    )
    parser.add_argument(
        "--scenarios-file",
        type=Path,
        default=SCENARIOS_PATH,
        help="Path to scenarios JSON",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    load_env_file(ENV_PATH)

    if args.provider:
        os.environ["LLM_PROVIDER"] = args.provider
    if args.model:
        provider = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
        if provider == "openrouter":
            os.environ["OPENROUTER_MODEL"] = args.model
        else:
            os.environ["MODEL"] = args.model

    provider = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
    model = (
        os.environ.get("OPENROUTER_MODEL", "google/gemini-3.5-flash-lite")
        if provider == "openrouter"
        else os.environ.get("MODEL", "")
    )

    scenarios = select_scenarios(
        load_scenarios(args.scenarios_file),
        args.scenario,
        args.all,
    )
    db_path = database_path()
    if not db_path.is_file():
        raise SystemExit(f"Course database not found: {db_path}")

    print(f"Provider={provider} model={model} db={db_path}")
    run_payload = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "provider": provider,
        "model": model,
        "database_path": str(db_path),
        "scenarios_file": str(args.scenarios_file),
        "scenarios": [],
    }

    for scenario in scenarios:
        print(f"Running scenario {scenario['id']} ({len(scenario.get('turns') or [])} turns)")
        run_payload["scenarios"].append(run_scenario(scenario, db_path))

    run_payload["finished_at"] = datetime.now(timezone.utc).isoformat()
    out_path = write_result(run_payload)
    print(f"Wrote {out_path}")

    failures = [
        (scenario["id"], turn["index"])
        for scenario in run_payload["scenarios"]
        for turn in scenario["turns"]
        if not (turn["evaluation"]["routing_pass"] and turn["evaluation"]["mention_pass"])
    ]
    if failures:
        print(f"{len(failures)} turn(s) failed auto-checks: {failures}")
        return 1
    print("All auto-checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
