"""leo-code-core — el MOTOR: indexado estructural + retrieval híbrido + compresión.

Núcleo compartido por los dos productos OSS, SIN dependencias de FastAPI ni del
agente: así `leo-code` (agente) y `leo-code-mcp` (servidor MCP) pueden empaquetarse
por separado dependiendo solo de este core.

API pública:
  - compute_context(repo, query, task_type, budget) -> dict   (KC-RAG: contexto comprimido)
  - _ensure_indexed(repo) / _do_index(repo)                    (indexado persistente)
  - _get_indexer() / _get_vector_store(repo) / _repo_caps()    (acceso al índice)
El cerebro determinista (queries estructurales con prueba) vive en core/graphquery.py.
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import importlib.util
import json
import os
import functools
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _default_cache_dir() -> Path:
    """Caché por usuario, FUERA del repo: el proyecto del usuario no se ensucia."""
    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "leo-mcp" / "cache"
    return Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache") / "leo-mcp"


_CACHE_DIR = Path(os.getenv("LEO_CACHE_DIR") or _default_cache_dir())
_INDEX_PATH = _CACHE_DIR / "kc_index.json.gz"
_REPOS_PATH = _CACHE_DIR / "kc_indexed_repos.json"
_LOCK_PATH = _CACHE_DIR / "kc_index.lock"

_indexer = None
_vector_stores: dict[str, object] = {}
_indexed_repos: set[str] = set()
# RLock, no Lock: la escritura del índice (_write_index) necesita el mismo candado y a
# veces se la llama desde dentro de ensure_structural, que ya lo tiene cogido (flush
# síncrono). Con un Lock simple eso era un deadlock del propio hilo.
_index_lock = threading.RLock()
_save_lock = threading.Lock()       # escrituras del índice en serie (ver _write_index)
_index_executor = ThreadPoolExecutor(max_workers=1)
_bm25_stores: dict[str, object] = {}


_STALE_LOCK_SECONDS = 120  # ningun build/sync real tarda esto — si el lock ya
                            # existia mas viejo que esto, es de un proceso muerto.


def _acquire_file_lock(timeout: int = 30) -> bool:
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    start = time.time()
    while True:
        try:
            _LOCK_PATH.mkdir()
            return True
        except FileExistsError:
            try:
                if time.time() - _LOCK_PATH.stat().st_mtime > _STALE_LOCK_SECONDS:
                    _LOCK_PATH.rmdir()  # lock huerfano de un proceso que murio sin liberarlo
                    continue
            except OSError:
                pass
            if time.time() - start > timeout:
                return False
            time.sleep(0.1)


def _release_file_lock():
    try:
        _LOCK_PATH.rmdir()
    except (FileNotFoundError, OSError):
        pass


def _load_indexed_repos():
    global _indexed_repos
    if _REPOS_PATH.exists():
        try:
            _indexed_repos = set(json.loads(_REPOS_PATH.read_text(encoding="utf-8")))
        except Exception:
            _indexed_repos = set()


def _save_indexed_repos():
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _REPOS_PATH.write_text(json.dumps(sorted(_indexed_repos)), encoding="utf-8")


def _get_indexer():
    global _indexer
    if _indexer is None:
        from leo_code.rag.indexer import Indexer
        _indexer = Indexer(hygiene=True, max_file_kb=int(os.getenv("LEO_MAX_FILE_KB", "512")))
    return _indexer


_vs_lock = threading.Lock()


# Recall semántico = extra opcional (`leo-mcp[semantic]`: sentence-transformers +
# qdrant, ~2 GB con torch). Sin él el retrieval es exact + BM25 + scorer estructural
# y `graph` no cambia. Solo con LEO_SEMANTIC=1, aunque esté instalado: torch + MiniLM son
# ~400 MB más por proceso (F1, informe de uso 09/12), y cada sesión de Claude lanza el suyo.
SEMANTIC = (os.getenv("LEO_SEMANTIC", "0") == "1"
            and all(importlib.util.find_spec(m) for m in ("sentence_transformers", "qdrant_client")))


class _NoVectorStore:
    """Vector store nulo: la semántica no está instalada o está apagada."""
    def add(self, capsules):
        pass

    def search(self, query, top_k=50):
        return []

    def count(self):
        return 0


_NO_VECTOR_STORE = _NoVectorStore()


class _SafeVectorStore:
    """La semántica es un extra: si qdrant falla (p. ej. una colección escrita por otra
    versión del cliente) se avisa una vez por stderr y el repo sigue sin ella, con
    exacto + BM25. Antes el error de qdrant tumbaba get_context entero."""

    def __init__(self, vs):
        self._vs = vs

    def _call(self, name, *a, **k):
        try:
            return getattr(self._vs, name)(*a, **k)
        except Exception as e:
            if self._vs is not _NO_VECTOR_STORE:
                print(f"[leo-mcp] semantic recall off for this repo: {type(e).__name__}: "
                      f"{str(e)[:200]}", file=sys.stderr)
                self._vs = _NO_VECTOR_STORE
            return getattr(_NO_VECTOR_STORE, name)(*a, **k)

    def add(self, capsules):
        return self._call("add", capsules)

    def search(self, query, top_k=50):
        return self._call("search", query, top_k=top_k)

    def count(self):
        return self._call("count")


def _get_vector_store(repo_path: str):
    if not SEMANTIC:
        return _NO_VECTOR_STORE
    # Doble check con lock: dos threads (warmup MCP + primera tool) creaban DOS
    # clientes qdrant sobre el mismo storage → el segundo se queda bloqueado para
    # siempre en el file lock de qdrant-local (get_context colgado >3 min).
    if repo_path not in _vector_stores:
        with _vs_lock:
            if repo_path not in _vector_stores:
                from leo_code.rag.vector_store import VectorStore
                # Hash ESTABLE (no hash() salteado por proceso): mismo repo → misma colección
                # en disco entre reinicios → los embeddings se reusan en vez de re-embeber
                # las ~1400 cápsulas en cada arranque del server/MCP.
                stable = hashlib.md5(repo_path.encode("utf-8")).hexdigest()[:8]
                _vector_stores[repo_path] = _SafeVectorStore(VectorStore(
                    collection_name=f"leo_mcp_{stable}",
                    path=os.environ.get("LEO_QDRANT_PATH") or str(_CACHE_DIR / "qdrant"),
                    # El hash estable YA identifica el repo; el aislamiento entre
                    # procesos concurrentes lo da LEO_QDRANT_PATH (por directorio),
                    # no un sufijo de PID en el nombre de coleccion — con PID cada
                    # reinicio/subproceso pierde los embeddings ya calculados.
                    use_process_id=False,
                ))
    return _vector_stores[repo_path]


def _in_repo(file_path: str, repo_path: str, prefix: str) -> bool:
    """¿`file_path` cuelga de `repo_path`? (`prefix` = repo_path + separador).

    Camino rápido primero: las cápsulas nacen de rutas ya absolutas (build/sync reciben
    el repo por abspath), así que el `startswith` acierta sin normalizar. El abspath
    —que era el 87% del coste de filtrar: 172 ms de 199 con 300k símbolos— se reserva
    para las que NO casan, que son las de otros repos y normalmente ninguna.
    """
    if file_path.startswith(prefix):
        return True
    ap = os.path.abspath(file_path)
    return ap.startswith(prefix) or ap == repo_path


def _repo_caps(idx, repo_path: str) -> list:
    """Devuelve solo las capsulas del repo especificado del indexer global."""
    prefix = repo_path + os.sep
    return [v for v in idx.get_capsules().values() if _in_repo(v.file_path, repo_path, prefix)]


_structural_at: dict[str, float] = {}  # repo -> monotonic del último load/build/sync
_generation: dict[str, int] = {}       # repo -> sube cuando cambian sus cápsulas (clave de caché)
_SAVE_DEBOUNCE_S = 3.0  # espera tras el último cambio antes de escribir el índice a disco
_save_timers: dict[str, tuple] = {}   # repo -> (Timer, ruta fijada al agendar)
# Mapa del guard_hook (llamadores sin test por definición): ~9 s de CPU a 81k símbolos, así
# que se rehace en un hilo y como mucho cada _GUARD_MAP_EVERY_S. Un mapa algo viejo solo
# pierde llamadores añadidos en esos minutos; el archivo editado se parsea siempre al día.
_GUARD_MAP_EVERY_S = float(os.getenv("LEO_GUARD_MAP_EVERY_S", "300"))
_guard_maps: dict[str, tuple] = {}    # repo -> (monotonic del último mapa hecho, Timer pendiente | True en curso)
_guard_map_again: set[str] = set()     # repos con un cambio llegado mientras su mapa se hacía
_guard_map_lock = threading.Lock()
_synced_at: dict[str, float] = {}   # repo -> reloj de pared del último sync (marca de `since_mtime`)

_RESYNC_S = 5.0    # intervalo MÍNIMO entre re-walks del repo
_MAX_STALE_S = 60.0  # intervalo MÁXIMO sin re-walk aunque el watcher no haya visto nada:
                     # red de seguridad si el FS no entrega eventos (montajes de red, algunos
                     # contenedores). Un índice desactualizado en silencio sería peor que el walk.
# Escotilla: LEO_WATCH=0 desactiva el watcher y deja el re-walk de siempre.
_WATCH = os.getenv("LEO_WATCH", "1") != "0"


# Techo medido (Windows, 2026-09-26): con 300k símbolos una edición cuesta ~2 s en
# reconstruir el grafo del repo (link_http_edges + GraphQuery, ambos O(total)) y el
# índice ocupa ~250 MB en RAM. Por encima de esto el producto sigue siendo correcto pero
# se nota, y callarlo sería vender lo que no es: se avisa una vez por repo.
_SYMBOL_WARN = 250_000
_warned_big: set[str] = set()


def _warn_if_huge(repo: str, n: int) -> None:
    if n >= _SYMBOL_WARN and repo not in _warned_big:
        _warned_big.add(repo)
        print(f"[leo-mcp] {n:,} symbols indexed in {repo}: queries stay fast, but "
              f"rebuilding the graph after each edit takes ~{n / 150_000:.0f}s at this size "
              f"and the index needs ~{n * 0.85 / 1000:.0f} MB of RAM.", file=sys.stderr)


# Sube cuando cambia lo que el parser extrae (nuevas cápsulas, nuevas aristas): el índice
# en disco se re-parsea solo por mtime, así que sin esto una caché vieja seguiría sirviendo
# símbolos del parser anterior para siempre (p.ej. sin arrow functions ni atributos de clase).
_INDEX_FORMAT = 19   # 19: firma Python real (*args, **kwargs, `->` solo si está anotado); 18: parser genérico (llamadas propias de clase, imports, lambdas finales, Julia/Ruby) y `own_forms` de clases Python; 17: `shadow` (variable local que tapa a una def del archivo); 16: métodos bajo `if TYPE_CHECKING` marcados (15: TS export decorado, ASI, ids)


def repo_index_path(repo: str) -> Path:
    """Índice estructural de UN repo en la caché de usuario (varios proyectos abiertos
    a la vez no se pisan: cada server guarda solo su repo)."""
    h = hashlib.md5(repo.encode("utf-8")).hexdigest()[:8]
    return _CACHE_DIR / "repos" / f"{Path(repo).name}-{h}" / f"index-v{_INDEX_FORMAT}.json.gz"


try:
    _CACHE_MAX_AGE_DAYS = float(os.getenv("LEO_CACHE_MAX_AGE_DAYS", "60"))
except ValueError:   # un valor roto no puede tumbar el import (ni el hook, que importa engine)
    _CACHE_MAX_AGE_DAYS = 60.0
_INDEX_FILE = re.compile(r"index(?:-v(\d+))?\.json\.gz$")
_REPO_DIR = re.compile(r".+-[0-9a-f]{8}")   # nombre que da repo_index_path
_LAST_USED = "last-used"   # se toca al CARGAR: el mtime del índice marca el sync y no se toca
_TMP_MAX_AGE_S = 3600     # un .tmp más viejo no es de una escritura en curso (tardan segundos)


_ORIGIN = "origin"   # ruta del repo del que sale el índice: el barrido mira si sigue existiendo


def _note_origin(index_dir: Path, repo: str) -> None:
    try:
        f = index_dir / _ORIGIN
        if not f.exists():
            f.write_text(repo, encoding="utf-8")
    except OSError:
        pass   # caché: sin la nota, la carpeta solo se barre por antigüedad


def _origin_gone(d: Path) -> bool:
    """¿Ya no existe el repo del que salió este índice? (F5: copias y worktrees borrados
    esperaban 60 días). Sin nota, la ruta guardada en el mapa del hook (índices de antes)."""
    try:
        repo = (d / _ORIGIN).read_text(encoding="utf-8").strip()
    except OSError:
        try:
            import gzip
            gm = next(d.glob("guard-map*.json.gz"), None)
            repo = json.loads(gzip.decompress(gm.read_bytes())).get("repo", "") if gm else ""
        except (OSError, ValueError, EOFError, AttributeError):
            repo = ""
    # Solo si la carpeta que lo contiene sigue ahí: una unidad de red o un USB desmontados, o
    # WSL apagado, no son un repo borrado (sería caché perdida, pero sin motivo).
    return (bool(repo) and os.path.isabs(repo) and not os.path.exists(repo)
            and os.path.isdir(os.path.dirname(repo)))


def prune_cache(now: float | None = None) -> tuple[int, int]:
    """Barre la caché de índices (informe de uso 2026-12-09, F5: nada se borraba nunca; en
    un equipo de desarrollo, 170 de 182 MB eran formatos viejos). En cada carpeta de repo
    borra los índices de formatos ANTERIORES al actual (uno posterior puede ser de otra
    versión instalada a la vez) y, si nada en ella se tocó en _CACHE_MAX_AGE_DAYS, la carpeta
    entera: copias, worktrees y temporales borrados no avisan. También la de un repo que ya
    no existe en disco (nota `origin`), sin esperar al plazo. Es caché: se rehace sola.
    Devuelve (archivos, carpetas) borrados."""
    import shutil
    root = _CACHE_DIR / "repos"
    now = time.time() if now is None else now
    files = dirs = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0, 0
    for d in entries:
        try:
            if d.is_symlink() or not d.is_dir() or not _REPO_DIR.fullmatch(d.name):
                continue
            children = list(d.iterdir())
            if not children:
                d.rmdir()   # vacía (rmdir no borra nada más): la dejaba el barrido de formatos
                dirs += 1   # viejos y luego ya no la reconocía; se acumulaban por cientos
                continue
            if not any(_INDEX_FILE.fullmatch(c.name) or c.name.startswith("guard-map")
                       or c.name in (_LAST_USED, _ORIGIN) for c in children):
                continue   # no es una carpeta de índice de leo-mcp: no se toca
            newest = max((c.stat().st_mtime for c in children), default=d.stat().st_mtime)
            gone = _origin_gone(d)
            if gone or (_CACHE_MAX_AGE_DAYS > 0 and now - newest > _CACHE_MAX_AGE_DAYS * 86400):
                shutil.rmtree(d)
                dirs += 1
                continue
            for c in children:
                m = _INDEX_FILE.fullmatch(c.name)
                try:   # uno que otro proceso renombra o borra entre listar y mirar no corta el resto
                    if (m and int(m.group(1) or 0) < _INDEX_FORMAT) or (
                            ".tmp" in c.name and now - c.stat().st_mtime > _TMP_MAX_AGE_S):
                        c.unlink()   # .tmp: escritura cortada (cliente que mata el servidor a medias)
                        files += 1
                except OSError:
                    continue
            rest = {c.name for c in d.iterdir()}
            if not rest or rest <= {_ORIGIN, _LAST_USED}:   # sin índice ni mapa: nada que guardar
                shutil.rmtree(d)
                dirs += 1
        except OSError:
            continue   # otro proceso escribiendo o borrando a la vez: ya se barrerá
    return files, dirs


def generation(repo: str) -> int:
    return _generation.get(repo, 0)


def _write_index(repo: str, path: Path, timer: bool = False) -> None:
    """Escribe el índice de `repo` en `path`. _index_lock solo para tomar la instantánea:
    `sync` sustituye cápsulas, no las modifica, así que serializarla fuera es seguro, y en
    django retener el lock durante la escritura (~2,4 s) bloqueaba la llamada siguiente.
    _save_lock mantiene el orden: una instantánea vieja no pisa a una nueva, y comparten
    el `.tmp<pid>`. Se toma sin esperar: ensure_structural puede llegar aquí con
    _index_lock cogido y esperar teniéndolo interbloqueaba con un temporizador.

    La ruta se fija al AGENDAR, no aquí: entre el cambio y la escritura diferida la
    caché puede haber cambiado de sitio (tests que la mueven, LEO_CACHE_DIR), y un
    flush tardío escribiría en la caché equivocada.

    timer=True: la llama el temporizador, que solo escribe si sigue siendo el agendado
    (un flush pudo adelantarse y escribirlo ya, o un cambio posterior reagendarlo)."""
    while True:
        with _index_lock:
            if timer and (_save_timers.get(repo) or (None,))[0] is not threading.current_thread():
                return
            if _save_lock.acquire(blocking=False):
                _save_timers.pop(repo, None)
                idx = _get_indexer()
                prefix = repo + os.sep
                items = [c for c in idx.get_capsules().values() if _in_repo(c.file_path, repo, prefix)]
                break
        time.sleep(0.01)
    try:
        if items:   # si no, nada de este repo que cachear (repo vacío, o ya purgado)
            path.parent.mkdir(parents=True, exist_ok=True)
            idx.save(str(path), items=items)
            _note_origin(path.parent, repo)
            if timer:   # escritura diferida = servidor vivo: el mapa del hook, en su hilo
                schedule_guard_map(repo)
    except Exception as e:   # el índice en disco es una CACHÉ: fallar al escribirla
        print(f"[leo-mcp] could not write the index cache: {e}", file=sys.stderr)
    finally:
        _save_lock.release()


def _schedule_save(repo: str) -> None:
    """Agenda la escritura del índice en _SAVE_DEBOUNCE_S, reiniciando el reloj si
    llegan más cambios.

    Por qué diferirla: `save()` reescribe el índice COMPLETO comprimido, y eso son
    3 s a 100k símbolos y 9 s a 300k (medido) — se pagaban DENTRO de la llamada al
    tool tras cada edición de un archivo. El disco es solo una caché: si el proceso
    muere antes de escribir, el arranque siguiente carga el índice viejo y el sync
    por mtime re-parsea lo que cambió. Se pierde tiempo de indexado, nunca datos.
    """
    path = repo_index_path(repo)
    if not _SAVE_DEBOUNCE_S:
        _write_index(repo, path)   # 0 = escritura síncrona (tests, CLI de un solo tiro)
        return
    old = _save_timers.get(repo)
    if old is not None:
        old[0].cancel()
    t = threading.Timer(_SAVE_DEBOUNCE_S, _write_index, args=(repo, path, True))
    t.daemon = True     # el cliente MCP mata el server sin avisar: no bloquear la salida
    t.name = f"leo-save:{Path(repo).name}"
    _save_timers[repo] = (t, path)
    t.start()


def schedule_guard_map(repo: str) -> None:
    """Agenda rehacer el mapa del guard_hook: ya si nunca se hizo en este proceso, si no al
    cumplirse _GUARD_MAP_EVERY_S del anterior. Uno pendiente por repo; nunca dos a la vez."""
    with _guard_map_lock:
        last, pending = _guard_maps.get(repo, (None, None))
        if pending is True:     # construyéndose: otro al acabar, que este no ve el cambio
            _guard_map_again.add(repo)
            return
        if pending is not None:
            return
        wait = 0.0 if last is None else max(0.0, last + _GUARD_MAP_EVERY_S - time.monotonic())
        t = threading.Timer(wait, _build_guard_map, args=(repo,))
        t.daemon = True
        t.name = f"leo-guard-map:{Path(repo).name}"
        _guard_maps[repo] = (last, t)
        t.start()


def ensure_guard_map(repo: str) -> None:
    """Servidor recién arrancado con índice de disco y sin ediciones: sin esto el mapa no se
    haría nunca. Lo agenda si falta o es más viejo que el índice."""
    from leo_code.guard_hook import guard_map_path
    idx_path, map_path = repo_index_path(repo), guard_map_path(repo)
    try:   # sin índice en disco aún (build en frío, escritura diferida): esa escritura lo agenda
        idx_mtime = idx_path.stat().st_mtime
        stale = not map_path.exists() or map_path.stat().st_mtime < idx_mtime
    except OSError:
        return
    if stale:
        schedule_guard_map(repo)


def _build_guard_map(repo: str) -> None:
    """En un proceso HIJO que lee el índice ya escrito en disco: dentro del servidor, copias
    de las cápsulas + Guardian subían el pico de django de 476 a 619 MB (gate (f) de la
    auditoría, ≤500 MB) y los ~9 s de CPU competían por el GIL con las tools."""
    import logging
    import subprocess
    log = logging.getLogger("leo.engine")
    with _guard_map_lock:   # en curso: schedule_guard_map no agenda otro hasta que acabe
        _guard_maps[repo] = (_guard_maps.get(repo, (None, None))[0], True)
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                "stderr": subprocess.PIPE, "text": True, "timeout": 900,
                "env": {**os.environ, "LEO_CACHE_DIR": str(_CACHE_DIR)}}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        out = subprocess.run([sys.executable, "-P", "-m", "leo_code.guard_hook", "--build-map", repo], **kw)
        if out.returncode:
            raise RuntimeError((out.stderr or "").strip()[-300:] or f"exit {out.returncode}")
    except Exception as e:   # caché: un fallo deja el hook en su camino sin mapa
        print(f"[leo-mcp] could not write the guard map: {e}", file=sys.stderr)
        log.warning("guard map for %s failed: %s", repo, e)
    finally:   # el intervalo cuenta desde que ACABA: un mapa lento no se solapa con el siguiente
        with _guard_map_lock:
            _guard_maps[repo] = (time.monotonic(), None)
            again = repo in _guard_map_again
            _guard_map_again.discard(repo)
        if again:
            schedule_guard_map(repo)


def flush_index(repo: str | None = None) -> None:
    """Escribe ya lo que estuviera pendiente (salida del proceso, fin de un comando)."""
    for r in ([repo] if repo else list(_save_timers)):
        pending = _save_timers.get(r)
        if pending is not None:
            pending[0].cancel()
            _write_index(r, pending[1])
    # una escritura diferida que ya empezó tiene el lock: esperarla. Si no, el proceso sale
    # con el hilo daemon a medias y el índice no llega a disco (medido en django)
    with _save_lock:
        pass


atexit.register(flush_index)


def ensure_structural(repo: str) -> dict | None:
    """Índice estructural (AST, sin embeddings) de `repo` listo y al día: lo único que
    necesitan `graph` y el retrieval estructural.

    1ª vez: build completo y se persiste. Arranques siguientes: load + sync incremental
    (solo lo cambiado). Durante la sesión, para que las ediciones del agente se vean en
    el grafo: si hay watcher de FS, se re-sincroniza SOLO cuando el watcher vio un cambio
    real (coste 0 si no lo hubo; el walk de descubrimiento cuesta 1-2 s en un repo de
    20.000 archivos), con un walk de seguridad cada _MAX_STALE_S por si el FS no entrega
    eventos. Sin watcher, re-walk acotado a _RESYNC_S como siempre.
    Devuelve {action, seconds, capsules, by_language} si cargó o cambió algo; None si
    ya estaba fresco.
    """
    with _index_lock:
        last = _structural_at.get(repo)
        idx = _get_indexer()
        watching = idx.watch(repo) if _WATCH else False
        paths = None   # rutas que vio el watcher; None = walk completo
        if last is not None:
            elapsed = time.monotonic() - last
            if watching:
                # Con watcher, mirar lo que vio es gratis: sin esperar _RESYNC_S. Antes, un
                # agente que editaba y consultaba enseguida leía el grafo anterior durante
                # 5 s (función renombrada "no está en el grafo", la borrada aún "definida").
                dirty, seen = idx.take_changes(repo)
                if elapsed < _MAX_STALE_S:
                    if not dirty:
                        return None
                    paths = seen
            elif elapsed < _RESYNC_S:
                return None
        path = repo_index_path(repo)
        t0 = time.perf_counter()
        action = "sync"
        if last is None and path.exists():
            try:
                idx.load(str(path), merge=True)
                action = "load"
                try:   # uso sin cambios: que el barrido de la caché no la dé por abandonada
                    (path.parent / _LAST_USED).touch()
                    _note_origin(path.parent, repo)
                except OSError:
                    pass
            except Exception:
                path.unlink(missing_ok=True)  # caché corrupta → rebuild
        # Marca de "desde cuándo mirar": la del sync anterior de ESTA sesión, y si no
        # hay, el mtime del índice en disco. No se puede leer el mtime del archivo cada
        # vez porque ahora la escritura va diferida y esa marca se quedaría congelada.
        # Se toma ANTES de parsear: un archivo tocado durante el parseo entra al próximo.
        now = time.time()
        since = _synced_at.get(repo)
        # Ya en memoria (last) → sync aunque el índice aún no esté en disco: la escritura
        # va diferida y, si se miraba solo el disco, cada edición reconstruía el repo entero.
        if last is not None or path.exists():
            s = idx.sync(repo, since_mtime=since if since is not None else path.stat().st_mtime,
                         paths=paths)
            changed = bool(s["reparsed_capsules"] or s["removed"])
        else:
            idx.build(repo)
            action, changed = "build", True
        _synced_at[repo] = now
        if changed:
            _schedule_save(repo)
        if changed or last is None:
            _generation[repo] = _generation.get(repo, 0) + 1
        _structural_at[repo] = time.monotonic()
        if last is not None and not changed:
            return None
        caps = _repo_caps(idx, repo)
        _warn_if_huge(repo, len(caps))
        return {"action": action, "seconds": round(time.perf_counter() - t0, 2),
                "capsules": len(caps), "by_language": dict(Counter(c.language for c in caps).most_common())}


async def _ensure_indexed(repo_path: str):
    global _indexed_repos
    repo = os.path.abspath(repo_path)
    with _index_lock:
        if repo in _indexed_repos:
            return
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_index_executor, _do_index, repo)


def _index_once(repo: str, languages: list[str] | None, verbose: bool) -> int:
    """Indexa `repo` reusando lo que ya haya en disco/memoria cuando se pueda:
    - cache en disco fresco + vector store ya poblado -> no hace nada.
    - cache en disco pero obsoleto -> sync incremental (solo lo cambiado).
    - sin cache -> build() completo (primera vez).
    Devuelve el conteo de capsulas del repo tras indexar."""
    from leo_code.rag.indexer.staleness import is_cache_stale
    idx = _get_indexer()
    langs = languages or ["python", "text"]
    vs = _get_vector_store(repo)
    already = repo in _indexed_repos and _INDEX_PATH.exists()

    if already and not is_cache_stale(_INDEX_PATH, repo) and vs.count() > 0:
        return len(_repo_caps(idx, repo))

    if already:
        stats = idx.sync(repo, since_mtime=_INDEX_PATH.stat().st_mtime, languages=langs)
        delta = stats.get("capsules") or []
        if delta:
            vs.add(delta)
        return len(_repo_caps(idx, repo))

    count = idx.build(repo, languages=langs, verbose=verbose)
    vs.add(_repo_caps(idx, repo))
    return count


def _do_index(repo: str, languages: list[str] | None = None, verbose: bool = False) -> int:
    """Ejecuta la indexación (bloqueante). Se llama desde run_in_executor o /index."""
    global _indexed_repos
    if _acquire_file_lock():
        try:
            _load_index_from_disk()
            count = _index_once(repo, languages, verbose)
            _indexed_repos.add(repo)
            _save_index_to_disk()
            _save_indexed_repos()
            return count
        finally:
            _release_file_lock()
    # Fallback without lock
    count = _index_once(repo, languages, verbose)
    with _index_lock:
        _indexed_repos.add(repo)
    return count


def _load_index_from_disk():
    global _indexed_repos
    if _INDEX_PATH.exists():
        idx = _get_indexer()
        idx.load(str(_INDEX_PATH))
        _load_indexed_repos()


def _save_index_to_disk():
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    idx = _get_indexer()
    idx.save(str(_INDEX_PATH))


def _cache_context_result(key: str, result: dict):
    try:
        from leo_code.core.cache import cache_result
        cache_result(key, result, ttl=60)
    except Exception:
        pass


def _invalidate_cache():
    try:
        from leo_code.core.cache import clear_cache
        clear_cache("query:*")
    except Exception:
        pass


# Palabras funcionales de 2-3 letras (EN/ES): no son señal. "cv", "db", "api", "get" sí lo son.
_SHORT_MAX_FILES = 2   # una sigla que aparece en 3+ archivos no señala nada concreto
_SHORT_STOP = {"the", "and", "for", "how", "why", "who", "are", "was", "its", "out", "our",
               "you", "all", "can", "but", "not", "has", "had", "did", "any", "may", "one",
               "del", "las", "los", "que", "por", "con", "una", "uno", "sus", "sin", "mas",
               "muy", "hay", "ser", "est", "este", "esta", "como", "dos",
               "is", "in", "to", "of", "on", "at", "by", "an", "as", "be", "do", "if", "it",
               "or", "so", "up", "we", "my", "me", "us", "no",
               "es", "en", "el", "la", "lo", "de", "se", "su", "un", "al", "si", "ya", "mi",
               "tu", "te", "le", "ni", "yo"}


def discriminant_short_words(short_words: set[str], caps: dict) -> set[str]:
    """Siglas que DE VERDAD señalan un archivo: la sigla debe estar en el NOMBRE del archivo.

    Medido en NEXUS: por partes de nombre de símbolo, "cv" casa con 5 archivos y "run" con 3
    —la cardinalidad no los separa—, pero por stem de archivo "cv" → cv_morpher.py y
    "run"/"tab"/"job" → ninguno. Sin este filtro, "run" arrastraba alembic/env.py al frente
    con la prioridad máxima de specific_match.
    """
    if not short_words:
        return set()
    stems: dict[str, set] = {}
    for fp in {c.file_path for c in caps.values()}:   # por archivo, no por símbolo
        stem, parts = _stem_parts(fp)
        for w in short_words & parts:
            stems.setdefault(w, set()).add(stem)
    return {w for w in short_words if 0 < len(stems.get(w, ())) <= _SHORT_MAX_FILES}


@functools.lru_cache(maxsize=16384)
def _stem_parts(file_path: str | None) -> tuple[str, frozenset]:
    """(stem en minúsculas, sus partes): con caché. Path(...).stem en cada símbolo de cada
    consulta eran ~300k llamadas y la mitad del tiempo de get_context en django."""
    stem = Path(file_path or "").stem.lower()
    return stem, frozenset(re.split(r"[_\-.]", stem))


@functools.lru_cache(maxsize=16384)
def _stem(file_path: str | None) -> str:
    return Path(file_path or "").stem


@functools.lru_cache(maxsize=65536)
def _name_parts(name: str) -> frozenset[str]:
    """Partes de un símbolo: snake_case y camelCase ('CVMorpher' → {cv, morpher})."""
    out = set()
    for chunk in re.split(r"[_\-.]", name or ""):
        out.update(p.lower() for p in re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z]*|[a-z]+|\d+", chunk))
    return frozenset(out)


# Sin cuerpo que mostrar: imports, cabeceras de archivo y campos de dataclass.
_NO_BODY = frozenset({"module", "file_header", "attribute"})


def _demoted(c, query_parts: set[str]) -> int:
    """1 = al final del contexto: tests (salvo que la pregunta hable de tests) y símbolos
    sin cuerpo. Medido en nl_retrieval_bench: abrían 4 de cada 10 respuestas."""
    if c.type in _NO_BODY:
        return 1
    is_test = c.type == "test" or "tests" in Path(c.file_path or "").parts
    return int(is_test and "test" not in query_parts)


def _written_identifier(bare: str, query: str) -> bool:
    """La pregunta contiene `bare` escrito como identificador: entre comillas invertidas, o
    tal cual con forma de código (`_` interno o camelCase: `BM25Index`, `HTTPServer`; no `HTTP` ni `Command`), no como
    palabra corriente."""
    if f"`{bare}`" in query:
        return True
    looks_code = "_" in bare.strip("_") or re.search(r"[a-z0-9][A-Z]|[A-Z]{2}[a-z]", bare)
    return bool(looks_code and re.search(rf"(?<!\w){re.escape(bare)}(?!\w)", query))


def _get_bm25(repo: str, caps: dict) -> object:
    # Clave = generación del índice estructural: tras un resync (el agente editó código)
    # BM25 se reconstruye; antes se quedaba con los símbolos del arranque.
    gen = generation(repo)
    hit = _bm25_stores.get(repo)
    if hit is None or hit[0] != gen:
        from leo_code.rag.bm25 import BM25Index
        index = BM25Index()
        index.add(list(caps.values()))
        _bm25_stores[repo] = (gen, index)  # solo tras construirse: un add colgado/fallido no deja un índice vacío
    return _bm25_stores[repo][1]


def _query_terms(query: str, caps: dict) -> tuple[set[str], set[str], set[str]]:
    """(palabras ≥4, partes de código, siglas discriminantes) de la pregunta."""
    from leo_code.rag.bm25 import _STOP, code_tokens
    # Sin palabras de pregunta: "where" casaba con GraphQuery.where y "does"/"what" con todo.
    query_words = set(re.findall(r"\w{4,}", query.lower())) - _STOP
    query_parts = set(code_tokens(query))
    # Siglas y palabras cortas ("CV", "db", "ws"): el corte en 4 las tiraba y "How does CV
    # tailoring work?" no casaba con cv_morpher.py (medido en NEXUS: el contexto lo lideraba
    # pdf_factory, código muerto). Solo cuentan como PARTE completa de un nombre/stem, nunca
    # como subcadena, para no reintroducir ruido.
    # Palabra ENTERA de 2-3 letras (o parte entera de un identificador: «cv_tools» → «cv»):
    # sin los bordes, «settings» daba «set», «where» «re» y «model» «mod» (medido en django:
    # traían set_option.py, contains_re_named_group.py y test_mod.py con prioridad máxima).
    short_words = {w for w in re.findall(r"(?<![a-z0-9])[a-z0-9]{2,3}(?![a-z0-9])", query.lower())
                   if w not in _SHORT_STOP}
    # ...y solo si DISCRIMINAN: "cv" señala un archivo (cv_morpher.py), pero "run" o "tab"
    # aparecen en medio repo y, con la prioridad máxima de specific_match, arrastraban
    # archivos irrelevantes (medido en NEXUS: la pregunta del Mentor abría con alembic/env.py).
    short_words = discriminant_short_words(short_words, caps)
    # Expandir: "retrieve_subgraph" → {"retrieve_subgraph", "retrieve", "subgraph"}
    query_words = query_words | {
        part for w in query_words for part in w.split("_") if len(part) >= 4
    }
    return query_words, query_parts, short_words


# El lookbehind hace que solo se empiece al principio de la palabra: sin él era cuadrático
# (una palabra de 100k caracteres pegada en la pregunta tardaba 158 s).
_PATH_TOKEN = re.compile(r"(?<![\w.\-:~])(?:[\w.\-:~]*(?:[/\\][\w.\-]+)+[/\\]?|[\w.\-]+[/\\])")


def written_paths(query: str, files: set[str], repo: str = "") -> tuple[set[str], set[str], str]:
    """Rutas escritas en la pregunta resueltas contra `files` (rutas relativas, minúsculas, «/»).

    Devuelve (archivos, directorios, pregunta sin las rutas resueltas). Una ruta casa entera o
    como sufijo por componentes («migrations/base.py» → tests/migrations/base.py), con o sin
    extensión, con «\\» o absoluta bajo `repo`; si alguna casa entera, solo esa. Lo que no
    resuelve («and/or», un archivo que no existe) se queda en la pregunta, como antes.
    """
    root = os.path.abspath(repo).lower().replace("\\", "/").rstrip("/") + "/" if repo else None
    found: set[str] = set()
    dirs: set[str] = set()
    all_dirs: set[str] | None = None
    rest = query
    for m in _PATH_TOKEN.finditer(query):
        tok = m.group(0)
        t = tok.replace("\\", "/").lower().rstrip(".:")
        if root and t.startswith(root):
            t = t[len(root):]
        while t.startswith("./"):
            t = t[2:]
        t = t.strip("/")
        if not t:
            continue
        hit = {f for f in files if t in (f, f.rsplit(".", 1)[0])}
        hit = hit or {f for f in files
                      if f.endswith("/" + t) or f.rsplit(".", 1)[0].endswith("/" + t)}
        if hit:
            found |= hit
        else:
            if all_dirs is None:
                all_dirs = {"/".join(f.split("/")[:i]) for f in files
                            for i in range(1, f.count("/") + 1)}
            dhit = {t} & all_dirs or {d for d in all_dirs if d.endswith("/" + t)}
            if not dhit:
                continue
            dirs |= dhit
        rest = rest.replace(tok, " ")
    return found, dirs, rest


def compute_context(repo: str, query: str, task_type_in: str = "auto",
                    budget_tokens_in: int = 0, self_sufficient: bool = False) -> dict:
    """Retrieval híbrido (exact + Qdrant + BM25 + scorer → RRF) + compress.

    Núcleo compartido por el endpoint HTTP /context y el servidor MCP (stdio).
    El repo debe estar ya indexado (`await _ensure_indexed(repo)`) antes de llamar.
    Devuelve {context, tokens, task_type, capsules_total}.

    self_sufficient (vía MCP): contexto con cuerpos completos y presupuesto ×4 —
    el cliente genérico no tiene tools de seguimiento y si le falta algo relee
    archivos enteros (doble coste medido en benchmark).
    """
    idx = _get_indexer()
    all_caps = idx.get_capsules()
    repo_prefix = repo + os.sep
    # ruta DENTRO del repo, para casar palabras de la pregunta: con la absoluta, «data»
    # casaba con todo lo que viva bajo C:/Users/…/AppData (y «code» con todo leo-code)
    rel: dict[str, str] = {}
    by_file: dict[str, str | None] = {}   # abspath una vez por archivo, no por símbolo
    for k, v in all_caps.items():
        r = by_file.get(v.file_path, "")
        if r == "":
            p = os.path.abspath(v.file_path)
            r = by_file[v.file_path] = (p[len(repo_prefix):].lower().replace("\\", "/")
                                        if p.startswith(repo_prefix) or p == repo else None)
        if r is not None:
            rel[k] = r
    caps = {k: all_caps[k] for k in rel}
    vs = _get_vector_store(repo)

    from leo_code.rag.classifier import classify_task, TOKEN_BUDGET
    from leo_code.rag.compressor import compress
    task_type = classify_task(query) if task_type_in == "auto" else task_type_in
    # Presupuesto por el task_type EFECTIVO (forzado incluido). get_budget() reclasifica
    # la query por su cuenta: con task_type forzado a code_query y query corta en inglés
    # daba no_code → presupuesto 0 → contexto VACÍO al cliente MCP.
    budget = budget_tokens_in if budget_tokens_in > 0 else TOKEN_BUDGET.get(task_type, 1500)
    # self_sufficient ya NO multiplica el presupuesto: medido en c5b, la respuesta
    # x4 no sustituia la exploracion sino que la cebaba (tareas con get_context
    # +128% mediana; sin el, +1%). Cuerpos si, grasa no.

    # no_code: devolver documentos relevantes a la query (keyword match en contenido)
    if task_type == "no_code":
        query_lower = query.lower()
        stopwords = {"un", "una", "de", "del", "la", "el", "los", "las", "en", "con",
                     "para", "por", "que", "cual", "cuales", "como", "se", "su", "al",
                     "es", "y", "o", "a", "no", "si", "le", "lo", "me", "tu", "mi"}
        query_terms = [w for w in query_lower.split() if len(w) >= 4 and w not in stopwords]
        doc_caps = [
            c for c in caps.values()
            if c.type == "document" and any(
                t in (c.content or "").lower() or t in (c.docstring or "").lower()
                for t in query_terms
            )
        ]
        if not doc_caps:
            doc_caps = [c for c in caps.values() if c.type == "document"][:10]
        context = compress(doc_caps, list(caps.values()), budget_tokens=max(budget, 800), task_type=task_type)
        return {"context": context, "tokens": len(context) // 2, "task_type": task_type, "capsules_total": len(caps)}

    # Hybrid: exact match (one rep per file for path, name match) + semantic
    from leo_code.rag.bm25 import code_tokens
    # Rutas escritas («tests/migrations/base.py», «leo_code\rag\», absolutas): se resuelven
    # contra el repo y sus palabras dejan de casar stems sueltos. Sin esto, en django «tests»
    # traía cientos de tests.py y la ruta pedida lideraba en 13 de 30 consultas (dir: 0 de 20).
    path_files, path_dirs, query_rest = written_paths(query, set(rel.values()), repo)
    query_words, query_parts, short_words = _query_terms(query, caps)
    rest_words, _, rest_short = (_query_terms(query_rest, caps) if query_rest != query
                                 else (query_words, query_parts, short_words))

    # Directorios nombrados: ruta relativa al repo (con la absoluta, «users/» casaba con todo)
    dir_prefixes = path_dirs

    def _in_dir(k) -> bool:
        return any(rel[k].startswith(d + "/") for d in path_dirs)

    def _dir_priority(c):
        return 1 if path_dirs and _in_dir(c.id) else 0

    # Detect files named explicitly in query (e.g. "pipeline.py" → all capsules from that file)
    specific_file_paths: set[str] = set()
    for fp in {c.file_path for c in caps.values()}:
        stem, parts = _stem_parts(fp)
        if stem.startswith("__"):
            continue  # "init" no nombra los __init__.py (sin esto, la query de `leo-mcp init` traía 5)
        if any(w == stem or w == stem.replace("_", "") for w in rest_words) or (rest_short & parts):
            specific_file_paths.add(fp)
    specific_file_paths |= {c.file_path for k, c in caps.items() if rel[k] in path_files}

    specific_match: list = []  # ALL capsules from explicitly-named files (highest priority)
    loose_match: list = []     # ruta o nombre que casa con alguna palabra: candidatos, no líderes
    for k, c in caps.items():
        fp = rel[k]
        nm = c.name.lower()
        if c.file_path in specific_file_paths:
            specific_match.append(c)
        elif any(w in fp or w in nm for w in query_words) or (short_words & _name_parts(c.name)):
            loose_match.append(c)
    # Antes iban DELANTE de la fusión: la 1ª cápsula de cada archivo con la palabra en la
    # ruta (en guard_hook.py, el `from __future__ import annotations`) y cualquier nombre
    # con la palabra dentro ("calls" → include_calls). Ahora solo lidera el símbolo nombrado
    # tal cual; el resto entra en la fusión ordenado por palabras compartidas con la query.
    # Las palabras de una ruta resuelta no nombran símbolos («tests/defer_regress/» abría
    # con QuerySet.defer en django).
    named = [c for c in loose_match
             if c.name.split(".")[-1].lower() in rest_words and not _demoted(c, query_parts)]
    # el corte a 5 de abajo: `CanActivate` (interface) no debe perder frente a N `canActivate`
    # y el identificador escrito tal cual va antes de sus partes: «delete_file» se expande a
    # «delete», y los N `delete` de django lo echaban del corte (medido: 19/40 → 40/40)
    # `Model.save` / `QuerySet.filter` escritos así nombran ESE método: antes iba por el nombre
    # base y con los N `save` de django el corte a 5 echaba el pedido; y la clase `QuerySet`
    # (también nombrada) se comía el cuerpo y el `filter` pedido no salía.
    dotted = set(re.findall(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", query))
    owners = {d.rsplit(".", 1)[0].rsplit(".", 1)[-1] for d in dotted}

    def _dotted_rank(c) -> int:
        props = c.properties or {}
        full = (f"{props['class']}.{c.name}" if props.get("class") and "." not in c.name else c.name)
        if any(full == d or full.endswith("." + d) or d.endswith("." + full) and "." in full
               for d in dotted):
            return 0
        return 2 if c.name in owners else 1
    ranks = {c.id: _dotted_rank(c) for c in named} if dotted else {}
    if 0 not in ranks.values():   # el método pedido no está (`Model.objects`): la clase manda
        ranks = {}
    named.sort(key=lambda c: (ranks.get(c.id, 1),
                              not _written_identifier(c.name.split(".")[-1], query),
                              c.name.split(".")[-1] not in query))
    loose_match.sort(key=lambda c: (_demoted(c, query_parts),
                                    -len(query_parts & set(code_tokens(f"{c.name} {_stem(c.file_path)}")))))
    specific_match.sort(
        key=lambda c: (
            -_dir_priority(c),
            # `Options.add_field` con options.py nombrado por la palabra: ese método primero
            0 if dotted and _dotted_rank(c) == 0 else 1,
            # El símbolo nombrado explícitamente lidera, AUNQUE sea método: si no,
            # la clase contenedora se come el slot de cuerpo y el símbolo
            # preguntado desaparece del contexto (recall = precisión perdida).
            0 if c.name.split(".")[-1].lower() in query_words else 1,
            -sum(1 for w in query_words if w in (c.file_path or "").lower().replace("\\", "/")),
            # Dentro del archivo nombrado: tests/imports al final y, delante, lo que comparte
            # palabras con la pregunta ("watcher reindex changed" → sync/watch, no los imports).
            _demoted(c, query_parts),
            -len(query_parts & set(code_tokens(c.name))),
            # Prefer actual defs (no dots, type is function/class) over imports and modules
            0 if (c.type in ("function", "class") and "." not in c.name) else 1,
            -sum(1 for w in query_words if w in c.name.lower()),
        ),
    )
    # specific_match first → guarantees target file content leads the context, salvo un
    # identificador escrito tal cual (`compute_context`, `BM25Index`): con «scorer» o «bm25»
    # en la misma pregunta, 20 cápsulas de esos archivos lo dejaban el 15.º y sin cuerpo
    # (medido: lideraba en 0/40 consultas así en leo-code y 1/40 en django). Una palabra
    # corriente que también es nombre («save», «run») no salta: es la pregunta, no el símbolo.
    named = named[:5]   # named sale de loose_match: nunca está en specific_match
    written = [c for c in named if _written_identifier(c.name.split(".")[-1], query)]
    exact = written + specific_match[:20] + [c for c in named if c not in written]
    if dotted:   # `Options.add_field`: ese método delante aunque venga del archivo nombrado
        hit = [c for c in exact if _dotted_rank(c) == 0][:1]
        exact = hit + [c for c in exact if c not in hit]
    exact_ids = {c.id for c in exact}
    loose_match = [c for c in loose_match if c.id not in exact_ids][:15]
    # Directorio nombrado: sus símbolos entran como canal propio (los que comparten palabras con
    # la pregunta primero; sin cuerpo al final) y abren el resto del contexto, tras lo exacto.
    dir_match: list = []
    if path_dirs:
        dir_match = [c for k, c in caps.items() if _in_dir(k) and c.id not in exact_ids]
        dir_match.sort(key=lambda c: (c.type in _NO_BODY, -len(query_parts & set(
            code_tokens(f"{c.name} {_stem(c.file_path)}")))))
        dir_match = dir_match[:30]

    # Fast start: cargar el encoder cuesta ~9s por proceso. Con el encoder frío,
    # esta query sirve solo con las patas estructurales (exact + BM25 + scorer,
    # instantáneas) y el encoder se calienta en background para las siguientes.
    # LEO_FAST_START=0 restaura el comportamiento bloqueante (esperar semántica).
    top_ids: list = []
    if SEMANTIC:
        from leo_code.rag.encoder import Encoder
        if Encoder.is_warm() or os.getenv("LEO_FAST_START", "1") == "0":
            top_ids = vs.search(query, top_k=15)
        else:
            Encoder.warm_bg()
    semantic = [caps[rid] for rid in top_ids if rid in caps and rid not in exact_ids]

    # BM25 sparse search — complementa Qdrant para términos exactos
    bm25_results = []
    try:
        _bm25 = _get_bm25(repo, caps)
        bm25_results = _bm25.search(query, top_k=15)
    except Exception:
        pass

    # Scorer estructural (Fase 1): PageRank + TF-IDF identifier-aware sobre el
    # pool candidato → señal estructural que ni Qdrant ni BM25 aportan.
    scorer_ranked: list[str] = []
    try:
        from leo_code.rag.scorer import score_capsules
        pool_ids = list(dict.fromkeys(
            [c.id for c in exact]
            + [c.id for c in loose_match]
            + [c.id for c in dir_match]
            + [c.id for c in semantic]
            + [bm.capsule_id for bm in bm25_results if bm.capsule_id in caps]
        ))
        pool = [caps[i] for i in pool_ids if i in caps]
        if pool:
            scorer_final, _, _ = score_capsules(pool, query)
            scorer_ranked = sorted(scorer_final, key=scorer_final.get, reverse=True)
    except Exception:
        scorer_ranked = []

    # Reciprocal Rank Fusion (k=60)
    fused_scores: dict[str, float] = {}
    for rank, c in enumerate(exact):
        fused_scores[c.id] = fused_scores.get(c.id, 0) + 1 / (60 + rank + 1)
    for rank, c in enumerate(loose_match):
        fused_scores[c.id] = fused_scores.get(c.id, 0) + 1 / (60 + rank + 1)
    for rank, c in enumerate(dir_match):
        fused_scores[c.id] = fused_scores.get(c.id, 0) + 1 / (60 + rank + 1)
    for rank, c in enumerate(semantic):
        fused_scores[c.id] = fused_scores.get(c.id, 0) + 1 / (60 + rank + 1)
    for rank, bm in enumerate(bm25_results):
        if bm.capsule_id in caps:
            fused_scores[bm.capsule_id] = fused_scores.get(bm.capsule_id, 0) + 1 / (60 + rank + 1)
    for rank, cid in enumerate(scorer_ranked):
        fused_scores[cid] = fused_scores.get(cid, 0) + 1 / (60 + rank + 1)

    cap = 30 if task_type == "search" else (25 if specific_file_paths else 15)
    fused_ids = sorted(fused_scores, key=fused_scores.get, reverse=True)
    top_caps = [caps[rid] for rid in fused_ids if rid in caps and rid not in exact_ids]
    top_caps.sort(key=lambda c: _demoted(c, query_parts))  # estable: conserva el orden RRF
    if path_dirs:
        dir_ids = {c.id for c in dir_match}
        top_caps.sort(key=lambda c: c.id not in dir_ids)
    top_caps = exact + top_caps
    top_caps = top_caps[:cap]

    context = compress(top_caps, list(caps.values()), budget_tokens=budget, task_type=task_type, dir_filter=dir_prefixes, query=query, self_sufficient=self_sufficient)
    return {"context": context, "tokens": len(context) // 2, "task_type": task_type, "capsules_total": len(caps)}
