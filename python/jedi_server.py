#!/usr/bin/env python3
"""Async JSON-RPC style backend for jedi.vim.

Reads one JSON object per line from stdin and writes one JSON object per
line to stdout. Designed to be driven by Vim's job_start / ch_evalexpr.
"""

import json
import queue
import sys
import threading
import traceback
from pathlib import Path

import jedi
import parso
from jedi import cache as jedi_cache
from jedi import settings
from jedi.api.project import get_default_project
from jedi.inference import InferenceState


class _ScriptManager:
    """Build jedi.Script objects while reusing one InferenceState per path.

    Parsing is diffed against parso's module cache (keyed by path), and the
    InferenceState keeps inference results for imported modules across
    requests. Per-request counters must be reset: jedi caps a node at 300
    inferences via inferred_element_counts, so a reused state whose counters
    keep growing eventually drops results. memoize_cache keeps entries that
    reference the previous request's module values, so it is cleared when it
    grows past _MEMO_LIMIT.
    """

    _MEMO_LIMIT = 20000

    def __init__(self, server, maxsize=8):
        self._server = server
        self._maxsize = max(maxsize, 1)
        self._states = {}
        self._order = []
        self._reuse_ok = True

    def reset(self):
        self._states.clear()
        self._order.clear()

    def _state_for(self, path):
        key = str(path) if path is not None else ""
        state = self._states.get(key)
        if state is not None:
            self._order.remove(key)
            self._order.append(key)
            return state

        project = get_default_project(None if path is None else path.parent)
        state = InferenceState(project, environment=self._server.env, script_path=path)
        self._states[key] = state
        self._order.append(key)
        if len(self._order) > self._maxsize:
            oldest = self._order.pop(0)
            self._states.pop(oldest, None)
        return state

    def _make(self, state, code, path):
        script = object.__new__(jedi.Script)
        script._orig_path = path
        script.path = path
        script._inference_state = state
        module_node, code = state.parse_and_get_code(
            code=code,
            path=path,
            use_latest_grammar=bool(path is not None and path.suffix == ".pyi"),
            cache=False,
            diff_cache=settings.fast_parser,
            cache_path=settings.cache_directory,
        )
        script._module_node = module_node
        script._code_lines = parso.split_lines(code, keepends=True)
        script._code = code
        return script

    def _fallback(self, code, path):
        kwargs = {"code": code}
        if path is not None:
            kwargs["path"] = path
        if self._server.env is not None:
            kwargs["environment"] = self._server.env
        return jedi.Script(**kwargs)

    def get(self, code, path):
        p = Path(path).absolute() if path else None
        if self._reuse_ok:
            try:
                state = self._state_for(p)
                state.inferred_element_counts.clear()
                state.analysis.clear()
                state.reset_recursion_limitations()
                if sum(len(v) for v in state.memoize_cache.values()) > self._MEMO_LIMIT:
                    state.memoize_cache.clear()
                script = self._make(state, code, p)
                jedi_cache.clear_time_caches()
                return script
            except (AttributeError, TypeError):
                # jedi internals changed; fall back to public API for good.
                self._reuse_ok = False
                self.reset()
                sys.stderr.write(traceback.format_exc())
            except Exception:
                sys.stderr.write(traceback.format_exc())
        return self._fallback(code, p)


class JediServer:
    COALESCIBLE = ("complete", "complete_doc", "get_signature", "warmup")

    def __init__(self):
        self.env = None
        self._scripts = _ScriptManager(self)
        self._complete_seq = 0
        self._last_complete = None

    def set_virtual_env(self, path):
        """Configure jedi to use a virtual environment."""
        if not path:
            self.env = None
        else:
            try:
                self.env = jedi.create_environment(path, safe=False)
            except Exception:
                self.env = None
                sys.stderr.write(traceback.format_exc())
        # Environment changed: cached InferenceStates are stale.
        self._scripts.reset()

    def _script(self, code, path):
        return self._scripts.get(code, path)

    @staticmethod
    def _unpack(request):
        """Split a channel message into (req_id, method, params)."""
        # Vim's JSON channel protocol wraps each message as [id, expr].
        if isinstance(request, list) and len(request) == 2:
            req_id, payload = request
            if isinstance(payload, dict):
                return req_id, payload.get("method"), payload.get("params", {})
            if isinstance(payload, list) and len(payload) == 2:
                return req_id, payload[0], payload[1]
            return req_id, None, "invalid payload: %s" % payload
        if isinstance(request, dict):
            return request.get("id"), request.get("method"), request.get("params", {})
        return None, None, "invalid request: %s" % request

    def handle(self, request):
        req_id, method, params = self._unpack(request)
        if method is None and isinstance(params, str):
            return [req_id, params]
        return self._dispatch(req_id, method, params)

    def _dispatch(self, req_id, method, params):
        try:
            if method == "init":
                self.set_virtual_env(params.get("virtual_env"))
                env_desc = repr(self.env) if self.env is not None else None
                return [req_id, {"ok": True, "environment": env_desc}]

            if method == "complete":
                return [req_id, self._complete(params)]

            if method == "complete_doc":
                return [req_id, self._complete_doc(params)]

            if method == "warmup":
                self._warmup(params)
                return [req_id, {"ok": True}]

            if method == "goto":
                return [req_id, self._goto(params)]

            if method == "get_doc":
                return [req_id, self._get_doc(params)]

            if method == "get_signature":
                return [req_id, self._get_signatures(params)]

            return [req_id, "unknown method: %s" % method]
        except Exception:
            return [req_id, traceback.format_exc()]

    def handle_batch(self, requests):
        """Drop superseded requests, then answer the rest in arrival order."""
        unpacked = [self._unpack(r) for r in requests]

        keep = {}
        for i, (_, method, _) in enumerate(unpacked):
            if method in self.COALESCIBLE:
                keep.setdefault(method, []).append(i)

        superseded = set()
        for indices in keep.values():
            superseded.update(indices[:-1])
        # A queued warmup is pointless once real work is waiting.
        if any(method not in ("warmup", None) for _, method, _ in unpacked):
            superseded.update(keep.get("warmup", []))

        for i, (req_id, method, params) in enumerate(unpacked):
            if method is None and isinstance(params, str):
                self._write([req_id, params])
            elif i in superseded:
                self._write([req_id, {"superseded": True}])
            else:
                self._write(self._dispatch(req_id, method, params))

    def _complete(self, params):
        code = params.get("code", "")
        line = params.get("line", 1)
        column = params.get("column", 0)
        path = params.get("path")

        script = self._script(code, path)
        completions = script.complete(line, column)

        items = []
        for c in completions:
            items.append({
                "word": c.name,
                "abbr": c.name_with_symbols,
                "menu": c.description,
                "kind": c.type,
            })

        self._complete_seq += 1
        self._last_complete = (self._complete_seq, completions)
        return {"seq": self._complete_seq, "items": items}

    def _warmup(self, params):
        """Load the jedi infrastructure (builtins, typeshed stubs) up front.

        The first real completion in a fresh server otherwise pays for it.
        """
        try:
            script = self._script(params.get("code", ""), params.get("path"))
            script.complete(1, 0)
        except Exception:
            pass

    def _complete_doc(self, params):
        seq = params.get("seq")
        index = params.get("index")
        last = self._last_complete
        if last is None or last[0] != seq:
            return {"doc": ""}
        completions = last[1]
        if not isinstance(index, int) or index < 0 or index >= len(completions):
            return {"doc": ""}
        c = completions[index]
        try:
            doc = c.docstring()
        except Exception:
            doc = ""
        return {"doc": doc or "", "description": c.description}

    def _goto(self, params):
        code = params.get("code", "")
        line = params.get("line", 1)
        column = params.get("column", 0)
        path = params.get("path")
        goto_type = params.get("goto_type", "definition")

        script = self._script(code, path)
        if goto_type == "assignment":
            results = script.goto(line, column, follow_imports=True)
        elif goto_type == "type":
            results = script.infer(line, column)
        else:
            results = script.goto(line, column, follow_imports=True)

        out = []
        for d in results:
            module_path = d.module_path
            if module_path is None:
                continue
            out.append({
                "path": str(module_path),
                "line": d.line or 1,
                "column": d.column or 0,
                "description": d.description,
            })
        return out

    def _get_doc(self, params):
        code = params.get("code", "")
        line = params.get("line", 1)
        column = params.get("column", 0)
        path = params.get("path")

        script = self._script(code, path)
        results = script.help(line, column)
        docs = [r.docstring() for r in results if r.docstring()]
        return {"doc": "\n\n".join(docs) if docs else ""}

    def _get_signatures(self, params):
        code = params.get("code", "")
        line = params.get("line", 1)
        column = params.get("column", 0)
        path = params.get("path")

        script = self._script(code, path)
        signatures = script.get_signatures(line, column)

        out = []
        for s in signatures:
            out.append({
                "name": s.name,
                "to_string": s.to_string(),
                "params": [p.to_string() for p in s.params],
                "index": s.index,
            })
        return out

    def run(self):
        try:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(line_buffering=True)
        except Exception:
            pass

        lines = queue.Queue()

        def _reader():
            try:
                for line in sys.stdin:
                    lines.put(line)
            except Exception:
                pass
            finally:
                lines.put(None)

        threading.Thread(target=_reader, daemon=True).start()

        while True:
            first = lines.get()
            if first is None:
                return
            batch = [first]
            eof = False
            while True:
                try:
                    nxt = lines.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    eof = True
                    break
                batch.append(nxt)

            self._handle_lines(batch)
            if eof:
                return

    def _handle_lines(self, lines):
        requests = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                requests.append(json.loads(line))
            except json.JSONDecodeError as e:
                self._write({"error": "json decode: %s" % e})
        if requests:
            self.handle_batch(requests)

    def _write(self, obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    server = JediServer()
    server.run()
