"""leo-mcp — CLI del producto.

  leo-mcp [serve]            servidor MCP por stdio (lo que lanza el cliente MCP)
  leo-mcp index [repo]       indexa y enseña qué ve leo-mcp (lenguajes, símbolos más usados)
  leo-mcp doctor [repo]      comprueba la instalación y da el snippet de configuración
  leo-mcp init [--client X]  registra leo-mcp en la config MCP del proyecto
  leo-mcp init --user        lo registra para el usuario (Claude Code), sin tocar el repo

Salida al usuario en inglés. `serve` no escribe NADA en stdout (canal JSON-RPC).
"""

import argparse
import functools
import json
import os
import re
import platform
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

from leo_code import __version__

CLIENTS = ("claude", "cursor", "opencode", "codex")


@functools.lru_cache(maxsize=1)
def _uv_cache_dir() -> str | None:
    """`uv cache dir` del uv que nos lanzó. `UV` (uv >= 0.6) es la ruta de ese uv y se hereda
    a los hijos; sin ella no nos lanzó uv y no hay nada que preguntar."""
    uv = os.environ.get("UV")
    if not uv:
        return None
    try:
        out = subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def _ephemeral(path: str) -> bool:
    """¿Está en una caché que su dueño borra (`npx`/`uvx`, `uv run --with`, `pipx run`)?
    La doc de uv trata esos entornos como desechables (`uv cache clean`); pipx borra los de
    `pipx run` a los 14 días de crearlos (`TEMP_VENV_EXPIRATION_THRESHOLD_DAYS`).

    Primero un `CACHEDIR.TAG` en una carpeta padre (estándar bford.info/cachedir: «esto es
    caché»; lo escriben uv y pipx en la raíz de su caché). La de la raíz de un venv
    (`pyvenv.cfg`) no cuenta: uv la pone también en venvs y tools permanentes.
    Luego `uv cache dir`; si no, el bucket `archive-v*` donde uv crea esos entornos (no
    documentado), que cubre `uvx --no-cache`: ahí el entorno vive en un temporal sin etiqueta.
    """
    d = os.path.dirname(os.path.abspath(path))
    while True:
        if (os.path.isfile(os.path.join(d, "CACHEDIR.TAG"))
                and not os.path.isfile(os.path.join(d, "pyvenv.cfg"))):
            return True
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    cache = _uv_cache_dir()
    if cache:
        p, c = (os.path.normcase(os.path.abspath(x)) for x in (path, cache))
        try:
            if os.path.commonpath([p, c]) == c:
                return True
        except ValueError:   # otra unidad en Windows
            pass
    return "archive-v" in path.replace("\\", "/")


_EPHEMERAL_WHY = ("leo-mcp is running from a temporary cache (npx, uvx or pipx run)"
                  " that uv or pipx may delete")
_INSTALL_HINT = "`uv tool install leo-mcp` (or `pipx install leo-mcp`)"


def _launch_through_python(exe: str) -> bool:
    """Windows y leo-mcp instalado con pip en este entorno: la config arranca `python -m`.
    Con el lanzador leo-mcp.exe en marcha (una sesión abierta) pip no puede reemplazarlo y
    `leo-mcp update` no podría actualizar; python.exe no lo toca una actualización de leo-mcp.
    Las tools de uv y pipx no hacen falta: sus lanzadores en marcha están fuera del entorno."""
    if os.name != "nt":
        return False
    here = shutil.which("leo-mcp", path=sysconfig.get_path("scripts"))
    if not here or os.path.normcase(os.path.abspath(exe)) != os.path.normcase(os.path.abspath(here)):
        return False
    from leo_code.update import install_method
    return install_method() in ("pip", "dev")


def _launch() -> list[str]:
    """Comando que el cliente MCP ejecutará.

    El `leo-mcp` del entorno que está corriendo y, si no, el del PATH (uv tool install / pip):
    arranca sin red y es esta misma versión. Si no, uvx con la versión publicada fijada, como
    el launcher npm (o LEO_MCP_FROM). Un binario dentro de la caché de uv (lo que ve un `uvx`
    efímero) no vale: uv puede borrarlo y la config quedaría rota.
    """
    for exe in (shutil.which("leo-mcp", path=sysconfig.get_path("scripts")), shutil.which("leo-mcp")):
        if exe and not _ephemeral(exe):
            if _launch_through_python(exe):
                return [sys.executable, "-m", "leo_code.cli"]
            return [exe]
    return ["uvx", "--from", os.environ.get("LEO_MCP_FROM", f"leo-mcp=={__version__}"), "leo-mcp"]


def _quiet_index(repo: str) -> dict | None:
    """ensure_structural con los print() del indexer desviados a stderr."""
    from leo_code import engine
    real, sys.stdout = sys.stdout, sys.stderr
    try:
        return engine.ensure_structural(repo)
    finally:
        sys.stdout = real


def cmd_serve(_args) -> int:
    from leo_code.server.mcp_server import run_stdio
    run_stdio()
    return 0


def cmd_index(args) -> int:
    from leo_code import engine
    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        print(f"not a directory: {repo}", file=sys.stderr)
        return 2
    try:
        stats = _quiet_index(repo)
    except ValueError as e:   # carpeta sin git demasiado grande: el mensaje dice qué hacer
        print(str(e), file=sys.stderr)
        return 2
    caps = engine._repo_caps(engine._get_indexer(), repo)
    if not caps:
        print(f"No indexable source files found in {repo}.")
        return 1
    langs = stats["by_language"] if stats else {}
    how = f"{stats['action']} in {stats['seconds']}s" if stats else "already up to date"
    print(f"leo-mcp indexed {repo}  ({how})")
    print(f"  {len(caps):,} symbols in {len({c.file_path for c in caps}):,} files")
    for lang, n in langs.items():
        print(f"    {lang:<12}{n:>8,}")
    from leo_code.core.graphquery import GraphQuery
    gq = GraphQuery({c.id: c for c in caps})
    # por nombre: los callers se cuentan por nombre, y las sobrecargas (`fromJson` x 5 en gson)
    # llenaban la lista con el mismo símbolo
    defs: dict[str, list] = {}
    for c in caps:
        if c.type not in ("module", "file_header", "variable", "constant"):
            defs.setdefault(c.name, []).append(c)
    n_callers = {name: len({x.name for x in gq._callers_of(name)}) for name in defs}
    hubs = [n for n in sorted(defs, key=lambda n: (-n_callers[n], n))[:5] if n_callers[n]]
    if hubs:
        print("  most depended-on (run graph op=guard before touching these):")
        for name in hubs:
            c = min(defs[name], key=lambda d: (d.file_path, d.start_line))
            rel = os.path.relpath(c.file_path, repo).replace("\\", "/")
            more = f" (+{len(defs[name]) - 1} more defs)" if len(defs[name]) > 1 else ""
            print(f"    {name:<32} {n_callers[name]:>3} callers  {rel}:{c.start_line}{more}")
    print(f"  index cache: {engine.repo_index_path(repo)}")
    from leo_code.guard_hook import write_guard_map
    try:   # un proceso de un tiro: el mapa del aviso antes de editar, aquí y ya
        write_guard_map(repo, caps)
    except Exception as e:
        print(f"  could not write the guard map: {e}", file=sys.stderr)
    return 0


def cmd_doctor(args) -> int:
    from importlib import metadata, util
    from leo_code import engine
    ok = True

    def row(name, good, detail):
        nonlocal ok
        ok = ok and good is not False
        mark = {True: "ok ", False: "ERR", None: "-  "}[good]
        print(f"  [{mark}] {name:<11} {detail}")

    print(f"leo-mcp {__version__} doctor")
    from leo_code import update
    newer = update.refresh(force=True)
    if newer:
        row("version", None, f"{newer} is available - run: {update.update_command()}")
    elif os.getenv("LEO_UPDATE_CHECK") == "0":
        row("version", None, "not checked (LEO_UPDATE_CHECK=0); `leo-mcp update --check` asks PyPI")
    elif update.check_failed():
        row("version", None, "could not reach PyPI (no network or a proxy)")
    else:
        row("version", True, "latest")
    py_ok = sys.version_info >= (3, 11)
    row("python", py_ok, f"{platform.python_version()} ({sys.executable})")
    try:
        row("mcp", True, f"{metadata.version('mcp')}")
    except metadata.PackageNotFoundError:
        row("mcp", False, "not installed")
    try:
        from leo_code.core.parser_ts import _parser
        _parser("tsx")
        row("typescript", True, "tree-sitter AST parser (TS/TSX/JS)")
    except Exception as e:
        row("typescript", False, f"tree-sitter unavailable, falling back to regex: {e}")
    row("semantic", None, "on (sentence-transformers)" if engine.SEMANTIC
        else "off (optional: install the leo-mcp[semantic] extra)")
    # El watcher decide si cada llamada re-escanea el repo: sin él, en un árbol grande
    # se pagan segundos por llamada. Diagnosticarlo aquí y no en un cuelgue raro.
    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        pass   # se informa abajo en la fila "repo"; vigilar una ruta que no existe volcaba un traceback
    elif not engine._WATCH:
        row("watch", None, "off (LEO_WATCH=0) - every call rescans the tree")
    elif engine._get_indexer().watch(repo):
        row("watch", True, "filesystem events - a call with no changes does no rescan")
        engine._get_indexer().stop_watch(repo)
    else:
        row("watch", None, "unavailable here - falling back to rescanning the tree "
                           "(watchdog missing, or the OS ran out of watches)")
    # "no me avisa" tiene dos causas posibles y ninguna es obvia: el hook no está
    # instalado, o lo está apagado. Que se vea aquí.
    # Vale el settings del repo (init) o el del usuario (init --user).
    texts = [f.read_text(encoding="utf-8-sig", errors="replace")
             for f in (Path(repo) / ".claude" / "settings.json", _user_settings()) if f.exists()]

    def hook_state(module: str) -> bool | None:
        states = [_hook_python_ok(t, module) for t in texts]
        return True if True in states else (False if False in states else None)

    stale = "points to a Python that no longer exists (re-run: leo-mcp init)"
    idx = hook_state("leo_code.index_hook")
    if os.getenv("LEO_INDEX_HOOK") == "0":
        row("index hook", None, "off (LEO_INDEX_HOOK=0)")
    elif idx:
        row("index hook", True, "indexes a git repo in the background when a session opens")
    elif idx is False:
        row("index hook", None, stale)
    else:
        row("index hook", None, "not installed (run: leo-mcp init --user)")
    installed = hook_state("leo_code.guard_hook")
    if os.getenv("LEO_GUARD_HOOK") == "0":
        row("guard hook", None, "off (LEO_GUARD_HOOK=0)")
    elif installed:
        row("guard hook", True, "warns before editing a symbol whose dependents have no test")
    elif installed is False:
        row("guard hook", None, stale)
    elif _ephemeral(sys.executable):
        row("guard hook", None, f"not installed here (needs {_INSTALL_HINT}, then leo-mcp init)")
    else:
        row("guard hook", None, "not installed here (run: leo-mcp init)")
    row("cache", None, str(engine._CACHE_DIR))
    idx_path = engine.repo_index_path(repo)
    if not os.path.isdir(repo):
        row("repo", False, f"not a directory: {repo}")
    else:
        row("repo", None, f"{repo} - " + ("indexed" if idx_path.exists() else "not indexed yet (run: leo-mcp index)"))
    if util.find_spec("sentence_transformers") and not engine.SEMANTIC:
        row("note", None, "semantic packages installed but off (set LEO_SEMANTIC=1 to use them)")

    launch = " ".join(f'"{a}"' if " " in a else a for a in _launch())   # C:\Users\Mi Usuario
    print("\nAdd leo-mcp to your agent:")
    print(f"  Claude Code   claude mcp add leo-mcp -- {launch}")
    print("  Claude Code, all repos (writes nothing in them)   leo-mcp init --user")
    print(f"  any client    leo-mcp init --client {{{','.join(CLIENTS)}}}")
    print("\n" + ("Ready." if ok else "Fix the ERR rows above."))
    return 0 if ok else 1


def _hook_command(module: str = "leo_code.guard_hook") -> str:
    """Comando de un hook de leo, apuntando a ESTE intérprete.

    No pasa por `npx`/`uvx` a propósito: el hook corre en cada edición y un arranque de
    npx por edición no cabe en el presupuesto (medido con el intérprete directo: 0,28 s
    sobre un índice de 1.220 símbolos). Si mueves o reinstalas el entorno, vuelve a
    ejecutar `leo-mcp init`.
    """
    # Claude Code lanza los hooks con Git Bash en Windows: sin comillas y con `\` bash se
    # come las barras (exit 127). Con comillas y `/` vale en bash y en cmd.
    # ponytail: una ruta POSIX con `\` literal se rompería; no existe en la práctica.
    exe = sys.executable.replace("\\", "/")
    return f'"{exe}" -m {module}'


def _hook_python_ok(settings_text: str, module: str) -> bool | None:
    """None si no hay hook de `module`; si lo hay, ¿existe el python al que apunta?
    Solo buscar el nombre daba "ok" con el entorno borrado o movido."""
    try:
        data = json.loads(settings_text or "{}")
    except json.JSONDecodeError:
        return None
    found = None
    groups = data.get("hooks", {}) if isinstance(data, dict) else {}
    for entries in (groups.values() if isinstance(groups, dict) else []):
        for group in entries if isinstance(entries, list) else []:
            for h in group.get("hooks", []) if isinstance(group, dict) else []:
                cmd = str(h.get("command", "")) if isinstance(h, dict) else ""
                if f"-m {module}" in cmd:
                    exe = cmd.split(f" -m {module}")[0].strip().strip('"')
                    found = found or os.path.exists(exe)
    return found


# MultiEdit también edita: con "Edit|Write" esas ediciones salían sin aviso.
_GUARD_MATCHER = "Edit|Write|MultiEdit"
_OLD_MATCHERS = {"Edit|Write"}   # los que instalaban versiones anteriores: se actualizan


def _install_hook(target: Path, event: str, matcher: str, module: str) -> int:
    """Añade un hook de leo a un settings.json de Claude Code, sin pisar lo que haya.
    Idempotente; si el intérprete cambió de sitio, re-apunta la entrada existente."""
    data, err = _read_config(target)
    if not err:
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            err = '"hooks" is not a JSON object'
        elif not isinstance(hooks.setdefault(event, []), list):
            err = f'"hooks.{event}" is not a list'
    if err:
        print(f"{target}: {err}; not touching it.", file=sys.stderr)
        return 1
    entries = hooks[event]
    command = _hook_command(module)
    for group in entries:
        if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
            continue   # una entrada que no entendemos: no es nuestra, y no se toca
        for h in group.get("hooks", []):
            if isinstance(h, dict) and f"-m {module}" in str(h.get("command", "")):
                # solo si el grupo es solo de leo: cambiarlo dispararía también hooks ajenos
                ours = all(isinstance(x, dict) and "-m leo_code." in str(x.get("command", ""))
                           for x in group.get("hooks", []))
                stale = ours and group.get("matcher") in _OLD_MATCHERS and group.get("matcher") != matcher
                if h.get("command") != command or stale:
                    h["command"] = command   # el entorno cambió de sitio: repuntar
                    if stale:
                        group["matcher"] = matcher
                    _write_json(target, data)
                    print(f"Updated the leo-mcp {event} hook in {target}")
                    return 0
                print(f"leo-mcp {event} hook already in {target}")
                return 0
    entry = {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
    entries.append(entry)
    _write_json(target, data)
    print(f"Added to {target}:")
    print(json.dumps({"hooks": {event: [entry]}}, indent=2))
    return 0


def _install_guard_hook(root: Path) -> int:
    """Añade el hook PreToolUse al settings.json del proyecto, sin pisar lo que haya."""
    target = root / ".claude" / "settings.json"
    code = _install_hook(target, "PreToolUse", _GUARD_MATCHER, "leo_code.guard_hook")
    if code == 0:
        print("  It warns you before Claude edits a symbol whose dependents have no test, and"
              " stays quiet otherwise. It never blocks an edit. Turn it off with LEO_GUARD_HOOK=0"
              " or by deleting those lines.")
    return code


def _maybe_hook(args, root: Path) -> int:
    """El hook es lo que hace que leo hable sin que el agente se acuerde de preguntar.
    Solo Claude Code: es el único harness con PreToolUse."""
    if args.client == "claude" and not getattr(args, "no_hook", False):
        if _ephemeral(sys.executable):
            # El hook apunta a este intérprete (ver _hook_command): desde una caché
            # fallaría en cada edición el día que uv o pipx la borren.
            print(f"Guard hook not installed: {_EPHEMERAL_WHY}. To get it: {_INSTALL_HINT},"
                  " then run `leo-mcp init` again.")
            return 0
        return _install_guard_hook(root)
    return 0


def _read_config(target: Path) -> tuple[dict | None, str | None]:
    """(datos, None) o (None, motivo). Nunca reescribir una config que no entendemos:
    se perderían otros servers o ajustes del usuario. Acepta BOM (Notepad, PowerShell 5)."""
    if not target.exists():
        return {}, None
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return None, f"not valid JSON ({e})"
    if not isinstance(data, dict):
        return None, "the top level is not a JSON object"
    return data, None


def _write_json(target: Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    # ensure_ascii=False: el texto del usuario (año, ruta con ñ) queda como lo escribió.
    # Atómico: un proceso muerto a mitad no deja el settings.json del usuario truncado.
    # Finales de línea: los que ya tenía el archivo (en Windows salía siempre CRLF).
    nl = "\n"
    try:
        if b"\r\n" in target.read_bytes()[:4096]:
            nl = "\r\n"
    except OSError:
        pass
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline=nl) as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, target)


def _user_settings() -> Path:
    return Path.home() / ".claude" / "settings.json"


def _register_user_mcp(launch: list[str]) -> str:
    """Registra el MCP con scope user a través del CLI de Claude Code, que es el dueño de
    ~/.claude.json (lo reescribe mientras corre: editarlo a mano pisaría o sería pisado).
    Devuelve "added", "exists" o "manual". Un registro existente no se toca nunca: puede
    llevar variables de entorno del usuario."""
    claude = shutil.which("claude")
    if claude:
        try:
            out = subprocess.run([claude, "mcp", "add", "--scope", "user", "leo-mcp", "--", *launch],
                                 capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            out = None
        if out is not None and out.returncode == 0:
            print("Added leo-mcp to Claude Code (user scope, all your projects).")
            return "added"
        if out is not None and "already exists" in f"{out.stdout}{out.stderr}":
            print("leo-mcp is already registered in Claude Code (user scope); leaving it as is.")
            return "exists"
    shown = " ".join(f'"{a}"' if " " in a else a for a in launch)
    print("Register the MCP server by running:\n"
          f"  claude mcp add --scope user leo-mcp -- {shown}")
    return "manual"


def _init_user(args) -> int:
    """`init --user`: servidor + aviso antes de editar + índice al abrir sesión, para todos
    los repos del usuario y sin escribir nada en ninguno."""
    if args.client != "claude":
        print("--user is only supported for Claude Code (--client claude).", file=sys.stderr)
        return 2
    _register_user_mcp(_launch())
    if getattr(args, "no_hook", False):
        return 0
    if _ephemeral(sys.executable):
        print(f"Hooks not installed: {_EPHEMERAL_WHY}. To get them: {_INSTALL_HINT},"
              " then run `leo-mcp init --user` again.")
        return 0
    target = _user_settings()
    code = _install_hook(target, "PreToolUse", _GUARD_MATCHER, "leo_code.guard_hook")
    if code:
        return code
    code = _install_hook(target, "SessionStart", "startup|resume", "leo_code.index_hook")
    if code == 0:
        print("  PreToolUse warns before Claude edits a symbol whose dependents have no test"
              " (off: LEO_GUARD_HOOK=0). SessionStart indexes a git repo in the background when"
              " a session opens (off: LEO_INDEX_HOOK=0). Neither ever blocks Claude.")
    return code


def _remove_hooks(target: Path) -> int:
    """Quita de un settings.json los hooks de leo (`-m leo_code.`), sin tocar los ajenos.
    Devuelve cuántos quitó, o -1 si el archivo no se entiende (y no se toca)."""
    data, err = _read_config(target)
    if err:
        print(f"{target}: {err}; not touching it. Remove the leo_code hooks by hand.", file=sys.stderr)
        return -1
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    removed = 0
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        kept_groups = []
        for group in entries:
            inner = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(inner, list):
                kept_groups.append(group)
                continue
            kept = [h for h in inner if not (isinstance(h, dict) and "-m leo_code." in str(h.get("command", "")))]
            removed += len(inner) - len(kept)
            if kept or len(kept) == len(inner):   # un grupo ajeno, aunque esté vacío, se queda
                group["hooks"] = kept
                kept_groups.append(group)
        if kept_groups or not entries:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    if removed:
        if not hooks and removed:
            del data["hooks"]
        _write_json(target, data)
        print(f"Removed {removed} leo-mcp hook(s) from {target}")
    return removed


def _remove(args) -> int:
    """`init --remove`: deshace `init` (antes de desinstalar el paquete: si no, los hooks
    quedan y fallan en cada edición con ModuleNotFoundError)."""
    code = 0
    if getattr(args, "user", False):
        if _remove_hooks(_user_settings()) < 0:
            code = 1
        claude = shutil.which("claude")
        out = None
        if claude:
            try:
                out = subprocess.run([claude, "mcp", "remove", "--scope", "user", "leo-mcp"],
                                     capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                out = None
        if out is not None and out.returncode == 0:
            print("Removed leo-mcp from Claude Code (user scope).")
        elif out is not None and re.search(r"not found|no mcp server|does not exist",
                                           f"{out.stdout}{out.stderr}", re.I):
            print("leo-mcp was not registered in Claude Code (user scope).")
        else:
            print("Unregister the MCP server by running:\n  claude mcp remove --scope user leo-mcp")
    else:
        root = Path(args.repo).resolve()
        if _remove_hooks(root / ".claude" / "settings.json") < 0:
            code = 1
        target, key = {"claude": (root / ".mcp.json", "mcpServers"),
                       "cursor": (root / ".cursor" / "mcp.json", "mcpServers"),
                       "opencode": (root / "opencode.json", "mcp")}.get(args.client, (None, None))
        if target is not None and target.exists():
            data, err = _read_config(target)
            if err:
                print(f"{target}: {err}; not touching it. Remove the leo-mcp entry by hand.", file=sys.stderr)
                code = 1
            elif isinstance(data.get(key), dict) and "leo-mcp" in data[key]:
                del data[key]["leo-mcp"]
                _write_json(target, data)
                print(f"Removed leo-mcp from {target}")
    from leo_code import engine
    if code:
        return code   # algo no se pudo quitar: no decir que ya no está configurado
    print("\nleo-mcp is no longer configured here. To uninstall the package too:\n"
          "  uv tool uninstall leo-mcp      (or: pip uninstall leo-mcp)\n"
          f"The index cache can be deleted: {engine._CACHE_DIR}")
    return code


def cmd_init(args) -> int:
    if getattr(args, "remove", False):
        return _remove(args)
    if getattr(args, "user", False):
        return _init_user(args)
    root = Path(args.repo).resolve()
    launch = _launch()
    if args.client == "codex":
        print("Add this to ~/.codex/config.toml:\n")
        print("[mcp_servers.leo-mcp]")
        # json.dumps escapa como una cadena básica de TOML (rutas de Windows con \)
        print(f"command = {json.dumps(launch[0])}")
        print("args = [" + ", ".join(json.dumps(a) for a in launch[1:]) + "]")
        # la doc de Codex da 10 s de arranque; uvx en frío tarda ~10 s en responder
        print("startup_timeout_sec = 60")
        return 0
    std = {"command": launch[0], "args": launch[1:]}
    target, key, entry = {
        "claude": (root / ".mcp.json", "mcpServers", std),
        "cursor": (root / ".cursor" / "mcp.json", "mcpServers", std),
        "opencode": (root / "opencode.json", "mcp", {"type": "local", "command": launch, "enabled": True}),
    }[args.client]
    manual = json.dumps({key: {"leo-mcp": entry}}, indent=2)
    data, err = _read_config(target)
    if not err and not isinstance(data.setdefault(key, {}), dict):
        err = f'"{key}" is not a JSON object'
    if err:
        print(f"{target}: {err}; not touching it. Add manually:\n{manual}", file=sys.stderr)
        return 1
    servers = data[key]
    old = servers.get("leo-mcp")
    if isinstance(old, dict) and ("url" in old or old.get("type", "stdio") not in ("stdio", "local")):
        # Una entrada remota (http/sse) con `command` añadido la sigue leyendo el cliente
        # como remota (probado con Claude Code): "Updated" sería mentira. leo-mcp solo
        # habla stdio, así que es un montaje propio del usuario (proxy, túnel): no se toca.
        print(f"leo-mcp in {target} points to a remote server ({old.get('url', old.get('type'))});"
              f" leaving it as is. To run it locally, replace that entry with:\n{manual}")
        return _maybe_hook(args, root)
    # Repuntar una config vieja (p. ej. la de 0.3.0 a git+https) sin perder las claves
    # que haya puesto el usuario, como `env`.
    new = {**old, **entry} if isinstance(old, dict) else entry
    if old == new:
        # Sin return: quien ya tenía el server configurado es justo quien aún no tiene
        # el hook, y salir aquí dejaba a todos los usuarios previos sin él.
        print(f"leo-mcp is already configured in {target}")
        return _maybe_hook(args, root)
    servers["leo-mcp"] = new
    _write_json(target, data)
    done = "Updated leo-mcp in" if old else "Added leo-mcp to"
    print(f"{done} {target}. Restart {args.client} to load it.")
    return _maybe_hook(args, root)


def main(argv: list[str] | None = None) -> int:
    # Antes de imprimir nada: el texto del producto lleva `·`/`→` y la consola de
    # Windows fuera de inglés es cp1252/cp437. `serve` re-envuelve stdout aparte.
    from leo_code.logging_config import utf8_console
    utf8_console()
    ap = argparse.ArgumentParser(prog="leo-mcp", description="Call graph + AST context for coding agents, over MCP.")
    ap.add_argument("--version", action="version", version=f"leo-mcp {__version__}")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the MCP server on stdio (default)")
    for name, help_ in (("index", "index a repo and show what leo-mcp sees"),
                        ("doctor", "check the installation and print the config snippet")):
        sub.add_parser(name, help=help_).add_argument("repo", nargs="?", default=".")
    p = sub.add_parser("init", help="register leo-mcp in a project's MCP config")
    p.add_argument("--client", choices=CLIENTS, default="claude")
    p.add_argument("--user", action="store_true",
                   help="register for your user in Claude Code (all repos), writing nothing in the repo")
    p.add_argument("--no-hook", action="store_true",
                   help="do not install the hooks (Claude Code only)")
    p.add_argument("--remove", action="store_true",
                   help="undo init: remove leo-mcp's hooks and MCP entry (with --user, the user-wide ones)."
                        " Run it before uninstalling the package")
    p.add_argument("repo", nargs="?", default=".")
    p = sub.add_parser("update", help="update leo-mcp to the latest version, however it was installed")
    p.add_argument("--check", action="store_true", help="only say whether a newer version exists")
    args = ap.parse_args(argv)
    if args.cmd not in (None, "serve"):
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(errors="replace")  # consolas cp1252 de Windows
    from leo_code.update import cmd_update
    handler = {"index": cmd_index, "doctor": cmd_doctor, "init": cmd_init,
               "update": cmd_update}.get(args.cmd, cmd_serve)
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
