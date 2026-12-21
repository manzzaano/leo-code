"""Archivos que antes desaparecían del grafo sin aviso; doctor con una ruta que no es carpeta."""
import codecs
import subprocess
import sys
from pathlib import Path

from leo_code.core.parser import extract_from_file, read_source

ROOT = Path(__file__).resolve().parents[1]


def test_bom_utf8_and_utf16_python_files_are_parsed(tmp_path):
    a = tmp_path / "a.py"
    a.write_bytes(codecs.BOM_UTF8 + b"def f():\r\n    return 1\r\n")
    b = tmp_path / "b.py"
    b.write_bytes("def g():\n    return 'ñ'\n".encode("utf-16"))
    assert [c.name for c in extract_from_file(str(a), "python")] == ["f"]
    assert [c.name for c in extract_from_file(str(b), "python")] == ["g"]
    assert read_source(str(a)) == "def f():\n    return 1\n"


def test_doctor_on_a_path_that_is_not_a_directory_fails(tmp_path):
    env = {"PYTHONPATH": str(ROOT), "LEO_UPDATE_CHECK": "0", "LEO_CACHE_DIR": str(tmp_path / "c"),
           "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
           "PATH": __import__("os").environ.get("PATH", ""),
           "HOME": str(tmp_path / "h"), "USERPROFILE": str(tmp_path / "h")}
    p = subprocess.run([sys.executable, "-P", "-m", "leo_code.cli", "doctor", str(tmp_path / "nope")],
                       capture_output=True, text=True, env=env, timeout=120)
    assert p.returncode != 0 and "not a directory" in p.stdout
