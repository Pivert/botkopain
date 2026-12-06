-- ai_client.lua - Client HTTP du service IA BotKopain (botkopain-rag : RAG + LLM)
-- Remplace l'ancienne intégration EdenAI (AskYoDa supprimé, cf. debug.txt : HTTP 410).
-- Contrat : POST /v1/chat {request_id, session_id, player_name, query, detail}
--          -> {request_id, result, status, session_reset, meta}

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

-- Appel principal : interroge le service IA et rappelle callback(reply_text)
-- opts.is_public = true  → fil de salon partagé (monde:public)
-- opts.room_messages     → ambiance du salon observée depuis la dernière réponse
function ai.ask(player_name, message, detail, callback, opts)
    if not http_api then
        minetest.log("error", "[BotKopain] API HTTP non disponible - ajoutez 'secure.http_mods = botkopain' dans minetest.conf")
        callback("Erreur: API HTTP non disponible")
        return
    end

    opts = opts or {}
    if detail == nil then
        detail = ai.wants_detail(message)
    end

    local payload = {
        request_id = tostring(os.time()) .. "-" .. tostring(math.random(1000, 9999)),
        session_id = ai.get_session_id(player_name, opts.is_public),
        player_name = player_name,
        query = (message or ""):sub(1, 500),
        detail = detail and true or false
    }
    if opts.room_messages and #opts.room_messages > 0 then
        payload.room_messages = opts.room_messages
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

        if result and result.succeeded and result.code == 200 and result.data then
            local ok, response = pcall(minetest.parse_json, result.data)
            if ok and type(response) == "table" and response.result and response.result ~= "" then
                reply = tostring(response.result)
                debug_log("Réponse service IA (status=" .. tostring(response.status) .. ")")
            else
                minetest.log("warning", "[BotKopain] Réponse invalide du service IA")
            end
        else
            minetest.log("warning", "[BotKopain] Service IA indisponible: code=" ..
                tostring(result and result.code) .. " erreur=" .. tostring(result and result.error))
        end

        reply = to_single_line(reply)
        local ok_call, err = pcall(callback, reply)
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

return ai
