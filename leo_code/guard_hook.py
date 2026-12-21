"""guard_hook — aviso antes de romper: el agente va a editar, leo mira quién depende.

Hook `PreToolUse` de Claude Code sobre Edit|Write|MultiEdit. Si el símbolo que se va a tocar
tiene dependientes SIN test, se lo dice al agente (`additionalContext`) y al humano
(`systemMessage`). En cualquier otro caso no dice nada.

Invierte la iniciativa del producto: no espera a que el agente se acuerde de preguntar
—medido, lo hace 0,5-1,1 veces por tarea—, y habla en el único instante donde el dato
decide algo.

Reglas duras, todas con test:
  · NUNCA escribe `permissionDecision`: no puede bloquear una edición.
  · NUNCA sale con código != 0: un fallo del hook no puede frenar al agente.
  · NUNCA indexa: sin índice en caché, silencio (construirlo dentro de una edición
    costaría segundos).
  · Índice por encima del umbral → silencio: a 300k símbolos cargarlo cuesta ~3 s.
    Por eso el servidor y `leo-mcp index` dejan junto al índice un MAPA precalculado
    (guard-map): por cada definición, sus llamadores directos sin test. Con él el hook
    solo parsea el archivo editado y mira el mapa, sin tope de tamaño (informe de uso
    2026-12-09, F4: con el tope de 2 MB el aviso no salía nunca en un repo real).

Contrato: lee el JSON del hook por stdin, escribe JSON por stdout. Se prueba así.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

# Presupuesto por edición. Se comprueba antes de cada paso caro: si ya se pasó, calla.
_DEADLINE_S = float(os.getenv("LEO_GUARD_DEADLINE_S", "2.0"))
# Techo por tamaño del índice comprimido: proxy de cuántos símbolos hay dentro. Medido el
# 17/11: ~6,5k símbolos/MB (leo-code 0,4 MB ≈ 1,8k · django 11 MB ≈ 72k), y con django el
# hook entero (cargar + informe) cuesta 5,8 s. A 2 MB (~13k símbolos) sale ~1 s. Leer el
# tamaño es un stat; contar símbolos exigiría descomprimirlo, justo lo que se evita.
_MAX_INDEX_MB = float(os.getenv("LEO_GUARD_MAX_INDEX_MB", "2"))
_MAX_SYMBOLS_REPORTED = 5   # más que esto es un muro de texto que el agente se salta
_MAX_SYMBOLS_REVIEWED = 3   # un Write toca muchos símbolos: se revisan los mayores

_TEST_MARKERS = ("/tests/", "/test/", "/__tests__/", "/spec/")
# Revisión #16: sin `_test.go`, Go no tenía ningún test y nada quedaba cubierto.
_TEST_SUFFIXES = ("_test.py", "_test.go", "_test.rb", "_spec.rb") + tuple(
    f".{kind}.{ext}" for kind in ("test", "spec")
    for ext in ("ts", "tsx", "js", "jsx", "mjs", "cjs"))
_JAVA_TEST = re.compile(r"[a-z0-9]Tests?\.java$")


def _is_test_path(path: Path) -> bool:
    """Editar un test no rompe a nadie: es el caso más común y el más inútil de avisar."""
    posix = "/" + path.as_posix().lower()   # "/" delante: `tests/x.py` relativo también
    name = path.name.lower()
    return (any(m in posix for m in _TEST_MARKERS)
            or name.startswith("test_") or name.startswith("test.")
            or name in ("tests.py", "conftest.py")
            or name.endswith(_TEST_SUFFIXES)
            # Java: FooTest.java / FooTests.java, en mayúscula (Latest.java no es un test)
            or bool(_JAVA_TEST.search(path.name)))


def _line_of(path: Path, needle: str) -> int | None:
    """Línea (1-based) donde empieza `needle` en el archivo.

    En PreToolUse el archivo todavía tiene el contenido VIEJO, así que el `old_string`
    del Edit se encuentra tal cual.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    idx = text.find(needle)
    if idx < 0:
        # read_text deja \n; el old_string puede traer \r\n (archivo CRLF)
        idx = text.find(needle.replace("\r\n", "\n"))
    if idx < 0:
        return None
    return text.count("\n", 0, idx) + 1


def _surely_absent(path: Path, needle: str) -> bool:
    """¿Seguro que `needle` no está en el archivo? Solo entonces se calla: con un archivo que
    no es UTF-8 o comillas tipográficas, no se puede saber y mejor avisar."""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if any(q in needle for q in "\u2018\u2019\u201c\u201d"):
        return False
    norm = text.replace("\r\n", "\n")
    return needle.replace("\r\n", "\n") not in norm


def _symbols_at(caps: list, path: Path, line: int | None) -> list:
    """Cápsulas afectadas: la que contiene `line`, o todas las del archivo si no hay línea.

    Con anidamiento (método dentro de clase) gana la más pequeña: es la que se edita.
    """
    target = str(path)
    in_file = [c for c in caps
               if os.path.normcase(c.file_path or "") == os.path.normcase(target)]
    if line is None:
        # Write reemplaza el archivo entero: los símbolos más grandes primero, que son
        # los que arrastran más dependientes.
        in_file.sort(key=lambda c: (c.end_line or 0) - (c.start_line or 0), reverse=True)
        return in_file[:_MAX_SYMBOLS_REVIEWED]
    holding = [c for c in in_file
               if (c.start_line or 0) <= line <= (c.end_line or 0)]
    holding.sort(key=lambda c: (c.end_line or 0) - (c.start_line or 0))
    return holding[:1]


def _load_caps(repo: str) -> list:
    """Cápsulas del repo desde el índice YA persistido. Nunca indexa."""
    from leo_code import engine
    from leo_code.rag.indexer import Indexer

    path = engine.repo_index_path(repo)
    if not path.exists():
        return []
    if path.stat().st_size > _MAX_INDEX_MB * 1024 * 1024:
        return []
    idx = Indexer(hygiene=True)
    idx.load(str(path))
    return engine._repo_caps(idx, repo)


GUARD_MAP_NAME = "guard-map-v1.json.gz"


def guard_map_path(repo: str) -> Path:
    from leo_code import engine
    return engine.repo_index_path(repo).parent / GUARD_MAP_NAME


def _repo_candidates(path: Path, cwd: str) -> list[str]:
    """Repos donde buscar índice, en orden: la raíz git que contiene el archivo editado
    y luego el cwd de la sesión. Una sesión abierta en una carpeta con varios repos dentro
    edita `repos/x/a.py`: el índice es el de `repos/x`, no el de la carpeta (F4)."""
    out, home = [], os.path.normcase(str(Path.home()))
    d = str(path.parent)
    while os.path.dirname(d) != d and os.path.normcase(d) != home:
        if os.path.exists(os.path.join(d, ".git")):
            out.append(d)
            break
        d = os.path.dirname(d)
    if os.path.normcase(cwd) not in map(os.path.normcase, out):
        out.append(cwd)
    return out


def _detached(caps: list) -> dict:
    """Copias con sus propias listas: link_http_edges añade aristas en sitio, y en el
    servidor las cápsulas son las del índice vivo que otros hilos están usando."""
    import copy
    out = {}
    for c in caps:
        d = copy.copy(c)
        d.calls = list(c.calls or ())
        d.properties = dict(c.properties or {})
        if "xlang_calls" in d.properties:
            d.properties["xlang_calls"] = list(d.properties["xlang_calls"])
        out[d.id] = d
    return out


def build_guard_map(caps: list, repo: str, detach: bool = True) -> dict:
    """{"ruta/rel.py:Qual": [[qual, tipo, ruta, línea], ...]}: solo las definiciones con
    algún llamador directo sin test, con la misma regla que el aviso en vivo. detach=False
    cuando las cápsulas son solo de quien llama (el proceso de --build-map): una copia menos."""
    from leo_code.core.boundary import link_http_edges
    from leo_code.core.graphquery import _qual
    from leo_code.core.guardian import Guardian

    by_id = _detached(caps) if detach else {c.id: c for c in caps}
    link_http_edges(by_id)
    guard = Guardian(by_id, repo, copy=detach)
    out: dict[str, list] = {}
    for cap in by_id.values():
        if not guard.gq._is_def(cap) or guard._is_test(cap, guard._root):
            continue
        risky = _risky_callers(guard, cap)
        if risky:
            rows = out.setdefault(f"{_rel(cap.file_path, repo)}:{_qual(cap)}", [])
            for c in risky:   # homónimas en un archivo comparten clave: sin filas repetidas
                row = [_qual(c), c.type, _rel(c.file_path, repo), c.start_line]
                if row not in rows:
                    rows.append(row)
    return out


def write_guard_map(repo: str, caps: list, detach: bool = True) -> Path | None:
    """Calcula y escribe el mapa de forma atómica. None si no hay nada que escribir."""
    import gzip
    if not caps:
        return None
    from leo_code import engine
    data = {"repo": repo, "index_format": engine._INDEX_FORMAT,
            "map": build_guard_map(caps, repo, detach)}
    path = guard_map_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    import threading
    tmp = path.with_suffix(f".tmp{os.getpid()}-{threading.get_ident()}")
    tmp.write_bytes(gzip.compress(json.dumps(data, ensure_ascii=False).encode("utf-8"), 6))
    os.replace(tmp, path)
    return path


def _load_guard_map(repo: str) -> dict | None:
    """El mapa, o None (camino sin mapa) si falta, está roto o es de otro formato de índice:
    las claves salen de las cápsulas, y un formato nuevo puede cambiar cómo se nombran."""
    import gzip
    from leo_code import engine
    try:
        data = json.loads(gzip.decompress(guard_map_path(repo).read_bytes()))
    except (OSError, ValueError, EOFError):
        return None
    if not isinstance(data, dict) or data.get("index_format") != engine._INDEX_FORMAT:
        return None
    gmap = data.get("map")
    return gmap if isinstance(gmap, dict) else None


def _rel(path: str, repo: str | None) -> str:
    """Ruta relativa al repo con `/`, como cita el server MCP; absoluta si no se puede."""
    try:
        return Path(os.path.relpath(path, repo)).as_posix() if repo else path
    except ValueError:                       # otra unidad en Windows
        return path


def _fresh(caps: list, path: Path, index_mtime: float) -> list:
    """Si `path` cambió después de escribirse el índice, sus símbolos se vuelven a parsear
    (un archivo: milisegundos). Con las líneas viejas el hook culpaba al símbolo que ANTES
    estaba en esa línea: el server escribe el índice 3 s después del último cambio, y sin
    server no lo escribe en toda la sesión."""
    try:
        if path.stat().st_mtime <= index_mtime:
            return caps
        from leo_code.core.parser import extract_from_file
        from leo_code.rag.indexer import Indexer
        new = extract_from_file(str(path), Indexer.CODE_EXTENSIONS[path.suffix.lower()])
    except Exception:
        return caps            # no se pudo re-parsear: mejor el índice que nada
    target = os.path.normcase(str(path))
    return [c for c in caps if os.path.normcase(c.file_path or "") != target] + new


def _late(started: float | None) -> bool:
    return started is not None and time.monotonic() - started > _DEADLINE_S


def _report(caps: list, symbols: list, repo: str | None = None,
            started: float | None = None) -> tuple[str, str] | None:
    """(contexto para el agente, línea para el humano), o None si no hay nada que avisar.

    Revisión #14 (16/11): avisa solo si algún llamador DIRECTO (resuelto por definición,
    sin homónimas de otros archivos) no está cubierto por un test. Contar dependientes
    transitivos avisaba en el 72% de las ediciones de leo-code: casi todo acaba en un
    `main` sin test. El total transitivo va como cifra, no como motivo."""
    from leo_code.core.boundary import link_http_edges
    from leo_code.core.graphquery import _qual
    from leo_code.core.guardian import Guardian

    by_id = {c.id: c for c in caps}
    link_http_edges(by_id)   # un fetch del frontend también es un dependiente
    if _late(started):       # el plazo se mira entre las fases caras, no solo antes
        return None
    guard = Guardian(by_id, repo)
    if _late(started):
        return None
    for cap in symbols:
        risky = _risky_callers(guard, cap)
        if not risky:
            continue
        rel, name = _rel(cap.file_path, repo), _qual(cap)
        # Solo la cuenta: `impact` sin el `is_covered` por dependiente de `review` (2,7 frente
        # a 5,0 ms por símbolo), y su nota dice si el recorrido se paró en el límite.
        proof = guard.gq.impact(f"{rel}:{name}")
        total = f"{len(proof.cites)}{'+' if 'stopped at' in proof.note else ''}"
        rows = [[_qual(c), c.type, _rel(c.file_path, repo), c.start_line] for c in risky]
        return _message(name, rel, cap.start_line, rows, total)
    return None


def _risky_callers(guard, cap) -> list:
    """Llamadores directos de `cap` que no son tests ni los alcanza un test, por posición.
    El bloque `if __name__ == "__main__":` no lo ejecuta ningún test: contado, cada `main`
    avisaba (17/11, +17 avisos en leo-code). Es un punto de entrada, no un uso."""
    risky = {c.id: c for c in guard.gq.callers_of_def(cap)
             if not guard._is_test(c, guard._root) and not guard.is_covered(c)
             and not (c.type == "entrypoint" and c.name.endswith(".__main__"))}
    return sorted(risky.values(), key=lambda c: (c.file_path or "", c.start_line or 0))


def _message(name: str, rel: str, line, rows: list, total: str | None) -> tuple[str, str]:
    """(contexto para el agente, línea para el humano). `rows`: [qual, tipo, ruta, línea].
    `total` (dependientes transitivos) solo en vivo: precalcularlo para cada definición
    costaba ~20 s en un repo de 81k símbolos."""
    shown = rows[:_MAX_SYMBOLS_REPORTED]
    rest = len(rows) - len(shown)
    extra = f" ({total} dependent(s) in total)" if total else ""
    lines = [f"leo-mcp: `{name}` ({rel}:{line}) has {len(rows)} direct caller(s) "
             f"with NO test covering them{extra}:"]
    lines += [f"  · {q} ({t}) @ {r}:{ln}" for q, t, r, ln in shown]
    if rest > 0:
        lines.append(f"  · …and {rest} more")
    lines.append("Check those call sites before you change the signature or the behaviour, "
                 "or cover them first. This comes from the static call graph: dependencies "
                 "through WebSockets, queues, subprocesses or string-built dispatch are not "
                 "in it, so this list can be incomplete.")
    human = f"leo: {name} → {len(rows)} direct caller(s) with no test"
    human += f" ({total} dependents)" if total else ""
    return "\n".join(lines), human


def _from_map(gmap: dict, path: Path, line: int | None, repo: str) -> tuple[str, str] | None:
    """Aviso desde el mapa precalculado: parsea SOLO el archivo editado (ms) para saber
    qué definición toca la edición, y busca sus llamadores sin test en el mapa."""
    from leo_code.core.graphquery import _qual
    from leo_code.core.parser import extract_from_file
    from leo_code.rag.indexer import Indexer
    try:
        caps = extract_from_file(str(path), Indexer.CODE_EXTENSIONS[path.suffix.lower()])
    except Exception:
        return None
    for cap in _symbols_at(caps, path, line):
        rel, name = _rel(cap.file_path, repo), _qual(cap)
        rows = gmap.get(f"{rel}:{name}")
        if rows:
            return _message(name, rel, cap.start_line, rows, None)
    return None


def run(payload: dict, started: float) -> dict | None:
    """El JSON a escribir, o None para callar. Sin efectos: así se puede testear directo."""
    if payload.get("tool_name") not in ("Edit", "Write", "MultiEdit"):
        return None
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None
    raw_path = tool_input.get("file_path")
    if not raw_path:
        return None
    path = Path(str(raw_path))
    if not path.is_file():
        return None   # archivo nuevo (Write): nada que romper

    from leo_code.rag.indexer import Indexer
    if path.suffix.lower() not in Indexer.CODE_EXTENSIONS:
        return None

    cwd = os.path.abspath(payload.get("cwd") or ".")
    if os.name == "nt":
        # Windows no distingue mayúsculas: `c:/users/...` es el mismo repo, pero el índice
        # va por la ruta exacta. realpath devuelve la grafía real del disco.
        cwd, path = os.path.realpath(cwd), Path(os.path.realpath(path))
    if os.getenv("LEO_REPO"):   # misma grafía que el servidor: el índice va por la ruta
        env_repo = os.path.abspath(os.environ["LEO_REPO"])
        repos = [os.path.realpath(env_repo) if os.name == "nt" else env_repo]
    else:
        repos = _repo_candidates(path, cwd)
    old = tool_input.get("old_string")
    edits = tool_input.get("edits")
    if old is None and isinstance(edits, list) and edits and isinstance(edits[0], dict):
        old = edits[0].get("old_string")   # MultiEdit: la primera edición dice qué se toca
    if not isinstance(old, str) or not old:
        old = None
    elif _surely_absent(path, old):
        # El Edit va a fallar (texto que no está): avisar del símbolo mayor del archivo,
        # como si fuera un Write, señalaba a otro símbolo.
        _log("info", "old_string not in %s: nothing to check", path)
        return None
    for repo in repos:
        rel = Path(_rel(str(path), repo))
        if rel.is_absolute() or rel.parts[:1] == ("..",):
            continue   # fuera de este repo
        if _is_test_path(rel):
            return None   # un test: nada que romper (ruta en el repo: el repo puede vivir bajo `test/`)
        # F4 (informe de uso 09/12): 660 ediciones sin rastro; no se distinguía «nada que
        # avisar» de «sin índice». Cada edición de código deja una línea a nivel info.
        gmap = _load_guard_map(repo)
        if gmap is not None:
            found = _from_map(gmap, path, _line_of(path, old) if old else None, repo)
            if not found:
                _log("info", "checked %s: no untested callers (map)", rel.as_posix())
            return _output(found) if found else None
        if _index_exists(repo):
            return _from_index(repo, path, old, started)
    _log("info", "no index or guard map for %s (tried %s): run leo-mcp index", path, repos)
    return None


def _log(level: str, msg: str, *args) -> None:
    """Al log de la caché (F6: sin rastro no se distinguía «nada que avisar» de «sin índice»).
    Solo se configura si el nivel lo deja pasar: el hook corre en cada edición."""
    import logging
    want = getattr(logging, os.getenv("LEO_LOG_LEVEL", "INFO").upper(), logging.INFO)
    if getattr(logging, level.upper()) < want:
        return
    try:
        from leo_code import engine
        from leo_code.logging_config import setup_logging
        setup_logging(log_dir=engine._CACHE_DIR / "logs")
        getattr(logging.getLogger("leo.guard_hook"), level)(msg, *args)
    except Exception:
        pass   # el log nunca puede frenar una edición


def _index_exists(repo: str) -> bool:
    from leo_code import engine
    return engine.repo_index_path(repo).exists()


def _output(found: tuple[str, str]) -> dict:
    context, human = found
    _log("info", "warned: %s", human)
    # Sin `permissionDecision`: esto informa, no decide. `systemMessage` es campo
    # universal, en el nivel superior: dentro de hookSpecificOutput no se le muestra a
    # la persona (docs de hooks de Claude Code).
    return {"systemMessage": human,
            "hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "additionalContext": context}}


def _from_index(repo: str, path: Path, old: str | None, started: float) -> dict | None:
    """Camino sin mapa (índice de una versión anterior): carga el índice entero, con tope."""
    if time.monotonic() - started > _DEADLINE_S:
        _log("info", "skipped %s: out of time before loading the index", path)
        return None
    caps = _load_caps(repo)
    if not caps:
        _log("info", "skipped %s: index too big for the hook and no guard map yet", path)
        return None
    from leo_code import engine
    caps = _fresh(caps, path, engine.repo_index_path(repo).stat().st_mtime)

    line = _line_of(path, old) if old else None
    symbols = _symbols_at(caps, path, line)
    if not symbols or time.monotonic() - started > _DEADLINE_S:
        _log("info", "checked %s: %s", path, "no symbol at the edit" if not symbols else "out of time")
        return None
    found = _report(caps, symbols, repo, started)
    if not found:
        _log("info", "checked %s: no untested callers (index)", path)
    return _output(found) if found else None


def read_payload() -> dict:
    """El JSON del hook. Claude Code lo manda en UTF-8; en Windows `sys.stdin` lo
    decodifica como cp1252 y una ruta con tilde llegaba deformada (hook mudo). Se leen
    los bytes."""
    data = sys.stdin.buffer.read().decode("utf-8", "replace")
    return json.loads(data or "{}")


def main(argv: list[str] | None = None) -> int:
    """Entrypoint del hook. Devuelve 0 SIEMPRE: ver la cabecera del módulo."""
    started = time.monotonic()
    if os.getenv("LEO_GUARD_HOOK") == "0":
        return 0
    # stdout es el canal del JSON del hook, y el indexer imprime ("[indexer] loaded: …")
    # al cargar el índice. Claude Code solo interpreta stdout si EMPIEZA por `{`: una línea
    # del indexer delante y el aviso se descarta en silencio. Todo print se desvía a stderr
    # y el JSON se escribe en el stdout real. Mismo reparto que en el server MCP.
    real_stdout, sys.stdout = sys.stdout, sys.stderr
    try:
        out = run(read_payload(), started)
        if out is not None:
            real_stdout.write(json.dumps(out))
    except BaseException as e:   # también SystemExit(2): en Claude Code exit 2 BLOQUEA
        # Un hook roto no puede frenar al agente. A stderr, que Claude Code manda al
        # log de debug sin interpretarlo como decisión.
        print(f"[leo-mcp] guard hook skipped: {type(e).__name__}: {e}", file=sys.stderr)
    finally:
        sys.stdout = real_stdout
    return 0


def build_map_main(repo: str) -> int:
    """`python -m leo_code.guard_hook --build-map <repo>`: el servidor lo lanza como proceso
    hijo para que construir el mapa no sume memoria al suyo. Lee el índice de disco."""
    from leo_code import engine
    from leo_code.rag.indexer import Indexer
    t = time.monotonic()
    path = engine.repo_index_path(repo)
    if not path.exists():
        print(f"no index for {repo}", file=sys.stderr)   # el servidor lo antepone con su prefijo
        return 1
    # Varias sesiones en el mismo repo agendan cada una su mapa, y cada hijo carga el índice
    # entero (~470 MB en django): uno a la vez por repo en todo el equipo, y ninguno si otro
    # ya lo dejó al día.
    lock = guard_map_path(repo).with_suffix(".building")
    if not _take_lock(lock):
        _log("info", "guard map for %s: another process is building it", repo)
        return 0
    try:
        if _map_fresh(repo, path):
            _log("info", "guard map for %s: already up to date", repo)
            return 0
        real_stdout, sys.stdout = sys.stdout, sys.stderr   # el indexer imprime al cargar
        try:
            idx = Indexer(hygiene=True)
            idx.load(str(path))
            caps = engine._repo_caps(idx, repo)
            del idx
            write_guard_map(repo, caps, detach=False)
        finally:
            sys.stdout = real_stdout
    finally:
        _drop_lock(lock)
    _log("info", "guard map for %s: %d symbols in %.1fs", repo, len(caps), time.monotonic() - t)
    return 0


def _token() -> str:
    import threading
    return f"{os.getpid()}-{threading.get_ident()}"


def _take_lock(lock: Path) -> bool:
    """Candado entre procesos con dueño. Uno de más de _BUILD_LOCK_MAX_S es de un proceso que
    murió: se sustituye de forma atómica y gana quien lo lea como suyo después (si dos lo ven
    viejo a la vez, uno se retira)."""
    me = _token()
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, me.encode())
        os.close(fd)
        return True
    except FileExistsError:
        pass
    except OSError:
        return False
    try:
        if time.time() - lock.stat().st_mtime <= _BUILD_LOCK_MAX_S:
            return False
        tmp = lock.with_suffix(f".building{me}")
        tmp.write_text(me, encoding="utf-8")
        os.replace(tmp, lock)
        time.sleep(0.05)   # deja que otro que lo viera viejo a la vez escriba el suyo
        return lock.read_text(encoding="utf-8") == me
    except OSError:
        return False


def _drop_lock(lock: Path) -> None:
    """Solo lo borra su dueño: uno que se quedó el candado por viejo no pierde el suyo."""
    try:
        if lock.read_text(encoding="utf-8") == _token():
            lock.unlink()
    except OSError:
        pass


_BUILD_LOCK_MAX_S = 900   # el servidor da 900 s al hijo: un candado más viejo es de uno muerto


def _map_fresh(repo: str, index_path: Path) -> bool:
    try:
        return guard_map_path(repo).stat().st_mtime >= index_path.stat().st_mtime
    except OSError:
        return False


if __name__ == "__main__":
    if sys.argv[1:2] == ["--build-map"] and len(sys.argv) == 3:
        sys.exit(build_map_main(sys.argv[2]))
    sys.exit(main())
