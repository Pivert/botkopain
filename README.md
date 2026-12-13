# BotKopain - Bot joueur francophone pour Luanti

BotKopain est un bot joueur intelligent pour le serveur "Un Monde Merveilleux" de Luanti (ex-Minetest). Il répond en français de façon contextualisée grâce à un **service IA local `botkopain-rag`** (RAG sur la documentation du serveur + inférence LLM), et inclut un service de recherche des coordonnées de mort des joueurs.

> **Version 3.0 - Service IA local `botkopain-rag`**
> - ✅ Remplacement d'EdenAI/AskYoDa (service cloud supprimé, HTTP 410)
> - ✅ RAG local SQLite FTS5 sur `BotKopain_DocFR` (docs FR des mods, règles, livres de joueurs)
> - ✅ Inférence via llama.cpp (`Qwen4-35B-A3B`, endpoint OpenAI-compatible)
> - ✅ Service conteneurisé dédié : redémarrable sans impacter Luanti
> - ✅ Persona dans `docker/botkopain-rag/prompts/persona.md` (repo pivertIaC)

## 📋 Configuration requise

### 1. Service IA `botkopain-rag`

Le service (FastAPI :5001, RAG + LLM) vit dans le repo d'infra **pivertIaC** :
`docker/botkopain-rag/` (gitlab.com/pivert/HomeNetIaC, privé).

```bash
git clone git@gitlab.com:pivert/HomeNetIaC.git
cd HomeNetIaC/docker/botkopain-rag
cp .env.example .env          # dev local uniquement — y mettre LLM_API_KEY
docker compose up -d --build  # publié sur http://127.0.0.1:5001
```

En production il tourne dans RKE2 (ns `minetest`) : contrat HTTP, build/push et
déploiement → `k8s/luanti/RUNBOOK-BOTKOPAIN.md` dans pivertIaC.

### 2. Configuration du mod

Dans votre `minetest.conf` :

```ini
# Activation de l'API HTTP (obligatoire)
secure.http_mods = botkopain

# URL du service IA (local en test, http://botkopain-rag:5001 en production)
botkopain_ai_url = http://127.0.0.1:5001

# Optionnel
# botkopain_ai_timeout = 45
# botkopain_session_prefix = umm
# botkopain_bones_service_url = http://bones:5000
```

### 3. Privilèges

- `botkopain` : permet d'interagir avec le bot
- `botkopain_admin` : commandes administratives, y compris lecture de livres

## 🎮 Utilisation

### Chat public
Parlez simplement dans le chat - BotKopain répond automatiquement si vous êtes seul sur le serveur, ou en le mentionnant (`bk: …`, `kopain: …`).

### Chat privé
```
/bk <message>     - Envoyer un message privé à BotKopain
/bk !public       - Partager la dernière conversation avec tout le monde
/bk !public3      - Partager les 3 dernières conversations avec tout le monde
```

### Commandes administratives
```
/bkstatus         - État du service IA, du LLM et des sessions
/bkclear [joueur] - Effacer l'historique de conversation (admin pour autrui)
/bktest           - Tester le service IA
/bkdebug on|off   - Activer/désactiver le debug (logs serveur)
```

### Outils et livres
```
/deaths <joueur> [limite]              - Coordonnées de mort (service Bones)
/deaths_time <début> [fin] [limite]    - Morts sur une période
/readbooks, /readbooks_stats           - Export/statistiques des livres
/bookplayerlist, /bookplayeradd, /bookplayerrm - Joueurs gérés pour l'extraction
```

## 🧠 Fonctionnalités

### Mémoire conversationnelle
- **Historique côté service** : 10 échanges récents + 5 résumés compactés, TTL 45 min
- **Séparation public/privé** pour le partage `!public`
- **Réponses en français**, une seule ligne, style chat (ASCII emoticons)

### RAG et honnêteté
- Les réponses sur le jeu sont **strictement** fondées sur les extraits de `BotKopain_DocFR`
- Si l'information manque : « Je n'ai pas cette information. » — jamais d'invention de blocs ou de recettes
- Recherche des os via le service Bones (appel d'outil piloté par le LLM)

### Outils et évolution
- **Outil Loki (`bkadmin`)** : requêtes LogQL structurées vers le gateway Loki
  (`loki-gateway.loki.svc.cluster.local:80`, tenant `monitoring`) via l'outil `search_loki`.
  Réservé au privilège `bkadmin`, avec des limites de requête (nombre de lignes borné) et
  **redaction des adresses IP** dans les résultats renvoyés au chat.
- **Areas à la demande** : demandez en langage naturel via `bk: …` (« bk: crée-moi une area ici »).
  Le bot appelle les actions `create_area` / `request_remove_area`, exécutées par le mod Lua
  (`areas_tools.lua`). Règles : la suppression est réservée au propriétaire de l'area et se fait
  **en deux temps** (demande puis confirmation `oui <code>`), volume max **17³** par area,
  **3 areas** par joueur, cooldown **30 s** entre deux actions.
- **Mémoire des traits positifs** : le service extrait en fond des traits positifs par joueur pour
  personnaliser les réponses. Purge possible à tout moment via l'endpoint `/v1/profile/purge`.
- **Snapshot joueurs / anti-usurpation** : la liste des joueurs en ligne et leurs coordonnées est
  injectée dans chaque prompt, avec marquage **SPEAKER** (locuteur réel) et **OTHER** (autres
  joueurs) — le bot ne se laisse pas usurquer par un joueur qui parlerait au nom d'un autre.

## 🛡 Anti-grief (2 avertissements, puis ban 2 h)

Moteur **100 % Lua** (déterministe, actif même si le service IA est en panne) :

- **Tapage en zone protégée** : ≥ 15 gestes interdits / 3 min = incident.
- **Vidage de coffre d'autrui** : ≥ 50 % du contenu d'un coffre qui n'est pas le
  tien en 5 min (plancher 4 objets) = incident. Propriété du coffre en cascade :
  métadonnée `owner` → owner de l'area → registre de pose. Coffre communal = jamais.
- **Sanction** : avertissement 1/2 puis 2/2 (privés, effacés après 24 h calmes) ;
  3e incident = **ban 2 h via xban2** (`xban.ban_player` avec échéance — la
  gestion des bans reste celle de xban2 : `/xban`, `/xunban`).
- **Commandes** (`bkadmin`) : `/bkgstatus [joueur]`, `/bkgpardon <joueur>`
  (remise à zéro + levée du ban xban2). Tout est journalisé.
- **Logging logfmt pour les statistiques** : chaque événement est une ligne
  `[BotKopain] ts=… component=antigrief event=… cle=valeur …` — parsable par
  Loki avec le parser natif `| logfmt`. Événements : `violation` (tapage),
  `take` (prélèvement de coffre étranger), `incident`, `warn`, `ban`, `pardon`,
  `start`. `/bkgstats` affiche les mêmes agrégats en jeu (persistants).
  Exemples de stats LogQL (filtre sur le flux du serveur de jeu) :

  ```
  # incidents par type sur 7 j (Grafana : sum by (type) (count_over_time(...)))
  {job="minetest/luantiserver"} |~ "component=antigrief" | logfmt | event="incident"

  # top des prélèvements de coffres étrangers sur 24 h
  … | logfmt | event="take" | line_format "{{.player}}"

  # bans effectués sur 30 j
  … | logfmt | event="ban" | line_format "{{.player}} {{.duration}}s"
  ```

- **Réglages** (`minetest.conf`) : `botkopain_grief_hits` (15),
  `botkopain_grief_hits_window` (180 s), `botkopain_grief_chest_pct` (50),
  `botkopain_grief_chest_window` (300 s), `botkopain_grief_chest_min` (4),
  `botkopain_grief_warn_expire` (86400 s), `botkopain_grief_ban_seconds` (7200),
  `botkopain_grief_ignore_owners` (coffres communs : liste de propriétaires à ignorer).

## 🚨 Dépannage

1. **« API HTTP non disponible »** : `secure.http_mods = botkopain` dans `minetest.conf`, redémarrage complet de Luanti.
2. **« Je suis momentanément indisponible »** : le service IA ne répond pas — prod : `kubectl -n minetest logs deploy/botkopain-rag --tail=50` et `kubectl -n minetest get pod -l app=botkopain-rag` ; dev local : `docker compose ps` + `curl http://127.0.0.1:5001/readyz`.
3. **Mauvaises réponses / pas de contexte** : `/bkstatus` (état du corpus) ; corpus changé → rebuild de l'image (`just push <tag>` dans pivertIaC `docker/botkopain-rag/` — procédure dans le runbook).
4. **Coordonnées de mort indisponibles** : `BONES_URL` non configurée ou service Bones hors ligne (`/bkdiag`).

## 📁 Structure du mod

```
botkopain/
├── init.lua                  # Chat, commandes, salutations, partages
├── ai_client.lua             # Client HTTP du service IA (botkopain-rag)
├── tools_http_fixed.lua      # Outils HTTP (coordonnées de mort, service Bones)
├── readbooks.lua             # Export des livres du monde
├── xban_tools.lua            # Actions xban2 : ban / unban / statut (bkadmin)
├── bookplayer_manager.lua    # Gestion des joueurs pour l'extraction
└── mod.conf
```

Le service IA `botkopain-rag` ne fait **pas** partie de ce repo : source et
déploiement dans pivertIaC (`docker/botkopain-rag/`, `k8s/luanti/RUNBOOK-BOTKOPAIN.md`).

## 📝 Notes techniques

- **Service IA** : `botkopain-rag` (Python, SQLite FTS5/BM25, llama.cpp `Qwen4-35B-A3B`)
- **Corpus RAG** : dépôt `BotKopain_DocFR` (embarqué dans l'image, index reconstruit à la volée si besoin)
- **Langue** : français uniquement, réponses sur une seule ligne
- **Limite de tokens** : 250 par réponse, 750 si demande explicite de détails

## 📄 Licence

Voir le fichier LICENSE pour les détails de la licence.

---

**BotKopain** - Un compagnon francophone pour vos aventures Luanti ! 🇫🇷
