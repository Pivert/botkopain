-- areas_tools.lua - Actions areas DÉTERMINISTES pour BotKopain (create_area / request_remove_area)
--
-- Le Lua est l'UNIQUE autorité : le service IA ne décide ni du demandeur, ni des
-- coordonnées, ni de l'ownership, ni d'une confirmation. Les champs owner/pos/id
-- renvoyés par le service ne sont JAMAIS crus : tout est relu côté Lua au moment
-- de l'exécution, et le résultat autoritatif est publié en chat par ce module
-- (« Area <id> créée… » / motif de refus) — jamais devancé par le texte LLM.
--
-- Règles (contrat figé) :
--   create_area          : cube 17x17x17 CENTRÉ sur la position Lua COURANTE du
--                          demandeur (relue à l'exécution, entière, limites ±30000),
--                          demandeur = owner, nom "bot-<joueur>-<n>", sans parent.
--                          Refus : joueur déconnecté, quota (3 areas actives max par
--                          joueur), cooldown 30 s par joueur, TOUT chevauchement.
--   request_remove_area  : owner uniquement (areas:isAreaOwner — le check EFFECTIF
--                          du mod, PAS canInteract), refus si l'area a des enfants
--                          (JAMAIS de suppression récursive), puis confirmation
--                          liée joueur+area : code 4 chiffres, expiration 90 s.
--   "oui <code>" / "non" : interceptés DÉTERMINISTEMENT (sans LLM) dans le flux
--                          chat AVANT tout envoi au service ; à la confirmation,
--                          revérification anti-TOCTOU (joueur correspondant, pas
--                          expiré, joueur TOUJOURS connecté, areas:isAreaOwner à
--                          nouveau, area identique) puis areas:remove(id, false).
--
-- Garde anti-crash (leçon prod) : chaque point d'entrée est protégé par pcall
-- (modèle : respond_to_mention dans init.lua) et chaque `local` est déclaré AVANT
-- son usage — un local appelé avant sa déclaration devient un global nil = crash.

local areas_tools = {}

-- ---------------------------------------------------------------------------
-- Constantes
-- ---------------------------------------------------------------------------
local CUBE_HALF = 8             -- 8 + 1 + 8 = 17 par axe (cube 17x17x17 centré)
local WORLD_LIMIT = 30000       -- limites du monde en ±
local MAX_AREAS_PER_PLAYER = 3  -- quota d'areas actives par joueur
local CREATE_COOLDOWN_S = 30    -- cooldown de création par joueur
local CONFIRM_TTL_S = 90        -- durée de vie d'une confirmation de suppression
local SEEN_IDS_MAX = 50         -- ids d'actions déjà traitées gardés en mémoire

-- ---------------------------------------------------------------------------
-- État (volatil : une confirmation ne survit pas à un redémarrage du serveur)
-- ---------------------------------------------------------------------------
local seen_ids = {}         -- set: id d'action -> true (idempotence)
local seen_order = {}       -- FIFO des ids gardés (~50 derniers)
local last_create_at = {}   -- joueur -> os.time() de la dernière création réussie
local pending_removals = {} -- joueur -> {area_id, code, owner, fname, expires}

-- ---------------------------------------------------------------------------
-- Helpers (tous déclarés AVANT les fonctions qui les utilisent)
-- ---------------------------------------------------------------------------

-- Journal d'action horodaté (contrat : demandeur, area, résultat, horodatage)
local function log_action(message)
    minetest.log("action", "[BotKopain Areas] " .. os.date("!%Y-%m-%dT%H:%M:%SZ") .. " " .. message)
end

-- Échappement des caractères magiques Lua pour construire un pattern sûr
local function escape_pattern(s)
    return (tostring(s):gsub("[%^%$%(%)%%%.%[%]%*%+%-%?]", "%%%0"))
end

-- Un entier (les positions doivent être entières, jamais flottantes)
local function is_whole_number(v)
    return type(v) == "number" and v == v and v == math.floor(v)
end

-- Idempotence : un id déjà traité ne déclenche JAMAIS un second effet de bord
local function is_action_seen(id)
    return seen_ids[id] == true
end

local function remember_action_id(id)
    if seen_ids[id] then
        return
    end
    seen_ids[id] = true
    table.insert(seen_order, id)
    while #seen_order > SEEN_IDS_MAX do
        local oldest = table.remove(seen_order, 1)
        seen_ids[oldest] = nil
    end
end

-- Accès défensif à la table interne du mod areas (global `areas` du mod areas)
local function get_areas_table()
    if type(areas) == "table" and type(areas.areas) == "table" then
        return areas.areas
    end
    return nil
end

-- Quota : compter area.owner == joueur dans la table des areas
local function count_owned_areas(areas_tbl, player_name)
    local count = 0
    for _, entry in pairs(areas_tbl) do
        if type(entry) == "table" and entry.owner == player_name then
            count = count + 1
        end
    end
    return count
end

-- Nom généré côté Lua : "bot-<joueur>-<n>" (n = plus grand indice existant + 1)
local function next_bot_index(areas_tbl, player_name)
    local pattern = "^bot%-" .. escape_pattern(player_name) .. "%-(%d+)$"
    local max_n = 0
    for _, entry in pairs(areas_tbl) do
        if type(entry) == "table" and entry.owner == player_name
                and type(entry.name) == "string" then
            local n = tonumber(entry.name:match(pattern))
            if n and n > max_n then
                max_n = n
            end
        end
    end
    return max_n + 1
end

-- Un champ `parent == id` ailleurs dans la table des areas = l'area a des enfants
local function has_child_areas(areas_tbl, id)
    for _, entry in pairs(areas_tbl) do
        if type(entry) == "table" and entry.parent ~= nil
                and tonumber(entry.parent) == id then
            return true
        end
    end
    return false
end

-- Cube 17x17x17 CENTRÉ sur (cx,cy,cz), clampé aux limites du monde
local function build_cube(cx, cy, cz)
    local pos1 = {
        x = math.max(cx - CUBE_HALF, -WORLD_LIMIT),
        y = math.max(cy - CUBE_HALF, -WORLD_LIMIT),
        z = math.max(cz - CUBE_HALF, -WORLD_LIMIT)
    }
    local pos2 = {
        x = math.min(cx + CUBE_HALF, WORLD_LIMIT),
        y = math.min(cy + CUBE_HALF, WORLD_LIMIT),
        z = math.min(cz + CUBE_HALF, WORLD_LIMIT)
    }
    return pos1, pos2
end

local function pos_str(pos)
    return ("(%d,%d,%d)"):format(pos.x, pos.y, pos.z)
end

-- Validation complète d'une création : joueur connecté, position COURANTE entière
-- dans les limites, cooldown, quota, aucun chevauchement.
-- Renvoie {pos1, pos2, name} — ou nil, <motif de refus>.
local function prepare_create(player_name)
    local areas_tbl = get_areas_table()
    if not areas_tbl then
        return nil, "le mod areas n'est pas disponible"
    end

    -- Joueur connecté ?
    local player = minetest.get_player_by_name(player_name)
    if not player then
        return nil, "joueur déconnecté"
    end

    -- Position Lua COURANTE du demandeur (relue à l'exécution, jamais celle du service)
    local pos = player:get_pos()
    if not pos or not pos.x or not pos.y or not pos.z then
        return nil, "position du joueur indisponible"
    end
    local cx, cy, cz = math.floor(pos.x), math.floor(pos.y), math.floor(pos.z)
    if math.abs(cx) > WORLD_LIMIT or math.abs(cy) > WORLD_LIMIT
            or math.abs(cz) > WORLD_LIMIT then
        return nil, "position hors limites du monde (±" .. WORLD_LIMIT .. ")"
    end

    -- Cooldown 30 s par joueur
    local now = os.time()
    local last = last_create_at[player_name]
    if last and (now - last) < CREATE_COOLDOWN_S then
        return nil, ("cooldown de %d s non écoulé (%d s restantes)"):format(
            CREATE_COOLDOWN_S, CREATE_COOLDOWN_S - (now - last))
    end

    -- Quota : 3 areas actives max par joueur
    local owned = count_owned_areas(areas_tbl, player_name)
    if owned >= MAX_AREAS_PER_PLAYER then
        return nil, ("quota atteint (%d areas actives max par joueur, %d détenues)"):format(
            MAX_AREAS_PER_PLAYER, owned)
    end

    -- Cube fixe centré sur la position courante
    local pos1, pos2 = build_cube(cx, cy, cz)

    -- TOUT chevauchement est refusé
    local overlapping = areas:getAreasIntersectingArea(pos1, pos2)
    if type(overlapping) == "table" and next(overlapping) ~= nil then
        return nil, ("chevauchement avec une area existante (id %s)"):format(
            tostring(next(overlapping)))
    end

    return {
        pos1 = pos1,
        pos2 = pos2,
        name = "bot-" .. player_name .. "-" .. next_bot_index(areas_tbl, player_name)
    }
end

-- Anti-TOCTOU : revalider entiers / limites / quota / intersections juste avant
-- areas:add (l'état du monde peut avoir changé depuis la validation initiale).
-- Renvoie nil si tout est bon — ou le motif de refus.
local function revalidate_before_add(player_name, plan)
    if not minetest.get_player_by_name(player_name) then
        return "joueur déconnecté"
    end
    local coords = {
        plan.pos1.x, plan.pos1.y, plan.pos1.z,
        plan.pos2.x, plan.pos2.y, plan.pos2.z
    }
    for _, v in ipairs(coords) do
        if not is_whole_number(v) or math.abs(v) > WORLD_LIMIT then
            return "coordonnées invalides (entiers dans ±" .. WORLD_LIMIT .. " attendus)"
        end
    end
    local areas_tbl = get_areas_table()
    if not areas_tbl then
        return "le mod areas n'est pas disponible"
    end
    if count_owned_areas(areas_tbl, player_name) >= MAX_AREAS_PER_PLAYER then
        return "quota atteint entre-temps (" .. MAX_AREAS_PER_PLAYER
            .. " areas actives max par joueur)"
    end
    local overlapping = areas:getAreasIntersectingArea(plan.pos1, plan.pos2)
    if type(overlapping) == "table" and next(overlapping) ~= nil then
        return "chevauchement apparu entre-temps avec une area existante"
    end
    return nil
end

-- create_area : cube 17x17x17 centré sur le demandeur, demandeur = owner, sans parent
local function do_create(player_name)
    local plan, motif = prepare_create(player_name)
    if not plan then
        log_action(("create_area demandeur=%s resultat=refus (%s)"):format(player_name, motif))
        return "Refus de create_area : " .. motif
    end

    -- Revalidation immédiate avant l'écriture (entiers/limites/quota/intersections)
    local remotive = revalidate_before_add(player_name, plan)
    if remotive then
        log_action(("create_area demandeur=%s resultat=refus (%s)"):format(player_name, remotive))
        return "Refus de create_area : " .. remotive
    end

    local id = areas:add(player_name, plan.name, plan.pos1, plan.pos2, nil)
    if not id then
        log_action(("create_area demandeur=%s nom=%s resultat=refus (areas:add sans id)"):format(
            player_name, plan.name))
        return "Refus de create_area : le mod areas n'a pas créé l'area"
    end

    local ok_save, save_err = pcall(areas.save, areas)
    last_create_at[player_name] = os.time()

    log_action(("create_area demandeur=%s area=%d nom=%s pos1=%s pos2=%s resultat=créée"):format(
        player_name, id, plan.name, pos_str(plan.pos1), pos_str(plan.pos2)))

    local result = ("Area %d créée pour %s (%s, %s -> %s)"):format(
        id, player_name, plan.name, pos_str(plan.pos1), pos_str(plan.pos2))
    if not ok_save then
        minetest.log("error", "[BotKopain Areas] areas:save() en échec: " .. tostring(save_err))
        result = result .. " (sauvegarde en échec — voir logs)"
    end
    return result
end

-- request_remove_area : owner uniquement, refus si enfants, puis confirmation
-- liée joueur + area (code 4 chiffres, expiration 90 s).
local function do_request_remove(player_name, action)
    local area_id = tonumber(action.area_id)
    if not area_id or not is_whole_number(area_id) then
        log_action(("request_remove_area demandeur=%s resultat=refus (area_id invalide)"):format(player_name))
        return "Refus de request_remove_area : area_id invalide"
    end

    local areas_tbl = get_areas_table()
    if not areas_tbl then
        log_action(("request_remove_area demandeur=%s area=%d resultat=refus (mod areas absent)"):format(
            player_name, area_id))
        return "Refus de request_remove_area : le mod areas n'est pas disponible"
    end

    local entry = areas_tbl[area_id]
    if not entry then
        log_action(("request_remove_area demandeur=%s area=%d resultat=refus (area inconnue)"):format(
            player_name, area_id))
        return ("Refus de request_remove_area : area %d inconnue"):format(area_id)
    end

    -- Check EFFECTIF du mod (PAS canInteract)
    local ok_owner, is_owner = pcall(areas.isAreaOwner, areas, area_id, player_name)
    if not ok_owner or not is_owner then
        log_action(("request_remove_area demandeur=%s area=%d resultat=refus (non propriétaire)"):format(
            player_name, area_id))
        return ("Refus de request_remove_area : vous n'êtes pas propriétaire de l'area %d"):format(area_id)
    end

    -- JAMAIS de suppression récursive : refus si l'area a des enfants
    if has_child_areas(areas_tbl, area_id) then
        log_action(("request_remove_area demandeur=%s area=%d resultat=refus (area avec enfants)"):format(
            player_name, area_id))
        return ("Refus de request_remove_area : l'area %d a des enfants, "
            .. "suppression récursive interdite"):format(area_id)
    end

    -- Confirmation liée joueur + area (l'empreinte sert à l'anti-TOCTOU : les ids
    -- areas peuvent être réattribués après un redémarrage du serveur)
    local code = string.format("%d", math.random(1000, 9999))
    pending_removals[player_name] = {
        area_id = area_id,
        code = code,
        owner = entry.owner,
        fname = entry.name,
        expires = os.time() + CONFIRM_TTL_S
    }
    log_action(("request_remove_area demandeur=%s area=%d resultat=confirmation demandée (code %s)"):format(
        player_name, area_id, code))

    return ("Confirme la suppression de l'area %d en tapant : oui %s"):format(area_id, code)
end

-- « oui <code> » : revérification anti-TOCTOU puis suppression NON récursive
local function do_confirm_removal(player_name, code)
    local pending = pending_removals[player_name]
    if not pending then
        return "Aucune suppression en attente de confirmation."
    end

    -- Expiration 90 s
    if os.time() > pending.expires then
        pending_removals[player_name] = nil
        log_action(("confirmation demandeur=%s area=%d resultat=refus (expirée)"):format(
            player_name, pending.area_id))
        return ("Confirmation expirée (%d s) pour l'area %d, suppression annulée."):format(
            CONFIRM_TTL_S, pending.area_id)
    end

    -- Une seule tentative : un code faux annule la confirmation (anti brute-force)
    if tostring(code) ~= pending.code then
        pending_removals[player_name] = nil
        log_action(("confirmation demandeur=%s area=%d resultat=refus (code incorrect)"):format(
            player_name, pending.area_id))
        return "Code de confirmation incorrect, confirmation annulée."
    end

    -- Anti-TOCTOU : le joueur est TOUJOURS connecté
    -- (la clé de pending_removals garantit déjà « joueur correspondant » :
    --  le nom vient du callback Luanti, jamais du texte)
    if not minetest.get_player_by_name(player_name) then
        pending_removals[player_name] = nil
        log_action(("confirmation demandeur=%s area=%d resultat=refus (joueur déconnecté)"):format(
            player_name, pending.area_id))
        return "Joueur déconnecté, suppression annulée."
    end

    local areas_tbl = get_areas_table()
    if not areas_tbl then
        pending_removals[player_name] = nil
        return "Le mod areas n'est pas disponible, suppression annulée."
    end

    -- Area identique (anti-TOCTOU : un id peut avoir été réattribué entre-temps)
    local area_id = pending.area_id
    local entry = areas_tbl[area_id]
    if not entry or entry.owner ~= pending.owner or entry.name ~= pending.fname then
        pending_removals[player_name] = nil
        log_action(("confirmation demandeur=%s area=%d resultat=refus (area changée)"):format(
            player_name, area_id))
        return ("L'area %d a changé ou n'existe plus, suppression annulée."):format(area_id)
    end

    -- Ownership revérifié À NOUVEAU (anti-TOCTOU)
    local ok_owner, is_owner = pcall(areas.isAreaOwner, areas, area_id, player_name)
    if not ok_owner or not is_owner then
        pending_removals[player_name] = nil
        log_action(("confirmation demandeur=%s area=%d resultat=refus (non propriétaire)"):format(
            player_name, area_id))
        return ("Vous n'êtes plus propriétaire de l'area %d, suppression annulée."):format(area_id)
    end

    -- Jamais de suppression récursive, même si un enfant est apparu entre-temps
    if has_child_areas(areas_tbl, area_id) then
        pending_removals[player_name] = nil
        log_action(("confirmation demandeur=%s area=%d resultat=refus (area avec enfants)"):format(
            player_name, area_id))
        return ("L'area %d a désormais des enfants, suppression récursive interdite."):format(area_id)
    end

    pending_removals[player_name] = nil

    -- Suppression NON récursive (areas:remove(id, false))
    areas:remove(area_id, false)
    local ok_save, save_err = pcall(areas.save, areas)
    log_action(("remove_area demandeur=%s area=%d resultat=supprimée"):format(player_name, area_id))

    local result = ("Area %d supprimée."):format(area_id)
    if not ok_save then
        minetest.log("error", "[BotKopain Areas] areas:save() en échec: " .. tostring(save_err))
        result = result .. " (sauvegarde en échec — voir logs)"
    end
    return result
end

-- « non » : annulation de la confirmation
local function do_cancel_removal(player_name)
    local pending = pending_removals[player_name]
    if not pending then
        return "Aucune confirmation de suppression en cours."
    end
    pending_removals[player_name] = nil
    log_action(("annulation demandeur=%s area=%d resultat=annulée"):format(
        player_name, pending.area_id))
    return ("Suppression de l'area %d annulée."):format(pending.area_id)
end

-- ---------------------------------------------------------------------------
-- Points d'entrée publics (protégés par pcall, modèle respond_to_mention)
-- ---------------------------------------------------------------------------

local function execute_action_impl(player_name, action)
    if type(action) ~= "table" or type(action.id) ~= "string" or action.id == ""
            or type(action.type) ~= "string" then
        log_action(("action demandeur=%s resultat=refus (action invalide)"):format(player_name))
        return "Refus d'action : action invalide (id et type requis)"
    end

    -- Idempotence grâce au champ `id` (~50 derniers ids gardés)
    if is_action_seen(action.id) then
        log_action(("action id=%s demandeur=%s resultat=ignorée (déjà traitée)"):format(
            action.id, player_name))
        return ("Action %s déjà traitée, ignorée."):format(action.id)
    end
    remember_action_id(action.id)

    if action.type == "create_area" then
        return do_create(player_name)
    elseif action.type == "request_remove_area" then
        return do_request_remove(player_name, action)
    end

    log_action(("action id=%s demandeur=%s resultat=refus (type inconnu %s)"):format(
        action.id, player_name, tostring(action.type)))
    return ("Refus d'action : type inconnu (%s)"):format(tostring(action.type))
end

-- Exécute l'action (max 1 par réponse, déjà filtrée par ai_client) et renvoie le
-- message autoritatif à publier en chat (succès ou motif de refus).
function areas_tools.execute_action(player_name, action)
    local ok, message = pcall(execute_action_impl, player_name, action)
    if not ok then
        minetest.log("error", "[BotKopain Areas] Erreur interne (protégée) : " .. tostring(message))
        log_action(("action demandeur=%s resultat=erreur interne"):format(tostring(player_name)))
        return "Je n'ai pas pu exécuter cette action (erreur interne)."
    end
    return message
end

local function intercept_impl(name, message)
    if type(message) ~= "string" then
        return false
    end
    -- Le protocole de confirmation n'existe QUE s'il y a une suppression en
    -- attente pour CE joueur : sinon « oui », « non », « oui 1234 » sont des
    -- messages conversationnels et doivent atteindre le service normalement.
    if not pending_removals[name] then
        return false
    end
    -- « oui <code> » : confirmation à 4 chiffres (jamais transmise au service)
    local code = message:match("^%s*[Oo][Uu][Ii]%s+(%d%d%d%d)%s*$")
    if code then
        return true, do_confirm_removal(name, code)
    end
    -- « non » : annulation de la confirmation (jamais transmis au service)
    if message:match("^%s*[Nn][Oo][Nn]%s*$") then
        return true, do_cancel_removal(name)
    end
    return false
end

-- Interception DÉTERMINISTE (sans LLM) du protocole de confirmation, à appeler
-- dans le flux chat AVANT tout envoi au service IA.
-- Renvoie handled, message — si handled, le message ne doit PAS atteindre le service.
function areas_tools.intercept_confirmation(name, message)
    local ok, handled, result = pcall(intercept_impl, name, message)
    if not ok then
        minetest.log("error", "[BotKopain Areas] Erreur interne (protégée) : " .. tostring(handled))
        return true, "Erreur interne lors du traitement de la confirmation."
    end
    return handled, result
end

return areas_tools
