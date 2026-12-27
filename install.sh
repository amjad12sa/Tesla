#!/usr/bin/env bash
set -euo pipefail

tesla_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
tesla_python="$tesla_dir/.venv/bin/python"
if [[ ! -x "$tesla_python" ]]; then
    python3 -m venv "$tesla_dir/.venv"
fi
"$tesla_python" -m pip install -r "$tesla_dir/requirements.txt"

"$tesla_python" - "$tesla_dir" <<'PY'
from pathlib import Path
from shlex import quote
import re
import sys

root = Path(sys.argv[1])
bashrc = Path.home() / ".bashrc"
start = b"# >>> Tesla alias >>>"
end = b"# <<< Tesla alias <<<"
python = quote(str(root / ".venv/bin/python"))
script = quote(str(root / "tesla.py"))
assignment = f"alias tesla={quote(python + ' ' + script)}".encode()
original = bashrc.read_bytes() if bashrc.exists() else b""
block = b"\n".join((start, assignment, end, b""))
pattern = re.compile(rb"^" + re.escape(start) + rb"\r?\n.*?^" + re.escape(end) + rb"(?:\r?\n|$)", re.M | re.S)
if pattern.search(original):
    updated = pattern.sub(lambda _: block, original, count=1)
else:
    separator = b"\n\n" if original and not original.endswith(b"\n") else b"\n" if original else b""
    updated = original + separator + block
if updated != original:
    bashrc.write_bytes(updated)
print("Tesla is available in every new Bash terminal. In this terminal, run: source ~/.bashrc")
PY
