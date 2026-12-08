# LuLu Discord Bot — Runtime & Memory Architecture

**LuLu** is a stateful Discord AI companion and server moderation bot built with Python, `discord.py`, Google Gemini (`google-genai`), and PostgreSQL (`psycopg` with optional `pgvector` support).

This document explains LuLu's modular codebase, end-to-end message execution pipeline, and 4-tier memory architecture.

---

## 1. Tech Stack & Project Structure

| Layer | Technology / Libraries | Purpose |
|---|---|---|
| Discord Gateway & Commands | `discord.py` (`commands.Bot`, Hybrid Slash + `!` Prefix) | Event handling, Slash/Prefix command tree, UI Button views |
| LLM & Embeddings | `google-genai` (`gemini-flash-lite-latest`, `gemini-embedding-001`) | Multimodal chat generation, memory condensation, rolling summaries, 768-d embeddings |
| Database & Vector Search | `PostgreSQL`, `psycopg[binary]`, `pgvector` (with Python cosine fallback) | Persistence for chat history, profiles, persona rules, episodic memories, moderation state |
| HTTP & Health Server | `aiohttp`, `Flask` | Safe media downloading (attachments/GIF embeds/stickers) and Render `/health` probes |

### Module Layout (`bot/`)

```text
bot/
├── main.py                      # CustomBot entrypoint, cog loading, slash sync, global error handlers
├── config.py                    # Frozen BotConfig dataclass loaded from environment variables
├── server.py                    # Flask health/legal server (port 8080, GET /health -> DB probe)
├── cogs/
│   ├── base.py                  # BaseCog helpers: is_commander, is_admin, is_exempt, maybe_defer, reply_ephemeral
│   ├── chat.py                  # Chat listener (on_message), trigger routing, concurrency locks, LLM pipeline
│   ├── chat_commands.py         # Hybrid commands: /memo, /persona, /clear
│   ├── moderation.py            # Moderation Cog event listeners (on_message, on_message_edit, on_raw_reaction_add)
│   ├── moderation_filters.py    # Content ban/allow list management commands
│   └── moderation_actions.py    # Warn, mute, ban, purge, anti-spam, invite blocker, mod-log commands
├── chat/
│   ├── media.py                 # MediaExtractor & MediaExtractionResult (SSRF-safe attachment/GIF/sticker extraction)
│   ├── memory.py                # MemoryService: 4-tier context retrieval, session summaries, emote mapping
│   ├── prompt_builder.py        # PromptBuilder: multi-section instruction assembly, anti-impersonation, tag parser
│   └── approval.py              # ClearApprovalManager + Discord UI Button views (ClearApprovalView, ConfirmClearAllView)
├── moderation/
│   ├── engine.py                # ModerationEngine: spam burst tracking, cached evaluation, punishment escalation
│   ├── rules.py                 # ModerationRule pipeline (Sticker, Gif, Invite, CustomEmote, UnicodeEmote, Word)
│   ├── parsers.py               # WordFilter, EmoteParser, StickerParser, GifParser
│   └── embeds.py                # Moderation help and audit-log embed builders
├── gemini/
│   └── serv.py                  # LLMProvider Protocol, GeminiService & facades (ask_llm, condense_memories, summarize_conversation, embed_text)
└── data/
    ├── pool.py                  # Thread-safe Queue connection pool + SchemaInitializer (auto-migration + pgvector probe)
    ├── db.py                    # Backward-compatible DB facade delegating to specialized repositories
    └── repositories/
        ├── base.py              # BaseRepository + pure-Python cosine similarity helper
        ├── messages.py          # MessageRepository (short-term messages, pruning, channel_summaries)
        ├── memories.py          # MemoryRepository (user_memories, episodic_memories, persona_rules)
        └── moderation.py        # ModerationRepository (banned_items, user_warnings, guild_mod_settings)
```

---

## 2. End-to-End Runtime Flow

### Message Processing Pipeline

Every incoming Discord message passes through a deterministic pipeline inside `Chat.on_message` (`bot/cogs/chat.py`) so moderation gates, cache updates, command routing, rate limits, and AI responses never collide.

```mermaid
flowchart TD
    A["Discord on_message"] --> B{"Sender is self or another bot?"}
    B -- Yes --> Z1["Ignore"]
    B -- No --> C{"Guild message & not exempt?"}
    C -- Yes --> D["Moderation.check_message_violation(message)"]
    D -- Violation found --> Z2["Abort AI pipeline (Moderation Cog handles action)"]
    D -- Clean --> E["MemoryService.record_channel_message(message) -> Tier 1 RAM"]
    C -- No --> E

    E --> F{"Valid prefix command (!...)? "}
    F -- Yes --> Z3["Hand off to discord.py Command Router"]
    F -- No --> G{"Reply to pending !clear approval?"}
    G -- Yes --> Z4["ClearApprovalManager.handle_reply -> Execute or Reject"]
    G -- No --> H{"Matches AI trigger?"}

    H -- No --> Z5["Done (cached in Tier 1 only)"]
    H -- "hey lucia / hey lulu / Reply to LuLu / @LuLu" --> I{"Per-user cooldown check (2.5s, Commander exempt)"}
    I -- Rate-limited --> Z6["Skip silently"]
    I -- Allowed --> J["Acquire per-user asyncio.Lock"]

    J --> K["Load 4-Tier Memory + Target Profiles + Persona Rule"]
    K --> L["Extract Visual Media (max 1 image/GIF/sticker <= 12 MB, SSRF-safe)"]
    L --> M["PromptBuilder: Identity + Anti-Impersonation + Context Sections"]
    M --> N["ask_llm via asyncio.to_thread (1 retry after 1.5s on error)"]
    N --> O["Parse [MEMO: ...] & [REACT: ...] tags, resolve server :emotes:"]
    O --> P["Save turn to PostgreSQL (Tier 2) -> Prune > 36 msgs"]
    P -- Rows pruned --> Q["Background Task: roll_session_summary -> Tier 2 Summary + Tier 4 Episodic"]
    P --> R["Split response <= 1950 chars -> Reply/Send + Add Discord Reaction"]
```

### Key Runtime Stages

1. **Moderation-First Gate**: Before caching or triggering AI chat, `Chat.on_message` queries `Moderation.check_message_violation(message)` (backed by `ModerationEngine.evaluate_message`, which caches per-message verdicts so `Moderation.on_message` does not punish twice). Violating messages are blocked immediately.
2. **Command & Approval Short-Circuiting**: Prefix commands use `"!"` only (bot mentions are chat triggers, not command prefixes) with `help_command=None`. If a message replies to an active commander-approval prompt for `!clear`, `ClearApprovalManager` intercepts it before AI triggers run.
3. **Concurrency & Abuse Control**:
   - **Cooldown**: Non-commander users have a 2.5-second per-user chat cooldown (`_is_chat_rate_limited`).
   - **Per-User `asyncio.Lock`**: Serializes concurrent messages from the same user (`_get_user_lock`) so DB reads/writes and reply order cannot race.
4. **Multimodal Vision & SSRF Guard**:
   - `MemoryService.extract_images_with_meta` selects at most **1 visual** (`<= 12 MB`) across the user's message and its replied message (priority: attachment -> PNG/WebP/APNG/GIF sticker -> embed image/thumbnail -> direct media URL).
   - Lottie stickers cannot be rendered as raster images and are forwarded as text tags (`[Sticker: <name>]`).
   - Oversized or extra visuals inject explicit context markers so LuLu informs the user naturally instead of guessing.
   - `_is_safe_public_url` blocks non-HTTP(S) schemes, `localhost`, `.local`/`.internal` hostnames, and private/loopback/link-local IP literals before downloading.
5. **Identity & Anti-Impersonation Hardening**:
   - Commander status (`is_commander`) is strictly verified against `COMMANDER_ID` (never display names).
   - `PromptBuilder.build_profile_instruction` exposes `@username`, `User ID`, and verified role privately inside the system instruction while instructing the model to address users naturally without leaking raw IDs.
   - `persona_rules` are keyed strictly by `id:<user_id>` (legacy name-based rules are ignored).
6. **LLM Invocation & Post-Processing**:
   - `ask_llm` calls `gemini-flash-lite-latest` (`max_output_tokens=1500`) inside `message.channel.typing()`, retrying once after 1.5s if a transient API exception occurs.
   - `PromptBuilder.parse_ai_tags` strips `[MEMO: ...]` and `[REACT: ...]` tags, stores authorized AI memos, maps `:emote:` tokens to guild custom emojis, splits replies at `<= 1950` characters along newlines/spaces, and reacts on the source message.

---

## 3. 4-Tier Memory Architecture

LuLu combines fast in-memory channel awareness with three PostgreSQL persistence layers to keep short conversations sharp while preserving long-term facts and past events.

```mermaid
flowchart TD
    subgraph T1["Tier 1: Immediate Channel Context (RAM)"]
        RAM["OrderedDict LRU Cache\n(<= 200 channels x 50 msgs)"]
    end

    subgraph T2["Tier 2: Short-Term Session & Rolling Summary (PostgreSQL)"]
        MSG["messages table\n(<= 36 msgs/session, 24h TTL)"]
        SUM["channel_summaries table\n(<= 500-char rolling summary)"]
    end

    subgraph T3["Tier 3: Long-Term Profiles & Rules (PostgreSQL)"]
        PIN["user_memories.pinned_notes\n(Commander-pinned, never auto-overwritten)"]
        AUTO["user_memories.notes\n(Auto-learned + LLM condensed)"]
        PER["persona_rules\n(Keyed by id:<user_id>)"]
    end

    subgraph T4["Tier 4: Semantic Episodic Memory (PostgreSQL)"]
        EPI["episodic_memories\n(768-d gemini-embedding-001,\npgvector or Python cosine, <= 200/session)"]
    end

    LIVE["Channel Traffic / Edit / Delete"] --> RAM
    RAM -- "Last 25 msgs (deduped against Tier 2)" --> PROMPT["PromptBuilder Context Assembly"]
    MSG -- "Active turns (24h window)" --> PROMPT
    SUM -- "Prior session summary" --> PROMPT
    PIN & AUTO & PER -- "Speaker & mentioned users" --> PROMPT
    EPI -- "Top-3 vector hits (score >= 0.55)" --> PROMPT

    NEW["Completed Turn / Explicit Fact / [MEMO:]"] --> MSG
    MSG -- "Batch pruned (>= 48 -> trim 12)" --> ROLL["Background summarize_conversation()"]
    ROLL --> SUM
    ROLL --> EPI
    NEW -- "Permission-gated facts" --> AUTO
    NEW -- "Store fact embedding" --> EPI
    AUTO -- "> 250 chars or >= 4 '|'" --> COND["Background condense_memories()\nOptimistic Lock: update_auto_notes_if_unchanged"]
    COND --> AUTO
```

### Tier Breakdown

| Tier | Scope & Storage | Read Behavior per Turn | Write & Maintenance Lifecycle |
|---|---|---|---|
| **Tier 1 — Immediate Channel Context** | RAM (`OrderedDict` LRU, max 200 channels, 50 messages/channel) | Fetches up to **25 recent messages** in the guild channel; deduplicates against Tier 2 user texts (`exclude_texts`) | Warmed lazily from Discord `channel.history` on cache miss; kept consistent via `on_message`, `on_message_edit`, and `on_raw_message_delete` |
| **Tier 2 — Short-Term Session & Rolling Summary** | PostgreSQL (`messages` + `channel_summaries`, keyed by `channel_<id>` or `dm_<user_id>`) | Loads up to **36 messages** within the **24-hour TTL** plus the channel's rolling `summary` | Uses batch pruning: accumulates up to **48 rows** before trimming the oldest **12 messages** back to 36; pruned batches trigger background `roll_session_summary` via `summarize_conversation` (capped at 500 chars) and skip near-duplicate writes to Tier 4 |
| **Tier 3 — Long-Term User Profiles & Persona Rules** | PostgreSQL (`user_memories` + `persona_rules`, keyed by Discord `user_id`) | Formats `[Cố định]: <pinned_notes> \| [Tự động]: <notes>` for the speaker and up to 3 target users, plus `id:<user_id>` persona rule | `pinned_notes` is written only by Commander via `/memo add\|set\|del`. `notes` is updated by regex intent or AI `[MEMO:]` with permission gating (Commanders can update anyone; members can only record for themselves). When `notes` exceeds 250 chars or 4 `\|` separators, background `condense_user_memory` compacts it using optimistic concurrency (`WHERE COALESCE(notes, '') = expected_notes`) |
| **Tier 4 — Semantic Episodic Memory** | PostgreSQL (`episodic_memories`, max 200 rows/session) | Queries `gemini-embedding-001` (`RETRIEVAL_QUERY`, 768 dims) when prompt length `>= 6`, returning up to **3 memories** with cosine similarity `>= 0.55` | Populated asynchronously (`RETRIEVAL_DOCUMENT`) from new user notes, pinned memos, and rolled channel summaries. Uses `pgvector` `<=>` distance when the `vector` extension is available, automatically falling back to pure-Python cosine similarity over `embedding_json` |

### Data Lifecycle Guarantees

- **No Duplicate Prompt Pollution**: Tier 1 removes entries already present in Tier 2 (`PromptBuilder.extract_history_user_texts`) before building `extra_instruction`.
- **Race-Free Memory Condensation**: `condense_user_memory` tracks active users in `_condensing_users` and commits updates conditionally via `MemoryRepository.update_auto_notes_if_unchanged`, preventing silent overwrites if a new fact arrives while Gemini is summarizing.
- **Role-Safe Memory Writes**: Non-commanders cannot inject `[MEMO:]` or mention-based facts into another user's profile.
- **Consent-Gated Data Wipe (`/clear`)**:
  - Commanders can clear a channel, target specific users, or clear all data globally via an interactive `ConfirmClearAllView` button prompt.
  - Non-commanders trigger a 1-hour cooldown approval workflow (`ClearApprovalView` buttons + reply fallback, 5-minute TTL) requiring Commander confirmation.

---

## 4. PostgreSQL Schema Overview

`SchemaInitializer.ensure_schema()` (`bot/data/pool.py`) creates and migrates all tables idempotently on cog startup (`cog_load`):

| Table | Purpose |
|---|---|
| `messages` | Short-term chat turns (`user_id` holds `session_id`), metadata (`author_id`, `author_name`, `target_user_id`), and `created_at` TTL index |
| `channel_summaries` | Rolling conversation summary per `session_id` |
| `user_memories` | Per-user `pinned_notes` (manual) and `notes` (auto-learned/condensed) profiles |
| `episodic_memories` | Long-term semantic memory items with `embedding_json` and optional `vector(768)` (`pgvector`) column |
| `persona_rules` | Per-user behavioral overrides keyed by `id:<user_id>` |
| `banned_items` | Per-guild banned words, emotes, stickers, and GIF URLs |
| `user_warnings` | Active/cleared moderation warnings per guild and user |
| `guild_mod_settings` | Per-guild moderation thresholds (`max_warnings`, `mute_minutes`, `spam_limit`, `spam_window`, `block_invites`, `mod_log_channel_id`) |

---