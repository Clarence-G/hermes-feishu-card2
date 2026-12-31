# Changelog

All notable changes to `feishu-card2` (`HateYouLittle/hermes-feishu-card2`) are documented in this file.

## [0.2.3] - 2026-12-31

### Added
- **Inline custom-reply input on single-choice & open-ended clarify cards** (#26 by @Clarence-G): Single-choice clarify cards now render a top-level Card 2.0 `form` (`input[name=clarify_custom_text]` + `form_action_type="submit"` button with `behaviors[type=callback].value`) alongside option buttons, and open-ended questions (no choices) render the input form directly, so users can type and submit custom answers on the card without a chat-typing detour. Empty submissions keep the card open with a hint toast; legacy `mode="custom_text"` callbacks remain supported for previously sent cards.

### Fixed & Hardened
- **Untrusted card markdown sanitization & honest fallback delivery** (#27 by @Clarence-G): Neutralizes invalid/forged `<at>`/`<person>`/lark-md tags (zero-width opener breaking instead of literal `&lt;`, fail-closed on NUL bytes) and non-`img_vN_` image refs (linear-time fixed-point downgrade) across streaming, static, panel and interactive-prompt rendering; classifies 200570/100290 as non-retryable and restricts transient retries to HTTP 5xx; tries simplified cards before text fallback, sends only the undelivered remainder on partial simplified delivery (without duplicating already-delivered sub-chunks), and reports honest non-retryable failures with delivered IDs.
- **Interim assistant commentary folded into the live stream card** (#25 by @Clarence-G): Completed mid-turn commentary sent by Hermes core via `adapter.send(..., metadata={"_interim_send": True})` (typical of narration-heavy models that emit text alongside tool calls) is now appended in order to the active card's `md_body` instead of spawning one static card per iteration; `finalize=True` (including empty/`"✅"` terminal frames) clears interim parts and installs the authoritative final answer. Falls back to a real standalone send when no live card can accept it (including after rollover or once the accumulated interim cap is reached), excludes non-commentary `_interim_send` callers (`is_approval_prompt`, `non_conversational`, `_skip_adopt`, explicit cards, `expect_edits`) and progress-overlay blocks, holds `_card_lock` across IDLE lazy-create to prevent racing with finalize, and accounts for the interim prefix in rollover offset math so no body characters are dropped or recomposed at card boundaries.
- **Card 2.0 form submit buttons declare `behaviors` callback values** (#25, #26 by @Clarence-G): `form_action_type="submit"` buttons (multi-select clarify form, single-choice custom clarify form, vault code form) now declare `behaviors: [{"type": "callback", "value": ...}]` alongside legacy `value`. Without `behaviors`, Feishu returns `form_value` with empty `action.value`, causing form submissions to miss `hermes_route` dispatch and fall through to the generic inbound-message path (redirecting the active turn instead of resolving the prompt).

### Docs
- **Manifest & README permission help alignment**: Aligned `plugin.yaml` and `README.md` descriptions for DM-only `FEISHU_CARD2_ALLOW_ALL_USERS`, group `@mention` exemptions (`mention_free_chat_ids`), and `completion_notify` (per upstream catalog review on #175130); updated `docs/card-protocol-spec.md` for inline single-choice/open-ended clarify forms.

## [0.2.2] - 2026-12-23

### Added
- **Per-Group @Mention Exemption (`mention_free_chat_ids`)** (#16 by @Clarence-G, docs `97d31c6`): Adds a comma-separated group `chat_id` allowlist so designated group chats can bypass `require_mention_in_group` without disabling mention gating globally.
- **Native Stream Keep-Open Across Approval Boundaries** (#14 by @Clarence-G): Opts into keeping native CardKit streaming cards open across approval pauses so approval-resumed turns continue streaming in-place on the same card.

### Fixed & Hardened
- **Streaming Lifecycle, Session Ownership & Concurrency** (#13, #15, #17, #19, #20 by @Clarence-G; follow-ups `51d85f6`, `9be6410`): Keeps streaming cards bound to the Hermes session that opened them (including parked-slot race hardening and cold-start DM lookup), protects busy/approval-paused cards from premature pending-final closure (capped at 30m idle TTL), scopes transient CardKit transport retries strictly to idempotent `PUT`/`PATCH` writes with same-card `PATCH` rescue before static fallback, and hardens idle prune, rate-limit cooldown, and close races.
- **Outbound Delivery & Standalone Envelope** (#18, #21 by @Clarence-G): Returns a `success=True` envelope from `standalone_send` so Hermes core recognizes landed sends, and hardens standalone/adapter outbound paths against loss, oversize payloads, duplicate retries (`req_uuid` cache eviction on success), and missing timeout type diagnostics.
- **Inbound Media, Uploads & `merge_forward` Parsing** (#22 by @Clarence-G; follow-up `8046f47`): Hardens inbound media and `merge_forward` extraction, serializes synchronous SDK uploads, pre-checks `BytesIO` upload size limits, and hardens `_safe_filename` sanitization.
- **Interactive Card Callbacks & Rendering** (#23 by @Clarence-G): Hardens clarify, approval, and picker callbacks, escaping, result caching, and catalog Rule 9 compliance (no private Hermes core imports).
- **Adapter Inbound Admission, Connect Lifecycle & Config Parsing** (#24 by @Clarence-G; follow-up `9be6410`): Hardens inbound admission and authorization fallbacks, `allow_all_users` edge cases, clarify gating, connect lifecycle, and config parsing.

### Verification
- `hermes plugins validate .`: 0 errors, 0 warnings.
- `hermes plugins doctor . --ci`: 0 warnings (`0 tool(s), 13 hook(s)`).
- `python -m unittest discover -s tests -p "test_*.py"`: **509/509** tests passing.
- `scripts/feishu_smoke.py --dry-run`: passing.

---

## [0.2.1] - 2026-12-22

### Added
- **Optional Post-Card Completion Push (`completion_notify` & `completion_notify_min_seconds`)** (#8 by @Clarence-G): Opt-in (`false` by default) non-blocking completion text reply sent after a streaming card finalizes so Feishu clients trigger a push notification for long turns, with configurable minimum duration threshold (`0`–`86400`s), thread-aware `reply_in_thread`, `uuid5` deduplication, 8s timeout, and EN/ZH localization.
- **Configurable Thinking/Tool Panel Placement (`panels_position`)** (#10 by @Clarence-G): Supports `"top"` (default, above reply body) or `"bottom"` (below reply body, above footer stats and Stop button) across live insertions, `batch_update`, and rebuilt cards.
- **Live Background Subagent Badge in `footer_stats`** (#11 by @Clarence-G, follow-up `e819b50`): Seamlessly surfaces running background subagents in the existing grey card footer (`🔄 N background` / `🔄 N 个后台任务运行中`) and updates in-place to `✓ background done` / `✓ 后台任务已完成` once all background subagents complete—zero new config keys, single PATCH per transition, and omits the badge when synchronous subagents finish before card close.
- **MIT License**: Added `LICENSE` file to the repository root (`738d055`).

### Fixed
- **Older Hermes Hook Compatibility without Private Core Imports** (#8 by @Clarence-G, follow-up `31f0063`): Registers both `on_tool_start` and `pre_tool_call` (matching `plugin.yaml`'s 13 declared hooks with zero private core imports / zero catalog Rule 9 warnings) and deduplicates paired tool-start firings in `TurnContextRegistry`.
- **Canonical `om_` Thread Unification for Forum Topic Groups** (#9 by @Clarence-G, follow-up `31f0063`): Unifies topic-group root posts and replies under the canonical `om_` root message ID strictly after mention-gating and inbound authorization, preserves `thread_id=None` for plain quote-replies in non-forum groups, and avoids caching transient `get_chat_info` failures.
- **Turn-Level Concurrent Stream Isolation** (#12 by @Clarence-G): Isolates concurrent turns in the same chat/thread scope by `turn_id` ownership (`_turn_sessions` + `_claim_session_for_turn`) while preserving approval-resume rebinds, with full idle pruning and `close_all()` teardown.
- **Mid-Turn Busy-Ack Folding & Progress Overlay Cleanup** (`8a18ba9`, `b30c036`): Folds mid-turn busy-ack notices into active streaming cards, strips repeat-counted/bare terminal progress overlays, and retries transient CardKit 5xx responses.

### Verification
- `hermes plugins validate .`: 0 errors, 0 warnings.
- `hermes plugins doctor . --ci`: 0 warnings (`0 tool(s), 13 hook(s)`).
- `python -m unittest discover -s tests -p "test_*.py"`: **366/366** tests passing.

---

## [0.2.0] - 2026-12-20

### Added
- **Card 2.0 Interactive Flows**: Native `slash_confirm`, author-only `vault_code` password form, and `update_prompt` cards with restart recovery.
- **Responsive Layouts & Redesigned `/model` Picker**: Adaptive `flex_mode` (`bisect` / `flow` / `stretch`) button layouts and full-width `select_static` provider selector.
- **Stop Generation Button (`show_stop_button`)**: Right-aligned `■ Stop` / `■ 停止` button on active CardKit streaming cards with sender/message verification.
- **12 Lifecycle Hooks & Subagent Isolation**: Added `on_tool_start`, `subagent_start`, `subagent_stop`, `post_compaction`, `pre_approval_request`, `post_approval_response`, and `agent_loop_stopped` with in-place closed-card backfill.
- **Community PRs (#5 & #6 by @ysun0804)**: Default-on `Typing` / `CrossMark` processing-status reactions and card-footer runtime stats (`footer_stats` + `footer_capture_unflagged`).
- **Native Voice & Video Bubbles**: OGG/Opus voice transcoding with duration metadata, MP4 video bubbles with cover frames, and 10 MB image / 30 MB file pre-upload size guards.

### Security & Hardening
- Replaced global `lark_oapi` WS monkey-patching and `sys.__dict__` WS state with per-instance `_IsolatedLarkWsClient`.
- Completed R2–R4 security, concurrency, streaming rollover, and 28 KB card budget audits (323/323 unit tests passing).
