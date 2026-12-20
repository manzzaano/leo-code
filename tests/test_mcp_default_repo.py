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
