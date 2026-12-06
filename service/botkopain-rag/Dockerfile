# botkopain-rag — service RAG + LLM du bot BotKopain
# Le corpus doc_fr/ est copié depuis le build context supplémentaire "corpus"
# (dépôt BotKopain_DocFR) et l'index FTS5 est construit pendant le build.
# Voir compose.yaml pour la déclaration de additional_contexts.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Paris

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY prompts ./prompts
COPY indexing ./indexing
COPY tests ./tests

# Corpus depuis le contexte de build "corpus" (chemin /doc_fr à la racine du dépôt de doc).
COPY --from=corpus /doc_fr /app/corpus/doc_fr

# Index FTS5 construit au build + vérification : le build échoue si FTS5 manque
# ou si les tests unitaires / qualité de recherche échouent.
RUN python indexing/build_index.py /app/corpus/doc_fr /app/index/rag.sqlite \
    && python -m unittest discover -s tests -t . -p 'test_*.py'

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin botkopain \
    && mkdir -p /data/sessions /app/embed-cache \
    && chown -R 10001:10001 /data /app/embed-cache
# /data/sessions doit être appartenir à 10001 : les volumes nommés/PVC héritent de
# l'ownership du point de montage de l'image, sinon la persistance bascule en /tmp
# (volatil) et l'historique meurt au redémarrage.
USER 10001

EXPOSE 5001

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5001/readyz', timeout=2).status==200 else 1)"

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "5001", "--workers", "1"]
