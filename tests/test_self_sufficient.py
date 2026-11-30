"""self_sufficient (vía MCP): el contexto incluye cuerpos y no manda a read_file.

Motivación (benchmark M0): el agente MCP llamaba get_context y RELEÍA archivos
igualmente (hasta 15 relecturas/tarea) porque el contexto era firma+docstring.
"""

import re

from leo_code.rag.compressor import compress
from leo_code.core.parser import Capsule


def _cap(name: str, body: str) -> Capsule:
    return Capsule(
        id=name, type="function", name=name, file_path=f"src/{name}.py",
        start_line=1, end_line=50, language="python",
        signature=f"def {name}()", content=body, docstring=f"doc de {name}",
        calls=[], imports=[],
    )


def test_code_edit_self_sufficient_incluye_cuerpo_y_no_manda_a_read_file():
    caps = [_cap("target_fn", "def target_fn():\n    return 42\n" * 30)]
    default = compress(caps, caps, task_type="code_edit")
    ss = compress(caps, caps, task_type="code_edit", self_sufficient=True)

    assert "return 42" not in default          # antes: solo firma+docstring
    assert "read_file" in default              # antes: footer invitaba a releer
    assert "return 42" in ss                   # ahora: cuerpo incluido
    assert "read_file" not in ss               # y sin invitación a releer

    # cuerpos largos: cap 2500 (medido en c5b: respuestas gordas ceban mas
    # exploracion en vez de sustituirla)
    big = [_cap("big_fn", "x = 1\n" * 2000)]  # 12000 chars
    ss_big = compress(big, big, task_type="debug", self_sufficient=True)
    body = ss_big.split("content")[1] if "content" in ss_big else ss_big
    assert 2000 < len(body) < 4000


def test_default_no_cambia_para_agente_nativo():
    caps = [_cap("f", "def f():\n    pass")]
    assert compress(caps, caps, task_type="code_edit") == compress(
        caps, caps, task_type="code_edit", self_sufficient=False)


def _cuerpos(ctx: str) -> list[str]:
    """Nombres de los símbolos que salen con bloque de código (no solo firma)."""
    return re.findall(r"^\[([^\]|]+)\|\w+\][^\n]*\n```", ctx, re.M)


def test_code_query_self_sufficient_da_cuerpo_a_los_siguientes_no_solo_al_primero():
    # Medido en nl_retrieval_bench: el símbolo correcto salía en el puesto 2-5 solo con
    # firma en 9 de 30 preguntas; el agente tenía que leer el archivo.
    caps = [_cap(f"f{i}", f"def f{i}():\n    return {i}\n") for i in range(7)]
    ss = compress(caps, caps, task_type="code_query", self_sufficient=True)
    assert _cuerpos(ss) == ["f0", "f1", "f2", "f3", "f4"]       # líder + 4 más
    assert "## f5 (FUNCTION)" in ss                              # el resto, firma
    # sin self_sufficient (agente nativo, HTTP) no cambia: solo el líder lleva cuerpo
    assert _cuerpos(compress(caps, caps, task_type="code_query")) == ["f0"]


def test_code_query_cuerpos_extra_capados_y_dentro_del_presupuesto():
    big = "def g():\n" + "    x = 1\n" * 400                     # ~4000 car.
    caps = [_cap("lead", "def lead():\n    pass\n"), _cap("g", big)]
    ss = compress(caps, caps, task_type="code_query", self_sufficient=True)
    bloque = ss.split("[g|function]")[1]
    assert "# ... [truncated]" in bloque and 1400 < len(bloque) < 1600
    # un cuerpo que no cabe en lo que queda del presupuesto se queda en firma
    caps3 = [_cap("lead", "def lead():\n" + "    y = 2\n" * 140), _cap("g", big)]
    ss3 = compress(caps3, caps3, budget_tokens=500, task_type="code_query", self_sufficient=True)
    assert _cuerpos(ss3) == ["lead"] and "## g (FUNCTION)" in ss3


def test_code_query_sin_cuerpo_extra_para_tests_ni_imports():
    t = _cap("test_x", "def test_x():\n    assert 1\n")
    t.type = "test"
    imp = _cap("imps", "from os import path\n")
    caps = [_cap("lead", "def lead():\n    pass\n"), t, imp, _cap("h", "def h():\n    return 3\n")]
    ss = compress(caps, caps, task_type="code_query", self_sufficient=True)
    assert _cuerpos(ss) == ["lead", "h"]


if __name__ == "__main__":
    test_code_edit_self_sufficient_incluye_cuerpo_y_no_manda_a_read_file()
    test_default_no_cambia_para_agente_nativo()
    print("OK")
