FROM python:3.13-slim

WORKDIR /app

# Heavy, rarely changing layers first: dependencies, then the embedding model, then the code.
RUN pip install --no-cache-dir "mcp>=2.3,<3" "fastembed>=0.7" "numpy>=2"
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Semantic search is off by default. With --build-arg EMBED_MODEL=1 the model is baked into the image
# (the container's root is read-only and needs no network at runtime); enable it with KNOWLEDGE_SEMANTIC=on.
# embeddings.py alone is copied so editing other code does not download the model again.
ARG EMBED_MODEL=0
ENV KNOWLEDGE_MODEL_DIR=/opt/models
COPY knowledge/embeddings.py /build/embeddings.py
RUN if [ "$EMBED_MODEL" = "1" ]; then \
      cd /build && python -c "import embeddings; embeddings.Embedder('/opt/models').embed(['warm up'])" \
      && chmod -R a+rX /opt/models; fi && rm -rf /build

COPY pyproject.toml ./
COPY knowledge ./knowledge
RUN pip install --no-cache-dir --no-deps .

RUN useradd --system --uid 10001 app && mkdir /data /analytics && chown app /data /analytics
USER app

# 0.0.0.0 is the container's own interface; the host publishes the port on one address only.
ENV KNOWLEDGE_VAULT=/vault \
    KNOWLEDGE_DB=/data/knowledge.db \
    KNOWLEDGE_HOST=0.0.0.0 \
    HF_HUB_OFFLINE=1 \
    PYTHONUNBUFFERED=1
EXPOSE 7234
CMD ["knowledge-mcp-http"]
