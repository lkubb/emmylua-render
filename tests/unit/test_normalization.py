"""
EmmyLua dumps some types differently between otherwise identical runs.
Ensure both variants end up the same.
"""

import pytest

from emmylua_render.raw_models import Index
from emmylua_render.type_parser import AliasType, OptionalType, TypeParser, UnionType

LEVEL = '("trace"|"debug"|"info"|"warn"|"error"|"off")'


@pytest.mark.parametrize(
    "ts",
    (
        "demo.Level?",
        f"{LEVEL}?",
        # order does not matter
        '("off"|"trace"|"debug"|"info"|"warn"|"error")?',
    ),
)
def test_optional_union_alias(api_parser, ts):
    """`Level?` is randomly dumped as reference or as its (optional) definition."""
    res = api_parser.parse(ts)
    assert isinstance(res, OptionalType)
    assert type(res.inner) is AliasType
    assert str(res) == "demo.Level?"


@pytest.mark.parametrize(
    "ts",
    (
        "demo.Event?",
        # Only 6 members of the resolved union are shown...
        '("attach"|"detach"|"save"|"load"|"delete"|"restore"...)?',
        # ...and even less when nested
        '("attach"|"detach"...)?',
    ),
)
def test_abbreviated_union_alias(api_parser, ts):
    assert str(api_parser.parse(ts)) == "demo.Event?"


def test_nested_union_alias(api_parser):
    res = api_parser.parse(f"table<string,{LEVEL}?>")
    assert str(res) == "table<string,demo.Level?>"
    res = api_parser.parse(f"fun(level: {LEVEL}?) -> {LEVEL}?")
    assert str(res) == "fun(level: demo.Level?) -> demo.Level?"


@pytest.mark.parametrize(
    "ts",
    (
        # not optional, hence never the result of EmmyLua resolving an alias
        LEVEL,
        # not the same union
        '("trace"|"debug")?',
        '("trace"|"debug"|"info"|"warn"|"error"|"off"|"silent")?',
        '("trace"|"debug"|"info"|"warn"|"error"|"silent"...)?',
    ),
)
def test_other_unions_are_kept(api_parser, ts):
    res = api_parser.parse(ts)
    assert not res.refs()
    assert str(res) == ts


@pytest.mark.parametrize(
    "ts", ("demo.Twin.One?", "demo.Twin.Two?", '("left"|"right")?')
)
def test_ambiguous_union_alias(api_parser, ts):
    """
    If aliases are defined as the same union, we cannot know which one it was.
    To be deterministic, such references are always resolved.
    """
    res = api_parser.parse(ts)
    assert isinstance(res.inner, UnionType)
    assert str(res) == '("left"|"right")?'
    # Other references are dumped reliably
    assert str(api_parser.parse("demo.Twin.One")) == "demo.Twin.One"
    assert str(api_parser.parse("demo.Twin.One[]?")) == "demo.Twin.One[]?"


@pytest.mark.parametrize("ts", ("demo.Id?", "(string|integer)?", "(integer|string)?"))
def test_basic_union_alias(api_parser, ts):
    """
    A union of basic types likely shows up independently of the alias
    that happens to be defined the same.
    """
    assert str(api_parser.parse(ts)) == "(string|integer)?"


@pytest.mark.parametrize("ts", ("demo.Hook", "demo.Hook?"))
def test_optional_alias(api_parser, ts):
    """
    References to aliases of optional types are randomly dumped with
    or without the redundant optional marker.
    """
    res = api_parser.parse(ts)
    assert type(res) is AliasType
    assert str(res) == "demo.Hook"
    assert res.is_optional
    # Templates render optional types as `name? <inner>`
    assert res.inner is res


def test_optional_alias_wrapped(api_parser):
    hooks = api_parser.parse("demo.Hook[]")
    assert not hooks.is_optional
    assert str(api_parser.parse("demo.Hook[]?")) == "demo.Hook[]?"
    # A regular alias
    level = api_parser.parse("demo.Level")
    assert not level.is_optional


def test_alias_definition_is_kept(api_parser):
    """Aliases must not be turned into references to themselves."""
    assert str(api_parser.parse("demo.Level").typ) == LEVEL
    assert isinstance(api_parser.parse("demo.Hook").typ, OptionalType)
    assert not isinstance(api_parser.parse("demo.Hook").typ.inner, AliasType)


def test_optional_union_alias_definition():
    """An alias of an optional union does not reference itself either."""
    index = Index.model_validate(
        {
            "types": [
                {"type": "alias", "name": "Side", "typ": '("left"|"right")'},
                {"type": "alias", "name": "MaybeSide", "typ": '("left"|"right")?'},
            ]
        }
    )
    parser = TypeParser(index)
    maybe = parser.parse("MaybeSide")
    assert maybe.is_optional
    assert str(maybe.typ) == "Side?"
    assert str(parser.parse("MaybeSide?")) == "MaybeSide"
    assert str(parser.parse('("left"|"right")?')) == "Side?"


def test_abbreviated_nested_members(api_parser):
    """
    Resolved aliases are dumped with less details than their definition,
    which gets coarser the deeper they are nested.
    """
    index = Index.model_validate(
        {
            "types": [
                {"type": "class", "name": "A"},
                {"type": "class", "name": "B"},
                {
                    "type": "alias",
                    "name": "Spec",
                    "typ": "(A|string|(A|string|B)[]|{ a: { b: integer } }|fun(a: A) -> B)",
                },
            ]
        }
    )
    parser = TypeParser(index)
    for ts in (
        "(A|string|(A|string|B)[]|{ a: { b: integer } }|fun(a: A) -> B)?",
        "(A|string|(A|string...)[]|{ a: {...} }|fun(...) -> ...)?",
        "(A|string|(A|string...)[]...)?",
    ):
        assert str(parser.parse(ts)) == "Spec?"
    for ts in (
        # an array of something else
        "(A|string|(A|integer...)[]...)?",
        # an array of arrays
        "(A|string|(A|string...)[][]...)?",
    ):
        assert str(parser.parse(ts)) == ts


def test_alias_of_alias():
    """We cannot tell which alias in a chain was referenced."""
    index = Index.model_validate(
        {
            "types": [
                {"type": "alias", "name": "Side", "typ": '("left"|"right")'},
                {"type": "alias", "name": "Edge", "typ": "Side"},
            ]
        }
    )
    parser = TypeParser(index)
    for ts in ("Side?", "Edge?", '("left"|"right")?'):
        assert str(parser.parse(ts)) == '("left"|"right")?'
    assert str(parser.parse("Edge")) == "Edge"


def test_cyclic_aliases():
    """Nonsensical, but must not hang."""
    index = Index.model_validate(
        {
            "types": [
                {"type": "alias", "name": "A", "typ": "B"},
                {"type": "alias", "name": "B", "typ": "A"},
                {
                    "type": "alias",
                    "name": "C",
                    "typ": '("x"|"y"|{ next: ("x"|"y"...)? })',
                },
                {
                    "type": "alias",
                    "name": "D",
                    "typ": '("x"|"y"|{ next: ("x"|"y"...)? })',
                },
            ]
        }
    )
    parser = TypeParser(index)
    assert not parser.parse("A").is_optional
    assert str(parser.parse("A?")) == "A?"
    assert str(parser.parse("C?").inner.elements[0]) == '"x"'
    assert str(parser.parse("C").typ)


def test_normalization_can_be_disabled(api_index):
    parser = TypeParser(api_index, normalize=False)
    assert str(parser.parse(f"{LEVEL}?")) == f"{LEVEL}?"
    assert str(parser.parse("demo.Hook?")) == "demo.Hook?"
