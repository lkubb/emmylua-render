import os
import subprocess
import sys

import pytest

from emmylua_render.jinja import JinjaRenderer
from emmylua_render.raw_models import Index
from emmylua_render.render import Doc
from emmylua_render.type_parser import TypeParser


def make_renderer(index: Index, fmt: str = "markdown", **kwargs) -> JinjaRenderer:
    renderer = JinjaRenderer(None, fmt=fmt, project_name="demo", **kwargs)
    renderer.add_global("doc", Doc(index, TypeParser(index)))
    return renderer


@pytest.fixture
def humanize(api_index):
    renderer = make_renderer(api_index)
    parser = renderer.env.globals["doc"].parser

    def _humanize(ts: str) -> str:
        return renderer.env.filters["humanize"](parser.parse(ts))

    return _humanize


@pytest.mark.parametrize(
    "ts,expected",
    (
        ("string", "`string`"),
        ("demo.Leaf", "[`demo.Leaf`](<#demo.Leaf>)"),
        ("demo.Leaf[]?", "[`demo.Leaf`](<#demo.Leaf>)`[]?`"),
        (
            "(demo.Leaf|string|demo.Inner)",
            "`(`[`demo.Leaf`](<#demo.Leaf>)`|string|`[`demo.Inner`](<#demo.Inner>)`)`",
        ),
        ("demo.Unknown", "`demo.Unknown`"),
        # Never inside string literals
        ('("demo.Leaf"|demo.Leaf)', '`("demo.Leaf"|`[`demo.Leaf`](<#demo.Leaf>)`)`'),
    ),
)
def test_humanize(humanize, ts, expected):
    assert humanize(ts) == expected


def test_humanize_overlapping_names():
    """
    A type name can be part of another one (`my.Class`, `my.Class.Opts`).
    Each needs to be linked as a whole, regardless of the order they are processed in.
    """
    index = Index.model_validate(
        {
            "types": [
                {"type": "class", "name": "my.Class"},
                {"type": "class", "name": "my.Class.Opts"},
                {"type": "class", "name": "Class"},
            ]
        }
    )
    renderer = make_renderer(index)
    humanize = renderer.env.filters["humanize"]
    parser = renderer.env.globals["doc"].parser
    assert humanize(parser.parse("fun(a: my.Class.Opts, b: Class) -> my.Class")) == (
        "`fun(a: `[`my.Class.Opts`](<#my.Class.Opts>)`, b: `[`Class`](<#Class>)`) -> `"
        "[`my.Class`](<#my.Class>)"
    )


def test_filter_is_sorted(api_index):
    doc = Doc(api_index, TypeParser(api_index))
    names = [typ.name for typ in doc.filter("demo.*")]
    assert names == sorted(names)
    assert len(names) == len(api_index.types)
    assert [typ.name for typ in doc.filter("demo.T*", kind="alias")] == [
        "demo.Transform",
        "demo.TransformStr",
        "demo.Tree",
        "demo.Twin.One",
        "demo.Twin.Two",
    ]
    assert [typ.name for typ in doc.filter(kind="mod")] == ["demo.Api"]
    assert doc.is_mod(doc.get("demo.Api"))
    assert not doc.is_mod(doc.get("demo.Session"))


def test_typeref_includes_indirect_references(api_index):
    """
    Types that are only referenced by other types in the type reference
    (to any depth) are included there as well: Opts -> Inner -> Leaf -> Kind
    """
    renderer = make_renderer(api_index)
    out = renderer.render_str('{{ doc.get("demo.Opts").fields.inner }}\n{{ typeref }}')
    for name in ("Inner", "Leaf", "Kind"):
        assert f'<a id="demo.{name}"></a>' in out
    # Not referenced
    assert '<a id="demo.Session"></a>' not in out
    assert '<a id="demo.Opts"></a>' not in out


def test_typeref_skips_rendered_types(api_index):
    renderer = make_renderer(api_index)
    out = renderer.render_str(
        '{{ doc.get("demo.Leaf") }}\n{{ doc.get("demo.Inner") }}\n{{ typeref }}'
    )
    assert out.count('<a id="demo.Leaf"></a>') == 1
    assert out.count('<a id="demo.Inner"></a>') == 1
    assert out.count('<a id="demo.Kind"></a>') == 1


def test_typeref_toc(api_index):
    """Finding out what to include in the type reference must not leak into the ToC."""
    renderer = make_renderer(api_index)
    out = renderer.render_str(
        '{{ toc }}\n{% section "Types" %}\n{{ doc.get("demo.Opts").fields.inner }}\n{{ typeref }}{% endsection %}'
    )
    toc = out[: out.index('<a id="demo-types">')]
    entries = [
        line.strip() for line in toc.splitlines() if line.strip().startswith("*")
    ]
    assert entries == [
        "* [`demo.Inner` (Class)](<#demo.Inner>)",
        "* [`demo.Kind` (Enum)](<#demo.Kind>)",
        "* [`demo.Leaf` (Class)](<#demo.Leaf>)",
    ]


def test_hash_seed_does_not_matter(files, api_dump, tmp_path):
    """
    Types are collected in sets. Their iteration order depends on
    the hash seed, which is random for each interpreter by default.
    """
    outputs = set()
    for seed in ("0", "1", "2", "3"):
        out = subprocess.run(
            [
                sys.executable,
                "-m",
                "emmylua_render.cli",
                "--input",
                str(api_dump),
                "--project-root",
                str(files / "api" / "lua"),
                "--format",
                "md",
                str(files / "api" / "template.jinja"),
            ],
            env=os.environ | {"PYTHONHASHSEED": seed},
            check=True,
            capture_output=True,
            text=True,
        )
        assert not out.stderr
        outputs.add(out.stdout)
    assert len(outputs) == 1
