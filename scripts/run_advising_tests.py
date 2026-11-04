"""Run one advising scenario as a live chat-style transcript.

Usage:
  python scripts/run_advising_tests.py <model> <scenario_id>

Example:
  python scripts/run_advising_tests.py google/gemini-3.5-flash-lite incoming_chemistry_student
"""
from __future__ import annotations

import argparse
import html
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

SCENARIOS_DIR = ROOT / "benchmarks" / "scenarios"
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


def load_scenario(scenario_id: str) -> dict:
    path = SCENARIOS_DIR / f"{scenario_id}.json"
    if not path.is_file():
        known = sorted(p.stem for p in SCENARIOS_DIR.glob("*.json"))
        raise SystemExit(
            f"Unknown scenario {scenario_id!r}. Known: {', '.join(known) or '(none)'}"
        )
    scenario = json.loads(path.read_text(encoding="utf-8"))
    if scenario.get("id") != scenario_id:
        raise SystemExit(f"{path} id {scenario.get('id')!r} does not match filename")
    return scenario


def flatten_cards(course_events: list) -> list[dict]:
    cards = []
    for batch in course_events or []:
        for card in batch or []:
            if isinstance(card, dict):
                cards.append(card)
    return cards


def evaluate_turn(
    expected: dict,
    reply_text: str,
    tool_names: list[str],
    had_error: bool,
    course_events: list | None = None,
) -> dict:
    required = list(expected.get("tools") or [])
    forbidden = list(expected.get("tools_forbidden") or [])
    must_mention = list(expected.get("must_mention") or [])
    must_not_mention = list(expected.get("must_not_mention") or [])
    requires_cards = bool(expected.get("requires_cards"))
    lower_reply = (reply_text or "").lower()
    called = set(tool_names)
    cards = flatten_cards(course_events)

    missing_tools = [name for name in required if name not in called]
    forbidden_hit = [name for name in forbidden if name in called]
    missing_mentions = [s for s in must_mention if s.lower() not in lower_reply]
    forbidden_mentions = [s for s in must_not_mention if s.lower() in lower_reply]

    # Routing: tool contract only (errors counted under completion).
    routing_pass = not missing_tools and not forbidden_hit

    # Mentions: soft substring hints only — not proof of correctness.
    mention_pass = not missing_mentions and not forbidden_mentions

    has_cards = len(cards) > 0 or "show_courses" in called
    completion_pass = (
        not had_error
        and bool((reply_text or "").strip())
        and (has_cards if requires_cards else True)
    )

    return {
        "routing_pass": routing_pass,
        "mention_pass": mention_pass,
        "completion_pass": completion_pass,
        "missing_tools": missing_tools,
        "forbidden_tools_called": forbidden_hit,
        "missing_mentions": missing_mentions,
        "forbidden_mentions_found": forbidden_mentions,
        "had_error": had_error,
        "requires_cards": requires_cards,
        "card_count": len(cards),
    }


def turn_succeeded(turn_result: dict) -> bool:
    """True when a prior turn is usable as a dependency."""
    if turn_result.get("status") == "blocked":
        return False
    ev = turn_result.get("evaluation") or {}
    return bool(ev.get("completion_pass"))


def dependency_blockers(depends_on: list, turn_results: list[dict]) -> list[int]:
    blockers = []
    by_index = {t["index"]: t for t in turn_results}
    for dep in depends_on:
        prior = by_index.get(dep)
        if prior is None or not turn_succeeded(prior):
            blockers.append(dep)
    return blockers


def run_turn_live(history: list[Message], user_text: str, db_path: Path) -> dict:
    """Send one user turn; print tools and stream advisor text live."""
    history.append(Message(role="user", content=user_text))
    print(f"\nYou: {user_text}", flush=True)

    tool_calls = []
    tool_results = []
    course_events = []
    text_parts = []
    had_error = False
    error_message = None
    advisor_started = False
    original_execute = tools_module.execute_tool

    def capturing_execute(name, arguments, *, db_path):
        result = original_execute(name, arguments, db_path=db_path)
        tool_results.append({
            "name": name,
            "arguments": arguments,
            "result": result,
        })
        return result

    with (
        patch("server.llm.gemini_client.execute_tool", side_effect=capturing_execute),
        patch("server.llm.openrouter_client.execute_tool", side_effect=capturing_execute),
    ):
        for event in stream_chat(history, db_path=db_path):
            event_type = event.get("type")
            if event_type == "tool":
                name = event.get("name")
                arguments = event.get("arguments") or {}
                tool_calls.append({"name": name, "arguments": arguments})
                args_preview = json.dumps(arguments, ensure_ascii=False)
                if len(args_preview) > 120:
                    args_preview = args_preview[:117] + "..."
                print(f"[tool] {name} {args_preview}", flush=True)
            elif event_type == "text":
                chunk = event.get("text") or ""
                if not chunk:
                    continue
                if not advisor_started:
                    print("Advisor: ", end="", flush=True)
                    advisor_started = True
                print(chunk, end="", flush=True)
                text_parts.append(chunk)
            elif event_type == "courses":
                batch = event.get("courses") or []
                course_events.append(batch)
                codes = ", ".join(
                    c.get("code") or "?" for c in batch if isinstance(c, dict)
                )
                print(f"[cards] {codes or '(empty)'}", flush=True)
            elif event_type == "error":
                had_error = True
                error_message = event.get("message")
                print(f"\n[error] {error_message}", flush=True)

    if advisor_started:
        print(flush=True)
    elif not had_error:
        print("Advisor: (empty reply)", flush=True)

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


def expected_snapshot(expected: dict) -> dict:
    return {
        "tools": expected.get("tools") or [],
        "tools_forbidden": expected.get("tools_forbidden") or [],
        "must_mention": expected.get("must_mention") or [],
        "must_not_mention": expected.get("must_not_mention") or [],
        "requires_cards": bool(expected.get("requires_cards")),
        "behavior": expected.get("behavior"),
    }


def blocked_turn_record(index: int, turn: dict, blockers: list[int]) -> dict:
    expected = turn.get("expected") or {}
    reason = (
        f"Blocked: depends on turn(s) {blockers} which did not complete successfully."
    )
    print(f"\nYou: {turn['user']}", flush=True)
    print(f"[blocked] {reason}", flush=True)
    return {
        "index": index,
        "status": "blocked",
        "user": turn["user"],
        "assistant": None,
        "tools_called": [],
        "tool_results": [],
        "courses": [],
        "depends_on": list(turn.get("depends_on") or []),
        "blocked_by": blockers,
        "expected": expected_snapshot(expected),
        "evaluation": {
            "routing_pass": None,
            "mention_pass": None,
            "completion_pass": None,
            "had_error": False,
            "blocked": True,
            "reason": reason,
        },
        "error_message": None,
        "review_notes": None,
    }


def run_scenario(scenario: dict, db_path: Path) -> dict:
    history: list[Message] = []
    turn_results = []
    for index, turn in enumerate(scenario.get("turns") or [], start=1):
        depends_on = list(turn.get("depends_on") or [])
        blockers = dependency_blockers(depends_on, turn_results)
        if blockers:
            turn_results.append(blocked_turn_record(index, turn, blockers))
            continue

        user_text = turn["user"]
        expected = turn.get("expected") or {}
        outcome = run_turn_live(history, user_text, db_path)
        evaluation = evaluate_turn(
            expected,
            outcome["assistant"],
            [call["name"] for call in outcome["tools_called"]],
            outcome["had_error"],
            outcome["courses"],
        )
        turn_results.append({
            "index": index,
            "status": "ok",
            "user": user_text,
            "assistant": outcome["assistant"],
            "tools_called": outcome["tools_called"],
            "tool_results": outcome["tool_results"],
            "courses": outcome["courses"],
            "depends_on": depends_on,
            "expected": expected_snapshot(expected),
            "evaluation": evaluation,
            "error_message": outcome["error_message"],
            "review_notes": None,
        })

    graded = [t for t in turn_results if t.get("status") != "blocked"]
    blocked_count = len(turn_results) - len(graded)
    routing_passes = sum(1 for t in graded if t["evaluation"]["routing_pass"])
    mention_passes = sum(1 for t in graded if t["evaluation"]["mention_pass"])
    completion_passes = sum(1 for t in graded if t["evaluation"]["completion_pass"])
    graded_count = len(graded)
    return {
        "id": scenario.get("id"),
        "description": scenario.get("description"),
        "persona": scenario.get("persona"),
        "turns": turn_results,
        "summary": {
            "turn_count": len(turn_results),
            "graded_count": graded_count,
            "blocked_count": blocked_count,
            "routing_passes": routing_passes,
            "mention_passes": mention_passes,
            "completion_passes": completion_passes,
            "routing_all_pass": routing_passes == graded_count and graded_count > 0,
            "mention_all_pass": mention_passes == graded_count and graded_count > 0,
            "completion_all_pass": completion_passes == graded_count and graded_count > 0,
        },
    }


def _mark(value) -> str:
    if value is None:
        return "n/a"
    return "pass" if value else "fail"


def _badge_class(value) -> str:
    if value is None:
        return "na"
    return "pass" if value else "fail"


def render_cards_html(course_events: list) -> str:
    cards = flatten_cards(course_events)
    if not cards:
        return ""
    items = []
    for card in cards:
        code = html.escape(str(card.get("code") or "?"))
        title = html.escape(str(card.get("title") or ""))
        term = html.escape(str(card.get("term") or card.get("term_name") or ""))
        items.append(f"<li><strong>{code}</strong> — {title} <span class=\"term\">{term}</span></li>")
    return f'<ul class="cards">{"".join(items)}</ul>'


def render_html(payload: dict) -> str:
    scenario = payload["scenarios"][0]
    summary = scenario["summary"]
    rows = []
    for turn in scenario["turns"]:
        ev = turn["evaluation"]
        status = turn.get("status") or "ok"
        tools = ", ".join(c["name"] for c in turn.get("tools_called") or []) or "(none)"
        expected_tools = ", ".join(turn["expected"]["tools"]) or "(none)"
        cards_html = render_cards_html(turn.get("courses") or [])
        blocked_note = ""
        if status == "blocked":
            blocked_note = (
                f'<p class="blocked">{html.escape(ev.get("reason") or "Blocked")}</p>'
            )
            advisor_body = "(not run — blocked)"
        else:
            advisor_body = turn.get("assistant") or "(empty)"
        rows.append(f"""
<section class="turn {html.escape(status)}">
  <header>
    <span class="idx">Turn {turn['index']}</span>
    <span class="badge {_badge_class(None if status == 'blocked' else True)}">{html.escape(status)}</span>
    <span class="badge {_badge_class(ev.get('routing_pass'))}">routing {_mark(ev.get('routing_pass'))}</span>
    <span class="badge {_badge_class(ev.get('mention_pass'))}">mentions {_mark(ev.get('mention_pass'))}</span>
    <span class="badge {_badge_class(ev.get('completion_pass'))}">completion {_mark(ev.get('completion_pass'))}</span>
  </header>
  <div class="bubble you"><strong>You</strong><pre>{html.escape(turn['user'])}</pre></div>
  <div class="meta">tools: {html.escape(tools)} · expected: {html.escape(expected_tools)}</div>
  {blocked_note}
  <div class="bubble advisor"><strong>Advisor</strong><pre>{html.escape(advisor_body)}</pre></div>
  {cards_html}
  <p class="behavior">{html.escape(turn['expected'].get('behavior') or '')}</p>
  <p class="hint">Mentions = substring hints only, not factual accuracy.</p>
</section>
""")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>{html.escape(scenario['id'])} — advising run</title>
<style>
  body {{ font-family: ui-sans-serif, system-ui, sans-serif; max-width: 52rem; margin: 2rem auto; padding: 0 1rem; color: #1a1a1a; }}
  h1 {{ font-size: 1.25rem; margin-bottom: 0.25rem; }}
  .sub {{ color: #555; margin-bottom: 1.5rem; }}
  .score {{ background: #f4f4f5; padding: 0.75rem 1rem; border-radius: 8px; margin-bottom: 1.5rem; }}
  .turn {{ border: 1px solid #e4e4e7; border-radius: 10px; padding: 1rem; margin-bottom: 1rem; }}
  .turn.blocked {{ opacity: 0.85; border-style: dashed; }}
  .turn header {{ display: flex; gap: 0.5rem; align-items: center; margin-bottom: 0.75rem; flex-wrap: wrap; }}
  .idx {{ font-weight: 600; }}
  .badge {{ font-size: 0.75rem; padding: 0.15rem 0.5rem; border-radius: 999px; text-transform: uppercase; }}
  .badge.pass {{ background: #dcfce7; color: #166534; }}
  .badge.fail {{ background: #fee2e2; color: #991b1b; }}
  .badge.na {{ background: #e4e4e7; color: #52525b; }}
  .bubble {{ margin: 0.5rem 0; }}
  .bubble pre {{ white-space: pre-wrap; margin: 0.35rem 0 0; font-family: inherit; }}
  .you pre {{ background: #eff6ff; padding: 0.75rem; border-radius: 8px; }}
  .advisor pre {{ background: #fafafa; padding: 0.75rem; border-radius: 8px; border: 1px solid #eee; }}
  .meta, .hint {{ font-size: 0.85rem; color: #666; }}
  .behavior {{ font-size: 0.85rem; color: #444; font-style: italic; }}
  .blocked {{ color: #92400e; background: #fffbeb; padding: 0.5rem 0.75rem; border-radius: 6px; }}
  .cards {{ list-style: none; padding: 0; margin: 0.75rem 0; display: grid; gap: 0.35rem; }}
  .cards li {{ background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 8px; padding: 0.5rem 0.75rem; font-size: 0.9rem; }}
  .cards .term {{ color: #666; font-size: 0.8rem; }}
</style>
</head>
<body>
  <h1>{html.escape(scenario['id'])}</h1>
  <p class="sub">{html.escape(scenario.get('description') or '')}<br/>
  model: {html.escape(payload.get('model') or '')} · provider: {html.escape(payload.get('provider') or '')}<br/>
  started: {html.escape(payload.get('started_at') or '')}</p>
  <div class="score">
    Graded {summary['graded_count']}/{summary['turn_count']}
    (blocked {summary['blocked_count']}) ·
    Routing {summary['routing_passes']}/{summary['graded_count']} ·
    Mentions {summary['mention_passes']}/{summary['graded_count']}
    <span title="substring hints only">(hints)</span> ·
    Completion {summary['completion_passes']}/{summary['graded_count']}
  </div>
  {''.join(rows)}
</body>
</html>
"""


def slim_payload(payload: dict) -> dict:
    """JSON sidecar without bulky tool result bodies; keep card summaries."""
    slim = json.loads(json.dumps(payload))
    for scenario in slim.get("scenarios") or []:
        for turn in scenario.get("turns") or []:
            slim_results = []
            for item in turn.get("tool_results") or []:
                result = item.get("result") or {}
                summary = {"status": result.get("status")}
                if "matches" in result:
                    summary["match_count"] = len(result.get("matches") or [])
                    summary["titles"] = [
                        m.get("title") for m in (result.get("matches") or [])[:6]
                    ]
                if "message" in result:
                    summary["message"] = result.get("message")
                if "cards" in result:
                    summary["card_codes"] = [
                        c.get("code") for c in (result.get("cards") or [])[:12]
                    ]
                slim_results.append({
                    "name": item.get("name"),
                    "arguments": item.get("arguments"),
                    "result": summary,
                })
            turn["tool_results"] = slim_results
            slim_cards = []
            for card in flatten_cards(turn.get("courses") or []):
                slim_cards.append({
                    "code": card.get("code"),
                    "title": card.get("title"),
                    "term": card.get("term") or card.get("term_name"),
                })
            turn["courses"] = slim_cards
    return slim


def write_reports(payload: dict) -> tuple[Path, Path]:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    scenario_id = payload["scenarios"][0]["id"]
    base = RESULTS_DIR / f"{scenario_id}_{stamp}"
    json_path = base.with_suffix(".json")
    html_path = base.with_suffix(".html")

    json_path.write_text(
        json.dumps(slim_payload(payload), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    html_path.write_text(render_html(payload), encoding="utf-8")
    return html_path, json_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run one advising scenario with a live chat-style transcript.",
    )
    parser.add_argument("model", help="Model id (sets OPENROUTER_MODEL or MODEL from .env provider)")
    parser.add_argument("scenario_id", help="Scenario id matching benchmarks/scenarios/<id>.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    load_env_file(ENV_PATH)

    provider = os.environ.get("LLM_PROVIDER", "openrouter").strip().lower()
    if provider == "openrouter":
        os.environ["OPENROUTER_MODEL"] = args.model
    else:
        os.environ["MODEL"] = args.model

    scenario = load_scenario(args.scenario_id)
    db_path = database_path()
    if not db_path.is_file():
        raise SystemExit(f"Course database not found: {db_path}")

    print(f"=== {scenario['id']} | {args.model} ===", flush=True)
    print(f"provider={provider}  db={db_path}", flush=True)

    run_payload = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "provider": provider,
        "model": args.model,
        "database_path": str(db_path),
        "scenarios": [],
    }
    run_payload["scenarios"].append(run_scenario(scenario, db_path))
    run_payload["finished_at"] = datetime.now(timezone.utc).isoformat()

    html_path, json_path = write_reports(run_payload)
    summary = run_payload["scenarios"][0]["summary"]
    print("\n--- scorecard ---", flush=True)
    print(
        f"graded {summary['graded_count']}/{summary['turn_count']} "
        f"(blocked {summary['blocked_count']})",
        flush=True,
    )
    print(
        f"{summary['routing_passes']}/{summary['graded_count']} routing  "
        f"{summary['mention_passes']}/{summary['graded_count']} mentions(hints)  "
        f"{summary['completion_passes']}/{summary['graded_count']} completion",
        flush=True,
    )
    print(f"report: {html_path}", flush=True)
    print(f"json:   {json_path}", flush=True)

    if (
        summary["routing_all_pass"]
        and summary["mention_all_pass"]
        and summary["completion_all_pass"]
        and summary["blocked_count"] == 0
    ):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
