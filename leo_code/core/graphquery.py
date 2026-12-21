"""GraphQuery — respuestas estructurales DETERMINISTAS con prueba citable, sin LLM.

El cerebro determinista del código: dado el grafo de cápsulas (AST), responde las
preguntas estructurales —dónde se define, quién llama, qué llama, qué se rompe, y
cómo fluye el control de A a B— al instante, sin alucinar, y devolviendo la PRUEBA
(cada hecho = símbolo + archivo:línea + la arista que lo justifica). Cero tokens LLM.

Funciona sobre un store de cápsulas de UNO o VARIOS repos (cross-repo: el grafo se
resuelve por nombre, así una arista puede cruzar el límite de un repo). Las aristas
cross-lenguaje (HTTP/RPC) las inyecta un resolver aparte; aquí solo se recorren.

Self-check:  python -m leo_code.core.graphquery
"""

from __future__ import annotations

import ast
import builtins
import re
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from itertools import groupby
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from leo_code.core.parser import call_form, has_content


@dataclass(frozen=True)
class Cite:
    """Una cita verificable: el símbolo y dónde está, comprobable abriendo el archivo."""
    name: str
    type: str
    file: str
    line: int
    repo: str = ""
    sig: str = ""  # solo where: la firma, para no necesitar otra llamada
    via: str = ""  # solo impact: por quién llega (desde profundidad 2)
    depth: int = 0
    hop: str = ""  # solo trace: dónde se llama desde el salto anterior y si va por nombre

    def __str__(self) -> str:
        loc = f"{self.file}:{self.line}"
        out = f"{self.name} ({self.type}) @ {loc}" + (f" [{self.repo}]" if self.repo else "")
        if self.via:
            out += f" ← via {self.via} · depth {self.depth}"
        if self.hop:
            out += f" ← {self.hop}"
        return out + (f"\n      {self.sig}" if self.sig else "")


@dataclass
class Proof:
    """Respuesta estructural + las citas que la prueban. `kind` describe la relación."""
    kind: str
    query: str
    cites: list[Cite] = field(default_factory=list)
    edges: list[tuple[str, str]] = field(default_factory=list)  # (origen, destino) por arista usada
    note: str = ""  # una línea al pie (where: "imported in N files")
    shown: int = 0  # citas detalladas (0 = todas); el resto se resume por archivo

    def _rest(self) -> list[str]:
        """Las citas que no se detallan, contadas por archivo: impact de un nombre común
        eran ~200 líneas (3,8k tokens de mediana) y where `__init__` en django 31k."""
        rest = self.cites[self.shown:] if self.shown else []
        if not rest:
            return []
        # Por (repo, archivo): con boundary entre repos la misma ruta relativa no se suma
        files = Counter((c.repo, c.file) for c in rest)
        top = ", ".join(f"{f}{f' [{r}]' if r else ''} ({n})" for (r, f), n in files.most_common(8))
        return [f"  … +{len(rest)} more in {len(files)} file(s): {top}"
                + (", …" if len(files) > 8 else "")
                + ". Narrow with symbol=\"Class.method\" or path/file.py:name"]

    @property
    def found(self) -> bool:
        return bool(self.cites)

    def render(self) -> str:
        if not self.cites:
            miss = f"[{self.kind}] no results for '{self.query}'."
            return f"{miss}\n  {self.note}" if self.note else miss
        head = f"[{self.kind}] {self.query} — {len(self.cites)} result(s), with proof:"
        lines = [head] + [f"  · {c}" for c in (self.cites[:self.shown] if self.shown else self.cites)]
        lines += self._rest()
        if self.edges:
            lines.append("  edges: " + " → ".join(
                dict.fromkeys([self.edges[0][0]] + [e[1] for e in self.edges])))
        if self.note:
            lines.append(f"  {self.note}")
        return "\n".join(lines)


# Citas detalladas por respuesta: el resto va resumido por archivo (el total sigue exacto).
IMPACT_SHOWN = 25
WHERE_SHOWN = 30

_JS_FAMILY = {"javascript", "typescript", "js", "ts", "jsx", "tsx"}


def _defsig(cs) -> set:
    """Lo que mira un salto por nombre de sus destinos (`_call_targets`, `_fams`, el filtro de
    `x.f()` suelto): si no cambia, quien llama por ese nombre va a los mismos ids."""
    return {(c.id, c.type, GraphQuery._is_def(c), _is_import(c), "class" in (c.properties or {}))
            for c in cs}


def _family(c) -> str:
    lang = (getattr(c, "language", "") or "").lower()
    return "js" if lang in _JS_FAMILY else lang


def _same_family(a, b) -> bool:
    fa, fb = _family(a), _family(b)
    return not fa or not fb or fa == fb   # sin lenguaje conocido → no se filtra


def _xlang_targets(c) -> set:
    return {_bare(x.get("to", "")) for x in ((getattr(c, "properties", None) or {}).get("xlang_calls") or [])}


_DEF_LINE = re.compile(r"\s*(export\s+)?(async\s+)?(def|function|class)\s")


def rough_lines(c, bare: str) -> list[int]:
    """Líneas con `bare(` o `<bare` (JSX) por regex: superconjunto de las llamadas reales
    (y lo único que hay fuera de Python)."""
    name = re.escape(bare)
    # JSX: `<` sin identificador delante; con él es un genérico (`Promise<Service>`)
    call = re.compile(rf"\b{name}\s*(?:<[^()\n]*>)?\s*\(|(?<![\w$.\])])<(?:[\w$]+\.)*{name}\b")
    return [c.start_line + i for i, t in enumerate((c.content or "").splitlines())
            if call.search(t) and not _DEF_LINE.match(t)]


def _qual(c) -> str:
    """`Clase.método` para métodos (el nombre a secas para el resto)."""
    return (c.properties or {}).get("qualified") or c.name


def _pos(c) -> tuple:
    return (c.file_path or "", c.start_line or 0, c.name, c.id)


# Símbolo de una ruta de servidor (parser_ts._route_stmt): `GET /api/v2.1/items/:id`. Su
# `.` y su `:` no son de clase ni de archivo.
_ROUTE_NAME = re.compile(r"[A-Z]+ /")


def _bare(name: str) -> str:
    """Nombre base sin calificador de clase/módulo ni archivo: 'a.py:A.method' → 'method'."""
    if _ROUTE_NAME.match(name):
        return name
    if ":" in name:
        name = _split_file(name)[1]
    return name.split(".")[-1]


def _split_file(name: str) -> tuple[str, str]:
    """`ruta/a.py:nombre` → ("ruta/a.py", "nombre"); sin archivo → ("", name). Acota
    funciones de módulo homónimas, que `Clase.método` no distingue."""
    if _ROUTE_NAME.match(name):
        return "", name
    path, sep, sym = name.rpartition(":")
    return (_norm(path), sym) if sep and "." in path and sym else ("", name)


def _in_file(c, path: str) -> bool:
    """¿Está `c` en `path`? Por segmentos completos: `b.py` no casa con `sub/ab.py`.
    `ruta.*` (import TS/JS, ver parser_ts._imports) es esa ruta con cualquier extensión o
    su `index`: `./dup2` → dup2.ts, dup2.tsx, dup2/index.ts..."""
    f = _norm(c.file_path)
    if path.endswith(".*"):
        stem, (head, _, last) = path[:-2], f.rpartition("/")
        if "." in last:
            f = f"{head}/{last.rsplit('.', 1)[0]}" if head else last.rsplit(".", 1)[0]
        return any(g == s_ or g.endswith("/" + s_) for g in (f,)
                   for s_ in (stem, stem + "/index"))
    return f == path or f.endswith("/" + path)


def _norm(path: str) -> str:
    return (path or "").replace("\\", "/")


_BUILTINS = frozenset(dir(builtins))
_CLASS_TYPES = ("class", "dataclass", "exception")
_CTORS = ("__new__", "__init__", "__post_init__")
# Clases builtin cuyo constructor da una instancia exacta. Sin `type` (devuelve una clase
# cualquiera, quizá del repo) ni `super`. ponytail: un `from x import *` que redefina
# `dict` engaña a la regla; nombres de un import con * no están en la tabla de imports.
_BUILTIN_TYPES = frozenset(n for n in _BUILTINS if isinstance(getattr(builtins, n), type)) - {"type", "super"}
_NONE: dict = {}   # default de .get() compartido: `.get(k, {})` crearía un dict por llamada (GC, chequeo (e))
# No son defs llamables. Por exclusión y no por lista: el clasificador reetiqueta defs
# (middleware, model, endpoint…) y una lista cerrada las dejaba sin resolver.
_NOT_DEFS = frozenset({"module", "attribute", "variable", "constant", "file_header",
                       "entrypoint", "document", "image"})


class _PyScope:
    """Resolución de llamadas Python por ámbito del archivo + tabla de imports.

    Es la regla IMPORT de PyCG (Salis et al., ICSE 2021) sin el resto del análisis:
    `go()` con `from util import run as go` va a util.run; `u.run()` con `import util as u`
    también; `foo()` definida en el mismo archivo va a esa def.

    Más la jerarquía de clases (CHA, Dean et al. 1995) sobre la MRO de Python (C3):
    `self.foo()` va al primer `foo` de la MRO de la clase y de cada subclase (una subclase
    puede sobrescribirlo); `super().foo()` igual pero buscando después de la clase que lo
    encierra, lo que puede llegar a una clase hermana; `Clase.foo()`, a la MRO de esa clase.

    Lo que no se puede decidir así (`obj.foo()`, atributos, nombres sin enlace) devuelve
    None → el grafo sigue uniéndolo por nombre: resolver nunca quita una arista posible.
    """

    def __init__(self, caps):
        # archivo llamante → archivos que consultó al resolver (módulos, re-exports, MRO,
        # subclases). Cota superior: GraphQuery.update re-resuelve solo los que consultaron
        # un archivo editado. Lo global (módulos, jerarquía) lo comprueba derive.
        self.deps: dict[str, set] = {}
        self._cur: set | None = None        # deps del archivo que se está resolviendo
        self._mfiles: dict[str, frozenset] = {}
        self._dfiles: dict[str, frozenset] = {}
        self.files: set[str] = set()
        self.top = defaultdict(lambda: defaultdict(list))   # archivo → nombre → defs top-level
        self.binds = defaultdict(dict)                      # archivo → nombre local → enlace
        # Una clase se nombra con el str "archivo\0Clase" y un método con "archivo\0Clase\0nombre",
        # en un solo dict, como def suelta (o tupla si hay varias): claves tupla, un dict por
        # clase y una lista por método eran ~70k contenedores vivos más, y el GC recorriéndolos
        # se comía el presupuesto del chequeo (e).
        self.methods: dict[str, object] = {}                # "clase\0nombre" → def o tupla de defs
        # `if TYPE_CHECKING: def m`: no existe en ejecución (la MRO sigue), pero el type checker
        # y jedi lo dan como destino → se une al primer método real
        self.stubs: dict[str, object] = {}
        self.classes: dict[str, list] = {}                  # clase → formas de sus bases
        pkgs = set()
        self._ingest(caps, pkgs)
        # módulo con puntos → archivos. Sin raíces de sys.path: vale cualquier sufijo de la
        # ruta que empiece fuera de un paquete (su carpeta no tiene __init__.py).
        # ponytail: un __init__.py vacío no deja cápsulas → esa carpeta parece raíz y puede
        # sobrar algún candidato; se uniría a todos, como por nombre.
        # valor str (un archivo, lo normal) o tupla (varios): ~34k claves en django y una
        # lista por clave eran asignaciones que el GC cuenta dentro del chequeo (e)
        self.mods: dict[str, str | tuple] = {}
        for f in self.files:
            parts = f[:-3].split("/") if f.endswith(".py") else []
            if parts and parts[-1] == "__init__":
                parts = parts[:-1]
            for k in range(1, len(parts) + 1):
                if "/".join(parts[:-k]) not in pkgs:
                    key = ".".join(parts[-k:])
                    prev = self.mods.get(key)
                    if prev is None:
                        self.mods[key] = f
                    else:
                        self.mods[key] = ((prev,) if isinstance(prev, str) else prev) + (f,)
        self.tops = {m.split(".")[0] for m in self.mods}
        for d in (self.top, self.binds, *self.top.values()):
            d.default_factory = None            # ya construidos: leer una clave que falta no la crea
        self._memo: dict[str, dict[str, list | None]] = {}   # archivo → llamada → destinos
        # jerarquía: bases resueltas con los imports (las de fuera del repo no entran)
        self._loose: list[tuple] = []      # (nombre de la base desconocida, clase que hereda)
        self._ext: set[str] = set()        # clases con una base de fuera del repo (no builtin)
        # archivo de clases → archivos que consultó al resolver sus bases (derive recalcula
        # solo las clases cuyos archivos consultaron uno editado)
        self.bdeps: dict[str, set] = {}
        self.bases = {}
        for k, forms in self.classes.items():
            f = k.split("\0", 1)[0]
            cur = self.bdeps.get(f)
            if cur is None:
                cur = self.bdeps[f] = {f}
            self._cur = cur
            self.bases[k] = self._class_keys(k, forms)
        self._cur = None
        subs = defaultdict(list)
        for k, bs in self.bases.items():
            for b in bs:
                subs[b].append(k)
        if self._loose:
            named = defaultdict(list)
            for k in self.classes:
                named[k.rsplit("\0", 1)[1]].append(k)
            # una subclase de base desconocida cuenta como subclase de cada clase del repo con
            # ese nombre: sobra algún override posible, pero no falta ninguno
            for name, k in self._loose:
                for b in named.get(name, ()):
                    if b != k:
                        subs[b].append(k)
        self.subs = {k: tuple(v) for k, v in subs.items()}     # tuplas de str: el GC las suelta
        # builtins con subclase en el repo: `x: str` podría ser una de ellas
        self._sub_builtins = {n for fs in self.classes.values() for n, r in fs if not r and n in _BUILTIN_TYPES}
        self._mros: dict[str, tuple] = {}
        self._descs: dict[str, tuple] = {}
        self._imp: dict[str, set] = {}

    def _ingest(self, caps, pkgs: set) -> None:
        """Tablas por archivo (top, binds, methods, classes) de las cápsulas Python de `caps`."""
        for c in caps:
            if (getattr(c, "language", "") or "") != "python":
                continue
            f = _norm(c.file_path)
            self.files.add(f)
            if f.endswith("/__init__.py"):
                pkgs.add(f.rsplit("/", 1)[0])
            props = c.properties or {}
            if "bind" in props:
                self.binds[f][props["bind"][0]] = props["bind"]
            elif c.type not in _NOT_DEFS and has_content(c):
                if "class" in props:
                    table = self.stubs if props.get("typing_only") else self.methods
                    mk = f"{f}\0{props['class']}\0{c.name}"
                    prev = table.get(mk)
                    table[mk] = c if prev is None else (
                        prev if isinstance(prev, tuple) else (prev,)) + (c,)
                else:
                    self.top[f][c.name].append(c)
                    if "bases" in props:
                        self.classes[f"{f}\0{c.name}"] = props["bases"]

    @classmethod
    def derive(cls, prev: "_PyScope", changed: set, caps) -> "_PyScope | None":
        """Ámbito de la generación siguiente sin recorrer el repo: las tablas de `prev` salvo
        las de los archivos `changed` (rutas normalizadas), rehechas con sus cápsulas nuevas
        `caps`. Módulos y jerarquía se reutilizan si no cambian; las bases se recalculan y se
        comparan (su resolución consulta otros archivos). None si cambian los archivos, las
        clases o la jerarquía: el llamante reconstruye entero."""
        caps = list(caps)
        present = {_norm(c.file_path) for c in caps if (getattr(c, "language", "") or "") == "python"}
        if any((f in present) != (f in prev.files) for f in changed):
            return None                          # archivo Python nuevo o sin cápsulas: otros módulos
        new = cls.__new__(cls)
        new.deps, new._cur = {}, None
        new.files, new.mods, new.tops = prev.files, prev.mods, prev.tops
        new.top = defaultdict(lambda: defaultdict(list),
                              {f: d for f, d in prev.top.items() if f not in changed})
        new.binds = defaultdict(dict, {f: d for f, d in prev.binds.items() if f not in changed})
        pre = tuple(f + "\0" for f in changed)
        new.methods = {k: v for k, v in prev.methods.items() if not k.startswith(pre)}
        new.stubs = {k: v for k, v in prev.stubs.items() if not k.startswith(pre)}
        new.classes = {k: v for k, v in prev.classes.items() if not k.startswith(pre)}
        new._ingest(caps, set())
        if new.classes != prev.classes:
            return None
        new.classes = prev.classes               # mismo contenido y el orden de siempre
        for f in changed:
            if f in new.top:
                new.top[f].default_factory = None
        new.top.default_factory = new.binds.default_factory = None
        # bases de las clases cuyos archivos consultaron uno editado: si salen iguales, la
        # jerarquía entera es la misma
        hit = set(changed)
        hit.update(f for f, ds in prev.bdeps.items() if not ds.isdisjoint(changed))
        todo = [k for k in prev.classes if k.split("\0", 1)[0] in hit]
        new._loose, new._ext, fresh = [], set(), {}
        for k in todo:
            f = k.split("\0", 1)[0]
            new._cur = fresh.get(f) or fresh.setdefault(f, {f})
            same = new._class_keys(k, prev.classes[k]) == prev.bases[k]
            new._cur = None
            if not same:
                return None
        todo_set = set(todo)
        if new._ext != prev._ext & todo_set or new._loose != [x for x in prev._loose if x[1] in todo_set]:
            return None
        new.bases, new._ext, new._loose = prev.bases, prev._ext, prev._loose
        new.bdeps = {**prev.bdeps, **fresh}
        new.subs, new._sub_builtins = prev.subs, prev._sub_builtins
        # misma jerarquía → mismas MRO y subclases: las cachés valen tal cual
        new._mros, new._descs, new._mfiles, new._dfiles = prev._mros, prev._descs, prev._mfiles, prev._dfiles
        new._memo, new._imp = {}, {}
        return new

    def _mod_files(self, mod: str, level: int, here: str) -> list | None:
        """Archivos del módulo: lista, [] = fuera del repo, None = no se sabe."""
        if level:
            base = here.rsplit("/", level)[0]
            path = base + ("/" + mod.replace(".", "/") if mod else "")
            out = [f for f in (path + ".py", path + "/__init__.py") if f in self.files] or None
            if out and self._cur is not None:
                self._cur.update(out)
            return out
        hit = self.mods.get(mod)
        if hit:
            out = [hit] if isinstance(hit, str) else hit
            if self._cur is not None:
                self._cur.update(out)
            return out
        top = mod.split(".")[0]
        return [] if top in sys.stdlib_module_names or top not in self.tops else None

    def _in_module(self, files: list, attr: str, depth: int) -> list | None:
        """Defs `attr` de esos archivos, siguiendo re-exports (`from .b import run` en un __init__)."""
        out, external = [], False
        if self._cur is not None:
            self._cur.update(files)
        for f in files:
            if attr in self.top.get(f, _NONE):
                out += self.top[f][attr]
            elif depth < 4 and attr in self.binds.get(f, _NONE):
                r = self._bind_targets(self.binds[f][attr], f, depth + 1)
                out += r or []
                external |= r == []
        return out or ([] if external else None)

    def _bind_targets(self, b: list, here: str, depth: int = 0) -> list | None:
        """Defs a las que apunta llamar un nombre importado."""
        _, mod, attr, level = b
        if not attr:
            return None                     # `import x` y luego `x()`: no es una def
        files = self._mod_files(mod, level, here)
        return files if not files else self._in_module(files, attr, depth)

    def _bind_module(self, b: list, here: str) -> list | None:
        """Archivos del módulo al que apunta un nombre importado (`import a as X`, `from a import b`)."""
        _, mod, attr, level = b
        return self._mod_files(".".join(x for x in (mod, attr) if x), level, here)

    # ---- jerarquía de clases ----
    def _keys_of(self, defs) -> list:
        """Claves "archivo\0Clase" de las defs que son clases del repo."""
        out = []
        for d in defs or ():
            k = f"{_norm(d.file_path)}\0{d.name}"
            if k in self.classes and k not in out:
                out.append(k)
        return out

    def _class_keys(self, cls: str, forms: list) -> tuple:
        """Clases del repo a las que apuntan las bases `forms` de la clase `cls`. Una base que
        no se sabe qué es (ni del repo ni de fuera) entra como clave que empieza por "\0":
        ocupa su sitio en la MRO y el método podría estar en ella."""
        here, out = cls.rsplit("\0", 1)[0], []
        for i, (name, recv) in enumerate(forms):
            if recv == ".":
                defs = None
            elif not recv:
                b = self.binds.get(here, _NONE).get(name)
                defs = self.top.get(here, _NONE).get(name) or (
                    self._bind_targets(b, here) if b else [] if name in _BUILTINS else None)
            else:
                b = self.binds.get(here, _NONE).get(recv)
                files = self._bind_module(b, here) if b else None
                defs = self._in_module(files, name, 0) if files else files
            if defs == [] and (recv or name not in _BUILTINS):
                self._ext.add(cls)          # su __init__ de fuera puede llamar a métodos del repo
            keys = self._keys_of(defs)
            if defs is None or (defs and not keys):     # desconocida, o una def que no es clase
                keys = [f"\0{cls}\0{i}"]
                if name:
                    self._loose.append((name, cls))
            out += [k for k in keys if k not in out]
        return tuple(out)

    def _mro(self, k: str) -> tuple:
        """Linealización C3 (Barrett et al., OOPSLA 1996) de la clase `k` sobre sus bases del repo."""
        hit = self._mros.get(k)
        if hit is not None:
            return hit
        self._mros[k] = (k,)                # herencia cíclica (código roto): corta aquí
        bases = self.bases.get(k, ())
        seqs = [list(self._mro(b)) for b in bases] + [list(bases)]
        out = [k]
        while True:
            seqs = [q for q in seqs if q]
            if not seqs:
                break
            for q in seqs:
                head = q[0]
                if not any(head in t[1:] for t in seqs):
                    break
            else:
                # ponytail: C3 falla (Python no crearía la clase, o faltan bases):
                # orden en profundidad de izquierda a derecha sin repetidos
                out = list(dict.fromkeys([k] + [x for b in bases for x in self._mro(b)]))
                break
            out.append(head)
            for t in seqs:
                if t[0] == head:
                    del t[0]
        self._mros[k] = tuple(out)
        return self._mros[k]

    def _seen_mro(self, k: str) -> tuple:
        """`_mro` anotando en las deps del archivo en curso los archivos de esa MRO."""
        mro = self._mro(k)
        if self._cur is not None:
            fs = self._mfiles.get(k)
            if fs is None:
                fs = self._mfiles[k] = frozenset(x.split("\0", 1)[0] for x in mro if x[0] != "\0")
            self._cur |= fs
        return mro

    def _seen_desc(self, k: str) -> None:
        """Deps de despachar sobre `k`: sus subclases y las MRO que `_dispatch` puede recorrer
        (las de una sola base se cubren con la de su padre, que también está aquí)."""
        fs = self._dfiles.get(k)
        if fs is None:
            out = {x.split("\0", 1)[0] for x in self._mro(k) if x[0] != "\0"}
            for sub in self._desc(k):
                out.add(sub.split("\0", 1)[0])
                b = self.bases.get(sub, ())
                if not (len(b) == 1 and b[0][0] != "\0"):
                    out.update(x.split("\0", 1)[0] for x in self._mro(sub) if x[0] != "\0")
            fs = self._dfiles[k] = frozenset(out)
        self._cur |= fs

    def _desc(self, k: str) -> tuple:
        """La clase `k` y todas sus subclases del repo."""
        hit = self._descs.get(k)
        if hit is None:
            seen, todo = {k}, [k]
            while todo:
                for sub in self.subs.get(todo.pop(), ()):
                    if sub not in seen:
                        seen.add(sub)
                        todo.append(sub)
            hit = self._descs[k] = tuple(seen)
        return hit

    def _lookup(self, k: str, name: str, after: str | None = None):
        """Primer `name` en la MRO de `k` (solo después de `after`, para `super()`).
        None si antes de encontrarlo aparece una base desconocida: podría estar en ella."""
        mro = self._seen_mro(k)
        if after is not None:
            if after not in mro:
                return ()
            mro = mro[mro.index(after) + 1:]
        stubs: tuple = ()
        for cls in mro:
            st = self.stubs.get(f"{cls}\0{name}")
            if st:
                stubs += st if isinstance(st, tuple) else (st,)
            ms = self.methods.get(f"{cls}\0{name}")
            if ms:
                return (ms if isinstance(ms, tuple) else (ms,)) + stubs
            if cls[0] == "\0":
                # ponytail: los ancestros de la base desconocida no se ven; si uno es clase del
                # repo, la MRO real la pondría detrás (pierde precisión al cortar, no recall)
                return None
        return stubs

    def _dispatch(self, k: str, name: str, sup: bool):
        """`self.name()` (o `super().name()`) en la clase `k`: la clase y cada subclase.
        Es `_lookup` por cada subclase, en línea: con miles de subclases (los modelos de
        django) la llamada por subclase era la mitad del chequeo (e)."""
        if self._cur is not None:
            self._seen_desc(k)
        methods, mros, bases, owners = self.methods, self._mros, self.bases, set()
        stubs, stub_owners = self.stubs, set()
        for sub in self._desc(k):
            if sub != k and f"{sub}\0{name}" not in methods and f"{sub}\0{name}" not in stubs:
                b = bases[sub]
                if len(b) == 1 and b[0][0] != "\0":
                    # una sola base y no redefine `name`: su MRO es [sub] + la del padre, que
                    # ya cuenta. Sin esto, cada modelo de los tests de django calculaba su MRO.
                    continue
            mro = mros.get(sub) or self._mro(sub)
            if sup:
                if k not in mro:
                    continue        # subclase unida por nombre: su MRO tras `k` no se conoce
                mro = mro[mro.index(k) + 1:]
            for c in mro:
                if stubs and f"{c}\0{name}" in stubs:
                    stub_owners.add(c)
                if f"{c}\0{name}" in methods:
                    owners.add(c)   # el primer `name` de esta MRO
                    break
                if c[0] == "\0":   # base desconocida antes del primer `name`: podría estar ahí
                    if sup or k in mro:
                        return None
                    break           # subclase unida por nombre: lo heredado ya lo cubre `k`
        if not owners and not stub_owners:
            return None
        out = {}
        for c, table in [(c, methods) for c in owners] + [(c, stubs) for c in stub_owners]:
            ms = table[f"{c}\0{name}"]
            for d in ms if isinstance(ms, tuple) else (ms,):
                out[d.id] = d
        # la def suelta si es una (lo normal), tupla si son varias: una lista por entrada de
        # la memo eran ~9k contenedores vivos más para el GC del chequeo (e)
        return next(iter(out.values())) if len(out) == 1 else tuple(out.values())

    def _explicit(self, keys: list, name: str) -> list | None:
        """`Clase.name()`: la clase es explícita, sin subclases."""
        out = {}
        for k in keys:
            ms = self._lookup(k, name)
            if ms is None:
                return None
            out.update((d.id, d) for d in ms)
        return list(out.values()) or None

    def targets(self, caller, name: str, recv: str) -> list | None:
        """Destinos de una llamada de `caller`: defs exactas, [] = va fuera del repo,
        None = no se puede decidir aquí (se une por nombre)."""
        by_name, resolved = [], {}
        self.resolve(caller, [(name, recv)], by_name, resolved)
        return None if by_name else list(resolved.values())

    def resolve(self, caller, forms, by_name: list, resolved: dict, loose: list | None = None) -> None:
        """`targets` de cada forma de llamada de `caller`: el nombre va a `by_name` si no se
        decide, sus defs a `resolved` (id → def) si sí. Con `loose`, los `x.nombre()` con `x`
        desconocido van ahí y no a `by_name`. Ruta normalizada una vez y sin objetos por
        llamada: corre por cada símbolo al reconstruir el grafo (chequeo (e))."""
        here = _norm(caller.file_path)
        if here not in self.files:
            by_name += [n for n, _ in forms]
            return
        cur = self.deps.get(here)
        if cur is None:
            cur = self.deps[here] = {here}
        self._cur = cur
        props = caller.properties or {}
        lb = props.get("local_binds")
        local = _by_name(lb) if lb else {}
        cls, me = props.get("class"), props.get("self_arg")
        lt = props.get("local_types") or _NONE
        pt = props.get("param_types") or _NONE
        top = self.top.get(here, _NONE)
        binds = self.binds.get(here, _NONE)
        sh = props.get("shadow") or _NONE     # variables locales que tapan a la def/import del archivo
        memo = self._memo.get(here)
        if memo is None:
            memo = self._memo[here] = {}
        for name, recv in forms:
            if cls and recv and (recv == me or recv == "super()"):
                key = f"{cls}\0{recv == 'super()'}\0{name}"   # despacho por la jerarquía
                if key not in memo:
                    k = f"{here}\0{cls}"
                    memo[key] = self._dispatch(k, name, recv == "super()") if k in self.classes else None
                t = memo[key]
                if t is None:
                    by_name.append(name)
                elif type(t) is tuple:
                    for d in t:
                        resolved[d.id] = d
                else:
                    resolved[t.id] = t
                continue
            if recv == "" and name not in local and (name in sh or name not in top and name not in binds):
                if name not in _BUILTINS:
                    by_name.append(name)
                continue
            if recv in pt or recv in lt:      # def f(x: C) → C y subclases; x = C() → la MRO de C
                param = recv in pt
                typed = self._param_typed if param else self._typed
                forms = pt[recv] if param else lt[recv]
                if sh and not param and any((m or c) in sh for c, m in forms if m != "{}"):
                    by_name.append(name)      # `x = C()` con `C` variable local: no es la clase del archivo
                    continue
                if local:                     # import dentro de la función: C depende de ella
                    t = typed(forms, name, local, top, binds, here)
                else:
                    key = f"{'^' if param else ''}{forms}\0{name}"
                    if key not in memo:
                        memo[key] = typed(forms, name, local, top, binds, here)
                    t = memo[key]
                if t is None:
                    by_name.append(name)
                else:
                    for d in t:
                        resolved[d.id] = d
                continue
            if recv and recv not in local and (recv in sh or recv not in binds and recv not in top):
                (by_name if loose is None else loose).append(name)   # obj.foo(), a.b.foo(): por nombre
                continue
            if (recv or name) in local:       # import dentro de la función: tapa al del archivo
                b = local[recv or name]
                for x in b if type(b) is tuple else (b,):
                    t = self._bound(x, name, recv, here)
                    if t is None:
                        by_name.append(name)
                    else:
                        for d in t:
                            resolved[d.id] = d
                if (recv or name) in sh:      # además ligado como variable: puede ser otra cosa
                    by_name.append(name)
                continue
            else:
                # mismo archivo + receptor + nombre → mismo destino. Clave str: el GC no la rastrea
                key = f"{recv}.{name}" if recv else name
                if key not in memo:
                    if recv == "" and name in top:
                        memo[key] = top[name]
                    elif recv in top:         # Clase.foo() con la clase en este archivo
                        memo[key] = self._explicit(self._keys_of(top[recv]), name)
                    else:
                        b = binds.get(recv or name)
                        t = self._bound(b, name, recv, here) if b else None
                        if t is None and recv and b:      # Clase.foo() con la clase importada
                            t = self._explicit(self._keys_of(self._bind_targets(b, here)), name)
                        memo[key] = t
                t = memo[key]
            if t is None:
                by_name.append(name)
            else:
                for d in t:
                    resolved[d.id] = d

    def _typed(self, ctors: list, name: str, local, top, binds, here: str) -> list | None:
        """`x.name()` con `x` construida solo por `ctors` (formas `[C, '']` / `[C, m]`): `C.name()`
        para cada C. None si alguna C no es una clase del repo o el método no se encuentra."""
        keys = []
        for c, m in ctors:
            if m == "{}" or self._is_builtin(c, m, local, top, binds):
                continue   # literal o `set()`: builtin exacto, sus métodos están fuera del repo
            ks = self._form_keys(c, m, local, top, binds, here)
            if not ks:
                return None
            # varios imports de C: si una clase no tiene `name` a la vista, la otra no decide
            if type(local.get(m or c)) is tuple and any(self._explicit([k], name) is None for k in ks):
                return None
            keys += ks
        return self._explicit(keys, name) if keys else []

    def _param_typed(self, forms: list, name: str, local, top, binds, here: str):
        """`x.name()` con `x` un parámetro anotado `x: C`: como `self.name()` en C (C y sus
        subclases). None (por nombre) si C es Protocol (estructural: quien la cumple no
        hereda de ella), `object`, no es clase del repo o no tiene `name`."""
        [(c, m)] = forms
        if self._is_builtin(c, m, local, top, binds):
            # `x: str` fuera del repo, salvo que una clase del repo herede de `str` o de una subclase
            # ponytail: no ve subclases a través de una base de fuera (`IntEnum` para `int`)
            bt = getattr(builtins, c)
            return None if c == "object" or any(issubclass(getattr(builtins, n), bt) for n in self._sub_builtins) else ()
        out = {}
        for k in self._form_keys(c, m, local, top, binds, here) or [None]:
            if k is None or any(n == "Protocol" for a in self._seen_mro(k) for n, _ in self.classes.get(a, ())):
                return None
            t = self._dispatch(k, name, False)
            if t is None:
                return None
            out.update((d.id, d) for d in (t if type(t) is tuple else (t,)))
        return tuple(out.values())

    @staticmethod
    def _is_builtin(c: str, m: str, local, top, binds) -> bool:
        return not m and c in _BUILTIN_TYPES and c not in local and c not in top and c not in binds

    def _form_keys(self, c: str, m: str, local, top, binds, here: str) -> list:
        """Clases del repo a las que apunta el nombre `C` / `m.C` desde este archivo."""
        b = local.get(m or c) or binds.get(m or c)
        if type(b) is tuple:
            each = [self._form_keys(c, m, {m or c: x}, top, binds, here) for x in b]
            return list(dict.fromkeys(k for ks in each for k in ks)) if all(each) else []
        if m:
            defs = self._bound(b, c, m, here) if b else None
        else:
            defs = top[c] if c not in local and c in top else (
                self._bind_targets(b, here) if b else None)
        return self._keys_of(defs)

    def _bound(self, b: list, name: str, recv: str, here: str) -> list | None:
        """Destinos de `name()` (recv '') o `recv.name()` cuando el nombre clave viene del import `b`."""
        if not recv:
            return self._bind_targets(b, here)
        files = self._bind_module(b, here)
        return files if not files else self._in_module(files, name, 0)

    def imported_files(self, caller) -> set:
        """Archivos del repo que importa el archivo de `caller` (más sus imports locales)."""
        here = _norm(caller.file_path)
        out = self._imp.get(here)
        if out is None:
            out = self._imp[here] = {f for b in self.binds.get(here, _NONE).values()
                                     for f in self._bind_module(b, here) or ()}
        lb = (caller.properties or {}).get("local_binds")
        return out | {f for b in lb for f in self._bind_module(b, here) or ()} if lb else out


def _by_name(binds: list) -> dict:
    """Imports de una función: nombre local → su enlace, o tupla de enlaces si el nombre se
    importa de varios sitios (`if x: from a import f` / `else: from b import f`): cualquiera
    puede ser el que corre."""
    out = {}
    for b in binds:
        prev = out.setdefault(b[0], b)
        if prev != b:
            many = prev if type(prev) is tuple else (prev,)
            out[b[0]] = many if b in many else many + (b,)
    return out


def _is_import(c) -> bool:
    return (getattr(c, "signature", "") or "").lstrip().startswith(("from ", "import "))


# Un tipo (interface/type/enum/namespace) es símbolo pero no nodo de llamadas: nadie lo «llama»
# y sus usos (`x: Foo`) no son aristas, así que «0 dependientes» no significaría nada seguro.
TYPE_NOTE = "type declaration: its uses in annotations are not modeled as dependents, search for them before changing it"


def _is_aux_path(c) -> bool:
    """Tests y benchmarks van detrás del código del producto."""
    parts = (c.file_path or "").replace("\\", "/").split("/")
    return any(p in ("tests", "test", "benchmark", "benchmarks") for p in parts)


def _index_names(caps, by_name) -> None:
    for c in caps:
        by_name[c.name].append(c)
        by_name[_bare(c.name)].append(c)


def _index_calls(caps, scope, callers, res, qref) -> None:
    """Aristas de llamada de `caps`, en su orden: resueltas → `res` por nombre de la def; el
    resto → `callers` por nombre; refs `ruta.py:nombre` de refgraph → `res` y `qref`."""
    pending, resolved = [], {}              # reutilizados: menos objetos → menos pasadas del GC
    for c in caps:
        calls = getattr(c, "calls", None) or []
        props = c.properties or {}
        forms = props.get("call_forms")
        if forms is None:
            by_name = calls
        else:
            pending.clear(); resolved.clear()
            pending += calls[props.get("n_calls", len(calls)):]
            # clase Python: solo lo de su cuerpo fuera de los métodos (ver parser._own_forms)
            scope.resolve(c, props.get("own_forms", forms), pending, resolved)
            for d in resolved.values():
                res[_bare(d.name)].append(c)
            by_name = pending
        for callee in by_name:
            if ":" in callee and _split_file(callee)[0]:
                res[_bare(callee)].append(c)
                qref.setdefault(c.id, []).append(callee)
                continue
            callers[callee].append(c)
            callers[_bare(callee)].append(c)


class GraphQuery:
    """Índices deterministas sobre un store de cápsulas (id -> Capsule)."""

    def __init__(self, capsules: dict, scope: "_PyScope | None" = None):
        self.caps = capsules or {}
        # defaultdict al construir: `setdefault(k, [])` crea una lista por llamada aunque la
        # clave exista, y esa basura dispara pasadas del GC dentro del chequeo (e).
        self.by_name: dict[str, list] = defaultdict(list)
        self.callers: dict[str, list] = defaultdict(list)   # callee_name -> [cápsulas que lo llaman]
        _index_names(self.caps.values(), self.by_name)
        # Cada llamada con forma conocida se intenta resolver (_PyScope). Resuelta → arista
        # exacta caller→def (`_res`, por nombre de la def); sin resolver → por nombre, como
        # siempre. `calls` sin forma (otros lenguajes, refs que añade refgraph) → por nombre.
        self._scope = scope = scope or _PyScope(self.caps.values())
        self._res: dict[str, list] = defaultdict(list)   # nombre base de la def → callers resueltos
        # caller id → refs `ruta.py:nombre` de refgraph: cuentan solo para la def de ese archivo
        self._qref: dict[str, list] = {}
        _index_calls(self.caps.values(), scope, self.callers, self._res, self._qref)
        # Familias de lenguaje por nombre, precomputadas: _edge_ok se llama UNA VEZ POR
        # ARISTA y resolverlas ahí costaba un _resolve() (con sort) por arista — a escala
        # real (296k símbolos, nombres muy repetidos) eso disparó who_calls ×54 e impact
        # ×42 y tumbó el SLA del chequeo (d). Aquí es O(1) por arista.
        self._resolved: dict[str, list] = {}   # memo de _resolve: el grafo no cambia tras construirse
        self._targets: dict[str, list] = {}    # memo de _call_targets (test_closure: 3 M filtros en django)
        # Qué re-resolvió el último update, para quien guarda datos derivados del grafo
        # (Guardian._rows): (ids de las cápsulas re-resueltas, viejas y nuevas; sus archivos
        # normalizados; nombres cuyas defs cambiaron). None = construido entero.
        self.delta: tuple | None = None
        self._fams: dict[str, set] = defaultdict(set)
        for c in self.caps.values():
            if self._is_def(c):
                fam = _family(c)
                self._fams[c.name].add(fam)
                self._fams[_bare(c.name)].add(fam)
        for d in (self.by_name, self.callers, self._res, self._fams):
            d.default_factory = None            # ya construidos: leer una clave que falta no la crea

    def update(self, caps: dict, touched=()) -> bool:
        """Pasa el grafo a `caps` (la generación siguiente del mismo repo) re-resolviendo solo
        los archivos con cápsulas nuevas, quitadas o en `touched` (ids que link_http_edges mutó
        en sitio) y los que los consultaron al resolver (`_PyScope.deps`). Queda idéntico a
        `GraphQuery(caps)`, orden de cada lista incluido; si cambian los archivos, los módulos
        o la jerarquía, o las cápsulas no van agrupadas por archivo, reconstruye entero.
        Devuelve True si fue incremental. Muta este objeto: no usarlo a la vez desde otro hilo."""
        old = self.caps
        rank: dict[str, int] = {}          # archivo (ruta tal cual) → posición en `caps`
        changed: set[str] = set()
        last, grouped = None, True
        for c in caps.values():
            f = c.file_path
            if f != last:
                if f in rank:
                    grouped = False
                rank[f] = len(rank)
                last = f
            if old.get(c.id) is not c:
                changed.add(f)
        if len(old) != len(caps) or changed:
            changed.update(c.file_path for i, c in old.items() if i not in caps)
        for i in touched:
            if i in caps:
                changed.add(caps[i].file_path)
        if not changed:
            self.caps, self.delta = caps, (set(), set(), set())
            return True
        prev = self._scope
        norm = {f: _norm(f) for f in changed | rank.keys()}
        hit = {norm[f] for f in changed}
        # un archivo que desaparece de `caps` no tiene sitio en el orden: entero (raro)
        scope = (_PyScope.derive(prev, hit, (c for c in caps.values() if c.file_path in changed))
                 if grouped and changed <= rank.keys() else None)
        if scope is None:
            self.__init__(caps)
            return False
        redo = set(hit)
        for h, ds in prev.deps.items():
            if not ds.isdisjoint(hit):
                redo.add(h)
        raw = {f for f, n in norm.items() if n in redo}
        scope.deps = {h: ds for h, ds in prev.deps.items() if h not in redo}
        # lo resuelto por los demás archivos no cambia: su memo vale (sus destinos son sus
        # mismas cápsulas o las de archivos que no se tocaron)
        scope._memo = {h: m for h, m in prev._memo.items() if h not in redo}
        old_r = [c for c in old.values() if c.file_path in raw]
        new_r = [c for c in caps.values() if c.file_path in raw]
        # Lo que aportaban esos archivos (con el ámbito viejo) y lo que aportan ahora: las
        # claves a tocar son la unión, y en cada una se quitan sus entradas y se ponen las nuevas.
        gone_n, gone_c, gone_r = defaultdict(list), defaultdict(list), defaultdict(list)
        _index_names(old_r, gone_n)
        _index_calls(old_r, prev, gone_c, gone_r, {})
        add_n, add_c, add_r, add_q = defaultdict(list), defaultdict(list), defaultdict(list), {}
        _index_names(new_r, add_n)
        _index_calls(new_r, scope, add_c, add_r, add_q)
        # Cada lista va ordenada por archivo (el orden de `caps`) y un archivo ocupa un tramo
        # seguido: se quita el tramo viejo y se pone el nuevo en su sitio, con bisect.
        key = lambda c: rank[c.file_path]
        file_of = lambda c: c.file_path
        for table, gone, add in ((self.by_name, gone_n, add_n), (self.callers, gone_c, add_c),
                                 (self._res, gone_r, add_r)):
            for k in gone.keys() | add.keys():
                lst = table.get(k)
                if lst is None:
                    lst = table[k] = []
                # el tramo entero del archivo, no una entrada por llamada vieja: una cápsula de
                # `touched` ya trae en `calls` la arista nueva y contaría de más
                for f in dict.fromkeys(map(file_of, gone.get(k, ()))):
                    r = rank[f]
                    del lst[bisect_left(lst, r, key=key):bisect_right(lst, r, key=key)]
                for f, grp in groupby(add.get(k, ()), file_of):
                    lo = bisect_left(lst, rank[f], key=key)
                    lst[lo:lo] = grp
                if not lst:
                    del table[k]
        for c in old_r:
            self._qref.pop(c.id, None)
        self._qref.update(add_q)
        for k in gone_n.keys() | add_n.keys():
            was = {_family(c) for c in gone_n.get(k, ()) if self._is_def(c)}
            now = {_family(c) for c in add_n.get(k, ()) if self._is_def(c)}
            if was <= now:                 # no se va ninguna familia: basta con sumar
                if now:
                    self._fams.setdefault(k, set()).update(now)
                continue
            fams = {_family(c) for c in self.by_name.get(k, ()) if self._is_def(c)}
            if fams:
                self._fams[k] = fams
            else:
                self._fams.pop(k, None)
        self.caps, self._scope, self._resolved, self._targets = caps, scope, {}, {}
        self.delta = ({c.id for c in old_r} | {c.id for c in new_r}, redo,
                      {k for k in gone_n.keys() | add_n.keys()
                       if _defsig(gone_n.get(k, ())) != _defsig(add_n.get(k, ()))})
        return True

    # ---- helpers ----
    def _cite(self, c) -> Cite:
        return Cite(c.name, c.type, c.file_path or "?", getattr(c, "start_line", 0) or 0,
                    repo=(c.properties or {}).get("repo", ""))

    @staticmethod
    def _is_def(c) -> bool:
        """¿Es una definición real (no un import / pseudo-cápsula)?"""
        sig = (getattr(c, "signature", "") or "").lstrip()
        if sig.startswith(("from ", "import ")):
            return False
        return c.type in ("function", "class", "method", "model", "endpoint",
                          "component", "route", "async_function") and has_content(c)

    def _resolve(self, name: str) -> list:
        """Cápsulas cuyo nombre (cualificado o base) coincide. Prioriza las
        DEFINICIONES reales sobre imports/pseudo-cápsulas → la prueba cita la def.
        Lista compartida: no modificarla."""
        memo = self._resolved.get(name)
        if memo is not None:
            return memo
        path, sym = _split_file(name)
        if path:
            out = [c for c in self._resolve(sym) if _in_file(c, path)]
            if not out and path.endswith(".*"):
                # import TS/JS de un archivo que no define el nombre (barrel que reexporta,
                # o no indexado): por nombre, como antes, sin perder el destino
                out = self._resolve(sym)
            self._resolved[name] = out
            return out
        hits = self.by_name.get(name) or self.by_name.get(_bare(name))
        if not hits:
            return []                        # nombre externo: barato y son la mayoría
        seen, out = set(), []
        for c in hits:
            if c.id not in seen:
                seen.add(c.id); out.append(c)
        out.sort(key=lambda c: 0 if self._is_def(c) else 1)
        self._resolved[name] = out
        return out

    # La resolución es por NOMBRE: en un repo mixto `d.get()` de Python contaba como
    # caller de un `get()` de TypeScript (medido en NEXUS: `get` con 25 "callers").
    # Una arista solo vale dentro de la misma familia de lenguaje o si es HTTP explícita
    # (boundary → properties["xlang_calls"]). En repos de un solo lenguaje no cambia nada.
    def _edge_ok(self, caller, callee: str) -> bool:
        fams = self._fams.get(callee) or self._fams.get(_bare(callee))
        if not fams:
            return True                      # callee externo (sin definición indexada)
        caller_fam = _family(caller)
        if not caller_fam or "" in fams or caller_fam in fams:
            return True
        return _bare(callee) in _xlang_targets(caller)   # solo aristas HTTP explícitas

    def _callers_of(self, name: str) -> list:
        callers = self.callers.get(name) or self.callers.get(_bare(name)) or []
        return [c for c in callers if self._edge_ok(c, name)] + self._res.get(_bare(name), [])

    def _split(self, c, forms, calls, loose: list | None = None) -> tuple[list, Iterable]:
        """(nombres que van por nombre, defs resueltas) de las llamadas de `c`. Los nombres
        de `calls` sin forma (refs que añaden refgraph/boundary) van por nombre."""
        by_name = calls[(c.properties or {}).get("n_calls", len(calls)):]
        resolved = {}
        self._scope.resolve(c, forms, by_name, resolved, loose)
        return by_name, resolved.values()

    def _callees_of(self, c) -> list[tuple[str, list]]:
        """(nombre llamado, defs destino) de `c`: las resueltas con su def exacta, el resto por nombre."""
        calls = getattr(c, "calls", None) or []
        forms = (c.properties or {}).get("call_forms")
        if forms is None:
            return [(n, self._resolve(n)) for n in dict.fromkeys(calls)]
        by_name, resolved = self._split(c, forms, calls)
        return [(d.name, [d]) for d in resolved] + [(n, self._resolve(n)) for n in dict.fromkeys(by_name)]

    # ---- queries deterministas ----
    def where(self, name: str) -> Proof:
        """Definiciones con su clase y firma. Los imports solo si no hay definición indexada
        (símbolo externo): antes `where Capsule` daba 16 imports y la dataclass salía 6ª,
        porque _is_def no cuenta dataclass/constant (y no se toca: la resolución depende de él)."""
        hits = self._resolve(name)
        defs = [c for c in hits if not _is_import(c)]
        # `Clase.método`: solo esa clase si existe (como defs_named en who_calls/impact)
        sym = _split_file(name)[1]
        defs = [c for c in defs if _qual(c) == sym] or defs
        cites =[replace(self._cite(c), name=(c.properties or {}).get("qualified") or c.name,
                         sig=" ".join((c.signature or "").split())[:160])
                 for c in (sorted(defs, key=_is_aux_path) if defs else hits)]
        n_imp = len({c.file_path for c in hits if _is_import(c)}) if defs else 0
        return Proof("where", name, cites, note=f"imported in {n_imp} files" if n_imp else "",
                     shown=WHERE_SHOWN)

    def type_note(self, name: str) -> str:
        return TYPE_NOTE if any(c.type == "type_def" for c in self._resolve(name)) else ""

    def who_calls(self, name: str, limit: int = 50) -> Proof:
        callers = self._callers_of(name)
        seen, uniq = set(), []
        for c in callers:
            if c.id not in seen:
                seen.add(c.id); uniq.append(c)
        return Proof("who_calls", name,
                     [self._cite(c) for c in uniq[:limit]],
                     edges=[(c.name, name) for c in uniq[:limit]])

    def hits_def(self, caller, form, d) -> bool:
        """¿Puede la llamada `form` (nombre, receptor) de `caller` ir a la def `d`?
        Sin resolver (None) → sí, por nombre: nunca se quita una arista que no se sabe."""
        t = self._scope.targets(caller, *form)
        return t is None or any(x.id == d.id for x in t)

    def call_lines(self, c, bare: str, d=None) -> list[int]:
        """Líneas donde `c` llama a `bare`. Python con ast: sin docstrings ni comentarios
        (eran el 2,4% de líneas de más en django) y, con una def `d`, solo las llamadas que
        pueden ir a ella. El resto de lenguajes, por regex."""
        text = c.content or ""
        if (c.file_path or "").endswith(".py"):
            try:
                tree = ast.parse(text)
            except SyntaxError:
                tree = None
            if tree is not None:
                out = set()
                for n in ast.walk(tree):
                    form = call_form(n.func) if isinstance(n, ast.Call) else None
                    if form and form[0] == bare and (d is None or self.hits_def(c, form, d)):
                        f = n.func   # línea del nombre llamado: `attr` en `obj\n.attr()`
                        out.add(c.start_line - 1 + (f.end_lineno if isinstance(f, ast.Attribute) else f.lineno))
                return sorted(out)
        return rough_lines(c, bare)

    def callers_of_def(self, d) -> list:
        """Callers de UNA definición (no de todas sus homónimas): los que la resuelven a
        ella y los que no se resuelven. Como incomingCalls de LSP, que parte de un ítem."""
        name, out, fam = _bare(d.name), [], _family(d)
        named = {c.id for c in self.callers.get(d.name) or self.callers.get(name) or ()}
        for c in {c.id: c for c in self._callers_of(d.name)}.values():
            cf = _family(c)
            # otro lenguaje que tiene su propio homónimo: solo vale la arista HTTP explícita
            if fam and cf and cf != fam and name not in _xlang_targets(c):
                continue
            allf = (c.properties or {}).get("call_forms") or ()
            forms = [f for f in allf if f[0] == name]
            if (any(self.hits_def(c, f, d) for f in forms)
                    # sin forma con ese nombre: arista de refgraph/boundary (llega por nombre)
                    or (not forms and c.id in named)
                    # ref cualificada de refgraph (`ruta.py:nombre`): solo la def de ese archivo
                    or any(_split_file(q)[1] == name and any(x.id == d.id for x in self._resolve(q))
                           for q in self._qref.get(c.id, ()))
                    # alias resuelto (`import run as other`): solo si va a ESTA def
                    or any(self._goes_to(c, f, d) for f in allf if f[0] != name)):
                out.append(c)
        return out

    def _goes_to(self, caller, form, d) -> bool:
        """¿La resolución llega a `d`? Mira los destinos aunque además quede algo por nombre
        (un origen sabido y otro no): con un alias, por nombre nunca se llegaría a `d`."""
        resolved = {}
        self._scope.resolve(caller, [form], [], resolved)
        return d.id in resolved

    def callees(self, name: str, limit: int = 50) -> Proof:
        targets = self._resolve(name)
        if not targets:
            return Proof("callees", name)
        c = targets[0]
        out, edges, seen = [], [], set()
        for _, ts in self._callees_of(c):
            for t in ts:
                if t.id in seen or t.type == "type_def":
                    continue
                seen.add(t.id)
                out.append(self._cite(t)); edges.append((c.name, t.name))
                if len(out) >= limit:
                    break
        return Proof("callees", name, out, edges)

    def defs_named(self, name: str) -> list:
        """Definiciones de `name`; con `Clase.método`, solo las de esa clase si existen."""
        defs = [c for c in self._resolve(name) if self._is_def(c)]
        sym = _split_file(name)[1]
        return [c for c in defs if _qual(c) == sym] or defs

    def nodes_named(self, name: str) -> list:
        """Extremos de trace: las defs, o si no hay, lo que no sea un import (cápsulas sin
        `content`, como en el chequeo (d), no cuentan como def para _is_def)."""
        return self.defs_named(name) or [c for c in self._resolve(name) if not _is_import(c)]

    def impact(self, name: str, limit: int = 200) -> Proof:
        """Cierre transitivo de quién se rompe si cambias `name` (callers de callers…).

        Nodos por definición (id), no por nombre: antes dos dependientes `run` distintos
        contaban como uno y cuál salía dependía del orden (27/10: faltaban dependientes en
        150/300 nombres de leo-code). Se sube por la resolución (callers_of_def); lo que no
        se resuelve sigue por nombre, así que no se quita ninguna arista incierta."""
        roots = sorted(self.defs_named(name), key=_pos)
        seen = {c.id for c in roots}
        q = deque((c, 0) for c in roots) if roots else deque([(None, 0)])
        order, cites, more = [], [], False
        while q and not more:
            cur, depth = q.popleft()
            if cur is None:                   # símbolo sin definición indexada
                nxt = self._callers_of(name)
            else:
                nxt = self.callers_of_def(cur) if self._is_def(cur) else self._callers_of(cur.name)
                nxt = list(nxt) + self._constructed_by(cur)
            for c in sorted({c.id: c for c in nxt}.values(), key=_pos):
                if c.id in seen:
                    continue
                if len(order) >= limit:
                    more = True
                    break
                seen.add(c.id); order.append(c); q.append((c, depth + 1))
                cites.append(replace(self._cite(c), via=_qual(cur) if depth else "", depth=depth + 1))
        notes = [f"stopped at {limit}; more dependents exist"] if more else []
        n_aux = sum(map(_is_aux_path, order))
        if n_aux:
            notes.append(f"{n_aux} of them in tests/benchmarks")
        if self.type_note(name):
            notes.append(TYPE_NOTE)
        # Producto antes que tests/benchmarks (orden estable: BFS dentro de cada grupo). En
        # django `impact QuerySet.filter` tenía 159 tests de 200 y tapaban las 25 visibles.
        aux = {c.id for c in order if _is_aux_path(c)}
        keyed = sorted(zip(order, cites), key=lambda p: p[0].id in aux)
        cites = [c for _, c in keyed]
        return Proof("impact", name, cites, note=" · ".join(notes), shown=IMPACT_SHOWN)

    def _constructed_by(self, d) -> list:
        """`C()` ejecuta `C.__init__`: quien construye la clase depende de su constructor.
        La clase Python ya no cita las llamadas de sus métodos (parser._own_forms), así que
        este salto se da aquí: la clase, y por ella quien la construye."""
        props = d.properties or {}
        cls = props.get("class")
        if not cls or _bare(d.name) not in ("__init__", "__new__", "__post_init__") \
                or "self_arg" not in props:
            return []
        return [c for c in self.defs_named(cls)
                if c.file_path == d.file_path and c.id != d.id and "own_forms" in (c.properties or {})]

    def _hops(self, c, strict: bool = False) -> list[tuple]:
        """(def destino, exacta, nº de defs posibles) por llamada de `c`: las resueltas van a
        su def; las demás, a todas las defs con ese nombre (no se quita una arista incierta).

        `strict`: `x.f()` con `x` desconocido solo va a métodos `f` o a funciones `f` de un
        módulo que el archivo de `c` importa; una función suelta de otro módulo no puede ser
        un atributo de `x` (sobre leo-code, cobertura de más 80→53 contra coverage.py)."""
        resolved, groups = self._hop_groups(c, strict)
        out = [(d, True, 1) for d in resolved]
        for ts in groups:
            out += [(t, False, len(ts)) for t in ts]
        return out

    def _hop_groups(self, c, strict: bool = False) -> tuple:
        """Lo que aplana `_hops`: (defs resueltas, [defs posibles de cada llamada sin
        resolver]). test_closure solo quiere los destinos: las tuplas eran ~1 M en django."""
        calls = getattr(c, "calls", None) or []
        forms = (c.properties or {}).get("call_forms")
        loose = [] if strict and forms is not None else None
        by_name, resolved = (calls, ()) if forms is None else self._split(c, forms, calls, loose)
        names = dict.fromkeys(by_name)
        groups = [self._call_targets(n) for n in names if self._edge_ok(c, n)]
        if loose:
            mods = self._scope.imported_files(c)
            for n in dict.fromkeys(loose):
                if n in names or not self._edge_ok(c, n):
                    continue
                # cada destino de la familia del que llama: `x.foo()` de Python no va al `foo`
                # de un método Java solo porque también exista un `foo` en Python
                groups.append([t for t in self._call_targets(n) if _same_family(c, t) and (
                    t.type == "method" or "class" in (t.properties or {})
                    or _norm(t.file_path) in mods)])
        return resolved, groups

    def _call_targets(self, name: str) -> list:
        """Defs a las que puede ir una llamada por nombre: sin imports ni tipos. Lista compartida."""
        out = self._targets.get(name)
        if out is None:
            r = self._resolve(name)
            out = [t for t in r if not _is_import(t) and t.type != "type_def"]
            self._targets[name] = r if len(out) == len(r) else out   # casi siempre la misma: sin copia
        return out

    def ctor_hops(self, c) -> list[tuple] | None:
        """Lo que ejecuta construir la clase `c`: su `__new__`/`__init__`/`__post_init__`, también
        heredados. La cápsula de clase agrega las llamadas de todos sus métodos y `A()` no
        ejecuta `A.get`. None si no se sabe (no es clase Python, o una base de fuera puede
        traer el `__init__` y llamar a cualquier método): entonces vale `_hops`."""
        k, sc = f"{_norm(c.file_path)}\0{c.name}", self._scope
        if c.type not in _CLASS_TYPES or k not in sc.classes \
                or any(x in sc._ext for x in sc._mro(k)):
            return None
        init = sc._lookup(k, "__init__")
        if init is None:
            return None
        ds = [*init, *(sc._lookup(k, "__new__") or ()), *(sc._lookup(k, "__post_init__") or ())]
        return [(d, True, 1) for d in ds]

    def trace(self, src: str, dst: str, max_depth: int = 12) -> Proof:
        """Camino de llamadas más corto src → dst (BFS), con cada salto citado.

        Es el "¿cómo fluye de A a B?": devuelve la cadena de funciones que conecta
        ambos extremos. Funciona cross-repo y cross-lenguaje si las aristas existen.
        Por definición (id), no por nombre: antes, tras cada salto se seguían los callees de
        todas las homónimas y se citaba la primera def del nombre (27/10: en django solo 4
        de 203 caminos citaban defs coherentes, y 112/200 cambiaban al reordenar el índice).
        """
        query = f"{src} → {dst}"
        srcs = sorted(self.nodes_named(src), key=_pos)
        dst_defs = self.nodes_named(dst)
        dsts = {c.id for c in dst_defs}
        prev: dict = {c.id: None for c in srcs}
        q, hit = deque((c, 0) for c in srcs), None
        while q and hit is None:
            c, depth = q.popleft()
            # una clase agrega las llamadas de todos sus métodos: como salto intermedio
            # inventaría caminos (construir `A()` no ejecuta `A.get`); se sigue por lo que
            # ejecuta construirla, y si no se sabe, solo vale de origen
            hops = self.ctor_hops(c) if depth else None
            if depth >= max_depth or (hops is None and depth and c.type in _CLASS_TYPES):
                continue
            for t, exact, n in sorted(self._hops(c) if hops is None else hops,
                                      key=lambda h: (_pos(h[0]), not h[1])):
                if t.id not in prev:
                    prev[t.id] = (c, exact, n)
                    if t.id in dsts:
                        hit = t
                        break
                    q.append((t, depth + 1))
        if hit is None:
            return Proof("trace", query)
        path, hops = [hit], []
        while prev[path[-1].id] is not None:
            c, exact, n = prev[path[-1].id]
            hops.append((exact, n)); path.append(c)
        path.reverse(); hops.reverse()
        cites = [replace(self._cite(path[0]), name=_qual(path[0]))]
        for a, b, (exact, n) in zip(path, path[1:], hops):
            lines = self.call_lines(a, _bare(b.name), b)
            http = _bare(b.name) in _xlang_targets(a)
            hop = ("called at " + ", ".join(f":{ln}" for ln in lines) if lines
                   else "via HTTP" if http
                   else "on construction" if a.type in _CLASS_TYPES and b.name in _CTORS else "")
            if not exact and not http:   # sin resolver: puede ir a otra def o fuera del repo
                hop = f"{hop} ≈ by name{f', {n} candidates' if n > 1 else ''}".strip()
            cites.append(replace(self._cite(b), name=_qual(b), hop=hop))
        notes = [f"`{x}` matches {len(defs)} definitions (this path uses {c.file}:{c.line}); "
                 "narrow with Class.method"
                 for x, defs, c in ((src, srcs, cites[0]), (dst, dst_defs, cites[-1])) if len(defs) > 1]
        edges = [(_qual(a), _qual(b)) for a, b in zip(path, path[1:])]
        return Proof("trace", query, cites, edges, note=" · ".join(notes))


# ----------------------------------------------------------------------------
def _demo():
    """Self-check determinista con un grafo sintético. assert-based, sin frameworks."""
    from leo_code.core.parser import Capsule

    def cap(name, calls, file="a.py", line=1, t="function"):
        return Capsule(id=name, type=t, name=name, file_path=file, start_line=line,
                       end_line=line + 2, language="python", signature=f"def {name}()",
                       content="", calls=calls)

    # button -> fetchUser -> apiGetUser -> queryDb -> usersTable
    caps = {c.name: c for c in [
        cap("button", ["fetchUser"], "ui.tsx", 10),
        cap("fetchUser", ["apiGetUser"], "ui.tsx", 20),
        cap("apiGetUser", ["queryDb"], "api.py", 5),
        cap("queryDb", ["usersTable"], "db.py", 30),
        cap("usersTable", [], "db.py", 1, t="model"),
        cap("unrelated", ["fetchUser"], "x.py", 99),
    ]}
    g = GraphQuery(caps)

    # where: prueba con archivo:línea
    w = g.where("apiGetUser")
    assert w.found and w.cites[0].file == "api.py" and w.cites[0].line == 5, w.render()

    # who_calls: fetchUser es llamado por button y unrelated
    wc = {c.name for c in g.who_calls("fetchUser").cites}
    assert wc == {"button", "unrelated"}, wc

    # callees: apiGetUser llama a queryDb
    ce = {c.name for c in g.callees("apiGetUser").cites}
    assert ce == {"queryDb"}, ce

    # impact: cambiar queryDb afecta apiGetUser, fetchUser, button, unrelated
    im = {c.name for c in g.impact("queryDb").cites}
    assert im == {"apiGetUser", "fetchUser", "button", "unrelated"}, im

    # trace: el flujo botón → columna DB, con cada salto citado
    tr = g.trace("button", "usersTable")
    path = [c.name for c in tr.cites]
    assert path == ["button", "fetchUser", "apiGetUser", "queryDb", "usersTable"], path
    # la prueba cita archivos reales en cada salto (cross-archivo: ui.tsx → api.py → db.py)
    files = [c.file for c in tr.cites]
    assert "ui.tsx" in files and "api.py" in files and "db.py" in files, files

    # trace inexistente → sin resultado, sin alucinar
    assert not g.trace("usersTable", "button").found

    print("graphquery self-check OK")
    print(tr.render())


if __name__ == "__main__":
    from leo_code.logging_config import utf8_console
    utf8_console()
    _demo()
