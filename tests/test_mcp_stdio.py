"""E2E: el servidor MCP real por stdio, lanzado como lo lanza un cliente (npx → uvx →
`leo-mcp`), con la instalación base (sin extra semántico).

Regresión 2026-09-15: sin torch precargado, el primer import de numpy (BM25) ocurría
en el worker de la 1ª get_context y se colgaba en Windows (extensión C importada por
primera vez en un thread mientras el hilo principal espera en el pipe stdio)."""

import asyncio
import os
import sys
from pathlib import Path


def test_stdio_server_answers_graph_and_first_get_context(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    (tmp_path / "app.py").write_text(
        "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n", encoding="utf-8")
    env = {**os.environ, "LEO_SEMANTIC": "0", "LEO_CACHE_DIR": str(tmp_path / "cache"),
           "LEO_REPO": str(tmp_path), "PYTHONUTF8": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    params = StdioServerParameters(command=sys.executable, args=["-m", "leo_code.cli"],
                                   env=env, cwd=str(tmp_path))

    async def session():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                init = await s.initialize()
                assert init.server_info.name == "leo-mcp" and init.instructions
                # Las dos tools solo leen: el cliente puede mostrarlo ("read-only").
                for tool in (await s.list_tools()).tools:
                    assert tool.title and tool.annotations.read_only_hint is True
                    assert tool.annotations.destructive_hint is False and tool.annotations.idempotent_hint is True
                g = await s.call_tool("graph", {"op": "who_calls", "symbol": "helper"})
                assert "main" in g.content[0].text
                # Un error de uso llega al agente como resultado legible, no como error de protocolo.
                bad = await s.call_tool("graph", {"op": "nope"})
                assert bad.is_error and "Invalid op" in bad.content[0].text
                c = await asyncio.wait_for(s.call_tool("get_context", {"query": "what does main do"}), 60)
                assert not c.is_error and "helper" in c.content[0].text

    asyncio.run(asyncio.wait_for(session(), 120))


def test_stdout_carries_only_json_rpc_until_exit(tmp_path):
    """Regresión SDK v2: el indexer hace print() durante el warmup; con stdout en un pipe
    quedaba en el buffer de Python y se vaciaba al salir, con el fd 1 ya devuelto al canal."""
    import json
    import subprocess
    (tmp_path / "app.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    env = {**os.environ, "LEO_SEMANTIC": "0", "LEO_CACHE_DIR": str(tmp_path / "cache"),
           "LEO_REPO": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "graph", "arguments": {"op": "where", "symbol": "helper"}}}]
    out = subprocess.run([sys.executable, "-m", "leo_code.cli"], env=env, cwd=str(tmp_path),
                         input="".join(json.dumps(m) + "\n" for m in msgs),
                         capture_output=True, text=True, timeout=120).stdout
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines and all(json.loads(ln).get("jsonrpc") == "2.0" for ln in lines), out[:500]


def test_worker_sale_por_inactividad_y_vuelve_en_la_siguiente_llamada(tmp_path):
    """F1: el índice vive en un proceso hijo que sale tras LEO_IDLE_EXIT_S sin llamadas
    (la memoria vuelve al sistema) y se relanza en la siguiente, con el índice del disco."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    (tmp_path / "app.py").write_text(
        "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n", encoding="utf-8")
    cache = tmp_path / "cache"
    env = {**os.environ, "LEO_SEMANTIC": "0", "LEO_CACHE_DIR": str(cache), "LEO_IDLE_EXIT_S": "2",
           "LEO_REPO": str(tmp_path), "PYTHONUTF8": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    params = StdioServerParameters(command=sys.executable, args=["-m", "leo_code.cli"],
                                   env=env, cwd=str(tmp_path))
    log = cache / "logs" / "leo-code.log"

    async def session():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                assert "main" in (await s.call_tool("graph", {"op": "who_calls", "symbol": "helper"})).content[0].text
                for _ in range(40):   # el hilo mira cada 1 s (idle/4, mínimo 1)
                    await asyncio.sleep(0.25)
                    if log.exists() and "s idle) · freed" in log.read_text(encoding="utf-8"):
                        break
                assert "2 s idle) · freed" in log.read_text(encoding="utf-8")
                (tmp_path / "app.py").write_text(   # editado con el hijo fuera: la recarga lo ve
                    "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n\n\n"
                    "def otro():\n    return helper()\n", encoding="utf-8")
                g = await s.call_tool("graph", {"op": "who_calls", "symbol": "helper"})
                assert not g.is_error and "otro" in g.content[0].text

    asyncio.run(asyncio.wait_for(session(), 120))
    assert log.read_text(encoding="utf-8").count("worker started") == 2


def test_sin_proyecto_no_carga_la_semantica(monkeypatch):
    """F1: fuera de un proyecto, torch (~330 MB) se precargaba para nada."""
    from leo_code import engine
    from leo_code.server import mcp_server
    cargados = []
    monkeypatch.setattr(engine, "SEMANTIC", True)
    monkeypatch.setattr(mcp_server.importlib, "import_module", lambda n: cargados.append(n))
    mcp_server._preload_native(None)
    assert engine.SEMANTIC is False and "torch" not in cargados
    monkeypatch.setattr(engine, "SEMANTIC", True)
    mcp_server._preload_native("/repo")
    assert "torch" in cargados


def test_semantica_apagada_por_defecto_aunque_este_instalada():
    import subprocess
    env = {k: v for k, v in os.environ.items() if k != "LEO_SEMANTIC"}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    out = subprocess.run([sys.executable, "-c", "from leo_code import engine; print(engine.SEMANTIC)"],
                         env=env, capture_output=True, text=True, timeout=60).stdout
    assert out.strip() == "False"


def test_el_hijo_no_carga_modulos_del_repo_del_usuario(tmp_path):
    """Un `json.py` en el repo (clon ajeno) no puede tapar la stdlib dentro del worker."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    (tmp_path / "app.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (tmp_path / "json.py").write_text("raise SystemExit('json del repo cargado')\n", encoding="utf-8")
    env = {**os.environ, "LEO_SEMANTIC": "0", "LEO_CACHE_DIR": str(tmp_path / "cache"),
           "LEO_REPO": str(tmp_path), "PYTHONUTF8": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    params = StdioServerParameters(command=sys.executable, args=["-P", "-m", "leo_code.cli"],
                                   env=env, cwd=str(tmp_path))

    async def session():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                g = await s.call_tool("graph", {"op": "where", "symbol": "helper"})
                assert not g.is_error, g.content[0].text

    asyncio.run(asyncio.wait_for(session(), 120))
