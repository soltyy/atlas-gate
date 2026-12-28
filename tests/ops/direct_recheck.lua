-- From the project root: lua5.4 tests/ops/direct_recheck.lua
-- Schedule the shipped watcher deterministically, without network or real pins.
local cycles = 0
local function cycle(name, steps, expected, probes, mode)
    local env = {ROUTER_VERIFIED_PINS="pins"}
    local official = mode == "official"
    local expected_boot = (official and "old" or "new") .. name
    if official then env.ROUTER_APPLIED_PIN_DIR = "cache" end
    for i, node in ipairs({"codex","claude"}) do
        local p = node:upper() .. "_"
        env[p .. "BOOT_ID"], env[p .. "NODE_ID"] = "old" .. node, node
        env[p .. "CHECK_TOKEN"] = "test"
        env[p .. "DIRECT_PORT"], env[p .. "STANDBY_PORT"] = i .. "1", i .. "2"
    end
    local permit = "v1\ncodex codex oldcodex newcodex\nclaude claude oldclaude newclaude\n"
    if official then permit = nil end
    local function open(path, mode)
        assert(mode == "rb")
        local data = path == "pins" and "CODEX_BOOT_ID=oldcodex\nCLAUDE_BOOT_ID=oldclaude\n" or permit
        if path:match("^cache/") then data = "old" .. path:sub(7) .. "\n" end
        if data then return {read=function() return data end, close=function() end} end
    end

    local tasks, monitors, fetch, watch = {}, {}
    local core = {Info=function() end, register_service=function() end}
    function core.register_fetches(key, fn)
        assert(key == "path_ready")
        fetch = function(path) return fn(nil, name, path) end
    end
    function core.register_task(fn, r, path, generation)
        if not r then watch = fn
        elseif type(r) == "table" then
            if not path then monitors[r.name] = {fn=fn, lane=r}
            elseif r.name == name then
                local key = generation .. path.name:sub(1,1)
                assert(not tasks[key])
                tasks[key] = function() fn(r, path, generation) end
            end
        end
    end
    function core.msleep(ms) coroutine.yield(ms) end
    local status, count, request = 200, 0
    local function complete(key, code)
        local task = assert(tasks[key], "missing probe " .. key)
        tasks[key], status, request = nil, code, nil
        task()
        -- Outside fetch_identity's pcall, so a failed assertion cannot count as a timeout.
        local port = env[name:upper() .. (key:sub(-1) == "d" and "_DIRECT_PORT" or "_STANDBY_PORT")]
        assert(request.url == "http://127.0.0.1:" .. port .. "/v1/node/identity")
        assert(request.headers["X-Atlas-Node"][1] == name)
        assert(request.headers["X-Atlas-Boot"][1] == expected_boot)
        assert(not fetch("standby"), "standby was admitted")
    end
    function core.httpclient()
        return {get=function(_, req)
            count, request = count + 1, req
            if status == "timeout" then error("transport") end
            if status == "revoke" then
                permit = nil
                assert(coroutine.resume(coroutine.create(watch)))
            end
            local boot = status == "foreign" and "other" or expected_boot
            return {status=tonumber(status) or 200,
                    body=('{"nodeId":"%s","bootId":"%s","protocolVersion":1}'):format(name, boot)}
        end}
    end
    function core.queue()
        local q = {}
        function q:push(item) table.insert(self,item) end
        function q:pop_wait()
            if #self == 0 then
                local step = assert(table.remove(steps, 1), "unexpected extra probe")
                if step[3] then assert(not fetch("direct"), "unverified direct") end
                complete(step[1],step[2])
            end
            return table.remove(self,1)
        end
        return q
    end
    local sandbox = setmetatable({core=core, os={getenv=function(k) return env[k] end},
                                   io={open=open}}, {__index=_G})
    assert(loadfile("deploy/direct-mtls/direct_only.lua", "t", sandbox))()
    if not official then
        complete("1d",200)
        complete("1s",503)
        assert(fetch("direct"))
    end
    local monitor = monitors[name]
    local ok, sleep = coroutine.resume(coroutine.create(monitor.fn), monitor.lane)
    assert(ok, sleep)
    assert(sleep == 30000)
    assert(count == probes and fetch("direct") == expected,
           ("before sleep: probes=%d direct=%s"):format(count, tostring(fetch("direct"))))
    assert(#steps == 0 and not next(tasks), "slept with an outstanding probe")
    if mode == "revoke" then assert(not monitor.lane.owner.recovery_boot) end
    cycles = cycles + 1
end

for _, name in ipairs({"codex", "claude"}) do
    -- Standby failed first. The first direct ACK was superseded by generation 3.
    for _, code in ipairs({503, 504, "timeout"}) do
        cycle(name, {{"2s",503},{"2d",200},{"3s",503},{"3d",code},{"3d",200,true}}, true, 7)
    end
    cycle(name, {{"2d",200},{"2s",503},{"3d",503},{"3d",200,true},{"3s",503}}, true, 7)
    cycle(name, {{"2s",503},{"2d",200},{"3s",503},{"3d",503},{"3d",503,true}}, false, 7)
    cycle(name, {{"2s",503},{"2d",200},{"3s",503},{"3d",503},{"3d","revoke",true}}, false, 7, "revoke")
    for _, code in ipairs({409, "foreign", 403}) do
        cycle(name, {{"2s",503},{"2d",200},{"3s",503},{"3d",code}}, false, 6)
        cycle(name, {{"2s",503},{"2d",200},{"3s",503},{"3d",503},{"3d",code,true}}, false, 7)
    end
    -- Neither a late mismatch nor a foreign standby permits bypassing the identity fence.
    cycle(name, {{"2s",503},{"3s",503},{"2d",409},{"3d",503}}, false, 6)
    cycle(name, {{"2s",503},{"2d",200},{"3s",409},{"3d",503}}, false, 6)
    cycle(name, {{"2s",503},{"2d",200},{"3d",503},{"3s",409},{"3d",200,true}}, false, 7)
    -- An official dual-path pin keeps the original retry budget.
    cycle(name, {{"1s",503},{"1d",200},{"2s",503},{"2d",503}}, false, 4, "official")
    cycle(name, {{"2d",503},{"2s",503},{"3s",503},{"3d",503}}, false, 6)
    cycle(name, {{"2d",503},{"2s",503},{"3d",200},{"3s",503}}, true, 6)
    cycle(name, {{"2s",503},{"2d",200},{"3s",503},{"3d",200}}, true, 6)
end
print("direct recheck passed for both nodes, cycles=" .. cycles)
