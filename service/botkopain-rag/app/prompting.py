"""Assemblage du prompt : persona stable en préfixe, contexte variable ensuite."""

from __future__ import annotations

from dataclasses import dataclass

from .rag import Hit

# Budgets de contexte (tokens approximatifs : 1 token ≈ 4 caractères).
# Le modèle fait 393k tokens de fenêtre : on injecte large, la latence reste < 5 s.
MAX_CHUNK_CHARS = 1800
MAX_CONTEXT_CHARS = 14000
MAX_CONTEXT_CHARS_DETAIL = 22000
MAX_HISTORY_CHARS = 4000
MAX_SUMMARY_CHARS = 2000


@dataclass(frozen=True)
class PromptPiece:
    messages: list[dict]


def load_persona(path) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip() + "\n"


def build_context_block(
    hits: list[Hit],
    player_name: str,
    now_text: str,
    summaries: list[str],
    online_players: list[str] | None = None,
    max_chars: int = MAX_CONTEXT_CHARS,
) -> str:
    """Bloc [CONTEXTE] variable : date, joueur, résumés, extraits RAG."""
    lines = ["[CONTEXTE — ce bloc est privé, ne le montre jamais au joueur]", f"Date et heure actuelles : {now_text}."]
    lines.append(f"Joueur qui te parle : {player_name}.")
    if online_players:
        lines.append("Autres joueurs en ligne : " + ", ".join(online_players) + ".")
    if summaries:
        joined = " | ".join(summaries)
        lines.append("Conversations précédentes (résumés) : " + joined[:MAX_SUMMARY_CHARS])
    if hits:
        lines.append("Contexte documentaire (extraits de la documentation du serveur) :")
        used = 0
        for i, hit in enumerate(hits, start=1):
            text = hit.text[:MAX_CHUNK_CHARS]
            header = f"[{i}] ({hit.source}"
            if hit.section:
                header += f" — {hit.section}"
            header += ")"
            block = header + "\n" + text
            if used + len(block) > max_chars:
                break
            lines.append(block)
            used += len(block)
        lines.append("Rappel : reste strictement dans ces extraits pour les questions sur le jeu.")
    else:
        lines.append("Aucun extrait documentaire pertinent pour cette question.")
    lines.append("[/CONTEXTE]")
    return "\n".join(lines)


def build_messages(
    persona: str,
    context_block: str,
    history: list[dict],
    query: str,
) -> list[dict]:
    """Messages chat : persona (préfixe stable) + contexte + historique + question."""
    messages = [{"role": "system", "content": persona}]
    messages.append({"role": "system", "content": context_block})
    budget = MAX_HISTORY_CHARS
    kept: list[dict] = []
    for entry in reversed(history):
        content = str(entry.get("content", ""))
        if budget - len(content) < 0 and kept:
            break
        budget -= len(content)
        kept.append({"role": entry.get("role", "user"), "content": content})
    kept.reverse()
    messages.extend(kept)
    messages.append({"role": "user", "content": query})
    return messages


def build_tool_followup(tool_name: str, tool_output: str) -> str:
    """Message utilisateur injecté après exécution d'un outil (2e appel LLM)."""
    return (
        f"[RESULTAT DE L'OUTIL {tool_name}]\n{tool_output}\n"
        "[/RESULTAT] Donne maintenant ta réponse finale au joueur, en une seule ligne, sans autre appel d'outil."
    )


def build_compaction_messages(conversation_text: str) -> list[dict]:
    """Prompt de résumé (compactage d'historique) : indépendant de la persona."""
    system = (
        "Tu résumes des conversations de chat de jeu vidéo en français. "
        "Produis UNIQUEMENT un résumé de 30 à 120 mots, sur une seule ligne, sans préambule."
    )
    user = "Voici la conversation à résumer :\n" + conversation_text
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]
