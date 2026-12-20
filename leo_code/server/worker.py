"""Proceso hijo del servidor MCP: índice, grafo y guardián viven aquí, no en el servidor.

F1 (informe de uso 09/12): cada sesión de Claude arranca su servidor y una sesión parada
retenía cientos de MB. Soltar el índice dentro del mismo proceso no los devuelve al sistema
(django: 587 → 336 MB, con 4 MB de objetos vivos: es fragmentación del montón). Un proceso
que termina sí: el servidor lo cierra tras LEO_IDLE_EXIT_S sin llamadas y lo relanza en la
siguiente, que recarga el índice del disco (django ~4 s).

Protocolo, una línea JSON por mensaje: {"tool", "args"} → {"ok", "text", "mem"}.
"__warmup__" precalienta el repo del cwd; "__exit__" o EOF escriben lo pendiente y salen.
Con --shared, en vez de esto, sirve a varias sesiones el repo de LEO_REPO (shared.py).
"""
import io
import json
import os
import sys


def serve(inp, out) -> None:
    from leo_code import engine
    from leo_code.server import mcp_server as m

    repo = m._default_repo()
    m._preload_native(repo)   # en el hilo principal, antes de leer: ver _PRELOAD
    handlers = {"graph": m._graph, "get_context": m._get_context}
    for line in inp:
        if not line.strip():
            continue
        try:
            req = json.loads(line)
            tool, args = req.get("tool"), req.get("args") or {}
        except (ValueError, AttributeError):   # solo el servidor escribe aquí; aun así, no morir
            tool, args = None, {}
        ok, text = True, ""
        if tool == "__exit__":
            break
        if tool == "__warmup__":
            m._warmup(repo)
        elif tool in handlers:
            try:
                text = handlers[tool](args)
            except Exception as e:   # error de uso legible: va al agente como resultado
                ok, text = False, str(e)
        else:
            ok, text = False, f"Unknown tool: {tool}"
        out.write(json.dumps({"ok": ok, "text": text, "mem": m._mem_mb()}) + "\n")
        out.flush()
    engine.flush_index()


def main() -> None:
    # stdout es el canal con el servidor; el indexer y otras libs hacen print(): fd 1 → stderr
    proto = io.TextIOWrapper(os.fdopen(os.dup(1), "wb"), encoding="utf-8", newline="\n")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    from leo_code import engine
    from leo_code.logging_config import setup_logging
    setup_logging(log_dir=engine._CACHE_DIR / "logs")
    if "--shared" in sys.argv[1:]:   # proceso del repo compartido entre sesiones (shared.py)
        from leo_code.server import shared
        shared.serve(os.path.abspath(os.environ["LEO_REPO"]))
        return
    serve(io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8"), proto)


if __name__ == "__main__":
    main()
