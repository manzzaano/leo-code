"""Un proceso por repo compartido por todas las sesiones (shared.py)."""
import asyncio
import os
import re
import sys
import time
from pathlib import Path

from leo_code.server import shared


def _env(tmp_path, **extra):
    return {**os.environ, "LEO_SEMANTIC": "0", "LEO_CACHE_DIR": str(tmp_path / "cache"),
            "LEO_REPO": str(tmp_path / "repo"), "PYTHONUTF8": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]), **extra}


def test_dos_sesiones_del_mismo_repo_comparten_un_proceso(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def helper():\n    return 1\n\n\ndef main():\n    return helper()\n",
                                 encoding="utf-8")
    params = StdioServerParameters(command=sys.executable, args=["-m", "leo_code.cli"],
                                   env=_env(tmp_path), cwd=str(repo))
    log = tmp_path / "cache" / "logs" / "leo-code.log"

    async def una(listo: asyncio.Event, otra: asyncio.Event):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                g = await s.call_tool("graph", {"op": "who_calls", "symbol": "helper"})
                assert not g.is_error and "main" in g.content[0].text
                listo.set()
                await otra.wait()   # las dos conectadas a la vez

    async def ambas():
        a, b = asyncio.Event(), asyncio.Event()
        await asyncio.gather(una(a, b), una(b, a))

    asyncio.run(asyncio.wait_for(ambas(), 120))
    text = log.read_text(encoding="utf-8")
    assert text.count("worker started") == 1, text
    pid = int(re.search(r"worker started · pid (\d+) · shared", text).group(1))
    for _ in range(40):   # sale solo, o lo cierra el job del cliente con la sesión que lo lanzó
        if not _alive(pid):
            break
        time.sleep(0.25)
    assert not _alive(pid)


def _alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return code.value == 259   # STILL_ACTIVE


def test_la_clave_se_escribe_en_binario(tmp_path, monkeypatch):
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(shared.os, "urandom", lambda n: b"\n" * n)
    assert shared._authkey() == b"\n" * 32
    assert (tmp_path / "run" / "key").read_bytes() == b"\n" * 32


def test_una_clave_corrupta_se_regenera(tmp_path, monkeypatch):
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path)
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "key").write_bytes(b"corta")
    monkeypatch.setattr(shared.time, "sleep", lambda s: None)
    key = shared._authkey()
    assert len(key) == 32 and (tmp_path / "run" / "key").read_bytes() == key


def test_sin_proceso_compartido_la_sesion_usa_uno_propio(tmp_path, monkeypatch):
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(shared, "_CONNECT_S", 0.3)
    monkeypatch.setattr(shared.SharedWorkers, "_spawn", lambda self, repo: None)

    class Propio:
        idle_s = 0

        def call(self, tool, args):
            return True, f"propio:{tool}"

    w = shared.SharedWorkers(5, Propio)
    assert w.call("graph", {"repo_path": str(tmp_path)}) == (True, "propio:graph")


def test_direcciones_distintas_por_repo_y_iguales_sin_importar_mayusculas_en_windows(tmp_path, monkeypatch):
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path)
    a, b = tmp_path / "a", tmp_path / "b"
    assert shared.address(str(a)) != shared.address(str(b))
    if sys.platform == "win32":
        assert shared.address(str(a)) == shared.address(str(a).upper())


def test_tras_un_fallo_no_se_relanza_ni_se_espera_en_cada_llamada(tmp_path, monkeypatch):
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(shared, "_CONNECT_S", 0.5)
    lanzados = []
    monkeypatch.setattr(shared.SharedWorkers, "_spawn", lambda self, repo: lanzados.append(repo))

    class Propio:
        idle_s = 0

        def call(self, tool, args):
            return True, "propio"

    w = shared.SharedWorkers(5, Propio)
    w.call("graph", {"repo_path": str(tmp_path)})
    t = time.monotonic()
    assert w.call("graph", {"repo_path": str(tmp_path)}) == (True, "propio")
    assert time.monotonic() - t < 0.4 and len(lanzados) == 1


def test_un_error_al_preparar_la_conexion_usa_el_hijo_propio(tmp_path, monkeypatch):
    def falla(repo):
        raise RuntimeError("carpeta ajena")
    monkeypatch.setattr(shared, "address", falla)

    class Propio:
        idle_s = 0

        def call(self, tool, args):
            return True, "propio"

    assert shared.SharedWorkers(5, Propio).call("graph", {"repo_path": str(tmp_path)}) == (True, "propio")


def test_ajustes_distintos_no_comparten_proceso(monkeypatch, tmp_path):
    from leo_code.server import shared
    repo = str(tmp_path)
    monkeypatch.delenv("LEO_SEMANTIC", raising=False)
    base = shared._tag(repo)
    monkeypatch.setenv("LEO_LOG_LEVEL", "DEBUG")      # de la sesión: mismo proceso
    monkeypatch.setenv("LEO_REPO", "/otro")
    monkeypatch.setenv("LEO_REDIS_URL", "redis://u:secreto@h")   # credenciales: nunca
    assert shared._tag(repo) == base
    monkeypatch.setenv("LEO_SEMANTIC", "1")           # cambia las respuestas: otro proceso
    assert shared._tag(repo) != base
