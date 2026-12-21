"""Regression: el grafo de llamadas TS/JS sale del AST (tree-sitter), SOUND+COMPLETE
con la misma regla de callee que el compilador TS. Antes era una regex 74%/60%."""

import pytest

pytest.importorskip("tree_sitter_typescript")

from leo_code.core.parser_ts import extract_from_tree_sitter


def _calls(name, caps):
    return set(next(c for c in caps if c.name == name).calls)


SRC = """\
function top(a, b) {
  helper();
  obj.method(a);
  return qux(a, b);
}

class C {
  m() {
    this.x();
    free();
  }
}
"""


def test_name_and_member_calls():
    caps = extract_from_tree_sitter(SRC, "x.ts", "typescript")
    assert _calls("top", caps) == {"helper", "method", "qux"}   # identifier + member.property
    assert _calls("m", caps) == {"x", "free"}


def test_tagged_template_is_not_a_call():
    # `dedent`...`` es TaggedTemplateExpression para tsc, NO una llamada → no debe aparecer.
    caps = extract_from_tree_sitter("function f(){ dedent`hi ${x}`; real(); }", "x.ts", "typescript")
    assert _calls("f", caps) == {"real"}


def test_call_with_type_arguments_and_unary():
    # `!!forEach<A,B>(x)` — tree-sitter envuelve el callee en unary; debe resolver a forEach.
    src = "function k(els){ return !!forEach<A | B, boolean>(els, x => g(x)); }"
    caps = extract_from_tree_sitter(src, "x.ts", "typescript")
    assert {"forEach", "g"} <= _calls("k", caps)


def test_awaited_call_with_type_arguments():
    # `await this.get<T>(k)`: tree-sitter envuelve el callee en await_expression.
    caps = extract_from_tree_sitter("async function a(){ await this.get<T>(k); await go<T>(1); }",
                                    "x.ts", "typescript")
    assert _calls("a", caps) == {"get", "go"}


DECORATED = """\
const method3 = "method3";
class C {
    @dec(1) method1() {}
    @dec(2) ["method2"]() {}
    @dec(3) [method3]() {}
    @Get('/x')
    @UseGuards(AuthGuard)
    // comentario entre decorador y método
    findAll() { svc.list(); }
    plain() { other(); }
}
"""


@pytest.mark.parametrize("lang,path", [("typescript", "x.ts"), ("javascript", "x.js")])
def test_member_decorator_calls_belong_to_the_method(lang, path):
    # En tree-sitter TS el decorador de un miembro es HERMANO del method_definition en
    # class_body; tsc (y ast en Python) lo cuelga del método: sus llamadas son del método.
    caps = extract_from_tree_sitter(DECORATED, path, lang)
    assert _calls("method1", caps) == {"dec"}
    assert _calls('["method2"]', caps) == {"dec"}
    assert _calls("[method3]", caps) == {"dec"}
    assert _calls("findAll", caps) == {"Get", "UseGuards", "list"}
    assert _calls("plain", caps) == {"other"}   # el decorador del vecino no se cuela


def test_decorated_method_keeps_its_name_line():
    # file:line del método = línea del nombre (como el `def` en Python), no la del `@`
    caps = extract_from_tree_sitter(DECORATED, "x.ts", "typescript")
    assert next(c for c in caps if c.name == "findAll").start_line == 9


@pytest.mark.parametrize("src,name,expected", [
    # fuera de una función async, `await(x)` es para tsc una llamada al identificador `await`
    ("function f() { const x = await(Promise.resolve(1)); }", "f", {"await", "resolve"}),
    ("class C { m() { await(z()); } }", "m", {"await", "z"}),
    ("async function f() { const g = () => await(y()); }", "f", {"await", "y"}),
    # dentro de una async es un AwaitExpression, sin paréntesis también
    ("async function f() { const x = await(Promise.resolve(1)); }", "f", {"resolve"}),
    ("function f() { const g = async () => await(y()); }", "f", {"y"}),
    ("function f() { await x; }", "f", set()),
])
def test_await_call_outside_async_like_tsc(src, name, expected):
    assert _calls(name, extract_from_tree_sitter(src, "x.ts", "typescript")) == expected


@pytest.mark.parametrize("src,name,expected", [
    # el inicializador de un campo no hereda el async de la función exterior; static {} sí es await
    ("async function f(){ class C { y = await(x()); } }", "f", {"await", "x"}),
    ("function f(){ class C { static { await(x()); } } }", "f", {"x"}),
    # encadenado: `await(a)(b)` y `await(a).foo()` siguen siendo la llamada `await(a)`
    ("function f(){ await(a)(b); }", "f", {"await"}),
    ("function f(){ await(a).foo(); }", "f", {"await", "foo"}),
    ("async function f(){ await(a).foo(); }", "f", {"foo"}),
    # una clave computada se evalúa fuera del método: manda el async exterior
    ("async function f(){ class C { [await(x())]() {} } }", "f", {"x"}),
    ("async function f(){ class C { [await(x())] = 1 } }", "f", {"x"}),
])
def test_await_context_edges_like_tsc(src, name, expected):
    assert _calls(name, extract_from_tree_sitter(src, "x.ts", "typescript")) == expected


def test_same_name_same_line_symbols_keep_distinct_ids():
    # get/set o claves repetidas en una línea: con id archivo:línea:nombre el índice (dict
    # por id) se quedaba con uno y perdía las llamadas del otro
    src = "const o = { get q() { return a(); }, set q(v) { b(); } };\n" \
          "const xs = [{ run: () => c() }, { run: () => d() }];\n"
    caps = extract_from_tree_sitter(src, "x.ts", "typescript")
    assert len({c.id for c in caps}) == len(caps)
    assert sorted(sorted(c.calls) for c in caps if c.name == "q") == [["a"], ["b"]]
    assert sorted(sorted(c.calls) for c in caps if c.name == "run") == [["c"], ["d"]]
    assert "x.ts:1:q" in {c.id for c in caps}   # el primero conserva el id de siempre


def test_quoted_constructor_is_the_constructor_like_tsc():
    # en una clase, `"constructor"() {}` ES el constructor (ES2015); computado u objeto, no
    src = r'''class C { "constructor"() { a(); } }
class D { 'constructor'() { b(); } }
class F { "\x63onstructor"() { c(); } }
class G { "co\nstructor"() { d(); } }
class E { ['constructor']() { e(); } }
var o = { "constructor"() { f(); } };
'''
    names = {c.start_line: c.name for c in extract_from_tree_sitter(src, "x.ts", "typescript")
             if c.type == "method"}
    assert names == {1: "constructor", 2: "constructor", 3: "constructor",
                     4: r'"co\nstructor"', 5: "['constructor']", 6: '"constructor"'}


def test_exported_decorated_class_like_non_exported():
    # `@Dec() export class A`: el decorador cuelga del export_statement en tree-sitter; para tsc
    # (y para leo sin export) es de la clase: su llamada y la línea del `@`
    src = "@Injectable()\nexport class A { m() { x(); } }\n@Dec()\nclass B {}\n" \
          "@Dec() export default class D {}\n"
    caps = {c.name: c for c in extract_from_tree_sitter(src, "x.ts", "typescript")}
    assert (caps["A"].start_line, set(caps["A"].calls)) == (1, {"Injectable", "x"})
    assert (caps["B"].start_line, set(caps["B"].calls)) == (3, {"Dec"})
    assert (caps["D"].start_line, set(caps["D"].calls)) == (5, {"Dec"})
    assert caps["m"].start_line == 2


def test_abstract_then_newline_class_starts_at_class_like_tsc():
    # `abstract⏎class B {}`: por ASI `abstract` es otra sentencia y B empieza en `class`.
    src = "abstract\nclass B {}\nabstract class A {}\n@d() export abstract class Z {}\n"
    lines = {c.name: c.start_line for c in extract_from_tree_sitter(src, "x.ts", "typescript")}
    assert lines == {"B": 2, "A": 3, "Z": 4}


def test_export_newline_decorated_class_starts_at_export_like_tsc():
    # `export⏎@D()⏎class C`: tree-sitter lo lee como `export` suelto + clase (sin error);
    # para tsc es una clase exportada que empieza en `export`
    src = "export\n@D()\nclass C { m() { a(); } }\nexport\n  @E class F {}\n"
    caps = {c.name: c for c in extract_from_tree_sitter(src, "x.ts", "typescript")}
    assert (caps["C"].start_line, set(caps["C"].calls)) == (1, {"D", "a"})
    assert (caps["F"].start_line, caps["m"].start_line) == (4, 3)


def test_interface_then_newline_is_not_an_interface_like_tsc():
    # `interface⏎I⏎{}`: por ASI son dos identificadores y un bloque, no una interfaz
    src = "function f() {\n  interface\n  I\n  {}\n}\ninterface J {}\n"
    names = {c.name for c in extract_from_tree_sitter(src, "x.ts", "typescript")}
    assert names == {"f", "J"}


@pytest.mark.parametrize("path,lang", [("x.ts", "typescript"), ("x.js", "javascript")])
def test_accessor_keyword_on_its_own_line_like_tsc(path, lang):
    # `get⏎x() {}` es un accessor para tsc (empieza en `get`); tree-sitter da campo + método
    src = "class C {\n  get\n  x() { return 1 }\n  set\n  x(v) { }\n  y() {}\n}\n"
    lines = sorted((c.name, c.start_line) for c in extract_from_tree_sitter(src, path, lang)
                   if c.type == "method")
    assert lines == [("x", 2), ("x", 4), ("y", 6)]


@pytest.mark.parametrize("src,name,expected", [
    # nivel superior de un módulo (import/export) es contexto await; el de un script no
    ("export {};\nclass K { [await(1)]() {} }", "K", set()),
    ("class K { [await(1)]() {} }", "K", {"await"}),
    # el decorador de un campo o de un parámetro se evalúa fuera de su dueño
    ("async function g(){ class D { @dec(await(3)) x = 1; } }", "g", {"dec"}),
    ("async function g(){ class D { m(@dec(await(4)) p) {} } }", "g", {"dec"}),
    ("class A { async m(@dec(await(1)) p) {} }", "A", {"await", "dec"}),
    # el decorador de un método no salta la función exterior
    ("async function g(){ class D { @dec(await(5)) m() {} } }", "g", {"dec"}),
    # comentario entre `await` y `(`, y `await<T>(x)`
    ("function e(){ await /* c */ (1); }", "e", {"await"}),
    ("function e(){ await<number>(5); }", "e", {"await"}),
])
def test_await_context_second_review_like_tsc(src, name, expected):
    assert _calls(name, extract_from_tree_sitter(src, "x.ts", "typescript")) == expected


def test_constructor_key_continuation_and_accessors_like_tsc():
    src = 'class P { "con\\\nstructor"() { a(); } }\n' \
          'class N { *"constructor"() {} }\nclass M { get "constructor"() { return 1; } }\n' \
          'class Q { "\\u{110000}x"() {} }\n'
    names = {c.start_line: c.name for c in extract_from_tree_sitter(src, "x.ts", "typescript")
             if c.type == "method"}
    assert names[1] == "constructor"            # `\` + salto es continuación: "constructor"
    assert names[3] == '"constructor"' and names[4] == '"constructor"'
    assert 5 in names                           # escape fuera de rango: no revienta el archivo


def test_three_same_name_same_line_ids_unique_and_first_keeps_id():
    caps = extract_from_tree_sitter("namespace A.A.A { }\nconst o = { get x() { a(); }, set x(v) { b(); } };\n",
                                    "f.ts", "typescript")
    assert len({c.id for c in caps}) == len(caps)
    first_get = next(c for c in caps if c.name == "x" and "a" in c.calls)
    assert first_get.id == "f.ts:2:x"           # el primero en el texto conserva el id


def test_each_thread_gets_its_own_parser():
    """tree-sitter 0.27 lanza "the parser is already in use" si dos hilos comparten un
    Parser, y el indexador parsea con un ThreadPoolExecutor: cada hilo, el suyo."""
    import threading
    from leo_code.core.parser_ts import _parser
    got = []
    t = threading.Thread(target=lambda: got.append(_parser("typescript")))
    t.start(); t.join()
    assert got[0] is not _parser("typescript")
    assert _parser("typescript") is _parser("typescript")   # en el mismo hilo, cacheado


def test_concurrent_parsing_matches_serial_and_never_falls_back():
    """Con un Parser compartido, 0.27 rompía ~93% de los parseos en paralelo y
    parser.py caía en silencio a la regex (símbolos `ts`/`or` sacados de imports y
    comentarios en microsoft/TypeScript)."""
    from concurrent.futures import ThreadPoolExecutor
    src = 'import { a } from "./x.ts";\n// a or b\n' + "".join(
        f"export function f{i}(x: number): number {{ return a(x) + {i}; }}\n" for i in range(300))
    def names(_):
        return sorted((c.name, c.start_line, tuple(c.calls or ())) for c in
                      extract_from_tree_sitter(src, "big.ts", "typescript"))
    serial = names(0)
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(names, range(32)))
    assert all(r == serial for r in results)
    assert not {"ts", "or"} & {n for n, _, _ in serial}


ROUTES = """\
const app = express();
function list(req, res) { res.json(load()); }
app.get('/api/users/:id', (req, res) => { res.json(findUser(req.params.id)); });
app.post(`/api/items`, auth, ctrl.create);
api.get('/api/x', list);
app.get('/api/' + v, list);
"""


def test_route_statements_are_symbols_with_their_handlers():
    """Una ruta Express a nivel de módulo no caía en ninguna cápsula: ni la ruta existía ni
    su handler tenía llamadores (pasado como valor no es una llamada)."""
    caps = extract_from_tree_sitter(ROUTES, "server.js", "javascript")
    names = {c.name for c in caps}
    assert {"GET /api/users/:id", "POST /api/items"} <= names
    assert "findUser" in _calls("GET /api/users/:id", caps)
    assert {"auth", "create"} <= _calls("POST /api/items", caps)
    # `api.get` suele ser un cliente; una ruta que no es un literal no es un símbolo
    assert not any(n.startswith("GET /api/x") or n.startswith("GET /api/'") for n in names)


def test_a_syntax_error_only_loses_the_broken_declaration():
    src = ("export function ok1() { return 1; }\n"
           "function broken( { return ; ;; }}}\n"
           "export function ok2() { return ok1(); }\n"
           "class K { m() { ok2(); } }\n")
    caps = extract_from_tree_sitter(src, "b.ts", "typescript")
    by = {c.name: c for c in caps}
    assert {"ok1", "ok2", "K", "m"} <= set(by)
    assert by["ok2"].start_line == 3 and "ok1" in by["ok2"].calls
    assert by["m"].start_line == 4


IMPORTS = """\
import { arrow as ar, renamed } from './lib';
import * as ns from '../shared/y';
import { helper } from './lib/y.js';
import Def from './lib/y';
import { ext } from 'pkg';
export function main() { ar(); renamed(); ns.helper(); helper(); Def(); ext(); obj.helper(); }
function each(helper) { helper(); }
const Page = () => <Ar />;
"""


def test_calls_to_relative_imports_name_their_file_and_undo_aliases():
    """Con dos `render` en el repo, `import {render} from './dup2'` iba a los dos; y
    `import {arrow as ar}` dejaba `ar()` sin llegar a `arrow`."""
    caps = extract_from_tree_sitter(IMPORTS, "/r/src/main.tsx", "typescript")
    assert _calls("main", caps) == {
        "/r/src/lib.*:arrow", "/r/src/lib.*:renamed", "/r/shared/y.*:helper",
        "/r/src/lib/y.*:helper", "helper",            # `obj.helper()` sigue por nombre
        "Def", "ext"}                                 # default y paquetes: por nombre
    assert _calls("each", caps) == {"helper"}         # el parámetro tapa el import


def test_import_path_matches_extension_and_index():
    from leo_code.core.graphquery import _in_file

    class C:
        def __init__(self, f): self.file_path = f
    assert _in_file(C("/r/src/lib/index.ts"), "/r/src/lib.*")
    assert _in_file(C(r"C:\r\src\dup2.tsx"), "C:/r/src/dup2.*")
    assert not _in_file(C("/r/src/dup.ts"), "/r/src/dup2.*")
    assert not _in_file(C("/r/src/xlib.ts"), "src/lib.*")


def test_recovery_does_not_split_inside_literals_and_keeps_decorators():
    src = ("const t = `\n"
           "function fake(){ y() }\n"
           "`;\n"
           "function broken( { ;; }}}\n"
           "@Dec()\n"
           "export class C { m() { ok(); } }\n")
    caps = extract_from_tree_sitter(src, "b.ts", "typescript")
    by = {c.name: c for c in caps}
    assert "fake" not in by
    assert by["C"].start_line == 5 and "Dec" in by["C"].calls
    assert by["m"].start_line == 6


def test_recovery_cost_is_linear():
    import time
    body = "".join(f"function f{i}() {{ return {i}; }}\n" for i in range(3000))
    src = "function broken( { ;; }}}\n" + "\n" * 50_000 + body
    t = time.perf_counter()
    caps = extract_from_tree_sitter(src, "big.ts", "typescript")
    assert time.perf_counter() - t < 10
    assert {c.name for c in caps} >= {"f0", "f2999"}
    assert next(c for c in caps if c.name == "f2999").start_line == 50_002 + 2999


def test_rest_param_and_method_param_shadow_an_alias_in_decorators_too():
    src = ("import { a as b } from './m';\n"
           "function f1(...b) { b(); }\n"
           "class K { @b() m(b) {} }\n")
    caps = extract_from_tree_sitter(src, "x.ts", "typescript")
    assert _calls("f1", caps) == {"b"}
    assert _calls("m", caps) == {"b"} and _calls("K", caps) == {"b"}


def test_route_symbol_names_are_not_file_or_class_qualified():
    from leo_code.core.graphquery import GraphQuery, _bare, _split_file
    name = "GET /api/v2.1/items/:id"
    assert _bare(name) == name and _split_file(name) == ("", name)
    caps = extract_from_tree_sitter("app.get('/api/v2.1/items/:id', h);\nfunction h() {}\n",
                                    "s.ts", "typescript")
    gq = GraphQuery({c.id: c for c in caps})
    assert gq.where(name).found and not gq.where("id").found
    assert [c.name for c in gq.callers_of_def(next(c for c in caps if c.name == "h"))] == [name]
