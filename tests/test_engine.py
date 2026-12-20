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


def _archivo_primero(ctx: str, root) -> str:
    import os
    import re
    p = re.search(r"^\[[^\]|]+\|\w+\] (\S+)", ctx, re.M).group(1)
    return os.path.relpath(p, root).replace("\\", "/")


def _repo_con_stems_repetidos(tmp_path):
    # Medido (#26) en django: con la ruta escrita («tests/migrations/base.py»), las palabras de
    # la ruta casaban stems de otros archivos —«tests» con los cientos de tests.py— y la ruta
    # pedida lideraba en 13 de 30 consultas; un directorio nombrado, en 0 de 20.
    for d in ("alpha", "beta", "gamma"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "tests.py").write_text(
            "".join(f"def check_{d}_{i}():\n    return {i}\n\n" for i in range(12)), encoding="utf-8")
        (tmp_path / d / "base.py").write_text(f"def base_{d}(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "migrations").mkdir()
    (tmp_path / "tests" / "migrations" / "base.py").write_text(
        "def migrate_base(x):\n    return x\n", encoding="utf-8")
    # mismo stem, mismas palabras de ruta y 25 símbolos que comparten «base»: con el corte a
    # 20 de specific_match echaban al archivo pedido (lo que pasaba en django)
    (tmp_path / "tests" / "migrations" / "app").mkdir()
    (tmp_path / "tests" / "migrations" / "app" / "base.py").write_text(
        "".join(f"def base_check_{i}(x):\n    return x\n\n" for i in range(25)), encoding="utf-8")
    (tmp_path / "tests" / "migrations" / "runner.py").write_text(
        "def run_migrations(x):\n    return x\n", encoding="utf-8")
    _get_indexer().build(str(tmp_path), languages=["python"])


def test_la_ruta_escrita_lidera_aunque_su_stem_se_repita(tmp_path):
    _repo_con_stems_repetidos(tmp_path)
    for q in ("what does tests/migrations/base.py do", r"what does tests\migrations\base.py do",
              "explain `migrations/base.py`", "what does tests/migrations/base do"):
        ctx = compute_context(str(tmp_path), q, task_type_in="code_query")["context"]
        assert _archivo_primero(ctx, tmp_path) == "tests/migrations/base.py", (q, ctx[:300])


def test_la_ruta_absoluta_escrita_tambien_cuenta(tmp_path):
    _repo_con_stems_repetidos(tmp_path)
    q = f"what does {tmp_path / 'tests' / 'migrations' / 'base.py'} do"
    ctx = compute_context(str(tmp_path), q, task_type_in="code_query")["context"]
    assert _archivo_primero(ctx, tmp_path) == "tests/migrations/base.py", ctx[:300]


def test_el_directorio_nombrado_va_primero(tmp_path):
    import os
    import re
    _repo_con_stems_repetidos(tmp_path)
    # la 3.ª: «check» casa con los 36 check_* de fuera y BM25/loose los ponían delante
    for q in ("how does the code in tests/migrations/ work", "how does tests/migrations work",
              "how does tests/migrations check things"):
        ctx = compute_context(str(tmp_path), q, task_type_in="code_query")["context"]
        primeros = re.findall(r"^\[[^\]|]+\|\w+\] (\S+)", ctx, re.M)[:2]
        assert all(os.path.relpath(p, tmp_path).replace("\\", "/").startswith("tests/migrations/")
                   for p in primeros), (q, primeros)


def test_ruta_que_no_existe_conserva_el_casado_por_stem(tmp_path):
    # «leo_code/rag/indexer.py» cuando indexer es paquete: sin resolver, la palabra sigue valiendo
    _repo_con_stems_repetidos(tmp_path)
    ctx = compute_context(str(tmp_path), "what does nothere/runner.py do", task_type_in="code_query")["context"]
    assert _archivo_primero(ctx, tmp_path) == "tests/migrations/runner.py", ctx[:300]


def test_written_paths_resuelve_solo_lo_que_existe():
    from leo_code.engine import written_paths as wp
    fs = {"tests/migrations/base.py", "tests/migrations/app/base.py", "base.py", "src/app.ts"}
    assert wp("explain `migrations/base.py`.", fs)[0] == {"tests/migrations/base.py"}
    assert wp("what does ./base.py do", fs)[0] == {"base.py"}          # la entera gana al sufijo
    assert wp("open src/app", fs)[0] == {"src/app.ts"}                  # sin extensión
    assert wp("how does tests/migrations/ work", fs)[:2] == (set(), {"tests/migrations"})
    assert wp("look at migrations/app", fs)[1] == {"tests/migrations/app"}
    q = "and/or http://example.com/a or /other/repo/tests/migrations/base.py"
    assert wp(q, fs, "/repo") == (set(), set(), q)                      # nada resuelve: intacta
    import os
    root = os.path.abspath("repo")
    assert wp(f"x {os.path.join(root, 'src', 'app.ts')} y", fs, root)[0] == {"src/app.ts"}  # absoluta


def test_las_palabras_de_la_ruta_no_nombran_simbolos_sueltos(tmp_path):
    # django: «how does the code in tests/defer_regress/ work» abría con QuerySet.defer y
    # «django/conf/» con un método `django` de gdal: la ruta no es un nombre de símbolo.
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "query.py").write_text(
        "class QuerySet:\n    def defer(self):\n        return self\n", encoding="utf-8")
    (tmp_path / "defer_regress").mkdir()
    (tmp_path / "defer_regress" / "models.py").write_text(
        "class Item:\n    def save(self):\n        return 1\n", encoding="utf-8")
    _get_indexer().build(str(tmp_path), languages=["python"])
    ctx = compute_context(str(tmp_path), "how does the code in defer_regress/ work",
                          task_type_in="code_query")["context"]
    assert _archivo_primero(ctx, tmp_path) == "defer_regress/models.py", ctx[:300]


def test_un_directorio_cuyos_simbolos_no_casan_ninguna_palabra_tambien_entra(tmp_path):
    # «zz» no nombra ningún archivo ni símbolo: solo el canal del directorio puede traerlos
    (tmp_path / "zz").mkdir()
    (tmp_path / "zz" / "mod.py").write_text("def alpha_one(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "other.py").write_text(
        "".join(f"def code_work_{i}(x):\n    return x\n\n" for i in range(30)), encoding="utf-8")
    _get_indexer().build(str(tmp_path), languages=["python"])
    ctx = compute_context(str(tmp_path), "how does the code in zz/ work", task_type_in="code_query")["context"]
    assert _archivo_primero(ctx, tmp_path) == "zz/mod.py", ctx[:300]


def test_written_paths_no_se_cuelga_con_una_palabra_enorme():
    import time
    from leo_code.engine import written_paths as wp
    t0 = time.perf_counter()
    wp("what is " + "a." * 20_000, {"src/app.ts"})       # un blob pegado en la pregunta
    assert time.perf_counter() - t0 < 1                    # cuadrático eran ~20 s
