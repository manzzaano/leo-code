"""Parser de código fuente a cápsulas (funciones, clases, módulos).

Soporta Python vía ast.parse() y tree-sitter para multi-lenguaje.
"""

import ast
from collections import deque
import bisect
import hashlib
import re
import sys
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable
from typing import Optional


def _interned(v):
    """Misma cadena, un solo objeto: en django 72k cápsulas repetían 2,3k rutas y los mismos
    nombres de llamada, módulo y clase (~40 MB de copias). Las largas (cuerpos) no se repiten."""
    t = type(v)
    if t is str:
        return sys.intern(v) if len(v) <= 160 else v
    if t is list:
        return [_interned(x) for x in v]
    if t is dict:
        return {(sys.intern(k) if type(k) is str else k): _interned(x) for k, x in v.items()}
    return v


@dataclass(slots=True)
class Capsule:
    id: str
    type: str  # function, class, module, variable, constant
    name: str
    file_path: str
    start_line: int
    end_line: int
    language: str
    signature: str
    # El código del símbolo, comprimido si es largo (ver _content_get). Va antes de `content`:
    # __init__ asigna los campos en orden y, detrás, pisaría lo que deja el setter.
    _cz: object = field(default="", init=False, compare=False, repr=False)
    content: str
    docstring: Optional[str] = None
    calls: list[str] = field(default_factory=list)
    called_by: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    properties: dict = field(default_factory=dict)
    # Caché de boundary._scan (no se compara ni se guarda). Campo y no atributo suelto:
    # añadirlo después a 74k instancias rompía el reparto de claves de sus __dict__ y la
    # reconstrucción en frío subía 3 µs/símbolo (django).
    _http_scan: Optional[tuple] = field(default=None, compare=False, repr=False)

    def __post_init__(self):
        for f in ("type", "name", "file_path", "language"):
            v = getattr(self, f)
            if type(v) is str:
                setattr(self, f, sys.intern(v))
        self.calls = _interned(self.calls)
        self.called_by = _interned(self.called_by)
        self.imports = _interned(self.imports)
        self.properties = _interned(self.properties)


# `content` comprimido en memoria: el código de los símbolos era la mayor parte de la RAM de
# un índice. Solo los largos: en django, desde 1024 caracteres son el 9 % de los símbolos y
# 20,8 de los 26,4 MB que se ahorrarían comprimiéndolo todo. Coste: la reconstrucción en
# frío lee el código de todos (frontera HTTP) y descomprimir los grandes suma ~1,3 µs por
# símbolo (local, django: 15,1 → 16,5); subir el umbral apenas lo baja, porque lo caro son
# los textos más grandes. Ver el presupuesto de la auditoría (e).
_CZ_MIN = 1024


class _Z(bytes):
    """Texto comprimido; un `bytes` que llegue como content se guarda tal cual."""
    __slots__ = ()


def _content_get(self) -> str:
    v = self._cz
    return zlib.decompress(v).decode("utf-8", "surrogatepass") if type(v) is _Z else v


def _content_set(self, v) -> None:
    if type(v) is str and len(v) >= _CZ_MIN:
        v = _Z(zlib.compress(v.encode("utf-8", "surrogatepass"), 1))
    self._cz = v


def has_content(c) -> bool:
    """`bool(c.content)` sin descomprimir: en bucles sobre todo el índice."""
    v = getattr(c, "_cz", None)
    return bool(c.content if v is None else v)


Capsule.content = property(_content_get, _content_set)


def _make_id(file_path: str, start_line: int, signature: str) -> str:
    raw = f"{file_path}::{start_line}::{signature}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")


def _source_lines(content: str) -> list[str]:
    """Líneas con su final, partidas como `ast` (no parte en \\f, a diferencia de splitlines)."""
    return _LINE.findall(content)


def _segment(lines: list[str], node) -> str:
    """`ast.get_source_segment` sin re-partir el archivo en cada llamada: eso era el 38% del
    parseo de django (37,5 → 15,1 s, salida idéntica). Las columnas de `ast` son bytes UTF-8."""
    first, last = node.lineno - 1, node.end_lineno - 1
    if first == last:
        return lines[first].encode()[node.col_offset:node.end_col_offset].decode()
    return "".join([lines[first].encode()[node.col_offset:].decode(), *lines[first + 1:last],
                    lines[last].encode()[:node.end_col_offset].decode()])


def _own_forms(node: ast.ClassDef) -> list[list[str]]:
    """Formas de llamada del cuerpo de la clase fuera de sus métodos (que son cápsulas
    propias). GraphQuery cita la clase como llamadora solo por estas: con todas, la clase
    salía como llamadora de todo (40 % de las citas de who_calls en leo-code) y sus
    `self.x()`, sin clase con la que resolverse, caían en otras clases. `calls` sigue
    teniéndolas todas: la búsqueda (get_context) cuenta con ellas."""
    skip = {id(m) for m in _scope_nodes(node) if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
    forms: dict = {}
    todo = deque([node])
    while todo:
        n = todo.popleft()
        if isinstance(n, ast.Call):
            form = call_form(n.func)
            if form:
                forms[form] = None
        todo.extend(c for c in ast.iter_child_nodes(n) if id(c) not in skip)
    return [list(f) for f in forms]


def _node_calls(node) -> list[str]:
    """Llamadas dentro de un nodo: nombres `foo()` (Name) Y `obj.foo()` (Attribute).
    Consistente para funciones, métodos y clases — el grafo no debe perder aristas
    de método según el tipo de cápsula (era un bug: funciones solo capturaban Name)."""
    calls = []
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            f = child.func
            if isinstance(f, ast.Name):
                calls.append(f.id)
            elif isinstance(f, ast.Attribute):
                calls.append(f.attr)
    return calls


def call_form(f) -> tuple[str, str] | None:
    """(nombre, receptor) de la función llamada: receptor '' = `foo()`, 'X' = `X.foo()`
    con X un nombre simple, 'super()' = `super().foo()`, '.' = cualquier otro receptor
    (`a.b.foo()`, `f().foo()`)."""
    if isinstance(f, ast.Name):
        return f.id, ""
    if isinstance(f, ast.Attribute):
        v = f.value
        if isinstance(v, ast.Name):
            return f.attr, v.id
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "super":
            return f.attr, "super()"
        return f.attr, "."
    return None


def _base_forms(bases) -> list:
    """Bases de una clase con la forma de `call_form`: `Base` → [Base, ''], `m.Base` →
    [Base, m]; de `Generic[T]` se toma `Generic`. Lo que no se puede seguir (`a.b.Base`,
    `with_metaclass(Meta, Base)`) queda con receptor '.': una base desconocida, que puede
    ser cualquier clase con ese nombre (de una llamada, cada argumento)."""
    out = []
    for b in bases:
        if isinstance(b, ast.Subscript):
            b = b.value
        form = call_form(b)
        if form and form[1] != "super()":
            out.append(list(form))
        elif isinstance(b, ast.Call):
            out += [[f[0], "."] for f in map(call_form, b.args) if f] or [["", "."]]
        else:
            out.append([form[0] if form else "", "."])
    return out


def _self_arg(m) -> str:
    """Primer parámetro de un método (`self`, `cls`…); '' si es @staticmethod o no tiene."""
    if any(ast.unparse(d).split(".")[-1] == "staticmethod" for d in m.decorator_list):
        return ""
    args = m.args.posonlyargs + m.args.args
    return args[0].arg if args else ""


def _bind(stmt, alias) -> list:
    """Import → [nombre_local, módulo, atributo, nivel]: `import a.b as X` → [X, 'a.b', '', 0];
    `import a.b` → [a, 'a', '', 0]; `from .m import f as g` → [g, 'm', 'f', 1]."""
    if isinstance(stmt, ast.Import):
        if alias.asname:
            return [alias.asname, alias.name, "", 0]
        top = alias.name.split(".")[0]
        return [top, top, "", 0]
    return [alias.asname or alias.name, stmt.module or "", alias.name, stmt.level]


def _resolution_props(node) -> dict:
    """Lo que GraphQuery necesita para resolver las llamadas de `node` (ver graphquery)."""
    forms, binds, n = {}, [], 0
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            form = call_form(child.func)
            if form:
                forms[form] = None
                n += 1
        elif isinstance(child, (ast.Import, ast.ImportFrom)):
            binds += [_bind(child, a) for a in child.names if a.name != "*"]
    # n_calls = len(calls) al parsear: lo que refgraph/boundary añadan después va detrás
    props = {"call_forms": [list(f) for f in forms], "n_calls": n}
    if binds:
        props["local_binds"] = binds
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        types = _local_types(node)
        if types:
            props["local_types"] = types
        types = _param_types(node)
        if types:
            props["param_types"] = types
        shadow = _shadowed(node, forms)
        if shadow:
            props["shadow"] = shadow
    return props


_SCOPES = (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
           ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _bound(n) -> str | None:
    """Nombre que liga el nodo `n` en su ámbito, o None."""
    if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
        return n.id
    if isinstance(n, ast.arg):
        return n.arg
    if isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
        return n.name
    if isinstance(n, ast.MatchMapping) and n.rest:
        return n.rest
    return None


def _uses(node) -> set[str]:
    """Nombres de llamada o receptores de las llamadas bajo `node` (como `used` en _shadowed)."""
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and (f := call_form(n.func)) and f[1] not in (".", "super()"):
            out.add(f[1] or f[0])
    return out


def _shadowed(fn, forms) -> list[str]:
    """Nombres de llamada (`x()`) o receptores (`x.foo()`) de `fn` que se ligan como variable
    local: parámetro, asignación, bucle, `with`, `except`, def anidada…
    Tapan a la def o al import del archivo con ese nombre (`def eval(cls, arg)` con
    `class arg` en el módulo): GraphQuery no los resuelve por el archivo. Los imports
    locales no cuentan: van en `local_binds`.
    Ámbitos: lo que liga `fn` tapa en toda `fn`; lo que liga una lambda, función anidada o
    comprensión solo cuenta si ese mismo ámbito lo llama (`lambda x: x()` no tapa la `x`
    del archivo que `fn` llama fuera). Sin flujo: la unión puede salir mayor, nunca menor."""
    used = {r or n for n, r in forms if r not in (".", "super()")}
    out = set()
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        n = stack.pop()
        if isinstance(n, _SCOPES):
            if isinstance(n, _DEFS) and n.name in used:
                out.add(n.name)                  # el nombre de una def anidada es de `fn`
            # `:=` dentro de una comprensión o de un default liga en el ámbito de fuera
            out.update(w.target.id for w in ast.walk(n)
                       if isinstance(w, ast.NamedExpr) and w.target.id in used)
            inner = _uses(n) & used
            if inner:
                out.update(x for m in ast.walk(n) if (x := _bound(m)) in inner)
            continue
        x = _bound(n)
        if x in used:
            out.add(x)
        stack.extend(ast.iter_child_nodes(n))
    return sorted(out)


def _ann_form(a) -> tuple[str, str] | None:
    """Clase de una anotación, con la forma de `call_form`: `Foo`, `m.Foo`, `"Foo"`,
    `Foo | None`, `Optional[Foo]`. Lo demás (uniones, genéricos) no se sigue."""
    if isinstance(a, ast.Constant) and isinstance(a.value, str):
        try:
            a = ast.parse(a.value, mode="eval").body
        except SyntaxError:
            return None
    if isinstance(a, ast.BinOp) and isinstance(a.op, ast.BitOr):
        sides = [s for s in (a.left, a.right) if not (isinstance(s, ast.Constant) and s.value is None)]
        return _ann_form(sides[0]) if len(sides) == 1 else None
    if isinstance(a, ast.Subscript) and call_form(a.value) in (("Optional", ""), ("Optional", "typing")):
        return _ann_form(a.slice)
    if isinstance(a, ast.Name) or (isinstance(a, ast.Attribute) and isinstance(a.value, ast.Name)):
        return call_form(a)
    return None


def _param_types(fn) -> dict:
    """Parámetros anotados de `fn` que nada vuelve a ligar: nombre → [forma de su clase].
    GraphQuery los despacha como `self.m()` (la clase y sus subclases). Otra ligadura del
    nombre en `fn` o en sus funciones/lambdas anidadas (sus llamadas suben a `fn`) lo descarta."""
    a = fn.args
    own = set(a.posonlyargs + a.args + a.kwonlyargs)
    types = {p.arg: f for p in own if p.annotation is not None and (f := _ann_form(p.annotation))}
    for n in ast.walk(fn):
        if not types:
            break
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            types.pop(n.id, None)
        elif isinstance(n, ast.arg) and n not in own:
            types.pop(n.arg, None)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            for x in n.names:
                types.pop(x, None)
        elif isinstance(n, ast.alias):
            types.pop((n.asname or n.name).split(".")[0], None)
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            types.pop(n.name, None)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            types.pop(n.rest, None)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not fn:
            types.pop(n.name, None)
    return {k: [list(f)] for k, f in types.items()}


# Literales y comprensiones: su tipo es exacto (nunca una subclase), como `set()`.
_LITERAL_TYPES = {ast.Dict: "dict", ast.DictComp: "dict", ast.Set: "set", ast.SetComp: "set",
                  ast.List: "list", ast.ListComp: "list", ast.Tuple: "tuple", ast.JoinedStr: "str"}


def _literal_form(v) -> tuple[str, str] | None:
    t = _LITERAL_TYPES.get(type(v))
    if t is None and isinstance(v, ast.Constant) and type(v.value) in (str, bytes):
        t = type(v.value).__name__
    return (t, "{}") if t else None   # receptor "{}": marca de literal, no es un nombre


def _local_types(fn) -> dict:
    """Variables de `fn` cuyas asignaciones son TODAS `x = C(...)` / `x = m.C(...)` (también
    `x: T = C(...)`) o un literal/comprensión (tipo builtin):
    nombre → formas de `call_form` de cada C (paso 3). Es el tipo como unión de lo asignado
    (pyright; el grafo de asignaciones de PyCG), sin flujo. Cualquier otra forma de ligar
    el nombre (parámetro, bucle, `with`, `except`, import, `global`…) lo descarta, también
    dentro de funciones anidadas: la unión puede salir mayor, nunca menor."""
    ctor, other, seen = {}, set(), set()
    for n in ast.walk(fn):
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            v = n.value
            f = (call_form(v.func) if isinstance(v, ast.Call) else _literal_form(v)) if v else None
            ts = n.targets if isinstance(n, ast.Assign) else [n.target]
            t = ts[0]
            if len(ts) == 1 and isinstance(t, ast.Name) and f and f[1] not in (".", "super()"):
                ctor.setdefault(t.id, {})[f] = None
                seen.add(t)
            elif v is None and isinstance(t, ast.Name):
                seen.add(t)   # `x: T` sin valor solo declara: no liga
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)) and n not in seen:
            other.add(n.id)
        elif isinstance(n, ast.arg):
            other.add(n.arg)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            other.update(n.names)
        elif isinstance(n, ast.alias):
            other.add((n.asname or n.name).split(".")[0])
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            other.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            other.add(n.rest)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not fn:
            other.add(n.name)
    # ponytail: un metaclass.__call__ o __new__ que devuelva otro tipo engaña a la regla
    return {k: [list(f) for f in v] for k, v in ctor.items() if k not in other}


def _store_refs(tree, capsules: list[Capsule]) -> None:
    """Guarda los nombres que menciona cada cápsula y no están en `calls`, para las aristas de
    referencia (refgraph): antes re-parseaba cada cápsula tras cada edición, 7-11 s en django.
    Un recorrido por archivo; texto y no lista porque son 274k nombres en memoria.
    Sin `refs`: lo que el parser no da entero o no es código propio (entrypoint recortado)."""
    # ponytail: reparto por línea; en `a = 1; b = c` la cápsula de `a` también ve `c`
    occ = sorted((n.lineno, n.id if isinstance(n, ast.Name) else n.attr)
                 for n in ast.walk(tree) if isinstance(n, (ast.Name, ast.Attribute)))
    starts = [line for line, _ in occ]
    for c in capsules:
        if c.type == "entrypoint" or c.signature.startswith(("from ", "import ")):
            continue
        hits = occ[bisect.bisect_left(starts, c.start_line):bisect.bisect_right(starts, c.end_line)]
        c.properties["refs"] = " ".join(sorted({nm for _, nm in hits}.difference(c.calls)))


_BRANCHES = (ast.If, ast.Try, ast.TryStar, ast.ExceptHandler, ast.With, ast.AsyncWith,
             ast.For, ast.AsyncFor, ast.While, ast.Match, ast.match_case)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _branch_defs(node):
    """Defs bajo if/try/with/for/while/match de `node`, sin entrar en otras defs. Las funciones anidadas se
    quedan fuera a propósito: sus llamadas ya suben a la función que las contiene."""
    for ch in ast.iter_child_nodes(node):
        if isinstance(ch, _DEFS):
            yield ch
        elif isinstance(ch, _BRANCHES):
            yield from _branch_defs(ch)


def _is_type_checking(test) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _typing_only(node) -> set[int]:
    """ids de las defs de `node` bajo `if TYPE_CHECKING:` (su cuerpo, no el `else`): en
    ejecución no existen, solo las ve el type checker."""
    out: set[int] = set()

    def walk(n, hidden):
        for ch in ast.iter_child_nodes(n):
            if isinstance(ch, _DEFS):
                if hidden:
                    out.add(id(ch))
            elif isinstance(ch, ast.If) and _is_type_checking(ch.test):
                for s in ch.body:
                    walk(ast.Module(body=[s], type_ignores=[]), True)
                for s in ch.orelse:
                    walk(ast.Module(body=[s], type_ignores=[]), hidden)
            elif isinstance(ch, _BRANCHES):
                walk(ch, hidden)
    walk(node, False)
    return out


def _scope_nodes(node):
    """Hijos directos de un módulo o clase, más las defs condicionales (`try: … except
    ImportError: def f()`): medido en django, 75 defs que perdían símbolo y llamadas."""
    for ch in ast.iter_child_nodes(node):
        yield ch
        if isinstance(ch, _BRANCHES):
            yield from _branch_defs(ch)


def extract_from_python(content: str, file_path: str) -> list[Capsule]:
    """Extrae cápsulas del AST de un archivo Python. 0 dependencias externas."""
    capsules = []
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return capsules

    module_name = Path(file_path).name
    src_lines = _source_lines(content)

    for node in _scope_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                capsules.append(Capsule(
                    id=_make_id(file_path, node.lineno, f"import {alias.name}"),
                    type="module", name=alias.name, file_path=file_path,
                    start_line=node.lineno, end_line=node.end_lineno or node.lineno,
                    language="python", signature=f"import {alias.name}",
                    content=ast.unparse(node),
                    imports=[alias.name],
                    properties={"bind": _bind(node, alias)},
                ))

        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                full = f"{mod}.{alias.name}" if mod else alias.name
                capsules.append(Capsule(
                    id=_make_id(file_path, node.lineno, f"from {mod} import {alias.name}"),
                    type="function" if alias.name[0].islower() else "class",
                    name=full, file_path=file_path,
                    start_line=node.lineno, end_line=node.end_lineno or node.lineno,
                    language="python", signature=f"from {mod} import {alias.name}",
                    content=ast.unparse(node),
                    imports=[mod] if mod else [],
                    properties={"bind": _bind(node, alias)} if alias.name != "*" else {},
                ))

        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_async = isinstance(node, ast.AsyncFunctionDef)

            def _param_str(arg, default=None) -> str:
                p = f"{arg.arg}: {ast.unparse(arg.annotation)}" if arg.annotation else arg.arg
                return f"{p} = {ast.unparse(default)}" if default is not None else p

            all_args = node.args.args
            defaults = node.args.defaults
            pad = len(all_args) - len(defaults)
            params = [_param_str(a, defaults[i - pad] if i >= pad else None) for i, a in enumerate(all_args)]
            returns = ast.unparse(node.returns) if node.returns else "None"
            doc = ast.get_docstring(node)
            lines = (node.end_lineno or node.lineno) - node.lineno + 1
            prefix = "async def" if is_async else "def"
            sig = f"{prefix} {node.name}({', '.join(params)}) -> {returns}"
            # Lo que se muestra: la firma real (*args, **kwargs, keyword-only, `/`) y `->` solo
            # si está anotado. `sig` (la reconstruida) sigue siendo la del id: cambiarla
            # invalidaría embeddings y mapas de guard ya guardados.
            shown_sig = (f"{prefix} {node.name}({ast.unparse(node.args)})"
                         + (f" -> {ast.unparse(node.returns)}" if node.returns else ""))

            calls = _node_calls(node)

            if not doc and lines <= 15:
                doc = (_segment(src_lines, node) or "")[:300]

            # Decorators
            decorators = [
                ast.unparse(d) for d in node.decorator_list
            ] if node.decorator_list else []

            # Capsule type differentiation
            if node.name.startswith("test_"):
                ftype = "test"
            elif is_async:
                ftype = "async_function"
            elif any("pytest.fixture" in d or "fixture" == d.split("(")[0].strip("@") for d in decorators):
                ftype = "test"
            else:
                ftype = "function"

            props = {
                "parametros": ", ".join(params),
                "tipo_retorno": returns if node.returns else "",
                "lineas": lines,
                "module": module_name,
                **_resolution_props(node),
            }
            if decorators:
                props["decorators"] = ", ".join(decorators)

            capsules.append(Capsule(
                id=_make_id(file_path, node.lineno, sig),
                type=ftype, name=node.name, file_path=file_path,
                start_line=node.lineno, end_line=node.end_lineno or node.lineno,
                language="python", signature=shown_sig,
                content=_segment(src_lines, node) or ast.unparse(node),
                docstring=doc, calls=calls,
                properties=props,
            ))

        elif isinstance(node, ast.ClassDef):
            bases = [ast.unparse(b) for b in node.bases]
            methods = [n.name for n in _scope_nodes(node)
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            doc = ast.get_docstring(node)
            lines = (node.end_lineno or node.lineno) - node.lineno + 1
            sig = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"

            calls = _node_calls(node)

            decorators = [
                ast.unparse(d) for d in node.decorator_list
            ] if node.decorator_list else []

            is_dataclass = any(
                d.split("(")[0].strip("@") == "dataclass"
                for d in decorators
            )
            is_exception = any(
                b.split("(")[0].split("[")[0].split(".")[-1] in ("Exception", "BaseException", "ValueError", "TypeError", "KeyError", "RuntimeError", "OSError", "IOError", "HTTPException")
                for b in bases
            )

            if is_dataclass:
                ctype = "dataclass"
            elif is_exception:
                ctype = "exception"
            else:
                ctype = "class"

            props = {
                "metodos": ", ".join(methods),
                "hereda_de": ", ".join(bases),
                "bases": _base_forms(node.bases),
                "lineas": lines,
                "module": module_name,
                **_resolution_props(node),
                "own_forms": _own_forms(node),
            }
            if decorators:
                props["decorators"] = ", ".join(decorators)

            capsules.append(Capsule(
                id=_make_id(file_path, node.lineno, sig),
                type=ctype, name=node.name, file_path=file_path,
                start_line=node.lineno, end_line=node.end_lineno or node.lineno,
                language="python", signature=sig,
                content=_segment(src_lines, node) or ast.unparse(node),
                docstring=doc, calls=calls,
                properties=props,
            ))

            # Atributos de clase como cápsulas buscables: los campos de configuración
            # (pydantic Settings, dataclasses, constantes de clase) son lo que la gente
            # pregunta ("¿dónde se define min_match_score?") y no eran símbolos — `where`
            # no los encontraba. Sin `calls`: no añaden aristas al grafo auditado.
            for a in node.body:
                if not isinstance(a, (ast.Assign, ast.AnnAssign)):
                    continue
                for t in (a.targets if isinstance(a, ast.Assign) else [a.target]):
                    if not isinstance(t, ast.Name):
                        continue
                    raw = _segment(src_lines, a) or ast.unparse(a)
                    capsules.append(Capsule(
                        id=_make_id(file_path, a.lineno, f"attribute {node.name}.{t.id}"),
                        type="attribute", name=t.id, file_path=file_path,
                        start_line=a.lineno, end_line=a.end_lineno or a.lineno,
                        language="python", signature=raw if len(raw) <= 120 else f"{t.id} = ...",
                        content=raw,
                        properties={"class": node.name, "qualified": f"{node.name}.{t.id}",
                                    "module": module_name},
                    ))

            # Emitir cada método como cápsula buscable (antes solo vivían en props["metodos"]).
            stubs = _typing_only(node)
            for m in _scope_nodes(node):
                if not isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                m_args = [a.arg for a in m.args.args]
                m_ret = ast.unparse(m.returns) if m.returns else "None"
                m_prefix = "async def" if isinstance(m, ast.AsyncFunctionDef) else "def"
                m_sig = f"{m_prefix} {node.name}.{m.name}({', '.join(m_args)}) -> {m_ret}"
                m_shown = (f"{m_prefix} {node.name}.{m.name}({ast.unparse(m.args)})"   # ver shown_sig
                           + (f" -> {ast.unparse(m.returns)}" if m.returns else ""))
                m_calls = _node_calls(m)
                m_decos = [ast.unparse(d) for d in m.decorator_list] if m.decorator_list else []
                m_props = {"class": node.name, "qualified": f"{node.name}.{m.name}",
                           "module": module_name, "self_arg": _self_arg(m),
                           **_resolution_props(m)}
                if m_decos:
                    m_props["decorators"] = ", ".join(m_decos)
                if id(m) in stubs:
                    m_props["typing_only"] = True
                capsules.append(Capsule(
                    id=_make_id(file_path, m.lineno, m_sig),
                    type="method", name=m.name, file_path=file_path,
                    start_line=m.lineno, end_line=m.end_lineno or m.lineno,
                    language="python", signature=m_shown,
                    content=_segment(src_lines, m) or ast.unparse(m),
                    docstring=ast.get_docstring(m), calls=m_calls,
                    properties=m_props,
                ))

        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    ctype = "constant" if t.id.isupper() else "variable"
                    raw = _segment(src_lines, node) or ast.unparse(node)
                    sig = raw if len(raw) <= 120 else f"{t.id} = ..."
                    capsules.append(Capsule(
                        id=_make_id(file_path, node.lineno, f"{ctype} {t.id}"),
                        type=ctype, name=t.id, file_path=file_path,
                        start_line=node.lineno, end_line=node.end_lineno or node.lineno,
                        language="python", signature=sig,
                        content=raw,
                        properties={"module": module_name},
                    ))

        elif isinstance(node, ast.If):
            # __name__ == "__main__" entrypoint
            test_str = ast.unparse(node.test) if node.test else ""
            if "__name__" in test_str and "__main__" in test_str:
                entry_content = _segment(src_lines, node) or ast.unparse(node)
                capsules.append(Capsule(
                    id=_make_id(file_path, node.lineno, "entrypoint"),
                    type="entrypoint", name=f"{module_name}.__main__", file_path=file_path,
                    start_line=node.lineno, end_line=node.end_lineno or node.lineno,
                    language="python", signature="if __name__ == '__main__'",
                    content=entry_content[:2000],
                    properties={
                        "lineas": (node.end_lineno or node.lineno) - node.lineno + 1,
                        "module": module_name,
                    },
                ))

    _store_refs(tree, capsules)

    header = _with_module_stmts(_extract_file_header(content, file_path), tree, content, file_path)
    if header is not None:
        capsules.append(header)

    return detect_frameworks(capsules)





def _detect_python(c: Capsule, content: str, content_lower: str, decorators: str, hereda: str, decos: str) -> bool:
    """Detecta frameworks Python."""
    if c.type in ("function", "async_function"):
        if "@shared_task" in content or "@app.task" in content or "shared_task" in decos or "app.task" in decos:
            c.type = "task"
            c.properties["framework"] = "celery"

    if "@routes.get" in content or "@routes.post" in content or "routes.get" in decos or "routes.post" in decos:
        c.type = "endpoint"
        c.properties["framework"] = "aiohttp"
    elif "web.Application(" in content:
        c.properties["framework"] = "aiohttp"
    elif any(d in decos for d in ("router.get(", "router.post(", "router.put(", "router.delete(", "router.patch(", ".get(", ".post(")):
        if c.type in ("function", "async_function"):
            c.type = "endpoint"
            c.properties["framework"] = "fastapi"
    elif any(s in decos for s in (".route(", "app.route", "bp.route")):
        c.type = "endpoint"
        c.properties["framework"] = "flask"
    elif c.type == "class":
        if "BaseModel" in hereda:
            c.type = "model"
            c.properties["framework"] = "pydantic"
        elif "Model)" in hereda or "models.Model" in hereda:
            c.type = "model"
            c.properties["framework"] = "django"
        elif "db.Model" in hereda:
            c.type = "model"
            c.properties["framework"] = "sqlalchemy"
        elif "SQLModel" in hereda or ("table=True" in content and "SQLModel" in content):
            c.type = "model"
            c.properties["framework"] = "sqlmodel"

    if c.type == "class" and ("@strawberry.type" in content or "strawberry.type" in decos or "strawberry.Schema" in content):
        c.type = "schema"
        c.properties["framework"] = "strawberry"
    return False


def _detect_jsts(c: Capsule, content: str, content_lower: str, decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks JS/TS: React, Next.js, NestJS, Express."""
    if c.type == "function" and c.name and c.name[0].isupper():
        has_jsx = any(s in content for s in ("return (", "return <", "React.FC", "useState(", "props.", "export default"))
        if has_jsx:
            c.type = "component"
            c.properties["framework"] = "react"
    elif "use client" in content_lower:
        c.type = "component"
        c.properties["framework"] = "nextjs"
    elif "export async function" in content and any(kw in content_lower for kw in ("request", "response", "params")):
        c.type = "endpoint"
        c.properties["framework"] = "nextjs"

    if any(s in content for s in ("@Controller", "@Module(", "@Injectable(", "@Get(")):
        c.type = "endpoint" if "@Get" in content or "@Post" in content else "controller"
        c.properties["framework"] = "nestjs"

    if any(s in content_lower for s in ("app.get(", "app.post(", "router.get(", "express.router")):
        c.type = "endpoint"
        c.properties["framework"] = "express"
    return False


def _detect_java_kotlin(c: Capsule, content: str, content_lower: str, decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks Java/Kotlin: Spring, Hibernate, Jakarta, Quarkus."""
    # Spring
    if any(s in content for s in ("@RestController", "@Controller")):
        c.type = "endpoint" if any(s in content for s in ("@GetMapping", "@PostMapping") or c.type == "function") else "controller"
        c.properties["framework"] = "spring"
    elif "@Service" in content or "@Repository" in content:
        c.properties["framework"] = "spring"
    elif "@SpringBootApplication" in content:
        c.type = "entrypoint"
        c.properties["framework"] = "spring"

    # Hibernate
    if "@Entity" in content or "@Table(" in content:
        c.type = "model"
        c.properties["framework"] = "hibernate"

    # Jakarta EE
    if any(s in content for s in ("@Path(\"/", "@Path(\"", "jakarta.ws.rs", "jakarta.ws.rs.GET")):
        if "@GET" in content or "@POST" in content:
            c.type = "endpoint"
        else:
            c.type = "controller"
        c.properties["framework"] = "jakarta"

    # Quarkus
    if "@QuarkusMain" in content or ("@Path" in content and "quarkus" in content_lower):
        c.type = "controller" if "class" in c.type else "endpoint"
        c.properties["framework"] = "quarkus"
    return False


def _detect_go(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks Go: Gin, Echo, Fiber."""
    if "gin.Context" in content or "gin.H{" in content:
        c.properties["framework"] = "gin"
        if c.type == "function" and "gin.Context" in content:
            c.type = "endpoint"

    if "echo.Context" in content or "echo.New(" in content:
        c.properties["framework"] = "echo"
        if c.type == "function" and "echo.Context" in content:
            c.type = "endpoint"

    if "fiber.Ctx" in content or "fiber.New(" in content:
        c.properties["framework"] = "fiber"
        if c.type == "function" and "fiber.Ctx" in content:
            c.type = "endpoint"
    return False


def _detect_rust(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks Rust: Actix Web, Axum."""
    if any(kw in content for kw in ("#[get", "#[post", "#[put", "#[delete")) or "HttpRequest" in content:
        c.type = "endpoint"
        c.properties["framework"] = "actix"
    elif "HttpResponse" in content or "App::new()" in content:
        c.properties["framework"] = "actix"

    if "Router::new()" in content or "axum::" in content:
        c.properties["framework"] = "axum"
        if c.type == "function" and ".route(" in content.lower():
            c.type = "endpoint"
    return False


def _detect_ruby(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks Ruby: Rails, Sinatra."""
    import re
    if "ApplicationController" in content or "ApplicationController" in hereda:
        c.type = "controller"
        c.properties["framework"] = "rails"
    elif "ApplicationRecord" in content or "ApplicationRecord" in hereda:
        c.type = "model"
        c.properties["framework"] = "rails"
    elif "ActiveRecord::Migration" in content:
        c.type = "function"
        c.properties["framework"] = "rails"

    if any(re.search(p, content) for p in [r"(?:get|post|put|delete|patch)\s+['\"]/", r"Sinatra::Base"]):
        c.type = "endpoint"
        c.properties["framework"] = "sinatra"
    return False


def _detect_php(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks PHP: Laravel, Symfony."""
    if any(s in content for s in ("Route::", "Illuminate\\", "Eloquent")):
        c.properties["framework"] = "laravel"
    if "Route::get" in content or "Route::post" in content:
        c.type = "endpoint"
        c.properties["framework"] = "laravel"

    if any(s in content for s in ("#[Route('/", "AbstractController", "Symfony\\")):
        c.properties["framework"] = "symfony"
        if "#[Route" in content and c.type == "function":
            c.type = "endpoint"
    return False


def _detect_csharp(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks C#: .NET, Entity Framework."""
    if "[ApiController]" in content or "ControllerBase" in hereda:
        c.type = "controller"
        c.properties["framework"] = "dotnet"
    if "[Route(" in content or "[HttpGet" in content:
        c.type = "endpoint"

    if "DbContext" in content or "DbSet<" in content or "OnModelCreating" in content:
        c.type = "model"
        c.properties["framework"] = "entity_framework"
    return False


def _detect_elixir(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta frameworks Elixir: Phoenix."""
    if "Phoenix.Controller" in content or "Phoenix.LiveView" in content:
        c.properties["framework"] = "phoenix"
        if "conn |> " in content or "redirect(conn" in content.lower():
            c.type = "controller"
    return False


def _detect_vue(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta Vue.js framework."""
    has_vue = any(s in content for s in ("defineComponent", "ref(", "reactive(", "computed(", "<template>", "createApp(", "useRouter("))
    if has_vue and c.type in ("function", "class"):
        c.type = "component"
        c.properties["framework"] = "vue"
    if "<script setup" in content or "<style scoped>" in content:
        c.type = "component"
        c.properties["framework"] = "vue"
    return False


def _detect_angular(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta Angular framework."""
    if any(s in content for s in ("@Component(", "@Injectable(", "@Pipe(", "@NgModule(", "@Directive(")):
        if "@Injectable" in content:
            c.type = "controller"
        elif "@Pipe" in content:
            c.properties["framework"] = "angular"
        else:
            c.type = "component"
        c.properties["framework"] = "angular"
    return False


def _detect_svelte(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta Svelte framework."""
    if any(s in content for s in ("$:", "onMount(", "onDestroy(", "createEventDispatcher", "<script>")):
        c.type = "component"
        c.properties["framework"] = "svelte"
    return False


def _detect_nuxt(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta Nuxt framework."""
    if any(s in content for s in ("useFetch(", "useAsyncData(", "definePageMeta", "useRuntimeConfig(")):
        c.type = "component"
        c.properties["framework"] = "nuxt"
    return False


def _detect_remix(c: Capsule, content: str, content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> bool:
    """Detecta Remix framework."""
    if "export async function loader" in content or "export async function action" in content:
        c.type = "endpoint"
        c.properties["framework"] = "remix"
    return False


def _detect_graphql(c: Capsule, content: str, lang: str) -> None:
    """Detecta GraphQL."""
    if any(s in content for s in ("type Query", "type Mutation", "graphql")) or lang == "graphql":
        c.type = "schema" if "type " in content else c.type
        c.properties["framework"] = "graphql"


def _detect_grpc(c: Capsule, content: str, filepath: str) -> None:
    """Detecta gRPC."""
    if ".proto" in filepath or "service " in content and "rpc " in content:
        if "service " in content:
            c.type = "schema"
        c.properties["framework"] = "grpc"


def _detect_middleware(c: Capsule, content: str = "", content_lower: str = "", decorators: str = "", hereda: str = "", decos: str = "") -> None:
    content_lower = content_lower or (c.content or "").lower()
    lang = c.language
    is_mw_py = lang == "python" and "middleware" in (c.name or "").lower()
    is_mw_js = lang in ("javascript", "typescript") and any(s in content_lower for s in ("next()", "res.status", "req.", "req.body"))
    if is_mw_py or is_mw_js:
        if c.type in ("function", "class"):
            c.type = "middleware"
            c.properties.setdefault("framework", "express" if lang == "javascript" else "fastapi")


_DETECT_ROUTINES: dict[str, list[Callable]] = {
    "python": [_detect_python],
    "javascript": [_detect_remix, _detect_nuxt, _detect_svelte, _detect_angular, _detect_vue, _detect_jsts],
    "typescript": [_detect_remix, _detect_nuxt, _detect_svelte, _detect_angular, _detect_vue, _detect_jsts],
    "java": [_detect_java_kotlin],
    "kotlin": [_detect_java_kotlin],
    "php": [_detect_php],
    "csharp": [_detect_csharp],
    "ruby": [_detect_ruby],
    "go": [_detect_go],
    "rust": [_detect_rust],
    "elixir": [_detect_elixir],
}


def _prepare_context(c: Capsule):
    content = c.content or ""
    return dict(
        content=content,
        content_lower=content.lower(),
        decorators=c.properties.get("decorators", ""),
        hereda=c.properties.get("hereda_de", ""),
        decos=c.properties.get("decorators", "").lower(),
    )


def _run_detect_pipeline(c: Capsule) -> None:
    ctx = _prepare_context(c)
    for step in _DETECT_ROUTINES.get(c.language, ()):
        step(c, **ctx)
    _detect_middleware(c, **ctx)
    _detect_graphql(c, ctx["content"], c.language)
    _detect_grpc(c, ctx["content"], (c.file_path or "").lower())


_LANG_DISPATCH: dict[str, Callable[[Capsule], None]] = {
    lang: _run_detect_pipeline for lang in _DETECT_ROUTINES
}


def detect_frameworks(capsules: list[Capsule]) -> list[Capsule]:
    for c in capsules:
        step = _LANG_DISPATCH.get(c.language)
        if step is not None:
            step(c)
    return capsules


def _with_module_stmts(header: Optional[Capsule], tree, content: str, file_path: str) -> Optional[Capsule]:
    """Sentencias sueltas de módulo tras la cabecera (`atexit.register(f)`, `app.add_url_rule(…)`,
    `HANDLERS.append(f)`): van al contenido de la cabecera, así refgraph la hace dependiente
    de lo que nombran. Sin esto `f` no tenía dependientes; atribuirlas a todas las funciones
    del archivo era casi todo el repo (28/10). Sin cabecera, se crea con esas sentencias."""
    end = header.end_line if header is not None else 0
    stmts = [n for n in tree.body if isinstance(n, ast.Expr) and n.lineno > end
             and not (isinstance(n.value, ast.Constant) and isinstance(n.value.value, str))]
    if not stmts:
        return header
    extra = "\n".join(ast.get_source_segment(content, n) or "" for n in stmts)
    if header is None:
        module_name = Path(file_path).stem
        header = Capsule(id=_make_id(file_path, 1, f"file_header:{module_name}"), type="file_header",
                         name=f"{module_name}.__header__", file_path=file_path,
                         start_line=stmts[0].lineno, end_line=stmts[-1].end_lineno or stmts[-1].lineno,
                         language="python", signature=f"[imports] {module_name}", content=extra,
                         properties={"module": module_name, "constants": "", "import_lines": 0})
    else:
        header.content += "\n" + extra
    return header


def _extract_file_header(content: str, file_path: str) -> Optional[Capsule]:
    """Cápsula tipo file_header: bloque de imports + constantes top-level hasta la primera función/clase."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return None

    lines = content.splitlines()
    module_name = Path(file_path).stem
    module_docstring = ast.get_docstring(tree) or None

    header_end = 0
    imports_list: list[str] = []
    constants: list[str] = []

    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            break
        line_end = getattr(node, "end_lineno", node.lineno)
        header_end = max(header_end, line_end)
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports_list.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = ", ".join(a.name for a in node.names)
            imports_list.append(f"{node.module}: {names}")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    constants.append(t.id)

    if header_end == 0:
        return None

    header_content = "\n".join(lines[:header_end])
    return Capsule(
        id=_make_id(file_path, 1, f"file_header:{module_name}"),
        type="file_header",
        name=f"{module_name}.__header__",
        file_path=file_path,
        start_line=1,
        end_line=header_end,
        language="python",
        signature=f"[imports] {module_name}",
        content=header_content,
        docstring=module_docstring,
        imports=imports_list,
        properties={
            "module": module_name,
            "constants": ", ".join(constants),
            "import_lines": header_end,
        },
    )


def extract_from_txt(content: str, file_path: str) -> list[Capsule]:
    """Extrae una cápsula de tipo document de un archivo .txt."""
    name = Path(file_path).stem
    first_line = content.strip().split("\n")[0].strip()
    return [Capsule(
        id=_make_id(file_path, 1, f"doc:{name}"),
        type="document",
        name=name,
        file_path=file_path,
        start_line=1,
        end_line=content.count("\n") + 1,
        language="text",
        signature=f"[doc] {name}",
        content=content.strip(),
        docstring=content.strip()[:300],
        properties={"chars": len(content)},
    )]


EXT_LANG = {
    ".py": "python", ".pyw": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby", ".rake": "ruby", ".gemspec": "ruby", ".ru": "ruby",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hxx": "cpp",
    ".cs": "csharp",
    ".php": "php", ".phtml": "php",
    ".swift": "swift",
    ".kt": "kotlin", ".kts": "kotlin",
    ".scala": "scala",
    ".dart": "dart",
    ".lua": "lua",
    ".r": "r", ".R": "r",
    ".ex": "elixir", ".exs": "elixir",
    ".hs": "haskell",
    ".pl": "perl", ".pm": "perl",
    ".jl": "julia",
    ".m": "objectivec", ".mm": "objectivec",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".sql": "sql",
    ".html": "html", ".htm": "html",
    ".css": "css",
    ".txt": "text", ".md": "text", ".rst": "text", ".cfg": "text", ".ini": "text",
    ".toml": "text", ".yaml": "text", ".yml": "text", ".json": "text",
    ".xml": "text",
    ".ps1": "text", ".bat": "text",
    ".dockerfile": "text", ".makefile": "text", ".cmake": "text",
    ".png": "image", ".jpg": "image", ".jpeg": "image",
    ".gif": "image", ".webp": "image", ".svg": "image",
    ".bmp": "image", ".ico": "image",
}

LANGUAGES = sorted(set(EXT_LANG.values()))


def detect_language(file_path: str) -> str:
    suffix = Path(file_path).suffix.lower()
    name = Path(file_path).name.lower()
    if name in ("gemfile", "rakefile", "guardfile", "podfile", "vagrantfile"):
        return "ruby"
    if name in ("dockerfile", "makefile", "cmakelists.txt"):
        return "text"
    return EXT_LANG.get(suffix, "text")


def read_source(path: str) -> str:
    """Texto de un archivo de código. Con BOM (UTF-8 o UTF-16, típico de editores de
    Windows) se quita o se decodifica: antes un `.py` con BOM daba SyntaxError y uno en
    UTF-16 UnicodeDecodeError, y el archivo desaparecía del grafo sin aviso."""
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    # read_text traducía \r\n y \r a \n (modo texto): lo mismo, o cambiarían las líneas
    return text.replace("\r\n", "\n").replace("\r", "\n")


def extract_from_file(path: str, language: str = "python") -> list[Capsule]:
    """Extrae cápsulas de un archivo. Selecciona parser según lenguaje."""
    if language == "image":
        return extract_image_capsule(path)
    content = read_source(path)
    if language == "python":
        return extract_from_python(content, path)
    if language == "text":
        return extract_from_txt(content, path)
    if language in ("html", "css"):
        try:
            from leo_code.core.parser_generic import extract_html_css
            return detect_frameworks(extract_html_css(content, path, language))
        except ImportError:
            return extract_from_txt(content, path)
    if language in ("typescript", "javascript"):
        # AST real (tree-sitter): grafo de llamadas SOUND+COMPLETE, no la regex genérica.
        try:
            from leo_code.core.parser_ts import extract_from_tree_sitter as _ts
            return detect_frameworks(_ts(content, path, language))
        except Exception:
            pass   # sin bindings tree-sitter → cae al parser genérico de abajo
    try:
        from leo_code.core.parser_generic import extract_generic
        return detect_frameworks(extract_generic(content, path, language))
    except ImportError:
        return []   # parser_generic va en el paquete: si falta, no hay nada que extraer


def extract_image_capsule(path: str) -> list[Capsule]:
    """Cápsula de tipo image con base64 para modelos de visión."""
    import base64
    name = Path(path).stem
    content = Path(path).read_bytes()
    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
                ".bmp": "image/bmp", ".ico": "image/x-icon"}
    suffix = Path(path).suffix.lower()
    mime = mime_map.get(suffix, "image/png")
    b64 = base64.b64encode(content).decode("ascii")
    return [Capsule(
        id=_make_id(path, 1, f"image:{name}"),
        type="image",
        name=name,
        file_path=path,
        start_line=1, end_line=1,
        language="image",
        signature=f"[image] {name} ({len(content)} bytes)",
        content=f"data:{mime};base64,{b64}",
        properties={"mime": mime, "size_bytes": len(content), "width": 0, "height": 0},
    )]


def build_call_graph(capsules: list[Capsule]) -> None:
    """Rellena called_by en todas las cápsulas a partir de calls."""
    name_to_id = {c.name: c.id for c in capsules}
    id_to_capsule = {c.id: c for c in capsules}
    for c in capsules:
        for call_name in c.calls:
            if call_name in name_to_id:
                target = id_to_capsule.get(name_to_id[call_name])
                if target and c.id not in target.called_by:
                    target.called_by.append(c.id)
