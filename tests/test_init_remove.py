"""`leo-mcp init --remove` deshace init sin tocar lo ajeno (antes no había forma: tras
desinstalar, los hooks fallaban en cada edición con ModuleNotFoundError)."""
import json

from leo_code import cli


def _run(*argv):
    return cli.main(["init", *argv])


def test_remove_quita_hooks_y_server_del_repo_y_deja_lo_ajeno(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_ephemeral", lambda *a, **k: False)
    repo = tmp_path / "repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"otro": {"command": "x"}}}), encoding="utf-8")
    (repo / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "python mine.py"}]}]}}), encoding="utf-8")
    assert _run(str(repo)) == 0
    assert _run("--remove", str(repo)) == 0
    mcp = json.loads((repo / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp == {"mcpServers": {"otro": {"command": "x"}}}
    st = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert st == {"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "python mine.py"}]}]}}


def test_remove_user_quita_los_hooks_del_usuario(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_ephemeral", lambda *a, **k: False)
    monkeypatch.setattr(cli.shutil, "which", lambda *a, **k: None)
    settings = tmp_path / ".claude" / "settings.json"
    monkeypatch.setattr(cli, "_user_settings", lambda: settings)
    assert _run("--user") == 0
    assert "leo_code" in settings.read_text(encoding="utf-8")
    assert _run("--user", "--remove") == 0
    assert "leo_code" not in settings.read_text(encoding="utf-8")


def test_remove_no_toca_un_json_roto(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".claude").mkdir(parents=True)
    bad = repo / ".claude" / "settings.json"
    bad.write_text("{ roto", encoding="utf-8")
    assert _run("--remove", str(repo)) == 1
    assert bad.read_text(encoding="utf-8") == "{ roto"


def test_doctor_con_repo_inexistente_no_vuelca_traceback(tmp_path, capsys):
    assert cli.main(["doctor", str(tmp_path / "nope")]) == 1
    err = capsys.readouterr()
    assert "Traceback" not in err.out + err.err and "not a directory" in err.out


def test_comando_de_update_para_powershell(monkeypatch):
    from leo_code import update
    monkeypatch.setattr(update.sys, "executable", r"C:\Users\Mi Usuario\venv\Scripts\python.exe")
    monkeypatch.setattr(update.os, "name", "nt")
    assert update._python_cmd(True).startswith('& "C:\\Users\\Mi Usuario')
    assert update._python_cmd().startswith('"C:/Users/Mi Usuario')   # bash: barras /
    monkeypatch.setattr(update.sys, "executable", r"C:\venv\python.exe")
    assert update._python_cmd(True) == r"C:\venv\python.exe -m leo_code.cli update"
    assert update._python_cmd() == '"C:/venv/python.exe" -m leo_code.cli update'


def test_remove_conserva_grupos_y_eventos_ajenos_vacios(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_ephemeral", lambda *a, **k: False)
    repo = tmp_path / "repo"
    (repo / ".claude").mkdir(parents=True)
    assert _run(str(repo)) == 0
    st = repo / ".claude" / "settings.json"
    data = json.loads(st.read_text(encoding="utf-8"))
    data["hooks"]["Stop"] = []
    data["hooks"].setdefault("PreToolUse", []).append({"matcher": "y", "hooks": []})
    st.write_text(json.dumps(data), encoding="utf-8")
    assert _run("--remove", str(repo)) == 0
    left = json.loads(st.read_text(encoding="utf-8"))["hooks"]
    assert left == {"Stop": [], "PreToolUse": [{"matcher": "y", "hooks": []}]}
