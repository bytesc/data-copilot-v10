import json
import re


def parse_json(raw: str) -> dict | None:
    text = raw.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    stripped = text
    for prefix in ('```json', '```'):
        if stripped.startswith(prefix):
            stripped = stripped[len(prefix):]
    for suffix in ('```',):
        if stripped.endswith(suffix):
            stripped = stripped[:-len(suffix)]
    stripped = stripped.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    # The model sometimes prefixes the fenced block with a sentence
    # ("Here is the JSON: ```json ... ```"), which the start-of-string strip
    # above misses (and whose closing fence the suffix strip removed). Fall back
    # to the first fenced block anywhere in the ORIGINAL text before giving up,
    # so a valid payload is not discarded (and made to burn the retry).
    match = re.search(r'```(?:json)?\s*\n?(.*?)```', text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1).strip())
        except json.JSONDecodeError:
            return None
    return None