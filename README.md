# emmylua-render

WIP! Render custom documentation for Neovim Lua plugins which are typed with [EmmyLuaLS](https://github.com/EmmyLuaLs/emmylua-analyzer-rust).

## Features

- Renders both vimdoc and markdown
- Automatically loads type information and makes it available in template context
- Inbuilt default templates for classes/enums/aliases/functions
- Automatically expands fields in function parameters, including fields of intersections (`A & B`).
- Docstring descriptions are loaded as markdown and converted to vimdoc automatically.
- Only documents your public API: fields, functions and types that are annotated as
  `---@private`, `---@protected`, `---@package` or `---@internal` are left out by default.
- Reproducible output, suitable for checking in CI whether the docs are up to date.

## Quickstart

Ensure you have `emmylua_doc_cli` and [Pandoc](https://pandoc.org/) in your `$PATH`.

```console
cd ~/code/my-plugin
$ uvx emmylua-render --format vim templates/doc.jinja
$ uvx emmylua-render --format md templates/doc.jinja
```

## EmmyLua compatibility

Tested with `emmylua_doc_cli` 0.17.0 and 0.25.1.

`emmylua_doc_cli` describes types as strings intended for humans, the format of which changes
between releases. Type descriptions emmylua-render does not understand are rendered verbatim
and reported as a warning on stderr. Please report them.

### Reproducible output

`emmylua_doc_cli` does not dump the same project the same way twice.
emmylua-render accounts for the following:

- Modules and types are dumped in random order. They are sorted by name.
- An optional reference to an alias of a union (`---@field level? my.Level`) is randomly
  dumped as `my.Level?` or resolved to `("debug"|"info")?`, which is abbreviated
  if the union has more than 6 members. Such unions are recognized as the alias.
  This is not possible if several aliases are defined as the same union or if the union
  only consists of basic types (`string|integer`), in which case the reference is always
  resolved instead.
- An optional reference to an alias that is optional by itself is randomly dumped as
  `my.Alias` or `my.Alias?`. The redundant `?` is always dropped (the alias is still
  treated as optional).
- The order of unions of basic types depends on the release. They are always rendered
  in the fixed order newer releases use (`(integer|boolean)` becomes `(boolean|integer)`).

### Aliases of literals

Aliases of unions that only consist of literals and basic types (`"debug"|"info"`,
`"auto"|boolean`) are resolved if they are the whole type of a field, parameter or
return value, i.e. `---@field level? my.Level` is rendered as `level? ("debug"|"info")`.
If it has no description, the one of the alias is used.

As part of a larger type (`my.Level[]`, `my.Level|integer`, `fun(level: my.Level)`),
the alias is referenced by name and included in the type reference.

### Generic classes

Since EmmyLua 0.23, referencing a generic class without its type arguments
(`---@param session my.Session` for `---@class my.Session<T>`) is an error. The reference is
dumped as `any`, which also means that the class is not included in the type reference
if this was the only reference to it. Note that `emmylua_check` does not report this
(`missing-type-argument`) in `---@meta` files. Specify the type arguments
(`my.Session<my.Target>`) to fix this.

## Pre-commit Hook

You can use emmylua-render as a pre-commit hook to automatically regenerate documentation when Lua files or templates change. The hook will fail if the documentation changes, prompting you to stage the updated files.

Add this to your `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/lkubb/emmylua-render
    rev: v0.1.0
    hooks:
      - id: emmylua-render
        args:
          # Template file (required)
          - templates/doc.jinja
          # Optional: output file (defaults to doc/<project_name>.txt in pre-commit mode)
          - --output=doc/api.md
          # Optional: specify format
          - --format=md
          # Optional: project configuration
          - --project-root=lua
          - --project-name=my-plugin
          # Optional: control type expansion
          # - --no-expand=TypeWithManyFields*
          # Optional: environment variables for emmylua_doc_cli
          # - --env=LUA_PATH=/custom/path/?.lua
```

The hook automatically runs with `--pre-commit` flag, which:

- Defaults output to `doc/<project_name>.txt` if not specified
- Writes/updates the documentation file
- Exits with status 1 if the file was created or changed, requiring you to stage the changes

### Available Arguments

All CLI parameters are supported via the `args` section:

- `-o/--output`: Output file path (defaults to `doc/<project_name>.txt` in pre-commit mode)
- `-f/--format`: Output format (`md` or `vim`)
- `-r/--project-root`: Path to project root for `emmylua_doc_cli`
- `-n/--project-name`: Project name (used for anchor prefixes, exposed in global `PROJECT`)
- `-x/--emmylua-doc-cli-path`: Override path to `emmylua_doc_cli` binary
- `-i/--input`: Read JSON from specified file instead of invoking `emmylua_doc_cli`
- `-e/--env`: Environment variables (can be specified multiple times, separate key/value with `=`)
- `--no-expand`: Glob patterns for types not to expand (can be specified multiple times)
- `--expand`: Glob patterns for types to expand (can be specified multiple times). If unspecified, expands all.
- `--include-visibility`: Also render fields/functions/types with this visibility (`private`, `protected`, `package`, `internal` or `all`, can be specified multiple times). Only public ones are rendered by default.
- `-v/--verbose`: Enable verbose output
- `--pre-commit`: Enable pre-commit mode

## Todo

- Use Jinja to render Pandoc AST only, then rely on Pandoc writers for ease of use/consistency
- Robustness
- Much more testing
