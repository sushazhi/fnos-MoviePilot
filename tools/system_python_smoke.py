#!/usr/bin/env python3
"""Static contract checks for the fnOS system-Python deployment."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


manifest = read("manifest")
build = read("build.py")
install_init = read("cmd/install_init")
install = read("cmd/install_callback")
upgrade = read("cmd/upgrade_callback")
lib = read("cmd/lib.sh")
workflow = read(".github/workflows/build-and-release.yml")
readme = read("README.md")

assert re.search(r"^install_dep_apps\s*=\s*python314:nodejs_v24\s*$", manifest, re.M)
assert "sys.version_info >= (3,14)" in install_init
assert "mp_fnos_python" in lib and "/var/apps/python314/target/bin/python3" in lib
assert "python -m venv" not in install  # always invoke the resolved interpreter
assert '"${PYTHON_BIN}" -m venv "${VENV_DIR}"' in install
assert "requirements.lock.txt" in install
assert 'CURRENT_DEPS_HASH="$(sha256sum "${REQ_FILE}"' in install
assert '[ "$(cat "${VENV_DIR}/.deps_done"' in install
assert 'pip_install -r "${REQ_FILE}"' in install
assert "CURRENT_DEPS_HASH" in upgrade
assert '"${PYTHON}" -m pip check' in upgrade
assert 'mv "${VENV_DIR}/.deps_done.tmp" "${VENV_DIR}/.deps_done"' in install
assert 'mv "${VENV_DIR}/.deps_done.tmp" "${VENV_DIR}/.deps_done"' in upgrade
assert "sys.version_info >= (3,14)" in install
assert "sys.version_info >= (3,14)" in upgrade
assert '"${PYTHON_BIN}" -m venv "${VENV_DIR}"' in upgrade
assert "export_lock_requirements(_ensure_uv(), MP_DIR)" in build
assert "build_fpk(fnpack_bin, False, target_arch" in build
assert 'python build.py --arch ${{ matrix.arch }}' in workflow
assert "app/python" in workflow and "不应包含 app/python" in workflow
assert "requirements.lock.txt" in workflow
assert "TRIM_PKGVAR/venv" in readme
assert "python312" not in install_init + install + upgrade + lib + workflow

print("SYSTEM_PYTHON_SMOKE_OK")
