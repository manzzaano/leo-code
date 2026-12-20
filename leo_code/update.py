"""Versiones nuevas: avisar de ellas y actualizar con un solo comando, sea cual sea la instalación.

Quien usa leo-mcp lo pide de mil maneras ("actualiza", "reinstala", "sube de versión") y su
agente tiene que acertar sin conocer cómo se instaló. `leo-mcp update` lo averigua:
  uv tool → `uv pip install --upgrade-package leo-mcp` dentro del entorno de la tool
  pipx    → `pipx runpip leo-mcp install --upgrade leo-mcp`
  pip     → `python -m pip install --upgrade leo-mcp`
  npx/uvx → corren desde una caché con la versión fija: explica cómo pasar a una instalación
            que se actualiza
  editable (checkout de desarrollo) → git pull
Siempre EN EL SITIO y solo leo-mcp (sus dependencias, si la nueva versión las pide): en
Windows un ejecutable en marcha no se puede borrar, y `uv tool install leo-mcp@latest` o
`pipx install --force` recrean el entorno entero, con su python.exe en uso por las sesiones
abiertas: fallaban a medias y dejaban leo-mcp sin poder importarse (probado). Con pip, el
lanzador leo-mcp.exe en uso tampoco se deja reemplazar: si lo está, no se toca nada y se
explica qué hacer. La ruta del ejecutable y del intérprete no cambia, así que la config del
cliente y los hooks siguen valiendo.

El aviso: el servidor pregunta a PyPI en segundo plano como mucho una vez al día (solo el
nombre del paquete, nada del usuario; LEO_UPDATE_CHECK=0 lo apaga) y la primera respuesta
de cada sesión, y el contexto de inicio de sesión, lo dicen si hay versión nueva.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from leo_code import __version__

PYPI_URL = "https://pypi.org/pypi/leo-mcp/json"
_CHECK_EVERY_S = 24 * 3600
_RETRY_FAILED_S = 6 * 3600   # sin red: no volver a intentarlo en cada arranque


def _cache_dir() -> Path:
    if os.getenv("LEO_CACHE_DIR"):
        return Path(os.environ["LEO_CACHE_DIR"])
    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "leo-mcp" / "cache"
    return Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache") / "leo-mcp"


def _state_path() -> Path:
    return _cache_dir() / "update-check.json"


def _ver(v) -> tuple[int, ...] | None:
    """"0.5.3" → (0, 5, 3). Una prerelease o algo raro no cuenta como versión nueva."""
    try:
        return tuple(int(p) for p in str(v).split("."))
    except ValueError:
        return None


def _newer(latest, current: str = __version__) -> bool:
    a, b = _ver(latest), _ver(current)
    return bool(a and b and a > b)


def _read_state() -> dict:
    try:
        d = json.loads(_state_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(d: dict) -> None:
    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def newer_known() -> str | None:
    """La versión nueva que ya se sabe que existe, sin red."""
    latest = _read_state().get("latest")
    return latest if _newer(latest) else None


def _fetch_latest(timeout: float = 3.0) -> str | None:
    import urllib.request
    req = urllib.request.Request(PYPI_URL, headers={"User-Agent": f"leo-mcp/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["info"]["version"]


def refresh(force: bool = False) -> str | None:
    """Pregunta a PyPI si toca (o si force) y devuelve la versión nueva, si la hay."""
    if os.getenv("LEO_UPDATE_CHECK") == "0":
        return None
    st = _read_state()
    wait = _CHECK_EVERY_S if st.get("ok", True) else _RETRY_FAILED_S
    if not force and time.time() - float(st.get("checked", 0) or 0) < wait:
        return newer_known()
    try:
        latest = _fetch_latest()
        _write_state({"checked": time.time(), "latest": latest, "ok": True})
    except Exception:   # sin red, proxy, PyPI caído: el aviso es un extra, nunca un error
        _write_state({**st, "checked": time.time(), "ok": False})
    return newer_known()


def refresh_bg() -> None:
    threading.Thread(target=refresh, daemon=True, name="update-check").start()


# ───────────────────────────── cómo se instaló ─────────────────────────────

def _editable() -> str | None:
    """Ruta del checkout si leo_code se importa desde fuera de site-packages (pip install -e,
    PYTHONPATH): el metadato del paquete puede ser de otra instalación."""
    import site
    import leo_code
    pkg = Path(leo_code.__file__).resolve().parent.parent
    sites = [*site.getsitepackages(), site.getusersitepackages()]
    if not any(_same(pkg, Path(s)) for s in sites if s):
        return str(pkg)
    from importlib import metadata
    try:
        raw = metadata.distribution("leo-mcp").read_text("direct_url.json")
        d = json.loads(raw or "{}")
    except Exception:
        return None
    if d.get("dir_info", {}).get("editable"):
        return d.get("url", "").removeprefix("file:///").removeprefix("file://") or "?"
    return None


def _uv_tool_dir() -> Path | None:
    uv = shutil.which("uv")
    if not uv:
        return None
    try:
        out = subprocess.run([uv, "tool", "dir"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return False


def install_method() -> str:
    """'dev', 'uv', 'pipx', 'ephemeral' o 'pip'."""
    if _editable():
        return "dev"
    prefix = Path(sys.prefix)
    tools = _uv_tool_dir()
    if tools and _same(prefix, tools / "leo-mcp"):
        return "uv"
    if prefix.parent.name == "venvs" and "pipx" in {p.name for p in prefix.parents}:
        return "pipx"
    from leo_code.cli import _ephemeral
    if _ephemeral(sys.executable):
        return "ephemeral"
    return "pip"


def _extras() -> str:
    import importlib.util
    return "[semantic]" if importlib.util.find_spec("sentence_transformers") else ""


def update_command(method: str | None = None) -> str:
    """Lo que hay que ejecutar para actualizar, en una línea (para el aviso al agente)."""
    method = method or install_method()
    if method == "ephemeral":
        return "uv tool install leo-mcp@latest` and then `leo-mcp init --user"
    if method == "dev":
        return "git pull"
    if method == "pip" and os.name == "nt":
        # pip no puede reemplazar el leo-mcp.exe con el que se lanza el propio update
        return f'"{sys.executable}" -m leo_code.cli update'
    return "leo-mcp update"


def notice() -> str | None:
    """El aviso de versión nueva, si se sabe de una. Sin red."""
    if os.getenv("LEO_UPDATE_CHECK") == "0":
        return None
    latest = newer_known()
    if not latest:
        return None
    return (f"[leo-mcp {latest} is available; this session runs {__version__}. Tell the user. "
            f"To update, run `{update_command()}` in a terminal. Sessions already open keep "
            f"{__version__} until they are restarted.]")


# ───────────────────────────── leo-mcp update ─────────────────────────────

def _busy_launchers() -> list[str]:
    """En Windows, los lanzadores .exe de pip de este entorno que algún proceso tiene abiertos.
    Se prueba renombrándolos y devolviéndolos: si no se dejan, pip tampoco podrá."""
    if os.name != "nt":
        return []
    import sysconfig
    busy = []
    for exe in Path(sysconfig.get_path("scripts")).glob("leo*.exe"):
        probe = exe.with_name(exe.name + ".probe")
        try:
            os.rename(exe, probe)
        except OSError:
            busy.append(exe.name)
            continue
        try:
            os.rename(probe, exe)
        except OSError:
            busy.append(exe.name)   # no debería pasar; que se vea antes que perder el exe
    return busy


def _installed_version() -> str | None:
    """La versión que hay ahora en disco (la de este proceso es la vieja). En el proceso:
    la metadata se lee de disco en cada consulta, y sys.executable puede ser el lanzador."""
    import importlib
    from importlib import metadata
    importlib.invalidate_caches()
    try:
        return metadata.version("leo-mcp")
    except metadata.PackageNotFoundError:
        return None


def cmd_update(args) -> int:
    check_only = getattr(args, "check", False)
    latest = refresh(force=True)
    if os.getenv("LEO_UPDATE_CHECK") == "0" and not latest:
        try:
            latest = _fetch_latest()   # pedido a mano: se pregunta aunque el aviso esté apagado
            latest = latest if _newer(latest) else None
        except Exception:
            pass
    if check_only:
        print(f"leo-mcp {latest} is available (installed: {__version__}). Update: `{update_command()}`"
              if latest else f"leo-mcp {__version__} is the latest version.")
        return 0

    method = install_method()
    spec = f"leo-mcp{_extras()}"
    if method == "dev":
        print(f"leo-mcp runs from a development checkout ({_editable()}): update it with `git pull`.")
        return 0
    if method == "ephemeral":
        print(f"This leo-mcp ({__version__}) runs from a temporary npx/uvx cache with a fixed version,"
              " so there is nothing to update in place. For an install that `leo-mcp update` keeps"
              " current:\n"
              "  uv tool install leo-mcp@latest\n"
              "  leo-mcp init --user        # Claude Code; other clients: leo-mcp init --client <name>\n"
              "With npx, `npx -y leo-mcp@latest` in the client config always starts the latest version.")
        return 0
    if method == "uv":
        uv = shutil.which("uv")
        if not uv:
            print("leo-mcp is a uv tool but `uv` is not on PATH; run: uv tool install leo-mcp@latest",
                  file=sys.stderr)
            return 1
        cmd = [uv, "pip", "install", "--python", sys.executable, "--upgrade-package", "leo-mcp", spec]
    elif method == "pipx":
        cmd = [shutil.which("pipx") or "pipx", "runpip", "leo-mcp", "install", "--upgrade",
               "--upgrade-strategy", "only-if-needed", spec]
    else:
        if os.name == "nt" and Path(sys.argv[0]).suffix.lower() == ".exe" or (
                os.name == "nt" and Path(sys.argv[0]).stem.lower() == "leo-mcp"):
            print("On Windows pip cannot replace leo-mcp.exe while it runs, and this command is"
                  f" running from it. Run instead:\n  {update_command('pip')}")
            return 1
        busy = _busy_launchers()
        if busy:
            print(f"Not updated: {', '.join(busy)} is in use by open sessions, and Windows does not let"
                  " pip replace it (pip would leave leo-mcp half-installed). Nothing was changed.\n"
                  "Close the sessions that use leo-mcp (Claude Code, Cursor...) and run again:\n"
                  f"  {update_command('pip')}")
            return 1
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--upgrade-strategy",
               "only-if-needed", spec]
    print("running: " + " ".join(cmd), flush=True)
    try:
        code = subprocess.run(cmd).returncode
    except OSError as e:
        print(f"could not run it: {e}", file=sys.stderr)
        return 1
    if code != 0:
        print(f"the update failed (exit {code}); leo-mcp {__version__} is still installed.",
              file=sys.stderr)
        return code
    now = _installed_version() or "?"
    _write_state({"checked": time.time(), "latest": now if _ver(now) else latest, "ok": True})
    if now == __version__:
        print(f"leo-mcp {now} is already the latest version.")
    else:
        print(f"leo-mcp updated: {__version__} -> {now}.\n"
              "New sessions use it right away; sessions already open keep the old version until"
              " you restart them. The client config and hooks need no changes.")
    return 0
