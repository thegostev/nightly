"""One isolated Nightly attempt. Only the local Ollama daemon receives chat requests."""
from functools import partial
import http.client
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


def chat(model, messages, tools):
    """Fixed destination, no environment proxy, redirects, CLI or provider retry."""
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=600)
    try:
        body = json.dumps(dict(model=model, messages=messages, tools=tools, stream=False))
        conn.request("POST", "/api/chat", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Ollama HTTP {response.status}")
        data = json.load(response)
        if data.get("error"):
            raise RuntimeError(data["error"])
        return data["message"]
    finally:
        conn.close()


def schema(name, description, *fields):
    return dict(name=name, description=description, parameters={
        "type": "object", "properties": {k: {"type": "string"} for k in fields},
        "required": list(fields), "additionalProperties": False})


def repo_tools(protected, plan):
    """Expose file operations and a fixed git workflow, never a command interpreter."""
    blocked = {p.strip("/").casefold() for p in protected} | {".git", ".env", ".secrets"}
    changed = set()

    def checked(path):
        p = Path(path)
        if (p.is_absolute() or not p.parts or ".." in p.parts
                or any(part.casefold() in blocked for part in p.parts)
                or any(str(q).casefold() in blocked or q.is_symlink() for q in (p, *p.parents))
                or (p.exists() and (not p.is_file() or p.stat().st_nlink != 1))):
            raise ValueError("Invalid or protected path")
        return p

    def list_files():
        files = []
        for root, dirs, names in os.walk("."):
            dirs[:] = sorted(d for d in dirs if d.casefold() not in blocked and not d.startswith("."))
            for name in sorted(names):
                try:
                    files.append(str(checked(Path(root) / name)))
                except ValueError:
                    continue
        return "\n".join(files)

    def read_file(path):
        return checked(path).read_text()

    def write_file(path, text):
        p = checked(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        changed.add(str(p))
        return "Written"

    def replace_text(path, old, new):
        text = read_file(path)
        if not old or text.count(old) != 1:
            raise ValueError("Expected one exact match")
        return write_file(path, text.replace(old, new))

    def commit(message):
        if not changed:
            raise ValueError("No edits to commit")
        for p in changed:
            checked(p)
        for args in [["add"], ["commit", "-m", message]]:
            result = subprocess.run(["git", "--literal-pathspecs", *args, "--", *sorted(changed)],
                                    capture_output=True, text=True, timeout=300)
            if result.returncode:
                raise ValueError((result.stdout + result.stderr)[-4000:])
        changed.clear()
        return result.stdout

    tools = {}
    def add(fn, description, *fields):
        tools[fn.__name__] = (schema(fn.__name__, description, *fields), fn)

    add(list_files, "List repository files")
    add(read_file, "Read a repository file", "path")
    if not plan:
        add(write_file, "Create or overwrite a file", "path", "text")
        add(replace_text, "Replace one exact substring", "path", "old", "new")
        add(commit, "Commit files edited since the last commit", "message")
    return tools


def web_tools(client):
    """Only vetted Heim web tools, even if the server advertises more."""
    def invoke(tool, /, **args):
        return client.call_tool(tool, args)

    return {t["name"]: (dict(name=t["name"], description=t["description"],
                             parameters=t["inputSchema"]),
                        partial(invoke, t["name"]))
            for t in client.list_tools() if t["name"] in {"web_search", "web_fetch"}}


def solve(job, tools):
    messages = [{"role": "system", "content": job["system"]},
                {"role": "user", "content": job["prompt"]}]
    definitions = [{"type": "function", "function": spec} for spec, _ in tools.values()]
    for _ in range(job["turns"]):
        reply = chat(job["model"], messages, definitions)
        if not reply.get("tool_calls"):
            if not reply.get("content", "").strip():
                raise RuntimeError("Empty Ollama answer")
            return reply["content"]
        messages.append(reply)
        for call in reply["tool_calls"]:
            fn = call["function"]
            name = fn["name"]
            try:
                result = tools[name][1](**fn["arguments"])
            except (KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
                result = f"Tool error: {exc}"
            messages.append(dict(role="tool", tool_name=name, content=result[:48000]))
    raise RuntimeError("Reached max turns")


def main(job):
    if job["mode"] != "errand":
        return solve(job, repo_tools(job["protected"], job["mode"] == "plan"))
    if not job["mcp"]:
        return solve(job, {})
    server = job["mcp"]["mcpServers"]["heim-tools"]
    if "--web-only" not in server["args"]:
        raise ValueError("Expected web-only Errand server")
    spec = importlib.util.spec_from_file_location("heim_mcp_client", job["client"])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = module.MCPClient([sys.executable, *server["args"]])
    client.start()
    try:
        return solve(job, web_tools(client))
    finally:
        client.close()


if __name__ == "__main__":
    try:
        print(main(json.load(sys.stdin)))
    except Exception as error:
        sys.exit(f"Ollama worker failed: {error}")
