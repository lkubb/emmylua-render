---@namespace demo

--- Demo plugin API.
---@class Api
local M = {}

---@class Session
local Session = {}

--- Save the session.
---@async
---@param opts? Opts Influence how it's saved.
---@return boolean success Whether it worked.
---@return string? err Why it did not.
function Session:save(opts) end

--- Use `save` instead.
---@deprecated
---@nodiscard
---@return Leaf[]
function Session:leaves() end

---@private
function Session:_reset() end

--- Configure the plugin.
---@param opts? Opts Custom options.
function M.setup(opts) end

--- Get a session.
---@generic T: Session
---@param name string Name of the session.
---@param kind? `T` Kind of the session.
---@param ... Id More sessions.
---@return T? session The session, if any.
function M.get(name, kind, ...) end

--- Run something.
---@param mode Mode
---@param level? Level Overrides the configured level.
---@return Mode
function M.run(mode, level) end

--- Returns something EmmyLua needs to infer.
function M.inferred(a, b)
  return {
    count = 1,
    name = "two",
    nested = { deep = true },
    cb = function(x)
      return x
    end,
  }
end

--- Not part of the public API.
---@private
function M._load() end

---@package
function M._pkg() end

return M
