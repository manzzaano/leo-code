"""Barrido de la caché de índices (informe de uso 2026-12-09, F5)."""
import os
import time

import pytest

from leo_code import engine
from leo_code.server import mcp_server


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(engine, "_CACHE_MAX_AGE_DAYS", 60.0)
    return tmp_path / "repos"


def _f(p, age_days=0.0):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    t = time.time() - age_days * 86400
    os.utime(p, (t, t))
    return p


def test_borra_formatos_anteriores_y_deja_el_actual_y_los_posteriores(cache):
    cur = engine._INDEX_FORMAT
    d = cache / "app-1234abcd"
    viejos = [_f(d / "index.json.gz"), _f(d / f"index-v{cur - 1}.json.gz"), _f(d / "index-v3.json.gz")]
    quedan = [_f(d / f"index-v{cur}.json.gz"), _f(d / f"index-v{cur + 1}.json.gz"),
              _f(d / "guard-map-v1.json.gz"), _f(d / "otra-cosa.bin")]
    assert engine.prune_cache() == (3, 0)
    assert not any(p.exists() for p in viejos) and all(p.exists() for p in quedan)


def test_borra_la_carpeta_de_un_repo_sin_tocar_en_el_plazo(cache):
    vieja = _f(cache / "copia-borrada-0badc0de" / f"index-v{engine._INDEX_FORMAT}.json.gz", age_days=61)
    viva = _f(cache / "repo-2222aaaa" / f"index-v{engine._INDEX_FORMAT}.json.gz", age_days=59)
    _f(cache / "repo-2222aaaa" / "index-v1.json.gz", age_days=200)   # vieja, pero la carpeta se usa
    assert engine.prune_cache() == (1, 1)
    assert not vieja.parent.exists() and viva.exists()


def test_plazo_cero_no_borra_carpetas_y_sin_cache_no_falla(cache, monkeypatch):
    monkeypatch.setattr(engine, "_CACHE_MAX_AGE_DAYS", 0.0)
    assert engine.prune_cache() == (0, 0)          # ni existe la carpeta
    _f(cache / "r-12345678" / f"index-v{engine._INDEX_FORMAT}.json.gz", age_days=999)
    assert engine.prune_cache() == (0, 0)


def test_el_servidor_barre_sin_romper_si_falla(monkeypatch):
    monkeypatch.setattr(engine, "prune_cache", lambda: (_ for _ in ()).throw(OSError("x")))
    mcp_server._prune_cache()   # no lanza
    llamado = []
    monkeypatch.setattr(engine, "prune_cache", lambda: llamado.append(1) or (0, 0))
    mcp_server._prune_cache()
    assert llamado == [1]


def test_no_toca_carpetas_que_no_son_de_indices(cache):
    """LEO_CACHE_DIR mal puesto en una carpeta del usuario con un `repos/` propio."""
    ajenas = [_f(cache / "mi-proyecto" / "main.py", age_days=400),
              _f(cache / "otro-abcdef12" / "notas.txt", age_days=400)]
    assert engine.prune_cache() == (0, 0)
    assert all(p.exists() for p in ajenas)


def test_cargar_sin_cambios_cuenta_como_uso(cache, monkeypatch, tmp_path):
    """Un repo que se abre a diario sin editar no reescribe el índice: sin marca, a los 60
    días el barrido lo borraría vivo. Y el mtime del índice no se toca (marca el sync)."""
    repo = tmp_path / "src" / "app"
    repo.mkdir(parents=True)
    (repo / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    for attr in ("_structural_at", "_generation", "_synced_at", "_save_timers"):
        monkeypatch.setattr(engine, attr, {})
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_SAVE_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(engine, "_WATCH", False)
    engine.ensure_structural(str(repo))
    idx = engine.repo_index_path(str(repo))
    viejo = time.time() - 90 * 86400
    os.utime(repo / "a.py", (viejo - 60, viejo - 60))   # sin cambios desde el índice
    os.utime(idx, (viejo, viejo))
    monkeypatch.setattr(engine, "_indexer", None)   # proceso nuevo: carga de disco
    monkeypatch.setattr(engine, "_structural_at", {})
    monkeypatch.setattr(engine, "_synced_at", {})
    assert engine.ensure_structural(str(repo))["action"] == "load"
    assert abs(idx.stat().st_mtime - viejo) < 2, "el mtime del índice no se toca"
    assert engine.prune_cache() == (0, 0) and idx.exists()
    engine._get_indexer().stop_watch()


def test_valor_roto_de_la_variable_no_rompe_el_import(monkeypatch):
    import importlib
    monkeypatch.setenv("LEO_CACHE_MAX_AGE_DAYS", "sesenta")
    try:
        assert importlib.reload(engine)._CACHE_MAX_AGE_DAYS == 60.0
    finally:
        monkeypatch.delenv("LEO_CACHE_MAX_AGE_DAYS")
        importlib.reload(engine)


def test_borra_temporales_viejos_de_escrituras_cortadas(cache):
    """Un cliente que mata el servidor mientras escribe deja `index-vN.json.gz.tmp<pid>`."""
    d = cache / "app-1234abcd"
    cur = engine._INDEX_FORMAT
    viejos = [_f(d / f"index-v{cur}.json.gz.tmp123", age_days=1), _f(d / "guard-map-v1.json.tmp9-8", age_days=1)]
    quedan = [_f(d / f"index-v{cur}.json.gz"), _f(d / f"index-v{cur}.json.gz.tmp456")]   # en curso
    assert engine.prune_cache() == (2, 0)
    assert not any(p.exists() for p in viejos) and all(p.exists() for p in quedan)


def test_un_archivo_que_desaparece_a_medias_no_corta_el_barrido(cache, monkeypatch):
    d = cache / "app-1234abcd"
    _f(d / f"index-v{engine._INDEX_FORMAT}.json.gz")
    roto = _f(d / "index.json.tmp1-1", age_days=1)
    otro = _f(d / "index.json.tmp2-2", age_days=1)
    viejo = _f(d / "index.json.gz")
    unlink = type(roto).unlink

    def falla(self, *a, **k):   # otro proceso lo renombró entre listar y borrar
        if self.name == roto.name:
            raise FileNotFoundError(self)
        return unlink(self, *a, **k)
    monkeypatch.setattr(type(roto), "unlink", falla)
    assert engine.prune_cache() == (2, 0)
    assert not otro.exists() and not viejo.exists()


def test_borra_el_indice_de_un_repo_que_ya_no_existe(cache, tmp_path):
    """F5: copias y worktrees borrados esperaban 60 días; ahora se van en el barrido siguiente."""
    import gzip
    import json
    vivo = tmp_path / "repo-vivo"
    vivo.mkdir()
    cur = f"index-v{engine._INDEX_FORMAT}.json.gz"
    queda = _f(cache / "vivo-11111111" / cur)
    (queda.parent / "origin").write_text(str(vivo), encoding="utf-8")
    borrado = _f(cache / "copia-22222222" / cur)
    (borrado.parent / "origin").write_text(str(tmp_path / "ya-no-esta"), encoding="utf-8")
    viejo = _f(cache / "antiguo-33333333" / cur)   # índice de antes de la nota: el mapa lo dice
    (viejo.parent / "guard-map-v1.json.gz").write_bytes(
        gzip.compress(json.dumps({"repo": str(tmp_path / "tampoco")}).encode()))
    sin_nota = _f(cache / "sin-nota-44444444" / cur)
    assert engine.prune_cache() == (0, 2)
    assert queda.exists() and sin_nota.exists()
    assert not borrado.parent.exists() and not viejo.parent.exists()


def test_escribir_el_indice_anota_su_origen(cache, tmp_path, monkeypatch):
    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    for attr in ("_structural_at", "_generation", "_synced_at", "_save_timers"):
        monkeypatch.setattr(engine, attr, {})
    monkeypatch.setattr(engine, "_indexer", None)
    monkeypatch.setattr(engine, "_SAVE_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(engine, "_WATCH", False)
    engine.ensure_structural(str(repo))
    assert (engine.repo_index_path(str(repo)).parent / "origin").read_text(encoding="utf-8") == str(repo)


def test_carpetas_que_se_quedan_vacias_se_borran(cache):
    """Borrar un formato viejo dejaba la carpeta vacía y luego no la reconocía como suya:
    900 carpetas vacías acumuladas en un equipo real."""
    cur = engine._INDEX_FORMAT
    solo_viejo = cache / "a-1234abcd"
    _f(solo_viejo / f"index-v{cur - 1}.json.gz")
    vacia = cache / "b-1234abcd"
    vacia.mkdir(parents=True)
    con_origen = cache / "c-1234abcd"
    _f(con_origen / "origin")
    viva = cache / "d-1234abcd"
    _f(viva / f"index-v{cur}.json.gz")
    ajena = cache / "notas"            # no tiene el nombre de una carpeta de índice
    ajena.mkdir(parents=True)
    engine.prune_cache()
    assert sorted(p.name for p in cache.iterdir()) == ["d-1234abcd", "notas"]
