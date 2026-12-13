"""Una variable local tapa a la def o al import del archivo con su nombre.

Caso real (sympy, complexes.py): `class arg(Function)` en el módulo y
`Abs.eval(cls, arg)` llama a `arg.as_real_imag()` con `arg` el parámetro, que puede
ser un `Mul`. Antes se resolvía como `Clase.metodo` sobre `class arg` y se perdía
`Mul.as_real_imag`. Ahora va por nombre.
"""

from test_graph_cha import _graph, _targets

DEFS = ("class Expr:\n    def real(self):\n        pass\n\n"
        "class Mul(Expr):\n    def real(self):\n        pass\n\n"
        "class arg(Expr):\n    def real(self):\n        pass\n\n"
        "def helper():\n    pass\n\n")


def _run(body: str, sig: str = "self, p") -> set[str]:
    g = _graph({"p/m.py": DEFS + f"class Uso:\n    def run({sig}):\n" + body,
                "p/o.py": "def helper():\n    pass\n"})
    return _targets(g, "Uso.run")


def test_parametro_tapa_a_la_clase_del_modulo():
    assert {"Mul.real", "Expr.real", "arg.real"} <= _run("        arg.real()\n", "cls, arg")


def test_asignacion_local_tapa_a_la_clase_del_modulo():
    t = _run("        arg = p.simplify()\n        arg.real()\n")
    assert {"Mul.real", "Expr.real"} <= t


def test_variable_local_llamada_tapa_a_la_funcion_del_modulo():
    g = _graph({"p/m.py": DEFS + "class Uso:\n    def run(self, p):\n"
                "        helper = p.pick()\n        helper()\n",
                "p/o.py": "def helper():\n    pass\n"})
    caller = next(c for c in g.caps.values() if (c.properties or {}).get("qualified") == "Uso.run")
    files = {d.file_path for _, ds in g._callees_of(caller) for d in ds if d.name == "helper"}
    assert files == {"p/m.py", "p/o.py"}         # por nombre: las dos, no solo la del archivo


def test_sin_sombra_la_clase_del_modulo_sigue_exacta():
    assert _run("        arg.real()\n") == {"arg.real"}
