"""index_hook — al abrir sesión en un repo git, indexa en segundo plano.

Se prueba también como PROCESO, que es como lo lanza Claude Code: en SessionStart lo
que el hook escribe en stdout entra en el contexto del agente, así que solo escribe, y
solo en un repo git, cómo usar leo-mcp (F3).
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from leo_code import index_hook

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _cache_aislada(tmp_path, monkeypatch):
    """run() deja una marca por repo en la caché: que no sea la real del usuario."""
    monkeypatch.setenv("LEO_CACHE_DIR", str(tmp_path / "cache-aislada"))


def _espera(cond, segundos: float) -> bool:
    fin = time.monotonic() + segundos
    while time.monotonic() < fin:
        if cond():
            return True
        time.sleep(0.2)
    return False


def _proceso(stdin: str, env_extra: dict | None = None):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1", **(env_extra or {})}
    return subprocess.run([sys.executable, "-m", "leo_code.index_hook"], input=stdin,
                          capture_output=True, text=True, env=env, timeout=60)


def test_en_repo_git_lanza_el_indexado(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    lanzados = []
    monkeypatch.setattr(index_hook, "_spawn", lambda cmd: lanzados.append(cmd))
    cmd = index_hook.run({"cwd": str(tmp_path)})
    assert lanzados == [cmd] == [[sys.executable, "-P", "-m", "leo_code.cli", "index", str(tmp_path)]]


def test_fuera_de_git_no_lanza_nada(tmp_path, monkeypatch):
    monkeypatch.setattr(index_hook, "_spawn", lambda cmd: pytest.fail("no debía lanzar"))
    assert index_hook.run({"cwd": str(tmp_path)}) is None


def test_la_escotilla_lo_apaga(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("LEO_INDEX_HOOK", "0")
    monkeypatch.setattr(index_hook, "_spawn", lambda cmd: pytest.fail("apagado"))
    assert index_hook.run({"cwd": str(tmp_path)}) is None


@pytest.mark.parametrize("stdin", ["", "basura", "{}", '{"cwd": null}', '{"cwd": "/no/existe"}', "[1, 2]"])
def test_como_proceso_nunca_falla_ni_escribe(stdin):
    p = _proceso(stdin)
    assert p.returncode == 0 and p.stdout == ""


def test_como_proceso_el_indice_aparece_sin_esperarlo(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    cache = tmp_path / "cache"
    t0 = time.monotonic()
    p = _proceso(json.dumps({"cwd": str(repo)}), {"LEO_CACHE_DIR": str(cache)})
    ctx = json.loads(p.stdout)["hookSpecificOutput"]
    assert p.returncode == 0 and ctx["hookEventName"] == "SessionStart"
    assert "ToolSearch" in ctx["additionalContext"] and "get_context" in ctx["additionalContext"]
    assert time.monotonic() - t0 < 5, "no espera al indexado"
    # lo escribe el hijo desacoplado
    assert _espera(lambda: any(cache.glob("repos/*/index-v*.json.gz")), 60), \
        f"sin índice en {cache}: {list(cache.rglob('*')) if cache.exists() else 'no existe'}"


@pytest.mark.parametrize("cwd", ["", ".", "repo"])
def test_cwd_vacio_o_relativo_no_indexa_la_carpeta_del_proceso(cwd, tmp_path, monkeypatch):
    """Sin una ruta absoluta, os.path resuelve contra la carpeta del PROCESO del hook:
    indexaría otro repo. Solo vale lo que diga Claude Code, y siempre es absoluto."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(index_hook, "_spawn", lambda cmd: pytest.fail(f"lanzó {cmd}"))
    assert index_hook.run({"cwd": cwd}) is None


def test_no_indexa_el_home_aunque_sea_un_repo_git(tmp_path, monkeypatch):
    """Home con dotfiles en git: indexaría TODO el home en cada sesión abierta ahí."""
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(index_hook.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(index_hook, "_spawn", lambda cmd: pytest.fail("indexó el home"))
    assert index_hook.run({"cwd": str(tmp_path)}) is None


def test_en_un_worktree_git_tambien_indexa(tmp_path, monkeypatch):
    """En un `git worktree` (y en submódulos) `.git` es un FICHERO, no una carpeta."""
    (tmp_path / ".git").write_text("gitdir: /otro/sitio/.git/worktrees/x\n", encoding="utf-8")
    lanzados = []
    monkeypatch.setattr(index_hook, "_spawn", lambda cmd: lanzados.append(cmd))
    assert index_hook.run({"cwd": str(tmp_path)}) is not None and len(lanzados) == 1


def test_la_indicacion_se_calla_con_su_escotilla(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    p = _proceso(json.dumps({"cwd": str(repo)}),
                 {"LEO_CACHE_DIR": str(tmp_path / "cache"), "LEO_SESSION_HINT": "0"})
    assert p.returncode == 0 and p.stdout == ""


def test_varias_sesiones_a_la_vez_lanzan_un_solo_indexado(tmp_path, monkeypatch):
    import os
    import time
    monkeypatch.setenv("LEO_CACHE_DIR", str(tmp_path / "cache"))
    repo = tmp_path / "r"
    (repo / ".git").mkdir(parents=True)
    lanzados = []
    monkeypatch.setattr(index_hook, "_spawn", lambda cmd: lanzados.append(cmd))
    for _ in range(3):
        index_hook.run({"cwd": str(repo)})
    assert len(lanzados) == 1
    stamp = next((tmp_path / "cache" / "run").glob("index-hook-*"))
    viejo = time.time() - index_hook._RECENT_S - 1
    os.utime(stamp, (viejo, viejo))                  # pasado el margen: otra vez
    index_hook.run({"cwd": str(repo)})
    assert len(lanzados) == 2
