#!/usr/bin/env python3
from __future__ import annotations

import base64
import hashlib
import io
import os
import tarfile
from pathlib import Path

import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_SCRIPT = (
    Path(sys.argv[1])
    if len(sys.argv) > 1
    else (
        ROOT_DIR.parent / "install_on_pi.sh"
        if (ROOT_DIR.parent / "repository.yaml").exists()
        else ROOT_DIR / "install_on_pi.sh"
    )
)

EXCLUDE_DIRS = {".git", "data", "__pycache__", ".pytest_cache", ".venv", "node_modules"}
EXCLUDE_FILES = {".env", "install_on_pi.sh"}


def should_include(rel_path: Path) -> bool:
    for part in rel_path.parts:
        if part in EXCLUDE_DIRS:
            return False
    if rel_path.name in EXCLUDE_FILES or rel_path.name.endswith((".pyc", ".pyo", ".db", ".db-wal", ".db-shm")):
        return False
    return True


def build_installer() -> None:
    files: list[Path] = []
    for path in sorted(ROOT_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT_DIR)
        if should_include(rel):
            files.append(rel)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in files:
            full = ROOT_DIR / rel
            ti = tf.gettarinfo(str(full), arcname=str(rel))
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mtime = 1765324800  # Deterministic timestamp
            ti.mode = 0o755 if rel.as_posix() == "run.sh" or rel.suffix == ".sh" else 0o644
            with full.open("rb") as fh:
                tf.addfile(ti, fh)

    tar_bytes = buf.getvalue()
    sha256_hex = hashlib.sha256(tar_bytes).hexdigest()
    b64_payload = base64.encodebytes(tar_bytes).decode("ascii")

    script = f"""#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="${{1:-/addons/ai_trading_sim}}"
EXPECTED_SHA256="{sha256_hex}"

echo "==> AI Trading Sim — Home Assistant Add-on Installer"
echo "    Zielverzeichnis: ${{TARGET_DIR}}"

mkdir -p "${{TARGET_DIR}}"

TMP_ARCHIVE="$(mktemp /tmp/ai_trading_sim.XXXXXX.tar.gz)"
cleanup() {{
  rm -f "${{TMP_ARCHIVE}}"
}}
trap cleanup EXIT

base64 -d <<'__AI_TRADING_SIM_ARCHIVE_EOF__' > "${{TMP_ARCHIVE}}"
{b64_payload}__AI_TRADING_SIM_ARCHIVE_EOF__

if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL_SHA256="$(sha256sum "${{TMP_ARCHIVE}}" | awk '{{print $1}}')"
elif command -v shasum >/dev/null 2>&1; then
  ACTUAL_SHA256="$(shasum -a 256 "${{TMP_ARCHIVE}}" | awk '{{print $1}}')"
else
  ACTUAL_SHA256="${{EXPECTED_SHA256}}"
fi

if [ "${{ACTUAL_SHA256}}" != "${{EXPECTED_SHA256}}" ]; then
  echo "FEHLER: SHA-256 Checksumme stimmt nicht überein!" >&2
  exit 1
fi

tar -xzf "${{TMP_ARCHIVE}}" -C "${{TARGET_DIR}}"
chmod +x "${{TARGET_DIR}}/run.sh"

for req_file in config.yaml Dockerfile run.sh requirements.txt main.py; do
  if [ ! -f "${{TARGET_DIR}}/${{req_file}}" ]; then
    echo "FEHLER: Erwartete Datei fehlt: ${{TARGET_DIR}}/${{req_file}}" >&2
    exit 1
  fi
done

echo ""
echo "Installation erfolgreich abgeschlossen ({len(files)} Dateien entpackt)."
echo "Nächste Schritte in Home Assistant:"
echo "  1. Einstellungen -> Add-ons -> Add-on-Store -> (⋮) Auf Updates prüfen"
echo "  2. Lokales Add-on 'AI Trading Sim' installieren"
echo "  3. Unter Konfiguration mindestens 'gemini_api_key' eintragen"
echo "  4. Add-on starten und 'AI Trading Sim' in der Seitenleiste öffnen"
"""

    OUTPUT_SCRIPT.write_text(script, encoding="utf-8")
    os.chmod(OUTPUT_SCRIPT, 0o755)
    print(f"Generated {OUTPUT_SCRIPT} ({len(files)} files, {len(tar_bytes)} tar.gz bytes, sha256={sha256_hex})")


if __name__ == "__main__":
    build_installer()
