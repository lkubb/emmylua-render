import json
import random

import pytest

from emmylua_render.raw_models import Index


def test_order_is_stable(api_dump):
    """emmylua_doc_cli dumps its lists in random order."""
    raw = json.loads(api_dump.read_text())
    expected = Index.model_validate(raw)
    rng = random.Random(42)
    for _ in range(5):
        for kind in ("modules", "types", "globals"):
            rng.shuffle(raw[kind])
        index = Index.model_validate(raw)
        assert list(index.types) == list(expected.types) == sorted(expected.types)
        assert list(index.modules) == list(expected.modules)
        assert list(index.classes) == list(expected.classes)


def test_member_order_is_kept(api_index):
    """Members are dumped in the order they are defined in."""
    assert list(api_index.types["demo.Opts"].members)[:3] == ["level", "event", "side"]


def test_restrict_visibility(api_index):
    session = api_index.types["demo.Session"]
    assert "_reset" in session.members
    assert {"secret", "guarded", "internal"} < set(api_index.types["demo.Opts"].members)

    api_index.restrict_visibility()

    assert "_reset" not in session.members
    assert "save" in session.members
    # Only the annotation counts, not the name
    assert "_hooks" in session.members
    assert not {"secret", "guarded", "internal"} & set(
        api_index.types["demo.Opts"].members
    )
    api = api_index.types["demo.Api"]
    assert set(api.members) == {"setup", "get", "run", "inferred"}
    assert "demo.Session" in api_index.classes


@pytest.mark.parametrize(
    "include,expected",
    (
        (("private",), {"secret"}),
        (("protected", "package"), {"guarded", "internal"}),
        (
            ("private", "protected", "package", "internal"),
            {"secret", "guarded", "internal"},
        ),
    ),
)
def test_include_visibility(api_index, include, expected):
    api_index.restrict_visibility(include)
    members = set(api_index.types["demo.Opts"].members)
    assert members & {"secret", "guarded", "internal"} == expected


def test_restrict_visibility_types():
    index = Index.model_validate(
        {
            "types": [
                {"type": "class", "name": "Public"},
                {"type": "class", "name": "Private", "visibility": "private"},
                {"type": "alias", "name": "Internal", "visibility": "internal"},
            ],
            "globals": [
                {
                    "type": "table",
                    "name": "G",
                    "members": [
                        {"type": "field", "name": "a", "typ": "integer"},
                        {
                            "type": "field",
                            "name": "b",
                            "typ": "integer",
                            "visibility": "package",
                        },
                    ],
                }
            ],
        }
    )
    assert set(index.classes) == {"Public", "Private"}
    index.restrict_visibility()
    assert set(index.types) == {"Public"}
    assert set(index.classes) == {"Public"}
    assert not index.aliases
    assert [member.name for member in index.globals["G"].members] == ["a"]
