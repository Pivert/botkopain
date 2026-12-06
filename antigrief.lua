-- antigrief.lua — Anti-grief BotKopain : 2 avertissements, puis ban 2 h (via xban2).
--
-- Architecture validée (2026-12-06) : moteur 100 % Lua, DÉTERMINISTE — il
-- fonctionne même si le service IA est en panne, sans LLM dans la boucle de
-- sanction. BotKopain « intervient » en parlant (avertissements) et en
-- sanctionnant ; la gestion des bans reste celle de xban2 (API ban_player avec
-- échéance).
--
-- Détection (seuils configurables, minetest.conf) :
--   tapage dans une zone protégée : >= 15 violations / 3 min  (on_protection_violation)
--   vidage de coffre d'autrui     : >= 50 % du contenu en 5 min (on_player_inventory_action)
-- Propriété d'un coffre — 3 sources en CASCADE : métadonnée owner du coffre,
-- owner de l'area englobante (mod areas), registre de pose des conteneurs.
-- Un coffre sans propriétaire (communal) n'est JAMAIS un incident.
--
-- Sanction : avertissement 1/2 puis 2/2 (privés), 3e incident = ban 2 h.
-- Les avertissements s'effacent après 24 h sans incident.
--
-- Garde anti-crash (leçon prod) : chaque point d'entrée est protégé par pcall
-- et chaque `local` est déclaré AVANT son usage.

local antigrief = {}

-- Journalisation logfmt (statistiques : Loki `| logfmt`) — déclaré AVANT usage.
local botlog = dofile(minetest.get_modpath(minetest.get_current_modname()) .. "/botlog.lua")

-- ---------------------------------------------------------------------------
-- Configuration (tout est surchargeable dans minetest.conf)
-- ---------------------------------------------------------------------------
local function setting_int(name, default)
    local v = tonumber(minetest.settings:get(name))
    return v and math.floor(v) or default
end

local HITS_LIMIT = setting_int("botkopain_grief_hits", 15)            -- tapages
local HITS_WINDOW = setting_int("botkopain_grief_hits_window", 180)   -- secondes
local CHEST_PCT = setting_int("botkopain_grief_chest_pct", 50)        -- % du coffre
local CHEST_WINDOW = setting_int("botkopain_grief_chest_window", 300) -- secondes
local CHEST_MIN_ITEMS = setting_int("botkopain_grief_chest_min", 4)   -- plancher anti-faux-positif
local WARN_EXPIRE = setting_int("botkopain_grief_warn_expire", 86400) -- 24 h sans incident
local BAN_SECONDS = setting_int("botkopain_grief_ban_seconds", 7200) -- 2 h
local PLACED_MAX = 5000                                               -- registre de pose borné
local STORAGE_SAVE_DELAY = 10                                         -- sauvegarde au plus 1/10 s

-- Coffres « communs » : leur propriétaire déclaré ne protège personne.
local IGNORE_OWNERS = {}
for owner in (minetest.settings:get("botkopain_grief_ignore_owners") or ""):gmatch("[^,]+") do
    IGNORE_OWNERS[owner:lower():gsub("^%s+", ""):gsub("%s+$", "")] = true
end

-- ---------------------------------------------------------------------------
-- État persistant (mod_storage — survit aux redémarrages du serveur)
-- ---------------------------------------------------------------------------
local storage = minetest.get_mod_storage()
local offenders = {}   -- joueur -> {warns, last, hits={n, since}, chest=<clé> -> {taken, total, since}}
local placed = {}      -- "x,y,z" -> joueur qui a posé le conteneur
local placed_order = {}
local stats = {incidents = 0, warnings = 0, bans = 0, pardons = 0, violations = 0, takes = 0, by_type = {}}
local storage_dirty = false

local function pos_key(pos)
    return math.floor(pos.x) .. "," .. math.floor(pos.y) .. "," .. math.floor(pos.z)
end

local function save_state()
    if not storage_dirty then
        return
    end
    storage_dirty = false
    storage:set_string("antigrief", minetest.write_json({offenders = offenders, placed = placed, placed_order = placed_order, stats = stats}))
end

local function schedule_save()
    storage_dirty = true
    minetest.after(STORAGE_SAVE_DELAY, save_state)
end

local function load_state()
    local raw = storage:get_string("antigrief")
    if raw == "" then
        return
    end
    local ok, data = pcall(minetest.parse_json, raw)
    if ok and type(data) == "table" then
        offenders = type(data.offenders) == "table" and data.offenders or {}
        placed = type(data.placed) == "table" and data.placed or {}
        placed_order = type(data.placed_order) == "table" and data.placed_order or {}
        if type(data.stats) == "table" then
            stats = data.stats
            stats.by_type = type(stats.by_type) == "table" and stats.by_type or {}
        end
    end
end

-- ---------------------------------------------------------------------------
-- Helpers (déclarés AVANT usage)
-- ---------------------------------------------------------------------------
local function log_event(event, fields)
    botlog.emit("antigrief", event, fields)
end

local function now()
    return os.time()
end

local function player_name_of(obj)
    if obj and obj.is_player and obj:is_player() then
        return obj:get_player_name()
    end
    return nil
end

local function trim(text, max_len)
    return (tostring(text or ""):sub(1, max_len))
end

-- Un conteneur = un nœud dont les métadonnées exposent une liste d'inventaire
local function is_container(pos)
    local meta = minetest.get_meta(pos)
    if not meta then
        return false
    end
    local inv = meta:get_inventory()
    if not inv or not inv.get_lists then
        return false
    end
    local ok, lists = pcall(inv.get_lists, inv)
    if ok and type(lists) == "table" then
        for _name, list in pairs(lists) do
            if type(list) == "table" and #list > 0 then
                return true
            end
        end
    end
    return false
end

local function count_items(pos)
    local meta = minetest.get_meta(pos)
    if not meta then
        return 0
    end
    local inv = meta:get_inventory()
    if not inv or not inv.get_lists then
        return 0
    end
    local ok, lists = pcall(inv.get_lists, inv)
    if not ok or type(lists) ~= "table" then
        return 0
    end
    local total = 0
    for _name, list in pairs(lists) do
        if type(list) == "table" then
            for _i, stack in ipairs(list) do
                if stack and not stack:is_empty() then
                    total = total + stack:get_count()
                end
            end
        end
    end
    return total
end

-- Propriété du coffre — 3 sources EN CASCADE (architecture validée)
local function chest_owner(pos, suspect)
    -- 1) métadonnée owner du coffre (selon les mods de coffre)
    local meta = minetest.get_meta(pos)
    if meta then
        for _, key in ipairs({"owner", "Owner", "placer"}) do
            local value = meta:get_string(key)
            if value and value ~= "" and value ~= suspect then
                return value, "meta"
            end
        end
    end
    -- 2) owner de l'area englobante (mod areas)
    if type(areas) == "table" and areas.getAreasAtPos then
        local ok, list = pcall(areas.getAreasAtPos, areas, pos)
        if ok and type(list) == "table" then
            for _id, entry in pairs(list) do
                if type(entry) == "table" and type(entry.owner) == "string" and entry.owner ~= "" then
                    return entry.owner, "area"
                end
            end
        end
    end
    -- 3) registre de pose des conteneurs
    local placer = placed[pos_key(pos)]
    if placer and placer ~= "" then
        return placer, "pose"
    end
    return nil, nil -- coffre communal : jamais d'incident
end

local function remember_placement(pos, name)
    local key = pos_key(pos)
    if placed[key] == name then
        return
    end
    placed[key] = name
    table.insert(placed_order, key)
    while #placed_order > PLACED_MAX do
        local oldest = table.remove(placed_order, 1)
        placed[oldest] = nil
    end
    schedule_save()
end

-- ---------------------------------------------------------------------------
-- Moteur de sanctions : 2 avertissements, puis ban 2 h (xban2)
-- ---------------------------------------------------------------------------
local function warn_message(name, warns)
    minetest.chat_send_player(name,
        "⚠ Avertissement " .. warns .. "/2 (BotKopain) : merci de respecter les zones protégées "
        .. "et les coffres des autres joueurs. 3e incident = ban de 2 h.")
end

local function incident_impl(name, kind, evidence)
    local rec = offenders[name]
    if type(rec) ~= "table" then
        rec = {warns = 0, last = 0}
        offenders[name] = rec
    end
    if now() - (rec.last or 0) > WARN_EXPIRE then
        rec.warns = 0 -- 24 h sans incident = repart à zéro
    end
    rec.warns = (rec.warns or 0) + 1
    rec.last = now()
    stats.incidents = (stats.incidents or 0) + 1
    stats.by_type[kind] = (stats.by_type[kind] or 0) + 1
    log_event("incident", {player = name, type = kind, evidence = trim(evidence, 160), warn = rec.warns})

    if rec.warns <= 2 then
        stats.warnings = (stats.warnings or 0) + 1
        log_event("warn", {player = name, warn = rec.warns, type = kind})
        warn_message(name, rec.warns)
        schedule_save()
        return
    end

    -- 3e incident : ban de 2 h via xban2 (la gestion des bans reste la sienne)
    rec.warns = 0
    rec.last = now()
    schedule_save()
    local expires = now() + BAN_SECONDS
    local reason = "Griefing (" .. kind .. ") : " .. trim(evidence, 160)
    local banned = false
    if type(xban) == "table" and xban.ban_player then
        local ok, result, err = pcall(xban.ban_player, name, "BotKopain", expires, reason)
        banned = ok and result == true
        if not banned then
            minetest.log("error", "[BotKopain AntiGrief] xban2.ban_player en échec: " .. tostring(err or result))
        end
    end
    stats.bans = (stats.bans or 0) + 1
    log_event("ban", {player = name, duration = BAN_SECONDS, via_xban2 = tostring(banned), type = kind})
    -- Le kick est de toute façon immédiat (xban2 le fait souvent déjà).
    if minetest.get_player_by_name(name) then
        minetest.kick_player(name,
            "🚫 Ban de 2 h (BotKopain) — " .. kind .. ". Les bans sont gérés par xban2 "
            .. "(/xban pour l'historique, /xunban pour un pardon d'urgence).")
    end
end

function antigrief.incident(name, kind, evidence)
    local ok, err = pcall(incident_impl, name, kind, evidence)
    if not ok then
        minetest.log("error", "[BotKopain AntiGrief] Erreur interne (protégée) : " .. tostring(err))
    end
end

-- ---------------------------------------------------------------------------
-- Détection : tapage dans les zones protégées
-- ---------------------------------------------------------------------------
local function note_protected_hit_impl(name, pos)
    local rec = offenders[name]
    if type(rec) ~= "table" then
        rec = {warns = 0, last = 0}
        offenders[name] = rec
    end
    local hits = rec.hits
    if type(hits) ~= "table" or now() - (hits.since or 0) > HITS_WINDOW then
        hits = {n = 0, since = now()}
        rec.hits = hits
    end
    hits.n = hits.n + 1
    stats.violations = (stats.violations or 0) + 1
    log_event("violation", {player = name, pos = pos_key(pos), window_n = hits.n, window_s = HITS_WINDOW})
    if hits.n >= HITS_LIMIT then
        rec.hits = {n = 0, since = now()}
        antigrief.incident(name, "tapage en zone protégée",
            ("%d gestes en %d s autour de (%s)"):format(hits.n, HITS_WINDOW,
                math.floor(pos.x) .. "," .. math.floor(pos.y) .. "," .. math.floor(pos.z)))
    end
end

minetest.register_on_protection_violation(function(pos, name)
    pcall(note_protected_hit_impl, name, pos)
end)

-- ---------------------------------------------------------------------------
-- Détection : vidage des coffres des autres (non protégés)
-- ---------------------------------------------------------------------------
local function note_chest_take_impl(name, pos, count)
    count = tonumber(count) or 0
    if count <= 0 then
        return
    end
    local owner, origin = chest_owner(pos, name)
    if not owner or owner == name or IGNORE_OWNERS[owner:lower()] then
        return -- coffre communal, coffre du joueur, ou coffre explicitement libre
    end
    local key = name .. "|" .. pos_key(pos)
    local rec = offenders[name]
    if type(rec) ~= "table" then
        rec = {warns = 0, last = 0}
        offenders[name] = rec
    end
    local take = rec.chest ~= nil and rec.chest[key] or nil
    if type(take) ~= "table" or now() - (take.since or 0) > CHEST_WINDOW then
        take = {taken = 0, total = 0, since = now()}
    end
    if type(rec.chest) ~= "table" then
        rec.chest = {}
    end
    -- total = contenu restant + ce qui vient d'être pris (photo au 1er prélèvement)
    if take.total == 0 then
        take.total = count_items(pos) + count
    end
    take.taken = take.taken + count
    rec.chest[key] = take
    stats.takes = (stats.takes or 0) + 1
    log_event("take", {player = name, pos = pos_key(pos), owner = owner, source = origin,
        count = count, taken = take.taken, total = take.total})

    if take.total > 0 and take.taken * 100 >= take.total * CHEST_PCT and take.taken >= CHEST_MIN_ITEMS then
        rec.chest[key] = nil
        antigrief.incident(name, "vidage de coffre",
            ("coffre à (%s), propriétaire %s (%s) : %d/%d objets pris en %d s"):format(
                pos_key(pos), owner, origin, take.taken, take.total, CHEST_WINDOW))
    end
end

minetest.register_on_player_inventory_action(function(player, action, inventory, inventory_info)
    pcall(function()
        local name = player_name_of(player)
        if not name or not inventory_info then
            return
        end
        if action ~= "take" and action ~= "move" then
            return -- un « put » (déposer) n'est jamais un vol
        end
        -- Inventaire SOURCE : celui d'où partent les objets (le coffre).
        local source_inv = inventory_info.from_inventory or inventory
        if not source_inv or not source_inv.get_location then
            return
        end
        local ok, loc = pcall(source_inv.get_location, source_inv)
        if not ok or type(loc) ~= "table" or loc.type ~= "node" or type(loc.pos) ~= "table" then
            return -- pas un nœud (inventaire joueur/curseur)
        end
        note_chest_take_impl(name, loc.pos, inventory_info.count)
    end)
end)

-- Registre de pose des conteneurs (3e source de propriété)
minetest.register_on_placenode(function(pos, _newnode, placer)
    pcall(function()
        local name = player_name_of(placer)
        if not name then
            return
        end
        minetest.after(0, function()
            pcall(function()
                if is_container(pos) then
                    remember_placement(pos, name)
                end
            end)
        end)
    end)
end)

-- ---------------------------------------------------------------------------
-- Commandes de gestion (privilège bkadmin) — v1 : cœur uniquement
-- ---------------------------------------------------------------------------
minetest.register_chatcommand("bkgstatus", {
    params = "[joueur]",
    description = "État anti-grief (incidents, avertissements, bans en cours)",
    privs = {bkadmin = true},
    func = function(name, param)
        param = (param or ""):trim()
        if param == "" then
            local lines = {"🛡 Anti-grief : tapage >= " .. HITS_LIMIT .. "/" .. HITS_WINDOW .. "s, coffre >= "
                .. CHEST_PCT .. "%/" .. CHEST_WINDOW .. "s, ban " .. (BAN_SECONDS / 60) .. " min après 2 avertissements"}
            local count = 0
            for player, rec in pairs(offenders) do
                count = count + 1
                table.insert(lines, " - " .. player .. " : " .. tostring(rec.warns or 0) .. " avertissement(s), dernier incident "
                    .. (rec.last and os.date("%c", rec.last) or "aucun"))
            end
            if count == 0 then
                table.insert(lines, "✅ Aucun joueur suivi")
            end
            for line in 1, #lines do
                minetest.chat_send_player(name, lines[line])
            end
            return true
        end
        local rec = offenders[param]
        if not rec then
            return true, param .. " : aucun incident enregistré"
        end
        return true, ("%s : %d avertissement(s), dernier incident %s"):format(
            param, rec.warns or 0, rec.last and os.date("%c", rec.last) or "aucun")
    end,
})

minetest.register_chatcommand("bkgpardon", {
    params = "<joueur>",
    description = "Pardon anti-grief : remise à zéro + levée du ban xban2",
    privs = {bkadmin = true},
    func = function(name, param)
        param = (param or ""):trim()
        if param == "" then
            return false, "Usage: /bkgpardon <joueur>"
        end
        offenders[param] = nil
        schedule_save()
        local unbanned = false
        if type(xban) == "table" and xban.unban_player then
            local ok, result = pcall(xban.unban_player, param, "BotKopain")
            unbanned = ok and result == true
        end
        stats.pardons = (stats.pardons or 0) + 1
        log_event("pardon", {player = param, by = name, xban_unban = tostring(unbanned)})
        return true, ("Pardon accordé à %s (état anti-grief remis à zéro, ban xban2 levé : %s)"):format(
            param, unbanned and "oui" or "aucun ban actif")
    end,
})

-- /bkgstats : agrégats pour les statistiques (mêmes données que les logs logfmt)
minetest.register_chatcommand("bkgstats", {
    params = "",
    description = "Statistiques anti-grief (incidents, avertissements, bans, par type)",
    privs = {bkadmin = true},
    func = function(name, _param)
        local lines = {
            "📊 Anti-grief — statistiques (depuis l'activation, persistantes) :",
            (" incidents : %d | avertissements : %d | bans : %d | pardons : %d"):format(
                stats.incidents or 0, stats.warnings or 0, stats.bans or 0, stats.pardons or 0),
            (" détections : violations=%d prélèvements=%d"):format(stats.violations or 0, stats.takes or 0),
        }
        for kind, count in pairs(stats.by_type or {}) do
            table.insert(lines, (" • %s : %d incident(s)"):format(kind, count))
        end
        local top = {}
        for player, rec in pairs(offenders) do
            table.insert(top, {player = player, warns = rec.warns or 0, last = rec.last or 0})
        end
        table.sort(top, function(a, b)
            return a.last > b.last
        end)
        if #top > 0 then
            table.insert(lines, " joueurs suivis :")
            for i = 1, math.min(#top, 10) do
                table.insert(lines, (" • %s : %d avertissement(s), dernier %s"):format(
                    top[i].player, top[i].warns, top[i].last > 0 and os.date("%c", top[i].last) or "jamais"))
            end
        end
        for i = 1, #lines do
            minetest.chat_send_player(name, lines[i])
        end
        return true
    end,
})

-- Initialisation (dernier : toutes les déclarations ci-dessus existent)
load_state()
log_event("start", {
    hits = HITS_LIMIT,
    hits_window = HITS_WINDOW,
    chest_pct = CHEST_PCT,
    chest_window = CHEST_WINDOW,
    chest_min = CHEST_MIN_ITEMS,
    warn_expire = WARN_EXPIRE,
    ban_seconds = BAN_SECONDS,
    placed_registry = #placed_order,
})

return antigrief
