-- Each pair shares one HAProxy Lua state. A probe never receives client data.
local routers = {}
local pins_file = os.getenv("ROUTER_VERIFIED_PINS")
local applied_dir = os.getenv("ROUTER_APPLIED_PIN_DIR")

local function milliseconds(value)
    local number, unit = value:match("^(%d+)(%a*)$")
    local factor = ({ms=1, s=1000, m=60000, h=3600000})[unit == "" and "ms" or unit]
    assert(number and factor and tonumber(number) > 0, "invalid path check interval")
    return tonumber(number) * factor
end

local interval = milliseconds(os.getenv("ROUTER_PATH_CHECK_INTERVAL") or "30s")
local timeout = milliseconds(os.getenv("ROUTER_PATH_CHECK_TIMEOUT") or "5s")

-- The v1 wire contract has exactly three safe ASCII scalars. Reject unknown,
-- duplicate, escaped or malformed fields instead of partially matching a JSON body.
local function identity(router, boot, body)
    if type(body) ~= "string" or #body > 2048 then return "untrusted" end
    local rest = body:match("^%s*{%s*(.-)%s*}%s*$")
    local fields = {}
    for index = 1, 3 do
        if not rest then return "untrusted" end
        local key, value
        key, rest = rest:match('^"(%a+)"%s*:%s*(.*)$')
        if not key or fields[key] then return "untrusted" end
        if key == "protocolVersion" then
            value, rest = rest:match("^(1)%s*(.*)$")
        elseif key == "nodeId" or key == "bootId" then
            value, rest = rest:match('^"([%w_-]+)"%s*(.*)$')
        end
        if not value then return "untrusted" end
        fields[key] = value
        if index < 3 then rest = rest:match("^,%s*(.*)$") end
    end
    if rest ~= "" then return "untrusted" end
    if fields.nodeId ~= router.id or fields.bootId ~= boot then return "mismatch" end
    return "verified"
end

local function fetch_identity(router, path, boot)
    local response = core.httpclient():get{
        url = "http://127.0.0.1:" .. path.port .. "/v1/node/identity",
        headers = {["X-Atlas-Token"] = {router.token}, ["X-Atlas-Node"] = {router.id},
                   ["X-Atlas-Boot"] = {boot}},
        timeout = timeout,
    }
    if response.status == 200 then return identity(router, boot, response.body) end
    if response.status == 409 then return "mismatch" end
    if response.status == 0 or response.status == 502 or response.status == 503 or response.status == 504 then
        return "unavailable"
    end
    return "untrusted"
end

local function check(router, path, generation)
    local epoch = router.owner.epoch
    local ok, outcome = pcall(fetch_identity, router, path, router.owner.boot)
    if not ok then outcome = "unavailable" end
    if epoch ~= router.owner.epoch then
        -- Wake the waiter, but never let a late response change the new pin's state.
        router.results:push({generation=generation, outcome="superseded"})
        return
    end
    -- Only identity evidence can retire or re-admit a boot. A newer transport
    -- failure cannot hide a late 409 from the original pair.
    if outcome == "mismatch" and generation >= path.evidence then
        path.foreign = true
        path.evidence = generation
    elseif outcome == "verified" and generation == router.generation then
        path.foreign = false
        path.evidence = generation
    end
    if generation >= path.applied and (generation == router.generation or outcome ~= "verified") then
        path.applied = generation
        path.ready = outcome == "verified"
        if path.outcome ~= outcome then
            core.Info("identity check " .. router.name .. "/" .. path.name .. ": " .. outcome)
            path.outcome = outcome
        end
    end
    router.results:push({generation=generation, outcome=outcome, path=path.name})
end

local function pair(router, retry_for)
    router.generation = router.generation + 1
    local generation = router.generation
    local epoch = router.owner.epoch
    local retry_direct = retry_for == "standby" and router.owner.recovery_boot == router.owner.boot
    for _, path in ipairs(router.paths) do
        core.register_task(check, router, path, generation)
    end
    local pending = #router.paths
    while pending > 0 do
        local result = router.results:pop_wait()
        if result.generation == generation then
            if not retry_for and result.outcome == "unavailable" then
                return result.path
            end
            -- In direct-only mode an unavailable standby can supersede the
            -- first direct probe. Give the surviving direct probe one retry
            -- of its own without changing the generation or probing FI again.
            if retry_direct and result.path == "direct" and result.outcome == "unavailable"
                    and generation == router.generation and epoch == router.owner.epoch
                    and not router.direct.foreign and not router.standby.foreign then
                retry_direct = false
                core.register_task(check, router, router.direct, generation)
            else
                pending = pending - 1
            end
        end
    end
    return false
end

local function monitor(router)
    while true do
        local retry_for = pair(router)
        if retry_for then pair(router, retry_for) end
        core.msleep(interval)
    end
end

local function add_lane(name, prefix, ports, authority, owner)
    local router = {name=name, authority=authority, id=assert(os.getenv(prefix .. "NODE_ID")),
                    owner=owner, token=assert(os.getenv(prefix .. "CHECK_TOKEN")),
                    paths={}, results=core.queue(), generation=0}
    for _, direction in ipairs({"direct", "standby"}) do
        local path = {name=direction, applied=0, evidence=0, port=assert(os.getenv(ports .. direction:upper() .. "_PORT"))}
        router[direction] = path
        table.insert(router.paths, path)
    end
    routers[name] = router
    table.insert(owner.lanes, router)
    core.register_task(monitor, router)
end

-- The enrol service replaces the complete two-pin file atomically. Read at
-- observation time only. Neither request routing nor tool delivery reads disk.
local function desired_pin(name)
    local f = io.open(pins_file, "rb")
    if not f then return nil end
    local data = f:read(321)
    f:close()
    if type(data) ~= "string" then return nil end
    data = data:gsub("\r\n", "\n")
    local first, a, second, b = data:match("^([A-Z]+)_BOOT_ID=([%w_-]+)\n([A-Z]+)_BOOT_ID=([%w_-]+)\n?$")
    if not first or first == second or #a > 128 or #b > 128 then return nil end
    if (first == "CODEX" and second == "CLAUDE") or (first == "CLAUDE" and second == "CODEX") then
        return name:upper() == first and a or b
    end
end

-- This private cache can recognize a previously admitted pin, never authorize
-- another one. Loss or truncation requires the full multi-path proof again.
local function known_pin(name, boot)
    if not applied_dir or desired_pin(name) ~= boot then return false end
    local f = io.open(applied_dir .. "/" .. name, "rb")
    if not f then return false end
    local value = f:read(130)
    f:close()
    return value == boot .. "\n"
end

local function remember_pin(name, boot)
    if not applied_dir then return true end
    local path = applied_dir .. "/" .. name
    local f = io.open(path .. ".new", "wb")
    if not f then return false end
    local written = f:write(boot, "\n")
    local closed = f:close()
    if written and closed and os.rename(path .. ".new", path) then return true end
    os.remove(path .. ".new")
    return false
end

local function verify_candidate(owner, candidate)
    -- A file saved before a second reboot is insufficient. Verify the proposed
    -- boot on both control paths, both file paths and finally control direct.
    for _, lane in ipairs(owner.lanes) do
        for _, path in ipairs(lane.paths) do
            local ok, result = pcall(fetch_identity, lane, path, candidate)
            if not ok or result ~= "verified" then return false end
        end
    end
    local control = owner.lanes[1]
    local ok, result = pcall(fetch_identity, control, control.direct, candidate)
    return ok and result == "verified"
end

-- Inserted before reconcile_pin() in the hash-pinned upstream watcher.
-- No service token or working connection is passed into this file.
local permit_file = "/usr/local/lib/atlas-direct-656/permit"
local function read_permit()
    local f = io.open(permit_file, "rb")
    if not f then return nil end
    local text = f:read(1100)
    f:close()
    if type(text) ~= "string" or #text >= 1100 then return nil end
    local a, b, c, d, e, g = text:match(
        "^v1\ncodex ([%w_-]+) ([%w_-]+) ([%w_-]+)\nclaude ([%w_-]+) ([%w_-]+) ([%w_-]+)\n$")
    if not a or a == d or c == g then return nil end
    for _, v in ipairs({a,b,c,d,e,g}) do
        if #v > 128 then return nil end
    end
    if a ~= routers.codex.id or d ~= routers.claude.id then return nil end
    local ca, cb = desired_pin("codex"), desired_pin("claude")
    -- A new official pair supersedes this one. Permit normal per-node promotion.
    if (ca ~= b and ca ~= c) or (cb ~= e and cb ~= g) then return nil end
    return {codex=c, claude=g}
end

local function refresh_rescue()
    local grant = read_permit()
    for _, name in ipairs({"codex","claude"}) do
        local lane = routers[name]
        local owner = lane.owner
        local proposed = grant and grant[name]
        if proposed and (owner.boot ~= proposed or not owner.admitted)
             and owner.recovery_boot ~= proposed then
            -- All lanes transition without yielding. Old generations may NOT set readiness.
            owner.epoch = owner.epoch + 1
            owner.boot, owner.admitted, owner.recovery_boot = proposed, false, proposed
            for _, r in ipairs(owner.lanes) do
                r.generation = r.generation + 1
                for _, path in ipairs(r.paths) do
                    path.applied, path.evidence = r.generation, r.generation
                    path.ready, path.foreign, path.outcome = false, false, nil
                    -- Background refresh only. Do not start a second queue consumer.
                    core.register_task(check, r, path, r.generation)
                end
            end
        elseif not proposed and owner.recovery_boot then
            owner.epoch = owner.epoch + 1
            owner.admitted, owner.recovery_boot = false, nil
        end
    end
end

local function watch_rescue()
    while true do
        refresh_rescue()
        core.msleep(1000)
    end
end

local function eligible_official(name, candidate)
    local p = read_permit()
    return candidate and (not p or candidate == p[name])
end

local function reconcile_pin(name, owner)
    while true do
        local candidate = desired_pin(name)
        if eligible_official(name, candidate) and (not owner.admitted or candidate ~= owner.boot) and verify_candidate(owner, candidate)
                and desired_pin(name) == candidate and eligible_official(name, candidate) then
            -- One Lua state, no yields between the boot change and the last
            -- lane. Existing streams keep their assigned backend.
            if remember_pin(name, candidate) then
                owner.boot, owner.admitted, owner.recovery_boot = candidate, true, nil
                owner.epoch = owner.epoch + 1
                for _, lane in ipairs(owner.lanes) do
                    for _, path in ipairs(lane.paths) do
                        path.ready, path.foreign, path.outcome = true, false, "verified"
                    end
                end
                core.Info("identity pin applied " .. name .. " boot=" .. candidate)
            else
                core.Warning("identity pin cache write failed " .. name)
            end
        end
        core.msleep(interval)
    end
end

for _, name in ipairs({"codex", "claude"}) do
    local prefix = name:upper() .. "_"
    local boot = assert(os.getenv(prefix .. "BOOT_ID"))
    assert(#boot <= 128 and boot:match("^[%w_-]+$"), "invalid initial boot ID")
    local owner = {boot=boot, epoch=0, lanes={}, admitted=not pins_file or known_pin(name, boot)}
    add_lane(name, prefix, prefix, name, owner)
    if os.getenv("ATLAS_FILE_LANES") == "1" then
        add_lane(name .. "_files", prefix, prefix .. "FILE_", name, owner)
    end
    if pins_file then core.register_task(reconcile_pin, name, owner) end
end

refresh_rescue()
core.register_task(watch_rescue)
core.register_service("pin_status", "http", function(applet)
    local body = string.format('{"codex":"%s","claude":"%s"}\n',
                               routers.codex.owner.admitted and routers.codex.owner.boot or "",
                               routers.claude.owner.admitted and routers.claude.owner.boot or "")
    applet:set_status(200)
    applet:add_header("content-type", "application/json")
    applet:add_header("content-length", tostring(#body))
    applet:start_response()
    applet:send(body)
end)

-- Called only when a NEW connection is assigned. Existing streams stay put.
core.register_fetches("path_ready", function(_, name, path)
    local router = routers[name]
    if not router.owner.admitted and router.owner.recovery_boot == router.owner.boot then
        return path == "direct" and router.direct.ready == true and not router.direct.foreign
            and not router.standby.foreign and router.direct.outcome == "verified"
    end
    return router.owner.admitted and router[path].ready == true and not router[path].foreign and not router.direct.foreign
        and not routers[router.authority].direct.foreign
end)
