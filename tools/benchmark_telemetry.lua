local mp = require("mp")
local utils = require("mp.utils")
local output = os.getenv("KS_BENCH_EVENTS")
local function event(name, include_stats)
    local file = io.open(output, "a")
    if not file then return end
    local values = {event = name, time = mp.get_time()}
    if include_stats then
        for _, key in ipairs({"hwdec-current", "video-format", "vo-configured",
                "frame-drop-count", "decoder-frame-drop-count", "mistimed-frame-count",
                "vo-delayed-frame-count", "estimated-display-fps"}) do
            values[key] = mp.get_property_native(key)
        end
    end
    file:write(utils.format_json(values) .. "\n")
    file:close()
end
mp.register_event("file-loaded", function() event("file-loaded", true) end)
mp.register_event("playback-restart", function() event("playback-restart", true) end)
mp.register_event("end-file", function() event("end-file", false) end)
mp.add_periodic_timer(0.5, function() event("sample", true) end)
event("script-start", false)
