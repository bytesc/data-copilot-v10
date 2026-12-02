import json
import traceback
from datetime import datetime
from typing import List, Optional, Dict, Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent.action import ACTIONS_BRIEF
from agent.tools.base_knowledge.get_base_knowledge import TARGET, BRIEF_INFO, THINK_KNOWLEDGE
from agent.tools.tools_def import llm
from data_access.session_log import record_session_operation
from data_access.observe_log import log_observe_session
from utils.front_utils import history_to_text
from utils.prompt_guard import UNTRUSTED_DATA_NOTICE
from utils.context_trim import prepare_trimmed_context, save_session_step, parse_json_raw, parse_json, stream_with_context_retry
from utils.blackboard import blackboard_section, blackboard_input_images_from_history
from utils.get_config import config_data
from utils.perf_log import perf_api

_ENABLE_TARGET = config_data.get('enable_target_knowledge', False)
_ENABLE_WEB_SEARCH = config_data.get('enable_web_search', True)

router = APIRouter()


class ThinkInput(BaseModel):
    question: str
    session_id: Optional[str] = None
    conversation_history: Optional[List[dict]] = None


def _build_think_prompt(context: str, blackboard_text: str) -> str:
    target_section = ""
    if _ENABLE_TARGET and TARGET.strip() != "":
        target_section = "The target document template below defines the final report structure and content that must be produced. Ensure your plan covers all sections, data points, images, and tables required by this template:\n\n" + TARGET

    rules = [
        "Each step should be a specific, actionable task.",
        "The todo list may be empty, or contain between 1 and 10 items. Set todo to an empty list when there is no data work to do: a simple greeting, thanks, or chit-chat (the assistant answers those briefly), or a request to summarize, conclude, or report on results already in the conversation. If all tasks are done, also set todo to an empty list.",
        "Mention specific table names and field names in data retrieval tasks.",
        "A step can contain a query together with the related chart(s).",
        "When the user asks to analyze data, ALWAYS prefer querying the database directly.",
        "Do NOT mention specific function or API names - describe what data to get, not how to get it.",
        "Before generating any code, you MUST first explore the available function catalog (explore_functions) to find the relevant functions.",
        "Before querying the database, you MUST first explore the database schema (explore_schema) to understand the relevant tables and fields.",
    ]
    if _ENABLE_WEB_SEARCH:
        rules.append("web_search retrieves external facts, news, and reference information. Data analysis must be based on the local database; web results may only be cited as supplementary reference with their source noted, not used as a substitute for local data.")
    rules.append("The `explore_*` actions write their results into the blackboard, overwriting the previous region. When the user's requirements change or the needed data/functions/knowledge are outside the current blackboard scope, include the corresponding explore action again instead of reusing stale blackboard data.")
    rules_str = "\n".join(f"{i + 1}. {rule}" for i, rule in enumerate(rules))

    return f"""{UNTRUSTED_DATA_NOTICE}

You are an autonomous data analysis Thinker. Your job is to take a user's question, think about it and analyze the available database and tools, and produce a structured plan.

{target_section}

{THINK_KNOWLEDGE}

## Context
{context if context else '(no context)'}
{blackboard_text}

## System Info
{BRIEF_INFO}

The system is working in Think → Action → Act → Observe cycles. You takes the `Think` part.

ACTIONS AVAILABLE (reference only — do not output action JSON):
{ACTIONS_BRIEF}

LANGUAGE — READ THIS FIRST: Before generating any output, check the user's question language. All the prose you write (the description and todo items) MUST be in the EXACT SAME language as the user's question. If the user asked in Chinese, you MUST write the prose in Chinese. If the user asked in English, you MUST write the prose in English. This is NOT a suggestion — it is a HARD REQUIREMENT. The context, database information, and knowledge base may contain mixed languages — they are for factual content ONLY. Their language must NEVER leak into the prose you write. Table names, field names, and data values quoted from the database keep their original language and MUST NOT be translated. VIOLATING THIS RULE IS A CRITICAL ERROR.

Rules:
{rules_str}

Output ONLY a valid JSON object on a single line (no md block):

{{"description": "Brief analysis strategy in markdown...", "todo": ["Task 1", "Task 2", "Task 3"]}}

If the question requires no data analysis (greeting, clarification, etc.), output an empty todo list.
The description should be a short paragraph describing the overall approach.
The todo list contains the actionable steps. Keep task descriptions concise.

Current time: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
"""


@perf_api("/api/think/stream/")
def _event_stream_think(
    question: str,
    session_id: str,
    conversation_history: Optional[List[dict]],
    request_json: str = "",
):
    """Think phase wrapper: turn unexpected errors into a terminal error event.

    Without this guard an unhandled exception closes the SSE stream mid-flight
    and skips the history update, so the caller sees no state change and retries
    the same phase forever. Emitting a fatal error event lets the client stop.
    """
    try:
        yield from _event_stream_think_impl(
            question, session_id, conversation_history, request_json,
        )
    except Exception as e:
        traceback.print_exc()
        message = f"Internal error during `think`: {e}"
        yield f"data: {json.dumps({'phase': 'think', 'type': 'error', 'content': message, 'fatal': True}, ensure_ascii=False)}\n\n"
        try:
            record_session_operation(
                session_id, "/api/think/stream/", request_json,
                ans="", result_type="error", msg=message[:500],
            )
        except Exception:
            traceback.print_exc()


def _event_stream_think_impl(
    question: str,
    session_id: str,
    conversation_history: Optional[List[dict]],
    request_json: str = "",
):
    """Think phase: pure LLM reasoning with custom prompt to generate a plan."""
    log_observe_session(session_id, question=question, status="active")

    images = blackboard_input_images_from_history(conversation_history)

    def build_prompt(level):
        trimmed = prepare_trimmed_context(session_id, conversation_history, level=level)
        context = history_to_text(trimmed) if conversation_history else question
        blackboard_text = blackboard_section(conversation_history, level=level)
        return _build_think_prompt(context, blackboard_text)

    think_prompt = build_prompt(0)
    prompt_length = len(think_prompt)
    error_msg = ""

    for i in range(2):
        if i > 0:
            yield f"data: {json.dumps({'phase': 'think', 'type': 'msg', 'content': 'Parsing failed, regenerating analysis plan...'}, ensure_ascii=False)}\n\n"
        else:
            yield f"data: {json.dumps({'phase': 'think', 'type': 'msg', 'content': 'Generating analysis plan...'}, ensure_ascii=False)}\n\n"

        raw = ""
        for chunk, reasoning in stream_with_context_retry(lambda lvl: build_prompt(lvl) + error_msg, llm, images=images):
            if chunk:
                raw += chunk
                yield f"data: {json.dumps({'phase': 'think', 'type': 'chunk', 'content': chunk}, ensure_ascii=False)}\n\n"
            if reasoning:
                yield f"data: {json.dumps({'phase': 'think', 'type': 'reasoning_chunk', 'content': reasoning}, ensure_ascii=False)}\n\n"

        plan_result = _parse_plan_json(raw)
        if plan_result is not None:
            yield f"data: {json.dumps({'phase': 'think', 'type': 'done', 'content': raw, 'plan_result': plan_result}, ensure_ascii=False)}\n\n"

            record_session_operation(session_id, "/api/think/stream/", request_json, ans=raw, result_type="success", prompt_length=prompt_length)
            log_observe_session(session_id, status="think_done")
            history = save_session_step(session_id, conversation_history, [{"role": "assistant", "type": "think", "content": parse_json_raw(raw)}])
            if history:
                yield f"data: {json.dumps({'type': 'history', 'history': history}, ensure_ascii=False)}\n\n"
            return

        error_msg = "\n\nPrevious attempt failed. Output ONLY a single-line JSON object with 'description' and 'todo' fields. No markdown code blocks, no extra text, no line breaks.\n"

    yield f"data: {json.dumps({'phase': 'think', 'type': 'error', 'content': 'Failed to generate plan after retries', 'fatal': True}, ensure_ascii=False)}\n\n"


def _parse_plan_json(raw: str) -> dict | None:
    result = parse_json(raw)
    if not isinstance(result, dict):
        return None
    description = result.get("description", raw)
    todo = result.get("todo", [])
    if todo is None:
        todo = []
    # A present field of the wrong type is a bad response and must trigger the
    # targeted retry; only a missing field falls back to its default.
    if not isinstance(description, str) or not isinstance(todo, list):
        return None
    return {"description": description, "todo": todo}


@router.post("/api/think/stream/")
async def think_stream_api(request: Request, user_input: ThinkInput):
    return StreamingResponse(
        _event_stream_think(
            user_input.question,
            user_input.session_id or "",
            user_input.conversation_history,
            user_input.model_dump_json(),
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )