"""Smoke test: compute_context arma un subgrafo comprimido sin reventar."""

from leo_code.engine import _get_indexer, compute_context


def test_compute_context_finds_named_function(tmp_path):
    (tmp_path / "greet.py").write_text(
        "def say_hello():\n    return 'hi'\n", encoding="utf-8"
    )
    _get_indexer().build(str(tmp_path), languages=["python"])

    result = compute_context(str(tmp_path), "say_hello", task_type_in="code_query")

    assert "say_hello" in result["context"]
    assert result["capsules_total"] >= 1
    assert result["tokens"] > 0
    assert result["task_type"] == "code_query"


def test_compute_context_no_code_returns_documents(tmp_path):
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "notas.txt").write_text(
        "Este modulo explica la arquitectura general del sistema.\n", encoding="utf-8"
    )
    _get_indexer().build(str(tmp_path), languages=["python", "text"])

    result = compute_context(str(tmp_path), "arquitectura", task_type_in="no_code")

    assert result["task_type"] == "no_code"
    assert result["capsules_total"] >= 1
    assert "arquitectura" in result["context"].lower()


def test_la_ruta_de_fuera_del_repo_no_casa_con_la_pregunta(tmp_path):
    # La búsqueda por ruta miraba la ruta ABSOLUTA: con el repo bajo C:/Users/…/AppData,
    # «where is user data stored» casaba con todas las cápsulas por la carpeta padre.
    repo = tmp_path / "userdata" / "proj"
    repo.mkdir(parents=True)
    (repo / "store.py").write_text("def store_record(rec):\n    return rec\n", encoding="utf-8")
    (repo / "misc.py").write_text(
        "".join(f"def unrelated_{i}():\n    return {i}\n\n" for i in range(20)), encoding="utf-8")
    _get_indexer().build(str(repo), languages=["python"])

    ctx = compute_context(str(repo), "where is user data stored", task_type_in="code_query")["context"]

    assert "unrelated_" not in ctx, ctx


def _primer_simbolo(ctx: str) -> str:
    import re
    return re.search(r"^\[([^\]|]+)\|", ctx, re.M).group(1)


def test_el_identificador_escrito_tal_cual_lidera_aunque_otras_palabras_nombren_archivos(tmp_path):
    # Medido (#24): «how does compute_context use the scorer and bm25 code» abría con 20
    # cápsulas de scorer.py/bm25.py y compute_context salía el 15.º, sin cuerpo; con
    # consultas así el símbolo nombrado lideraba en 0 de 40 (leo-code) y 1 de 40 (django).
    (tmp_path / "scorer.py").write_text(
        "".join(f"def score_{i}(x):\n    return x + {i}\n\n" for i in range(25)), encoding="utf-8")
    (tmp_path / "bm25.py").write_text("def okapi(q):\n    return q\n", encoding="utf-8")
    (tmp_path / "engine.py").write_text(
        "def compute_context(q):\n    return score_0(okapi(q))\n", encoding="utf-8")
    _get_indexer().build(str(tmp_path), languages=["python"])

    ctx = compute_context(str(tmp_path), "how does compute_context use the scorer and bm25 code",
                          task_type_in="code_query")["context"]
    assert _primer_simbolo(ctx) == "compute_context", ctx[:300]


def test_una_palabra_corriente_que_es_nombre_de_simbolo_no_pasa_delante_del_archivo_nombrado(tmp_path):
    # «run» o «save» son palabras de la pregunta, no un identificador escrito: el archivo
    # nombrado («scorer») sigue liderando, como antes.
    (tmp_path / "scorer.py").write_text("def rank_all(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "jobs.py").write_text("def save(x):\n    return x\n", encoding="utf-8")
    _get_indexer().build(str(tmp_path), languages=["python"])

    ctx = compute_context(str(tmp_path), "how does the scorer save results",
                          task_type_in="code_query")["context"]
    assert _primer_simbolo(ctx) == "rank_all", ctx[:300]


def test_el_identificador_escrito_no_lo_echan_del_corte_sus_partes(tmp_path):
    # «delete_file» se expande a «delete»: en django, decenas de `delete` llenaban los 5
    # huecos de símbolos nombrados y delete_file ni salía (19/40 consultas así).
    for i in range(8):
        (tmp_path / f"store{i}.py").write_text(
            f"class S{i}:\n    def delete(self):\n        return {i}\n", encoding="utf-8")
    (tmp_path / "zcollect.py").write_text(
        "class Command:\n    def delete_file(self, path):\n        return path\n", encoding="utf-8")
    (tmp_path / "jobs.py").write_text("def run_job(x):\n    return x\n", encoding="utf-8")
    _get_indexer().build(str(tmp_path), languages=["python"])

    ctx = compute_context(str(tmp_path), "how does delete_file use the jobs code",
                          task_type_in="code_query")["context"]
    assert _primer_simbolo(ctx).endswith("delete_file"), ctx[:300]


def test_written_identifier_reconoce_la_forma_de_codigo():
    from leo_code.engine import _written_identifier as w
    assert w("compute_context", "how does compute_context rank")
    assert w("BM25Index", "what does BM25Index store")             # camelCase
    assert w("save", "how does `save` write the index")            # entre comillas invertidas
    assert not w("save", "how does the scorer save results")        # palabra corriente
    assert not w("get_x", "how does get_x_y work")                  # parte de otro identificador
    assert not w("__init__", "how does init work")
    assert w("HTTPServer", "how does HTTPServer bind")
    assert not w("Command", "how does Command run") and not w("HTTP", "how does HTTP fail")
