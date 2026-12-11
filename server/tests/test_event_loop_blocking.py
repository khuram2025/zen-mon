"""No blocking calls directly in ``async def`` code of the API.

Each uvicorn worker runs every request and every background loop on one event
loop. A blocking call made directly in a coroutine (a ClickHouse query through
the synchronous ``clickhouse_connect`` client, a subprocess, a synchronous
HTTP request, a sleep) freezes all of them until it returns. On a busy
appliance this made unrelated pages (the service summary: 162 bytes) wait
8-13 s for their first byte while a device-list or map query waited on
ClickHouse.

This test reads the source (no imports, no databases) and fails on:

* ``.query``/``.command``/``.insert``... on a ClickHouse client taken from
  ``get_ch_client()``/``get_clickhouse_client()`` inside a coroutine;
* a module's own synchronous function that reaches such a client, called
  directly from a coroutine of the same module;
* well-known blocking calls (``subprocess.run``, ``time.sleep``,
  ``httpx.get``, ``requests.*``, name resolution) inside a coroutine.

Use ``app.core.database.ThreadedClickHouse`` (``await client.query(...)``) or
``asyncio.to_thread`` with the client taken inside the thread.
"""

from __future__ import annotations

import ast
import pathlib

APP = pathlib.Path(__file__).resolve().parents[1] / "app"

CH_GETTERS = {"get_ch_client", "get_clickhouse_client"}
CH_OPS = {"query", "command", "insert", "query_df", "query_np", "query_arrow", "raw_query",
          "query_rows_stream", "query_column_block_stream", "insert_df"}
OFFLOAD = {"to_thread", "run_in_executor", "run_sync", "run_in_threadpool", "submit"}
BLOCKING = {
    ("subprocess", "run"), ("subprocess", "call"), ("subprocess", "check_call"),
    ("subprocess", "check_output"), ("time", "sleep"), ("os", "system"),
    ("httpx", "get"), ("httpx", "post"), ("httpx", "put"), ("httpx", "delete"),
    ("httpx", "request"), ("_httpx", "get"), ("_httpx", "post"),
    ("requests", "get"), ("requests", "post"), ("requests", "put"), ("requests", "delete"),
    ("requests", "request"), ("socket", "getaddrinfo"), ("socket", "gethostbyname"),
    ("socket", "gethostbyaddr"), ("socket", "create_connection"),
}

# path:function -> why it may block. Keep this empty unless a call is proven short.
ALLOWED: dict[str, str] = {}


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _uses_ch(fn: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and _name(n.func) in CH_GETTERS for n in ast.walk(fn))


def _direct_nodes(fn: ast.AsyncFunctionDef) -> list[ast.AST]:
    """Nodes that run on the coroutine itself (nested defs and lambdas excluded)."""
    out, stack = [], list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        out.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return out


def _module_ch_helpers(tree: ast.Module) -> set[str]:
    syncs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    found = {k for k, f in syncs.items() if _uses_ch(f)}
    changed = True
    while changed:
        changed = False
        for k, f in syncs.items():
            if k not in found and any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in found
                for c in ast.walk(f)
            ):
                found.add(k)
                changed = True
    return found


def find_blocking_calls(root: pathlib.Path = APP) -> list[str]:
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        helpers = _module_ch_helpers(tree)
        rel = path.relative_to(root.parent).as_posix()
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)):
            if f"{rel}:{fn.name}" in ALLOWED:
                continue
            nodes = _direct_nodes(fn)
            offloaded = {id(a) for n in nodes if isinstance(n, ast.Call) and _name(n.func) in OFFLOAD for a in n.args}
            ch_vars = {
                t.id
                for n in nodes
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and _name(n.value.func) in CH_GETTERS
                for t in n.targets if isinstance(t, ast.Name)
            }
            for n in nodes:
                if not isinstance(n, ast.Call) or id(n) in offloaded:
                    continue
                f = n.func
                where = f"{rel}:{n.lineno} in {fn.name}()"
                if isinstance(f, ast.Attribute) and f.attr in CH_OPS and (
                    (isinstance(f.value, ast.Name) and f.value.id in ch_vars)
                    or (isinstance(f.value, ast.Call) and _name(f.value.func) in CH_GETTERS)
                ):
                    problems.append(f"{where}: synchronous ClickHouse .{f.attr}()")
                elif isinstance(f, ast.Name) and f.id in helpers:
                    problems.append(f"{where}: {f.id}() reads ClickHouse synchronously")
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and (f.value.id, f.attr) in BLOCKING:
                    problems.append(f"{where}: blocking {f.value.id}.{f.attr}()")
    return problems


def test_no_blocking_calls_in_coroutines():
    problems = find_blocking_calls()
    assert not problems, "Blocking calls on the event loop:\n" + "\n".join(problems)


def test_detector_catches_the_patterns(tmp_path):
    pkg = tmp_path / "app"
    pkg.mkdir()
    (pkg / "m.py").write_text(
        "import subprocess, time, asyncio\n"
        "from app.core.database import get_clickhouse_client, get_ch_client\n"
        "def helper():\n    return get_ch_client().query('x')\n"
        "def outer():\n    return helper()\n"
        "async def bad():\n"
        "    c = get_clickhouse_client()\n"
        "    c.query('select 1')\n"
        "    get_ch_client().insert('t', [])\n"
        "    outer()\n"
        "    subprocess.run(['true'])\n"
        "    time.sleep(1)\n"
        "async def good():\n"
        "    await asyncio.to_thread(outer)\n"
        "    await asyncio.to_thread(lambda: get_ch_client().query('x'))\n"
        "    await asyncio.to_thread(subprocess.run, ['true'])\n"
        "    def inner():\n        return get_ch_client().query('x')\n"
        "    await asyncio.sleep(0)\n"
    )
    found = find_blocking_calls(pkg)
    assert len(found) == 5, found
    assert all("in bad()" in p for p in found)


def test_awaits_apply_to_the_call_not_its_result():
    """``await ch.query(...).result_rows`` awaits the attribute, not the query:
    write ``(await ch.query(...)).result_rows``."""
    problems = []
    for path in sorted(APP.rglob("*.py")):
        for n in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if (isinstance(n, ast.Await) and isinstance(n.value, (ast.Attribute, ast.Subscript))
                    and isinstance(n.value.value, ast.Call)):
                problems.append(f"{path.relative_to(APP.parent).as_posix()}:{n.lineno}: await {ast.unparse(n.value)[:60]}")
    assert not problems, "\n".join(problems)
