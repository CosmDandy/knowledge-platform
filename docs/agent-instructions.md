# Knowledge instructions for agents

Search the vault before guessing. Use an exact object name and scope to the project when known. Read the best hit. Write note content in Russian.

Before finishing, ask: would someone make a wrong decision because a durable fact about a specific object is missing or stale? If not, write nothing. Repeated diagnostics are not knowledge. Never copy a Git/IaC inventory, store credentials or append a work log.

1. Write only when discovery shows the draft contract (`propose_edit` accepts `expected_revision`). Use `status` for registered project/kind pairs. Resolve with `resolve_target(project, kind, object_name)` for the code-kvt VM pilot; for another known section use `resolve_target(path, heading, topic)` with the path from search and the exact heading. Never guess a target or send a whole-note replacement.
2. Compare the returned effective prose, which can include a review or a local draft, with the fact you verified. For a real correction, call `propose_edit` with the returned `target` fields, `revision` as `expected_revision` and section-only replacement prose. A missing pilot child is eligible only for a separately verified first durable fact: supply its nonempty prose and `verified_fact=true`. No standalone VM notes or guessed/missing targets. On conflict, resolve again; do not retry against an unread revision.
3. For a genuinely new note, use `propose_note` without frontmatter. Reuse the same review topic for related edits and notes. Do not write a second note for a fact that belongs in an existing section.
4. Report `staged` as durable and queued, not as a PR. `unchanged` schedules nothing; `withdrawn` cancels an unfrozen draft; `conflict` and `disabled` made no changes. `status` lists pending changes and delivery problems; `list_proposals` shows open PRs, not merges. Search reads the vault, not drafts or review content. Do not bypass the queue if discovery or staging is unavailable.
