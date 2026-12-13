# knowledge-platform

Indexer and MCP server (`knowledge`) over the owner's Obsidian vault, plus the write path for agent memory.
Owner-facing docs are in Russian (`README.md`, `docs/`); code, comments, commits and this file are in English.
Notes written into the vault are in Russian.

## Layout

- `knowledge/index.py` parser, chunks, SQLite FTS5 + link graph, incremental `sync`, `FORMAT` version.
- `knowledge/embeddings.py` e5-small vectors (fastembed/ONNX) stored as BLOBs in the index, numpy brute force. OFF by default (`KNOWLEDGE_SEMANTIC=on`, image built with `KNOWLEDGE_SEMANTIC_BUILD=1`); measured: MRR 0.28 keyword vs 0.40 hybrid on 20 self-labelled queries, ~800 MB RAM, 24 min to embed 3410 chunks on 6 VM cores.
- `knowledge/query.py` read-only queries (`search` = BM25 + vectors fused by RRF, `read`, `related`, `status`).
- `knowledge/sections.py` scoped Markdown targets and pilot insertion; `knowledge/drafts.py` durable `/data/drafts.db` queue.
- `knowledge/delivery.py` the background write path: one commit per frozen batch, topic branch and review through `knowledge/proposals.py` (shared validation and GitHub REST).
- `knowledge/server.py` MCP over streamable HTTP; background reindex and branch cleanup.
- `knowledge/observation.py` and `knowledge/analytics.py` collect optional usage events in a separate volume. `knowledge/reports.py` serves both `usage` and the read-only dashboard. See `docs/analytics.md`.
- `tests/` unittest; `Dockerfile`, `compose.yaml`; `secrets.sops.yaml` (encrypted, never decrypt into a file).
- `docs/agent-instructions.md` the block agents get; `docs/current-state.md` what was verified about the vault.

## Commands

```sh
python3 -m unittest discover -s tests -t .          # must stay green
uvx ruff check --config pyproject.toml .            # must stay clean
KNOWLEDGE_BIND=127.0.0.1 KNOWLEDGE_GITHUB_TOKEN= docker compose up -d --build   # local read-only check
```

Production serves `https://knowledge.ai.cosmdandy.dev/mcp` from dev-lab behind Caddy. Only `01 Архив` is indexed. Follow `docs/vm.md` for deployments and single-writer rollback.

## Invariants (do not weaken)

- The vault is read-only for the server (`:ro` mount). Nothing writes into it except by merged PR.
- Writes go only to `knowledge/<topic>` branches (`Proposer._guard`). Never to `master`, never to other branches.
- Created notes carry the tag `agent-memory`; edits never add or change tags. The owner's tags are statuses
  (`0_Набросок`, ...), his own notes stay his.
- Note format is the owner's template: `created, updated, aliases, parent, links, tags`, then `# Title`.
- Analytics must not change ranking, block MCP on failure or infer a conversation from a transport session. Never store queries or note contents in analytics or routine logs. Keep dashboard credentials separate from MCP bearer tokens.
- No credentials in notes or logs. Passwords live in sops; a note says where, not what.
- Branch names are ASCII only. Commits are conventional (`feat:`, `fix:`, `chore:` ...); gitleaks runs on commit.
- Test fixtures that look like credentials are built in code (`"token: " + "z" * 12`), not written literally.
- Do not call `propose_*` against the live server to "try something": it queues a real PR in the owner's repo.
  Use the in-process fake GitHub or stdio fixtures in `tests/test_delivery.py` and `tests/test_mcp_drafts.py`.

## Memory migration

`code-kvt` is moved (vault PRs #5, #6 merged); the other projects are not. The brief for the next run is
`docs/tasks/memory-migration.md`.

The server uses a read-only deploy key and git-sync to follow vault master independently of the Mac.
