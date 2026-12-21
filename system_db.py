import os
import json
import uuid
import aiosqlite
from contextlib import asynccontextmanager

import logging
from importers import scan_directives_directory

logger = logging.getLogger("mimir-system-db")

SYSTEM_DB_PATH = os.getenv("SYSTEM_DB_PATH", os.path.join(os.getcwd(), "system.db"))


@asynccontextmanager
async def get_system_db():
    async with aiosqlite.connect(SYSTEM_DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        await conn.execute("PRAGMA foreign_keys = ON;")
        yield conn


async def init_system_db():
    async with get_system_db() as conn:
        # Upstream Providers
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS upstream_providers (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                base_url TEXT NOT NULL,
                api_key TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (DATETIME('now'))
            );
        """)

        # Upstream Models
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS upstream_models (
                id TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL,
                model_name TEXT NOT NULL,
                friendly_name TEXT,
                target_role TEXT DEFAULT 'chat',
                context_length INTEGER DEFAULT 8192,
                is_active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (DATETIME('now')),
                UNIQUE(provider_id, model_name),
                FOREIGN KEY(provider_id) REFERENCES upstream_providers(id) ON DELETE CASCADE
            );
        """)

        # Background Agents
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS agents (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                role TEXT NOT NULL,
                status TEXT DEFAULT 'idle',
                description TEXT,
                config TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (DATETIME('now'))
            );
        """)

        # Workspace UI Sessions
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS workspace_sessions (
                session_key TEXT PRIMARY KEY,
                tab_name TEXT NOT NULL,
                state_data TEXT DEFAULT '{}',
                updated_at TEXT DEFAULT (DATETIME('now'))
            );
        """)

        # Characters / Player Personas / World Narrators
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS characters (
                id                        TEXT PRIMARY KEY,
                name                      TEXT NOT NULL,
                card_type                 TEXT DEFAULT 'character' CHECK(card_type IN ('character', 'persona', 'world')),
                avatar_url                TEXT,
                system_prompt             TEXT NOT NULL,
                greeting                  TEXT DEFAULT 'Hello.',
                description               TEXT DEFAULT '',
                personality               TEXT DEFAULT '',
                scenario                  TEXT DEFAULT '',
                mes_example               TEXT DEFAULT '',
                post_history_instructions TEXT DEFAULT '',
                tags_json                 TEXT DEFAULT '[]',
                raw_card_json             TEXT DEFAULT '{}',
                created_at                TEXT DEFAULT (DATETIME('now'))
            );
        """)
        for col_def in (
            "card_type TEXT DEFAULT 'character'",
            "personality TEXT DEFAULT ''",
            "scenario TEXT DEFAULT ''",
            "mes_example TEXT DEFAULT ''",
            "post_history_instructions TEXT DEFAULT ''",
            "tags_json TEXT DEFAULT '[]'",
            "raw_card_json TEXT DEFAULT '{}'",
        ):
            try:
                await conn.execute(f"ALTER TABLE characters ADD COLUMN {col_def};")
            except Exception:
                pass

        # Conversations (Scene / Campaign Manifest)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id                       TEXT PRIMARY KEY,
                character_id             TEXT NOT NULL,
                persona_id               TEXT,
                active_lorebook_ids_json TEXT DEFAULT '[]',
                title                    TEXT DEFAULT 'New Chat',
                created_at               TEXT DEFAULT (DATETIME('now')),
                updated_at               TEXT DEFAULT (DATETIME('now')),
                message_count            INTEGER DEFAULT 0,
                FOREIGN KEY(character_id) REFERENCES characters(id) ON DELETE CASCADE,
                FOREIGN KEY(persona_id) REFERENCES characters(id) ON DELETE SET NULL
            );
        """)
        for col_def in (
            "persona_id TEXT",
            "active_lorebook_ids_json TEXT DEFAULT '[]'",
        ):
            try:
                await conn.execute(f"ALTER TABLE conversations ADD COLUMN {col_def};")
            except Exception:
                pass

        # Conversation Cast (NPCs attached to a scene & whether they are in the room)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS conversation_cast (
                conversation_id TEXT NOT NULL,
                character_id    TEXT NOT NULL,
                in_scene        INTEGER DEFAULT 1,
                PRIMARY KEY (conversation_id, character_id),
                FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
                FOREIGN KEY(character_id) REFERENCES characters(id) ON DELETE CASCADE
            );
        """)

        # Transcript Messages
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id              TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role            TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
                content         TEXT NOT NULL,
                created_at      TEXT DEFAULT (DATETIME('now')),
                FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
            );
        """)

        # Worldbooks / Lorebooks / Mechanics & Restriction Books
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS lorebooks (
                id          TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                description TEXT DEFAULT '',
                scope       TEXT DEFAULT 'global' CHECK(scope IN ('global', 'character', 'world', 'rules')),
                owner_id    TEXT,
                created_at  TEXT DEFAULT (DATETIME('now'))
            );
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS lorebook_entries (
                id              TEXT PRIMARY KEY,
                lorebook_id     TEXT NOT NULL,
                keys_json       TEXT NOT NULL DEFAULT '[]',
                secondary_keys  TEXT DEFAULT '[]',
                content         TEXT NOT NULL,
                comment         TEXT DEFAULT '',
                enabled         INTEGER DEFAULT 1,
                constant        INTEGER DEFAULT 0,
                insertion_order INTEGER DEFAULT 100,
                created_at      TEXT DEFAULT (DATETIME('now')),
                FOREIGN KEY(lorebook_id) REFERENCES lorebooks(id) ON DELETE CASCADE
            );
        """)

        # Indexes
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_c ON conversations(character_id, updated_at DESC);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_lorebook_entries_lb ON lorebook_entries(lorebook_id, enabled);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_characters_type ON characters(card_type);")
        await conn.commit()
        
    directives = scan_directives_directory("directives")
    if directives:
        async with get_system_db() as conn:
            for d in directives:
                await conn.execute("""
                    INSERT INTO agents (id, name, role, status, description, config)
                    VALUES (?, ?, ?, 'idle', ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        role = excluded.role,
                        description = excluded.description,
                        config = excluded.config;
                """, (
                    d["id"],
                    d["name"],
                    d["role"],
                    d["description"],
                    json.dumps(d["config"])
                ))
            await conn.commit()
        logger.info(f"Successfully synced {len(directives)} agent directives from /directives into system.db")
