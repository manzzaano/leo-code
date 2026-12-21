"""Qué variables locales tapan a la def o import del archivo (parser._shadowed)."""
import ast

import pytest

from leo_code.core.parser import _shadowed, call_form


def _sh(src: str) -> list[str]:
    fn = ast.parse(src).body[0]
    forms = {f for c in ast.walk(fn) if isinstance(c, ast.Call) and (f := call_form(c.func))}
    return _shadowed(fn, forms)


@pytest.mark.parametrize("src, esperado", [
    ("def f(x):\n    x()", ["x"]),                                     # parámetro propio
    ("def f():\n    x = 1\n    x()", ["x"]),                           # asignación
    ("def f():\n    def x(): pass\n    x()", ["x"]),                   # def anidada: su nombre es de f
    ("def f():\n    g = lambda x: x + 1\n    x()", []),                # parámetro de lambda no tapa fuera
    ("def f():\n    [y for y in z]\n    y()", []),                     # variable de comprensión
    ("def f():\n    g = lambda x: x()\n    x()", ["x"]),               # la lambda la llama: unión
    ("def f():\n    def h(a):\n        a.go()\n    a.go()", ["a"]),    # receptor dentro de la anidada
])
def test_ambitos(src, esperado):
    assert _sh(src) == esperado
