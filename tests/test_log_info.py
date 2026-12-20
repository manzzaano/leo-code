"""Log `info` de arranque, indexado, mapa y avisos (informe de uso 2026-12-09, F6: el log
tenía 0 bytes desde la instalación; no se veía qué carpeta se indexó ni cuánta memoria)."""
import logging

import pytest

from leo_code import engine, guard_hook, logging_config
from leo_code.server import mcp_server


class _Rec(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def rec(monkeypatch):
    h = _Rec()
    lg = logging.getLogger("leo")
    old = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    monkeypatch.setattr(logging_config, "setup_logging", lambda **kw: None)
    yield h.lines
    lg.removeHandler(h)
    lg.setLevel(old)


def test_peak_mb_da_un_numero():
    assert isinstance(mcp_server._peak_mb(), int) and mcp_server._peak_mb() > 0


def test_indexar_deja_carpeta_simbolos_y_memoria(rec, monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_server.engine, "ensure_structural", lambda repo: {
        "action": "built", "capsules": 12, "by_language": {"python": 12}, "seconds": 0.1})
    monkeypatch.setattr(mcp_server.engine, "ensure_guard_map", lambda repo: None)
    mcp_server._index(str(tmp_path))
    assert any(str(tmp_path) in m and "12 symbols" in m and "peak memory" in m for m in rec)


def test_el_aviso_del_hook_queda_en_el_log(rec, monkeypatch):
    monkeypatch.delenv("LEO_LOG_LEVEL", raising=False)
    guard_hook._output(("ctx", "leo: f → 2 direct caller(s) with no test"))
    assert any(m.startswith("warned: leo: f") for m in rec)


def test_sin_indice_queda_en_el_log(rec, monkeypatch, tmp_path):
    """F4: cada edición de código deja rastro; sin índice, también (antes solo en debug)."""
    f = tmp_path / "a.py"
    f.write_text("def f():\n    return 1\n", encoding="utf-8")
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    payload = {"tool_name": "Edit", "cwd": str(tmp_path),
               "tool_input": {"file_path": str(f), "old_string": "return 1"}}
    monkeypatch.setenv("LEO_LOG_LEVEL", "INFO")
    assert guard_hook.run(payload, started=__import__("time").monotonic()) is None
    assert any("no index or guard map" in m and "leo-mcp index" in m for m in rec)


def test_edicion_sin_nada_que_avisar_queda_en_el_log(rec, monkeypatch, tmp_path):
    f = tmp_path / "a.py"
    f.write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(guard_hook, "_load_guard_map", lambda repo: {})
    payload = {"tool_name": "Edit", "cwd": str(tmp_path),
               "tool_input": {"file_path": str(f), "old_string": "return 1"}}
    assert guard_hook.run(payload, started=__import__("time").monotonic()) is None
    assert any(m == "checked a.py: no untested callers (map)" for m in rec)


def test_si_no_se_puede_rotar_el_log_sigue_escribiendo(tmp_path, monkeypatch):
    """Windows: otro proceso con el log abierto impide renombrarlo; antes se perdía todo."""
    h = logging_config._SharedRotatingFileHandler(tmp_path / "l.log", maxBytes=50, backupCount=2,
                                                 encoding="utf-8")
    def no(*a):
        raise PermissionError("abierto por otro proceso")
    monkeypatch.setattr(h, "rotate", no)
    for i in range(5):
        h.emit(logging.LogRecord("leo", logging.INFO, "", 0, f"linea {i} " + "x" * 30, None, None))
    h.close()
    assert (tmp_path / "l.log").read_text(encoding="utf-8").count("linea") == 5
