---@meta
---@namespace demo

--- How chatty the plugin is.
---@alias Level "trace"|"debug"|"info"|"warn"|"error"|"off"

--- How to trade speed for safety.
---@alias Mode "fast"|"safe"

--- More members than EmmyLua shows when it resolves the alias.
---@alias Event "attach"|"detach"|"save"|"load"|"delete"|"restore"|"reset"|"rename"|"list"

--- Defined exactly like `Twin.Two`.
---@alias Twin.One "left"|"right"
--- Defined exactly like `Twin.One`.
---@alias Twin.Two "left"|"right"

--- Called when something happens. Optional by itself.
---@alias Hook (fun(event: Event, session: Session): boolean?)?

--- A plain reference to a class.
---@alias AnyOpts Opts

---@alias Wrapped<T> { value: T, tags: string[] }
---@alias WrappedInt Wrapped<integer>
---@alias Transform<T> fun(value: T): T
---@alias TransformStr Transform<string>
---@alias Partial<T> { [K in keyof T]?: T[K] }
---@alias Id string|integer
---@alias Tree string|Tree[]

--- Options for everything.
---@class Opts
---@field level? Level Minimum level to log at.
---@field event? Event Event to listen for.
---@field side? Twin.One Which side to pick.
---@field on_event? Hook Called on events.
---@field id? Id Either works.
---@field mode Mode
---@field fallback_mode? Mode
---@field modes Mode[] Modes to try in order.
---@field limits? (integer|boolean)? Limits, if any.
---@field inner Inner Nested options.
---@field flags { async: boolean, string: string, [1]: integer } Keywords are fine as names.
---@field wrapped? WrappedInt
---@field transform? TransformStr
---@field partial? Partial<Inner>
---@field tree? Tree
---@field private secret string Not for you.
---@field protected guarded string Not for you either.
---@field package internal string Nor this.

--- Only referenced by `Opts`.
---@class Inner
---@field leaves Leaf[] All the leaves.
---@field cb fun(leaf: Leaf, ...: string): integer, string
---@field acb? async fun(leaf?: Leaf)

--- Only referenced by `Inner`.
---@class Leaf
---@field name string
---@field kind Kind

--- Only referenced by `Leaf`.
---@enum Kind
local Kind = {
  green = "green",
  brown = "brown",
}

--- A generic container.
---@class Box<T>
---@field content T What's in the box.
---@field label string?

--- Represents a session.
---@class Session
---@field name string Name of the session.
---@field box Box<Leaf> A box with a leaf in it.
---@field _hooks Hook[]
