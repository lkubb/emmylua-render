"""
Render the demo project in ``tests/files/api`` from dumps of
different emmylua_doc_cli versions.
"""

import json
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from emmylua_render import cli


@pytest.fixture
def render(files: Path, tmp_path: Path, monkeypatch, capsys):
    def _render(dump: Path | dict, *args: str, fmt: str = "md") -> str:
        if isinstance(dump, dict):
            path = tmp_path / "doc.json"
            path.write_text(json.dumps(dump))
            dump = path
        argv = [
            "emmylua-render",
            "--input",
            str(dump),
            "--project-root",
            str(files / "api" / "lua"),
            "--format",
            fmt,
            *args,
            str(files / "api" / "template.jinja"),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        assert cli.main() == 0
        return capsys.readouterr().out

    return _render


LEVEL = '("trace"|"debug"|"info"|"warn"|"error"|"off")?'
EVENT = '("attach"|"detach"|"save"|"load"|"delete"|"restore"...)?'
SIDE = '("left"|"right")?'
ID = "(string|integer)?"


def anchors(out: str) -> set[str]:
    return set(re.findall(r'<a id="([^"]+)"></a>', out))


def test_render(render, api_dump, caplog):
    out = render(api_dump)
    assert not caplog.records
    assert "`unknown`" not in out or "0.17" in api_dump.name
    assert {
        "demo.Api",
        "demo.Api.setup()",
        "demo.Session:save()",
        "demo.Opts",
        "demo.Tree",
        "demo.Hook",
    } < anchors(out)
    # References to aliases of literal unions are resolved (completely)...
    assert '* **mode** `("fast"|"safe")`\\\n  How to trade speed for safety.' in out
    assert (
        '* **fallback_mode**? `("fast"|"safe")`\\\n  How to trade speed for safety.'
    ) in out
    # ...unless they are part of a larger type
    assert "* **modes** [`demo.Mode`](<#demo.Mode>)`[]`\\" in out
    assert f"* **level**? `{LEVEL[:-1]}`\\" in out
    assert (
        '* **event**? `("attach"|"detach"|"save"|"load"|"delete"|"restore"|"reset"'
        '|"rename"|"list")`\\'
    ) in out
    # Others are turned back into references
    assert "* **tree**? [`demo.Tree`](<#demo.Tree>)" in out
    assert "* **on_event**? [`demo.Hook`](<#demo.Hook>)\\" in out
    assert "* **limits**? `(boolean|integer)`\\" in out


def test_all_links_resolve(render, api_dump):
    """Every type we link to is documented somewhere."""
    out = render(api_dump)
    links = set(re.findall(r"\]\(<#([^>]+)>\)", out))
    assert links
    assert links <= anchors(out)
    # Opts -> Inner -> Leaf -> Kind
    assert {"demo.Inner", "demo.Leaf", "demo.Kind"} < links


def test_only_public_by_default(render, api_dump):
    out = render(api_dump)
    for hidden in ("_load", "_pkg", "_reset", "secret", "guarded", "internal"):
        assert hidden not in out


def test_include_visibility(render, api_dump):
    out = render(api_dump, "--include-visibility", "private")
    assert "demo.Api._load()" in anchors(out)
    assert "demo.Session:_reset()" in anchors(out)
    assert "* **secret** `string`" in out
    assert "_pkg" not in out
    assert "guarded" not in out

    out = render(api_dump, "--include-visibility", "all")
    assert {"demo.Api._load()", "demo.Api._pkg()"} < anchors(out)
    assert "* **guarded** `string`" in out
    assert "* **internal** `string`" in out


def test_dump_order_does_not_matter(render, api_dump):
    raw = json.loads(api_dump.read_text())
    expected = render(api_dump)
    rng = random.Random(1337)
    for _ in range(3):
        for kind in ("modules", "types", "globals"):
            rng.shuffle(raw[kind])
        assert render(raw) == expected


# All the ways EmmyLua randomly dumps the same optional reference to an alias in
VARIANTS = {
    "level": ("demo.Level?", LEVEL),
    "event": ("demo.Event?", EVENT),
    "side": ("demo.Twin.One?", SIDE),
    "id": ("demo.Id?", ID, "(integer|string)?"),
    "on_event": ("demo.Hook", "demo.Hook?"),
    "tree": ("demo.Tree?", "(string|demo.Tree[])?"),
    "fallback_mode": ("demo.Mode?", '("fast"|"safe")?'),
}


def test_alias_resolution_does_not_matter(render, api_dump):
    raw = json.loads(api_dump.read_text())
    opts = next(typ for typ in raw["types"] if typ["name"] == "demo.Opts")
    fields = {member["name"]: member for member in opts["members"]}
    for name, variants in VARIANTS.items():
        # Ensure the fixture (still) is what we think it is
        assert fields[name]["typ"] in variants
    outputs = set()
    for i in range(3):
        for name, variants in VARIANTS.items():
            fields[name]["typ"] = variants[i % len(variants)]
        outputs.add(render(raw))
    assert len(outputs) == 1


def test_unknown_format_is_reported(render, api_dump, caplog):
    """Types we cannot parse are rendered as is and reported, not dropped."""
    raw = json.loads(api_dump.read_text())
    opts = next(typ for typ in raw["types"] if typ["name"] == "demo.Opts")
    opts["members"][0]["typ"] = "(demo.Leaf|some future syntax)"
    out = render(raw)
    assert "* **level** `(`[`demo.Leaf`](<#demo.Leaf>)`|some future syntax)`\\" in out
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert "(demo.Leaf|some future syntax)" in messages[0]


def test_warnings_go_to_stderr(files, api_dump, tmp_path):
    raw = json.loads(api_dump.read_text())
    opts = next(typ for typ in raw["types"] if typ["name"] == "demo.Opts")
    opts["members"][0]["typ"] = "(demo.Leaf|some future syntax)"
    dump = tmp_path / "doc.json"
    dump.write_text(json.dumps(raw))
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "emmylua_render.cli",
            "--input",
            str(dump),
            "--project-root",
            str(files / "api" / "lua"),
            "--format",
            "md",
            str(files / "api" / "template.jinja"),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "WARNING: Cannot parse type" in res.stderr
    assert "WARNING" not in res.stdout
    assert "some future syntax" in res.stdout


@pytest.mark.skipif(not shutil.which("pandoc"), reason="Requires pandoc")
def test_render_vimdoc(render, api_dump, caplog):
    out = render(api_dump, fmt="vim")
    assert not caplog.records
    assert "*demo.Api.setup()*" in out
    assert "*demo.Kind*" in out
    assert "|demo.Hook|" in out
    assert "_load" not in out
    tags = set(re.findall(r"\*(demo\.[^*\s]+)\*", out))
    links = set(re.findall(r"\|(demo\.[^|\s]+)\|", out))
    assert links <= tags


def test_doc_cli_path_is_used(files, tmp_path, monkeypatch, capsys, api_dump):
    """`-x` needs to be respected instead of running whatever is in $PATH."""
    doc_cli = tmp_path / "my_emmylua_doc_cli"
    doc_cli.write_text("")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        stdout = "/vimruntime" if cmd[0] == "nvim" else api_dump.read_text()
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.chdir(files / "api")
    monkeypatch.setattr(
        sys,
        "argv",
        ["emmylua-render", "-x", str(doc_cli), "--format", "md", "template.jinja"],
    )
    assert cli.main() == 0
    assert "demo.Api" in capsys.readouterr().out
    doc_cli_calls = [cmd for cmd in calls if cmd[0] != "nvim"]
    assert len(doc_cli_calls) == 1
    assert doc_cli_calls[0][0] == str(doc_cli.resolve())


def test_doc_cli_not_required_with_input(render, api_dump, monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert "demo.Api" in render(api_dump)
