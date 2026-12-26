"""The smallest possible MCP server: hands an agent a few tools over stdin and stdout, and logs each call."""
import json
import signal
import sys
import time

from cards.db import server

NUMBER, TEXT = {"type": "number"}, {"type": "string"}


def obj(properties: dict, required=None) -> dict:
    return {"type": "object", "properties": properties, "additionalProperties": False,
            "required": list(properties) if required is None else required}


def many(items: dict) -> dict:
    return {"type": "array", "items": items}


def one_of(*values) -> dict:
    return {"type": "string", "enum": list(values)}


def wrong(schema: dict, value, name="the call") -> str | None:
    """The first thing that does not fit the schema. Claude usually keeps to it, but nothing guarantees that."""
    kind = schema["type"]
    fits = {"object": dict, "array": list, "string": str, "number": (int, float), "integer": int}[kind]
    if not isinstance(value, fits) or isinstance(value, bool):
        return f"{name} must be {'an' if kind[0] in 'oa' else 'a'} {kind}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{name} must be one of {', '.join(map(str, schema['enum']))}"
    if kind == "object" and "properties" not in schema:          # a free-form object: the database checks what is in it
        return None
    if kind == "object":
        for k in schema["required"]:
            if k not in value:
                return f"{name} needs {k}"
        for k, v in value.items():
            if k not in schema["properties"]:
                return f"{name} has no {k}"
            if (fault := wrong(schema["properties"][k], v, k)):
                return fault
    if kind == "array":
        return next((f for i, v in enumerate(value) if (f := wrong(schema["items"], v, f"{name} {i + 1}"))), None)
    return None


def note(what: str, **more) -> None:
    with open(server.home() / "logs/work.log", "a") as f:
        f.write(json.dumps({"t": round(time.time(), 1), "what": what, **more}) + "\n")


def serve(tools: list, who: str) -> None:
    """tools: (name, description, input schema, function). A ValueError is told to the agent as a refusal."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))        # so a stopped render gives its lock back
    by_name = {t[0]: (t[2], t[3]) for t in tools}
    for line in sys.stdin:
        m = json.loads(line)
        if m.get("id") is None:
            continue
        reply = {"jsonrpc": "2.0", "id": m["id"]}
        if m["method"] == "initialize":
            reply["result"] = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
                               "serverInfo": {"name": "clip", "version": "1"}}
        elif m["method"] == "tools/list":
            reply["result"] = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s, _ in tools]}
        elif m["method"] == "tools/call":
            began, name, args, error = time.monotonic(), m["params"]["name"], m["params"].get("arguments") or {}, None
            try:
                schema, function = by_name[name]
                if (fault := wrong(schema, args)):
                    raise ValueError(fault)
                got = function(**args)
                content = [{"type": "text", "text": got if isinstance(got, str) else got["text"]}]
                if not isinstance(got, str):
                    content.append({"type": "image", "data": got["image"], "mimeType": "image/jpeg"})
                reply["result"] = {"content": content}
            except Exception as e:
                error = str(e) or repr(e)
                reply["result"] = {"content": [{"type": "text", "text": f"refused: {error}"}], "isError": True}
            note("tool", who=who, tool=name, took=round(time.monotonic() - began, 1), args=json.dumps(args)[:300], error=error)
        else:
            reply["error"] = {"code": -32601, "message": "no such method"}
        print(json.dumps(reply), flush=True)
