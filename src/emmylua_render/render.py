"""
Jinja rendering helpers.

Currently exposes hacked-together renderers for Vimdoc and Markdown
separately, but in the future, I'd like to just render Pandoc AST
and use the writers to achieve easier and consistent formatting, specifically
targeting newlines and text length.
"""

import re
import unicodedata
from abc import ABC, abstractmethod
from fnmatch import fnmatchcase
from functools import wraps
from typing import Any, Literal

from jinja2 import nodes
from jinja2.ext import Extension
from jinja2.nodes import Keyword, Node
from jinja2.parser import Parser

from emmylua_render.raw_models import Index
from emmylua_render.type_parser import (
    AliasType,
    ClassType,
    DocumentedField,
    DocumentedFunction,
    DocumentedType,
    EnumType,
    ResolvedType,
    TypeKind,
)

TYPEREF = {}


def resolve_anchor(
    anchor: str | Literal[True] | None, prefix: str, literal: bool = False
) -> str | None:
    if not anchor:
        return ""
    if not prefix or literal:
        return anchor
    return f"{prefix}-{anchor}"


class Doc:
    """
    Exposes type parser for emmylua_doc_cli output to Jinja context.
    """

    docs: Index

    def __init__(self, docs: Index, parser):
        self.docs = docs
        self.parser = parser

    def get(self, typ):
        return self.parser.parse(typ)

    def filter(self, glob="*", *, kind=None):
        """
        Iterate over all modules/types whose name matches ``glob``, sorted by name.
        """
        glob = glob or "*"
        match_typ = None
        if kind == "mod":
            cands = [
                self.docs.modules[name].typ
                for name in sorted(self.docs.modules)
                # Modules that don't return a class (but a plain table) have no type
                if fnmatchcase(name, glob) and self.docs.modules[name].typ
            ]
        else:
            if kind == "class":
                names = self.docs.classes
            elif kind == "alias":
                names = self.docs.aliases
            elif kind == "enum":
                names = self.docs.enums
            else:
                names = self.docs.types
                if kind:
                    # TODO: Pretty sure there are no other kinds to match here,
                    #       we'd need to e.g. match on the parsed `typ` of aliases.
                    match_typ = getattr(TypeKind, kind.upper())
            cands = [name for name in sorted(names) if fnmatchcase(name, glob)]
        for cand in cands:
            obj = self.parser.parse(cand)
            if match_typ and obj.kind != match_typ:
                continue
            yield obj

    def is_mod(self, typ: ResolvedType) -> bool:
        if not isinstance(typ, ClassType):
            return False
        return any(mod.typ == typ.name for mod in self.docs.modules.values())


class DocExtension(Extension):
    tags = {"anchor", "para", "section"}
    prefix_initialized: bool = False

    def __init__(self, environment):
        super().__init__(environment)
        toc = {
            "index": {},
            "glossary": {},
            "referenced_types": set(),
            "rendered_types": set(),
        }
        toc["cur"] = toc["index"]
        self.environment.extend(
            section_stack=[],
            anchor_prefix="",
            toc=toc,
        )
        self.environment.globals["__toc__"] = toc
        self.environment.globals["typeref"] = TYPEREF
        self.environment.filters["should_expand"] = self.should_expand
        self.environment.filters["humanize"] = self.humanize
        if self.environment.finalize is None:
            self.environment.finalize = self._finalizer
        else:
            finalizer = self.environment.finalize

            @wraps(finalizer)
            def wrapper(self, data):
                return finalizer(self._finalizer(data))

            self.environment.finalize = wrapper

    def should_expand(self, typ) -> bool:
        """
        Check whether a struct's fields should be expanded.
        """
        expand = self.environment.emmylua_render.get("expand")
        no_expand = self.environment.emmylua_render.get("no_expand")
        if not expand and not no_expand:
            return True
        t = str(typ)
        if expand:
            if not any(fnmatchcase(t, exp) for exp in expand):
                return False
        if no_expand:
            if any(fnmatchcase(t, exp) for exp in no_expand):
                return False
        return True

    def humanize(self, typ: ResolvedType) -> str:
        """
        Render type to a string. Inserts links to embedded struct docs
        and keeps track of linked types, which can later be rendered
        into a reference section.
        """
        toc = self.environment.toc
        link = self.environment.filters["link"]
        refs = typ.refs()
        toc["referenced_types"] = toc["referenced_types"].union(refs)
        text = str(typ)
        # Don't render links to undocumented structs
        names = {str(ref) for ref in refs if isinstance(ref, DocumentedType)}
        if not names:
            return wrap(text, "`")
        # Replace struct names with links. Literal text needs to be terminated
        # before and resumed after each link. Names need to be matched as a whole
        # (`my.Class` is part of `my.Class.Opts`) and never inside string literals.
        pattern = re.compile(
            r'"(?:\\.|[^"\\])*"|(?<![\w.])(?:{})(?![\w]|\.\w)'.format(
                "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
            )
        )
        res = []
        pos = 0
        for match in pattern.finditer(text):
            if match[0] not in names:
                continue
            if match.start() > pos:
                res.append(wrap(text[pos : match.start()], "`"))
            res.append(link(match[0], literal=True))
            pos = match.end()
        if pos < len(text):
            res.append(wrap(text[pos:], "`"))
        return "".join(res)

    def _finalizer(self, data):
        """
        Allow dumping type objects to trigger inbuilt templates
        """
        if data is TYPEREF:
            return self._render_typeref()
        if isinstance(data, list):
            return self._render_list(data)
        if not isinstance(data, DocumentedType):
            return data
        if isinstance(data, DocumentedFunction):
            return self._render_fun(data)
        if isinstance(data, DocumentedField):
            return self._render_field(data)
        toc = self.environment.toc
        if isinstance(data, ClassType):
            toc["rendered_types"].add(data)
            return self._render_class(data)
        if isinstance(data, AliasType):
            toc["rendered_types"].add(data)
            return self._render_alias(data)
        if isinstance(data, EnumType):
            toc["rendered_types"].add(data)
            return self._render_enum(data)
        raise ValueError(f"Unknown class, cannot render: {type(data)}")

    def _render_typeref(self):
        """
        Render all types that were linked to, but not rendered explicitly.

        Rendering a type can link to further types (which need to be included
        as well), but we only know which ones after it has been rendered.
        Hence, render new types (discarding the result) until no further ones
        show up before rendering the final reference.
        """
        toc = self.environment.toc
        explicit = {typ.name for typ in toc["rendered_types"]}
        refs: dict[str, DocumentedType] = {}
        while True:
            pending = {
                typ.name: typ
                for typ in toc["referenced_types"]
                if isinstance(typ, DocumentedType)
                and typ.name not in explicit
                and typ.name not in refs
            }
            if not pending:
                break
            refs.update(pending)
            # Rendering has side effects on the ToC, don't keep them
            state = (toc["cur"], toc["glossary"], toc["rendered_types"])
            toc["cur"] = False if state[0] is False else {}
            toc["glossary"] = dict(state[1])
            toc["rendered_types"] = set(state[2])
            try:
                for name in sorted(pending):
                    self._finalizer(pending[name])
            finally:
                toc["cur"], toc["glossary"], toc["rendered_types"] = state
        return self.environment.get_template("typeref.jinja").render(
            refs=[refs[name] for name in sorted(refs)]
        )

    def _render_fun(self, fun: DocumentedFunction):
        return self.environment.get_template("function.jinja").render(fun=fun)

    def _render_field(self, field: DocumentedField):
        return self.environment.get_template("field.jinja").render(field=field)

    def _render_class(self, cls: ClassType):
        return self.environment.get_template("class.jinja").render(cls=cls)

    def _render_alias(self, alias: AliasType):
        return self.environment.get_template("alias.jinja").render(alias=alias)

    def _render_enum(self, enum: EnumType):
        return self.environment.get_template("enum.jinja").render(enum=enum)

    def _render_list(self, lst: list):
        """Render list items in separate lines. Allows to auto-dump all functions in a class, for example."""
        return self.environment.get_template("list.jinja").render(lst=lst)

    def preprocess(self, *args, **kwargs):
        """Hack to initialize project name anchor prefix, which is not yet defined when init runs"""
        if not self.prefix_initialized:
            self._initialize_prefix()
        return super().preprocess(*args, **kwargs)

    def parse(self, parser) -> Node:
        tag = next(parser.stream)
        return getattr(self, tag.value)(parser)

    def _initialize_prefix(self) -> None:
        self.environment.anchor_prefix = (
            self.environment.emmylua_render.get("project_name") or ""
        )
        self.prefix_initialized = True

    def _parse_kwargs(self, parser: Parser, kwargs: dict[str, Any]) -> dict[str, Any]:
        if parser.stream.skip_if("name:with"):
            while parser.stream.current.test("name") and parser.stream.look().test(
                "assign"
            ):
                key = parser.stream.current.value
                if key not in kwargs:
                    parser.fail(f"Unknown argument '{key}'", parser.stream.current)
                next(parser.stream)
                parser.stream.expect("assign")
                value_expr = parser.parse_expression()
                kwargs[key] = value_expr
        return kwargs

    def anchor(self, parser: Parser) -> Node:
        """
        Parse a tag of the form:

            {% anchor "Title" with literal=true %}
            ...
            {% endanchor %}
        """
        lineno = parser.stream.current.lineno
        name = parser.parse_expression()
        kwargs = self._parse_kwargs(
            parser, {"literal": nodes.Const(False), "markdown": nodes.Const(False)}
        )

        body = parser.parse_statements(["name:endanchor"], drop_needle=True)

        return nodes.CallBlock(
            self.call_method(
                "_render_anchor",
                args=[name],
                kwargs=[Keyword(k, v) for k, v in kwargs.items()],
            ),
            [],
            [],
            body,
        ).set_lineno(lineno)

    def para(self, parser: Parser) -> Node:
        """
        Parse a tag of the form:

            {% para markdown=true %}
            ...
            {% endpara %}
        """
        lineno = parser.stream.current.lineno
        kwargs = self._parse_kwargs(
            parser,
            {
                "collapse": nodes.Const(False),
                "markdown": nodes.Const(False),
                "summary": nodes.Const(""),
            },
        )

        body = parser.parse_statements(["name:endpara"], drop_needle=True)

        return nodes.CallBlock(
            self.call_method(
                "_render_para",
                kwargs=[Keyword(k, v) for k, v in kwargs.items()],
            ),
            [],
            [],
            body,
        ).set_lineno(lineno)

    def section(self, parser: Parser) -> Node:
        """
        Parse a tag of the form:

            {% section "Title" with anchor=true literal=false markdown=false %}
            ...
            {% endsection %}
        """
        lineno = parser.stream.current.lineno
        title_expr = parser.parse_expression()
        kwargs = self._parse_kwargs(
            parser,
            {
                "anchor": nodes.Const(True),
                "collapse": nodes.Const(False),
                "indent": nodes.Const(0),
                "literal": nodes.Const(False),
                "markdown": nodes.Const(False),
                "toc": nodes.Const(True),
            },
        )

        body = parser.parse_statements(["name:endsection"], drop_needle=True)

        return nodes.CallBlock(
            self.call_method(
                "_render_section",
                args=[title_expr],
                kwargs=[Keyword(k, v) for k, v in kwargs.items()],
            ),
            [],
            [],
            body,
        ).set_lineno(lineno)

    def _render_anchor(self, name: str, *, literal: bool, markdown: bool, caller):
        prefix = self.environment.anchor_prefix
        content = caller()
        if markdown and self.environment.emmylua_render["fmt"] != "markdown":
            content = self.environment.filters["vimdoc"](content)
        if content and content[0] == "\n":
            content = content[1:]
        return "\n" + self.environment.filters["anchor"](
            content, name, prefix=prefix, literal=literal
        )

    def _render_para(self, *, collapse: bool, markdown: bool, summary: str, caller):
        content = caller()
        if markdown and self.environment.emmylua_render["fmt"] != "markdown":
            content = self.environment.filters["vimdoc"](content)
            if collapse and summary:
                summary = self.environment.filters["vimdoc"](summary).strip("\n")
        if content and content[0] == "\n":
            content = content[1:]
        if collapse:
            # Vimdoc collapse is modeled with marker folds
            if self.environment.emmylua_render["fmt"] == "vimdoc":
                content_lines = content.splitlines()
                first_line, rest = content_lines[0], content_lines[1:]
                ret = [""]
                if summary:
                    ret.append(summary)
                if re.match(r"\s*>\w*$", first_line):
                    # code block
                    ret.extend(["{{{", first_line])
                else:
                    ret.append(first_line + "{{{")
                ret.extend([*rest, "}}}", ""])
                return join(ret)

            ret = ["", "<details>", ""]
            if summary:
                ret.extend(["<summary>", "", summary, "", "</summary>", ""])
            ret.append(content.strip("\n"))
            ret.extend(["", "</details>"])
            return join(ret)

        return "\n" + content

    def _render_section(
        self,
        title: str,
        *,
        anchor: str | Literal[True],
        collapse: bool,
        indent: int = 0,
        literal: bool,
        markdown: bool,
        toc: bool,
        caller,
    ):
        stack = self.environment.section_stack
        prefix = self.environment.anchor_prefix
        toc_dict = self.environment.toc
        prev_cur = toc_dict["cur"]

        if toc is False:
            toc_dict["cur"] = False
        elif prev_cur is not False:
            # Insert ToC
            toc_dict["cur"][title] = {}
            toc_dict["cur"] = toc_dict["cur"][title]
            toc_dict["glossary"][title] = toc_dict["cur"]
        else:
            # Don't include nested sections if parents are excluded
            toc = False

        # Push new depth
        stack.append(title)
        level = len(stack)

        # Resolve anchor early to add it to toc
        if anchor is True:
            anchor = slugify(title)
        anchor = resolve_anchor(anchor, prefix=prefix, literal=literal)
        self.environment.anchor_prefix = anchor
        if toc is not False:
            toc_dict["cur"]["__a__"] = anchor

        # Evaluate heading
        heading_text = self.environment.filters["heading"](
            title,
            level,
            anchor=anchor,
            prefix=prefix,
            literal=True,
            anchor_force_nl=collapse,
            indent=indent,
        )

        content = caller()
        if markdown and self.environment.emmylua_render["fmt"] != "markdown":
            content = self.environment.filters["vimdoc"](content, indent=indent)
        if content and content[0] == "\n":
            content = content[1:]

        stack.pop()
        if toc is not False:
            toc_dict["cur"] = prev_cur
        self.environment.anchor_prefix = prefix

        if collapse:
            # Vimdoc collapse is modeled with marker folds
            if self.environment.emmylua_render["fmt"] == "vimdoc":
                return join((heading_text, "{{{", content.rstrip("\n"), "}}}", ""))

            # Markdown collapse uses raw HTML, works at least in GFM (GitHub-flavored Markdown)
            heading_lines = heading_text.splitlines()
            try:
                anchor_lineno = next(
                    i for i, line in enumerate(heading_lines) if line.startswith("<a ")
                )
            except StopIteration:
                anchor_line, heading_lines = "", heading_text
            else:
                anchor_line, heading_lines = (
                    heading_lines[anchor_lineno],
                    "\n".join(heading_lines[anchor_lineno + 1 :]),
                )
            return f"""
{anchor_line}
<details>
  <summary>

{heading_lines.strip("\n")}

  </summary>

{content.strip("\n")}

</details>
"""
        return f"\n{heading_text}\n{content}"


def slugify(text):
    return re.sub(r"[\W_]+", "-", text).lower().strip("-")


def wrap(text, char, suffix=None):
    return f"{char}{text}{suffix or char}"


def join(it):
    return "\n".join(it)


def hidden_len(s):
    res = 0
    res += len(re.findall(r"(`[^\n`]+`)", s)) * 2
    res += len(re.findall(r"(\|[^\s|]+\|)", s)) * 2
    res += len(re.findall(r"(?:\s|^)(\*[^\s\*]+\*)", s)) * 2
    return res


def uni_drift(s):
    return sum(int(unicodedata.east_asian_width(c) == "W") for c in s)


class Renderer(ABC):
    @abstractmethod
    def anchor(self, line: str, anchor: str) -> str:
        raise NotImplementedError

    @abstractmethod
    def heading(
        self,
        text: str,
        level: int = 1,
        anchor: str | Literal[True] | None = None,
        *,
        stack: list[str],
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    def hr(self, char: str = "*") -> str:
        raise NotImplementedError

    def cols(
        self,
        one,
        two,
        *,
        width=78,
        fill=" ",
        spacing=" ",
        one_width=None,
        split_before=False,
        force_split=False,
    ):
        one_spaced, two_spaced = one + spacing, spacing + two
        one_width, two_width = one_width or len(one_spaced), len(two_spaced)
        one_drift, two_drift = uni_drift(one_spaced), uni_drift(two_spaced)
        one_hidden, two_hidden = hidden_len(one_spaced), hidden_len(two_spaced)
        effective_width = width + one_hidden + two_hidden

        if force_split or (one_width + two_width > effective_width):
            lines = []
            if fill == " ":
                lines.append(one)
            else:
                lines.append(
                    f"{one_spaced:{fill != ' ' and fill or ''}<{width + one_hidden - one_drift}}",
                )
            lines.append(f"{two:{fill}>{width + two_hidden - two_drift}}")
            if split_before:
                lines.reverse()
            return "\n".join(lines)
        fill_cnt = effective_width - one_width - one_drift - two_drift
        return f"{one_spaced}{two_spaced:{fill}>{fill_cnt}}"


class MarkdownRenderer(Renderer):
    increase_level: int = 1

    def anchor(
        self,
        line: str,
        anchor: str,
        *,
        prefix: str | None = None,
        literal: bool = False,
        force_nl: bool = False,
    ) -> str:
        if prefix and not literal:
            anchor = "-".join((prefix, anchor))
        anchor_tag = f'<a id="{anchor}"></a>'
        lines = line.splitlines()
        if not lines:
            return anchor_tag
        ret = []
        while lines and not (first_line := lines.pop(0)).strip():
            ret.append("")
        if first_line:
            if force_nl:
                ret.extend((anchor_tag, first_line))
            elif first_line.endswith("\\"):
                suffix = re.findall(r"([\\]+)$", first_line)[0]
                first_line = first_line.rstrip("\\")
                ret.append(f"{first_line}{anchor_tag}{suffix}")
            else:
                ret.append(f"{first_line}{anchor_tag}")
            ret.extend(lines)
        else:
            ret.append(anchor_tag)
        return join(ret)

    def heading(
        self,
        text: str,
        level: int = 1,
        anchor: str | Literal[True] | None = None,
        *,
        prefix: str,
        literal: bool = False,
        anchor_force_nl: bool = False,
        indent: int = 0,  # ignored
    ) -> str:
        level += self.increase_level
        heading = f"{'#' * max(1, level)} {text}"
        if anchor is True:
            anchor = slugify(text)
        anchor = resolve_anchor(anchor, prefix=prefix, literal=literal)
        if anchor:
            # Pandoc Markdown would work with this:
            # heading += f" {{#{anchor}}}"
            # But GitHub does not support that extension. Possible workaround:
            return join(
                (
                    "",
                    self.anchor("", anchor, literal=True, force_nl=anchor_force_nl),
                    heading,
                )
            )
        return heading

    def hr(self, char: str = "*") -> str:
        return char * 80

    def link(
        self, text: str, target: str | None = None, *, literal: bool = False
    ) -> str:
        target = target or text
        if literal:
            text = wrap(text, "`")
        return f"[{text}](<#{target}>)"


class VimHelpRenderer(Renderer):
    width = 78

    def anchor(
        self,
        line: str,
        anchor: str,
        *,
        prefix: str | None = None,
        literal: bool = False,
        force_nl: bool = False,
    ) -> str:
        if prefix and not literal:
            anchor = "-".join((prefix, anchor))
        anchor_tag = wrap(anchor, "*")
        lines = line.splitlines()
        if not lines:
            return self.cols("", anchor_tag, width=self.width)
            # return f"{anchor_tag:>{self.width}}"
        ret = []
        while lines and not (first_line := lines.pop(0)).strip():
            ret.append("")
        if first_line:
            ret.append(
                self.cols(
                    first_line, anchor_tag, split_before=True, force_split=force_nl
                )
            )
        else:
            ret.append(self.cols("", anchor_tag, width=self.width))
        ret.extend(lines)
        return join(ret)

    def heading(
        self,
        text: str,
        level: int = 1,
        anchor: str | Literal[True] | None = None,
        *,
        prefix: str,
        literal: bool = False,
        anchor_force_nl: bool = False,
        indent: int = 0,
    ) -> str:
        if anchor is True:
            anchor = slugify(text)
        anchor = resolve_anchor(anchor, prefix, literal=literal)
        force_nl = anchor_force_nl
        if level == 2:
            # Don't uppercase literal strings
            literal_str = False
            use_tilde = False  # If we can't uppercase everything, we need to use a ~
            res = ""
            for char in text:
                if char == "`":
                    literal_str = not literal_str
                    use_tilde = True
                if literal_str:
                    res += char
                else:
                    res += char.upper()
            if use_tilde:
                text = f"{res} ~"
                force_nl = True
            else:
                text = res
        elif level > 2:
            text = f"{text} ~"
            force_nl = True  # not displayed correctly if ~ is not last char on line
        out = [""]
        if level == 1:
            out.append(self.hr())
        if anchor:
            out.append(
                self.anchor(" " * indent + text, anchor, force_nl=force_nl).lstrip("\n")
            )
        else:
            out.append(" " * indent + text)
        return "\n".join(out)

    def hr(self, char: str = "=") -> str:
        return char * self.width

    def link(self, text: str, target: None = None, *, literal: bool = False) -> str:
        assert target is None or text == target
        return f"|{text}|"
