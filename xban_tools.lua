-- xban_tools.lua — actions xban2 du bot BotKopain (ban / unban / statut).
--
-- RÉSERVÉ bkadmin, exécuté UNIQUEMENT ici côté jeu : le service IA ne fait que
-- transmettre l'action (champ `actions`) ; le privilège est RE-VÉRIFIÉ ici
-- (défense en profondeur — jamais de confiance aveugle envers le service), la
-- cible est validée, et le bot lui-même ne peut jamais être banni par ce canal.
-- Les annonces ne contiennent JAMAIS d'adresse IP (le statut xban2 en expose,
-- elles sont volontairement omises).
--
-- Mêmes gardes que areas_tools : pcall autour de l'implémentation, idempotence
-- par champ `id` (~50 derniers ids), refus explicite en cas d'action invalide.

local xban_tools = {}

local HANDLED = {
    ban_player = true,
    unban_player = true,
    ban_status = true,
}

-- Le bot ne se bannit jamais (il ne pourrait pas se débannir seul).
local BOT_NAMES = {
    botkopain = true,
    kopain = true,
    bk = true,
}

local seen_ids = {}
local seen_order = {}

local function log_action(message)
    minetest.log("action", "[BotKopain Xban] " .. tostring(message))
end

local function remember_action_id(id)
    if #seen_order >= 50 then
        seen_ids[table.remove(seen_order, 1)] = nil
    end
    seen_ids[id] = true
    table.insert(seen_order, id)
end

local function is_action_seen(id)
    return seen_ids[id] == true
end

local function valid_target_name(name)
    return type(name) == "string"
        and #name <= 32
        and name:match("^[A-Za-z0-9_%-]+$") ~= nil
end

local function clean_reason(raw)
    local text = tostring(raw or "")
    text = text:gsub("[%z\1-\31]", " ")
    text = text:gsub("%s+", " "):trim()
    if text == "" then
        return "non précisée"
    end
    return text:sub(1, 200)
end

function xban_tools.handles(action_type)
    return type(action_type) == "string" and HANDLED[action_type] == true
end

local function execute_action_impl(player_name, action)
    if type(action) ~= "table" or type(action.id) ~= "string" or action.id == ""
            or type(action.type) ~= "string" then
        log_action(("action demandeur=%s resultat=refus (action invalide)"):format(player_name))
        return "Refus d'action : action invalide (id et type requis)"
    end

    -- Idempotence grâce au champ `id`
    if is_action_seen(action.id) then
        log_action(("action id=%s demandeur=%s resultat=ignorée (déjà traitée)"):format(
            action.id, player_name))
        return ("Action %s déjà traitée, ignorée."):format(action.id)
    end
    remember_action_id(action.id)

    -- Re-vérification du privilège CÔTÉ JEU : le service a déjà gated, on ne
    -- lui fait pourtant jamais confiance sur ce point.
    local ok_priv, has_priv = pcall(minetest.check_player_privs, player_name, { bkadmin = true })
    if not ok_priv or not has_priv then
        log_action(("action %s demandeur=%s resultat=refus (bkadmin manquant)"):format(
            action.type, player_name))
        return ("Refus : %s via BotKopain exige le privilège bkadmin."):format(action.type)
    end

    -- xban2 doit être chargé (optional_depends) pour que ces actions existent.
    if rawget(_G, "xban") == nil then
        log_action(("action %s demandeur=%s resultat=refus (xban2 absent)"):format(
            action.type, player_name))
        return "Refus d'action : le mod xban2 n'est pas chargé sur ce serveur."
    end

    local target = action.target
    if not valid_target_name(target) then
        log_action(("action %s demandeur=%s resultat=refus (cible invalide)"):format(
            action.type, player_name))
        return "Refus d'action : cible invalide (nom de joueur requis)."
    end
    if BOT_NAMES[target:lower()] then
        log_action(("action %s demandeur=%s resultat=refus (cible = le bot)"):format(
            action.type, player_name))
        return "Refus d'action : je ne me bannis pas moi-même."
    end

    local source = "BotKopain:" .. player_name

    if action.type == "ban_player" then
        local reason = clean_reason(action.reason)
        local ok, err = xban.ban_player(target, source, nil, reason)
        log_action(("action ban_player demandeur=%s cible=%s resultat=%s"):format(
            player_name, target, ok and "banni" or ("échec: " .. tostring(err))))
        if ok then
            return ("%s a été banni (via BotKopain, xban2). Raison : %s"):format(target, reason)
        end
        return ("Le bannissement de %s a échoué : %s"):format(target, tostring(err or "raison inconnue"))

    elseif action.type == "unban_player" then
        local ok, err = xban.unban_player(target, source)
        log_action(("action unban_player demandeur=%s cible=%s resultat=%s"):format(
            player_name, target, ok and "débanni" or ("échec: " .. tostring(err))))
        if ok then
            return ("%s a été débanni (via BotKopain, xban2)."):format(target)
        end
        return ("Le débannissement de %s a échoué : %s"):format(target, tostring(err or "raison inconnue"))

    elseif action.type == "ban_status" then
        local ip_names, banned, last_record = xban.get_info(target)
        log_action(("action ban_status demandeur=%s cible=%s banni=%s"):format(
            player_name, target, tostring(banned)))
        if ip_names == nil and not banned then
            return ("Aucune entrée xban2 pour %s (jamais vu sur ce serveur)."):format(target)
        end
        if banned then
            local reason = "non précisée"
            local since = ""
            if type(last_record) == "table" then
                if last_record.reason and last_record.reason ~= "" then
                    reason = tostring(last_record.reason):sub(1, 200)
                end
                if type(last_record.date) == "number" then
                    since = " depuis le " .. os.date("%Y-%m-%d %H:%M", last_record.date)
                end
            end
            -- Volontairement AUCUNE IP ici, même pour un admin : le statut
            -- annoncé passe par le chat, où personne ne doit lire d'adresses.
            return ("%s est banni%s (xban2). Raison : %s"):format(target, since, reason)
        end
        return ("%s n'est pas banni (xban2)."):format(target)
    end

    log_action(("action demandeur=%s resultat=refus (type inconnu : %s)"):format(
        player_name, tostring(action.type)))
    return ("Refus d'action : type inconnu (%s)"):format(tostring(action.type))
end

function xban_tools.execute_action(player_name, action)
    local ok, message = pcall(execute_action_impl, player_name, action)
    if not ok then
        minetest.log("error", "[BotKopain Xban] Erreur interne (protégée) : " .. tostring(message))
        log_action(("action demandeur=%s resultat=erreur interne"):format(tostring(player_name)))
        return "Je n'ai pas pu exécuter cette action (erreur interne)."
    end
    return message
end

return xban_tools
