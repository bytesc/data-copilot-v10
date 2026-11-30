"""Sandbox child entry point (layers 2, 3 and 5).

Spawned once per execution by ``executor.py`` with ``python -E -s -u runner.py
<job.json>``. It:

1. isolates stdout (the JSON-lines protocol channel) from the generated code's
   own ``print`` output, which is redirected to stderr;
2. configures matplotlib (Agg backend + Chinese font) in a fresh process, so
   figures/rcParams never leak across executions;
3. applies resource limits and starts the orphan watchdog;
4. builds a whitelist namespace (tool functions + pre-imported libraries) and
   ``exec``s the reviewed code there, never in the main process;
5. streams every yielded item back as one JSON line, converting DataFrames to
   CSV.
"""

import json
import os
import sys
import threading
import traceback
import types
from datetime import datetime

# Make both this directory (for ``limits``) and the project root importable.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_PROJECT_ROOT = os.path.abspath(os.path.join(_HERE, *([os.pardir] * 5)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# Must be set before matplotlib is imported anywhere.
os.environ["MPLBACKEND"] = "Agg"

_PROTOCOL = None


def _setup_protocol():
    """Return a file object for the protocol channel (the real stdout).

    fd 1 is re-pointed at stderr so anything the generated code prints (or any
    library warning) cannot corrupt the protocol; the original stdout is kept on
    a duplicated descriptor.
    """
    fd = os.dup(1)
    os.dup2(2, 1)
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    # stdin carries the parent's replies to our LLM-proxy requests; JSON-RPC over
    # the pipe is UTF-8, so pin the codec instead of the (possibly GBK) locale.
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    return os.fdopen(fd, "w", encoding="utf-8", buffering=1, newline="\n")


def _emit(obj):
    _PROTOCOL.write(json.dumps(obj, ensure_ascii=False))
    _PROTOCOL.write("\n")
    _PROTOCOL.flush()


def _serialize(item, max_rows, max_bytes):
    import pandas as pd

    if isinstance(item, pd.DataFrame):
        original_rows = int(len(item))
        df = item
        truncated = original_rows > max_rows
        if truncated:
            df = df.head(max_rows)
        csv = df.to_csv()
        while len(csv.encode("utf-8")) > max_bytes and len(df) > 1:
            df = df.head(max(1, len(df) // 2))
            truncated = True
            csv = df.to_csv()
        if len(csv.encode("utf-8")) > max_bytes:
            return {"t": "str", "v": "[DataFrame too large to transfer]"}
        return {"t": "df", "v": csv, "truncated": truncated, "rows": original_rows}

    if isinstance(item, str):
        return {"t": "str", "v": item}
    if item is None or isinstance(item, (bool, int, float)):
        return {"t": "json", "v": item}
    try:
        json.dumps(item, ensure_ascii=False)
        return {"t": "json", "v": item}
    except (TypeError, ValueError):
        return {"t": "str", "v": str(item)}


class SandboxEnvironmentError(RuntimeError):
    """Raised when the child cannot build the libraries/tools it needs to run."""


def _apply_sys_path(job):
    """Restore the parent's module search paths inside this child process.

    The child is spawned with ``-E -s`` and a scrubbed environment, so a library
    the parent resolves through the user site-packages (``~/.local/...``) or
    ``PYTHONPATH`` would otherwise be invisible here and crash the run. The parent
    passes its own ``sys.path`` in the job; adding the missing entries restores
    parity WITHOUT re-enabling user site or inheriting environment variables.
    """
    for path in job.get("sys_path") or []:
        if isinstance(path, str) and path and path not in sys.path:
            sys.path.append(path)


def _build_namespace():
    import datetime as _datetime
    import json as _json
    import math
    import re as _re

    namespace = {
        "math": math, "json": _json, "re": _re, "datetime": _datetime,
    }

    missing = []
    try:
        import numpy as np
        namespace["np"] = np
    except Exception as exc:
        missing.append(f"numpy ({type(exc).__name__}: {exc})")
    try:
        import pandas as pd
        namespace["pd"] = pd
    except Exception as exc:
        missing.append(f"pandas ({type(exc).__name__}: {exc})")
    try:
        import matplotlib
        namespace["matplotlib"] = matplotlib
    except Exception as exc:
        missing.append(f"matplotlib ({type(exc).__name__}: {exc})")
    try:
        import matplotlib.pyplot as plt
        namespace["plt"] = plt
    except Exception as exc:
        missing.append(f"matplotlib.pyplot ({type(exc).__name__}: {exc})")
    try:
        import PIL
        namespace["PIL"] = PIL
    except Exception as exc:
        missing.append(f"PIL ({type(exc).__name__}: {exc})")
    try:
        import seaborn as sns
        namespace["sns"] = sns
    except Exception as exc:
        missing.append(f"seaborn ({type(exc).__name__}: {exc})")

    # A missing library is an environment problem, not a code problem: report it
    # as a clean terminal error instead of letting the import crash the process
    # (which the parent would misreport as a resource-limit kill).
    if missing:
        raise SandboxEnvironmentError(
            "sandbox environment is missing required libraries: "
            + "; ".join(missing)
        )

    # Chinese font for this fresh process only.
    try:
        from agent.tools.copilot.utils.mpl_chinese_font import setup_chinese_font
        setup_chinese_font()
    except Exception:  # pragma: no cover - font is best effort
        pass

    # Never block on a GUI window even though Agg already makes show a no-op.
    try:
        plt.show = lambda *args, **kwargs: None
    except Exception:  # pragma: no cover
        pass

    # Whitelisted tool functions promised to the LLM.
    try:
        from agent.tools.get_function_info import FUNCTION_DICT
        namespace.update(FUNCTION_DICT)
    except Exception as exc:
        raise SandboxEnvironmentError(f"failed to load tool functions: {exc}") from exc

    try:
        from agent.tools import tools_def
        # `exe_mcp` is intentionally absent: it comes from FUNCTION_DICT above
        # (which omits it when `enable_mcp` is false), so this fallback must not
        # re-introduce it when MCP is disabled.
        for name in ("exe_sql", "load_data", "explain_data",
                     "get_save_image_path", "search_web",
                     "fetch_webpage"):
            func = getattr(tools_def, name, None)
            if func is not None:
                namespace.setdefault(name, func)
    except Exception:  # pragma: no cover
        pass

    return namespace


def _apply_llm_selection(selection):
    """Apply the parent request's model/Depth/Style inside this fresh process.

    The contextvars that carry the per-request model selection reset to their
    defaults in a new interpreter, so the LLM-backed tool functions would use the
    first configured model instead of the one the user chose. The parent passes
    the selected values in the job; re-applying them here restores parity.
    Best-effort: an invalid/absent selection falls back to the model defaults.
    """
    if not isinstance(selection, dict):
        return
    try:
        from agent.utils.llm_access.LLM import apply_request_selection
        apply_request_selection(
            selection.get("model"),
            selection.get("reasoning_effort"),
            selection.get("style"),
            selection.get("use_images"),
        )
    except Exception as exc:  # pragma: no cover - selection is best effort
        print(f"[sandbox] WARNING: failed to apply LLM selection: {exc}", flush=True)


# --------------------------------------------------------------------------- #
# LLM proxy bridge
#
# The child never holds an API key. Every LLM call made by a whitelisted tool
# (explain_data, predict_hdb_price) is forwarded to the PARENT over the protocol
# channel (stdout) as a ``llm_request`` line; the parent, which owns the key,
# performs the real request and writes the answer back over the child's stdin as
# a ``llm_response`` line. The key therefore never enters the sandbox process.
# --------------------------------------------------------------------------- #
_rpc_lock = threading.Lock()
_rpc_next_id = 0
_rpc_events = {}
_rpc_replies = {}
# Set from the sandbox job's ``limits.timeout`` in _execute (no in-code default).
_RPC_TIMEOUT = None


def _rpc_reader_loop():
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(msg, dict):
                continue
            rid = msg.get("id")
            with _rpc_lock:
                _rpc_replies[rid] = msg
                event = _rpc_events.get(rid)
            if event is not None:
                event.set()
    except Exception:
        pass


def _start_rpc_reader():
    thread = threading.Thread(target=_rpc_reader_loop, name="sandbox-rpc", daemon=True)
    thread.start()
    return thread


def _rpc_call(payload):
    """Send one LLM request to the parent and block until its reply arrives."""
    global _rpc_next_id
    with _rpc_lock:
        _rpc_next_id += 1
        rid = _rpc_next_id
        event = threading.Event()
        _rpc_events[rid] = event
    _emit({"t": "llm_request", "id": rid, "payload": payload})
    if not event.wait(timeout=_RPC_TIMEOUT):
        with _rpc_lock:
            _rpc_events.pop(rid, None)
            _rpc_replies.pop(rid, None)
        raise RuntimeError("sandbox: LLM proxy timed out waiting for the parent")
    with _rpc_lock:
        _rpc_events.pop(rid, None)
        reply = _rpc_replies.pop(rid, {})
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error") or "sandbox: LLM proxy request failed")
    return reply.get("content", "")


class _ProxyResponse:
    def __init__(self, content):
        message = types.SimpleNamespace(content=content)
        self.choices = [types.SimpleNamespace(message=message)]


class _ProxyCompletions:
    def create(self, **kwargs):
        return _ProxyResponse(_rpc_call(kwargs))


class _ProxyChat:
    def __init__(self):
        self.completions = _ProxyCompletions()


class _ProxyClient:
    def __init__(self):
        self.chat = _ProxyChat()


def _install_llm_proxy():
    """Route all in-child LLM clients to the parent (key stays in the parent)."""
    try:
        from agent.utils.llm_access import LLM as _LLM

        def _proxy_get_client(model_id=None):
            return _ProxyClient()

        _LLM._get_client = _proxy_get_client
    except Exception as exc:  # pragma: no cover - best effort
        print(f"[sandbox] WARNING: failed to install LLM proxy: {exc}", flush=True)


def _install_guard(job):
    project_root = job.get("project_root") or os.getcwd()
    try:
        import guard as _guard
    except Exception as exc:  # pragma: no cover - guard.py is next to this file
        print(f"[sandbox] WARNING: guard module unavailable: {exc}", flush=True)
        return

    def _on_deny(kind, detail):
        # Forward the refusal to the PARENT, which owns the audit log and knows
        # the session id. Sent on the protocol channel so it is recorded even if
        # the generated code catches the PermissionError and keeps running. Must
        # never raise: reporting is best-effort.
        try:
            _emit({
                "t": "denied",
                "kind": kind,
                "detail": detail,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            })
        except Exception:
            pass

    try:
        _guard.install_guard(job.get("guard") or {}, project_root, on_deny=_on_deny)
    except Exception as exc:
        print(f"[sandbox] WARNING: failed to install guard: {exc}", flush=True)


def _execute(job):
    global _RPC_TIMEOUT
    code = job.get("code") or ""
    limits = job.get("limits") or {}
    # Reuse the sandbox timeout as the LLM-proxy wait budget (config-driven).
    _RPC_TIMEOUT = float(limits["timeout"])
    max_rows = int(job["max_df_rows"])
    max_bytes = int(job["max_line_mb"]) * 1024 * 1024

    _apply_sys_path(job)
    _apply_llm_selection(job.get("llm_selection"))
    # Import the heavy libraries BEFORE starting the stdin reply reader: a
    # background thread blocked on a stdin read concurrently with numpy's first
    # import deadlocks on some platforms. All heavy imports are cached here, and
    # tool code does not import new heavy modules at call time. Any failure here
    # is an ENVIRONMENT problem, so it is reported as such and never crashes the
    # child (a bare traceback/exit would look like a resource-limit kill).
    try:
        namespace = _build_namespace()
    except SandboxEnvironmentError as exc:
        _emit({"t": "error", "kind": "environment_error", "msg": str(exc)})
        return
    except Exception as exc:  # pragma: no cover - unexpected setup failure
        _emit({
            "t": "error",
            "kind": "environment_error",
            "msg": f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
        })
        return

    _start_rpc_reader()
    _install_llm_proxy()
    # Install the runtime guard LAST, immediately before the generated code runs,
    # so import-time library reads above are unaffected.
    _install_guard(job)
    try:
        exec(compile(code, "<llm_generated_code>", "exec"), namespace)
        func = namespace.get("func")
        if not callable(func):
            _emit({"t": "error", "kind": "no_func", "msg": "generated code did not define a callable named 'func'"})
            return
        for item in func():
            _emit(_serialize(item, max_rows, max_bytes))
        _emit({"t": "done"})
    except SyntaxError as exc:
        _emit({
            "t": "error",
            "kind": "syntax_error",
            "msg": f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
        })
    except Exception as exc:
        _emit({
            "t": "error",
            "kind": "runtime_error",
            "msg": f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
        })


def main(argv):
    global _PROTOCOL
    _PROTOCOL = _setup_protocol()

    # Fail closed: if anything about the job is unreadable, report and exit.
    try:
        with open(argv[1], "r", encoding="utf-8") as handle:
            job = json.load(handle)
    except Exception as exc:
        _emit({"t": "error", "kind": "job_error", "msg": f"failed to read sandbox job: {exc}"})
        return 1

    limits = job.get("limits") or {}
    import limits as _limits

    _limits.set_process_limits(
        max_memory_mb=limits.get("max_memory_mb"),
        cpu_seconds=limits.get("cpu_seconds"),
        max_processes=limits.get("max_processes"),
        max_file_mb=limits.get("max_file_mb"),
    )
    _limits.start_orphan_watchdog()

    cwd = job.get("project_root")
    if cwd and os.path.isdir(cwd):
        os.chdir(cwd)

    _execute(job)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
