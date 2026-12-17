"""Out-of-process worker for bounded symbolic evaluation on platforms without fork().

Reads one JSON request per line from stdin, invokes an allowlisted callable from
``codecalc.logic`` / ``codecalc.exact`` / ``codecalc.linalg``, and writes one
JSON result line to stdout.  No ``eval``, ``exec``, or ``pickle``; SymPy/Z3 are
only imported lazily when an evaluation request arrives.
"""

from __future__ import annotations

import importlib
import json
import sys

from . import errors

_ALLOWED_MODULES = frozenset({"codecalc.logic", "codecalc.exact", "codecalc.linalg"})
_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
_OOM_PAYLOAD = json.dumps(
    errors.error_result(errors.RESOURCE_EXHAUSTED, "expression exhausted the memory ceiling")
)


def _error_json(exc: BaseException) -> str:
    try:
        return json.dumps(
            errors.error_result(errors.classify(exc), f"{type(exc).__name__}: {exc}"[:2000])
        )
    except Exception:
        return '{"ok": false, "error": "evaluation failed"}'


def _invoke(req: dict) -> str:
    module = req.get("module")
    name = req.get("name")
    args = req.get("args", ())
    kwargs = req.get("kwargs", {})
    if module not in _ALLOWED_MODULES or not isinstance(name, str) or name.startswith("__"):
        return json.dumps(errors.error_result(errors.PERMISSION_DENIED, "target not allowlisted"))
    if not isinstance(args, (list, tuple)) or not isinstance(kwargs, dict):
        return json.dumps(errors.error_result(errors.VALIDATION, "invalid worker arguments"))
    try:
        mod = importlib.import_module(module)
        fn = getattr(mod, name, None)
        if not callable(fn):
            return json.dumps(errors.error_result(errors.VALIDATION, f"unknown callable {name!r}"))
        payload = json.dumps({"ok": True, "value": fn(*args, **kwargs)})
    except MemoryError:
        return _OOM_PAYLOAD
    except (Exception, SystemExit, KeyboardInterrupt) as exc:
        return _error_json(exc)
    if len(payload.encode("utf-8", "replace")) > _MAX_PAYLOAD_BYTES:
        return json.dumps(
            errors.error_result(errors.RESOURCE_EXHAUSTED, "expression output exceeded payload limit")
        )
    return payload


def main() -> None:
    out = sys.stdout.buffer
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            resp = _error_json(exc)
        else:
            resp = _invoke(req) if isinstance(req, dict) else '{"ok": false, "error": "bad request"}'
        out.write(resp.encode("utf-8", "replace") + b"\n")
        out.flush()


if __name__ == "__main__":
    main()
