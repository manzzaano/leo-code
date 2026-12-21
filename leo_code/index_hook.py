"""index_hook — al abrir sesión en un repo git, indexa en segundo plano.

Hook `SessionStart` de Claude Code (lo instala `leo-mcp init --user`). El aviso antes de
editar (guard_hook) nunca construye índice; sin este hook se quedaría mudo en un repo
nuevo hasta que el agente llamara a get_context o graph.

Y en ese mismo repo añade al contexto del agente cómo usar leo-mcp (F3, informe de uso
09/12: en 56 sesiones ninguna llamada; las tools llegaban diferidas y la regla de usarlas no
estaba en el CLAUDE.md de esa máquina). LEO_SESSION_HINT=0 lo calla.

Reglas duras, todas con test:
  · En stdout SOLO esa indicación, y solo en un repo git: en SessionStart entra en el contexto.
  · NUNCA sale con código != 0 (payloads basura incluidos).
  · NO espera al indexado: lo lanza desacoplado y sale.
  · LEO_INDEX_HOOK=0 lo apaga.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _spawn(cmd: list[str]) -> None:
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                               | subprocess.CREATE_NO_WINDOW)
    else:
        kw["start_new_session"] = True
    subprocess.Popen(cmd, **kw)


_RECENT_S = 120


def _claim(repo: str) -> bool:
    """¿Toca lanzar el indexado de `repo`? No si otra sesión lo lanzó hace menos de
    _RECENT_S: abrir varias sesiones a la vez en el mismo repo lanzaba un indexado por
    sesión, cada uno con el índice entero en memoria. Ante cualquier fallo, sí (es una
    optimización, no un candado)."""
    import hashlib
    import time
    from leo_code.update import _cache_dir
    key = hashlib.sha256(os.path.normcase(os.path.abspath(repo)).encode("utf-8", "surrogatepass"))
    stamp = _cache_dir() / "run" / f"index-hook-{key.hexdigest()[:16]}"
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.close(os.open(stamp, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            if time.time() - stamp.stat().st_mtime < _RECENT_S:
                return False
            os.utime(stamp)
            return True
    except OSError:
        return True


def run(payload: dict) -> list[str] | None:
    """Lanza el indexado si `cwd` es la raíz de un repo git. Devuelve el comando o None."""
    if os.getenv("LEO_INDEX_HOOK") == "0" or not isinstance(payload, dict):
        return None
    cwd = payload.get("cwd")
    # ponytail: solo la raíz del repo (como el hook de craft); subir hasta .git si alguien
    # abre sesiones en subcarpetas
    # Solo rutas absolutas: una vacía o relativa se resolvería contra la carpeta de ESTE
    # proceso e indexaría otro repo.
    if (not isinstance(cwd, str) or not os.path.isabs(cwd)
            or not os.path.exists(os.path.join(cwd, ".git"))):
        return None
    # Un home con dotfiles en git: indexaría todo el home en cada sesión abierta ahí.
    if os.path.normcase(os.path.abspath(cwd)) == os.path.normcase(str(Path.home())):
        return None
    cmd = [sys.executable, "-P", "-m", "leo_code.cli", "index", cwd]
    if _claim(cwd):
        _spawn(cmd)
    return cmd


HINT = ("leo-mcp is connected and indexes this repository (exact call graph from the AST). "
        "Its tools may be deferred: load them first with ToolSearch query "
        '"select:mcp__leo-mcp__get_context,mcp__leo-mcp__graph". For any question about this '
        "code, call get_context before grep or reading whole files; for definitions, callers, "
        "impact and call paths use graph (where, who_calls, impact, trace, guard). When you "
        "delegate code work to a subagent, tell it to use these two tools, without offering "
        "grep as the fallback.")


def main() -> int:
    from leo_code.guard_hook import read_payload   # UTF-8 también en Windows
    try:
        if run(read_payload()):
            from leo_code.update import notice   # sin red: lo que ya comprobó el servidor
            parts = [HINT] if os.getenv("LEO_SESSION_HINT") != "0" else []
            parts += [n for n in (notice(),) if n]
            if parts:
                sys.stdout.write(json.dumps({"hookSpecificOutput": {
                    "hookEventName": "SessionStart", "additionalContext": " ".join(parts)}}))
    except BaseException:   # SystemExit(2) incluido: exit 2 es un bloqueo en Claude Code
        pass   # un fallo del hook no puede molestar al abrir sesión
    return 0


if __name__ == "__main__":
    sys.exit(main())
