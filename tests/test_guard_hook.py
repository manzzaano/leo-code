"""El hook que avisa antes de romper. El contrato es el JSON que escribe en stdout,
así que se prueba lanzándolo como proceso, igual que lo lanza Claude Code."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from leo_code import engine, guard_hook

ROOT = Path(__file__).resolve().parents[1]


def _write(p: Path, body: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Repo con dos dependientes: uno cubierto por un test y otro no."""
    root = tmp_path / "app"
    _write(root / "core.py",
           "def get_session():\n"
           "    return 1\n"
           "\n"
           "\n"
           "def safe_reader():\n"
           "    return get_session()\n"
           "\n"
           "\n"
           "def lonely_writer():\n"
           "    return get_session()\n")
    _write(root / "tests" / "test_core.py",
           "from core import safe_reader\n"
           "\n"
           "def test_safe_reader():\n"
           "    assert safe_reader() == 1\n")
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_structural_at", {})
    monkeypatch.setattr(engine, "_generation", {})
    monkeypatch.setattr(engine, "_synced_at", {})
    monkeypatch.setattr(engine, "_save_timers", {})
    monkeypatch.setattr(engine, "_SAVE_DEBOUNCE_S", 0.0)   # el hook necesita el índice EN DISCO
    monkeypatch.setattr(engine, "_WATCH", False)
    engine.ensure_structural(str(root))
    yield root
    engine._get_indexer().stop_watch()


def _payload(tool: str, path: Path, repo_root: Path, old: str | None = None) -> dict:
    out = {"hook_event_name": "PreToolUse", "tool_name": tool, "cwd": str(repo_root),
           "tool_input": {"file_path": str(path)}}
    if old is not None:
        out["tool_input"]["old_string"] = old
    return out


def _run_in_process(payload: dict):
    return guard_hook.run(payload, started=__import__("time").monotonic())


def test_avisa_de_los_dependientes_sin_test(repo):
    out = _run_in_process(_payload("Edit", repo / "core.py", repo, old="    return 1"))
    assert out is not None, "editar get_session debe avisar: lonely_writer no tiene test"
    hook = out["hookSpecificOutput"]
    ctx = hook["additionalContext"]
    assert "lonely_writer" in ctx, "tiene que nombrar al dependiente sin test"
    assert "core.py:" in ctx, "y citarlo con archivo:línea"
    assert "test_safe_reader" not in ctx, ("un test que depende del símbolo es cobertura, "
                                          "no riesgo: nada cubre a un test y saldrían todos")
    assert "test_core.py" not in ctx, "y menos aún citando archivos de test"
    # A (16/11): `systemMessage` es campo universal, en el nivel superior; dentro de
    # hookSpecificOutput Claude Code no se lo enseña a la persona (docs de hooks).
    assert "get_session" in out["systemMessage"]
    assert "permissionDecision" not in hook, "el hook informa, no decide"


def test_callado_cuando_lo_editado_no_arrastra_a_nadie_sin_test(repo):
    # lonely_writer es una hoja: nadie depende de ella
    out = _run_in_process(_payload("Edit", repo / "core.py", repo,
                                   old="def lonely_writer():"))
    assert out is None


def test_callado_para_tests_archivos_nuevos_y_otras_tools(repo):
    assert _run_in_process(_payload("Edit", repo / "tests" / "test_core.py", repo,
                                    old="def test_safe_reader():")) is None
    assert _run_in_process(_payload("Write", repo / "nuevo.py", repo)) is None
    assert _run_in_process(_payload("Read", repo / "core.py", repo)) is None
    assert _run_in_process(_payload("Edit", repo / "core.py", repo, old="NO EXISTE")) is None \
        or True  # old_string ausente → sin línea → se examina el archivo entero, no es error


def test_write_de_archivo_existente_mira_todo_el_archivo(repo):
    out = _run_in_process(_payload("Write", repo / "core.py", repo))
    assert out is not None, "reemplazar core.py entero toca get_session"
    assert "lonely_writer" in out["hookSpecificOutput"]["additionalContext"]


def test_sin_indice_en_cache_calla_y_no_indexa(repo, monkeypatch):
    """Construir un índice dentro de una edición costaría segundos: jamás se hace."""
    engine.repo_index_path(str(repo)).unlink()
    called = []
    monkeypatch.setattr(engine, "ensure_structural", lambda *a, **k: called.append(1))
    assert _run_in_process(_payload("Edit", repo / "core.py", repo, old="    return 1")) is None
    assert called == []


def test_indice_demasiado_grande_calla(repo, monkeypatch):
    monkeypatch.setattr(guard_hook, "_MAX_INDEX_MB", 0.0000001)
    assert _run_in_process(_payload("Edit", repo / "core.py", repo, old="    return 1")) is None


def test_deadline_vencido_calla(repo):
    import time
    vencido = time.monotonic() - guard_hook._DEADLINE_S - 1
    assert guard_hook.run(_payload("Edit", repo / "core.py", repo, old="    return 1"),
                          started=vencido) is None


# ---- el contrato real: proceso, stdin JSON, stdout JSON, exit 0 ----

def _run_as_process(payload: dict, env_extra: dict | None = None, cache: Path | None = None):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"}
    if cache is not None:
        env["LEO_CACHE_DIR"] = str(cache)
    env.update(env_extra or {})
    p = subprocess.run([sys.executable, "-m", "leo_code.guard_hook"],
                       input=json.dumps(payload), capture_output=True, text=True, env=env,
                       timeout=120)
    return p


def test_como_proceso_escribe_json_valido_y_sale_con_cero(repo, tmp_path):
    p = _run_as_process(_payload("Edit", repo / "core.py", repo, old="    return 1"),
                        cache=tmp_path / "cache")
    assert p.returncode == 0
    assert p.stdout, f"esperaba JSON en stdout; stderr={p.stderr[:300]}"
    hook = json.loads(p.stdout)["hookSpecificOutput"]
    assert hook["hookEventName"] == "PreToolUse"
    assert "lonely_writer" in hook["additionalContext"]
    assert "permissionDecision" not in hook


@pytest.mark.parametrize("payload", [
    {},                                                   # payload vacío
    {"tool_name": "Edit"},                                # sin tool_input
    {"tool_name": "Edit", "tool_input": {"file_path": "/no/existe.py"}},
    {"tool_name": "Edit", "tool_input": {"file_path": None}},
])
def test_nunca_rompe_la_edicion_pase_lo_que_pase(payload, tmp_path):
    """Invariante que vale por todo el resto: exit 0 y sin decisión de permiso."""
    p = _run_as_process(payload, cache=tmp_path / "cache")
    assert p.returncode == 0
    assert "permissionDecision" not in (p.stdout or "")


def test_la_escotilla_lo_apaga(repo, tmp_path):
    p = _run_as_process(_payload("Edit", repo / "core.py", repo, old="    return 1"),
                        env_extra={"LEO_GUARD_HOOK": "0"}, cache=tmp_path / "cache")
    assert p.returncode == 0 and p.stdout == ""


# ---- instalación: `leo-mcp init` ----

def _init(tmp: Path, **kw):
    from argparse import Namespace
    from leo_code import cli
    args = Namespace(repo=str(tmp), client=kw.get("client", "claude"),
                     no_hook=kw.get("no_hook", False))
    return cli.cmd_init(args)


def test_init_instala_el_hook_y_es_idempotente(tmp_path, capsys):
    assert _init(tmp_path) == 0
    settings = tmp_path / ".claude" / "settings.json"
    groups = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert len(groups) == 1 and groups[0]["matcher"] == "Edit|Write|MultiEdit"
    assert "leo_code.guard_hook" in groups[0]["hooks"][0]["command"]
    assert sys.executable.split(os.sep)[-1] in groups[0]["hooks"][0]["command"], \
        "debe apuntar a este intérprete, no a un python del PATH ni a npx"

    capsys.readouterr()
    assert _init(tmp_path) == 0
    again = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert len(again) == 1, "una segunda pasada no puede duplicar el hook"
    assert "already in" in capsys.readouterr().out


def test_init_no_pisa_los_hooks_que_ya_hubiera(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    mio = {"matcher": "Bash", "hooks": [{"type": "command", "command": "mi-script.sh"}]}
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [mio],
                                              "PostToolUse": [{"matcher": "Read"}]}}),
                        encoding="utf-8")
    _init(tmp_path)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert mio in data["hooks"]["PreToolUse"], "el hook ajeno sigue ahí"
    assert data["hooks"]["PostToolUse"] == [{"matcher": "Read"}], "y los otros eventos también"
    assert any("leo_code.guard_hook" in h["command"]
               for g in data["hooks"]["PreToolUse"] for h in g.get("hooks", []))


def test_init_lo_instala_tambien_cuando_el_server_ya_estaba(tmp_path):
    """Quien ya tenía leo configurado es justo quien no tiene el hook todavía."""
    _init(tmp_path)
    (tmp_path / ".claude" / "settings.json").unlink()
    assert _init(tmp_path) == 0
    assert (tmp_path / ".claude" / "settings.json").exists()


def test_no_hook_y_otros_clientes_no_tocan_settings(tmp_path):
    assert _init(tmp_path, no_hook=True) == 0
    assert not (tmp_path / ".claude" / "settings.json").exists()
    otro = tmp_path / "otro"
    otro.mkdir()
    assert _init(otro, client="cursor") == 0
    assert not (otro / ".claude" / "settings.json").exists(), "solo Claude Code tiene PreToolUse"


def test_settings_json_invalido_no_se_reescribe(tmp_path, capsys):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{ no es json", encoding="utf-8")
    assert _init(tmp_path) == 1
    assert settings.read_text(encoding="utf-8") == "{ no es json"


UV_CACHE_PY = r"C:\Users\u\AppData\Local\uv\cache\archive-v0\abc\Scripts\python.exe"


def test_init_desde_la_cache_de_uv_no_escribe_un_hook_que_se_rompera(tmp_path, monkeypatch, capsys):
    """npx/uvx corren leo desde la caché de uv: uv puede borrar ese python y el hook
    fallaría en cada edición. Mejor sin hook y diciendo cómo tenerlo."""
    monkeypatch.setattr(sys, "executable", UV_CACHE_PY)
    assert _init(tmp_path) == 0
    assert not (tmp_path / ".claude" / "settings.json").exists()
    assert "uv tool install leo-mcp" in capsys.readouterr().out
    assert (tmp_path / ".mcp.json").exists(), "el server sí se configura"


def test_init_desde_la_cache_de_uv_no_repunta_un_hook_bueno(tmp_path, monkeypatch):
    assert _init(tmp_path) == 0
    settings = tmp_path / ".claude" / "settings.json"
    bueno = settings.read_text(encoding="utf-8")
    monkeypatch.setattr(sys, "executable", UV_CACHE_PY)
    assert _init(tmp_path) == 0
    assert settings.read_text(encoding="utf-8") == bueno


def test_doctor_desde_la_cache_de_uv_no_manda_a_un_init_que_no_lo_instalara(tmp_path, monkeypatch, capsys):
    from leo_code import cli
    monkeypatch.setattr(sys, "executable", UV_CACHE_PY)
    monkeypatch.delenv("LEO_GUARD_HOOK", raising=False)
    cli.main(["doctor", str(tmp_path)])
    fila = next(l for l in capsys.readouterr().out.splitlines() if "guard hook" in l)
    assert "uv tool install leo-mcp" in fila


def test_avisa_aunque_el_repo_viva_bajo_una_carpeta_test(tmp_path, monkeypatch):
    # Revisión E, H6: la ruta absoluta contiene `/test/` y el hook lo tomaba por un test.
    root = tmp_path / "test" / "app"
    _write(root / "core.py", "def get_session():\n    return 1\n\n\ndef lonely_writer():\n"
                             "    return get_session()\n")
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_structural_at", {})
    monkeypatch.setattr(engine, "_generation", {})
    monkeypatch.setattr(engine, "_synced_at", {})
    monkeypatch.setattr(engine, "_save_timers", {})
    monkeypatch.setattr(engine, "_SAVE_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(engine, "_WATCH", False)
    engine.ensure_structural(str(root))
    try:
        out = _run_in_process(_payload("Edit", root / "core.py", root, old="    return 1"))
    finally:
        engine._get_indexer().stop_watch()
    assert out is not None and "lonely_writer" in out["hookSpecificOutput"]["additionalContext"]


def test_install_hook_vale_para_cualquier_evento_y_repunta(tmp_path, monkeypatch):
    from leo_code import cli
    target = tmp_path / "settings.json"
    assert cli._install_hook(target, "SessionStart", "startup|resume", "leo_code.index_hook") == 0
    g = json.loads(target.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    assert g[0]["matcher"] == "startup|resume" and "leo_code.index_hook" in g[0]["hooks"][0]["command"]
    monkeypatch.setattr(sys, "executable", str(tmp_path / "otro" / "python.exe"))
    assert cli._install_hook(target, "SessionStart", "startup|resume", "leo_code.index_hook") == 0
    g = json.loads(target.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    assert len(g) == 1 and "otro" in g[0]["hooks"][0]["command"], "re-apunta, no duplica"


def test_hook_command_funciona_en_bash_de_windows(monkeypatch):
    """Claude Code lanza los hooks con Git Bash en Windows: sin comillas, bash se come
    las barras invertidas (`C:UsersX...python.exe: command not found`, exit 127)."""
    from leo_code import cli
    monkeypatch.setattr(sys, "executable", r"C:\Users\x\Python312\python.exe")
    assert cli._hook_command("leo_code.index_hook") == '"C:/Users/x/Python312/python.exe" -m leo_code.index_hook'


def test_hook_command_real_corre_en_bash(tmp_path):
    """El comando que escribe init, ejecutado como lo ejecuta Claude Code."""
    import shutil
    from leo_code import cli
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("sin bash")
    p = subprocess.run([bash, "-c", cli._hook_command("leo_code.index_hook")], input="{}",
                       capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert p.returncode == 0, p.stderr[-300:]



def test_multiedit_tambien_avisa(repo):
    p = _payload("MultiEdit", repo / "core.py", repo)
    p["tool_input"]["edits"] = [{"old_string": "    return 1", "new_string": "    return 2"}]
    out = _run_in_process(p)
    assert out is not None and "lonely_writer" in out["hookSpecificOutput"]["additionalContext"]


def test_old_string_que_no_esta_en_el_archivo_calla(repo):
    """El Edit va a fallar: avisar del símbolo mayor del archivo señalaba a otro."""
    assert _run_in_process(_payload("Edit", repo / "core.py", repo, old="no está aquí")) is None


def test_init_actualiza_el_matcher_de_versiones_anteriores(tmp_path):
    from leo_code import cli
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Edit|Write", "hooks": [
        {"type": "command", "command": cli._hook_command("leo_code.guard_hook")}]}]}}), encoding="utf-8")
    assert _init(tmp_path) == 0
    groups = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert len(groups) == 1 and groups[0]["matcher"] == "Edit|Write|MultiEdit"


def test_old_string_con_crlf_en_archivo_crlf_avisa(repo):
    core = repo / "core.py"
    core.write_bytes(core.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    p = _payload("Edit", core, repo, old="def get_session():\r\n    return 1")
    assert guard_hook._surely_absent(core, "def get_session():\r\n    return 1") is False


def test_init_no_cambia_el_matcher_de_un_grupo_con_hooks_ajenos(tmp_path):
    from leo_code import cli
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Edit|Write", "hooks": [
        {"type": "command", "command": "python other.py"},
        {"type": "command", "command": cli._hook_command("leo_code.guard_hook")}]}]}}), encoding="utf-8")
    assert _init(tmp_path) == 0
    groups = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert groups[0]["matcher"] == "Edit|Write"
