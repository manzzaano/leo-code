"""Salidas más cortas sin perder datos: tope de impact/where, firma real, sin duplicados."""
from leo_code.core.context import serialize_context
from leo_code.core.graphquery import IMPACT_SHOWN, WHERE_SHOWN, GraphQuery
from leo_code.core.parser import extract_from_python


def _caps(tmp_path, src: str):
    return extract_from_python(src, str(tmp_path / "m.py"))


def test_firma_real_con_args_kwargs_y_sin_none_inventado(tmp_path):
    caps = _caps(tmp_path, "def f(a, *args, b=1, **kw):\n    pass\n\n"
                           "class C:\n    def m(self, x: int, *, y) -> str:\n        return ''\n"
                           "    def n(self, /, z):\n        pass\n")
    sig = {c.name: c.signature for c in caps if c.type in ("function", "method")}
    assert sig["f"] == "def f(a, *args, b=1, **kw)"
    assert sig["m"] == "def C.m(self, x: int, *, y) -> str"
    assert sig["n"] == "def C.n(self, /, z)"


def test_id_no_cambia_con_la_firma_mostrada(tmp_path):
    """El id sale de la firma antigua: cambiarlo invalidaría embeddings y guard maps."""
    from leo_code.core.parser import _make_id
    c = [c for c in _caps(tmp_path, "def f(a, **kw):\n    pass\n") if c.name == "f"][0]
    assert c.id == _make_id(c.file_path, 1, "def f(a) -> None")


def test_serialize_sin_duplicados():
    out = serialize_context([{"id": "a", "name": "f", "type": "function", "properties": {
        "signature": "def f(x)", "docstring": "def f(x):\n    return g(x)",
        "parametros": "x", "tipo_retorno": "None", "calls": "g, g, h, g"}}])
    assert "Params" not in out and "Returns" not in out      # ya los dice la firma
    assert "Docstring" not in out                             # era el código copiado
    assert "Calls: g, h" in out


def test_serialize_docstring_real_se_mantiene():
    out = serialize_context([{"id": "a", "name": "f", "type": "function", "properties": {
        "signature": "def f()", "docstring": "Devuelve la suma."}}])
    assert "Docstring: Devuelve la suma." in out


def test_impact_y_where_resumen_del_resto(tmp_path):
    n = IMPACT_SHOWN + 10
    src = "def target():\n    pass\n" + "".join(
        f"def caller{i}():\n    target()\n" for i in range(n))
    gq = GraphQuery({c.id: c for c in _caps(tmp_path, src)})
    p = gq.impact("target")
    out = p.render()
    assert len(p.cites) == n and f"{n} result(s)" in out      # el total sigue exacto
    assert out.count("  · ") == IMPACT_SHOWN
    assert "+10 more in 1 file(s)" in out
    defs = "".join(f"class K{i}:\n    def run(self):\n        pass\n" for i in range(WHERE_SHOWN + 3))
    out = GraphQuery({c.id: c for c in _caps(tmp_path, defs)}).where("run").render()
    assert out.count("  · ") == WHERE_SHOWN and "+3 more" in out


def test_docstring_legitimo_con_arroba_o_def_se_mantiene():
    for doc in ("@decorator usage here", "def-style: returns x", "class of objects"):
        out = serialize_context([{"id": "a", "name": "h", "type": "function", "properties": {
            "signature": "def h(x)", "docstring": doc}}])
        assert f"Docstring: {doc}" in out


def test_impact_muestra_producto_antes_que_tests(tmp_path):
    from leo_code.core.parser import extract_from_python
    caps = extract_from_python("def target():\n    pass\n", str(tmp_path / "m.py"))
    caps += extract_from_python("".join(f"def test_{i}():\n    target()\n" for i in range(30)),
                                str(tmp_path / "tests" / "test_m.py"))
    caps += extract_from_python("def prod():\n    target()\n", str(tmp_path / "z.py"))
    out = GraphQuery({c.id: c for c in caps}).impact("target").render()
    assert out.split("\n")[1].lstrip(" ·").startswith("prod")
