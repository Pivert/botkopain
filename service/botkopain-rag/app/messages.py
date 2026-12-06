"""Messages joueurs (français) — toutes les réponses d'erreur restent jouables en chat."""

FALLBACK_UNAVAILABLE = "Je suis momentanément indisponible, réessaie dans un instant."
FALLBACK_EMPTY = "Je n'ai pas réussi à formuler de réponse, réessaie autrement."
FALLBACK_TOOL_UNAVAILABLE = "Je ne peux pas vérifier les coordonnées de mort pour l'instant, réessaie plus tard."
FALLBACK_BUSY = "Je suis sollicité par plusieurs questions à la fois, réessaie dans un instant."
SESSION_RESET_OK = "Historique de conversation effacé."

# Actions de zone : le service ne les exécute JAMAIS, il les transmet au jeu.
ACTION_PENDING = "Demande transmise au jeu ; le résultat sera annoncé par le jeu."

# Outil Loki (journaux) — réservé aux administrateurs (authenticated_speaker.is_bkadmin).
LOKI_ADMIN_ONLY = "La consultation des journaux est réservée aux administrateurs du jeu."
LOKI_RATE_LIMITED = "Trop de consultations de journaux pour l'instant, réessaie dans quelques minutes."
LOKI_UNAVAILABLE = "Le service de journaux est indisponible pour l'instant."
LOKI_NO_RESULT = "Aucune ligne de journal correspondante sur la période demandée."
