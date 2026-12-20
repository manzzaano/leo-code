"""_Worker (F1): el hijo que muere a mitad de respuesta se relanza una vez; uno colgado se
mata al vencer el plazo y no se reintenta (volvería a colgarse)."""
import io
import json
import threading

from leo_code.server import mcp_server


class _Fake:
    n = 0

    def __init__(self, lines, hang=False):
        _Fake.n += 1
        self.pid = _Fake.n
        self.stdin = io.BytesIO()
        self._lines, self._hang, self._dead = list(lines), hang, threading.Event()
        self.stdout = self

    def readline(self):
        if self._hang:
            self._dead.wait(10)
            return b""
        return self._lines.pop(0) if self._lines else b""

    def close(self):
        pass

    def poll(self):
        return 1 if self._dead.is_set() else None

    def kill(self):
        self._dead.set()

    def wait(self, timeout=None):
        return 1


def _con(monkeypatch, *procs):
    it = iter(procs)
    monkeypatch.setattr(mcp_server.subprocess, "Popen", lambda *a, **k: next(it))


def test_respuesta_cortada_se_reintenta_en_un_hijo_nuevo(monkeypatch):
    bueno = json.dumps({"ok": True, "text": "hecho", "mem": 1}).encode() + b"\n"
    _con(monkeypatch, _Fake([b'{"ok": tr']), _Fake([bueno]))
    assert mcp_server._Worker(0).call("graph", {}) == (True, "hecho")


def test_hijo_colgado_se_mata_al_vencer_el_plazo_sin_reintento(monkeypatch):
    lanzados = []
    monkeypatch.setattr(mcp_server.subprocess, "Popen",
                        lambda *a, **k: lanzados.append(1) or _Fake([], hang=True))
    ok, text = mcp_server._Worker(0, timeout_s=0.2).call("graph", {})
    assert not ok and "0 s and was stopped" in text and lanzados == [1]


def test_el_cierre_por_inactividad_respeta_una_llamada_recien_entrada(monkeypatch):
    w = mcp_server._Worker(60)
    w.proc = _Fake([])
    w.stop("idle", idle_only=True)          # w.last es de ahora: no está inactivo
    assert w.proc is not None
