"""leo-mcp — servidor MCP (stdio) sobre el motor estructural de leo-code.

Dos tools:
  get_context — subgrafo AST relevante a una pregunta, cuerpos incluidos, comprimido.
  graph       — consultas deterministas al grafo de llamadas (where/who_calls/impact/
                trace/guard), citadas archivo:línea, cero LLM.

Registro (Claude Code):  claude mcp add leo-mcp -- npx -y leo-mcp

Todo lo que ve el agente/usuario va en inglés (estándar del ecosistema MCP); el
índice vive en la caché de usuario, nunca dentro del repo.
"""

import asyncio
import difflib
import importlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
import mcp.types as types

from leo_code import __version__, engine
from leo_code.core.boundary import link_http_edges
from leo_code.core.graphquery import GraphQuery, Proof, _bare, _is_aux_path, _qual, rough_lines
from leo_code.core.guardian import Guardian
from leo_code.core.tokens import count_tokens
from leo_code.logging_config import setup_logging

log = logging.getLogger("leo.mcp")

# Claude Code muestra las instructions aunque difiera las tools tras ToolSearch: es
# lo que decide si el agente las usa (adopción ~0 en M2 sin esto).
INSTRUCTIONS = """\
leo-mcp gives you this repository's real call graph, parsed from the AST (full AST for Python and TypeScript/JavaScript; approximate for Go, Java, Rust and others).
- To understand code (how X works, where to change Y, why Z fails), call get_context with the question before grepping or opening files: it returns the relevant symbols with their bodies, compressed.
- For structural facts use graph. It is exact and cites file:line: where (definition), who_calls (direct callers), impact (everything that transitively depends on a symbol), trace (call path from A to B, including frontend fetch -> backend route), guard (impact plus which dependents have no tests).
- Before changing a function's signature or behavior, run graph op=guard on it.
- The graph is static: calls through WebSockets, subprocesses, queues, reflection or string-built dispatch are not edges.
- who_calls and impact count calls only: a function used as a value (callback, dict entry) or as a decorator can show no callers. guard also counts Python references to it by name (not decorators, not TS/JS), so "no results" is not proof that nothing uses it.
- If the user asks to update, upgrade or reinstall leo-mcp, run `leo-mcp update` in a terminal: it detects how leo-mcp was installed and does the right thing (if `leo-mcp` is not on PATH, `"{python}" -m leo_code.cli update`).""".replace("{python}", sys.executable)

_REPO_PROP = {"repo_path": {"type": "string",
                            "description": "Repository root. Defaults to the project the server was started in."}}

# Las dos tools solo leen el repo: idempotentes, sin efectos y sin salir de él.
_READ_ONLY = types.ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                   idempotent_hint=True, open_world_hint=False)

_TOOL = types.Tool(
    name="get_context",
    title="Code context",
    annotations=_READ_ONLY,
    description=(
        "Code context for a question or task: the AST subgraph of the relevant symbols "
        "(signatures and bodies), compressed, with file:line. Use it before grep/read to "
        "understand how something works, where to make a change, or why something fails."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Question or task about the code, in natural language or a symbol name."},
            **_REPO_PROP,
            # Sin code_gen: por MCP se reintenta como code_query (ver _get_context).
            "task_type": {"type": "string", "default": "auto",
                          "enum": ["auto", "code_query", "refactor", "debug", "review", "search", "optimize", "audit"]},
            "budget_tokens": {"type": "integer", "default": 0, "minimum": 0, "description": "Token cap (0 = automatic)."},
        },
        "required": ["query"],
    },
)

# op -> argumentos obligatorios (el JSON Schema no puede expresar "requerido según op").
_NEEDS = {"where": ("symbol",), "who_calls": ("symbol",), "impact": ("symbol",),
          "guard": ("symbol",), "trace": ("src", "dst")}
_GRAPH_OPS = tuple(_NEEDS)
_GRAPH_TOOL = types.Tool(
    name="graph",
    title="Call graph",
    annotations=_READ_ONLY,
    description=(
        "Deterministic call-graph query with file:line proof, no LLM. "
        "op=where: definition · who_calls: direct callers · impact: everything that transitively "
        "depends on the symbol (what breaks if you change it) · trace: call path src -> dst, "
        "crossing frontend fetch -> backend route · guard: impact plus which dependents have no tests. "
        "where/who_calls/impact/guard need `symbol`; trace needs `src` and `dst`."
    ),
    input_schema={"type": "object", "properties": {
        "op": {"type": "string", "enum": list(_GRAPH_OPS)},
        "symbol": {"type": "string", "description": "Function, method or class name (where/who_calls/impact/guard); with homonyms, `Class.method` or `path/file.py:name`."},
        "src": {"type": "string", "description": "Start symbol (trace)."},
        "dst": {"type": "string", "description": "End symbol (trace)."},
        **_REPO_PROP},
        "required": ["op"]},
)


async def list_tools(_ctx, _params) -> types.ListToolsResult:
    return types.ListToolsResult(tools=[_TOOL, _GRAPH_TOOL])


def _relativize(text: str, repo: str) -> str:
    """Citas con ruta relativa al repo: menos tokens y legible para el cliente MCP."""
    pref = repo.replace("\\", "/").rstrip("/") + "/"
    return text.replace("\\", "/").replace(pref, "")


_TEXT_ARGS = ("op", "symbol", "src", "dst", "repo_path", "query", "task_type")


def _check_args(args: dict) -> None:
    """Tipos de los argumentos: un error que dice qué argumento está mal, no un
    "'int' object has no attribute 'strip'" que el agente no sabe arreglar."""
    for k in _TEXT_ARGS:
        if args.get(k) is not None and not isinstance(args[k], str):
            raise ValueError(f"'{k}' must be a string, got {type(args[k]).__name__}.")
    b = args.get("budget_tokens")
    if b is not None and (isinstance(b, bool) or not isinstance(b, int) or b < 0):
        raise ValueError("'budget_tokens' must be a whole number >= 0 (0 = automatic).")


def _short(text: str, n: int = 80) -> str:
    """Lo que se repite de la entrada en un mensaje: acotado (1 MB de símbolo volvía
    entero, dos veces, al contexto del agente)."""
    return text if len(text) <= n else text[:n] + "…"


def _repo(args: dict) -> str:
    """repo_path explícito > LEO_REPO > cwd del server, este solo si es un proyecto."""
    rp = (args.get("repo_path") or "").strip()
    if rp in ("", "."):
        rp = _default_repo()
        if rp is None:
            raise ValueError(
                f"The server was started in {os.path.abspath('.')}, which is not inside a git "
                "repository or a project folder (pyproject.toml, package.json...), so it is not "
                "indexed. Pass repo_path with the repository root.")
    repo = os.path.abspath(rp)
    if not os.path.isdir(repo):
        raise ValueError(f"repo_path is not a directory: {_short(repo, 300)}")
    return repo


def _fmt_langs(by_language: dict) -> str:
    return " · ".join(f"{lang} {n:,}" for lang, n in list(by_language.items())[:4])


def _mem_mb() -> int | None:
    """Memoria actual del proceso en MB (working set en Windows, RSS en Linux)."""
    try:
        if os.name == "nt":
            import ctypes
            import ctypes.wintypes as w

            class _PMC(ctypes.Structure):
                _fields_ = [("cb", w.DWORD), ("faults", w.DWORD), ("peak", ctypes.c_size_t),
                            ("ws", ctypes.c_size_t)] + [(f"f{i}", ctypes.c_size_t) for i in range(6)]
            k = ctypes.WinDLL("kernel32")
            k.GetCurrentProcess.restype = w.HANDLE
            k.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.POINTER(_PMC), w.DWORD]
            pmc = _PMC(cb=ctypes.sizeof(_PMC))
            ok = k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
            return round(pmc.ws / 2**20) if ok else None
        with open("/proc/self/statm") as f:
            return round(int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20)
    except Exception:
        return None


def _peak_mb() -> int | None:
    """Pico de memoria del proceso en MB (F6: el informe midió gigas sin rastro en el log)."""
    try:
        if os.name == "nt":
            import ctypes
            import ctypes.wintypes as w

            class _PMC(ctypes.Structure):
                _fields_ = [("cb", w.DWORD), ("faults", w.DWORD), ("peak", ctypes.c_size_t)] + [
                    (f"f{i}", ctypes.c_size_t) for i in range(7)]
            k = ctypes.WinDLL("kernel32")   # propio: no cambiar las firmas del windll global
            k.GetCurrentProcess.restype = w.HANDLE
            k.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.POINTER(_PMC), w.DWORD]
            pmc = _PMC(cb=ctypes.sizeof(_PMC))
            ok = k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
            return round(pmc.peak / 2**20) if ok else None
        import resource
        kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(kb / (2**20 if sys.platform == "darwin" else 2**10))   # macOS: bytes
    except Exception:
        return None


def _index(repo: str) -> None:
    """Índice al día + una línea a stderr cuando hubo trabajo (visible en los logs MCP del cliente)."""
    stats = engine.ensure_structural(repo)
    engine.ensure_guard_map(repo)   # el aviso antes de editar lee este mapa (F4)
    if stats:
        log.info("%s %s: %d symbols (%s) in %ss · peak memory %s MB", stats["action"], repo,
                 stats["capsules"], _fmt_langs(stats["by_language"]), stats["seconds"], _peak_mb())
        print(f"[leo-mcp] {stats['action']} {repo}: {stats['capsules']:,} symbols "
              f"({_fmt_langs(stats['by_language'])}) in {stats['seconds']}s", file=sys.stderr)


def _empty_msg(repo: str) -> str:
    from leo_code.rag.indexer import Indexer
    return (f"No indexable source files found in {repo}. leo-mcp parses: "
            f"{', '.join(Indexer.CODE_LANGUAGES)}. Dependencies, build output, minified "
            "bundles and files ignored by .gitignore are skipped.")


# Grafo por repo (solo sus cápsulas, con aristas HTTP cosidas); se reconstruye cuando
# el índice del repo cambia de generación. Acotado: cada entrada guarda una copia de las
# cápsulas del repo y sus índices, así que N repos visitados en una sesión era memoria
# ×N sin tope. El agente trabaja en uno y consulta alguno vecino: 4 sobra.
_GQ_CACHE_MAX = 4
_gq_cache: dict[str, tuple[int, dict, GraphQuery]] = {}


# Guardian por repo, atado al MISMO dict de cápsulas de _gq_cache: si el índice cambia de
# generación, _repo_graph crea otro dict y el guardián pasa a él con Guardian.update.
# Construirlo en cada llamada costaba 260 ms en leo-code y 11-18 s en django (augment_refs +
# test_closure); entero tras cada edición, ~3,4 s en django.
_guard_cache: dict[str, tuple[dict, Guardian]] = {}
# ids que link_http_edges mutó en sitio desde el último update del guardián: puede saltarse
# generaciones (varias ediciones sin un guard en medio)
_guard_touched: dict[str, set] = {}


def _guardian(repo: str, caps: dict) -> Guardian:
    hit = _guard_cache.get(repo)
    if hit is not None and hit[0] is not caps:
        try:
            hit[1].update(caps, _guard_touched.pop(repo, ()))
            hit = _guard_cache[repo] = (caps, hit[1])
        except Exception:
            log.exception("Guardian.update falló en %s: se reconstruye entero", repo)
            hit = None
    if hit is None:
        _guard_cache.pop(repo, None)         # soltar el viejo: dos a la vez eran el pico de RAM
        _guard_touched.pop(repo, None)
        hit = _guard_cache[repo] = (caps, Guardian(caps, repo))
    return hit[1]


def _evict_repo(repo: str) -> None:
    """Suelta el grafo de un repo y su watcher: si no lo consultamos, no hay por qué
    seguir observando su árbol ni retener sus cápsulas."""
    _gq_cache.pop(repo, None)
    _guard_cache.pop(repo, None)
    _guard_touched.pop(repo, None)
    try:
        engine.flush_index(repo)              # no perder lo indexado de ese repo
        engine._get_indexer().stop_watch(repo)
    except Exception:
        pass


# Un lock por repo para todo `graph`: `GraphQuery.update` cambia el grafo en sitio y los
# handlers corren en hilos (asyncio.to_thread); una consulta a medias de un update leería
# índices mezclados.
_graph_locks: dict[str, threading.Lock] = {}


def _graph_lock(repo: str) -> threading.Lock:
    return _graph_locks.setdefault(repo, threading.Lock())


def _repo_graph(repo: str) -> tuple[dict, GraphQuery]:
    """Cápsulas y grafo de la generación actual del repo. Llamar con `_graph_lock(repo)`."""
    _index(repo)
    gen = engine.generation(repo)
    hit = _gq_cache.get(repo)
    if hit and hit[0] == gen:
        _gq_cache[repo] = _gq_cache.pop(repo)   # el más usado al final (LRU de inserción)
        return hit[1], hit[2]
    caps = {c.id: c for c in engine._repo_caps(engine._get_indexer(), repo)}
    touched: set = set()
    link_http_edges(caps, touched)  # idempotente: no duplica aristas ya añadidas
    if repo in _guard_cache:
        _guard_touched.setdefault(repo, set()).update(touched)
    gq = None
    if hit:
        # tras una edición solo se re-resuelve lo afectado (django: ~0,1 s frente a ~0,9 s)
        gq = hit[2]
        try:
            gq.update(caps, touched)
        except Exception:
            log.exception("GraphQuery.update falló en %s: se reconstruye entero", repo)
            gq = None                            # puede haber quedado a medias
    if gq is None:
        gq = GraphQuery(caps)
    _gq_cache.pop(repo, None)
    _gq_cache[repo] = (gen, caps, gq)
    while len(_gq_cache) > _GQ_CACHE_MAX:
        _evict_repo(next(iter(_gq_cache)))
    return caps, gq


def _known(gq: GraphQuery, s: str) -> bool:
    return bool(gq._resolve(s) or gq.callers.get(s) or gq.callers.get(_bare(s)))


# Recuperación in-band: símbolo desconocido → candidatos cercanos, para que el
# siguiente intento del agente sea otra llamada MCP y no una regresión a grep.
def _not_found(gq: GraphQuery, name: str) -> str:
    cands = (difflib.get_close_matches(name, list(gq.by_name), n=5, cutoff=0.55)
             if len(name) <= 200 else [])
    shown = _short(name)
    hint = ("Closest symbols: " + ", ".join(f"`{c}`" for c in cands) + ". Retry graph with one of them."
            if cands else f'Try get_context("{shown}") for a text search.')
    return (f"Symbol '{shown}' is not in the call graph. {hint} "
            "(Graph symbols are functions, methods, classes and Python module constants; "
            "class attributes, local variables and inline arrow functions are not.)")


# Siguiente paso sugerido por op: la respuesta dirige la próxima llamada MCP.
_NEXT = {
    "where": '[next] body and dependencies: get_context("<symbol>") · callers: graph op=who_calls',
    "who_calls": "[next] transitive dependents: graph op=impact · before editing: graph op=guard",
    "impact": "[next] which of these have tests: graph op=guard",
    "trace": '[next] body of any hop: get_context("<symbol>")',
    "guard": "[note] affected symbols WITHOUT tests are the real risk: review them or add tests before editing.",
}


def _who_calls(gq: GraphQuery, symbol: str) -> str:
    """who_calls con las líneas de LLAMADA, no solo la de definición del caller.

    Medido en el harness sobre NEXUS (2026-09-15): con `execute_batch @ executor_agent.py:32`
    los agentes contestaban "call site: línea 32" y perdían la 2ª llamada (:39, :55).
    Una cápsula (p.ej. la clase) cuyas llamadas ya cubre otra más estrecha (su método) se omite.
    Con una sola definición (o `Clase.método`) se usan los callers de ESA def, no los de
    todas sus homónimas (27/10: −25% callers en django, −43% en leo-code).
    """
    bare = _bare(symbol)
    defs = gq.defs_named(symbol)
    target = defs[0] if len(defs) == 1 else None
    callers = (gq.callers_of_def(target) if target
               else list({c.id: c for c in gq._callers_of(symbol)}.values()))
    if not callers:
        return Proof("who_calls", symbol, note=gq.type_note(symbol)).render()
    sites, kept, covered = {}, [], set()
    for c in sorted(callers, key=lambda c: (c.end_line or 0) - (c.start_line or 0)):
        # Si hasta las líneas por regex ya están cubiertas (la clase cuyos métodos ya
        # salieron), no se parsea: en django `get` tardaba 2,6 s por las clases.
        rough = rough_lines(c, bare)
        if rough and {(c.file_path, ln) for ln in rough} <= covered:
            continue
        sites[c.id] = gq.call_lines(c, bare, target)
        own = {(c.file_path, ln) for ln in sites[c.id]}
        if own and own <= covered:
            continue
        covered |= own
        kept.append(c)
    kept.sort(key=lambda c: (_is_aux_path(c), c.file_path, c.start_line))   # producto primero
    n_sites = len(covered)
    head = (f"[who_calls] {symbol} — {n_sites} call site(s) in {len(kept)} caller(s), with proof:"
            if n_sites else f"[who_calls] {symbol} — {len(kept)} caller(s), with proof:")
    lines = [head]
    for c in kept[:50]:
        at = (" → calls at " + ", ".join(f":{ln}" for ln in sites[c.id])) if sites[c.id] else ""
        lines.append(f"  · {_qual(c)} ({c.type}) @ {c.file_path}:{c.start_line}{at}")
    if len(kept) > 50:
        lines.append(f"  … showing 50 of {len(kept)} callers "
                     f"({sum(map(_is_aux_path, kept))} in tests/benchmarks)")
    if target is None and len(defs) > 1:
        names = sorted({_qual(c) for c in defs})
        # Funciones de módulo homónimas: el nombre no las distingue, el archivo sí.
        distinct = len(names) == len(defs)
        if not distinct:
            names = sorted(f"{_qual(c)} @ {c.file_path}:{c.start_line}" for c in defs)
        narrow = ("Class.method" if distinct
                  else f"{min(defs, key=lambda c: (c.file_path, c.start_line or 0)).file_path}:{bare}")
        lines.append(f"  {len(defs)} definitions named {bare} ({', '.join(names[:5])}"
                     f"{', …' if len(names) > 5 else ''}): callers of all of them."
                     f' Narrow with symbol="{narrow}".')
    return "\n".join(lines)


def _graph(args: dict) -> str:
    _check_args(args)
    op = args.get("op")
    if op not in _NEEDS:
        raise ValueError(f"Invalid op {_short(repr(op))}. Use one of: {', '.join(_GRAPH_OPS)}")
    missing = [k for k in _NEEDS[op] if not str(args.get(k) or "").strip()]
    if missing:
        raise ValueError(f"graph op={op} requires: {', '.join(missing)}")
    repo = _repo(args)
    with _graph_lock(repo):
        return _graph_op(op, args, repo)


def _graph_op(op: str, args: dict, repo: str) -> str:
    caps, gq = _repo_graph(repo)
    if not caps:
        return _empty_msg(repo)
    syms = [args[k].strip() for k in _NEEDS[op]]
    unknown = [s for s in syms if not _known(gq, s)]
    if unknown:
        return "\n".join(_not_found(gq, s) for s in unknown)
    if op == "guard":
        # Guardian sobre las MISMAS cápsulas (boundary ya cosido por _repo_graph).
        out = _guardian(repo, caps).review(syms[0]).render()
    elif op == "who_calls":
        out = _who_calls(gq, syms[0])
    else:
        proof = gq.trace(*syms) if op == "trace" else getattr(gq, op)(syms[0])
        out = proof.render()
        if op == "trace" and not proof.found:
            ends = [s for s in syms if not gq.nodes_named(s)]
            out += (f"\n({' and '.join(f'`{s}`' for s in ends)} has no definition in this repo "
                    "(external or not indexed): trace needs both ends here. "
                    f"For who calls it: graph op=who_calls symbol={ends[-1]})" if ends else
                    "\n(No static call path. Hops through WebSockets, subprocesses, queues or "
                    "string-built dispatch are not followed, which can be why.)")
    return _relativize(out + "\n\n" + _NEXT[op], repo)


_raw_tok_cache: dict[tuple[str, float], int] = {}


def _raw_tokens(path: str) -> int:
    """Tokens del archivo crudo (lo que costaría leerlo): referencia del ahorro visible."""
    try:
        key = (path, os.path.getmtime(path))
        if key not in _raw_tok_cache:
            with open(path, encoding="utf-8", errors="replace") as f:
                _raw_tok_cache[key] = count_tokens(f.read())
        return _raw_tok_cache[key]
    except OSError:
        return 0


_IDENT = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
_FILE_EXT = re.compile(r"\.(?:py|pyi|[cm]?[jt]sx?|go|rs|java|kt|rb|php|cs|cpp|c|h|hpp|swift|scala|"
                       r"md|txt|json|toml|ya?ml|ini|cfg|html|css|sql|sh)$", re.IGNORECASE)


def _unknown_identifiers(query: str, repo: str) -> list[str]:
    """Identificadores escritos como tales (`snake_case`, `camelCase`, `A.b`) cuando NINGUNO
    es un símbolo del índice. Las palabras corrientes y los nombres de archivo no cuentan."""
    # `A.b` solo con clase en mayúscula (`Model.save`): `e.g.`, `request.META`, `self._x`,
    # `www.example.com` no nombran un símbolo
    idents = [t for t in _IDENT.findall(query)
              if not _FILE_EXT.search(t)
              and (t[:1].isupper() if "." in t
                   else ("_" in t.strip("_") or re.search(r"[a-z][A-Z]", t)))]
    if not idents:
        return []
    names: set = set()
    for c in engine._repo_caps(engine._get_indexer(), repo):
        names.add(c.name)
        cls = (c.properties or {}).get("class")
        if cls:
            names.add(f"{cls}.{c.name}")
    found = [t for t in idents if t in names or t.rsplit(".", 1)[-1] in names
             or t.split(".", 1)[0] in names]
    return [] if found else list(dict.fromkeys(idents))


def _get_context(args: dict) -> str:
    _check_args(args)
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("get_context requires 'query'.")
    repo = _repo(args)
    task_type = args.get("task_type") or "auto"
    budget = int(args.get("budget_tokens") or 0)

    # Estructural inmediato + embedding en background → la primera respuesta llega en
    # segundos aunque el repo tenga 60k cápsulas.
    _index(repo)
    _embed_bg(repo)
    result = engine.compute_context(repo, query, task_type, budget, self_sufficient=True)
    if result.get("task_type") in ("no_code", "code_gen"):
        # Una llamada a get_context ES sobre código por definición; el clasificador
        # marca no_code con queries cortas en inglés y devolvía contexto VACÍO, y code_gen
        # ("write…") solo da el árbol de directorios, que el agente ya ve con sus tools.
        result = engine.compute_context(repo, query, "code_query", budget, self_sufficient=True)
    if not result["capsules_total"]:
        return _empty_msg(repo)

    ctx = result["context"]
    # El compressor antepone "ARCHIVOS: <paths>": a un agente genérico esa lista al
    # INICIO le dispara un read por archivo (doble coste medido). Va al pie.
    files: list[str] = []
    if ctx.startswith("ARCHIVOS: "):
        line, _, ctx = ctx.partition("\n")
        files = [f for f in line[len("ARCHIVOS: "):].split(", ") if f]
        ctx = ctx.lstrip("\n")
    if not ctx.strip():
        # Sin esto el agente recibía "0 tokens of code context · Answer from this" en blanco.
        return (f'[leo-mcp · no symbol matched "{_short(query)}" · {result["capsules_total"]:,} symbols indexed]\n'
                'Name a function, class or file in the query, or find a symbol with graph op=where.')

    tok = count_tokens(ctx)
    raw = sum(_raw_tokens(f) for f in files)
    # Cabecera y pie cortos (~130 tokens fijos por llamada antes). Se mantiene la orden de
    # contestar con esto y no releer: sin ella el agente abría cada archivo.
    saving = (f" from {len(files)} files of ~{raw:,} (-{round(100 * (1 - tok / raw))}%)"
              if raw > tok else "")
    header = (f"[leo-mcp · {tok:,} tokens of AST context{saving} · "
              f"{result['capsules_total']:,} symbols. Answer from this; re-read a file only "
              "for lines missing here.]\n\n")
    missing = _unknown_identifiers(query, repo)
    if missing:   # sin esto, `frobnicate_widget` daba otros símbolos como si fueran él
        header += (f"[note: no symbol named {', '.join(f'`{_short(m, 60)}`' for m in missing[:3])} "
                   "in the index; below is what matches the rest of the query]\n\n")
    # Cada símbolo ya lleva su archivo: la lista solo hace falta si alguno no lo dice.
    # Ruta exacta como cabecera de cuerpo (`[f|class] ruta`) o línea `File: ruta`: no basta
    # con una subcadena (`a.py` dentro de `data.py`).
    flat = ctx.replace("\\", "/") + "\n"
    shown = {m.group(1) for m in re.finditer(r"(?:^\[[^\]\n]*\] |^File: )(.+)$", flat, re.M)}
    sources = ("\n\n[sources: " + ", ".join(files) + "]") if files and not all(
        f.replace("\\", "/") in shown for f in files) else ""
    footer = '\n\n[more: get_context("<symbol>") · graph op=who_calls|impact|guard]'
    return _relativize(header + ctx + sources + footer, repo)


def _child_env() -> dict:
    """Entorno de un hijo `python -P -m leo_code...`: con -P el cwd no entra en sys.path, así
    que se añade la carpeta del paquete (un checkout sin instalar también lo encuentra)."""
    import leo_code
    root = os.path.dirname(os.path.dirname(os.path.abspath(leo_code.__file__)))
    old = os.environ.get("PYTHONPATH")
    env = {**os.environ, "PYTHONPATH": root + (os.pathsep + old if old else "")}
    if env.get("LEO_QDRANT_PATH"):   # el hijo puede arrancar en otra carpeta
        env["LEO_QDRANT_PATH"] = os.path.abspath(env["LEO_QDRANT_PATH"])
    return env


class _Worker:
    """El proceso hijo (leo_code.server.worker) que hace el trabajo pesado: el servidor se
    queda en ~65 MB y la memoria del índice vuelve al sistema cuando el hijo sale por
    inactividad (F1). Una llamada a la vez; si el hijo muere, se relanza una vez; si se
    cuelga más de LEO_CALL_TIMEOUT_S, se mata (sin reintento: volvería a colgarse)."""

    def __init__(self, idle_s: float, timeout_s: float = 900.0):
        self.idle_s = idle_s
        self.timeout_s = timeout_s
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.last = time.monotonic()
        self.mem: int | None = None
        self.timed_out = False

    def _kill(self, p: subprocess.Popen) -> None:
        self.timed_out = True
        p.kill()

    def _send(self, tool: str, args: dict) -> dict | None:
        if self.proc is None or self.proc.poll() is not None:
            # -P: sin el cwd (el repo del usuario, quizá un clon ajeno) delante en sys.path,
            # un `json.py` suyo taparía la stdlib dentro del hijo
            self.proc = subprocess.Popen([sys.executable, "-P", "-m", "leo_code.server.worker"],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         env=_child_env())
            log.info("worker started · pid %d", self.proc.pid)
        p = self.proc
        watchdog = threading.Timer(self.timeout_s, self._kill, args=(p,))
        watchdog.daemon = True
        watchdog.start()
        try:
            p.stdin.write((json.dumps({"tool": tool, "args": args}) + "\n").encode())
            p.stdin.flush()
            resp = json.loads(p.stdout.readline())   # vacía o cortada: el hijo murió
            self.mem = resp.get("mem")
            return resp
        except (OSError, ValueError):
            p.kill()
            log.warning("worker pid %d exited (code %s)%s", p.pid, p.wait(),
                        " after the call timeout" if self.timed_out else "")
            self.proc = None
            return None
        finally:
            watchdog.cancel()

    def call(self, tool: str, args: dict) -> tuple[bool, str]:
        with self.lock:
            self.timed_out = False
            resp = self._send(tool, args)
            if resp is None and not self.timed_out:
                resp = self._send(tool, args)   # se relanza una vez
            self.last = time.monotonic()
            timed_out = self.timed_out
        if resp is None:
            if timed_out:
                return False, (f"leo-mcp: the call took more than {self.timeout_s:.0f} s and was "
                               "stopped; the next call starts a fresh worker.")
            return False, "leo-mcp: the worker process exited twice in a row; see the leo-mcp log."
        return resp["ok"], resp["text"]

    def stop(self, reason: str, idle_only: bool = False) -> None:
        with self.lock:
            if idle_only and time.monotonic() - self.last < self.idle_s:
                return   # entró una llamada entre la comprobación y el lock
            p, self.proc = self.proc, None
            if p is None or p.poll() is not None:
                return
            try:
                p.stdin.write(b'{"tool": "__exit__"}\n')
                p.stdin.close()
                p.wait(timeout=30)   # escribe el índice pendiente: django ~2 s
            except (OSError, subprocess.TimeoutExpired):
                p.kill()
            finally:
                p.stdout.close()
            log.info("worker pid %d stopped (%s) · freed ~%s MB", p.pid, reason, self.mem)

    def reap(self) -> None:
        """Hilo: cierra el hijo tras idle_s sin llamadas."""
        while True:
            time.sleep(min(60.0, max(1.0, self.idle_s / 4)))
            if self.proc is not None and time.monotonic() - self.last >= self.idle_s:
                if self.lock.acquire(blocking=False):   # con una llamada en curso no está inactivo
                    self.lock.release()
                    self.stop(f"{self.idle_s:.0f} s idle", idle_only=True)


_worker: _Worker | None = None   # lo crea main(); sin él (tests, LEO_WORKER=0) todo va en proceso


async def call_tool(_ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
    # El SDK v2 ya no convierte las excepciones en is_error: un error de uso (ValueError
    # legible) tiene que llegar al agente como resultado, no como error de protocolo.
    handler = {"graph": _graph, "get_context": _get_context}.get(params.name)
    try:
        if handler is None:
            raise ValueError(f"Unknown tool: {params.name}")
        if _worker is not None:
            # el repo se resuelve aquí, con el cwd y LEO_REPO de esta sesión: el proceso que
            # responde puede ser el compartido de ese repo, lanzado desde otra
            args = {**(params.arguments or {}), "repo_path": _repo(params.arguments or {})}
            ok, text = await asyncio.to_thread(_worker.call, params.name, args)
            if not ok:
                raise ValueError(text)
        else:
            text = await asyncio.to_thread(handler, params.arguments or {})
    except Exception as e:
        return types.CallToolResult(content=[types.TextContent(type="text", text=str(e))], is_error=True)
    global _update_told
    if not _update_told:   # una vez por sesión: hay versión nueva y el agente se lo dice al usuario
        from leo_code.update import notice
        note = notice()
        if note:
            _update_told = True
            text = f"{text}\n\n{note}"
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


_update_told = False


server = Server("leo-mcp", version=__version__, instructions=INSTRUCTIONS,
                on_list_tools=list_tools, on_call_tool=call_tool)


# Repos cuyo embedding (semántico) ya se lanzó en background, para no duplicarlo.
_embed_started: set[str] = set()
_embed_lock = threading.Lock()


def _embed_bg(repo: str):
    """Embedding (recall semántico, extra opcional) en BACKGROUND: el motor ya sirve
    estructural desde el segundo uno. El encoder debe haberse importado antes en el
    hilo principal (torch deadlockea si se importa por primera vez en un worker en Windows)."""
    if not engine.SEMANTIC:
        return
    with _embed_lock:
        if repo in _embed_started:
            return
        _embed_started.add(repo)

    def _do():
        try:
            vs = engine._get_vector_store(repo)
            if vs.count() == 0:
                vs.add(engine._repo_caps(engine._get_indexer(), repo))
        except Exception as e:
            print(f"[leo-mcp] background embedding failed: {e}", file=sys.stderr)
            log.warning(f"embed bg fallo: {e}")

    threading.Thread(target=_do, daemon=True, name=f"embed:{repo[-20:]}").start()


# Un manifiesto en la carpeta la hace proyecto aunque no use git.
_PROJECT_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "package.json",
                    "tsconfig.json", "deno.json", "go.mod", "Cargo.toml", "pom.xml", "build.gradle",
                    "build.gradle.kts", "build.sbt", "Gemfile", "composer.json", "mix.exs",
                    "Package.swift", "pubspec.yaml", "CMakeLists.txt", "Makefile")
_PROJECT_GLOBS = ("*.sln", "*.csproj")


def _is_project(repo: str) -> bool:
    """Carpeta acotada a UN proyecto: dentro de un repo git (raíz, subcarpeta o worktree,
    donde `.git` es un fichero) o con un manifiesto propio. Nunca $HOME ni la raíz del disco,
    y un .git en el home o por encima (dotfiles) no hace proyecto a lo que cuelga de él. Una
    carpeta de trabajo con varios repos DENTRO no lo es: indexarla entera costó gigas por
    sesión (informe de uso 2026-12-09)."""
    home = os.path.normcase(os.path.realpath(Path.home()))
    d = os.path.realpath(repo)
    if os.path.normcase(d) == home or os.path.dirname(d) == d:
        return False
    if (any(os.path.isfile(os.path.join(d, m)) for m in _PROJECT_MARKERS)
            or any(next(Path(d).glob(g), None) for g in _PROJECT_GLOBS)):
        return True
    while os.path.dirname(d) != d:
        nd = os.path.normcase(d)
        if nd == home or home.startswith(nd.rstrip(os.sep) + os.sep):
            return False                 # el home o una carpeta que lo contiene
        if os.path.exists(os.path.join(d, ".git")):
            return True
        d = os.path.dirname(d)
    return False


def _default_repo() -> str | None:
    """LEO_REPO (elección explícita) o el cwd si es un proyecto; None si no hay ninguno."""
    if os.getenv("LEO_REPO"):
        return os.path.abspath(os.getenv("LEO_REPO"))
    cwd = os.path.abspath(".")
    return cwd if _is_project(cwd) else None


# Extensiones C que el servidor importa perezosamente. En Windows, el primer import de
# una de ellas dentro de un worker se cuelga mientras el hilo lector de stdin tiene un
# ReadFile síncrono pendiente sobre el pipe (medido 2026-09-15: 1ª get_context colgada
# en la instalación base, stack en numpy/_core/multiarray create_module vía rank_bm25;
# numpy ya no es dependencia base, pero la regla vale para el resto).
# Se importan en el hilo principal ANTES de que el servidor empiece a leer stdin.
_PRELOAD = ("orjson", "tree_sitter", "tree_sitter_typescript", "tree_sitter_javascript")


def _preload_native(repo: str | None):
    if engine.SEMANTIC and repo is None:
        # Fuera de un proyecto, torch (~330 MB) se cargaba para nada (F1). Tampoco se puede
        # importar luego en un worker (cuelgue de arriba): sin proyecto al arrancar, sin semántica.
        engine.SEMANTIC = False
        log.info("semantic off: the server did not start in a project")
    for name in _PRELOAD + (("torch", "sentence_transformers") if engine.SEMANTIC else ()):
        try:
            importlib.import_module(name)
        except Exception as e:
            print(f"[leo-mcp] import {name} failed: {e}", file=sys.stderr)
            log.warning(f"preload {name} fallo: {e}")


def _warmup(repo: str | None):
    """Arranque sin bloquear el handshake MCP: índice y carga del modelo en background
    (los clientes matan el server si el handshake tarda). Los imports nativos ya los
    hizo _preload_native en el hilo principal."""

    if repo is None:   # fuera de un proyecto: nada que precalentar ni vigilar
        log.info("warmup: %s is not a project, nothing indexed", os.path.abspath("."))
        return

    def _bg():
        try:
            _index(repo)
        except Exception as e:
            print(f"[leo-mcp] indexing {repo} failed: {e}", file=sys.stderr)
            log.warning(f"warmup index fallo: {e}")
        _embed_bg(repo)
        if engine.SEMANTIC:
            try:
                engine._get_vector_store(repo).search("warmup")  # carga el modelo
            except Exception as e:
                print(f"[leo-mcp] semantic warmup failed: {e}", file=sys.stderr)
                log.warning(f"warmup encoder fallo: {e}")

    threading.Thread(target=_bg, daemon=True, name="warmup-bg").start()


def _prune_cache():
    try:
        files, dirs = engine.prune_cache()
        log.info("cache pruned: %d old index file(s), %d stale repo folder(s)", files, dirs)
    except Exception as e:   # caché: un fallo al barrer no afecta al servidor
        log.warning(f"prune cache fallo: {e}")


async def main():
    setup_logging(log_dir=engine._CACHE_DIR / "logs")
    global _worker
    repo = _default_repo()
    log.info("start leo-mcp %s · pid %d · cwd %s · repo %s", __version__, os.getpid(),
             os.path.abspath("."), repo or "none (not a project)")
    if os.getenv("LEO_DEBUG_DUMP"):  # diagnóstico: volcar stacks periódicamente a stderr
        import faulthandler
        faulthandler.dump_traceback_later(60, repeat=True, file=sys.stderr)
    mode = os.getenv("LEO_WORKER", "shared").strip().lower()
    if mode != "0":
        def private() -> _Worker:
            return _Worker(float(os.getenv("LEO_IDLE_EXIT_S", "600") or 0),
                           float(os.getenv("LEO_CALL_TIMEOUT_S", "900") or 900))
        if mode == "session":
            _worker = private()
        else:   # por defecto: un proceso por repo para todas las sesiones (shared.py)
            from leo_code.server.shared import SharedWorkers
            _worker = SharedWorkers(float(os.getenv("LEO_CALL_TIMEOUT_S", "900") or 900), private)
    else:
        _preload_native(repo)
    # El canal MCP usa stdout y el indexer y otras libs hacen print() desde otros threads.
    # stdio_server (SDK v2) sirve el protocolo por un descriptor privado y apunta el fd 1
    # a stderr mientras dura: el warmup arranca DENTRO, cuando sus print ya no llegan al canal.
    async with stdio_server() as (read, write):
        # ...pero sys.stdout tiene su propio buffer: con un pipe, lo impreso esperaba en él y se
        # vaciaba al salir, con el fd 1 ya devuelto al canal. Tras el claim, print → stderr.
        sys.stdout = sys.stderr
        if _worker is None:
            _warmup(repo)
        else:
            if repo is not None:   # precalentar como antes: el hijo indexa mientras llega la 1ª llamada
                threading.Thread(target=_worker.call, args=("__warmup__", {"repo_path": repo}),
                                 daemon=True, name="warmup").start()
            else:
                log.info("warmup: %s is not a project, nothing indexed", os.path.abspath("."))
            if _worker.idle_s > 0:
                threading.Thread(target=_worker.reap, daemon=True, name="worker-reaper").start()
        threading.Thread(target=_prune_cache, daemon=True, name="prune-cache").start()
        from leo_code.update import refresh_bg
        refresh_bg()   # PyPI, como mucho una vez al día; LEO_UPDATE_CHECK=0 lo apaga
        try:
            await server.run(read, write, server.create_initialization_options())
        finally:
            if _worker is not None:
                _worker.stop("server exit")


def run_stdio():
    """Entrypoint síncrono para console_scripts."""
    asyncio.run(main())


if __name__ == "__main__":
    run_stdio()
