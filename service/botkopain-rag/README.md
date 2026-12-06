# botkopain-rag — service RAG + LLM de BotKopain

Remplacement du service cloud EdenAI AskYoDa (supprimé, HTTP 410) pour le bot
BotKopain du serveur Luanti « Un Monde Merveilleux ». Service **conteneurisé et
dédié** : il peut être redémarré sans jamais toucher à luanti.

- **RAG** : **hybride** — SQLite **FTS5** (BM25, `unicode61 remove_diacritics 2`) fusionné
  en RRF avec une recherche **vectorielle** (FastEmbed/ONNX in-conteneur,
  `paraphrase-multilingual-MiniLM-L12-v2`, table `sqlite-vec`), alias métier français,
  bonus `PRIORITY` en départage, fenêtre de voisins sur chaque extrait.
  Pipeline par question : **expansion de requête** (le LLM produit les synonymes) →
  recherche élarge → **rerank par LLM** sur titres/amorces → réponse.
- **LLM** : llama.cpp OpenAI-compatible (`LLM_BASE_URL`, par défaut
  `http://192.168.232.36:8000/v1`, modèle `Qwen4-35B-A3B`, thinking désactivé).
- **Persona** : `prompts/persona.md` (unique source de vérité, hors mod Lua).
- **Sessions** : en mémoire (10 échanges + 5 résumés compactés, TTL 45 min) —
  la perte d'historique au redémarrage est assumée.

## Architecture

```
Luanti (mod botkopain)  --POST /v1/chat-->  botkopain-rag (ce service)
                                                |-- RAG FTS5 (corpus doc_fr/)
                                                |-- llama.cpp :8000  (inférence)
                                                +-- Bones :5000      (recherche des morts, optionnel)
```

Corpus : dépôt `BotKopain_DocFR` (arbre `doc_fr/`, 177 fichiers). Il est copié
**dans l'image** au build et l'index FTS5 est construit au même moment
(185 documents → 1104 extraits, mesure : **0,19 s**). L'index peut aussi être
**reconstruit à la volée au démarrage** (`REBUILD_INDEX=auto|always`, ~0,2 s) :
c'est le mécanisme par défaut si l'index est absent ou si l'empreinte du corpus
(`corpus_sha256` du manifeste) a changé. Le PVC CephFS
`botkopain-rag-data` (voir `k8s/luanti/botkopain-rag-data-pvc.yaml`) n'est donc
pas requis par défaut : il est prévu comme filet, et comme option « corpus frais
sans reconstruire l'image » (bloc commenté dans le deployment et dans
`compose.yaml`).

## Contrat HTTP

`POST /v1/chat`

```json
{"request_id": "…", "session_id": "vallée-de-l'automne:Pivert", "player_name": "Pivert",
 "query": "comment faire spawn ?", "detail": false}
```

→ `200` :

```json
{"request_id": "…", "result": "Utilise la commande /spawn …", "status": "ok",
 "session_reset": false, "meta": {"retrieval": "hit", "source_count": 5}}
```

- `detail=false` : 250 tokens max ; `detail=true` : 750.
- Erreurs de protocole : `400`. Service non initialisé : `503`. Saturation : `429`.
- Panne LLM/outils après validation : `200` + `status: "degraded"` + message
  joueur dans `result` (le mod affiche toujours quelque chose de propre).

`POST /v1/session/reset` `{"session_id": "…"}` — efface l'historique (/bkclear).
`GET /livez`, `GET /readyz` (indépendant du LLM), `GET /status` (métriques, pas de secret).

## Lancer en local (test avec Luanti flatpak sur l'hôte)

```bash
cd ~/.var/app/org.luanti.luanti/.minetest/mods/botkopain/service/botkopain-rag
cp .env.example .env          # y mettre LLM_API_KEY
docker compose up -d --build  # publié sur 127.0.0.1:5001 uniquement
curl -s http://127.0.0.1:5001/readyz
```

Le mod doit avoir dans `minetest.conf` :

```ini
secure.http_mods = botkopain
botkopain_ai_url = http://127.0.0.1:5001
```

## Tests

```bash
python3 -m unittest discover -s tests -t . -p 'test_*.py'   # unitaires + qualité RAG
BOTKOPAIN_RAG_URL=http://127.0.0.1:5001 python3 -m unittest tests.test_contract -v
```

Les mêmes tests s'exécutent comme gate de build Docker. Le jeu de qualité
(`tests/test_quality_retrieval.py`) couvre les questions de référence
(spawn, règlement, travelnet, protector, mining, armure, celevator) et vérifie
qu'une requête absurde ne renvoie rien.

## Configuration (env)

| Variable | Défaut | Rôle |
|---|---|---|
| `LLM_BASE_URL` | `http://192.168.232.36:8000/v1` | endpoint OpenAI-compatible |
| `LLM_MODEL` | `Qwen4-35B-A3B` | modèle servi |
| `LLM_API_KEY` | — | **secret**, via `.env` local / Secret k8s `botkopain-rag-llm` |
| `LLM_MAX_TOKENS` / `LLM_DETAIL_MAX_TOKENS` | 350 / 1000 | budget de sortie |
| `LLM_THINKING` | `off` | `on` réactive le reasoning du modèle |
| `RAG_K` | 8 | extraits max injectés (×2 si `detail`, 3 max par document) |
| `QUERY_EXPANSION` | `on` | expansion de requête par le LLM (synonymes) |
| `RERANK` | `on` | ré-ordonnancement des candidats par le LLM |
| `EMBEDDINGS` | `auto` | `off` = BM25 seul ; `auto` = hybride si le modèle est présent |
| `EMBED_MODEL` | `paraphrase-multilingual-MiniLM-L12-v2` | modèle FastEmbed (téléchargé au build) |
| `BONES_URL` | vide | service des morts (`http://bones:5000` en prod) |
| `CORPUS_DIR` | `/app/corpus/doc_fr` | corpus (PVC : `/data/corpus/doc_fr`) |
| `INDEX_PATH` | `/app/index/rag.sqlite` | index FTS5 |
| `REBUILD_INDEX` | `auto` | `auto` / `always` / `never` |
| `SESSION_TTL_MINUTES` | 45 | TTL des sessions en mémoire |

## Production (Kubernetes, ns `minetest`)

Manifestes dans `k8s/luanti/` du dépôt pivertIaC : `botkopain-rag-deployment.yaml`,
`botkopain-rag.svc.yaml`, `botkopain-rag-netpol.yaml`, `botkopain-rag-data-pvc.yaml`
(optionnel). Le mod pointe alors `botkopain_ai_url = http://botkopain-rag:5001`.
L'image `docker.io/pivert/botkopain-rag:0.1.11` est à construire et pousser
(`docker buildx build --build-context corpus=…/BotKopain_DocFR -t docker.io/pivert/botkopain-rag:0.1.11 --push .`).

## Sécurité

- Écoute locale uniquement en compose (`127.0.0.1:5001`), ClusterIP + NetworkPolicy en prod.
- Aucun secret dans git : `.env` est gitignoré ; en prod `LLM_API_KEY` vient du Secret.
- Arguments d'outils validés par regex (aucun `eval`), allowlist d'outils,
  requêtes FTS5 échappées (une saisie joueur n'est jamais une expression MATCH).
- Les livres de joueurs du corpus sont des données non fiables : ils ne peuvent
  pas modifier la persona ni les règles système.
- Modèle d'embedding embarqué dans l'image (aucun téléchargement en production,
  aucune dépendance réseau à l'exécution).

## Rétroaction corpus

Chaque question qui ne remonte **aucun extrait** est journalisée
(`WARNING aucun extrait documentaire pour: …`) : ce sont les trous du corpus à
compléter dans `BotKopain_DocFR` (et les livres de joueurs à réintégrer).
