import logging

from .tools.tools_def import engine, llm, read_only_engine

from .tools.copilot.sql_code import get_db_info_prompt

from utils.prompt_guard import UNTRUSTED_DATA_NOTICE
from utils.context_trim import call_with_context_retry, stream_with_context_retry, cap_text


def get_plain_chat_prompt(question, tables=None, selected_fields=None, level=0):
    data_prompt = get_db_info_prompt(read_only_engine, simple=True, example=False, tables=tables, selected_fields=selected_fields)
    database = "\nThe database content: \n" + cap_text(data_prompt, level) + "\n"

    # This endpoint is plain text Q&A: it never executes code, SQL, or tools, so
    # the prompt must not advertise callable functions. The previous wording
    # ("You can use the following functions" plus every function docstring) made
    # the model claim to run exe_sql/... and answer with results it never
    # produced.
    pre_prompt = """
You are a helpful assistant. Answer the user's question using only the database schema information provided below.

IMPORTANT: You cannot run code, execute SQL, call any function or tool, or read the actual rows of the database. Never claim to have queried the database or executed anything, and never present SQL or Python as if it had already run. If a full answer would require real data, say what would need to be queried instead of inventing a result.
"""
    prompt = UNTRUSTED_DATA_NOTICE + "\n\n" + pre_prompt + database + "question:" + cap_text(question, level)
    return prompt


def get_plain_chat(question: str, tables=None, selected_fields=None):
    ans = call_with_context_retry(lambda lvl: get_plain_chat_prompt(question, tables, selected_fields, level=lvl), llm)
    return ans.content


def get_plain_chat_stream(question: str, tables=None, selected_fields=None):
    prompt = get_plain_chat_prompt(question, tables, selected_fields)
    yield {"prompt_length": len(prompt)}
    for chunk, _ in stream_with_context_retry(lambda lvl: get_plain_chat_prompt(question, tables, selected_fields, level=lvl), llm):
        # reasoning-only deltas arrive as (None, reasoning); skip them so the
        # caller never concatenates None into its content buffer.
        if not chunk:
            continue
        yield chunk