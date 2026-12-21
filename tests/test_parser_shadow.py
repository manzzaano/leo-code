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
    ("def f(z):\n    [(y := g(i)) for i in z]\n    y()", ["y"]),        # := en comprensión liga fuera
    ("def f():\n    g = lambda a=(x := h()): 1\n    x()", ["x"]),       # := en un default, también
])
def test_ambitos(src, esperado):
    assert _sh(src) == esperado


def test_get_context_mismo_orden_con_cualquier_semilla_de_hash():
    """El orden de los campos de cada símbolo no puede depender de PYTHONHASHSEED."""
    import os
    import subprocess
    import sys
    code = ("from leo_code.core.context import serialize_context as s;"
            "print(s([{'id':'a','name':'f','type':'function','properties':{'file_path':'a.py',"
            "'docstring':'d','parametros':'x','calls':'g','imports':'os','lineas':'1-2'}}]))")
    outs = {subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env={**os.environ, "PYTHONHASHSEED": seed}).stdout for seed in "1234"}
    assert len(outs) == 1 and "File: a.py" in outs.pop()


def test_content_bytes_no_se_toma_por_comprimido():
    from leo_code.core.parser import Capsule, has_content
    c = Capsule(id="a", type="function", name="f", file_path="a.py", start_line=1, end_line=1,
                language="python", signature="f", content=b"x" * 300)
    assert c.content == b"x" * 300 and has_content(c)
    c.content = "y" * 300
    assert c.content == "y" * 300 and has_content(c)


def test_content_largo_se_comprime_y_vuelve_igual():
    from leo_code.core import parser
    c = parser.Capsule(id="a", type="function", name="f", file_path="a.py", start_line=1,
                       end_line=1, language="python", signature="f", content="")
    texto = "def f():\n    return 'ñ\udc80'\n" * 80
    parser._content_set(c, texto)
    assert type(c._cz) is parser._Z and len(c._cz) < len(texto)
    assert parser._content_get(c) == texto
    parser._content_set(c, "corto")
    assert c._cz == "corto" and parser._content_get(c) == "corto"
