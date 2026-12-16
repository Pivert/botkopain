-- ai_client.lua - Client HTTP du service IA BotKopain (botkopain-rag : RAG + LLM)
-- Remplace l'ancienne intégration EdenAI (AskYoDa supprimé, cf. debug.txt : HTTP 410).
-- Contrat : POST /v1/chat {request_id, session_id, player_name, query, detail,
--                         authenticated_speaker, online_players_snapshot}
--          -> {request_id, result, status, session_reset, meta, actions}
--
-- Le Lua est l'UNIQUE autorité : authenticated_speaker vient du callback Luanti
-- (jamais du texte), la position est relue ici (math.floor de get_pos()), et
-- is_bkadmin vient du privilège RÉEL bkadmin. `actions` (max 1 par réponse) est
-- renvoyée au callback pour exécution DÉTERMINISTE dans areas_tools.lua.

local ai = {}

-- API HTTP - définie depuis init.lua
local http_api = nil

-- Mode debug
local debug_mode = false

-- Configuration (minetest.conf)
local SERVICE_URL = (minetest.settings:get("botkopain_ai_url") or "http://127.0.0.1:5001"):gsub("/+$", "")
local REQUEST_TIMEOUT = tonumber(minetest.settings:get("botkopain_ai_timeout")) or 45
local SESSION_PREFIX = minetest.settings:get("botkopain_session_prefix") or ""

-- Message affiché si le service est injoignable (le mod reste jouable sans IA)
local FALLBACK_MSG = "Je suis momentanément indisponible, réessaie dans un instant."

-- Fonction pour log en mode debug
local function debug_log(message)
    if debug_mode then
        minetest.log("action", "[BotKopain DEBUG] " .. message)
    end
end

-- Fonction pour activer/désactiver le debug
function ai.set_debug_mode(enabled)
    debug_mode = enabled
    minetest.log("action", "[BotKopain] Mode debug " .. (enabled and "ACTIVÉ" or "DÉSACTIVÉ"))
end

-- Fonction pour définir l'API HTTP depuis init.lua
function ai.set_http_api(api)
    http_api = api
end

-- Fonction pour obtenir l'API HTTP (pour les tests)
function ai.get_http_api()
    return http_api
end

function ai.get_service_url()
    return SERVICE_URL
end

-- Identifiant de session : <monde>:<joueur> (privé) ou <monde>:public (fil de salon).
-- En multi-joueurs, les mentions bk: partagent un fil unique ; /bk reste personnel.
-- (les historiques vivent côté service, avec TTL ; le préfixe évite les collisions local/prod)
function ai.get_session_id(player_name, is_public)
    local prefix = SESSION_PREFIX
    if prefix == "" then
        -- Nom du monde = dossier du monde (get_worldpath existe partout ;
        -- get_worldname n'existe PAS dans l'API Luanti). Repli : "local".
        local worldpath = ""
        if minetest.get_worldpath then
            worldpath = minetest.get_worldpath() or ""
        end
        prefix = worldpath:match("([^/\\]+)$") or "local"
        prefix = prefix:lower():gsub("[^%w%-_ ]", ""):gsub("%s+", "-"):gsub("-+", "-")
        if prefix == "" then
            prefix = "local"
        end
    end
    if is_public then
        return prefix .. ":public"
    end
    return prefix .. ":" .. player_name
end

-- Demande-t-on une réponse longue/détaillée ? (uniquement les demandes explicites)
local DETAIL_KEYWORDS = {
    "explique", "explique-moi", "détaille", "détails", "en détail", "plus d'info", "plus d'infos",
    "détaillé", "détaillée", "complètement", "totalement", "explication", "décrire", "description",
    "précise", "précisions", "en profondeur"
}

function ai.wants_detail(message)
    local lower = (message or ""):lower()
    for _, keyword in ipairs(DETAIL_KEYWORDS) do
        if lower:find(keyword, 1, true) then
            return true
        end
    end
    return false
end

-- Nettoyage final : une seule ligne, jamais de \n dans le chat
local function to_single_line(text)
    text = (text or ""):gsub("[\n\r]", " ")
    text = text:gsub("%s+", " ")
    return (text:gsub("^%s+", ""):gsub("%s+$", ""))
end

-- ---------------------------------------------------------------------------
-- Contexte joueur du contrat /v1/chat — construit CÔTE LUA, seule autorité :
-- le demandeur est le joueur fourni par le callback Luanti (jamais le texte),
-- la position est math.floor(get_pos()) relue à l'envoi, et is_bkadmin vient
-- du privilège réel bkadmin (jamais inféré côté service).
-- ---------------------------------------------------------------------------

local function build_position(pos)
    return {
        math.floor(pos.x),
        math.floor(pos.y),
        math.floor(pos.z)
    }
end

local function build_authenticated_speaker(player_name)
    local player = minetest.get_player_by_name(player_name)
    local position = {0, 0, 0}
    if player then
        local pos = player:get_pos()
        if pos and pos.x and pos.y and pos.z then
            position = build_position(pos)
        end
    end
    local ok_priv, has_priv = pcall(minetest.check_player_privs, player_name, {bkadmin = true})
    local is_bkadmin = (ok_priv and has_priv) and true or false
    return {
        name = player_name,
        position = position,
        is_bkadmin = is_bkadmin
    }
end

local function build_online_players_snapshot(speaker_name)
    local players = {}
    for _, player in ipairs(minetest.get_connected_players()) do
        local pname = player:get_player_name()
        local position = {0, 0, 0}
        local pos = player:get_pos()
        if pos and pos.x and pos.y and pos.z then
            position = build_position(pos)
        end
        table.insert(players, {
            name = pname,
            position = position,
            role = (pname == speaker_name) and "SPEAKER" or "OTHER"
        })
    end
    return {
        at = os.date("!%Y-%m-%dT%H:%M:%SZ"),
        players = players
    }
end

-- Une seule action au maximum par réponse (contrat) : au-delà, la première est
-- conservée, l'excédent est ignoré + journalisé. Une action mal formée est
-- écartée (jamais exécutée sur la seule foi du service).
local function extract_single_action(actions)
    if actions == nil then
        return nil
    end
    if type(actions) ~= "table" then
        minetest.log("warning", "[BotKopain] 'actions' invalide dans la réponse du service IA")
        return nil
    end
    if #actions > 1 then
        minetest.log("warning", "[BotKopain] " .. #actions ..
            " actions reçues (max 1 autorisé) - seule la première sera exécutée")
    end
    local action = actions[1]
    if action == nil then
        return nil
    end
    if type(action) ~= "table" or type(action.id) ~= "string" or action.id == ""
            or type(action.type) ~= "string" then
        minetest.log("warning", "[BotKopain] Action invalide écartée dans la réponse du service IA")
        return nil
    end
    return action
end

-- ---------------------------------------------------------------------------
-- Registre d'authentification Luanti : dernière connexion AUTORITATIVE.
-- Loki ne garde que ~30 jours de journaux ; pour un joueur absent depuis des
-- mois, l'outil last_login du service ne trouvait « aucune trace ». Le jeu
-- expose la même donnée que /last-login via core.get_auth_handler().get_auth()
-- (champ last_login, epoch). On envoie au service les entrées des joueurs
-- mentionnés dans le message (et vus récemment, pour les relances).
-- ---------------------------------------------------------------------------
local AUTH_INDEX_TTL = 300
local AUTH_RECENT_TTL = 1800
local AUTH_LOOKUPS_MAX = 16
local auth_index_cache = { at = 0, map = {} }
local auth_recent = {}

local function get_auth_name_index()
    local now = os.time()
    if now - auth_index_cache.at < AUTH_INDEX_TTL and next(auth_index_cache.map) ~= nil then
        return auth_index_cache.map
    end
    local map = {}
    pcall(function()
        local handler = minetest.get_auth_handler()
        if type(handler) ~= "table" or type(handler.iterate) ~= "function" then
            return
        end
        local iter, state, ctrl = handler.iterate()
        if type(iter) ~= "function" then
            return
        end
        for name in iter, state, ctrl do
            if type(name) == "string" and #name >= 1 and #name <= 32 then
                map[name:lower()] = name
            end
        end
    end)
    auth_index_cache = { at = now, map = map }
    return map
end

local function get_auth_last_login(canonical_name)
    local ts = nil
    pcall(function()
        local handler = minetest.get_auth_handler()
        if type(handler) ~= "table" or type(handler.get_auth) ~= "function" then
            return
        end
        local entry = handler.get_auth(canonical_name)
        if type(entry) == "table" and type(entry.last_login) == "number" then
            ts = entry.last_login
        end
    end)
    return ts
end

local function build_auth_last_logins(message, room_messages, speaker_name)
    local index = get_auth_name_index()
    local now = os.time()
    local ordered = {}
    local seen = {}

    local function add_name(name)
        if type(name) == "string" and not seen[name] then
            seen[name] = true
            table.insert(ordered, name)
        end
    end

    local function scan(text)
        if type(text) ~= "string" then
            return
        end
        for token in text:gmatch("[%w_%-]+") do
            local canon = index[token:lower()]
            if canon then
                add_name(canon)
            end
        end
    end

    scan(message)
    if type(room_messages) == "table" then
        for _, text in ipairs(room_messages) do
            scan(text)
        end
    end
    -- Noms vus récemment (relances « et elle ? »), expirés après 30 min.
    for name, at in pairs(auth_recent) do
        if now - at <= AUTH_RECENT_TTL then
            add_name(name)
        else
            auth_recent[name] = nil
        end
    end
    if type(speaker_name) == "string" then
        add_name(index[speaker_name:lower()] or speaker_name)
    end

    local result = {}
    local count = 0
    for _, name in ipairs(ordered) do
        if count >= AUTH_LOOKUPS_MAX then
            break
        end
        local ts = get_auth_last_login(name)
        if ts ~= nil then
            result[name] = ts
            count = count + 1
            auth_recent[name] = now
        end
    end
    if next(result) == nil then
        return nil
    end
    return result
end

-- Appel principal : interroge le service IA et rappelle callback(reply_text, action)
-- où action (facultative, max 1 par réponse) est à exécuter DÉTERMINISTEMENT via
-- areas_tools AVANT de publier reply_text (le résultat Lua ne doit jamais être
-- devancé par le texte LLM).
-- opts.is_public = true  → fil de salon partagé (monde:public)
-- opts.room_messages     → ambiance du salon observée depuis la dernière réponse
function ai.ask(player_name, message, detail, callback, opts)
    if not http_api then
        minetest.log("error", "[BotKopain] API HTTP non disponible - ajoutez 'secure.http_mods = botkopain' dans minetest.conf")
        local ok_call, err = pcall(callback, "Erreur: API HTTP non disponible")
        if not ok_call then
            minetest.log("error", "[BotKopain] Error calling callback: " .. tostring(err))
        end
        return
    end

    opts = opts or {}
    if detail == nil then
        detail = ai.wants_detail(message)
    end

    -- Contexte joueur : construit ici (seule autorité), protégé par pcall
    local ok_ctx, speaker, snapshot = pcall(function()
        return build_authenticated_speaker(player_name),
               build_online_players_snapshot(player_name)
    end)
    if not ok_ctx then
        minetest.log("error", "[BotKopain] Contexte joueur indisponible: " .. tostring(speaker))
        local ok_call, err = pcall(callback, FALLBACK_MSG)
        if not ok_call then
            minetest.log("error", "[BotKopain] Error calling callback: " .. tostring(err))
        end
        return
    end

    local payload = {
        request_id = tostring(os.time()) .. "-" .. tostring(math.random(1000, 9999)),
        session_id = ai.get_session_id(player_name, opts.is_public),
        player_name = player_name,
        query = (message or ""):sub(1, 500),
        detail = detail and true or false,
        authenticated_speaker = speaker,
        online_players_snapshot = snapshot
    }
    if opts.room_messages and #opts.room_messages > 0 then
        payload.room_messages = opts.room_messages
    end
    -- Registre d'authentification (dernière connexion autoritative, tous âges).
    local ok_auth, auth_logins = pcall(
        build_auth_last_logins, message, opts.room_messages, player_name
    )
    if ok_auth and type(auth_logins) == "table" then
        payload.auth_last_logins = auth_logins
    end
    local json_data = minetest.write_json(payload)
    debug_log("POST " .. SERVICE_URL .. "/v1/chat " .. json_data)

    http_api.fetch({
        url = SERVICE_URL .. "/v1/chat",
        method = "POST",
        data = json_data,
        extra_headers = {
            "Content-Type: application/json",
            "Accept: application/json"
        },
        timeout = REQUEST_TIMEOUT
    }, function(result)
        local reply = FALLBACK_MSG
        local action = nil

        if result and result.succeeded and result.code == 200 and result.data then
            local ok, response = pcall(minetest.parse_json, result.data)
            if ok and type(response) == "table" then
                action = extract_single_action(response.actions)
                if type(response.result) == "string" and response.result ~= "" then
                    reply = tostring(response.result)
                    debug_log("Réponse service IA (status=" .. tostring(response.status) .. ")")
                elseif action then
                    -- Tour « action seule » : seul le résultat Lua sera publié
                    reply = ""
                else
                    minetest.log("warning", "[BotKopain] Réponse invalide du service IA")
                end
            else
                minetest.log("warning", "[BotKopain] Réponse invalide du service IA")
            end
        else
            minetest.log("warning", "[BotKopain] Service IA indisponible: code=" ..
                tostring(result and result.code) .. " erreur=" .. tostring(result and result.error))
        end

        reply = to_single_line(reply)
        local ok_call, err = pcall(callback, reply, action)
        if not ok_call then
            minetest.log("error", "[BotKopain] Error calling callback: " .. tostring(err))
        end
    end)
end

-- Efface l'historique de conversation d'un joueur côté service
function ai.clear_session(player_name, callback)
    callback = callback or function() end
    if not http_api then
        callback(false)
        return
    end
    http_api.fetch({
        url = SERVICE_URL .. "/v1/session/reset",
        method = "POST",
        data = minetest.write_json({session_id = ai.get_session_id(player_name)}),
        extra_headers = {"Content-Type: application/json"},
        timeout = 5
    }, function(result)
        callback(result and result.succeeded and result.code == 200)
    end)
end

-- État du service pour /bkstatus : callback(lignes_texte)
function ai.fetch_status(callback)
    if not http_api then
        callback("❌ Service IA: API HTTP indisponible")
        return
    end
    http_api.fetch({
        url = SERVICE_URL .. "/status",
        method = "GET",
        timeout = 5
    }, function(result)
        local lines = {}
        if result and result.succeeded and result.code == 200 and result.data then
            local ok, status = pcall(minetest.parse_json, result.data)
            if ok and type(status) == "table" then
                table.insert(lines, "✅ Service IA: en ligne (" .. SERVICE_URL .. ")")
                table.insert(lines, "ℹ️  Version: " .. tostring(status.version or "?"))
                local corpus = status.corpus or {}
                table.insert(lines, "📚 Corpus: " .. tostring(corpus.documents or "?") .. " documents, " ..
                    tostring(corpus.chunks or "?") .. " extraits")
                local llm = status.llm or {}
                table.insert(lines, "🧠 LLM: " .. tostring(llm.model or "?") .. (llm.reachable and " ✅" or " ❌ hors ligne"))
                local sessions = status.sessions or {}
                table.insert(lines, "💬 Sessions actives: " .. tostring(sessions.active or 0))
            else
                table.insert(lines, "❌ Service IA: réponse illisible")
            end
        else
            table.insert(lines, "❌ Service IA: hors ligne (" .. SERVICE_URL .. ")")
            table.insert(lines, "🔧 Démarrez service/botkopain-rag (docker compose up -d)")
        end
        callback(table.concat(lines, "\n"))
    end)
end

-- Récupère les trous de connaissances (admin) — callback(lignes_texte)
function ai.fetch_missing(callback)
    if not http_api then
        callback("❌ Service IA: API HTTP indisponible")
        return
    end
    http_api.fetch({
        url = SERVICE_URL .. "/v1/missing",
        method = "GET",
        timeout = 8
    }, function(result)
        local lines = {}
        if result and result.succeeded and result.code == 200 and result.data then
            local ok, body = pcall(minetest.parse_json, result.data)
            if ok and type(body) == "table" and type(body.missing) == "table" then
                if #body.missing == 0 then
                    table.insert(lines, "✅ Aucun trou de connaissance signalé")
                else
                    table.insert(lines, "📚 Trous de connaissances (" .. #body.missing .. ") :")
                    for i, item in ipairs(body.missing) do
                        table.insert(lines, string.format(" %d. [%dx] %s (%s)",
                            i, item.count or 1, (item.question or "?"):sub(1, 80), item.reason or "?"))
                    end
                    table.insert(lines, "💡 Complétez avec /bkremember <texte|url>")
                end
            else
                table.insert(lines, "❌ Réponse illisible du service")
            end
        else
            table.insert(lines, "❌ Service IA injoignable")
        end
        callback(table.concat(lines, "\n"))
    end)
end

-- Ajoute une connaissance au vol (admin) : texte ou URL à compiler
function ai.add_knowledge(author, payload, callback)
    if not http_api then
        callback(false, "API HTTP indisponible")
        return
    end
    payload.author = author
    http_api.fetch({
        url = SERVICE_URL .. "/v1/knowledge",
        method = "POST",
        data = minetest.write_json(payload),
        extra_headers = {"Content-Type: application/json"},
        timeout = 20
    }, function(result)
        if result and result.succeeded and result.code == 200 and result.data then
            local ok, body = pcall(minetest.parse_json, result.data)
            if ok and type(body) == "table" and body.status == "ok" then
                if body.compiled then
                    callback(true, string.format("Page compilée : %s (%d caractères)",
                        tostring(body.compiled.title), tonumber(body.compiled.chars) or 0))
                else
                    callback(true, "Connaissance enregistrée (" .. tostring(body.chars or "?") .. " caractères)")
                end
                return
            end
        end
        local detail = ""
        if result and result.data then
            local ok, body = pcall(minetest.parse_json, result.data)
            if ok and type(body) == "table" and body.detail then
                detail = " - " .. tostring(body.detail)
            end
        end
        callback(false, "Échec de l'enregistrement" .. detail)
    end)
end

-- Récupère les messages en attente du joueur (livraison à la connexion)
function ai.claim_messages(player_name, callback)
    if not http_api then
        callback({})
        return
    end
    http_api.fetch({
        url = SERVICE_URL .. "/v1/messages/claim",
        method = "POST",
        data = minetest.write_json({player = player_name}),
        extra_headers = {"Content-Type: application/json"},
        timeout = 8
    }, function(result)
        local messages = {}
        if result and result.succeeded and result.code == 200 and result.data then
            local ok, body = pcall(minetest.parse_json, result.data)
            if ok and type(body) == "table" and type(body.messages) == "table" then
                messages = body.messages
            end
        end
        callback(messages)
    end)
end

return ai
