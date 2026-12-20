"""Sin repo_path ni LEO_REPO el servidor usa su cwd, y Claude Code lo lanza donde se abrió
la sesión: a menudo una carpeta de trabajo con muchos repos dentro. Indexarla entera costó
gigas por sesión (informe de uso 2026-12-09, F2). Solo vale una carpeta de proyecto."""
import os
from pathlib import Path

import pytest

from leo_code.server import mcp_server


@pytest.fixture
def sin_leo_repo(monkeypatch, tmp_path):
    monkeypatch.delenv("LEO_REPO", raising=False)
    # el home falso queda FUERA de tmp_path/w: así un .git en el home no cuela por arriba
    monkeypatch.setattr(mcp_server.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    w = tmp_path / "w"
    w.mkdir()
    return w


def _en(monkeypatch, d: Path) -> Path:
    monkeypatch.chdir(d)
    return d


def test_carpeta_con_repos_dentro_no_es_proyecto(sin_leo_repo, monkeypatch):
    trabajo = _en(monkeypatch, sin_leo_repo)
    for r in ("repos/a", "repos/b"):
        (trabajo / r / ".git").mkdir(parents=True)
    assert mcp_server._default_repo() is None
    with pytest.raises(ValueError, match="repo_path"):
        mcp_server._repo({})


def test_raiz_git_subcarpeta_y_worktree_son_proyecto(sin_leo_repo, monkeypatch):
    repo = sin_leo_repo / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    wt = sin_leo_repo / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: x\n", encoding="utf-8")
    for d in (repo, repo / "src", wt):
        _en(monkeypatch, d)
        assert mcp_server._repo({}) == os.path.abspath(d)


@pytest.mark.parametrize("marca", ["pyproject.toml", "package.json", "go.mod", "Cargo.toml"])
def test_proyecto_sin_git_con_manifiesto_vale(sin_leo_repo, monkeypatch, marca):
    (sin_leo_repo / marca).write_text("", encoding="utf-8")
    _en(monkeypatch, sin_leo_repo)
    assert mcp_server._default_repo() == os.path.abspath(sin_leo_repo)


def test_home_con_dotfiles_en_git_no_hace_proyecto_a_sus_carpetas(tmp_path, monkeypatch):
    monkeypatch.delenv("LEO_REPO", raising=False)
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    (home / "Documentos" / "Trabajo").mkdir(parents=True)
    monkeypatch.setattr(mcp_server.Path, "home", classmethod(lambda cls: home))
    for d in (home, home / "Documentos" / "Trabajo"):
        _en(monkeypatch, d)
        assert mcp_server._default_repo() is None


def test_repo_path_y_leo_repo_explicitos_se_respetan(sin_leo_repo, monkeypatch):
    _en(monkeypatch, sin_leo_repo)   # no es proyecto, pero el usuario lo pide a mano
    assert mcp_server._repo({"repo_path": str(sin_leo_repo)}) == os.path.abspath(sin_leo_repo)
    monkeypatch.setenv("LEO_REPO", str(sin_leo_repo))
    assert mcp_server._repo({}) == os.path.abspath(sin_leo_repo)


def test_warmup_no_indexa_fuera_de_un_proyecto(sin_leo_repo, monkeypatch):
    _en(monkeypatch, sin_leo_repo)
    (sin_leo_repo / "repos" / "a" / ".git").mkdir(parents=True)
    llamadas = []
    monkeypatch.setattr(mcp_server, "_index", lambda repo: llamadas.append(repo))
    monkeypatch.setattr(mcp_server.threading, "Thread",
                        lambda target, **kw: type("T", (), {"start": lambda self: target()})())
    mcp_server._warmup(mcp_server._default_repo())
    assert llamadas == []


@pytest.mark.parametrize("marca", ["requirements.txt", "Makefile", "App.csproj", "Todo.sln"])
def test_mas_manifiestos_sin_git(sin_leo_repo, monkeypatch, marca):
    (sin_leo_repo / marca).write_text("", encoding="utf-8")
    _en(monkeypatch, sin_leo_repo)
    assert mcp_server._default_repo() is not None


def test_git_por_encima_del_home_no_cuenta(tmp_path, monkeypatch):
    """Repo en /t, home en /t/home/u: ni el padre del home ni lo de dentro del home lo heredan."""
    monkeypatch.delenv("LEO_REPO", raising=False)
    (tmp_path / ".git").mkdir()
    home = tmp_path / "home" / "u"
    (home / "Trabajo").mkdir(parents=True)
    monkeypatch.setattr(mcp_server.Path, "home", classmethod(lambda cls: home))
    for d in (tmp_path / "home", home / "Trabajo"):
        _en(monkeypatch, d)
        assert mcp_server._default_repo() is None


def test_repo_path_punto_fuera_de_proyecto_pide_repo_path(sin_leo_repo, monkeypatch):
    _en(monkeypatch, sin_leo_repo)
    with pytest.raises(ValueError, match="not inside a git repository"):
        mcp_server._repo({"repo_path": "."})


def _py(p: Path, body="def f():\n    return 1\n") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


def _files(repo: Path) -> set[str]:
    from leo_code.rag.indexer import Indexer
    return {p.relative_to(repo).as_posix() for p in Indexer(hygiene=True)._list_files(repo)}


def test_sin_git_no_entra_en_los_repos_anidados(tmp_path):
    """F2: `Trabajo` con un Makefile suelto (o pasado como repo_path) se indexaba entero,
    con las copias de los repos que tiene dentro."""
    t = tmp_path / "Trabajo"
    _py(t / "Makefile", "all:\n")
    _py(t / "suelto.py")
    for r in ("repos/central", "central-l02"):
        (t / r / ".git").mkdir(parents=True)
        _py(t / r / "mod.py")
    assert mcp_server._is_project(str(t))          # el manifiesto la hace proyecto...
    assert _files(t) == {"Makefile", "suelto.py"}  # ...pero sin los repos de dentro


def test_carpeta_sin_git_enorme_da_error_legible(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_MAX_WALK_FILES", "3")
    for i in range(5):
        _py(tmp_path / "big" / f"m{i}.py")
    with pytest.raises(ValueError, match="not a git repository.*repo_path"):
        _files(tmp_path / "big")


def test_dentro_de_un_repo_git_los_repos_anidados_tampoco_entran(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("git"):
        pytest.skip("sin git")
    outer = tmp_path / "outer"
    _py(outer / "t" / "propio.py")
    _py(outer / "t" / "anidado" / "dentro.py")
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    subprocess.run(["git", "init", "-q", str(outer / "t" / "anidado")], check=True)
    assert _files(outer / "t") == {"propio.py"}


def test_si_el_descubrimiento_falla_el_indice_del_repo_se_queda(tmp_path, monkeypatch):
    from leo_code.rag.indexer import Indexer
    idx = Indexer(hygiene=True)
    for i in range(3):
        _py(tmp_path / "r" / f"m{i}.py")
    idx.build(str(tmp_path / "r"))
    antes = len(idx.get_capsules())
    _py(tmp_path / "r" / "m9.py")
    monkeypatch.setenv("LEO_MAX_WALK_FILES", "2")
    with pytest.raises(ValueError):
        idx.build(str(tmp_path / "r"))
    assert antes and len(idx.get_capsules()) == antes


def test_tope_mal_escrito_usa_el_de_por_defecto(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_MAX_WALK_FILES", "abc")
    _py(tmp_path / "s" / "a.py")
    assert _files(tmp_path / "s") == {"a.py"}
