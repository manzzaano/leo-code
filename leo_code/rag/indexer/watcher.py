"""Watcher: indexación inicial + reindexado incremental vía watchdog.

Usa leo_code.core.parser para extraer cápsulas (AST + tree-sitter).
Persiste el índice en disco comprimido para carga rápida.

Uso:
    indexer = Indexer()
    indexer.build("/path/to/repo", languages=["python"])
    indexer.save("kc_index.json.gz")
    indexer.watch("/path/to/repo")   # eventos de FS: evita re-walkear en cada sync
"""

import gc
import gzip
import hashlib
import json
import os
import sys
import subprocess
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

from leo_code.core.parser import extract_from_file, Capsule, detect_language, EXT_LANG

try:
    import orjson
    _dumps, _loads = orjson.dumps, orjson.loads
except ImportError:
    _dumps = lambda d: json.dumps(d, ensure_ascii=False).encode("utf-8")  # noqa: E731
    _loads = json.loads


class Indexer:
    """Indexa un codebase y mantiene el índice actualizado."""

    def __init__(self, vector_store=None, max_workers: int = 0,
                 hygiene: bool = False, max_file_kb: int = 512):
        self.vector_store = vector_store
        self._capsules: dict[str, Capsule] = {}
        self._capsules_lock = threading.Lock()
        self._max_workers = max_workers or min(32, (os.cpu_count() or 1) * 2)
        # hygiene = modo producto (MCP/CLI): todos los lenguajes con parser, respeta
        # .gitignore, salta build output / minificados / archivos enormes. Indexer()
        # plano conserva el descubrimiento histórico: la auditoría formal y los
        # oráculos lo usan y sus números deben seguir siendo reproducibles.
        self.hygiene = hygiene
        self.max_file_kb = max_file_kb
        self._junk_seen: dict[str, float] = {}   # path -> mtime de archivos descartados
        self._empty_seen: dict[str, float] = {}  # path -> mtime de archivos sin cápsulas
        # path -> (mtime_ns, size, hash) al parsear, como el índice de git (racy-git): un
        # contenido nuevo con mtime antiguo (cp -p, rsync -a, tar) no pasa `mtime > since`.
        self._file_sig: dict[str, tuple[int, int, str]] = {}
        self._observers: dict[str, object] = {}  # repo abs -> Observer de watchdog
        # repo abs -> rutas cambiadas sin sincronizar; None = hace falta walk completo
        self._dirty_paths: dict[str, set[str] | None] = {}
        self._watch_restarts: dict[str, int] = {}  # repo abs -> veces relanzado su observer
        self._dirty_lock = threading.Lock()

    def _process_one(self, path: Path, lang: str, verbose: bool, repo: Path) -> tuple[list[Capsule], str, int, str | None]:
        try:
            if lang in ("auto", "python"):
                lang = detect_language(str(path))
            # extract_from_file ya elige el parser: ast (Python), tree-sitter (TS/JS) o
            # regex genérica. No hay un modo "tree-sitter" que forzar desde fuera.
            sig = _file_sig(path)   # antes de parsear: si cambia entre medias, lo verá el mtime
            capsules = extract_from_file(str(path), lang)
            if capsules:
                self._file_sig[str(path)] = sig
            return capsules, lang, len(capsules), None
        except Exception as e:
            return [], lang, 0, str(e)

    _EXTENSIONS = {".py": "python", ".js": "javascript", ".ts": "typescript",
                   ".rs": "rust", ".go": "go", ".java": "java", ".txt": "text"}

    # Modo producto: todo lo que parser.py parsea como código (AST, tree-sitter o regex).
    CODE_EXTENSIONS = {ext.lower(): lang for ext, lang in EXT_LANG.items()
                       if lang not in ("text", "image", "html", "css")}
    CODE_LANGUAGES = sorted(set(CODE_EXTENSIONS.values()))
    _SKIP_DIRS = {"__pycache__", ".git", "node_modules", "venv", ".venv",
                  "dist", "build", ".tox", ".egg-info"}
    _PRODUCT_SKIP_DIRS = {".next", ".nuxt", ".svelte-kit", ".turbo", ".cache", "out", "coverage",
                          "target", "vendor", "bower_components", "site-packages", ".mypy_cache",
                          ".pytest_cache", ".ruff_cache", ".gradle", ".terraform", ".idea", ".vscode"}
    _DOC_DIRS = {"data", "docs", "doc", "synthetic"}
    _MAX_WATCH_RESTARTS = 3   # observer muerto: se relanza hasta 3 veces, luego solo walk

    def _exts(self) -> dict[str, str]:
        return self.CODE_EXTENSIONS if self.hygiene else self._EXTENSIONS

    def _discover_files(self, repo_path: str, languages: list[str]) -> list[tuple[Path, str]]:
        """Lista [(path, lang)] de archivos indexables del repo según languages."""
        if self.hygiene:
            return self._discover_product(repo_path, languages)
        ext_to_lang = {ext: lang for ext, lang in self._EXTENSIONS.items() if lang in languages}
        repo = Path(repo_path)
        files = []
        for ext, lang in ext_to_lang.items():
            for path in sorted(repo.rglob(f"*{ext}")):
                if self._should_skip(path):
                    continue
                if ext == ".txt" and not any(p in self._DOC_DIRS for p in path.parts):
                    continue
                files.append((path, lang))
        return files

    def _discover_product(self, repo_path: str, languages: list[str]) -> list[tuple[Path, str]]:
        repo = Path(repo_path)
        wanted = {ext: lang for ext, lang in self.CODE_EXTENSIONS.items() if lang in languages}
        if "text" in languages:
            wanted[".txt"] = "text"
        indexed = {c.file_path for c in self._capsules.values()}
        skip = self._SKIP_DIRS | self._PRODUCT_SKIP_DIRS
        out = []
        for path in self._list_files(repo):
            lang = wanted.get(path.suffix.lower())
            if not lang or ".min." in path.name:
                continue
            rel_dirs = path.relative_to(repo).parts[:-1]
            if any(d in skip or d.endswith(".egg-info") for d in rel_dirs):
                continue
            if lang == "text" and not self._DOC_DIRS & set(rel_dirs):
                continue
            # Solo se inspeccionan archivos aún no indexados: coste una vez, no en cada sync.
            if str(path) not in indexed and self._is_junk(path):
                continue
            out.append((path, lang))
        return sorted(out)

    def _list_files(self, repo: Path) -> list[Path]:
        """`git ls-files` si es un repo git (respeta .gitignore); si no, walk podando
        directorios de dependencias/build."""
        try:
            # stdin=DEVNULL obligatorio: dentro del server MCP stdin es el pipe JSON-RPC
            # con una lectura síncrona pendiente, y en Windows el hijo que lo hereda se
            # bloquea (medido: 60 s = el timeout, en la 1ª llamada sobre NEXUS).
            r = subprocess.run(
                ["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
            )
            if r.returncode == 0:
                paths = (repo / p for p in r.stdout.decode("utf-8", "replace").split("\0") if p)
                return [p for p in paths if p.is_file()]
        except (OSError, subprocess.TimeoutExpired):
            pass
        # Sin git (carpeta con un manifiesto suelto, o repo_path a una carpeta de trabajo): un
        # repo anidado es otro proyecto, como para git ls-files, y no se entra (F2, informe de
        # uso 09/12: `Trabajo` con 7 copias de un repo dentro, 21.619 .py, gigas por sesión).
        skip = self._SKIP_DIRS | self._PRODUCT_SKIP_DIRS
        try:
            cap = int(os.getenv("LEO_MAX_WALK_FILES") or 50000)
        except ValueError:   # valor mal escrito: el tope por defecto, no un error opaco en cada walk
            cap = 50000
        files = []
        for root, dirs, names in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in skip and not d.endswith(".egg-info")
                       and not os.path.exists(os.path.join(root, d, ".git"))]
            files.extend(Path(root) / n for n in names)
            if cap and len(files) > cap:
                raise ValueError(
                    f"{repo} is not a git repository and has more than {cap:,} files, so it is "
                    "not indexed. Point it (repo_path, or the CLI argument) at the project folder inside it "
                    "(or raise LEO_MAX_WALK_FILES).")
        return files

    def _is_junk(self, path: Path) -> bool:
        """Archivo enorme o minificado (bundle, página guardada): ruido en el grafo.

        Heurística de línea larga (>500 chars en los primeros 64 KB; medido
        2026-09-15: código real ≤400 en NEXUS y leo-code, 59/60 bundles de una página
        guardada >500). Un bundle diminuto pasa. Subir a entropía si molesta.
        """
        try:
            st = path.stat()
            key = str(path)
            if self._junk_seen.get(key) == st.st_mtime:
                return True
            junk = st.st_size > self.max_file_kb * 1024
            if not junk:
                with open(path, "rb") as f:
                    junk = max(len(line) for line in f.read(65536).split(b"\n")) > 1000
        except PermissionError:
            return False   # no es basura: que el parseo falle y el aviso de ilegibles lo diga
        except OSError:
            return True
        if junk:
            self._junk_seen[key] = st.st_mtime
        return junk

    def build(self, repo_path: str, languages: Optional[list[str]] = None,
              verbose: bool = False) -> int:
        """Indexa todos los archivos de un repo en paralelo. Retorna número de cápsulas."""
        if languages is None:
            languages = self.CODE_LANGUAGES if self.hygiene else ["python"]

        # Anti-acumulación: un rebuild NO debe apilar sobre cápsulas previas del
        # mismo repo (duplicados) ni conservar rutas absolutas ya inexistentes
        # (repo movido/renombrado — quedaban como símbolos fantasma en retrieval).
        # Cápsulas de OTROS repos vivos se conservan: el Indexer es multi-repo.
        # Se purga aunque no haya archivos: un repo vaciado debe quedar con 0 cápsulas. Pero
        # se descubre ANTES: si el descubrimiento falla (carpeta sin git que pasa del tope),
        # lo ya indexado de ese repo se queda.
        files = self._discover_files(repo_path, languages)
        repo_abs = os.path.abspath(repo_path)
        with self._capsules_lock:
            self._capsules = {
                cid: c for cid, c in self._capsules.items()
                if not _under(c.file_path, repo_abs)
                and not (os.path.isabs(c.file_path) and not os.path.exists(c.file_path))
            }
        for fp in [fp for fp in self._file_sig if _under(fp, repo_abs)]:
            self._file_sig.pop(fp, None)

        repo = Path(repo_path)

        if not files:
            print("[indexer] no files found")
            return 0

        stats = defaultdict(lambda: {"files": 0, "capsules": 0})
        count = 0
        unreadable: list[str] = []

        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            futures = {
                executor.submit(self._process_one, path, lang, verbose, repo): (path, lang)
                for path, lang in files
            }
            for future in as_completed(futures):
                path, lang = futures[future]
                capsules, lang_out, n, error = future.result()
                if error:
                    unreadable.append(f"{path.relative_to(repo)} ({error.split(': ', 1)[0][:60]})")
                    if verbose:
                        print(f"  [!] error in {path.relative_to(repo)}: {error}")
                if n:
                    with self._capsules_lock:
                        for c in capsules:
                            self._capsules[c.id] = c
                    count += n
                    stats[lang]["files"] += 1
                    stats[lang]["capsules"] += n
                if verbose and not error:
                    print(f"  [{lang}] {path.relative_to(repo)}: {n} symbols")
        self._sort_capsules()

        if self.vector_store and self._capsules:
            self.vector_store.add(list(self._capsules.values()))

        total_files = sum(s["files"] for s in stats.values())
        print(f"[indexer] {total_files} files, {count} symbols")
        if unreadable:   # sin permisos, codificación rara...: que no desaparezcan sin aviso
            print(f"[indexer] {len(unreadable)} file(s) could not be read: "
                  + "; ".join(unreadable[:5]) + (" ..." if len(unreadable) > 5 else ""), file=sys.stderr)
        for lang, s in sorted(stats.items()):
            print(f"  {lang}: {s['files']} files, {s['capsules']} symbols")
        by_type = defaultdict(int)
        for c in self._capsules.values():
            by_type[c.type] += 1
        print(f"  types: {', '.join(f'{t}={n}' for t, n in sorted(by_type.items()))}")

        return count

    def save(self, path: str = "kc_index.json.gz", repo: str | None = None,
             items: list[Capsule] | None = None):
        """Persiste el índice a disco: JSON Lines (una cápsula por línea) en gzip.

        En streaming, cápsula a cápsula: un único documento JSON obligaba a tener a la vez
        el dict, el texto y el gzip enteros (113 MB de JSON en django), y al cargarlo orjson
        reservaba ~12× la entrada (pico de 1,7 GB comprometidos, medido).

        repo: guarda solo las cápsulas de ese repo (caché por repo). items: instantánea ya
        tomada, en vez de leer el índice. Escritura atómica: el cliente MCP mata el server
        sin aviso y un gzip a medias no debe quedar."""
        items = list(self._capsules.values()) if items is None else items
        if repo:
            repo_abs = os.path.abspath(repo)
            items = [c for c in items if _under(c.file_path, repo_abs)]
        tmp = Path(f"{path}.tmp{os.getpid()}")
        with gzip.open(tmp, "wb") as f:
            for c in items:
                f.write(_dumps({
                    "id": c.id, "type": c.type, "name": c.name,
                    "file_path": c.file_path, "start_line": c.start_line,
                    "end_line": c.end_line, "language": c.language,
                    "signature": c.signature, "docstring": c.docstring,
                    "content": c.content,
                    "calls": c.calls, "called_by": c.called_by,
                    "imports": c.imports, "properties": c.properties,
                }) + b"\n")
            files = {c.file_path for c in items}
            sigs = {fp: sig for fp, sig in dict(self._file_sig).items() if fp in files}
            if sigs:   # una línea más, no una cápsula: load la reconoce por la clave
                f.write(_dumps({"__file_sigs__": sigs}) + b"\n")
        os.replace(tmp, path)
        print(f"[indexer] saved: {path} ({len(items)} symbols)")

    def load(self, path: str = "kc_index.json.gz", merge: bool = False):
        """Carga un índice comprimido desde disco, línea a línea. merge=True conserva lo ya
        cargado (otros repos del mismo proceso) en vez de reemplazarlo."""
        if not merge:
            self._capsules = {}
        n = 0
        # Sin recolector durante la carga: cada cápsula crea decenas de listas y dicts que
        # disparaban pasadas del GC sobre todo lo ya cargado (django: ~1 s de 3)
        gc_on = gc.isenabled()
        gc.disable()
        try:
            n = self._load_lines(path)
        finally:
            if gc_on:
                gc.enable()
        print(f"[indexer] loaded: {path} ({n} symbols)")

    def _load_lines(self, path: str) -> int:
        n = 0
        with gzip.open(path, "rb") as f:
            first = f.readline()
            if first.strip() == b"{":
                # formato anterior (un solo documento indentado): TUI/agente con kc_index.json.gz
                docs = _loads(first + f.read()).values()
            else:
                docs = map(_loads, filter(None, (first, *f)))
            for d in docs:
                if "__file_sigs__" in d:
                    self._file_sig.update({fp: tuple(v) for fp, v in d["__file_sigs__"].items()})
                    continue
                self._capsules[d["id"]] = Capsule(
                    id=d["id"], type=d["type"], name=d["name"],
                    file_path=d["file_path"], start_line=d["start_line"],
                    end_line=d["end_line"], language=d["language"],
                    signature=d["signature"], content=d.get("content", ""),
                    docstring=d.get("docstring"), calls=d.get("calls", []),
                    called_by=d.get("called_by", []), imports=d.get("imports", []),
                    properties=d.get("properties", {}),
                )
                n += 1
        return n

    def sync(self, repo_path: str, since_mtime: float,
             languages: Optional[list[str]] = None, paths: set[str] | None = None) -> dict:
        """Actualización incremental sobre un índice ya cargado: re-parsea solo
        archivos cambiados (mtime > since_mtime) o nuevos y quita los borrados.
        Mucho más barato que build() cuando cambian pocos.
        Devuelve {changed, new, deleted, reparsed_capsules, removed, capsules}.

        paths: rutas que vio cambiar el watcher. Si todas estaban ya indexadas se
        re-parsean (o se quitan si ya no existen) sin recorrer el repo; si alguna es
        nueva, walk completo, que es quien aplica .gitignore y los filtros de basura.
        """
        if languages is None:
            languages = self.CODE_LANGUAGES if self.hygiene else ["python", "text"]
        # Solo las cápsulas de ESTE repo: con varios repos cargados, los archivos de
        # los otros no están en disk_paths y se borraban como "eliminados".
        repo_abs = os.path.abspath(repo_path)
        indexed_paths = {c.file_path for c in self._capsules.values() if _under(c.file_path, repo_abs)}
        if paths is not None and paths <= indexed_paths:
            exts = self._exts()
            changed = [(Path(p), exts.get(Path(p).suffix.lower(), "auto"))
                       for p in sorted(paths) if os.path.isfile(p)]
            new = []
            deleted = [p for p in paths if not os.path.isfile(p)]
        else:
            files = self._discover_files(repo_path, languages)
            disk_paths = {str(p) for p, _ in files}

            changed = [(p, l) for p, l in files
                       if os.path.getmtime(p) > since_mtime or self._content_changed(str(p))]
            # Un archivo indexable que no produce cápsulas (`__init__.py` vacío, `types.ts`
            # de solo tipos, un .d.ts) no está en indexed_paths y se re-parseaba en CADA sync.
            # Se recuerda por mtime: se re-mira solo si cambia.
            new = [(p, l) for p, l in files
                   if str(p) not in indexed_paths and self._empty_seen.get(str(p)) != os.path.getmtime(p)]
            deleted = [fp for fp in indexed_paths
                       if fp not in disk_paths and Path(fp).suffix.lower() in self._exts()]
        to_parse = {str(p): (p, l) for p, l in changed}
        for p, l in new:
            to_parse[str(p)] = (p, l)

        # Quitar cápsulas de archivos a re-parsear + borrados
        drop = set(to_parse) | set(deleted)
        for fp in deleted:
            self._file_sig.pop(fp, None)
        removed = 0
        if drop:
            with self._capsules_lock:
                before = len(self._capsules)
                self._capsules = {cid: c for cid, c in self._capsules.items()
                                  if c.file_path not in drop}
                removed = before - len(self._capsules)

        # Re-parsear cambiados/nuevos
        reparsed = 0
        touched_capsules: list[Capsule] = []
        repo = Path(repo_path)
        for p, lang in to_parse.values():
            caps, _, n, _err = self._process_one(p, lang, False, repo)
            if n:
                with self._capsules_lock:
                    for c in caps:
                        self._capsules[c.id] = c
                reparsed += n
                touched_capsules.extend(caps)
                self._empty_seen.pop(str(p), None)
            else:
                try:
                    self._empty_seen[str(p)] = os.path.getmtime(p)
                except OSError:
                    pass

        if reparsed:
            self._sort_capsules()
        if removed or reparsed:
            # Solo el delta (capsulas nuevas/re-parseadas), no todo el repo — un
            # sync que toca 1 archivo no debe re-embeber las ~1400 capsulas del resto.
            if self.vector_store and touched_capsules:
                self.vector_store.add(touched_capsules)
            print(f"[indexer] sync: {len(changed)} changed, {len(new)} new, "
                  f"{len(deleted)} deleted ({reparsed} symbols)")

        return {"changed": len(changed), "new": len(new),
                "deleted": len(deleted), "reparsed_capsules": reparsed,
                "removed": removed, "capsules": touched_capsules}

    def _content_changed(self, fp: str) -> bool:
        """¿Contenido distinto del parseado aunque el mtime no sea posterior? Solo se lee
        el archivo si su stat difiere del guardado; si el contenido es igual, se apunta
        el stat nuevo para no volver a leerlo en cada sync."""
        old = self._file_sig.get(fp)
        if old is None:
            return False
        try:
            st = os.stat(fp)
            if (st.st_mtime_ns, st.st_size) == old[:2]:
                return False
            sig = _file_sig(Path(fp))
        except OSError:
            return False
        if sig[2] != old[2]:
            return True
        self._file_sig[fp] = sig
        return False

    def watch(self, repo_path: str) -> bool:
        """Marca el repo como sucio ante cambios reales del FS (evento nativo del SO).

        Sustituye el re-walk de cada sync, que en un monorepo domina la latencia:
        medido sobre 20.000 archivos, `_discover_files` + stat cuesta 1,2-2,2 s por
        sync (de los cuales `git ls-files` son 20 ms: el resto es recorrer y statear),
        y casi siempre no cambió nada. Con el watcher, un sync sin cambios cuesta 0.

        Devuelve False si no se pudo observar (watchdog ausente, o el backend del SO
        no da abasto — p. ej. inotify sin watches libres en un árbol enorme): el
        llamador se queda con el walk de siempre, que sigue siendo correcto.
        """
        repo_abs = os.path.abspath(repo_path)
        with self._dirty_lock:
            if repo_abs in self._observers:
                obs = self._observers[repo_abs]
                # None = ya se intentó y no se pudo: no se reintenta en cada llamada.
                if obs is None or obs.is_alive():
                    return obs is not None
                # Murió: sin eventos, el repo solo se sincronizaba con el walk de
                # seguridad. Se relanza (con tope, por si el backend muere en bucle) y
                # se pide walk, porque lo que cambió mientras tanto no se sabe.
                self._dirty_paths[repo_abs] = None
                n = self._watch_restarts.get(repo_abs, 0)
                if n >= self._MAX_WATCH_RESTARTS:
                    self._observers[repo_abs] = None
                    return False
                self._watch_restarts[repo_abs] = n + 1
                del self._observers[repo_abs]
        try:
            from watchdog.observers import Observer
            from watchdog.events import FileSystemEventHandler
        except ImportError:
            with self._dirty_lock:
                self._observers[repo_abs] = None
            return False

        indexer, exts = self, set(self._exts())
        skip = self._SKIP_DIRS | self._PRODUCT_SKIP_DIRS

        class Handler(FileSystemEventHandler):
            """Solo mutaciones. NO se usa `on_any_event`: en Linux inotify emite
            `opened`/`closed_no_write` al LEER un archivo, así que el propio parseo del
            indexer ensuciaría el repo y el sync se auto-perpetuaría (medido en WSL;
            en Windows no pasa porque ReadDirectoryChangesW no reporta aperturas)."""

            def _mark(self, event):
                for raw in (event.src_path, getattr(event, "dest_path", None)):
                    if not raw:
                        continue
                    path = Path(os.fsdecode(raw))
                    # .git escribe sin parar (index.lock, objetos); node_modules y
                    # build output no se indexan: no deben despertar un sync.
                    if any(d in skip or d.endswith(".egg-info") for d in path.parts[:-1]):
                        continue
                    if event.is_directory:
                        # "modified" de carpeta = algo cambió dentro, y eso llega como su
                        # propio evento. Crear/borrar/mover una carpeta no dice qué archivos
                        # lleva (una papelera o un move desde fuera no los listan): walk.
                        if event.event_type != "modified" and path.name not in skip:
                            indexer.mark_dirty(repo_abs)
                        continue
                    if path.suffix.lower() in exts:
                        indexer.mark_dirty(repo_abs, str(path))
                    elif event.event_type in ("deleted", "moved") and path.name not in skip:
                        # En Windows una carpeta que sale del árbol (papelera, mv fuera) llega
                        # como FileDeletedEvent de la carpeta, sin eventos de sus archivos: la
                        # ruta ya no existe y watchdog no sabe que era carpeta. Walk.
                        indexer.mark_dirty(repo_abs)

            on_created = on_deleted = on_modified = on_moved = _mark

        try:
            obs = Observer()
            obs.schedule(Handler(), repo_abs, recursive=True)
            # Se arranca desde un hilo daemon: watchdog 7 en Windows crea un hilo lector
            # con threading.Thread a secas (winapi.py), que hereda el daemon del hilo que
            # lo crea. Desde el principal, `leo-mcp index` no terminaba nunca.
            fallo: list[BaseException] = []

            def _start():
                try:
                    obs.start()
                except BaseException as e:
                    fallo.append(e)

            starter = threading.Thread(target=_start, daemon=True)
            starter.start()
            starter.join()
            if fallo:
                raise fallo[0]
        except Exception:
            with self._dirty_lock:
                self._observers[repo_abs] = None
            return False
        with self._dirty_lock:
            self._observers[repo_abs] = obs
        return True

    def mark_dirty(self, repo_abs: str, path: str | None = None):
        """Anota un cambio. path=None: no se sabe qué archivos cambiaron → walk completo."""
        with self._dirty_lock:
            if path is None:
                self._dirty_paths[repo_abs] = None
            elif repo_abs not in self._dirty_paths:
                self._dirty_paths[repo_abs] = {path}
            elif self._dirty_paths[repo_abs] is not None:
                self._dirty_paths[repo_abs].add(path)

    def take_changes(self, repo_path: str) -> tuple[bool, set[str] | None]:
        """(¿cambió algo?, rutas cambiadas o None si hace falta walk). Lee Y limpia: los
        eventos que lleguen durante el sync vuelven a ensuciar, así que ninguno se pierde."""
        repo_abs = os.path.abspath(repo_path)
        with self._dirty_lock:
            if repo_abs not in self._dirty_paths:
                return False, set()
            return True, self._dirty_paths.pop(repo_abs)

    def take_dirty(self, repo_path: str) -> bool:
        """¿Cambió algo desde la última llamada? Lee y limpia, como take_changes."""
        return self.take_changes(repo_path)[0]

    def stop_watch(self, repo_path: str | None = None):
        """Para el/los observer(s). El proceso puede salir sin esto (los hilos de
        watchdog arrancan como daemon, ver watch()); existe para los tests y para cerrar limpio."""
        with self._dirty_lock:
            items = (list(self._observers.items()) if repo_path is None
                     else [(os.path.abspath(repo_path), self._observers.get(os.path.abspath(repo_path)))])
            for key, obs in items:
                if obs is None:
                    continue
                self._observers.pop(key, None)
                self._dirty_paths.pop(key, None)
        for _, obs in items:
            if obs is not None:
                obs.stop()
                obs.join(timeout=2)

    def stats(self) -> dict:
        """Estadísticas del índice actual."""
        by_type = defaultdict(int)
        by_lang = defaultdict(int)
        by_file = defaultdict(int)
        for c in self._capsules.values():
            by_type[c.type] += 1
            by_lang[c.language] += 1
            by_file[c.file_path] += 1
        return {
            "total_capsules": len(self._capsules),
            "total_files": len(by_file),
            "by_type": dict(by_type),
            "by_language": dict(by_lang),
        }

    def _sort_capsules(self) -> None:
        """Orden canónico: por archivo, y dentro del archivo el del parser (sort estable).
        El retrieval desempata por este orden; con el de llegada de los hilos, o lo
        re-parseado al final, el mismo código daba otro top-5 en cada máquina. Con `/`
        en la clave: `\\` ordena detrás de dígitos y mayúsculas, `/` delante."""
        with self._capsules_lock:
            self._capsules = dict(sorted(self._capsules.items(),
                                         key=lambda kv: kv[1].file_path.replace("\\", "/")))

    def get_capsules(self) -> dict[str, Capsule]:
        return self._capsules

    @staticmethod
    def _should_skip(path: Path) -> bool:
        return any(p in Indexer._SKIP_DIRS for p in path.parts)


def _file_sig(path: Path) -> tuple[int, int, str]:
    st = path.stat()
    return st.st_mtime_ns, st.st_size, hashlib.blake2b(path.read_bytes(), digest_size=16).hexdigest()


def _under(file_path: str, repo_abs: str) -> bool:
    """file_path pertenece a repo_abs (con separador: /a/proj no contiene /a/proj2)."""
    prefix = repo_abs.rstrip(os.sep) + os.sep
    # Camino rápido: las cápsulas ya llevan ruta absoluta y el abspath era la mitad del
    # coste de cada sync tras una edición (72k cápsulas en django).
    if file_path.startswith(prefix) and ".." not in file_path:
        return True
    p = os.path.abspath(file_path)
    return p == repo_abs or p.startswith(prefix)
