"""
Regenerate the ``emmylua_doc_cli`` dumps of this demo project.

    python tests/files/api/dump.py /path/to/emmylua_doc_cli [...]

Writes ``doc-<version>.json`` next to this file for each binary passed.
Paths are made relative to this directory and the (randomly ordered) lists
are sorted to keep diffs readable. Note that EmmyLua randomly dumps optional
references to aliases resolved or not, so regenerating can change those.
"""

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent.resolve()


def dump(doc_cli: str) -> Path:
    version = subprocess.run(
        [doc_cli, "--version"], check=True, capture_output=True, text=True
    ).stdout.split()[-1]
    raw = subprocess.run(
        [doc_cli, "-c", ".emmyrc.json", "-f", "json", "-o", "stdout", "lua/"],
        check=True,
        capture_output=True,
        text=True,
        cwd=HERE,
    ).stdout
    data = json.loads(raw.replace(str(HERE) + "/", ""))
    for kind in ("modules", "types", "globals"):
        data[kind].sort(key=lambda item: item["name"])
    out = HERE / f"doc-{version}.json"
    out.write_text(json.dumps(data, indent=2) + "\n")
    return out


if __name__ == "__main__":
    for path in sys.argv[1:]:
        print(dump(path))
