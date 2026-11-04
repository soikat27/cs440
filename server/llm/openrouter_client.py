"""OpenRouter streaming chat and application-controlled course tool calls."""
import json
import logging
import os

import httpx

from server.llm.prompt import MAX_TOOL_CALLS, SYSTEM_INSTRUCTION
from server.llm.tools import TOOL_DECLARATIONS, execute_tool, split_display

logger = logging.getLogger(__name__)
CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


def _raise_openrouter_generation_failed(detail):
    """Log provider detail server-side; keep the client-facing error generic."""
    logger.error("OpenRouter generation failed: %s", detail)
    raise RuntimeError("OpenRouter generation failed")
TOOLS = [
    {"type": "function", "function": {
        "name": declaration["name"],
        "description": declaration["description"],
        "parameters": declaration["parameters_json_schema"],
    }}
    for declaration in TOOL_DECLARATIONS
]


def stream_reply(messages, *, db_path):
    """Yield text, tool activity, and course cards, retaining signatures in tool round trips."""
    history = [{"role": "system", "content": SYSTEM_INSTRUCTION}] + [
        {"role": message.role, "content": message.content} for message in messages
    ]
    calls_used = 0
    with httpx.Client(timeout=60) as client:
        while True:
            text_parts, reasoning_details, calls = [], [], {}
            completed = False
            with client.stream("POST", CHAT_URL, headers={
                "Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"],
            }, json={
                "model": os.environ.get("OPENROUTER_MODEL", "google/gemini-3.5-flash-lite"),
                "messages": history,
                "tools": TOOLS,
                "provider": {"require_parameters": True},
                "stream": True,
            }) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    # OpenRouter sends JSON data lines and SSE keepalive comments.
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        completed = True
                        break
                    event = json.loads(data)
                    if event.get("error"):
                        _raise_openrouter_generation_failed(event.get("error"))
                    for choice in event.get("choices", []):
                        if choice.get("finish_reason") == "error":
                            _raise_openrouter_generation_failed({
                                "finish_reason": choice.get("finish_reason"),
                                "native_finish_reason": choice.get("native_finish_reason"),
                                "error": choice.get("error"),
                                "message": (choice.get("message") or None),
                            })
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            text_parts.append(delta["content"])
                            yield delta["content"]
                        # Gemini signatures and other providers' reasoning blocks
                        # must be replayed intact, never shown as reply text.
                        reasoning_details.extend(delta.get("reasoning_details") or [])
                        for fragment in delta.get("tool_calls") or []:
                            index = fragment["index"]
                            if index not in calls:
                                if calls_used + len(calls) >= MAX_TOOL_CALLS:
                                    raise RuntimeError("Course tool call limit exceeded")
                                calls[index] = {"id": "", "type": "function", "function": {
                                    "name": "", "arguments": "",
                                }}
                            call = calls[index]
                            if fragment.get("id"):
                                call["id"] = fragment["id"]
                            function = fragment.get("function") or {}
                            for field in ("name", "arguments"):
                                call["function"][field] += function.get(field) or ""
            if not completed:
                raise RuntimeError("OpenRouter stream ended before completion")
            if not calls:
                if not text_parts:
                    raise RuntimeError("OpenRouter returned no reply")
                return

            tool_calls = [calls[index] for index in sorted(calls)]
            assistant = {"role": "assistant", "content": "".join(text_parts) or None,
                         "tool_calls": tool_calls}
            if reasoning_details:
                assistant["reasoning_details"] = reasoning_details
            history.append(assistant)
            calls_used += len(tool_calls)
            for call in tool_calls:
                if not call["id"] or not call["function"]["name"]:
                    raise RuntimeError("OpenRouter returned an incomplete tool call")
                function = call["function"]
                arguments = json.loads(function["arguments"])
                if not isinstance(arguments, dict):
                    raise RuntimeError("OpenRouter returned invalid tool arguments")
                yield {"type": "tool", "name": function["name"], "arguments": arguments}
                result, display = split_display(function["name"], execute_tool(function["name"], arguments, db_path=db_path))
                if display:
                    yield display
                history.append({"role": "tool", "tool_call_id": call["id"],
                                "content": json.dumps(result)})
