"""Regression gate: el grafo de llamadas de leo debe ser SOUND y COMPLETE contra un
oráculo `ast` independiente. Impide que el parser pierda/invente aristas (regresión)."""

import ast

from leo_code.core.parser import extract_from_python, _node_calls


def _oracle(node) -> set[str]:
    out = set()
    for ch in ast.walk(node):
        if isinstance(ch, ast.Call):
            f = ch.func
            if isinstance(f, ast.Name):
                out.add(f.id)
            elif isinstance(f, ast.Attribute):
                out.add(f.attr)
    return out


SAMPLE = '''
import os
def top():
    helper()
    obj.method()
    return os.path.join("a", "b")

class C:
    def m(self):
        self.x()
        free()
'''


def test_function_captures_name_and_attribute_calls():
    caps = {c.name: c for c in extract_from_python(SAMPLE, "x.py")}
    top = set(caps["top"].calls)
    assert {"helper", "method", "join"} <= top      # Name + Attribute, antes faltaba .attr
    m = set(caps["m"].calls)
    assert {"x", "free"} <= m


def test_extraction_matches_independent_oracle():
    tree = ast.parse(SAMPLE)
    nodes = {n.name: n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    caps = {c.name: c for c in extract_from_python(SAMPLE, "x.py")
            if c.type in ("function", "method", "class")}
    for name, c in caps.items():
        node = nodes.get(name.split(".")[-1])
        if node is None:
            continue
        leo, oracle = set(c.calls), _oracle(node)
        assert leo == oracle, f"{name}: falsas={leo-oracle} perdidas={oracle-leo}"


def test_node_calls_helper():
    node = ast.parse("def f():\n a()\n b.c()\n").body[0]
    assert _node_calls(node) == ["a", "c"]


def test_oracle_refuses_vacuous_pass(tmp_path):
    """Un repo vacío/ruta mala NO debe leer 100% — sería un falso pase (cherry-picking)."""
    from benchmark.oracle import run
    p, r, n = run(str(tmp_path))      # dir sin .py → 0 símbolos
    assert (p, r, n) == (0.0, 0.0, 0)  # fallo explícito, no un 1.0 vacuo


def test_python_class_is_cited_only_for_its_own_body_calls():
    from leo_code.core.graphquery import GraphQuery
    src = ("def helper():\n    return 1\n\ndef deco(f):\n    return f\n\n"
           "class A:\n    X = helper()\n    def m(self):\n        self._rel()\n        return helper()\n"
           "    @deco\n    def n(self):\n        return 2\n\n"
           "class B:\n    def _rel(self):\n        return 3\n")
    caps = extract_from_python(src, "x.py")
    gq = GraphQuery({c.id: c for c in caps})
    by = {c.name: c for c in caps}
    who = lambda name: sorted(x.name for x in gq.callers_of_def(by[name]))
    assert who("helper") == ["A", "m"]      # A por `X = helper()`, no por m
    assert "A" not in who("_rel")           # la clase A ya no cae en B._rel por su método m
    assert {"helper", "_rel"} <= set(by["A"].calls)   # la búsqueda sigue viéndolas todas


def test_impact_reaches_who_constructs_the_class():
    from leo_code.core.graphquery import GraphQuery
    src = ("def targetf():\n    pass\n\nclass A:\n    def __init__(self):\n        targetf()\n\n"
           "def user():\n    A()\n\ndef user2():\n    A()\n")
    caps = extract_from_python(src, "x.py")
    gq = GraphQuery({c.id: c for c in caps})
    assert [c.name for c in gq.impact("targetf").cites] == ["__init__", "A", "user", "user2"]
