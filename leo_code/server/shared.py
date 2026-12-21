"""Un proceso de trabajo por repo, compartido por todas las sesiones que lo consultan.

Con un hijo por sesión, dos sesiones de Claude en el mismo repo cargaban el índice dos
veces (django: ~400 MB cada una). Aquí la primera sesión que lo necesita lanza el proceso
del repo, desacoplado de ella, y las demás se conectan al mismo: por named pipe en Windows
y por socket Unix en el resto, con la autenticación HMAC de multiprocessing.connection
(clave aleatoria en la caché del usuario) y mensajes JSON, nunca pickle.

El proceso sale tras LEO_IDLE_EXIT_S sin llamadas (la memoria vuelve al sistema) o cuando
se desconecta la última sesión. Una sesión cuya conexión se rompe lo relanza en la
siguiente llamada. Si no se puede lanzar o conectar, la sesión usa un hijo propio.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("leo.mcp")

_IS_WIN = sys.platform == "win32"
_CONNECT_S = 30.0       # lo que puede tardar en aceptar un proceso recién lanzado
_FIRST_CLIENT_S = 30.0
_RETRY_S = 300.0        # tras no poder conectar, lo que se tarda en volver a lanzar uno  # un proceso sin ninguna sesión conectada en este tiempo se va


def _run_dir() -> Path:
    from leo_code import engine
    d = engine._CACHE_DIR / "run"
    d.mkdir(parents=True, exist_ok=True)
    if not _IS_WIN:
        os.chmod(d, 0o700)
    return d


def _authkey() -> bytes:
    """Clave del usuario: solo quien puede leer su caché habla con sus procesos. Se escribe
    en un temporal y se enlaza: quien la lee la ve entera o no la ve."""
    path = _run_dir() / "key"
    for _ in range(3):
        try:
            key = path.read_bytes()
            if len(key) == 32:
                return key
            path.unlink()   # corrupta (o de antes del enlace atómico): fuera, y se crea otra
        except FileNotFoundError:
            pass
        key = os.urandom(32)
        tmp = path.with_name(f"key.{os.getpid()}.{threading.get_ident()}")
        tmp.write_bytes(key)   # binario: en Windows un \n no se vuelve \r\n
        if not _IS_WIN:
            os.chmod(tmp, 0o600)
        try:
            os.link(tmp, path)   # falla si otro la creó antes: entonces vale la suya
            return key
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    raise RuntimeError(f"leo-mcp: could not create the key file {path}")


def _norm(repo: str) -> str:
    return os.path.normcase(os.path.abspath(repo))


# Ajustes LEO_* que cambian lo que responde el proceso del repo: entran en la dirección, así
# dos sesiones con ajustes distintos no comparten proceso (antes ganaba la primera). Lista
# CERRADA: la dirección la ven otros usuarios del equipo, y un ajuste con credenciales
# (LEO_REDIS_URL) se podría adivinar por fuerza bruta a partir de su hash.
_BEHAVIOUR = ("LEO_SEMANTIC", "LEO_MAX_FILE_KB", "LEO_MAX_WALK_FILES", "LEO_QDRANT_PATH",
              "LEO_WATCH", "LEO_FAST_START", "LEO_EFFORT", "LEO_VERBOSITY",
              "LEO_BASELINE_TOKENS", "LEO_CACHE_TTL", "LEO_GUARD_MAX_INDEX_MB",
              "LEO_GUARD_MAP_EVERY_S", "LEO_GUARD_DEADLINE_S")


def _settings() -> str:
    # una ruta relativa es relativa al cwd de cada sesión: absoluta, para no juntar distintas
    v = {k: os.environ[k] for k in _BEHAVIOUR if k in os.environ}
    if v.get("LEO_QDRANT_PATH"):
        v["LEO_QDRANT_PATH"] = os.path.abspath(v["LEO_QDRANT_PATH"])
    return "\0".join(f"{k}={x}" for k, x in v.items())


def _tag(repo: str) -> str:
    from leo_code import __version__, engine
    # con la versión: tras actualizar, un proceso viejo vivo no atiende a las sesiones nuevas
    raw = (f"{__version__}\0{os.path.normcase(str(engine._CACHE_DIR))}\0{_norm(repo)}"
           f"\0{_settings()}")
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def address(repo: str) -> tuple[str, str]:
    """(dirección, familia) del proceso de `repo` para este usuario y esta caché."""
    tag = _tag(repo)
    if _IS_WIN:
        return rf"\\.\pipe\leo-mcp-{tag}", "AF_PIPE"
    path = str(_run_dir() / f"{tag}.sock")
    if len(path.encode()) > 100:   # límite de sun_path (~104-108 bytes)
        import tempfile
        d = Path(tempfile.gettempdir()) / f"leo-mcp-{os.getuid()}"
        d.mkdir(mode=0o700, exist_ok=True)
        st = os.lstat(d)
        import stat
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077):
            raise RuntimeError(f"leo-mcp: {d} is not private to this user")
        path = str(d / f"{tag}.sock")
    return path, "AF_UNIX"


# ───────────────────────────── lado de la sesión ─────────────────────────────

class SharedWorkers:
    """Conexiones de una sesión a los procesos de cada repo. Misma interfaz que _Worker."""

    def __init__(self, timeout_s: float, fallback):
        self.timeout_s = timeout_s
        self._fallback = fallback          # fábrica del hijo propio de la sesión
        self._private = None
        self._conns: dict[str, tuple] = {}   # repo normalizado → (Connection, pid)
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._spawned: list[subprocess.Popen] = []
        self._failed: dict[str, float] = {}   # repo → cuándo no se pudo: no esperar 30 s en cada llamada
        self.idle_s = 0.0                  # el proceso compartido se cierra solo: sin reaper aquí

    def _lock(self, key: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    def _spawn(self, repo: str) -> None:
        from leo_code.server.mcp_server import _child_env
        env = {**_child_env(), "LEO_REPO": repo}
        # stderr a un archivo: un proceso desacoplado que muere al arrancar no deja otro rastro
        err_path = _run_dir() / f"{_tag(repo)}.stderr"
        try:   # se añade (un lanzamiento que pierde la carrera no borra lo del que la ganó), con tope
            if err_path.stat().st_size > 1 << 20:
                err_path.unlink()
        except OSError:
            pass
        err = open(err_path, "ab")
        kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                    "stderr": err, "env": env, "cwd": str(Path.home())}
        argv = [sys.executable, "-P", "-m", "leo_code.server.worker", "--shared"]
        self._spawned = [p for p in self._spawned if p.poll() is None]
        if _IS_WIN:
            base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            try:   # fuera del job de la sesión: si el cliente la cierra, el proceso sigue para las demás
                p = subprocess.Popen(argv, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
            except OSError:   # el job no deja salir: dentro, y si muere se relanza
                p = subprocess.Popen(argv, creationflags=base, **kw)
        else:
            p = subprocess.Popen(argv, start_new_session=True, **kw)
        err.close()
        self._spawned.append(p)
        log.info("shared worker for %s launched · pid %d", repo, p.pid)

    def _connect(self, repo: str, spawn: bool):
        from multiprocessing import AuthenticationError
        from multiprocessing.connection import Client
        addr, family = address(repo)
        key = _authkey()
        deadline = time.monotonic() + (_CONNECT_S if spawn else 0)
        launched = False
        while True:
            try:
                conn = Client(addr, family=family, authkey=key)
                conn.send_bytes(b'{"tool": "__hello__"}')
                if not conn.poll(_CONNECT_S):
                    conn.close()
                    raise TimeoutError("no hello")
                pid = json.loads(conn.recv_bytes())["pid"]
                return conn, pid
            except (OSError, EOFError, ValueError, KeyError, AuthenticationError):
                pass
            if not spawn:
                return None
            if not launched:
                self._spawn(repo)
                launched = True
            if time.monotonic() > deadline:
                log.warning("shared worker for %s: could not connect in %.0f s", repo, _CONNECT_S)
                return None
            time.sleep(0.1)

    def _drop(self, key: str) -> None:
        hit = self._conns.pop(key, None)
        if hit:
            try:
                hit[0].close()
            except OSError:
                pass

    def call(self, tool: str, args: dict) -> tuple[bool, str]:
        repo = args["repo_path"]
        key = _norm(repo)
        with self._lock(key):
            for attempt in (0, 1):   # una conexión rota (proceso que salió) se relanza una vez
                if key not in self._conns:
                    # tras un fallo, 5 min sin lanzar otro: solo se mira si ya hay uno
                    spawn = time.monotonic() - self._failed.get(key, -1e9) > _RETRY_S
                    try:
                        hit = self._connect(repo, spawn=spawn)
                    except Exception:   # sin clave, sin carpeta, Popen que falla: hijo propio
                        log.exception("shared worker for %s", repo)
                        hit = None
                    if hit is None:
                        self._failed[key] = time.monotonic()
                        break
                    self._failed.pop(key, None)
                    self._conns[key] = hit
                conn, pid = self._conns[key]
                try:
                    conn.send_bytes(json.dumps({"tool": tool, "args": args}).encode())
                    # 1º "started" cuando le toca (puede esperar a la de otra sesión: esa espera
                    # no mata nada); desde ahí corre el plazo de ESTA llamada
                    if not conn.poll(self.timeout_s):
                        self._drop(key)
                        return False, (f"leo-mcp: the shared worker was busy for more than "
                                       f"{self.timeout_s:.0f} s with another session's call; try again.")
                    resp = json.loads(conn.recv_bytes())
                    if resp.get("started"):
                        if not conn.poll(self.timeout_s):
                            self._drop(key)
                            _kill(pid)
                            log.warning("shared worker pid %d: call over %.0f s, stopped", pid, self.timeout_s)
                            return False, (f"leo-mcp: the call took more than {self.timeout_s:.0f} s and "
                                           "was stopped; the next call starts a fresh worker.")
                        resp = json.loads(conn.recv_bytes())
                    return resp["ok"], resp["text"]
                except (OSError, EOFError, ValueError, KeyError):
                    log.info("shared worker pid %d: connection lost (attempt %d)", pid, attempt + 1)
                    self._drop(key)
        log.warning("shared worker for %s unavailable: this session uses its own worker", repo)
        if self._private is None:
            self._private = self._fallback()
            if self._private.idle_s > 0:
                threading.Thread(target=self._private.reap, daemon=True, name="worker-reaper").start()
        return self._private.call(tool, args)

    def stop(self, reason: str) -> None:
        """Cierra las conexiones de la sesión: el proceso de un repo sin sesiones se va solo."""
        for key in list(self._conns):
            self._drop(key)
        self._spawned = [p for p in self._spawned if p.poll() is None]
        if self._private is not None:
            self._private.stop(reason)


def _kill(pid: int) -> None:
    import signal
    try:
        os.kill(pid, signal.SIGTERM if _IS_WIN else signal.SIGKILL)
    except OSError:
        pass


# ───────────────────────────── lado del proceso ─────────────────────────────

def serve(repo: str) -> None:
    """Proceso compartido de `repo`. Si otro ya lo sirve, sale sin hacer nada."""
    from multiprocessing.connection import Listener
    from multiprocessing import AuthenticationError
    from leo_code import engine
    from leo_code.server import mcp_server as m

    addr, family = address(repo)
    lock_fd = None
    if not _IS_WIN:   # en Windows el pipe es exclusivo (FIRST_PIPE_INSTANCE); aquí, un flock
        import fcntl
        lock_fd = os.open(_run_dir() / f"{_tag(repo)}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        try:
            os.unlink(addr)   # socket de un proceso que murió
        except FileNotFoundError:
            pass
    try:
        listener = Listener(addr, family=family, authkey=_authkey())
    except OSError:
        log.info("shared worker for %s: another process already serves it", repo)
        return
    pid = os.getpid()
    log.info("worker started · pid %d · shared · %s", pid, repo)
    m._preload_native(repo)   # en el hilo principal, antes de atender: ver _PRELOAD

    idle_s = float(os.getenv("LEO_IDLE_EXIT_S", "600") or 0)
    handlers = {"graph": m._graph, "get_context": m._get_context}
    call_lock = threading.Lock()
    state = {"clients": 0, "served": False, "last": time.monotonic(), "mem": None}
    st_lock = threading.Lock()
    started = time.monotonic()

    closing = threading.Event()

    def quit_(reason: str, still) -> None:
        with call_lock:   # no cortar una llamada en curso
            if not still():   # entró una llamada o una sesión mientras se esperaba el lock
                return
            closing.set()
            try:   # deja de aceptar antes de escribir: quien llegue ahora lanza otro
                listener.close()
            except OSError:
                pass
            try:
                engine.flush_index()
            except Exception:
                log.exception("flush before exit failed")
            log.info("worker pid %d stopped (%s) · freed ~%s MB", pid, reason, m._mem_mb())
            logging.shutdown()
            os._exit(0)

    def reaper() -> None:
        while True:
            time.sleep(min(1.0, max(0.25, idle_s / 4)) if idle_s else 1.0)
            now = time.monotonic()
            with st_lock:
                clients, served, last = state["clients"], state["served"], state["last"]
            if clients == 0 and (served or now - started > _FIRST_CLIENT_S):
                quit_("no sessions left", lambda: state["clients"] == 0)
            if idle_s > 0 and now - last >= idle_s and not call_lock.locked():
                quit_(f"{idle_s:.0f} s idle", lambda: time.monotonic() - state["last"] >= idle_s)

    def handle(conn) -> None:
        try:
            while True:
                try:
                    raw = conn.recv_bytes()
                except (EOFError, OSError):
                    return
                try:
                    req = json.loads(raw)
                    tool, args = req.get("tool"), req.get("args") or {}
                except (ValueError, AttributeError):
                    tool, args = None, {}
                ok, text = True, ""
                if tool == "__hello__":
                    pass
                elif tool == "__warmup__":
                    m._warmup(repo)
                elif tool in handlers:
                    with call_lock:
                        try:
                            conn.send_bytes(b'{"started": true}')
                        except OSError:
                            return
                        try:
                            text = handlers[tool](args)
                        except Exception as e:   # error de uso legible: va al agente
                            ok, text = False, str(e)
                        with st_lock:
                            state["last"] = time.monotonic()
                        # la respuesta sale dentro del lock: la salida no puede colarse antes
                        try:
                            conn.send_bytes(json.dumps({"ok": ok, "text": text, "pid": pid,
                                                        "mem": m._mem_mb()}).encode())
                        except OSError:
                            return
                    continue
                else:
                    ok, text = False, f"Unknown tool: {tool}"
                try:
                    conn.send_bytes(json.dumps({"ok": ok, "text": text, "pid": pid,
                                                "mem": m._mem_mb()}).encode())
                except OSError:
                    return
        finally:
            conn.close()
            with st_lock:
                state["clients"] -= 1
            log.info("shared worker pid %d: session left", pid)

    threading.Thread(target=reaper, daemon=True, name="reaper").start()
    while True:
        try:
            conn = listener.accept()
        except (AuthenticationError, OSError, EOFError):
            if closing.is_set():
                time.sleep(60)   # quit_ termina el proceso
            continue   # cliente sin la clave o que se fue a medias
        with st_lock:
            state["clients"] += 1
            state["served"] = True
            state["last"] = time.monotonic()
        threading.Thread(target=handle, args=(conn,), daemon=True, name="session").start()
