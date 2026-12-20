"""leo-mcp update y el aviso de versión nueva (update.py)."""
import json
import time
from argparse import Namespace

import pytest

from leo_code import __version__, update


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("LEO_UPDATE_CHECK", raising=False)


def _mayor():
    a, *rest = __version__.split(".")
    return ".".join([str(int(a) + 1), *rest])


def test_comparacion_de_versiones():
    assert update._newer("0.5.10", "0.5.9") and not update._newer("0.5.3", "0.5.3")
    assert not update._newer("0.6.0rc1", "0.5.3")    # una prerelease no se anuncia
    assert not update._newer(None, "0.5.3")


def test_pypi_se_consulta_como_mucho_una_vez_al_dia(monkeypatch):
    llamadas = []
    monkeypatch.setattr(update, "_fetch_latest", lambda timeout=3.0: llamadas.append(1) or _mayor())
    assert update.refresh() == _mayor()
    assert update.refresh() == _mayor() and len(llamadas) == 1
    assert update.refresh(force=True) == _mayor() and len(llamadas) == 2


def test_sin_red_no_falla_y_no_reintenta_en_cada_arranque(monkeypatch):
    def caida(timeout=3.0):
        raise OSError("sin red")
    monkeypatch.setattr(update, "_fetch_latest", caida)
    assert update.refresh() is None
    monkeypatch.setattr(update, "_fetch_latest", lambda timeout=3.0: pytest.fail("reintentó"))
    assert update.refresh() is None


def test_apagado_no_consulta(monkeypatch):
    monkeypatch.setenv("LEO_UPDATE_CHECK", "0")
    monkeypatch.setattr(update, "_fetch_latest", lambda timeout=3.0: pytest.fail("consultó"))
    assert update.refresh(force=True) is None and update.notice() is None


def test_aviso_solo_con_version_nueva_y_con_el_comando(monkeypatch):
    monkeypatch.setattr(update, "install_method", lambda: "uv")
    assert update.notice() is None
    update._write_state({"checked": time.time(), "latest": _mayor(), "ok": True})
    n = update.notice()
    assert _mayor() in n and "leo-mcp update" in n and "Tell the user" in n


def test_comando_segun_la_instalacion(monkeypatch):
    assert update.update_command("uv") == "leo-mcp update"
    assert update.update_command("dev") == "git pull"
    assert "uv tool install leo-mcp@latest" in update.update_command("ephemeral")
    monkeypatch.setattr(update.os, "name", "nt")
    assert update.update_command("pip").endswith("-m leo_code.cli update")


def _run(monkeypatch, method, capsys, argv0="python", busy=()):
    corridos = []
    monkeypatch.setattr(update, "refresh", lambda force=False: _mayor())
    monkeypatch.setattr(update, "install_method", lambda: method)
    monkeypatch.setattr(update, "_busy_launchers", lambda: list(busy))
    monkeypatch.setattr(update.shutil, "which", lambda n: f"/bin/{n}")
    monkeypatch.setattr(update.sys, "argv", [argv0])
    monkeypatch.setattr(update.subprocess, "run",
                        lambda cmd, **k: corridos.append(cmd) or type("R", (), {"returncode": 0})())
    monkeypatch.setattr(update, "_installed_version", lambda: _mayor())
    code = update.cmd_update(Namespace(check=False))
    return code, corridos, capsys.readouterr().out


def test_uv_actualiza_en_el_sitio_no_recrea_el_entorno(monkeypatch, capsys):
    code, corridos, out = _run(monkeypatch, "uv", capsys)
    assert code == 0 and corridos[0][:3] == ["/bin/uv", "pip", "install"]
    assert "--upgrade-package" in corridos[0] and "tool" not in corridos[0]
    assert f"{__version__} -> {_mayor()}" in out


def test_pipx_en_el_sitio(monkeypatch, capsys):
    _, corridos, _ = _run(monkeypatch, "pipx", capsys)
    assert corridos[0][1:3] == ["runpip", "leo-mcp"]


def test_pip_con_el_exe_en_uso_no_toca_nada(monkeypatch, capsys):
    monkeypatch.setattr(update.os, "name", "nt")
    code, corridos, out = _run(monkeypatch, "pip", capsys, busy=["leo-mcp.exe"])
    assert code == 1 and corridos == [] and "Nothing was changed" in out


def test_pip_lanzado_desde_su_exe_en_windows_da_el_comando_con_python(monkeypatch, capsys):
    monkeypatch.setattr(update.os, "name", "nt")
    code, corridos, out = _run(monkeypatch, "pip", capsys, argv0=r"C:\v\Scripts\leo-mcp.exe")
    assert code == 1 and corridos == [] and "-m leo_code.cli update" in out


def test_checkout_y_cache_temporal_no_ejecutan_nada(monkeypatch, capsys):
    for method in ("dev", "ephemeral"):
        code, corridos, _ = _run(monkeypatch, method, capsys)
        assert code == 0 and corridos == []


def test_el_aviso_sale_una_vez_por_sesion_en_las_respuestas(monkeypatch):
    import asyncio
    from mcp import types
    from leo_code.server import mcp_server
    monkeypatch.setattr(mcp_server, "_worker", None)
    monkeypatch.setattr(mcp_server, "_update_told", False)
    monkeypatch.setattr(mcp_server, "_graph", lambda args: "respuesta")
    monkeypatch.setattr(update, "notice", lambda: "[aviso]")
    p = types.CallToolRequestParams(name="graph", arguments={"op": "where", "symbol": "x"})
    textos = [asyncio.run(mcp_server.call_tool(None, p)).content[0].text for _ in range(2)]
    assert textos == ["respuesta\n\n[aviso]", "respuesta"]


def test_el_hook_de_inicio_incluye_el_aviso(tmp_path, monkeypatch, capsys):
    from leo_code import index_hook
    monkeypatch.setattr(index_hook, "run", lambda payload: ["cmd"])
    monkeypatch.setattr("leo_code.guard_hook.read_payload", lambda: {})
    monkeypatch.setattr(update, "notice", lambda: "[aviso]")
    index_hook.main()
    ctx = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert ctx.endswith("[aviso]") and "get_context" in ctx
