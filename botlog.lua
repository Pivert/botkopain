-- botlog.lua : journalisation logfmt (key=value) pour les STATISTIQUES.
--
-- Une ligne = un événement, parsable par awk/grep ET par Loki avec le parser
-- natif `| logfmt` — c'est ce qui rend les stats possibles (comptages, rates,
-- top joueurs, par type) sans ajouter de base ni de télémétrie.
--
-- Format : [BotKopain] ts=... component=... event=... cle=valeur ...
-- Les valeurs contenant espaces/=/guillemets sont encadrées de guillemets.

local botlog = {}

local function esc(value)
    local text = tostring(value or "")
    if text:find("[%s\"=]") then
        text = '"' .. text:gsub('"', '\\"') .. '"'
    end
    return text
end

-- botlog.emit("antigrief", "incident", {player = "Zia", type = "coffre"})
function botlog.emit(component, event, fields)
    local parts = {
        "ts=" .. esc(os.date("!%Y-%m-%dT%H:%M:%SZ")),
        "component=" .. esc(component),
        "event=" .. esc(event),
    }
    for key, value in pairs(fields or {}) do
        if value ~= nil then
            table.insert(parts, esc(key) .. "=" .. esc(value))
        end
    end
    minetest.log("action", "[BotKopain] " .. table.concat(parts, " "))
end

return botlog
