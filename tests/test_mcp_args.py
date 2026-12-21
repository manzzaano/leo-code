"""Argumentos raros en las tools: error que dice qué falla y salida acotada."""
import pytest

from leo_code.server import mcp_server as m


@pytest.mark.parametrize("args, dice", [
    ({"op": ["where"], "symbol": "x"}, "'op' must be a string"),
    ({"op": "where", "symbol": 5}, "'symbol' must be a string"),
    ({"op": "where", "symbol": "x", "repo_path": ["a"]}, "'repo_path' must be a string"),
])
def test_graph_tipos_equivocados(args, dice):
    with pytest.raises(ValueError, match=dice):
        m._graph(args)


@pytest.mark.parametrize("b", ["abc", 1.5, -5, True])
def test_budget_tokens_invalido(b):
    with pytest.raises(ValueError, match="budget_tokens"):
        m._get_context({"query": "main", "budget_tokens": b})


def test_simbolo_enorme_no_vuelve_entero(tmp_path, monkeypatch):
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    for attr in ("_structural_at", "_generation", "_synced_at", "_save_timers"):
        monkeypatch.setattr(engine, attr, {})
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_WATCH", False)
    tmp_path = tmp_path / "repo"
    tmp_path.mkdir()
    (tmp_path / "a.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    out = m._graph({"op": "where", "symbol": "x" * 1_000_000, "repo_path": str(tmp_path)})
    assert len(out) < 2_000 and "…" in out


def test_op_enorme_no_vuelve_entera():
    with pytest.raises(ValueError) as e:
        m._graph({"op": "y" * 100_000, "symbol": "x"})
    assert len(str(e.value)) < 500


def test_get_context_dice_si_el_identificador_no_existe(tmp_path, monkeypatch):
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    for attr in ("_structural_at", "_generation", "_synced_at", "_save_timers"):
        monkeypatch.setattr(engine, attr, {})
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_WATCH", False)
    monkeypatch.setattr(engine, "SEMANTIC", False)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "w.py").write_text("class Widget:\n    def render_widget(self):\n        return 1\n",
                               encoding="utf-8")
    out = m._get_context({"query": "frobnicate_widget", "repo_path": str(repo)})
    assert "no symbol named `frobnicate_widget`" in out
    for q in ("render_widget", "Widget.render_widget", "how does the widget render", "w.py",
              "how e.g. the Widget works", "request.META in self._x", "www.example.com", "Widget.colour"):
        assert "no symbol named" not in m._get_context({"query": q, "repo_path": str(repo)}), q


def test_get_context_clase_metodo_lidera_aunque_el_archivo_se_llame_como_la_clase(tmp_path, monkeypatch):
    """`Options.add_field` con options.py: antes lideraba el add_field de otro archivo."""
    from leo_code import engine
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    for attr in ("_structural_at", "_generation", "_synced_at", "_save_timers"):
        monkeypatch.setattr(engine, attr, {})
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_WATCH", False)
    monkeypatch.setattr(engine, "SEMANTIC", False)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "options.py").write_text("class Options:\n    def add_field(self, f):\n        return 'OPT'\n",
                                     encoding="utf-8")
    (repo / "schema.py").write_text("class Schema:\n    def add_field(self, f):\n        return 'SCH'\n",
                                    encoding="utf-8")
    out = m._get_context({"query": "Options.add_field", "repo_path": str(repo)})
    assert out.index("'OPT'") < out.index("'SCH'") if "'SCH'" in out else "'OPT'" in out
