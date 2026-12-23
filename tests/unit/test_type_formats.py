"""
Type strings beyond the basics covered in ``test_type_parser``:
Less common forms, forms that differ between EmmyLua releases and
strings we cannot parse at all.
"""

import logging

import pytest

from emmylua_render.type_parser import (
    AliasType,
    ArrayType,
    ClassType,
    CompositeType,
    DocumentedFunction,
    FunctionType,
    GenericAliasInstanceType,
    GenericClassInstanceType,
    GenericStructInstanceType,
    IntersectionType,
    LiteralFloat,
    OpaqueType,
    OptionalType,
    PrimitiveType,
    StructType,
    TableType,
    TupleType,
    UnionType,
    VariadicType,
    strip_alias_expansion,
)


@pytest.mark.parametrize(
    "ts,cls,rendered",
    (
        ("1.5", LiteralFloat, None),
        ("-2.25", LiteralFloat, None),
        ("never", PrimitiveType, None),
        ("io", PrimitiveType, None),
        ("async fun(leaf: demo.Leaf?)", FunctionType, None),
        ("(async fun(leaf: demo.Leaf?))?", OptionalType, None),
        ("sync fun()", FunctionType, None),
        ("fun<T, K>(a: T) -> K", FunctionType, None),
        # undocumented parameters are dumped without type
        ("fun(x) -> any", FunctionType, "fun(x: any) -> any"),
        ("fun(...args: string)", FunctionType, "fun(args: string ...)"),
        # coarsest detail level
        ("fun(...) -> ...", FunctionType, None),
        ("{...}", TableType, None),
        ("table<...>", GenericStructInstanceType, None),
        ("{ a: { b: {...} } }", TableType, None),
        ("{ [1]: integer, a: string, ... }", TableType, None),
        ("(demo.Leaf & demo.Inner, ...)", IntersectionType, None),
        ("(integer,string...)", TupleType, None),
        ("(integer,string, ...)", TupleType, "(integer,string...)"),
        # table literals
        (
            '{ count = 1, name = "two", nested = table, cb = fun(x) -> any, ... }',
            TableType,
            '{ count: 1, name: "two", nested: table, cb: fun(x: any) -> any, ... }',
        ),
        ("{ demo }", TableType, None),
        # keywords are valid names
        ("{ async: boolean, string: string, fun: integer }", TableType, None),
        (
            "fun(self: self, string: string, any: any, multi: integer)",
            FunctionType,
            None,
        ),
        ("foo.async.Bar", StructType, None),
        # type operators
        ("keyof T", CompositeType, None),
        ("T[K]", CompositeType, None),
        ("T extends string and integer or boolean", CompositeType, None),
        ("{ [K in keyof T]?: T[K]; }", CompositeType, None),
        ("{ readonly [K in keyof T]: T[K][]; }", CompositeType, None),
        ("TypeGuard<demo.Leaf>", GenericStructInstanceType, None),
        ("demo.Box<demo.Leaf>", GenericClassInstanceType, None),
        # A generic class by itself, dumped differently between releases
        ("demo.Box<T>", ClassType, "demo.Box"),
        ("demo.Box<T extends demo.Leaf>", ClassType, "demo.Box"),
        ("multi<...>", VariadicType, "unknown ..."),
    ),
)
def test_format(api_parser, caplog, ts, cls, rendered):
    with caplog.at_level(logging.WARNING):
        res = api_parser.parse(ts)
    assert not caplog.records
    assert not api_parser.failures
    assert isinstance(res, cls)
    assert str(res) == (rendered or ts)


def test_variadic_vs_omission(api_parser):
    """Only the whitespace tells `string ...` and `string...` apart."""
    variadic = api_parser.parse("(integer,string ...)")
    assert not variadic.omitted
    assert isinstance(variadic.elements[-1], VariadicType)

    omitted = api_parser.parse("(integer,string...)")
    assert omitted.omitted
    assert not isinstance(omitted.elements[-1], VariadicType)


def test_array_in_union_is_not_flattened(api_parser):
    """
    Arrays dynamically subclass their element type.
    An array of unions must not be mistaken for a nested union.
    """
    res = api_parser.parse("(string|(integer|boolean)[])")
    assert len(res.elements) == 2
    assert isinstance(res.elements[1], ArrayType)
    assert str(res) == "(string|(boolean|integer)[])"


def test_nested_wrappers(api_parser):
    """
    Wrappers dynamically subclass everything they wrap. An optional array
    of optionals must not be mistaken for being optional already.
    """
    res = api_parser.parse("string?[]?")
    assert str(res) == "string?[]?"
    assert res.is_optional
    assert not res.inner.is_optional
    assert res.inner.element_type.is_optional

    res = api_parser.parse("(integer|string?[])")
    assert isinstance(res, UnionType)
    assert not res.is_optional
    assert str(res) == "(integer|string?[])"

    assert str(api_parser.parse("demo.Hook[][]?")) == "demo.Hook[][]?"
    assert not api_parser.parse("demo.Hook[][]").is_optional


@pytest.mark.parametrize(
    "ts,expected",
    (
        ("(integer|boolean)", "(boolean|integer)"),
        ("(number|string|table|nil)", "(nil|table|string|number)"),
        # Only unions of basic types are dumped in random order (by older releases)
        ('("b"|"a")', '("b"|"a")'),
        ("(string|demo.Leaf|integer)", "(string|demo.Leaf|integer)"),
    ),
)
def test_basic_union_order(api_parser, ts, expected):
    assert str(api_parser.parse(ts)) == expected


@pytest.mark.parametrize(
    "ts",
    (
        "fun() -> integer,string",
        "aaa.`T`",
        "(demo.Leaf|what is this)",
        '"unterminated',
    ),
)
def test_unparseable(api_parser, caplog, ts):
    """
    Whatever EmmyLua comes up with next must not fail the render
    (or silently drop the type), but be reported and rendered as is.
    """
    with caplog.at_level(logging.WARNING):
        res = api_parser.parse(ts)
        api_parser.parse(ts)
    assert isinstance(res, OpaqueType)
    assert str(res) == ts
    assert ts in api_parser.failures
    # reported once
    assert len(caplog.records) == 1
    assert ts in caplog.records[0].getMessage()


def test_unparseable_refs(api_parser):
    """References to documented types are still found (and thus linked)."""
    res = api_parser.parse('(demo.Leaf|what is "demo.Inner" this|demo.Kind.)')
    assert {ref.name for ref in res.refs()} == {"demo.Leaf", "demo.Kind"}


@pytest.mark.parametrize(
    "ts,expected",
    (
        ("demo.Opts {\n    level = string?,\n    inner = demo.Inner,\n}", "demo.Opts"),
        ("demo.Opts {\n    a = integer,\n    ...(+3)\n}", "demo.Opts"),
        (
            "demo.Wrapped<integer> = { tags: string[], value: integer }",
            "demo.Wrapped<integer>",
        ),
        (
            "demo.Transform<fun(a: integer) -> table<string,integer>> = fun() -> integer",
            "demo.Transform<fun(a: integer) -> table<string,integer>>",
        ),
        ('demo.Wrapped<">"> = { tags: string[], value: ">" }', 'demo.Wrapped<">">'),
        # nothing to strip
        ("demo.Wrapped<integer>", "demo.Wrapped<integer>"),
        ("{ a = 1, b = 2 }", "{ a = 1, b = 2 }"),
        ("fun(a: integer) -> table<string,integer>", None),
        ('("a = b"|"c")', None),
    ),
)
def test_strip_alias_expansion(ts, expected):
    assert strip_alias_expansion(ts) == (expected or ts)


def test_alias_definitions(api_parser):
    """Alias definitions are dumped with more details, which we need to drop."""
    any_opts = api_parser.parse("demo.AnyOpts")
    assert isinstance(any_opts, AliasType)
    assert isinstance(any_opts.typ, ClassType)
    assert any_opts.typ.name == "demo.Opts"
    assert "inner" in any_opts.fields

    wrapped = api_parser.parse("demo.WrappedInt")
    assert isinstance(wrapped.typ, GenericAliasInstanceType)
    assert str(wrapped.typ) == "demo.Wrapped<integer>"
    # the type variable is substituted in the aliased table
    assert str(wrapped.typ.typ) == "{ tags: string[], value: integer }"

    transform = api_parser.parse("demo.TransformStr")
    assert str(transform.typ) == "demo.Transform<string>"
    assert str(transform.typ.typ) == "fun(value: string) -> string"
    assert not api_parser.failures


def test_recursive_alias(api_parser):
    tree = api_parser.parse("demo.Tree")
    assert isinstance(tree.typ, UnionType)
    assert str(tree.typ) == "(string|demo.Tree[])"
    assert str(tree.typ.elements[1].typ) == "(string|demo.Tree[])"


def test_everything_parses(api_index, api_parser, caplog):
    """The whole demo project is understood, regardless of the EmmyLua release."""
    with caplog.at_level(logging.WARNING):
        for name in api_index.types:
            typ = api_parser.parse(name)
            str(getattr(typ, "typ", ""))
            for member in typ.members.values():
                str(member)
                member.refs()
                if isinstance(member, DocumentedFunction):
                    assert member.parameters is not None
                    assert member.returns is not None
    assert not api_parser.failures
    assert not caplog.records
