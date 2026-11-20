"""Runs one ``@isolated_tool`` tool call inside the tool's own environment (stdlib only, run as ``python -I``).

Protocol 1: a JSON request on stdin, a JSON reply on a private copy of stdout. fd 1 itself is pointed at stderr,
so prints from the tool or a C extension cannot corrupt the reply.
"""

import asyncio
import importlib.util
import json
import os
import sys
import threading
import time
import traceback
import types

_PROTOCOL = 1


def _load(name: str, path: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _serve(request: dict) -> dict:
    # abt is not installed here: expose only the decorator module and the tool API, so `from abt import isolated_tool`
    # in the tool works.
    shim = _load("abt.isolation", request["shim"])
    shim._credentials.update(request.get("credentials") or {})
    package = types.ModuleType("abt")
    # __path__ makes it a package so `abt.isolation` resolves.
    vars(package).update(__path__=[], isolated_tool=shim.isolated_tool)
    sys.modules["abt"] = package
    facade = _load("abt.tools", request["tools"])
    # ToolRuntime stays out: it lives in langchain.tools, which this environment does not install.
    vars(package).update({name: getattr(facade, name) for name in facade.__all__ if name != "ToolRuntime"})

    from langchain_core.tools import BaseTool, ToolException

    module = _load("_abt_isolated_tool", request["module"])
    tool = next(
        (v for v in vars(module).values() if isinstance(v, BaseTool) and v.name == request["tool"]),
        None,
    )
    if tool is None:
        return {"ok": False, "type": "LookupError", "message": f"tool {request['tool']!r} not found in the module"}
    try:
        from pydantic_core import to_jsonable_python

        # An async-only tool has no synchronous implementation, so invoke() would refuse it.
        value = tool.invoke(request["args"]) if tool.func is not None else asyncio.run(tool.ainvoke(request["args"]))
        return {"ok": True, "result": to_jsonable_python(value)}
    except ToolException as exc:
        return {"ok": False, "type": "ToolException", "message": str(exc), "tool_exception": True}
    except (Exception, SystemExit) as exc:  # a tool calling sys.exit() must still get a reply
        return {
            "ok": False,
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": "".join(traceback.format_exception(exc))[-4000:],
        }


def _exit_with_parent(parent: int) -> None:
    # A host that dies without cleaning up (SIGTERM on a plain `abt run`, SIGKILL, an OOM kill) cannot stop its worker.
    while os.getppid() == parent:
        time.sleep(1)
    os._exit(1)


def main() -> None:
    reply_channel = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    request = json.load(sys.stdin)
    if request.get("protocol") != _PROTOCOL:
        reply = {"ok": False, "type": "ProtocolError", "message": f"unsupported protocol {request.get('protocol')!r}"}
    else:
        threading.Thread(target=_exit_with_parent, args=(request["parent"],), daemon=True).start()
        reply = _serve(request)
    reply_channel.write(json.dumps(reply))
    reply_channel.flush()


if __name__ == "__main__":
    main()
