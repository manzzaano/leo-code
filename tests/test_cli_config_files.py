"""init y doctor con configs del usuario raras: BOM, entradas ajenas, CRLF, sin red."""
import json
from argparse import Namespace

from leo_code import cli, update

MOD = "leo_code.guard_hook"


def test_entrada_que_no_es_un_objeto_no_rompe_init(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text('{"hooks": {"PreToolUse": ["oops", {"hooks": "x"}]}}', encoding="utf-8")
    assert cli._install_hook(f, "PreToolUse", "Edit", MOD) == 0
    data = json.loads(f.read_text(encoding="utf-8"))
    assert data["hooks"]["PreToolUse"][:2] == ["oops", {"hooks": "x"}]     # lo ajeno, intacto
    assert MOD in json.dumps(data["hooks"]["PreToolUse"][2])


def test_hook_ajeno_con_el_nombre_dentro_no_se_pisa(tmp_path):
    f = tmp_path / "settings.json"
    ajeno = {"type": "command", "command": "my-leo_code.guard_hook-wrapper"}
    f.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [ajeno]}]}}), encoding="utf-8")
    cli._install_hook(f, "PreToolUse", "Edit", MOD)
    pre = json.loads(f.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert pre[0]["hooks"][0] == ajeno and len(pre) == 2


def test_conserva_los_finales_de_linea_y_no_deja_temporales(tmp_path):
    for nl in ("\n", "\r\n"):
        f = tmp_path / f"s{len(nl)}.json"
        f.write_bytes(('{' + nl + '  "otro": 1' + nl + '}' + nl).encode())
        cli._install_hook(f, "PreToolUse", "Edit", MOD)
        raw = f.read_bytes()
        assert (b"\r\n" in raw) == (nl == "\r\n")
        assert json.loads(raw)["otro"] == 1
    assert not list(tmp_path.glob("*.tmp"))


def test_doctor_ve_el_hook_aunque_el_settings_tenga_bom(tmp_path, monkeypatch, capsys):
    f = tmp_path / ".claude" / "settings.json"
    f.parent.mkdir()
    cli._install_hook(f, "PreToolUse", "Edit", MOD)
    f.write_bytes(b"\xef\xbb\xbf" + f.read_bytes())
    assert cli._hook_python_ok(f.read_text(encoding="utf-8-sig"), MOD) is True


def test_doctor_no_dice_latest_si_no_pudo_preguntar(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LEO_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.delenv("LEO_UPDATE_CHECK", raising=False)

    def caida(timeout=3.0):
        raise OSError("sin red")
    monkeypatch.setattr(update, "_fetch_latest", caida)
    try:
        cli.cmd_doctor(Namespace(repo=str(tmp_path)))
    except Exception:
        pass   # el resto del doctor no importa aquí: la fila de versión sale la primera
    out = capsys.readouterr().out
    linea = next(l for l in out.splitlines() if "version" in l)
    assert "could not reach PyPI" in linea and "latest" not in linea
