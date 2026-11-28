# Plan: v0.4.0 improvement fixes (2026-11-27)

Status: implemented 2026-11-28. Every behavior change below is test-driven: the
named test is written/updated in the same commit as the change.

Fixes the issues found in the 2026-11-27 code review:

- P0-1 reflection checkpoint never advances without a summary (churn loop)
- P0-2 Honcho export aborts on a single 404 card request
- P0-3 Honcho pagination silently truncates when `pages` is absent
- P0-4 `merge_peer` deletes source cards instead of preserving them
- P0-5 `maintenance`/`consolidate` CLI crash without `--json`
- P1-6 `sync_turn` has no idempotency key
- P1-7 `build_context` does not resolve aliases
- P1-8 no cap on fact content length
- P1-9 `memory_search` subject-only blind spot
- P1-10 inverted summary coverage passes validation
- P1-11 `user`/`ai` alias churn across sessions
- P1-12 peer-review packet permanent churn for platform peers
- P1-13 maintenance silently truncates at `limit`
- P2-14 `datetime.utcnow()` deprecation
- P2-15 `list_messages` asc-only ordering
- P2-16 dead `scope`/`scope_id` columns undocumented
- P2-17 inconsistent line normalization across modules
- P2-18 connection hygiene (no timeout, no explicit close)

---

## 1. New module `src/hermes_local_memory/textnorm.py`

Single function, no state:

- `normalize_line(value: str) -> str`
  Steps: `value.casefold().strip()`; strip a leading `preference:` prefix
  (`re.sub(r"^preference:\s*", "", ...)`); replace non-word runs with spaces
  (`re.sub(r"[^\w\s]+", " ", ...)`); collapse whitespace
  (`re.sub(r"\s+", " ", ...)`); `strip()`. Returns the normalized string.
  This is the superset of the three existing local `_normalize_line`
  implementations; consolidation's stronger normalization becomes the
  single behavior for dedupe checks everywhere.

## 2. `src/hermes_local_memory/schema.py`

- `SCHEMA_VERSION: int` — module constant, `1` -> `2`.
- `sessions` table gains column: `reflected_to_message_id integer`
  (nullable; monotonic reflection checkpoint).
- Additive indexes (safe on new and migrated DBs via `if not exists`):
  - `create index if not exists facts_subject_observer_status_idx on facts(subject_peer_id, observer_peer_id, status)`
  - `create index if not exists messages_session_id_idx on messages(session_id, id)`
  - `create index if not exists peer_aliases_peer_id_idx on peer_aliases(peer_id)`
  - `create index if not exists summaries_scope_idx on summaries(scope, scope_id)`
- `meta` insert keeps `insert or ignore ... ('schema_version', '2')`;
  existing v1 DBs are bumped by the migration step in `store.initialize()`.

## 3. `src/hermes_local_memory/store.py`

Imports: add `from contextlib import contextmanager`, `from typing import Any,
Iterator`; import `SCHEMA_SQL, SCHEMA_VERSION` (SCHEMA_VERSION new).

Module constant: `MAX_FACT_CHARS: int = 2000`.

- `connect(self, timeout: float = 30.0) -> sqlite3.Connection`
  `sqlite3.connect(self.db_path, timeout=timeout)`; `row_factory =
  sqlite3.Row`; `pragma foreign_keys = on`; `pragma synchronous = normal`.
  `timeout` (seconds) becomes the busy-handler budget, so writers wait up to
  30 s instead of the 5 s default.
- `transaction(self)` — new public `@contextmanager`
  yielding `sqlite3.Connection`:
  ```
  conn = self.connect()
  try:
      yield conn
      conn.commit()
  except BaseException:
      conn.rollback()
      raise
  finally:
      conn.close()
  ```
  Replaces every `with self.connect() as conn:` in this module (the sqlite3
  connection context-manager only commits; the connection was previously
  closed only by CPython refcounting).
- `initialize(self) -> None`
  After `executescript(SCHEMA_SQL)`: call `_apply_migrations(conn)`; then
  `conn.execute("update meta set value = ? where key = 'schema_version'",
  (str(SCHEMA_VERSION),))`.
- `_apply_migrations(conn: sqlite3.Connection) -> None` — new private method.
  Reads `pragma table_info(sessions)` into `columns: set[str]`; if
  `"reflected_to_message_id" not in columns` executes
  `alter table sessions add column reflected_to_message_id integer`.
  No-op on v2 DBs (idempotent).
- `get_alias(self, alias: str) -> dict[str, Any] | None` — new;
  `select * from peer_aliases where alias = ?`, `dict(row)` or `None`.
- `update_peer_metadata(self, peer_id: str, updates: dict[str, Any]) -> dict[str, Any]`
  — new. Reads the peer row (raises `KeyError(f"peer not found: {peer_id}")`
  if absent); `metadata: dict[str, Any] = json.loads(row["metadata_json"] or "{}")`;
  `metadata.update(updates)`; writes `metadata_json` back; returns
  `dict(fresh_row)`.
- `set_session_reflected_to(self, session_id: str, message_id: int) -> None`
  — new. `update sessions set reflected_to_message_id = max(coalesce(reflected_to_message_id, 0), ?),
  updated_at = datetime('now') where id = ?`.
- `session_reflected_to(self, session_id: str) -> int` — new. Returns
  `int` (`0` when NULL/absent).
- `count_facts(self, *, peer_id: str | None = None, observer_peer_id: str | None = None, status: str | None = None) -> int`
  — new. WHERE built from the non-None filters; returns row count.
- `add_fact(...)` — at the top, before the insert:
  `if len(content) > MAX_FACT_CHARS: raise ValueError(f"fact content exceeds {MAX_FACT_CHARS} characters ({len(content)})")`.
  Reject (not truncate) in the store: agent-facing writes should fail loudly;
  importers pre-truncate (section 5).
- `list_messages(self, *, session_id: str | None = None, peer_id: str | None = None, limit: int = 50, tail: bool = False) -> list[dict[str, Any]]`
  — gains `tail: bool = False`; `order by id desc` when `tail` else
  `order by id asc`.
- `search(self, query: str, *, peer_id: str | None = None, observer_peer_id: str | None = None, limit: int = 10) -> list[dict[str, Any]]`
  — gains `observer_peer_id: str | None = None`. Clause semantics:
  - `observer_peer_id is None` (legacy): `peer_id` -> `f.subject_peer_id = ?`.
  - `observer_peer_id` set: `f.observer_peer_id = ?`; if `peer_id` also set,
    add `(f.subject_peer_id = ? OR f.subject_peer_id = ?)` with params
    `(peer_id, observer_peer_id)` — i.e. "observer O's facts about peer P or
    about O itself".
- `build_context(self, *, subject_peer_id: str, observer_peer_id: str, session_id: str | None = None, query: str | None = None, max_facts: int = 8) -> str`
  — first statements:
  ```
  subject_row = self.resolve_peer(subject_peer_id)
  observer_row = self.resolve_peer(observer_peer_id)
  subject_peer_id = subject_row["id"] if subject_row is not None else subject_peer_id
  observer_peer_id = observer_row["id"] if observer_row is not None else observer_peer_id
  ```
  (both `str`; all downstream lookups use the resolved ids, so alias input now
  finds cards/facts). `retrieved` query becomes
  `self.search(query, peer_id=subject_peer_id, observer_peer_id=observer_peer_id,
  limit=max_facts)`; the post-filter keeps the durable-facts de-dupe and the
  observer check, and relaxes the subject requirement to
  `fact["subject_peer_id"] in {subject_peer_id, observer_peer_id}`.
- `merge_peer(self, source_peer_id: str, target_peer_id: str, *, keep_source_alias: bool = False, source: str = "peer-merge") -> dict[str, Any]`
  — card preservation. Before the existing
  `delete from cards where subject_peer_id = ? or observer_peer_id = ?`:
  ```
  source_cards = conn.execute("select subject_peer_id, observer_peer_id, scope, scope_id, content_json from cards where subject_peer_id = ? or observer_peer_id = ?", (source_peer_id,)).fetchall()
  cards_touched = 0
  card_lines_added = 0
  for row in source_cards:
      target_subject = target_peer_id if row["subject_peer_id"] == source_peer_id else row["subject_peer_id"]
      target_observer = target_peer_id if row["observer_peer_id"] == source_peer_id else row["observer_peer_id"]
      existing_row = conn.execute("select content_json from cards where subject_peer_id = ? and observer_peer_id = ? and scope = ? and scope_id = ?", (target_subject, target_observer, row["scope"], row["scope_id"])).fetchone()
      existing: list[str] = json.loads(existing_row["content_json"] or "[]") if existing_row is not None else []
      source_items: list[str] = json.loads(row["content_json"] or "[]")
      merged = [*existing]
      for item in source_items:
          if item not in merged:
              merged.append(item)
      added = len(merged) - len(existing)
      # single upsert (same SQL shape as set_card) with merged
      cards_touched += 1
      card_lines_added += added
  ```
  (`existing`, `source_items`, `merged`, `item`, `added` are local `list[str]`
  / `int` inside the loop; `cards_touched`, `card_lines_added` are `int`
  accumulating across the loop.) Then delete source cards as before. Returned
  dict gains two keys: `"cards_touched": cards_touched`,
  `"card_lines_added": card_lines_added` (existing keys unchanged).

## 4. `src/hermes_local_memory/reflection.py`

Imports: add `from hermes_local_memory.store import MAX_FACT_CHARS` (alongside
`LocalMemoryStore`).

- `build_reflection_packet(store, *, session_id, observer_peer_id, since_message_id=None, max_messages=100)`
  — when `since_message_id is None`:
  `since_message_id = max(store.last_summary_to_message_id(scope="session", scope_id=session_id) or 0, store.session_reflected_to(session_id) or 0)`.
- `build_reflection_maintenance_plan(store, *, observer_peer_id, min_messages=20, max_messages=100)`
  — per session: `last_reflected = max(store.last_summary_to_message_id(scope="session", scope_id=session["id"]) or 0, store.session_reflected_to(session["id"]) or 0)`.
- `validate_reflection_patch(store, packet, patch) -> dict[str, Any]`
  - In the `new_candidate_facts` loop, after the content-required check:
    `if len(str(fact.get("content") or "")) > MAX_FACT_CHARS: errors.append(f"new_candidate_facts[{index}].content exceeds {MAX_FACT_CHARS} characters")`.
  - In the `session_summary` block, after the int checks:
    `if isinstance(summary.get("covered_from_message_id"), int) and isinstance(summary.get("covered_to_message_id"), int) and summary["covered_from_message_id"] > summary["covered_to_message_id"]: errors.append("session_summary.covered_from_message_id must be <= covered_to_message_id")`.
- `apply_reflection_patch(store, packet, patch, *, apply=False) -> dict[str, Any]`
  — checkpoint semantics (corrected while implementing): when the patch is
  applied and valid, advance the session checkpoint to the end of the packet's
  reviewed window (`packet["message_window"][-1]["id"]`), not to the furthest
  cited evidence. The agent considered the whole window; advancing only as far
  as the cited evidence re-queues the rest of the window on the next run —
  which is exactly the churn bug (verified: a facts-only patch citing one
  early message still leaves the tail re-queued).
  ```
  window = packet.get("message_window") or []
  reflected_to: int | None = window[-1]["id"] if window else None
  if reflected_to is not None:
      store.set_session_reflected_to(patch["session_id"], reflected_to)
  ```
  `window`, `reflected_to` are local vars; `writes` dict gains
  `"reflected_to": reflected_to` (existing keys unchanged; existing tests
  asserting exact `writes` equality are updated in this commit).

## 5. Honcho path: `honcho_api.py`, `honcho_import.py`, `hermes_markdown_import.py`

`honcho_api.py`:
- `class HonchoApiError(RuntimeError)` — new public exception; instance
  attribute `status_code: int | None = None` set after init:
  ```
  def __init__(self, message: str, *, status_code: int | None = None) -> None:
      super().__init__(message)
      self.status_code = status_code
  ```
- `UrllibHonchoTransport.request` — on `urllib.error.HTTPError`: raise
  `HonchoApiError(f"Honcho API request failed: {exc.code} {detail}", status_code=exc.code) from exc`.
- `get_peer_card(...)` — wrap `self._request(...)`:
  ```
  try:
      response = self._request("GET", path, params=params)
  except HonchoApiError as exc:
      if exc.status_code in (400, 403, 404):
          return None
      raise
  ```
- `_paginate(self, path, *, page_size, body=None) -> list[dict[str, Any]]`
  — new stop logic per page:
  ```
  items.extend([dict(item) for item in page_items if isinstance(item, dict)])
  if not page_items:
      return items
  if len(page_items) < page_size:
      return items
  pages = int(response.get("pages") or 0)
  if pages and page >= pages:
      return items
  page += 1
  ```
  (`page_size` here is the caller's `page_size: int` parameter; pagination now
  completes on a short page even when the API omits `pages`.)

`honcho_import.py`:
- `from datetime import UTC, datetime` (replaces `datetime` only import).
- `_backup_db`: `timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")`.
- Oversized-conclusion truncation: new private helper
  `_truncate_fact_content(content: str) -> tuple[str, bool]`:
  `if len(content) > MAX_FACT_CHARS: return content[:MAX_FACT_CHARS].rstrip() + " [truncated]", True` else `return content, False`.
  (`MAX_FACT_CHARS` imported from `hermes_local_memory.store`.)
  Applied in `_conclusion_from_export` (API conclusions) and
  `_read_documents_as_candidate_facts` (SQLite documents): each fact dict
  gains key `"truncated": bool`.
- `apply_honcho_import_plan(plan, *, backup=True) -> dict[str, Any]` — `writes`
  gains `"facts_truncated": int` =
  `sum(1 for fact in plan.get("facts", []) if fact.get("truncated"))`.

`hermes_markdown_import.py`:
- `from datetime import UTC, datetime`; `_backup_db` uses
  `datetime.now(UTC).strftime(...)`.
- `_facts_from_entries(...)` — truncate each entry via
  `_truncate_fact_content` (imported from `honcho_import` to avoid
  duplication); fact dicts gain `"truncated": bool`; `_fact_id` is computed
  from the (possibly truncated) content so re-imports stay idempotent.
- `apply_hermes_markdown_import_plan(...)` — `writes` gains
  `"facts_truncated": int` counted from `plan["facts"]`.

## 6. `src/hermes_local_memory/provider.py`

- `sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "", turn_id: str | None = None) -> None`
  — gains `turn_id: str | None = None`:
  ```
  sid = session_id or self.session_id
  user_source = f"turn:{sid}:{turn_id}:user" if turn_id is not None else None
  assistant_source = f"turn:{sid}:{turn_id}:assistant" if turn_id is not None else None
  ```
  and passes `source_message_id=user_source` / `=assistant_source` to
  `store.add_message`. Retry with the same `turn_id` now hits the
  `source_message_id` unique index: the second insert is a no-op
  (`add_message`'s `insert` must become `insert or ignore` for this — see
  store note below), so a retried sync cannot duplicate raw history. Without
  `turn_id` the old append behavior is preserved (legitimate repeats cannot
  be auto-deduped by content).
- `SEARCH_SCHEMA` — gains property `"include_related": {"type": "boolean", "description": "Also match observer self-facts and facts where the peer is the observer. Defaults to false."}`.
- `_handle_search(self, args: dict[str, Any]) -> str`
  ```
  include_related = bool(args.get("include_related", False))
  if include_related:
      results = store.search(query, peer_id=peer_id, observer_peer_id=self.assistant_peer_id, limit=limit)
  else:
      results = store.search(query, peer_id=peer_id, limit=limit)
  ```
- `initialize(...)` — the two builtin alias writes become first-write-wins:
  ```
  if self.store.get_alias("user") is None:
      self.store.set_alias("user", peer_id=self.user_peer_id, source="builtin", verified=True)
  if self.store.get_alias("ai") is None:
      self.store.set_alias("ai", peer_id=self.assistant_peer_id, source="builtin", verified=True)
  ```
  (In-session `memory_*` tools with `peer="user"/"ai"` still resolve to the
  current session's peers via `_resolve_peer_id`; only the global DB alias
  stops churning.)

Store companion change: `add_message` insert becomes
`insert or ignore into messages(...)` so a retried `turn_id` sync is a
clean no-op; `add_message` still returns the row (existing or newly
inserted — lookup by `source_message_id` when `lastrowid` is 0).
Implementation: after execute, `if cur.lastrowid is None or cur.lastrowid == 0: row = conn.execute("select * from messages where source_message_id = ? and session_id = ?", (source_message_id, session_id)).fetchone()` else the existing `where id = ?` lookup.

## 7. `src/hermes_local_memory/peer_review.py`

- `_looks_ephemeral_peer(peer: dict[str, Any]) -> bool`
  ```
  metadata = _decode_metadata(peer.get("metadata_json"))
  if bool(metadata.get("canonical")):
      return False
  peer_id = str(peer.get("id") or "")
  return peer_id.startswith("telegram-") or peer_id.startswith("honcho-") or bool(metadata.get("external_id"))
  ```
  (Canonical-marked peers no longer need review; because the flag flips
  `_looks_ephemeral_peer` to False they automatically appear in
  `candidate_canonical_peers`.)
- `validate_peer_review_patch(store, packet, patch)` — new action
  `mark_canonical_peer_ids`:
  ```
  marked = patch.get("mark_canonical_peer_ids", [])
  if not isinstance(marked, list) or not all(isinstance(item, str) for item in marked):
      errors.append("mark_canonical_peer_ids must be a list of peer id strings")
  else:
      if len(set(marked)) != len(marked):
          errors.append("a peer id can only appear once in mark_canonical_peer_ids")
      for peer_id in marked:
          if peer_id not in packet_peer_ids:
              errors.append(f"canonical peer not present in peer review packet: {peer_id}")
          if peer_id in seen_peer_merges:
              errors.append(f"peer cannot be both merged and marked canonical: {peer_id}")
  ```
  (`seen_peer_merges` must be populated before this block; reorder validation
  so `peer_merges` is processed first.)
- `apply_peer_review_patch(store, packet, patch, *, apply=False)`
  - `marked: list[str] = [item for item in patch.get("mark_canonical_peer_ids", []) if isinstance(item, str)]`
  - `if marked: writes["peers_marked_canonical"] = 0` (key only present when
    the action is used, so existing exact-equality assertions keep passing).
  - inside `if apply and validation["valid"]`:
    `for peer_id in marked: store.update_peer_metadata(peer_id, {"canonical": True}); writes["peers_marked_canonical"] += 1`

## 8. `src/hermes_local_memory/consolidation.py`, `candidate_review.py`, `card_review.py`

- All three: delete the local `_normalize_line`;
  `from hermes_local_memory.textnorm import normalize_line as _normalize_line`
  (call sites unchanged).
- `consolidation.build_consolidation_plan(...)` — after fetching
  `active_facts`/`candidate_facts`:
  ```
  active_total = store.count_facts(peer_id=subject_peer_id, observer_peer_id=observer_peer_id, status="active")
  candidate_total = store.count_facts(peer_id=subject_peer_id, observer_peer_id=observer_peer_id, status="candidate")
  ```
  `counts` dict gains `"active_facts_total": active_total`,
  `"candidate_facts_total": candidate_total`,
  `"truncated": bool(active_total > len(active_facts) or candidate_total > len(candidate_facts))`.
- `candidate_review._candidate_facts`: `store.connect()` -> `store.transaction()`.

## 9. `src/hermes_local_memory/cli.py`

- Rename existing `_print_plan` to `_print_import_plan` (unchanged behavior;
  used by the three `import` commands).
- New `_print_maintenance_plan(plan: dict[str, Any], *, as_json: bool) -> None`:
  - `as_json`: `print(json.dumps(plan, ensure_ascii=False, indent=2))`.
  - else, single-pair plans (key `"subject_peer_id"` in plan):
    ```
    print(f"mode={plan['mode']} | peer={plan['subject_peer_id']} -> {plan['observer_peer_id']} | promote_candidates={plan['promote_candidates']}")
    print("counts:")
    for key, value in plan["counts"].items():
        print(f"  {key}: {value}")
    if plan.get("candidate_promotions"):
        print("candidate promotions:")
        for item in plan["candidate_promotions"]:
            print(f"  {item['id']}: {item['content']}")
    if plan.get("candidate_supersedes"):
        print("candidate supersedes:")
        for item in plan["candidate_supersedes"]:
            print(f"  {item['id']}: {item['content']}")
    if plan.get("card_additions"):
        print("card additions:")
        for item in plan["card_additions"]:
            print(f"  {item}")
    ```
  - else, all-pairs plans (key `"pairs"` in plan):
    ```
    print(f"mode={plan['mode']} | promote_candidates={plan['promote_candidates']}")
    print("counts:")
    for key, value in plan["counts"].items():
        print(f"  {key}: {value}")
    changed = [pair for pair in plan.get("pairs", []) if any(pair.get("counts", {}).get(key, 0) for key in ("candidate_promotions", "candidate_supersedes", "card_additions"))]
    if changed:
        print("pairs with changes:")
        for pair in changed:
            print(f"  {pair['subject_peer_id']} -> {pair['observer_peer_id']}: {pair['counts']}")
    ```
  (`changed` is a local list of the pair dicts.)
- `main()`: `consolidate` and `maintenance` branches call
  `_print_maintenance_plan` instead of `_print_plan`.
- `messages` subparser: add `--tail` (`action="store_true"`,
  "Show the most recent messages instead of the oldest"); handler passes
  `tail=args.tail`.

## 10. Docs, changelog, version

- `pyproject.toml` and `__init__.py`: version `0.3.1` -> `0.4.0`.
- `CHANGELOG.md` `## Unreleased` -> filled `## v0.4.0` (Unreleased kept empty)
  with Added/Changed/Fixed entries for every item above.
- `docs/cli.md`: `messages` section documents `--tail`; `search` section notes
  `include_related` (provider) stays out of CLI scope.
- `docs/design.md`: `sessions` section documents `reflected_to_message_id`;
  `facts` section notes `scope`/`scope_id` are reserved for future
  scoping and current retrieval is global; `peers` section documents the
  `metadata.canonical` flag; `memory_search` section documents
  `include_related`.
- `docs/features.md`: one line each for related search and message tail.
- `README.md`: `memory_search` table row updated to mention `include_related`.

## 11. Tests (all new unless marked update)

- `tests/test_store.py`
  - `test_merge_peer_preserves_source_card_lines`: source card lines land on
    the target card (existing target lines first, deduped); target-without-card
    case; `cards_touched`/`card_lines_added` in the result.
  - `test_search_observer_related_finds_self_facts`: self-fact
    (subject=observer=bot) invisible via `search(peer_id=alice)`, visible via
    `search(peer_id=alice, observer_peer_id=bot)`.
  - `test_build_context_resolves_subject_by_alias`.
  - `test_list_messages_tail_returns_most_recent`.
  - `test_add_fact_rejects_oversized_content`.
  - `test_add_message_is_idempotent_on_source_message_id`.
  - `test_initialize_migrates_v1_database`: build a v1-shaped DB directly
    (executescript with the pre-v2 sessions DDL + meta row), call
    `initialize()`, assert the column exists and meta version is `2`.
- `tests/test_reflection.py`
  - `test_facts_only_patch_advances_reflection_checkpoint`: apply a
    facts-only patch, then
    `build_reflection_maintenance_plan` returns `packets: 0` (was the churn
    bug).
  - `test_validate_reflection_patch_rejects_inverted_summary_coverage`.
  - `test_validate_reflection_patch_rejects_oversized_candidate_fact`.
  - update `test_apply_reflection_patch_dry_run_and_apply`: `writes` equality
    now includes `"reflected_to"`.
- `tests/test_honcho_api_import.py`
  - `test_pagination_completes_when_pages_field_is_missing`: 300 items across
    3 pages, no `pages` key, `page_size=100` -> 300 items, 3 calls.
  - `test_export_survives_missing_peer_card_404`: transport raises
    `HonchoApiError(status_code=404)` for one card URL -> export completes,
    that card is absent, the rest are present.
  - `test_import_truncates_oversized_conclusion`: 2100-char conclusion ->
    imported fact content ends with ` [truncated]`, plan/apply report
    `facts_truncated == 1`.
- `tests/test_peer_review.py`
  - `test_mark_canonical_peer_stops_recurring_review`: apply
    `mark_canonical_peer_ids: ["telegram-1001"]` -> next packet has empty
    `unverified_peers` and `telegram-1001` in `candidate_canonical_peers`.
  - `test_mark_canonical_validation_rejects_unknown_peer_and_merge_conflict`.
- `tests/test_consolidation.py`
  - `test_consolidation_reports_truncation`: 3 candidate facts, `limit=2` ->
    `counts["truncated"] is True`, `candidate_facts_total == 3`.
- `tests/test_provider.py`
  - `test_sync_turn_with_turn_id_is_idempotent`: same `turn_id` twice -> 2
    messages; distinct ids -> 4; no `turn_id` -> 4.
  - `test_builtin_user_ai_aliases_are_first_write_wins`: two providers on one
    DB with different `user_id`s -> the `user` alias still resolves to the
    first provider's peer.
  - `test_memory_search_include_related`: `handle_tool_call("memory_search",
    {"query": ..., "peer": ..., "include_related": True})` finds the self-fact.
  - `test_memory_conclude_rejects_oversized_content`: error JSON,
    `success is False`.
- `tests/test_cli_mutations.py` (CLI runner helpers already exist)
  - `test_maintenance_non_json_output_renders` (no `--json`, exit 0, output
    contains `mode=dry-run` and `counts:`).
  - `test_consolidate_non_json_output_renders`.
  - `test_messages_tail_lists_most_recent`.
- `tests/test_hermes_markdown_import.py`
  - `test_markdown_import_truncates_oversized_entry`: 2100-char USER.md entry
    -> fact truncated, `writes["facts_truncated"] == 1`, and re-apply stays
    idempotent.

## 12. Verification

Per AGENTS.md: `PYTHONPATH=src pytest -q`, `ruff check .`,
`python -m compileall -q src tests`. CI matrix (3.11-3.14) covers the rest.
No new dependencies.
