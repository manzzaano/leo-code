"""Mapa precalculado del guard_hook (informe de uso 2026-12-09, F4): con el tope de 2 MB el
aviso no salía nunca en un repo real (central ≈ 9 MB; saleor 81k símbolos = 6,3 s por
edición sin tope). El servidor y `leo-mcp index` escriben junto al índice los llamadores
sin test de cada definición; el hook solo parsea el archivo editado y mira el mapa."""
import gzip
import json
import time
from pathlib import Path

import pytest

from leo_code import engine, guard_hook

CORE = ("def get_session():\n    return 1\n\n\n"
        "def safe_reader():\n    return get_session()\n\n\n"
        "def lonely_writer():\n    return get_session()\n")
TEST = "from core import safe_reader\n\ndef test_safe_reader():\n    assert safe_reader() == 1\n"


def _write(p: Path, body: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


@pytest.fixture
def motor(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path / "cache")
    for attr in ("_structural_at", "_generation", "_synced_at", "_save_timers", "_guard_maps"):
        monkeypatch.setattr(engine, attr, {})
    monkeypatch.setattr(engine, "_guard_map_again", set())
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_SAVE_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(engine, "_WATCH", False)
    monkeypatch.delenv("LEO_REPO", raising=False)
    yield tmp_path
    engine._get_indexer().stop_watch()


def _repo(root: Path) -> Path:
    (root / ".git").mkdir(parents=True)
    _write(root / "core.py", CORE)
    _write(root / "tests" / "test_core.py", TEST)
    engine.ensure_structural(str(root))
    return root


def _caps(root):
    return engine._repo_caps(engine._get_indexer(), str(root))


def _edit(path: Path, cwd: Path, old="    return 1"):
    return guard_hook.run({"tool_name": "Edit", "cwd": str(cwd),
                           "tool_input": {"file_path": str(path), "old_string": old}},
                          started=time.monotonic())


def test_el_mapa_tiene_lo_mismo_que_el_aviso_en_vivo(motor):
    root = _repo(motor / "app")
    gmap = guard_hook.build_guard_map(_caps(root), str(root))
    assert [r[0] for r in gmap["core.py:get_session"]] == ["lonely_writer"]
    assert not any(k.startswith("tests/") for k in gmap), "los tests no se revisan"
    assert "core.py:lonely_writer" not in gmap, "sin llamadores, nada que avisar"


def test_con_mapa_avisa_aunque_el_indice_pase_del_tope(motor, monkeypatch):
    root = _repo(motor / "app")
    monkeypatch.setattr(guard_hook, "_MAX_INDEX_MB", 0.0)   # sin mapa: mudo, como antes
    assert _edit(root / "core.py", root) is None
    guard_hook.write_guard_map(str(root), _caps(root))
    out = _edit(root / "core.py", root)
    assert out and "lonely_writer" in out["hookSpecificOutput"]["additionalContext"]
    assert "get_session" in out["systemMessage"] and "dependents" not in out["systemMessage"]


def test_con_mapa_no_carga_el_indice(motor, monkeypatch):
    root = _repo(motor / "app")
    guard_hook.write_guard_map(str(root), _caps(root))
    monkeypatch.setattr(guard_hook, "_load_caps", lambda repo: pytest.fail("cargó el índice"))
    assert _edit(root / "core.py", root) is not None


def test_sesion_en_carpeta_con_repos_dentro_usa_el_repo_del_archivo(motor):
    """Sesión abierta en `Trabajo/`, edición en `Trabajo/repos/app/core.py`."""
    trabajo = motor / "Trabajo"
    root = _repo(trabajo / "repos" / "app")
    guard_hook.write_guard_map(str(root), _caps(root))
    out = _edit(root / "core.py", trabajo)
    assert out and "lonely_writer" in out["hookSpecificOutput"]["additionalContext"]


def test_mapa_roto_cae_al_indice(motor):
    root = _repo(motor / "app")
    p = guard_hook.guard_map_path(str(root))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"no es gzip")
    out = _edit(root / "core.py", root)
    assert out and "dependents" in out["systemMessage"], "camino en vivo, con el total"


def test_construir_el_mapa_no_toca_las_capsulas_vivas(motor):
    """link_http_edges añade aristas en sitio: en el servidor son las cápsulas vivas."""
    root = motor / "app"
    _write(root / "api.py", "@app.get('/api/user')\ndef get_user():\n    return 1\n")
    _write(root / "web.py", "def load():\n    return fetch('/api/user')\n")
    _repo(root)
    caps = _caps(root)
    antes = [(c.id, list(c.calls or ()), json.dumps(c.properties or {}, sort_keys=True, default=str))
             for c in caps]
    gmap = guard_hook.build_guard_map(caps, str(root))
    assert "load" in [r[0] for r in gmap["api.py:get_user"]], "la arista HTTP cuenta"
    assert antes == [(c.id, list(c.calls or ()), json.dumps(c.properties or {}, sort_keys=True,
                      default=str)) for c in caps]


def test_write_es_atomico_y_legible(motor):
    root = _repo(motor / "app")
    p = guard_hook.write_guard_map(str(root), _caps(root))
    data = json.loads(gzip.decompress(p.read_bytes()))
    assert data["map"]["core.py:get_session"][0][:3] == ["lonely_writer", "function", "core.py"]
    assert not list(p.parent.glob("*.tmp*"))


def test_el_servidor_agenda_el_mapa_una_vez_por_intervalo(motor, monkeypatch):
    root = str(_repo(motor / "app"))
    hechos = []
    monkeypatch.setattr(engine, "_build_guard_map",
                        lambda repo: (hechos.append(repo), engine._guard_maps.__setitem__(
                            repo, (time.monotonic(), None))))
    engine.schedule_guard_map(root)
    for _ in range(100):
        if hechos:
            break
        time.sleep(0.01)
    engine.schedule_guard_map(root)          # dentro del intervalo: queda pendiente, no corre
    engine.schedule_guard_map(root)          # y no se apila otro
    time.sleep(0.1)
    assert hechos == [root]
    assert engine._guard_maps[root][1] is not None
    engine._guard_maps[root][1].cancel()


def test_ensure_guard_map_solo_si_falta_o_es_viejo(motor, monkeypatch):
    root = str(_repo(motor / "app"))
    engine.flush_index(root)
    agendados = []
    monkeypatch.setattr(engine, "schedule_guard_map", agendados.append)
    engine.ensure_guard_map(root)
    assert agendados == [root], "falta: se agenda"
    guard_hook.write_guard_map(root, _caps(root))
    engine.ensure_guard_map(root)
    assert agendados == [root], "al día: no"


def test_ensure_guard_map_espera_al_indice_en_disco(motor, monkeypatch):
    """Simulación 13/12: en frío el índice se escribe diferido y el hijo fallaba con
    «no index»; la escritura diferida ya agenda el mapa al acabar."""
    root = str(motor / "app")
    agendados = []
    monkeypatch.setattr(engine, "schedule_guard_map", agendados.append)
    engine.ensure_guard_map(root)
    assert agendados == []


def test_cli_index_escribe_el_mapa(motor, capsys):
    root = motor / "app"
    (root / ".git").mkdir(parents=True)
    _write(root / "core.py", CORE)
    _write(root / "tests" / "test_core.py", TEST)
    from leo_code import cli
    assert cli.cmd_index(type("A", (), {"repo": str(root)})()) == 0
    assert guard_hook.guard_map_path(str(root)).exists()


@pytest.mark.parametrize("contenido", [{"index_format": -1, "map": {"core.py:get_session": [["x", "function", "x.py", 1]]}},
                                       {"index_format": None, "map": []}, ["no", "dict"]])
def test_mapa_de_otro_formato_o_con_otra_forma_cae_al_indice(motor, contenido):
    root = _repo(motor / "app")
    if isinstance(contenido, dict) and contenido["index_format"] is None:
        contenido = {**contenido, "index_format": engine._INDEX_FORMAT}
    p = guard_hook.guard_map_path(str(root))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(gzip.compress(json.dumps(contenido).encode()))
    out = _edit(root / "core.py", root)
    assert out and "lonely_writer" in out["hookSpecificOutput"]["additionalContext"]
    assert "dependents" in out["systemMessage"], "camino en vivo, no el mapa"


def test_el_servidor_construye_el_mapa_en_un_proceso_hijo(motor):
    """Dentro del servidor subía su pico de memoria 150 MB en django (gate (f))."""
    root = _repo(motor / "app")
    engine.flush_index(str(root))
    p = guard_hook.guard_map_path(str(root))
    assert not p.exists()
    import subprocess
    lanzados, real = [], subprocess.run
    def run(cmd, **kw):
        lanzados.append(cmd)
        return real(cmd, **kw)
    import unittest.mock
    with unittest.mock.patch.object(subprocess, "run", run):
        engine._build_guard_map(str(root))
    assert lanzados and lanzados[0][1:5] == ["-P", "-m", "leo_code.guard_hook", "--build-map"]
    assert guard_hook._load_guard_map(str(root))["core.py:get_session"][0][0] == "lonely_writer"


def test_mapa_en_curso_no_se_solapa_y_un_cambio_entretanto_se_rehace(motor, monkeypatch):
    """Revisión externa de 2f54b80: con el intervalo contado desde el arranque, un mapa de más
    de 300 s se solapaba con el siguiente (dos hijos, el doble de RAM)."""
    root = str(_repo(motor / "app"))
    import subprocess
    agendados, dentro = [], []
    def run(cmd, **kw):
        engine.schedule_guard_map(root)          # llega un cambio mientras el hijo trabaja
        dentro.append(engine._guard_maps[root][1])
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(engine, "_GUARD_MAP_EVERY_S", 3600)
    engine._build_guard_map(root)
    assert dentro == [True], "en curso: no se agenda otro hijo"
    pendiente = engine._guard_maps[root][1]
    assert pendiente is not None and pendiente is not True, "el cambio deja otro agendado"
    pendiente.cancel()


def test_build_map_main_sin_indice_falla_sin_escribir(motor):
    assert guard_hook.build_map_main(str(motor / "nada")) == 1
    assert not guard_hook.guard_map_path(str(motor / "nada")).exists()



def test_build_map_main_uno_a_la_vez_y_nada_si_ya_esta_al_dia(motor, monkeypatch):
    """F1: varias sesiones del mismo repo lanzaban cada una su hijo (~470 MB en django)."""
    root = _repo(motor / "app")
    mp = guard_hook.guard_map_path(str(root))
    hechos = []
    real = guard_hook.write_guard_map
    monkeypatch.setattr(guard_hook, "write_guard_map", lambda *a, **k: hechos.append(1) or real(*a, **k))
    lock = mp.with_suffix(".building")
    lock.write_text("")                                  # otro proceso construyéndolo
    assert guard_hook.build_map_main(str(root)) == 0 and not hechos and not mp.exists()
    old = time.time() - guard_hook._BUILD_LOCK_MAX_S - 1  # candado de un proceso muerto
    import os
    os.utime(lock, (old, old))
    assert guard_hook.build_map_main(str(root)) == 0 and hechos == [1] and mp.exists()
    assert not lock.exists()
    assert guard_hook.build_map_main(str(root)) == 0 and hechos == [1]   # ya al día: no carga nada


def test_build_map_sin_copias_da_el_mismo_mapa(motor):
    root = _repo(motor / "app")
    caps = _caps(root)
    assert guard_hook.build_guard_map(caps, str(root)) == guard_hook.build_guard_map(
        list(guard_hook._detached(caps).values()), str(root), detach=False)


def test_hilos_reales_nunca_dos_mapas_a_la_vez_y_ningun_cambio_se_pierde(monkeypatch, tmp_path):
    """Carrera real y determinista: mientras un mapa se construye (bloqueado hasta que el test
    lo suelta), 8 hilos agendan. Ni un build en paralelo; y al acabar, exactamente UN build
    más, que recoge esos cambios (ni cero, que los perdería, ni uno por agendado)."""
    import subprocess
    import threading
    import time
    monkeypatch.setattr(engine, "_GUARD_MAP_EVERY_S", 0.0)
    monkeypatch.setattr(engine, "_guard_maps", {})
    monkeypatch.setattr(engine, "_guard_map_again", set())
    lock, state = threading.Lock(), {"now": 0, "max": 0, "builds": 0}
    release = threading.Event()

    def lento(*a, **k):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            state["builds"] += 1
            first = state["builds"] == 1
        if first:
            release.wait(10)
        with lock:
            state["now"] -= 1
        return subprocess.CompletedProcess(a, 0, "", "")
    monkeypatch.setattr(subprocess, "run", lento)
    repo = str(tmp_path)

    def esperar(cond, s=10.0):
        end = time.monotonic() + s
        while time.monotonic() < end and not cond():
            time.sleep(0.005)
        assert cond()

    engine.schedule_guard_map(repo)
    esperar(lambda: state["now"] == 1)                 # el primer build está en marcha
    hs = [threading.Thread(target=lambda: [engine.schedule_guard_map(repo) for _ in range(20)])
          for _ in range(8)]
    for h in hs:
        h.start()
    for h in hs:
        h.join()
    assert state["builds"] == 1 and state["max"] == 1  # nada en paralelo mientras tanto
    release.set()

    def quieto():
        with engine._guard_map_lock:
            return (engine._guard_maps.get(repo, (None, None))[1] is None
                    and repo not in engine._guard_map_again and state["now"] == 0)
    esperar(lambda: state["builds"] == 2 and quieto())
    time.sleep(0.1)
    assert state["builds"] == 2 and state["max"] == 1  # uno más, que recoge los cambios
