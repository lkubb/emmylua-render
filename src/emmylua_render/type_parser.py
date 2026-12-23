"""
Transform the raw emmylua_doc_cli output structure to support easy rendering.
Uses an EBNF parser (Lark) to inspect the strings that emmylua_doc_cli outputs,
especially for aliases in their ``typ`` attribute.
"""

import logging
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import cached_property
from typing import Literal, Self

from lark import Lark, Token, Transformer, v_args
from lark.exceptions import UnexpectedInput

from emmylua_render.raw_models import (
    Alias,
    Class,
    FieldMember,
    FnMember,
    Index,
    LuaEnum,
    LuaType,
    Property,
)

log = logging.getLogger(__name__)

"""
Approximate grammar for the type strings ``emmylua_doc_cli`` emits.

The strings are produced by EmmyLua's type humanizer (``humanize_type.rs``),
they are meant for hover popups and not for machine consumption. They exhibit
some differences to the usual annotations:

* Function returns are indicated with ``->`` instead of ``:``: ``fun(a: integer) -> boolean``
* Tuples use parentheses instead of brackets: ``(integer,string)``
* With the exception of function args and intersections, elements are not separated by spaces.
* Long or deeply nested types are abbreviated. Everything but alias definitions is
  rendered with detail level ``Simple``, which shows at most 6 union and 8 other members
  and gets coarser with each nesting level:

  * unions and tuples end in ``...``: ``(1|2...)``, ``(integer,string...)``
  * intersections, objects and multi-returns end in ``, ...``: ``(Foo & Bar, ...)``
  * deeply nested types collapse to ``{...}``, ``table<...>``, ``multi<...>`` or ``fun(...) -> ...``

  There is no way to get at the omitted parts.
* A simple variadic is distinguished from an omission by a space only:
  ``(integer,string...)`` (omission) vs. ``(integer,string ...)`` (variable number of strings).
  This is why ``VARIADIC_DOTS`` includes the leading whitespace.
* Table literals (inferred from code, not from annotations) use ``=``: ``{ a = 1, b = string }``
* Alias definitions are rendered with detail level ``Documentation``. This expands
  aliased classes (``my.Class {\n    field = string,\n}``) and generic alias instances
  (``my.Alias<string> = string[]``), which is undone by ``strip_alias_expansion``
  before parsing.

Anything the grammar does not understand is not an error, see ``TypeParser``.
"""
TYPE_GRAMMAR = r"""
    ?start: type

    ?type: primary_type
         | variadic_type
         | conditional_type

    // The leading whitespace of VARIADIC_DOTS tells variadics (`string ...`)
    // and omissions (`string...`) apart.
    variadic_type: \
        primary_type VARIADIC_DOTS
      | MULTI "<" "..." ">" -> complex_variadic_type

    // `T extends U and X or Y` (conditional type), `T extends U` (bare constraint)
    conditional_type: primary_type EXTENDS primary_type [AND type OR type]

    ?primary_type: basic_type | suffix_type
    ?suffix_type: \
        (basic_type|suffix_type) "?" -> optional_type        // string?
      | (basic_type|suffix_type) "[]" -> array_type          // string[]
      | (basic_type|suffix_type) "[" type "]" -> index_type  // T[K]
      | "(" (function_void_type|function_ret_type) ")" "?" -> optional_type // (fun(foo: integer): string)?
      // Note: EmmyLua always dumps (fun())? as (fun())? and (fun())[] as fun()[], so no special casing needed for arrays.
      //       Optional funs would be interpreted as optional tuples with one fun element otherwise.

    ?basic_type: \
        literal_type                             // "string", 34, 1.5, false, true
      | function_void_type
      | function_ret_type
      | table_type                               // {foo: boolean, [integer]: boolean?}
      | mapped_type                              // { [K in keyof T]?: T[K]; }
      | generic_struct_type                      // my.Container<number, string>
      | struct_type                              // my.custom.Class
      | primitive_type                           // number, string, boolean, nil, any, userdata, unknown, ...
      | tuple_type                               // (integer, string), (string, any ...)
      | KEYOF primary_type -> keyof_type         // keyof T
      | "(" primary_type ("|" primary_type)+ ")" -> union_type               // (integer|number), ("foo"|"bar"|boolean)
      | "(" primary_type ("&" primary_type)+ ")" -> intersection_type        // (MyTrait & MyOtherTrait)
      | "(" primary_type ("|" primary_type)+ "..." ")" -> union_type_omitted // (1|2|3|4|5|6...)
      | "(" primary_type ("&" primary_type)+ "..." ")" -> intersection_type_omitted
      | "(" primary_type ("&" primary_type)+ "," "..." ")" -> intersection_type_omitted // (A & B, ...)

    // This raises ambiguity a lot and it's not emitted by emmylua: (e.g. `integer|string`, `(foo|bar)|baz`, `foo & (bar|baz)`)
    // ?basic_type_extended: \
    //     primary_type ("|" primary_type)+ -> union_type                       // union without parentheses, this is not emitted by EmmyLua though
    //   | primary_type ("&" primary_type)+ -> intersection_type                // intersection without parentheses, is not emitted by EmmyLua though

    tuple_type: "(" type_list ")"
              | "(" type_list "..." ")" -> tuple_type_omitted                   // (integer,string...)

    type_list: _type_list_item ("," _type_list_item)*
    _type_list_item: type | list_omission
    list_omission: DOTS                                                         // table<...>, (integer,string, ...)

    // function
    // FIXME: Return parsing introduces ambiguity with `?`/`[]`/`...`.
    //        Since `function_type` is a `primary_type`, fun() -> integer?
    //        could be parsed as (fun() -> integer)? or fun() -> (integer?)
    //        LALR resolves this as shift, i.e. the suffix belongs to the return type,
    //        which is what EmmyLua means as well.
    function_void_type: [fun_modifier] "fun" [fun_generics] "(" [param_list] ")"
    function_ret_type: function_void_type "->" type
                     | function_void_type "->" DOTS -> function_ret_omitted     // fun(...) -> ...
    !fun_modifier: ASYNC | SYNC
    fun_generics: "<" name ("," name)* ">"
    param_list: param ("," param)*
    param: name ":" type -> named_param
         | DOTS ":" type -> named_param
         | DOTS name [":" type] -> vararg_param
         | DOTS  -> unnamed_param
         | type -> unnamed_param

    // table/"list"/"array"/inline "object"
    table_type: "{" [_table_field_list] "}"
    _table_field_list: table_field ("," table_field)*
    table_field: name ":" type -> array_named_field
               | name "=" type -> array_named_field
               | "[" type "]" ":" type -> array_typed_field
               | "[" type "]" "=" type -> array_typed_field
               | DOTS -> array_omission
               | type -> array_unnamed_field
    mapped_type: "{" [READONLY] "[" name IN type "]" [QMARK] ":" type ";" "}"

    // classes/enums/aliases
    struct_type: IDENTIFIER ("." name)*
    generic_struct_type: struct_type "<" type_list ">"

    // literals
    ?literal_type: integer_literal
                 | float_literal
                 | string_literal
                 | boolean_literal
    string_literal: ESCAPED_STRING
    integer_literal: SIGNED_INT
    float_literal: SIGNED_FLOAT
    boolean_literal: "true" -> literal_true
                   | "false" -> literal_false

    // "inbuilt" types, without table (needs to be generic, causes collision)
    primitive_type: "nil" -> primitive_nil
                  | BOOLEAN -> primitive_boolean
                  | NUMBER -> primitive_number
                  | INTEGER -> primitive_integer
                  | USERDATA -> primitive_userdata
                  | LIGHTUSERDATA -> primitive_lightuserdata
                  | THREAD -> primitive_thread
                  | ANY -> primitive_any
                  | VOID -> primitive_nil
                  | SELF -> primitive_self
                  | "function" -> primitive_function
                  | STRING -> primitive_string
                  | UNKNOWN -> primitive_unknown
                  | IO -> primitive_io
                  | GLOBAL -> primitive_global
                  | NEVER -> primitive_never

    // Keywords are reserved by the lexer, but perfectly valid names for
    // function parameters, table fields and type name segments.
    // Lua keywords (nil, function, true, false, in, and, or) are left out.
    ?name: IDENTIFIER | BOOLEAN | NUMBER | INTEGER | USERDATA | LIGHTUSERDATA
         | THREAD | ANY | VOID | SELF | STRING | UNKNOWN | IO | GLOBAL | NEVER
         | FUN | ASYNC | SYNC | MULTI | KEYOF | EXTENDS | READONLY

    // Terminals
    DOTS: "..."
    VARIADIC_DOTS.2: /[ \t]+\.\.\./
    QMARK: "?"
    FUN: "fun"
    ASYNC: "async"
    SYNC: "sync"
    MULTI: "multi"
    KEYOF: "keyof"
    EXTENDS: "extends"
    READONLY: "readonly"
    IN: "in"
    AND: "and"
    OR: "or"
    BOOLEAN: "boolean"
    NUMBER: "number"
    INTEGER: "integer"
    USERDATA: "userdata"
    LIGHTUSERDATA: "lightuserdata"
    THREAD: "thread"
    ANY: "any"
    VOID: "void"
    SELF: "self"
    STRING: "string"
    UNKNOWN: "unknown"
    IO: "io"
    GLOBAL: "global"
    NEVER: "never"
    SIGNED_INT: ["-"] INT
    SIGNED_FLOAT.2: ["-"] INT "." INT
    %import common.INT
    %import common.CNAME -> IDENTIFIER
    %import common.ESCAPED_STRING // uses double-quotes only, but emmylua always dumps string literals with double quotes

    %import common.WS
    %ignore WS
"""


class _fallback_attribute:
    """
    A read-only property that yields to instance attributes of the same name.
    """

    def __init__(self, func):
        self.func = func
        self.__doc__ = func.__doc__

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        return self.func(obj)


def wrapper_class(wrapper: type, inner, name: str) -> type:
    """
    Create the class for an instance of ``wrapper`` (optional/array/variadic/field)
    around ``inner``, which subclasses the class of ``inner``.
    """
    # Don't rely on inheriting the behavior of the wrapper: The class of `inner`
    # can be a wrapper class itself, which would take precedence if we have
    # to leave `wrapper` out of the bases below.
    namespace = {
        name: attr
        for name, attr in vars(wrapper).items()
        if not name.startswith("__")
        or name in ("__getattribute__", "__str__", "__repr__")
    }
    namespace["_wrapper"] = wrapper
    try:
        return type(name, (wrapper, type(inner)), namespace)
    except TypeError:
        # `inner` (or something it wraps) is wrapped by `wrapper` already (`string?[]?`),
        # there is no consistent method resolution order with `wrapper` in front.
        return type(name, (type(inner),), namespace)


def wrapper_of(typ) -> type | None:
    """
    Optional, array and variadic types dynamically subclass the type they wrap,
    hence they pass ``isinstance`` checks for it (and for everything it wraps
    in turn, e.g. ``string?[]`` is an instance of ``OptionalType``).
    Returns the class of the outermost wrapper, if any.
    """
    return vars(type(typ)).get("_wrapper")


def is_wrapped(typ) -> bool:
    return wrapper_of(typ) is not None


def wrapped_repr(inner, *, name_prefix="", name_suffix=""):
    inner_repr = repr(inner)
    inner_name = type(inner).__name__
    if inner_repr.startswith(inner_name):
        repr_name = name_prefix + inner_name + name_suffix
        rest = inner_repr[len(inner_name) :]
    elif (sub_pos := inner_repr.find("([{")) > 0:
        inner_name, rest = inner_repr[0:sub_pos], inner_repr[sub_pos:]
    elif inner_repr.startswith(short_name := inner_name.replace("Type", "")):
        repr_name = name_prefix + short_name + name_suffix
        rest = inner_repr[len(short_name) :]
    else:
        repr_name, rest = name_prefix + inner_repr + name_suffix, ""
    return repr_name + rest


class TypeKind(Enum):
    PRIMITIVE = "primitive"
    UNION = "union"
    INTERSECTION = "intersection"
    TUPLE = "tuple"
    TABLE = "table"
    FUNCTION = "function"
    LITERAL = "literal"
    ARRAY = "array"
    OPTIONAL = "optional"
    VARIADIC = "variadic"
    STRUCT = "struct"
    CLASS = "class"
    ALIAS = "alias"
    ENUM = "enum"
    GENERIC_STRUCT_INSTANCE = "generic_struct_instance"
    GENERIC_CLASS_INSTANCE = "generic_class_instance"
    GENERIC_ALIAS_INSTANCE = "generic_alias_instance"
    GENERIC_ENUM_INSTANCE = "generic_enum_instance"
    COMPOSITE = "composite"
    OPAQUE = "opaque"


@dataclass(frozen=True)
class ResolvedType:
    kind: TypeKind = field(init=False, repr=False)
    parser: "TypeParser" = field(kw_only=True, repr=False, compare=False)

    @property
    def is_optional(self) -> bool:
        """
        Overridden by OptionalType
        """
        return False

    def substitute_typevars(self, _typevars: dict[str, "ResolvedType"]) -> Self:
        # Many types can contain generic parameters, so we should be able to just
        # map the function down the chain. By default, don't substitute anything.
        return self

    def __deepcopy__(self, memo):
        """
        Because of some shenanigans in the class structure, we need to account for
        circular references in instance dicts. Centralize it here since all affected
        classes inherit from this one.
        Because that's not fun enough, we also inject a reference to the parser into
        most instances. It should not (and cannot) be deepcopied.
        """
        cls = type(self)
        new_self = cls.__new__(cls)
        memo[id(self)] = new_self
        new_attrs = {}
        has_parser = False
        for k, v in self.__dict__.items():
            if k == "parser":
                # having the parser in here is shenanigan no 2
                has_parser = True
                continue
            new_attrs[k] = deepcopy(v, memo)
        if has_parser:
            new_attrs["parser"] = self.parser
        object.__setattr__(new_self, "__dict__", new_attrs)
        return new_self

    def refs(self) -> set[Self]:
        """
        Get all referenced struct types.
        """
        return set()


@dataclass(frozen=True)
class PrimitiveType(ResolvedType):
    kind: TypeKind = field(init=False, repr=False, default=TypeKind.PRIMITIVE)
    parser: "TypeParser | None" = field(
        kw_only=True, repr=False, compare=False, default=None
    )
    name: str

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return self.name.capitalize()


# Make repr a bit nicer by creating classes for common types:


@dataclass(frozen=True)
class StringType(PrimitiveType):
    name: Literal["string"] = field(init=False, repr=False, default="string")

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class BooleanType(PrimitiveType):
    name: Literal["boolean"] = field(init=False, repr=False, default="boolean")

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class NumberType(PrimitiveType):
    name: Literal["number"] = field(init=False, repr=False, default="number")

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class IntegerType(PrimitiveType):
    name: Literal["integer"] = field(init=False, repr=False, default="integer")

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class UnknownType(PrimitiveType):
    name: Literal["unknown"] = field(init=False, repr=False, default="unknown")

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class NilType(PrimitiveType):
    name: Literal["nil"] = field(init=False, repr=False, default="nil")

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class AnyType(PrimitiveType):
    name: Literal["any"] = field(init=False, repr=False, default="any")

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class DocumentedType:
    """
    Base class for anything that could be resolved to an EmmyLua ``Property``.
    """

    typedef: Property = field(repr=False, compare=False, kw_only=True)
    _tags: dict[str, str] | None = field(
        init=False, repr=False, compare=False, default=None
    )

    @property
    def desc(self) -> str | None:
        return self.typedef.description

    @property
    def visibility(self) -> str | None:
        return self.typedef.visibility

    @property
    def deprecated(self) -> bool:
        return self.typedef.deprecated

    @property
    def deprecated_reason(self) -> str | None:
        return self.typedef.deprecation_reason

    @property
    def tags(self) -> dict[str, str]:
        if self._tags is None:
            object.__setattr__(
                self,
                "_tags",
                {tag.tag_name: tag.content for tag in (self.typedef.tag_content or [])},
            )
        return self._tags or {}


class DocumentedField(DocumentedType):
    """
    Represents a field on a documented struct that is not a function.
    """

    typedef: FieldMember
    typ: ResolvedType  # making this a generic yields MRO resolution issues

    def __init__(
        self,
        typ: ResolvedType,
        *,
        typedef: FieldMember,
        fallback_desc: str | None = None,
    ):
        """
        Dynamically subclass ``typ``. For a weak justification
        of this worrying pattern, see ``OptionalType``.

        ``fallback_desc`` is the description of the alias ``typ`` was
        resolved from, if any. See ``TypeParser.parse_member``.
        """
        DocumentedType.__init__(self, typedef=typedef)
        object.__setattr__(self, "typ", typ)
        object.__setattr__(self, "fallback_desc", fallback_desc)
        object.__setattr__(
            self, "__orig_attrs", tuple(x for x in dir(self) if not x.startswith("__"))
        )

        self.__class__ = wrapper_class(
            self.__class__, typ, typ.__class__.__name__ + "Field"
        )

    def __getattribute__(self, k):
        if k.startswith("__") or k in object.__getattribute__(self, "__orig_attrs"):
            return object.__getattribute__(self, k)
        return getattr(self.typ, k)

    def substitute_typevars(self, typevars: dict[str, ResolvedType]) -> Self:
        inner = self.typ.substitute_typevars(typevars)
        return DocumentedField(
            typedef=self.typedef, typ=inner, fallback_desc=self.fallback_desc
        )

    @property
    def name(self) -> str:
        return self.typedef.name

    @property
    def desc(self) -> str | None:
        return self.typedef.description or self.fallback_desc

    @classmethod
    def from_member(
        cls,
        parser: "TypeParser",
        member: FieldMember,
        typevar_ctx: dict[str, str | None] | None = None,
    ) -> "DocumentedField":
        """
        Bridge anonymous type strings emitted by emmylua_doc_cli with rich docs
        derived from docstrings for classes etc..
        """
        fallback_desc = None
        if literal := getattr(member, "literal", None):
            resolved = parser.parse(literal)
        else:
            resolved, fallback_desc = parser.parse_member(member.typ)
        new = cls(resolved, typedef=member, fallback_desc=fallback_desc)
        if typevar_ctx:
            return new.substitute_typevars(typevar_ctx)
        return new

    def __repr__(self) -> str:
        return wrapped_repr(self.typ, name_suffix="Field")


@dataclass(frozen=True)
class FunctionType(ResolvedType):
    kind: TypeKind = field(init=False, repr=False, default=TypeKind.FUNCTION)
    params: tuple[tuple[str | None, ResolvedType], ...]
    rets: ResolvedType | None = None  # multiple returns are modeled via tuples
    # `async fun()`/`sync fun()`. Not named `is_async` since this would collide
    # with the property `DocumentedFunction` derives from its definition.
    async_state: Literal["async", "sync"] | None = None
    # `fun<T, K>(a: T) -> K`, only dumped for inferred (undocumented) functions
    type_params: tuple[str, ...] = ()

    def substitute_typevars(self, typevars: dict[str, ResolvedType]) -> Self:
        params = tuple(
            (param[0], param[1] and param[1].substitute_typevars(typevars))
            for param in self.params
        )
        rets = self.rets and self.rets.substitute_typevars(typevars) or None
        return replace(self, params=params, rets=rets)

    def is_void(self) -> bool:
        return self.rets is None

    def __str__(self) -> str:
        rendered_params = [
            (f"{param[0]}: {param[1]}" if param[0] is not None else str(param[1]))
            if not isinstance(param[1], VariadicType)
            or not isinstance(param[1].element_type, AnyType)
            else "..."  # render fun(foo: integer, ...) the same way (doesn't work in tuples, where it requires [integer, any ...])
            for param in self.params
        ]
        rend = "fun"
        if self.async_state:
            rend = f"{self.async_state} fun"
        if self.type_params:
            rend += f"<{', '.join(self.type_params)}>"
        rend += f"({', '.join(rendered_params)})"
        if self.rets:
            rend += f" -> {self.rets}"
        return rend

    def __repr__(self) -> str:
        name = type(self).__name__.replace("Type", "")
        params = ", ".join(
            ": ".join((name, f"[{repr(typ)}]") if name else (f"[{repr(typ)}]",))
            for name, typ in self.params
        )
        ret = ""
        if self.rets:
            # FIXME: Not really correct since multiple rets are modeled as tuples as well,
            #        but we currently can't tell them apart here without the typedef
            ret = f" => {repr(self.rets)}"
        return f"{name}({params}){ret}"

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        ret = set()
        for param in self.params:
            if param[1] is not None:
                ret = ret.union(param[1].refs())
        if self.rets is not None:
            ret = ret.union(self.rets.refs())
        return ret


@dataclass(frozen=True)
class DocumentedParameter:
    name: str | None
    desc: str | None
    typ: ResolvedType
    orig_typ: str | None


@dataclass(frozen=True)
class DocumentedFunction(FunctionType, DocumentedType):
    typedef: FnMember = field(repr=False, compare=False, kw_only=True)
    typevar_ctx: dict[str, str | None] | None = None
    # Descriptions of the aliases parameter/return types were resolved from,
    # see ``TypeParser.parse_member``. Used if they are not described themselves.
    param_descs: tuple[str | None, ...] = field(default=(), repr=False, compare=False)
    ret_descs: tuple[str | None, ...] = field(default=(), repr=False, compare=False)
    _generics: tuple[tuple[str, str | None]] = field(
        init=False, repr=False, compare=False, default=None
    )
    _returns: list[DocumentedParameter] = field(
        init=False, repr=False, compare=False, default=None
    )
    _parameters: list[DocumentedParameter] = field(
        init=False, repr=False, compare=False, default=None
    )
    _overloads: list[FunctionType] = field(
        init=False, repr=False, compare=False, default=None
    )

    @property
    def name(self) -> str:
        return self.typedef.name

    @property
    def is_async(self) -> bool:
        return self.typedef.is_async

    @property
    def is_meth(self) -> bool:
        return self.typedef.is_meth

    @property
    def is_generic(self) -> bool:
        return bool(self.typedef.generics)

    @property
    def is_nodiscard(self) -> bool:
        return self.typedef.is_nodiscard

    @property
    def nodiscard_message(self) -> str | None:
        return self.typedef.nodiscard_message

    @property
    def generics(self) -> tuple[tuple[str, str | None]]:
        if not self._generics:
            object.__setattr__(
                self,
                "_generics",
                tuple(
                    (generic.name, generic.base) for generic in self.typedef.generics
                ),
            )
        return self._generics

    @property
    def overloads(self) -> tuple[tuple[str, str | None]]:
        if not self._overloads:
            object.__setattr__(
                self,
                "_overloads",
                tuple(map(self.parser.parse, self.typedef.overloads)),
            )
        return self._overloads

    @property
    def parameters(self) -> list[DocumentedParameter]:
        if not self._parameters:
            ret = []
            for i, param in enumerate(self.typedef.params):
                ret.append(
                    {
                        "name": param.name,
                        "desc": param.desc or dict(enumerate(self.param_descs)).get(i),
                        "orig_typ": param.typ,
                    }
                )
            for i, param in enumerate(self.params):
                assert not param[0] or param[0] == ret[i]["name"]
                ret[i]["typ"] = param[1]
            object.__setattr__(
                self, "_parameters", list(map(lambda x: DocumentedParameter(**x), ret))
            )
        return self._parameters

    @property
    def returns(self) -> list[DocumentedParameter]:
        if not self._returns:
            ret = []
            try:
                if self.rets is not None:
                    for i, param in enumerate(self.typedef.returns):
                        ret.append(
                            {
                                "name": param.name,
                                "desc": param.desc
                                or dict(enumerate(self.ret_descs)).get(i),
                                "orig_typ": param.typ,
                            }
                        )
                    # An error that happens in parsing is that a tuple is
                    # misinterpreted as multiple returns (because they are
                    # dumped in parentheses instead of brackets for some reason).
                    # Since we have the proper type declaration, fix it here
                    if self.rets.kind != TypeKind.TUPLE or len(ret) != len(
                        self.rets.elements
                    ):
                        ret[0]["typ"] = self.rets
                    else:
                        for i, rettyp in enumerate(self.rets.elements):
                            ret[i]["typ"] = rettyp
                object.__setattr__(
                    self, "_returns", list(map(lambda x: DocumentedParameter(**x), ret))
                )
            except AttributeError as err:
                raise RuntimeError(err) from err
        return self._returns

    def __repr__(self) -> str:
        name = type(self).__name__.replace("Type", "")
        params = ", ".join(
            ": ".join(
                (param.name, f"[{repr(param.typ)}]")
                if param.name
                else (f"[{repr(param.typ)}]",)
            )
            for param in self.parameters
        )
        rets = [
            ": ".join(
                (ret.name, f"[{repr(ret.typ)}]")
                if ret.name
                else (f"[{repr(ret.typ)}]",)
            )
            for ret in self.returns
        ]
        fun = f"{name}({params})"
        if not rets:
            return fun
        if len(rets) > 1:
            return f"{fun} => ({', '.join(rets)})"
        return f"{fun} => {rets[0]}"

    @classmethod
    def from_member(
        cls,
        parser: "TypeParser",
        member: FnMember,
        typevar_ctx: dict[str, str | None] | None = None,
    ) -> "DocumentedFunction":
        """
        We're building a bridge between raw emmylua_doc_cli output
        (string ``typ`` fields) and types that are documented.
        This takes a documented function (part of a class/module)
        and hydrates all string-valued types into objects that
        can be used to render documentation where it matters.
        """
        # Unparseable types are rendered verbatim, see `TypeParser`.
        parsed_params = [
            parser.parse_member(param.typ) if param.typ else (None, None)
            for param in member.params
        ]
        parsed_rets = [
            parser.parse_member(ret.typ) if ret.typ else (None, None)
            for ret in member.returns
        ]
        params = tuple(
            (param.name, typ) for param, (typ, _) in zip(member.params, parsed_params)
        )
        rets = [typ for typ, _ in parsed_rets]
        if not rets:
            rets = None
        elif len(rets) == 1:
            rets = rets[0]
            if isinstance(rets, NilType):
                # emmylua_doc_cli dumps nil returns
                rets = None
        else:
            rets = TupleType(tuple(ret or UnknownType() for ret in rets), parser=parser)
        result = cls(
            params=params,
            rets=rets,
            parser=parser,
            typedef=member,
            typevar_ctx=typevar_ctx,
            param_descs=tuple(desc for _, desc in parsed_params),
            ret_descs=tuple(desc for _, desc in parsed_rets),
        )
        if typevar_ctx:
            return result.substitute_typevars(typevar_ctx)
        return result


@dataclass(frozen=True)
class StructType(ResolvedType):
    """
    Unknown named custom type. Could be class / alias / enum, but it's only
    returned if we cannot find the definition in the emmylua_doc_cli output.
    """

    kind: TypeKind = field(init=False, repr=False, default=TypeKind.STRUCT)
    name: str
    typedef: Class | Alias | Enum | None = field(
        kw_only=True, default=None, compare=False, repr=False
    )

    _generics: tuple[tuple[str, str | None]] = field(
        init=False, repr=False, compare=False, default=None
    )
    _members: dict[str, DocumentedFunction | DocumentedField] = field(
        init=False, repr=False, compare=False, default=None
    )
    _funs: dict[str, DocumentedFunction] = field(
        init=False, repr=False, compare=False, default=None
    )
    _fields: dict[str, DocumentedField] = field(
        init=False, repr=False, compare=False, default=None
    )

    def substitute_typevars(self, typevars: dict[str, ResolvedType]) -> ResolvedType:
        if not self.typedef and self.name in typevars:
            # => this unknown "struct" is a generic type variable
            return deepcopy(typevars[self.name])
        return self

    @property
    def name_parts(self) -> tuple[str]:
        return tuple(self.name.split("."))

    @property
    def is_generic(self) -> bool:
        if not self.typedef:
            return None  # don't know without definition
        return bool(self.typedef.generics)

    @property
    def generics(self) -> tuple[tuple[str, str | None]]:
        if not self.typedef:
            return []
        if not self._generics:
            object.__setattr__(
                self,
                "_generics",
                tuple(
                    (generic.name, generic.base) for generic in self.typedef.generics
                ),
            )
        return self._generics

    @property
    def members(self) -> dict[str, DocumentedFunction | DocumentedField]:
        if not self.typedef:
            return {}
        if not self._members:
            # FIXME: Overloads from meta are dumped as separate functions with same name
            object.__setattr__(
                self,
                "_members",
                {
                    member.name: DocumentedFunction.from_member(self.parser, member)
                    if isinstance(member, FnMember)
                    else DocumentedField.from_member(self.parser, member)
                    if isinstance(member, FieldMember)
                    else member
                    for member in self.typedef.members
                },
            )
        return self._members

    @property
    def funs(self) -> dict[str, DocumentedFunction]:
        try:
            if not self.typedef:
                return {}
            if not self._funs:
                # FIXME: Overloads from meta are dumped as separate functions with same name
                object.__setattr__(
                    self,
                    "_funs",
                    {
                        name: member
                        for name, member in self.members.items()
                        if isinstance(member, DocumentedFunction)
                    },
                )
            return self._funs
        except AttributeError as err:
            # @property raising an AttributeError is treated like
            # undefined property, which falls back to __getattr__, if defined.
            # This makes debugging very hard since the initial error is suppressed.
            raise RuntimeError(err) from err

    @property
    def fields(self) -> dict[str, DocumentedField]:
        if not self.typedef:
            return {}
        if not self._fields:
            object.__setattr__(
                self,
                "_fields",
                {
                    name: member
                    for name, member in self.members.items()
                    if isinstance(member, DocumentedField)
                },
            )
        return self._fields

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        return {self}  # We only reference ourselves

    def _filter_typevars(
        self, typevars: dict[str, ResolvedType]
    ) -> tuple[list[ResolvedType], bool]:
        type_args = []
        if not self.is_generic:
            return type_args, False
        found_any = False
        for name, _ in self.generics:
            if name in typevars:
                type_args.append(typevars[name])
                found_any = True
            else:
                type_args.append(StructType(name, parser=self.parser))
        return type_args, found_any

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return type(self).__name__.replace("Type", "") + f'["{self.name}"]'


@dataclass(frozen=True)
class ClassType(StructType, DocumentedType):
    """
    Custom class with raw emmylua_doc_cli definition.
    """

    kind: TypeKind = field(init=False, repr=False, default=TypeKind.CLASS)
    typedef: Class = field(kw_only=True, repr=False, compare=False)
    _bases: list["StructType"] = field(
        init=False, repr=False, compare=False, default=None
    )

    @property
    def bases(self) -> list["StructType"]:
        if not self._bases:
            object.__setattr__(
                self, "_bases", [self.parser.parse(base) for base in self.typedef.bases]
            )
        return self._bases

    @property
    def members(self) -> dict[str, DocumentedFunction | DocumentedField]:
        if not self._members:
            attrs = {}
            # Ensure inheritance is resolved correctly by reversing priority
            for base in reversed(self.bases):
                if not hasattr(base, "members"):
                    continue
                for name, member in base.members.items():
                    attrs[name] = member
            for name, member in self.typedef.members.items():
                attrs[name] = member
            object.__setattr__(
                self,
                "_members",
                {
                    name: DocumentedFunction.from_member(self.parser, member)
                    if isinstance(member, FnMember)
                    else DocumentedField.from_member(self.parser, member)
                    if isinstance(member, FieldMember)
                    else member
                    for name, member in attrs.items()
                },
            )
        return self._members

    def substitute_typevars(
        self, typevars: dict[str, ResolvedType]
    ) -> Self | "GenericClassInstanceType":
        if not self.is_generic:
            return self
        type_args, found_any = self._filter_typevars(typevars)
        if not found_any:
            return self
        return GenericClassInstanceType(
            self.name,
            type_args=tuple(type_args),
            typedef=self.typedef,
            parser=self.parser,
        )

    def __repr__(self) -> str:
        return type(self).__name__.replace("Type", "") + f'["{self.name}"]'


@dataclass(frozen=True)
class AliasType(StructType, DocumentedType):
    """
    Custom alias with raw emmylua_doc_cli definition.
    """

    kind: TypeKind = field(init=False, repr=False, default=TypeKind.ALIAS)
    typedef: Alias = field(kw_only=True, compare=False, repr=False)

    def __getattr__(self, k: str):
        if k.startswith("__"):
            raise AttributeError(k)
        return getattr(self.typ, k)

    # Note: This (and `inner` below) must not be a regular property. Wrappers like
    # `OptionalType` and `DocumentedField` dynamically subclass the type they wrap
    # and set instance attributes of the same name, which only take precedence
    # over non-data descriptors.
    @cached_property
    def typ(self) -> ResolvedType:
        """
        The aliased type. Resolved on first access, which allows aliases
        to reference themselves.
        """
        try:
            return self._resolve_typ()
        except AttributeError as err:
            # See `StructType.funs`
            raise RuntimeError(err) from err

    def _resolve_typ(self) -> ResolvedType:
        if not self.typedef.typ:
            return UnknownType()
        # Tell the parser whose definition this is, it must not
        # be normalized to a reference to itself.
        self.parser.resolving.append(self.name)
        try:
            return self.parser.parse(strip_alias_expansion(self.typedef.typ))
        finally:
            self.parser.resolving.pop()

    @property
    def is_optional(self) -> bool:
        """
        An alias of an optional type is optional itself. EmmyLua randomly
        dumps optional references to such aliases with or without the
        (redundant) ``?``, we always drop it.
        """
        seen = set(self.parser.resolving)
        typ = self
        while type(typ) is AliasType:
            if typ.name in seen:
                # Self-referential alias, cannot tell.
                return False
            seen.add(typ.name)
            typ = typ.typ
        return typ.is_optional

    @_fallback_attribute
    def inner(self) -> ResolvedType:
        """
        Optional types are usually rendered as ``name? <inner type>``.
        Ensure this still shows the alias instead of expanding it.
        """
        if self.is_optional:
            return self
        raise AttributeError("inner")  # falls back to __getattr__

    @property
    def members(self) -> dict[str, DocumentedFunction | DocumentedField]:
        if not self._members:
            object.__setattr__(self, "_members", getattr(self.typ, "members", {}))
        return self._members

    def substitute_typevars(
        self, typevars: dict[str, ResolvedType]
    ) -> Self | "GenericClassInstanceType":
        if not self.is_generic:
            return self
        type_args, found_any = self._filter_typevars(typevars)
        if not found_any:
            return self
        return GenericAliasInstanceType(
            self.name,
            type_args=tuple(type_args),
            typedef=self.typedef,
            parser=self.parser,
        )

    def __repr__(self) -> str:
        return (
            type(self).__name__.replace("Type", "")
            + f'["{self.name}"]|== {repr(self.typ)} ==|)'
        )


@dataclass(frozen=True)
class EnumType(StructType, DocumentedType):
    """
    Custom enum with raw emmylua_doc_cli definition.
    """

    kind: TypeKind = field(init=False, repr=False, default=TypeKind.ENUM)
    typedef: Enum = field(kw_only=True, repr=False, compare=False)

    @cached_property
    def typ(self) -> "UnionType":
        try:
            return self._resolve_typ()
        except AttributeError as err:
            # See `StructType.funs`
            raise RuntimeError(err) from err

    def _resolve_typ(self) -> "UnionType":
        # Don't rely on the `typ` in typedef, it's abbreviated
        # and its members are dumped in random order.
        return UnionType(tuple(x.typ for x in self.fields.values()), parser=self.parser)


@dataclass(frozen=True)
class TableType(ResolvedType):
    """
    A table defined via ``{ foo: integer, [string]: boolean? }``.
    """

    kind: TypeKind = field(init=False, repr=False, default=TypeKind.TABLE)
    _fields: tuple[tuple[str | ResolvedType | None, ResolvedType], ...]
    omitted: bool = False

    @property
    def fields(self) -> dict[str | ResolvedType | int, ResolvedType]:
        ret = {}
        num = 1
        for k, v in self._fields:
            if k is None:
                ret[num] = v
                num += 1
            else:
                ret[k] = v
        return ret

    def substitute_typevars(self, typevars) -> Self:
        fields = tuple(
            (
                key.substitute_typevars(typevars)
                if isinstance(key, ResolvedType)
                else key,
                val.substitute_typevars(typevars)
                if isinstance(val, ResolvedType)
                else val,
            )
            for key, val in self._fields
        )
        return replace(self, _fields=fields)

    def __str__(self) -> str:
        if not self._fields:
            if self.omitted:
                return "{...}"
            return "{}"
        rendered = []
        for key, val in self._fields:
            if key is None:
                rendered.append(str(val))
            elif isinstance(key, ResolvedType):
                rendered.append(f"[{key}]: {val}")
            else:
                rendered.append(f"{key}: {val}")
        if self.omitted:
            rendered.append("...")
        return f"{{ {', '.join(rendered)} }}"

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        ret = set()
        for key, value in self.fields.items():
            if isinstance(key, ResolvedType):
                ret = ret.union(key.refs())
            ret = ret.union(value.refs())
        return ret


@dataclass(frozen=True)
class UnionType(ResolvedType):
    kind: TypeKind = field(init=False, repr=False, default=TypeKind.UNION)
    elements: tuple[ResolvedType, ...]
    omitted: bool = False

    def substitute_typevars(self, typevars) -> Self:
        elements = tuple(el.substitute_typevars(typevars) for el in self.elements)
        return replace(self, elements=elements)

    def __str__(self) -> str:
        rendered = list(map(str, self.elements))
        return f"({'|'.join(rendered)}{'...' if self.omitted else ''})"

    def __repr__(self) -> str:
        name = type(self).__name__.replace("Type", "")
        if self.omitted:
            name = "Omitted" + name
        elements = list(map(repr, self.elements))
        return name + f"({' | '.join(elements)})"

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        ret = set()
        for ele in self.elements:
            ret = ret.union(ele.refs())
        return ret


@dataclass(frozen=True)
class IntersectionType(ResolvedType):
    kind: TypeKind = field(init=False, repr=False, default=TypeKind.INTERSECTION)
    elements: tuple[ResolvedType, ...]
    omitted: bool = False

    @property
    def members(self) -> dict[str, DocumentedFunction | DocumentedField]:
        res = {}
        for el in self.elements:
            try:
                res |= el.members
            except AttributeError:
                pass
        return res

    @property
    def fields(self) -> dict[str, DocumentedField]:
        res = {}
        for el in self.elements:
            try:
                res |= el.fields
            except AttributeError:
                pass
        return res

    def substitute_typevars(self, typevars) -> Self:
        elements = tuple(el.substitute_typevars(typevars) for el in self.elements)
        return replace(self, elements=elements)

    def __str__(self) -> str:
        rendered = list(map(str, self.elements))
        return f"({' & '.join(rendered)}{', ...' if self.omitted else ''})"

    def __repr__(self) -> str:
        name = type(self).__name__.replace("Type", "")
        if self.omitted:
            name = "Omitted" + name
        elements = list(map(repr, self.elements))
        return name + f"({' & '.join(elements)})"

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        ret = set()
        for ele in self.elements:
            ret = ret.union(ele.refs())
        return ret


@dataclass(frozen=True)
class TupleType(ResolvedType):
    kind: TypeKind = field(init=False, repr=False, default=TypeKind.TUPLE)
    elements: tuple[ResolvedType, ...]
    omitted: bool = False

    def substitute_typevars(self, typevars) -> Self:
        elements = tuple(el.substitute_typevars(typevars) for el in self.elements)
        return replace(self, elements=elements)

    def __str__(self) -> str:
        rendered = list(map(str, self.elements))
        return f"({','.join(rendered)}{'...' if self.omitted else ''})"

    def __repr__(self) -> str:
        name = type(self).__name__.replace("Type", "")
        if self.omitted:
            name = "Omitted" + name
        elements = list(map(repr, self.elements))
        return name + f"[{', '.join(elements)}]"

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        ret = set()
        for ele in self.elements:
            ret = ret.union(ele.refs())
        return ret


@dataclass(frozen=True)
class GenericStructInstanceType(StructType):
    kind: TypeKind = field(
        init=False, repr=False, default=TypeKind.GENERIC_STRUCT_INSTANCE
    )
    type_args: tuple[ResolvedType, ...]

    omitted: bool = False  # table<...>

    def substitute_typevars(
        self, typevars: dict[str, ResolvedType]
    ) -> "Self | GenericClassInstanceType":
        # FIXME: We currently don't account for partially defined generics
        type_args = tuple(arg.substitute_typevars(typevars) for arg in self.type_args)
        if type_args == self.type_args:
            return self
        return replace(self, type_args=type_args)

    @property
    def is_generic(self):
        """
        Even though this is dubbed GenericInstance because we received
        at least one type_arg, we could still be generic in one or more
        variables.
        """
        # FIXME: This doesn't account for non-sequential definitions like table<K, string>
        if not self.typedef:
            return None  # don't know without definition
        return len(self.type_args) < len(self.typedef.generics)

    def _typevar_ctx(self):
        if not self.typedef:
            return {}
        return {
            generic.name: typearg
            for generic, typearg in zip(self.typedef.generics, self.type_args)
        }

    @property
    def members(self) -> dict[str, DocumentedFunction | DocumentedField]:
        if not self.typedef:
            return {}
        if not self._members:
            ctx = self._typevar_ctx()
            object.__setattr__(
                self,
                "_members",
                {
                    member.name: DocumentedFunction.from_member(
                        self.parser, member, ctx
                    )
                    if isinstance(member, FnMember)
                    else DocumentedField.from_member(self.parser, member, ctx)
                    if isinstance(member, FieldMember)
                    else member.substitute_typevars(ctx)
                    for member in self.typedef.members
                },
            )
        return self._members

    def __str__(self) -> str:
        rendered = list(map(str, self.type_args))
        if self.omitted:
            rendered.append("...")
        return f"{self.name}<{','.join(rendered)}>"

    def __repr__(self) -> str:
        name = type(self).__name__.replace("Type", "")
        rendered = list(map(str, self.type_args))
        if self.omitted:
            rendered.append("...")
        return f'{name}["{self.name}<{", ".join(rendered)}>"]'

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        ret = set()
        for arg in self.type_args:
            ret = ret.union(arg.refs())
        if self.typedef:
            ret.add(self.parser.parse(self.name))
        return ret


@dataclass(frozen=True)
class GenericClassInstanceType(GenericStructInstanceType, ClassType):
    kind: TypeKind = field(
        init=False, repr=False, default=TypeKind.GENERIC_CLASS_INSTANCE
    )

    @property
    def bases(self) -> list["StructType"]:
        if not self._bases:
            ctx = self._typevar_ctx()
            object.__setattr__(
                self,
                "_bases",
                [
                    self.parser.parse(base).substitute_typevars(ctx)
                    for base in self.typedef.bases
                ],
            )
        return self._bases

    @property
    def members(self) -> dict[str, DocumentedFunction | DocumentedField]:
        if not self._members:
            ctx = self._typevar_ctx()
            attrs = {}
            # Ensure inheritance is resolved correctly by reversing priority
            for base in reversed(self.bases):
                for name, member in base.members.items():
                    attrs[name] = member
            for name, member in self.typedef.members.items():
                attrs[name] = member
            object.__setattr__(
                self,
                "_members",
                {
                    name: DocumentedFunction.from_member(self.parser, member, ctx)
                    if isinstance(member, FnMember)
                    else DocumentedField.from_member(self.parser, member, ctx)
                    if isinstance(member, FieldMember)
                    # Inherited member from base. Already resolved.
                    else member
                    for name, member in attrs.items()
                },
            )
        return self._members

    def __repr__(self):
        return super().__repr__()


@dataclass(frozen=True)
class GenericAliasInstanceType(GenericStructInstanceType, AliasType):
    kind: TypeKind = field(
        init=False, repr=False, default=TypeKind.GENERIC_ALIAS_INSTANCE
    )

    def _resolve_typ(self) -> ResolvedType:
        # The definition still includes the unresolved generics,
        # need to substitute our typevars.
        return AliasType._resolve_typ(self).substitute_typevars(self._typevar_ctx())

    def __repr__(self) -> str:
        base = GenericStructInstanceType.__repr__(self)
        return f"{base}|== {self.typ!r} ==|"


@dataclass(frozen=True)
class GenericEnumInstanceType(GenericStructInstanceType, EnumType):
    kind: TypeKind = field(
        init=False, repr=False, default=TypeKind.GENERIC_ENUM_INSTANCE
    )

    def _resolve_typ(self) -> "UnionType":
        return EnumType._resolve_typ(self).substitute_typevars(self._typevar_ctx())


@dataclass(frozen=True)
class LiteralType(ResolvedType):
    kind: TypeKind = field(init=False, repr=False, default=TypeKind.LITERAL)
    parser: "TypeParser | None" = field(
        kw_only=True, repr=False, compare=False, default=None
    )
    value: str | int | bool

    def __str__(self) -> str:
        if isinstance(self.value, str):
            return f'"{self.value}"'
        if isinstance(self.value, bool):
            return str(self.value).lower()
        return str(self.value)

    def __repr__(self) -> str:
        return type(self).__name__ + f"({self})"


@dataclass(frozen=True)
class LiteralStr(LiteralType):
    value: str

    def __str__(self) -> str:
        return f'"{self.value}"'

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class LiteralInt(LiteralType):
    value: str

    def __str__(self) -> str:
        return str(self.value)

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class LiteralFloat(LiteralType):
    value: float

    def __str__(self) -> str:
        return str(self.value)

    def __repr__(self) -> str:
        return super().__repr__()


@dataclass(frozen=True)
class LiteralBool(LiteralType):
    value: str

    def __str__(self) -> str:
        return str(self.value).lower()

    def __repr__(self) -> str:
        return super().__repr__()


class OptionalType[T: ResolvedType](ResolvedType):
    kind: TypeKind = TypeKind.OPTIONAL
    inner: T

    def __init__(self, inner: T, **_):
        """
        Dynamically subclass ``inner``. Sounds like a dumb idea,
        but oh well, it's fun and makes docs rendering easier.
        This is not a long-running process.
        """
        object.__setattr__(self, "inner", inner)
        object.__setattr__(
            self, "__orig_attrs", tuple(x for x in dir(self) if not x.startswith("__"))
        )
        self.__class__ = wrapper_class(
            self.__class__, inner, "Optional" + inner.__class__.__name__
        )

    def __getattribute__(self, k):
        if k.startswith("__") or k in object.__getattribute__(self, "__orig_attrs"):
            return object.__getattribute__(self, k)
        return getattr(self.inner, k)

    def __str__(self) -> str:
        if isinstance(self.inner, FunctionType):
            return f"({self.inner})?"
        return f"{self.inner}?"

    def __repr__(self) -> str:
        return "Optional" + repr(self.inner)

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        # Need to define this since it's defined in ResolvedType
        # and thus not proxied, but inherited from inner one.
        return self.inner.refs()

    @property
    def is_optional(self) -> bool:
        return True

    def substitute_typevars(self, typevars) -> Self:
        inner = self.inner.substitute_typevars(typevars)
        return OptionalType(inner)


class ArrayType[T: ResolvedType](ResolvedType):
    kind: TypeKind = TypeKind.ARRAY
    element_type: T

    def __init__(self, element_type: T, **_):
        """
        Dynamically subclass ``element_type``. For a weak justification
        of this worrying pattern, see ``OptionalType``.
        """
        object.__setattr__(self, "element_type", element_type)
        object.__setattr__(
            self, "__orig_attrs", tuple(x for x in dir(self) if not x.startswith("__"))
        )
        self.__class__ = wrapper_class(
            self.__class__, element_type, element_type.__class__.__name__ + "List"
        )
        # Don't set self.__dict__ = element_type.__dict__,
        # it introduces cycles and sharing the __dict__ means
        # we cannot wrap ourselves (integer[][]) because
        # the new class would access the same fields.
        # Using getattr works just as well.
        # Still not sure if this is necessary in general,
        # at least for ArrayType. For OptionalType, it makes more sense.

    def __getattribute__(self, k):
        if k.startswith("__") or k in object.__getattribute__(self, "__orig_attrs"):
            return object.__getattribute__(self, k)
        return getattr(self.element_type, k)

    @property
    def is_optional(self) -> bool:
        # Needs to be defined, otherwise it's inherited from the element type
        return False

    def substitute_typevars(self, typevars) -> Self:
        element_type = self.element_type.substitute_typevars(typevars)
        return ArrayType(element_type)

    def __str__(self) -> str:
        if (
            isinstance(self.element_type, FunctionType)
            and self.element_type.rets is not None
        ):
            return f"({self.element_type})[]"
        return f"{self.element_type}[]"

    def __repr__(self):
        return wrapped_repr(self.element_type, name_suffix="List")

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        return self.element_type.refs()


class VariadicType[T](ResolvedType):
    """
    Simple variadic type, e.g.: `string ...`
    """

    kind: TypeKind = TypeKind.VARIADIC
    element_type: ResolvedType

    def __init__(self, element_type: T, **_):
        """
        Dynamically subclass ``element_type``. For a weak justification
        of this worrying pattern, see ``OptionalType``.
        """
        object.__setattr__(self, "element_type", element_type)
        object.__setattr__(
            self, "__orig_attrs", tuple(x for x in dir(self) if not x.startswith("__"))
        )
        self.__class__ = wrapper_class(
            self.__class__, element_type, "Variadic" + element_type.__class__.__name__
        )

    def __getattribute__(self, k):
        if k.startswith("__") or k in object.__getattribute__(self, "__orig_attrs"):
            return object.__getattribute__(self, k)
        return getattr(self.element_type, k)

    @property
    def is_optional(self) -> bool:
        # Needs to be defined, otherwise it's inherited from the element type
        return False

    def substitute_typevars(self, typevars) -> Self:
        # NOTE: Unsure whether it should replace itself with the element
        # in case it got replaced (at least if it was a StructType) or not.
        element_type = self.element_type.substitute_typevars(typevars)
        # if id(element_type) != id(self.element_type) and self.element_type.__class__ is StructType:
        #     return element_type
        return VariadicType(element_type)

    def __str__(self) -> str:
        if isinstance(self.element_type, FunctionType):
            return f"({self.element_type}) ..."
        return f"{self.element_type} ..."

    def __repr__(self) -> str:
        return wrapped_repr(self.element_type, name_prefix="Variadic")

    def refs(self) -> set[ResolvedType]:
        """
        Get all referenced struct types.
        """
        return self.element_type.refs()


@dataclass(frozen=True)
class CompositeType(ResolvedType):
    """
    Exotic type expressions we don't model in detail: ``keyof T``, ``T[K]``,
    conditional (``T extends U and X or Y``) and mapped
    (``{ [K in keyof T]?: T[K]; }``) types.

    ``template`` is a ``str.format`` template for the types in ``parts``.
    """

    kind: TypeKind = field(init=False, repr=False, default=TypeKind.COMPOSITE)
    template: str
    parts: tuple[ResolvedType, ...]

    def substitute_typevars(self, typevars) -> Self:
        parts = tuple(part.substitute_typevars(typevars) for part in self.parts)
        return replace(self, parts=parts)

    def __str__(self) -> str:
        return self.template.format(*self.parts)

    def __repr__(self) -> str:
        return f"Composite[{self}]"

    def refs(self) -> set[ResolvedType]:
        ret = set()
        for part in self.parts:
            ret = ret.union(part.refs())
        return ret


_TYPE_NAME = re.compile(r'"(?:\\.|[^"\\])*"|[A-Za-z_][\w.]*')


@dataclass(frozen=True)
class OpaqueType(ResolvedType):
    """
    A type string the grammar could not make sense of. It is rendered verbatim,
    the only thing we attempt is to find references to documented types in it.
    """

    kind: TypeKind = field(init=False, repr=False, default=TypeKind.OPAQUE)
    text: str

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return f"Opaque[{self.text}]"

    def refs(self) -> set[ResolvedType]:
        ret = set()
        for word in _TYPE_NAME.findall(self.text):
            word = word.rstrip(".")
            if word in self.parser.known_types:
                ret = ret.union(self.parser.parse(word).refs())
        return ret


class ArrayOmissionMarker:
    pass


class ListOmissionMarker:
    pass


# Order EmmyLua 0.25 dumps unions of basic types in, regardless of their
# declaration. Older releases don't, we always use this order.
BASIC_TYPE_ORDER = (
    "unknown",
    "any",
    "nil",
    "table",
    "userdata",
    "function",
    "thread",
    "boolean",
    "string",
    "integer",
    "number",
    "io",
    "self",
    "global",
    "never",
)

_CLASS_EXPANSION = re.compile(r"([\w.]+) \{\n.*\}", re.DOTALL)
_GENERIC_HEAD = re.compile(r"[\w.]+<")


def strip_alias_expansion(text: str) -> str:
    """
    Alias definitions are dumped with more details than other types:

    * Aliases of a class include its members: ``my.Class {\\n    name = string,\\n}``
    * Instances of generic aliases include their result: ``my.Alias<string> = string[]``

    Both forms only occur at the root of the definition. Reduce them to the plain reference.
    """
    if match := _CLASS_EXPANSION.fullmatch(text):
        return match[1]
    if match := _GENERIC_HEAD.match(text):
        depth = 0
        in_str = False
        pos = match.end() - 1
        while pos < len(text):
            char = text[pos]
            if in_str:
                if char == "\\":
                    pos += 1
                elif char == '"':
                    in_str = False
            elif char == '"':
                in_str = True
            elif char == "<":
                depth += 1
            elif char == ">" and text[pos - 1] != "-":
                depth -= 1
                if depth == 0:
                    break
            pos += 1
        if text[pos + 1 : pos + 4] == " = ":
            return text[: pos + 1]
    return text


def is_basic(typ) -> bool:
    if is_wrapped(typ):
        return False
    if isinstance(typ, PrimitiveType):
        return typ.name in BASIC_TYPE_ORDER
    return type(typ) is StructType and typ.name == "table"


def is_simple(typ) -> bool:
    """Literals and basic types, i.e. nothing that is worth looking up."""
    return is_basic(typ) or (isinstance(typ, LiteralType) and not is_wrapped(typ))


class TreeHydrator(Transformer):
    """
    Transform Lark parse tree into ResolvedType objects.

    If ``normalize`` is set, types EmmyLua dumps differently between
    otherwise identical runs are brought into a stable form:

    * EmmyLua resolves ``MyAlias?`` to ``(member|other_member)?`` if ``MyAlias`` is a
      union and happens to be known already when the reference is analyzed.
      Since files are analyzed in random order, this differs between runs.
      We turn such unions back into a reference to the alias.
      If we cannot tell (reliably) which alias was meant, we always dump the
      (complete) union instead. This is the case if several aliases are defined
      as the same union or if a union only consists of basic types
      (``string|integer``), which is likely to show up without involving the alias.
    * For the same reason, references to aliases of optional types are randomly
      dumped as ``MyAlias`` and ``MyAlias?``. We always drop the redundant ``?``.

    This is about being reproducible. What is nice to read is decided
    by ``inline_alias`` (once we reliably know what we are looking at).
    """

    # Set by `TypeParser`, which owns the instance
    parser: "TypeParser"

    def __init__(self, index, normalize: bool = True):
        self.classes: dict[str, Class] = index.classes
        self.aliases: dict[str, Alias] = index.aliases
        self.enums: dict[str, LuaEnum] = index.enums
        self.index: dict[str, LuaType] = index.types
        self.normalize = normalize
        # Names of aliases whose definition is currently being parsed
        self.resolving: list[str] = []
        self._alias_defs: dict[str, ResolvedType] | None = None
        # Aliases of unions (as dumped, without normalization)
        self._union_aliases: dict[str, UnionType] = {}
        # Aliases of unions we cannot identify, optional references are always resolved
        self._ambiguous_aliases: set[str] = set()
        # Aliases of unions of literals and basic types
        self._simple_aliases: set[str] = set()
        # Aliases of optional types
        self._optional_aliases: set[str] = set()

    # ------------------------------------------------------------------
    # Normalization
    # ------------------------------------------------------------------

    def _load_alias_defs(self) -> None:
        """
        Parse all alias definitions as is (without normalization) to find out
        which aliases are unions/optional. References to other aliases are
        resolved lazily, so this is one cheap parse per alias.
        """
        self._alias_defs = defs = {}
        normalize, self.normalize = self.normalize, False
        try:
            for name in sorted(self.aliases):
                alias = self.aliases[name]
                if alias.generics or not alias.typ:
                    continue
                defs[name] = self.parser.parse(strip_alias_expansion(alias.typ))
        finally:
            self.normalize = normalize
        for name, dfn in defs.items():
            optional, core = self._unalias(dfn)
            if optional:
                self._optional_aliases.add(name)
            elif isinstance(core, UnionType) and not core.omitted:
                self._union_aliases[name] = core
                if all(map(is_simple, core.elements)):
                    self._simple_aliases.add(name)
                if all(map(is_basic, core.elements)):
                    self._ambiguous_aliases.add(name)
        names = list(self._union_aliases)
        for i, name in enumerate(names):
            for other in names[i + 1 :]:
                one, two = self._union_aliases[name], self._union_aliases[other]
                if self._matches(one, two) and self._matches(two, one):
                    self._ambiguous_aliases.update((name, other))

    def _unalias(self, typ: ResolvedType) -> tuple[bool, ResolvedType]:
        """
        Strip optional markers and follow references to (non-generic) aliases.
        Returns whether the type is optional and what remains of it.
        """
        optional = False
        seen = set()
        while True:
            if wrapper_of(typ) is OptionalType:
                optional = True
                typ = typ.inner
            elif type(typ) is AliasType and typ.name in self._alias_defs:
                if typ.name in seen:
                    break
                seen.add(typ.name)
                typ = self._alias_defs[typ.name]
            else:
                break
        return optional, typ

    def _matches_all(self, cands, defs, *, ordered: bool, partial: bool) -> bool:
        cands, defs = list(cands), list(defs)
        if len(cands) > len(defs) or (not partial and len(cands) != len(defs)):
            return False
        if ordered:
            return all(self._matches(cand, dfn) for cand, dfn in zip(cands, defs))
        for cand in cands:
            for i, dfn in enumerate(defs):
                if self._matches(cand, dfn):
                    del defs[i]
                    break
            else:
                return False
        return True

    def _matches(self, cand: ResolvedType, dfn: ResolvedType) -> bool:
        """
        Check whether ``cand`` could be a dump of the same type as ``dfn``,
        which might be abbreviated and might have had some aliases resolved.
        """
        if (
            type(cand) is type(dfn)
            and type(cand) in (AliasType, ClassType, EnumType, StructType)
            and cand.name == dfn.name
        ):
            return True
        cand_optional, cand = self._unalias(cand)
        dfn_optional, dfn = self._unalias(dfn)
        if cand_optional != dfn_optional:
            return False
        if type(cand) is PrimitiveType and cand.name == "...":
            return True  # exceeded nesting limit
        if is_wrapped(cand) or is_wrapped(dfn):
            # Arrays/variadics, optionals have been stripped above
            return wrapper_of(cand) is wrapper_of(dfn) and self._matches(
                cand.element_type, dfn.element_type
            )
        if isinstance(cand, UnionType):
            return (
                isinstance(dfn, UnionType)
                and (cand.omitted or not dfn.omitted)
                and self._matches_all(
                    cand.elements, dfn.elements, ordered=False, partial=cand.omitted
                )
            )
        if isinstance(cand, (IntersectionType, TupleType)):
            return (
                type(cand) is type(dfn)
                and (cand.omitted or not dfn.omitted)
                and self._matches_all(
                    cand.elements, dfn.elements, ordered=True, partial=cand.omitted
                )
            )
        if isinstance(cand, FunctionType):
            if not isinstance(dfn, FunctionType):
                return False
            if type(cand.rets) is PrimitiveType and cand.rets.name == "...":
                return True  # fun(...) -> ...
            if (cand.rets is None) != (dfn.rets is None):
                return False
            if [name for name, _ in cand.params] != [name for name, _ in dfn.params]:
                return False
            return self._matches_all(
                (typ or AnyType() for _, typ in cand.params),
                (typ or AnyType() for _, typ in dfn.params),
                ordered=True,
                partial=False,
            ) and (cand.rets is None or self._matches(cand.rets, dfn.rets))
        if isinstance(cand, TableType):
            if not isinstance(dfn, TableType):
                return False
            dfn_fields = {str(key): val for key, val in dfn.fields.items()}
            cand_fields = {str(key): val for key, val in cand.fields.items()}
            if not cand.omitted and len(cand_fields) != len(dfn_fields):
                return False
            return all(
                key in dfn_fields and self._matches(val, dfn_fields[key])
                for key, val in cand_fields.items()
            )
        if isinstance(cand, GenericStructInstanceType):
            return (
                isinstance(dfn, GenericStructInstanceType)
                and cand.name == dfn.name
                and self._matches_all(
                    cand.type_args, dfn.type_args, ordered=True, partial=cand.omitted
                )
            )
        if isinstance(cand, CompositeType):
            return (
                isinstance(dfn, CompositeType)
                and cand.template == dfn.template
                and self._matches_all(
                    cand.parts, dfn.parts, ordered=True, partial=False
                )
            )
        if isinstance(cand, StructType):
            return isinstance(dfn, StructType) and cand.name == dfn.name
        return type(cand) is type(dfn) and cand == dfn

    def _resolve(self, alias: ResolvedType, names: set[str]) -> ResolvedType:
        """Resolve (chains of) aliases in ``names``."""
        while (
            type(alias) is AliasType
            and alias.name in names
            # Can't resolve an alias while parsing its definition
            and alias.name not in self.resolving
        ):
            alias = alias.typ
        return alias

    def _optional(self, inner: ResolvedType) -> ResolvedType:
        if wrapper_of(inner) is OptionalType:
            return inner
        if not self.normalize:
            return OptionalType(inner, parser=self.parser)
        if self._alias_defs is None:
            self._load_alias_defs()
        if type(inner) is AliasType:
            if inner.name in self._optional_aliases:
                # (MyAlias)? -> MyAlias
                return inner
            # (MyAlias)? -> (foo|bar)?
            inner = self._resolve(inner, self._ambiguous_aliases)
        elif not is_wrapped(inner) and isinstance(inner, UnionType):
            aliases = [
                AliasType(name, typedef=self.aliases[name], parser=self.parser)
                for name, union in self._union_aliases.items()
                if self._matches(inner, union)
            ]
            if all(alias.name in self._ambiguous_aliases for alias in aliases):
                # (foo|bar...)? -> (foo|bar|baz)?
                # The definition is complete and its members are in a reliable order.
                # Several aliases only match if the union is ambiguous or abbreviated.
                unions = {
                    str(union): union
                    for union in (
                        self._resolve(alias, self._ambiguous_aliases)
                        for alias in aliases
                    )
                }
                if len(unions) == 1:
                    (inner,) = unions.values()
            # An alias must not become a reference to itself
            elif len(aliases) == 1 and aliases[0].name not in self.resolving[-1:]:
                # (foo|bar)? -> (MyAlias)?
                (inner,) = aliases
        return OptionalType(inner, parser=self.parser)

    def inline_alias(self, typ: ResolvedType) -> tuple[ResolvedType, str | None]:
        """
        If ``typ`` is nothing but an (optional) reference to an alias of a union
        of literals and basic types, resolve it. Returns the description
        of the alias as well.

        The possible values are more useful than the name of such an alias,
        unless it is part of a larger type, which would get hard to read.
        """
        if not self.normalize:
            return typ, None
        if self._alias_defs is None:
            self._load_alias_defs()
        optional = wrapper_of(typ) is OptionalType
        resolved = typ.inner if optional else typ
        desc = None
        if not (type(resolved) is AliasType and resolved.name in self._simple_aliases):
            return typ, None
        # Aliases of such aliases count as well
        while type(resolved) is AliasType and resolved.name in self._simple_aliases:
            desc = desc or resolved.desc or None
            resolved = resolved.typ
        if optional:
            return OptionalType(resolved, parser=self.parser), desc
        return resolved, desc

    # ------------------------------------------------------------------
    # Tree callbacks
    # ------------------------------------------------------------------

    def union_type(
        self, items: list[ResolvedType], *, omitted: bool = False
    ) -> UnionType | OptionalType:
        if len(items) == 1:
            return items[0]
        # Flatten unions of unions. Emmylua does that automatically though.
        all_members = []
        optional = False
        for sub in items:
            if wrapper_of(sub) is OptionalType:
                optional = True
                all_members.append(sub.inner)
            elif isinstance(sub, UnionType) and not is_wrapped(sub):
                all_members.extend(sub.elements)
                omitted = omitted or sub.omitted
            else:
                all_members.append(sub)
        if not omitted and all(map(is_basic, all_members)):
            all_members.sort(key=lambda typ: BASIC_TYPE_ORDER.index(typ.name))
        union = UnionType(tuple(all_members), omitted=omitted, parser=self.parser)
        if optional:
            return self._optional(union)
        return union

    def union_type_omitted(self, items: list[ResolvedType]) -> UnionType | OptionalType:
        return self.union_type(items, omitted=True)

    def intersection_type(
        self, items: list[ResolvedType], *, omitted: bool = False
    ) -> IntersectionType:
        if len(items) == 1:
            return items[0]
        # Flatten intersections of intersections. Emmylua does that automatically though.
        all_members = []
        for sub in items:
            if isinstance(sub, IntersectionType) and not is_wrapped(sub):
                all_members.extend(sub.elements)
                omitted = omitted or sub.omitted
            else:
                all_members.append(sub)
        return IntersectionType(tuple(all_members), omitted=omitted, parser=self.parser)

    def intersection_type_omitted(self, items: list[ResolvedType]) -> IntersectionType:
        return self.intersection_type(items, omitted=True)

    @v_args(inline=True)
    def optional_type(self, inner: ResolvedType) -> OptionalType:
        return self._optional(inner)

    @v_args(inline=True)
    def array_type(self, element: ResolvedType) -> ArrayType:
        return ArrayType(element, parser=self.parser)

    @v_args(inline=True)
    def index_type(self, base: ResolvedType, key: ResolvedType) -> CompositeType:
        return CompositeType("{}[{}]", (base, key), parser=self.parser)

    @v_args(inline=True)
    def keyof_type(self, _, operand: ResolvedType) -> CompositeType:
        return CompositeType("keyof {}", (operand,), parser=self.parser)

    @v_args(inline=True)
    def conditional_type(
        self,
        checked: ResolvedType,
        _extends: Token,
        constraint: ResolvedType,
        _and: Token | None = None,
        when_true: ResolvedType | None = None,
        _or: Token | None = None,
        when_false: ResolvedType | None = None,
    ) -> CompositeType:
        if when_true is None:
            return CompositeType(
                "{} extends {}", (checked, constraint), parser=self.parser
            )
        return CompositeType(
            "{} extends {} and {} or {}",
            (checked, constraint, when_true, when_false),
            parser=self.parser,
        )

    @v_args(inline=True)
    def mapped_type(
        self,
        readonly: Token | None,
        key: Token,
        _in: Token,
        constraint: ResolvedType,
        optional: Token | None,
        value: ResolvedType,
    ) -> CompositeType:
        template = "".join(
            (
                "{{ ",
                "readonly " if readonly else "",
                f"[{key.value} in {{}}]",
                "?" if optional else "",
                ": {}; }}",
            )
        )
        return CompositeType(template, (constraint, value), parser=self.parser)

    def type_list(
        self, items: list[ResolvedType | ListOmissionMarker]
    ) -> list[ResolvedType | ListOmissionMarker]:
        return list(items)

    def list_omission(self, _) -> ListOmissionMarker:
        return ListOmissionMarker()

    def table_type(
        self,
        items: list[
            tuple[str | ResolvedType | None, ResolvedType | ArrayOmissionMarker]
        ],
    ) -> TableType:
        items = [item for item in items if item is not None]
        if any(isinstance(field[1], ArrayOmissionMarker) for field in items):
            return TableType(
                tuple(
                    field
                    for field in items
                    if not isinstance(field[1], ArrayOmissionMarker)
                ),
                parser=self.parser,
                omitted=True,
            )
        return TableType(tuple(items), parser=self.parser)

    @v_args(inline=True)
    def array_named_field(
        self, name_token: Token, field_type: ResolvedType
    ) -> tuple[str, ResolvedType]:
        return (name_token.value, field_type)

    @v_args(inline=True)
    def array_typed_field(
        self, key_type: ResolvedType, value_type: ResolvedType
    ) -> tuple[ResolvedType, ResolvedType]:
        return (key_type, value_type)

    @v_args(inline=True)
    def array_unnamed_field(
        self, value_type: ResolvedType
    ) -> tuple[None, ResolvedType]:
        return (None, value_type)

    def array_omission(self, _) -> tuple[None, ArrayOmissionMarker]:
        return (None, ArrayOmissionMarker())

    @v_args(inline=True)
    def function_void_type(
        self,
        modifier: str | None,
        generics: tuple[str, ...] | None,
        params: list[tuple[str | None, ResolvedType]] | None,
    ) -> FunctionType:
        return FunctionType(
            tuple(params or []),
            None,
            async_state=modifier,
            type_params=generics or (),
            parser=self.parser,
        )

    @v_args(inline=True)
    def fun_modifier(self, token: Token) -> str:
        return token.value

    def fun_generics(self, names: list[Token]) -> tuple[str, ...]:
        return tuple(name.value for name in names)

    @v_args(inline=True)
    def function_ret_type(
        self, function_void: FunctionType, returns: ResolvedType
    ) -> FunctionType:
        return replace(function_void, rets=returns)

    @v_args(inline=True)
    def function_ret_omitted(self, function_void: FunctionType, _) -> FunctionType:
        return replace(function_void, rets=PrimitiveType("..."))

    def param_list(
        self, params: list[tuple[str | None, ResolvedType]]
    ) -> list[tuple[str | None, ResolvedType]]:
        return list(params)

    @v_args(inline=True)
    def named_param(
        self, name_token: Token, param_type: ResolvedType | Token
    ) -> tuple[str, ResolvedType]:
        if isinstance(param_type, Token):
            assert param_type.value == "..."
            return (
                name_token.value,
                VariadicType(AnyType(), parser=self.parser),
            )
        return (name_token.value, param_type)

    @v_args(inline=True)
    def vararg_param(
        self, _dots: Token, name_token: Token, param_type: ResolvedType | None = None
    ) -> tuple[str, ResolvedType]:
        # fun(...args: string)
        return (
            name_token.value,
            VariadicType(param_type or AnyType(), parser=self.parser),
        )

    @v_args(inline=True)
    def unnamed_param(
        self, param_type: ResolvedType | Token
    ) -> tuple[str | None, ResolvedType]:
        if isinstance(param_type, Token):
            assert param_type.value == "..."
            return (None, VariadicType(AnyType(), parser=self.parser))
        if type(param_type) is StructType and "." not in param_type.name:
            # EmmyLua never dumps parameters without names, but it does dump
            # them without types (if it could not infer any): fun(foo)
            return (param_type.name, AnyType())
        return (None, param_type)

    @staticmethod
    def _split_omission(
        items: list[ResolvedType | ListOmissionMarker],
    ) -> tuple[tuple[ResolvedType, ...], bool]:
        types = tuple(it for it in items if not isinstance(it, ListOmissionMarker))
        return types, len(types) != len(items)

    @v_args(inline=True)
    def tuple_type(
        self, items: list[ResolvedType | ListOmissionMarker], omitted: bool = False
    ) -> TupleType:
        elements, list_omitted = self._split_omission(items)
        return TupleType(elements, omitted=omitted or list_omitted, parser=self.parser)

    @v_args(inline=True)
    def tuple_type_omitted(
        self, items: list[ResolvedType | ListOmissionMarker]
    ) -> TupleType:
        return self.tuple_type(items, omitted=True)

    @v_args(inline=True)
    def string_literal(self, token: Token) -> LiteralType:
        value = token.value[1:-1]
        return LiteralStr(value)

    @v_args(inline=True)
    def integer_literal(self, token: Token) -> LiteralType:
        value = int(token.value)
        return LiteralInt(value)

    @v_args(inline=True)
    def float_literal(self, token: Token) -> LiteralType:
        return LiteralFloat(float(token.value))

    @v_args(inline=True)
    def literal_true(self) -> LiteralType:
        return LiteralBool(True)

    @v_args(inline=True)
    def literal_false(self) -> LiteralType:
        return LiteralBool(False)

    @v_args(inline=True)
    def variadic_type(self, element: ResolvedType, _=None) -> VariadicType:
        return VariadicType(element, parser=self.parser)

    @v_args(inline=True)
    def complex_variadic_type(self, _=None) -> VariadicType:
        return VariadicType(UnknownType(), parser=self.parser)

    def struct_type(
        self, namespace_parts: list[Token]
    ) -> ClassType | AliasType | EnumType | StructType:
        full_name = ".".join(p.value for p in namespace_parts)
        if full_name in self.classes:
            return ClassType(
                full_name, typedef=self.classes[full_name], parser=self.parser
            )
        if full_name in self.aliases:
            return AliasType(
                full_name, typedef=self.aliases[full_name], parser=self.parser
            )
        if full_name in self.enums:
            return EnumType(
                full_name, typedef=self.enums[full_name], parser=self.parser
            )
        # Unknown class
        return StructType(full_name, parser=self.parser)

    @v_args(inline=True)
    def generic_struct_type(
        self, base: StructType, type_args: list[ResolvedType | ListOmissionMarker]
    ) -> (
        GenericClassInstanceType
        | GenericAliasInstanceType
        | GenericEnumInstanceType
        | GenericStructInstanceType
        | ClassType
        | AliasType
        | EnumType
        | StructType
    ):
        type_args, omitted = self._split_omission(type_args)
        # Since we're just parsing strings here, we need to investigate a bit
        # if we can decide whether we got a Container<string,boolean>,
        # Container<string, T> or Container<T, K>. For the latter,
        # just return the base since we're not adding any information.
        if base.__class__ is StructType:
            # Can't decide, we don't have a class definition
            return GenericStructInstanceType(
                base.name,
                type_args,
                omitted=omitted,
                typedef=base.typedef,
                parser=self.parser,
            )

        base_generics = base.generics

        for i, arg in enumerate(type_args):
            if i >= len(base_generics):
                break
            if (
                isinstance(arg, CompositeType)
                and arg.template == "{} extends {}"
                and arg.parts[0].__class__ is StructType
            ):
                # The class definition itself: Container<T extends Base>
                arg = arg.parts[0]
            if arg.__class__ != StructType:
                # Typevars are almost always rendered as unknown classes.
                break
            if arg.name != base_generics[i][0]:
                break
        else:
            # base is Container<K, T>, we rendered Container<K, T>
            return base

        type_args = type_args[: len(base_generics)]
        # We got at least one typevar
        if isinstance(base, ClassType):
            return GenericClassInstanceType(
                base.name, type_args, typedef=base.typedef, parser=self.parser
            )
        if isinstance(base, AliasType):
            return GenericAliasInstanceType(
                base.name, type_args, typedef=base.typedef, parser=self.parser
            )
        if isinstance(base, EnumType):
            return GenericEnumInstanceType(
                base.name, type_args, typedef=base.typedef, parser=self.parser
            )
        # fallback, shouldn't happen
        return GenericStructInstanceType(
            base.name, type_args, typedef=base.typedef, parser=self.parser
        )

    @v_args(inline=True)
    def primitive_nil(self, _=None) -> PrimitiveType:
        return NilType()

    @v_args(inline=True)
    def primitive_any(self, _=None) -> PrimitiveType:
        return AnyType()

    @v_args(inline=True)
    def primitive_unknown(self, _=None) -> PrimitiveType:
        return UnknownType()

    @v_args(inline=True)
    def primitive_self(self, _=None) -> PrimitiveType:
        return PrimitiveType("self")

    @v_args(inline=True)
    def primitive_boolean(self, _=None) -> PrimitiveType:
        return BooleanType()

    @v_args(inline=True)
    def primitive_string(self, _=None) -> PrimitiveType:
        return StringType()

    @v_args(inline=True)
    def primitive_number(self, _=None) -> PrimitiveType:
        return NumberType()

    @v_args(inline=True)
    def primitive_integer(self, _=None) -> PrimitiveType:
        return IntegerType()

    @v_args(inline=True)
    def primitive_function(self, _=None) -> PrimitiveType:
        return PrimitiveType("function")

    @v_args(inline=True)
    def primitive_thread(self, _=None) -> PrimitiveType:
        return PrimitiveType("thread")

    @v_args(inline=True)
    def primitive_userdata(self, _=None) -> PrimitiveType:
        return PrimitiveType("userdata")

    @v_args(inline=True)
    def primitive_lightuserdata(self, _=None) -> PrimitiveType:
        return PrimitiveType("lightuserdata")

    @v_args(inline=True)
    def primitive_io(self, _=None) -> PrimitiveType:
        return PrimitiveType("io")

    @v_args(inline=True)
    def primitive_global(self, _=None) -> PrimitiveType:
        return PrimitiveType("global")

    @v_args(inline=True)
    def primitive_never(self, _=None) -> PrimitiveType:
        return PrimitiveType("never")


class TypeParser:
    """
    Parses type strings dumped by ``emmylua_doc_cli`` into ``ResolvedType`` objects.

    EmmyLua's type strings are meant for humans and change between releases.
    Instead of failing (or silently dropping the type), strings the grammar does
    not understand are returned as ``OpaqueType``, which renders them verbatim,
    and reported once via ``logging``. They are collected in ``failures``.
    """

    def __init__(self, index: Index, *, normalize: bool = True, debug: bool = False):
        self.hydrator = TreeHydrator(index, normalize=normalize)
        self.hydrator.parser = self
        self.lark = Lark(
            TYPE_GRAMMAR, parser="lalr", debug=debug, transformer=self.hydrator
        )
        self.known_types = index.types
        self.failures: dict[str, str] = {}

    @property
    def resolving(self) -> list[str]:
        return self.hydrator.resolving

    def parse_member(self, text: str) -> tuple[ResolvedType, str | None]:
        """
        Parse the type of a field, parameter or return value. In contrast to
        ``parse``, an (optional) reference to an alias of a union of literals and
        basic types is resolved (``my.Level?`` -> ``("debug"|"info")?``). This is
        not done for references that are part of a larger type (``my.Level[]``).

        Returns the type and, if an alias was resolved, its description, which
        can serve as the description of the field/parameter if it has none.
        """
        return self.hydrator.inline_alias(self.parse(text))

    def parse(self, text: str) -> ResolvedType:
        try:
            return self.lark.parse(text)
        except UnexpectedInput as err:
            if text not in self.failures:
                reason = str(err).strip().splitlines()[0]
                self.failures[text] = reason
                log.warning(
                    "Cannot parse type, rendering it verbatim: %s (%s)",
                    text,
                    reason.rstrip("."),
                )
            return OpaqueType(text, parser=self)
