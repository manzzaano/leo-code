"""Versiones nuevas: avisar de ellas y actualizar con un solo comando, sea cual sea la instalación.

Quien usa leo-mcp lo pide de mil maneras ("actualiza", "reinstala", "sube de versión") y su
agente tiene que acertar sin conocer cómo se instaló. `leo-mcp update` lo averigua:
  uv tool → `uv pip install --upgrade-package leo-mcp` dentro del entorno de la tool
  pipx    → `pipx runpip leo-mcp install --upgrade leo-mcp`
  pip     → `python -m pip install --upgrade leo-mcp` (`uv pip` si el venv no trae pip)
  npx/uvx → corren desde una caché con la versión fija: explica cómo pasar a una instalación
            que se actualiza
  editable (checkout de desarrollo) → git pull
Siempre EN EL SITIO y solo leo-mcp (sus dependencias, si la nueva versión las pide): en
Windows un ejecutable en marcha no se puede borrar, y `uv tool install leo-mcp@latest` o
`pipx install --force` recrean el entorno entero, con su python.exe en uso por las sesiones
abiertas: fallaban a medias y dejaban leo-mcp sin poder importarse (probado). Con pip y pipx,
el leo-mcp.exe del entorno en uso tampoco se deja reemplazar: si lo está, no se toca nada y
se explica qué hacer. La ruta del ejecutable y del intérprete no cambia, así que la config del
cliente y los hooks siguen valiendo.

El aviso: el servidor pregunta a PyPI en segundo plano como mucho una vez al día (solo el
nombre del paquete, nada del usuario; LEO_UPDATE_CHECK=0 lo apaga) y la primera respuesta
de cada sesión, y el contexto de inicio de sesión, lo dicen si hay versión nueva.
"""
from __future__ import annotations

import json
import os
import re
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


def check_failed() -> bool:
    """La última consulta a PyPI falló (sin red, proxy...): no se sabe si hay versión nueva."""
    return _read_state().get("ok") is False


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

def _outside_site() -> str | None:
    """Carpeta desde la que se importa leo_code si no es un site-packages (pip install -e,
    PYTHONPATH, --target): el metadato del paquete puede ser de otra instalación."""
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


def _editable() -> str | None:
    """El checkout de desarrollo (con .git) desde el que corre leo-mcp, si es el caso."""
    src = _outside_site()
    return src if src and src != "?" and (Path(src) / ".git").exists() else None


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return False


def install_method() -> str:
    """'dev', 'path', 'uv', 'pipx', 'ephemeral' o 'pip'. Sin subprocesos ni red: se llama
    también desde el servidor y el hook de inicio."""
    src = _outside_site()
    if src:
        return "dev" if _editable() else "path"
    prefix = Path(sys.prefix)
    if (prefix / "uv-receipt.toml").exists():     # uv tool, esté o no uv en el PATH
        return "uv"
    if (prefix / "pipx_metadata.json").exists():  # pipx, con su PIPX_HOME que sea
        return "pipx"
    from leo_code.cli import _ephemeral
    if _ephemeral(sys.executable):
        return "ephemeral"
    return "pip"


def _extras() -> str:
    import importlib.util
    return "[semantic]" if importlib.util.find_spec("sentence_transformers") else ""


def _python_cmd(for_human: bool = False) -> str:
    """El comando con este intérprete. Sin comillas si la ruta no tiene espacios; con ellas,
    PowerShell necesita `& ` delante (pegado tal cual daba ParserError: Token inesperado -m).
    El aviso al agente (for_human=False) va a bash, donde `&` sobra."""
    exe = sys.executable
    if os.name == "nt":
        if for_human:   # PowerShell, la consola por defecto
            return f'& "{exe}" -m leo_code.cli update' if re.search(r"[\s&()';,@$`{}]", exe) \
                else f"{exe} -m leo_code.cli update"
        # el agente lo corre en bash (Git Bash): sin comillas los \ se pierden
        exe = exe.replace("\\", "/")
    return f'"{exe}" -m leo_code.cli update'


def update_command(method: str | None = None) -> str:
    """Lo que hay que ejecutar para actualizar, en una línea (para el aviso al agente)."""
    method = method or install_method()
    if method == "ephemeral":
        return "uv tool install leo-mcp@latest` and then `leo-mcp init --user"
    if method == "dev":
        return "git pull"
    if method in ("pip", "path"):
        # el venv puede no estar activado, y en Windows pip no reemplaza el leo-mcp.exe
        # desde el que se lanzaría el propio update
        return _python_cmd()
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
    """En Windows, los leo*.exe de este entorno que algún proceso está ejecutando: pip no puede
    reemplazarlos y dejaría la instalación a medias. Se prueba abriéndolos para escribir (un
    ejecutable en marcha no se deja), sin moverlos ni cambiarlos."""
    if os.name != "nt":
        return []
    import sysconfig
    busy = []
    for exe in Path(sysconfig.get_path("scripts")).glob("leo*.exe"):
        try:
            with open(exe, "r+b"):
                pass
        except PermissionError:
            busy.append(exe.name)
        except OSError:
            pass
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


def _unpin_uv_receipt() -> None:
    """`uv tool install leo-mcp==X` deja X en el recibo de la tool, y un `uv tool upgrade`
    posterior volvería a X. Tras actualizar, se quita esa versión fija."""
    import re
    p = Path(sys.prefix) / "uv-receipt.toml"
    try:
        s = p.read_text(encoding="utf-8")
    except OSError:
        return
    new = re.sub(r'(\{\s*name\s*=\s*"leo-mcp"[^}\n]*?),\s*specifier\s*=\s*"[^"]*"', r"\1", s)
    if new != s:
        try:
            p.write_text(new, encoding="utf-8")
        except OSError:
            pass


def _has_pip() -> bool:
    import importlib.util
    return importlib.util.find_spec("pip") is not None


def cmd_update(args) -> int:
    check_only = getattr(args, "check", False)
    latest = refresh(force=True)
    failed = check_failed()
    if os.getenv("LEO_UPDATE_CHECK") == "0" and not latest:
        try:
            latest = _fetch_latest()   # pedido a mano: se pregunta aunque el aviso esté apagado
            latest = latest if _newer(latest) else None
            failed = False
        except Exception:
            failed = True
    if check_only:
        if latest:
            print(f"leo-mcp {latest} is available (installed: {__version__}). Update: `{update_command()}`")
        elif failed:
            print(f"Could not reach PyPI (no network or a proxy); leo-mcp {__version__} is installed.")
            return 1
        else:
            print(f"leo-mcp {__version__} is the latest version.")
        return 0

    method = install_method()
    spec = f"leo-mcp{_extras()}"
    if method == "dev":
        print(f"leo-mcp runs from a development checkout ({_editable()}): update it with `git pull`.")
        return 0
    if method == "path":
        print(f"leo-mcp is imported from {_outside_site()} (PYTHONPATH or pip --target), not from an"
              " installed package: update that copy, or install it properly with"
              " `uv tool install leo-mcp` and run `leo-mcp init` again.")
        return 1
    if method == "ephemeral":
        print(f"This leo-mcp ({__version__}) runs from a temporary npx/uvx cache with a fixed version,"
              " so there is nothing to update in place. For an install that `leo-mcp update` keeps"
              " current:\n"
              "  uv tool install leo-mcp@latest\n"
              "  leo-mcp init --user        # Claude Code; other clients: leo-mcp init --client <name>\n"
              "With npx, `npx -y leo-mcp@latest` in the client config always starts the latest version.")
        return 0
    if method in ("pip", "pipx") and os.name == "nt":
        if Path(sys.argv[0]).stem.lower().startswith("leo"):
            print("On Windows pip cannot replace leo-mcp.exe while it runs, and this command is"
                  f" running from it. Run instead:\n  {_python_cmd(True)}")
            return 1
        busy = _busy_launchers()
        if busy:
            print(f"Not updated: {', '.join(busy)} is in use by open sessions, and Windows does not let"
                  " pip replace it (it would leave leo-mcp half-installed). Nothing was changed.\n"
                  "Close the sessions that use leo-mcp (Claude Code, Cursor...) and run again:\n"
                  f"  {_python_cmd(True)}")
            return 1
    if method == "uv" or (method == "pip" and not _has_pip()):
        uv = shutil.which("uv")
        if not uv:
            print("`uv` is not on PATH, and this environment needs it to update (it has no pip)."
                  " Install uv (https://docs.astral.sh/uv/) and run this again.", file=sys.stderr)
            return 1
        cmd = [uv, "pip", "install", "--python", sys.executable, "--upgrade-package", "leo-mcp", spec]
    elif method == "pipx":
        # sin --upgrade-strategy: pipx puede usar uv por debajo, y uv no lo acepta
        cmd = [shutil.which("pipx") or "pipx", "runpip", Path(sys.prefix).name, "install",
               "--upgrade", spec]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", spec]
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
    if method == "uv":
        _unpin_uv_receipt()
    now = _installed_version() or "?"
    if _ver(now):
        _write_state({"checked": time.time(), "latest": max(now, latest or now, key=_ver), "ok": True})
    if now == __version__ and latest and _newer(latest):
        print(f"leo-mcp is still {now}: the installer found no newer version that fits this Python"
              f" ({sys.version.split()[0]}), although PyPI has {latest}.")
        return 1
    if now == __version__:
        print(f"leo-mcp {now} is already the latest version.")
    else:
        print(f"leo-mcp updated: {__version__} -> {now}.\n"
              "New sessions use it right away; sessions already open keep the old version until"
              " you restart them. The client config and hooks need no changes.")
    return 0
