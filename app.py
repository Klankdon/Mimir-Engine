from dotenv import load_dotenv; load_dotenv()
import os
import json
import uuid
import base64
import struct
import logging
import httpx
import asyncio
import aiosqlite
import re
import hashlib
from datetime import datetime
from contextlib import asynccontextmanager
from typing import Tuple, Optional
from fastapi import FastAPI, Request, HTTPException, status, Depends, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from importers import scan_directives_directory

security = HTTPBearer(auto_error=False)

import db
from db import init_db_and_storage, close_db, save_memory_chunk
from llm_client import inject_memory_context, get_embedding as generate_embedding

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mimir-proxy")

SYSTEM_DB_PATH = os.getenv("SYSTEM_DB_PATH", os.path.join(os.getcwd(), "system.db"))
AVATAR_DIR = os.path.join(os.getcwd(), "storage", "avatars")
os.makedirs(AVATAR_DIR, exist_ok=True)

http_client: httpx.AsyncClient = None
log_clients = set()

# Mimir 3-Tier Multi-Target Route Mapping + OpenRouter Slugs
MODEL_ROLE_MAP = {
    "mimir-proxy": "chat",
    "mimir-chat": "chat",
    "mimir-default": "chat",
    "mimir-vibe": "vibe",
    "vibe": "vibe",
    "mimir-agent": "agent",
    "agent": "agent",
    "google/gemma-4-26b-a4b-it:free": "chat",
    "google/gemma-3-27b-it:free": "chat",
    "cohere/north-mini-code:free": "vibe",
    "xingchen-agi/xing4.0-29b-a4b:free": "agent",
}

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
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS workspace_sessions (
                session_key TEXT PRIMARY KEY,
                tab_name TEXT NOT NULL,
                state_data TEXT DEFAULT '{}',
                updated_at TEXT DEFAULT (DATETIME('now'))
            );
        """)
        # ── Characters, Conversations & Transcript Messages ─────────────────
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS characters (
                id                        TEXT PRIMARY KEY,
                name                      TEXT NOT NULL,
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
        # Safe migrations for pre-existing characters tables
        for col_def in (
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

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id            TEXT PRIMARY KEY,
                character_id  TEXT NOT NULL,
                title         TEXT DEFAULT 'New Chat',
                created_at    TEXT DEFAULT (DATETIME('now')),
                updated_at    TEXT DEFAULT (DATETIME('now')),
                message_count INTEGER DEFAULT 0,
                FOREIGN KEY(character_id) REFERENCES characters(id) ON DELETE CASCADE
            );
        """)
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
        # ── Worldbooks / Lorebooks ──────────────────────────────────────────
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS lorebooks (
                id          TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                description TEXT DEFAULT '',
                scope       TEXT DEFAULT 'global' CHECK(scope IN ('global', 'character', 'world')),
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
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_c ON conversations(character_id, updated_at DESC);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_lorebook_entries_lb ON lorebook_entries(lorebook_id, enabled);")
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

async def broadcast_log(level: str, message: str):
    timestamp = datetime.now().strftime("%H:%M:%S")
    log_entry = json.dumps({"timestamp": timestamp, "level": level, "message": message})
    for client_queue in list(log_clients):
        await client_queue.put(log_entry)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    logger.info("Starting Mimir Engine lifespan...")
    await init_system_db()
    await init_db_and_storage()
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))
    yield
    logger.info("Closing HTTP proxy pool and database connections...")
    await http_client.aclose()
    await close_db()

app = FastAPI(
    title="Mimir Engine // Middleware Proxy",
    version="2.3.2",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

async def verify_proxy_key(credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer(auto_error=False))):
    proxy_secret = os.getenv("MIMIR_PROXY_SECRET")
    if proxy_secret and proxy_secret != "your_secure_proxy_key_here":
        if not credentials or credentials.credentials != proxy_secret:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing Mimir proxy API key",
            )
    return credentials

# ── Character Card PNG/JSON Helpers (SillyTavern V1/V2/V3) ──────────────────
def extract_chara_from_png(png_bytes: bytes) -> Optional[dict]:
    """Reads PNG tEXt chunks for 'ccv3' or 'chara' without requiring Pillow."""
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Not a valid PNG file.")

    offset = 8
    found = {}

    while offset + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[offset:offset + 4])[0]
        chunk_type = png_bytes[offset + 4:offset + 8]
        data_start = offset + 8
        data_end = data_start + length
        chunk_data = png_bytes[data_start:data_end]
        offset = data_end + 4  # skip CRC

        if chunk_type == b"tEXt" and b"\x00" in chunk_data:
            keyword, value = chunk_data.split(b"\x00", 1)
            key = keyword.decode("latin-1").lower()
            if key in ("chara", "ccv3"):
                decoded = base64.b64decode(value).decode("utf-8", errors="replace")
                found[key] = json.loads(decoded)
        elif chunk_type == b"IEND":
            break

    return found.get("ccv3") or found.get("chara")

def normalize_st_card(raw: dict) -> Tuple[dict, list[dict]]:
    """Normalizes V1, V2, or V3 SillyTavern/AgnAI character JSON."""
    data = raw.get("data", raw)

    character = {
        "name": (data.get("name") or "Unnamed Character").strip(),
        "description": data.get("description") or "",
        "personality": data.get("personality") or "",
        "scenario": data.get("scenario") or "",
        "greeting": data.get("first_mes") or data.get("greeting") or "Hello.",
        "mes_example": data.get("mes_example") or "",
        "system_prompt": data.get("system_prompt") or data.get("systemPrompt") or "",
        "post_history_instructions": data.get("post_history_instructions") or "",
        "tags": data.get("tags") or [],
        "raw_card": raw,
    }

    if not character["system_prompt"].strip():
        parts = []
        if character["description"]:
            parts.append(character["description"].strip())
        if character["personality"]:
            parts.append(f"Personality: {character['personality'].strip()}")
        if character["scenario"]:
            parts.append(f"Scenario: {character['scenario'].strip()}")
        character["system_prompt"] = "\n\n".join(parts)

    lore_entries = []
    book = data.get("character_book") or {}
    raw_entries = book.get("entries") or []
    entries_iter = raw_entries.values() if isinstance(raw_entries, dict) else raw_entries
    for entry in entries_iter:
        if not isinstance(entry, dict):
            continue
        content = (entry.get("content") or "").strip()
        if not content:
            continue
        lore_entries.append({
            "keys": entry.get("keys") or entry.get("key") or [],
            "secondary_keys": entry.get("secondary_keys") or entry.get("keysecondary") or [],
            "content": content,
            "comment": entry.get("comment") or entry.get("name") or "",
            "enabled": 1 if entry.get("enabled", True) else 0,
            "constant": 1 if entry.get("constant", False) else 0,
            "insertion_order": int(entry.get("insertion_order", entry.get("order", 100))),
        })

    return character, lore_entries

def apply_macros(text: str, char_name: str, user_name: str = "User") -> str:
    if not text:
        return text
    return (
        text.replace("{{char}}", char_name)
            .replace("{{CHAR}}", char_name)
            .replace("{{user}}", user_name)
            .replace("{{USER}}", user_name)
    )

@app.get("/api/logs/stream")
async def stream_logs(request: Request):
    client_queue = asyncio.Queue()
    log_clients.add(client_queue)

    async def event_generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                log_entry = await client_queue.get()
                yield f"data: {log_entry}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            log_clients.remove(client_queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

@app.get("/api/workspace/{session_key}")
async def get_workspace_state(session_key: str):
    async with get_system_db() as conn:
        async with conn.execute("SELECT state_data FROM workspace_sessions WHERE session_key = ?;", (session_key,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return {"session_key": session_key, "state": {}}
            return {"session_key": session_key, "state": json.loads(row["state_data"])}

@app.post("/api/workspace/{session_key}")
async def save_workspace_state(session_key: str, request: Request):
    body = await request.json()
    tab_name = body.get("tabName", "vibe")
    state_payload = json.dumps(body.get("state", {}))

    async with get_system_db() as conn:
        await conn.execute("""
            INSERT INTO workspace_sessions (session_key, tab_name, state_data, updated_at)
            VALUES (?, ?, ?, DATETIME('now'))
            ON CONFLICT(session_key) DO UPDATE SET
                tab_name = excluded.tab_name,
                state_data = excluded.state_data,
                updated_at = DATETIME('now');
        """, (session_key, tab_name, state_payload))
        await conn.commit()

    return {"status": "success", "session_key": session_key}

@app.get("/api/providers")
async def get_providers():
    async with get_system_db() as conn:
        query = """
            SELECT
                p.id,
                p.name,
                p.base_url AS baseUrl,
                p.api_key AS apiKey,
                p.enabled,
                COALESCE(
                    json_group_array(
                        json_object(
                            'id', m.id,
                            'modelName', m.model_name,
                            'friendlyName', m.friendly_name,
                            'targetRole', COALESCE(m.target_role, 'chat'),
                            'contextLength', m.context_length,
                            'isActive', m.is_active
                        )
                    ), '[]'
                ) AS models
            FROM upstream_providers p
            LEFT JOIN upstream_models m ON p.id = m.provider_id
            GROUP BY p.id;
        """
        async with conn.execute(query) as cursor:
            rows = await cursor.fetchall()
            results = []
            for row in rows:
                item = dict(row)
                item['models'] = json.loads(item['models']) if item['models'] else []
                item['models'] = [m for m in item['models'] if m.get('id') is not None]
                results.append(item)
            return results

@app.post("/api/providers")
async def add_provider(request: Request):
    data = await request.json()
    provider_id = str(uuid.uuid4())

    async with get_system_db() as conn:
        await conn.execute("""
            INSERT INTO upstream_providers (id, name, base_url, api_key, enabled)
            VALUES (?, ?, ?, ?, ?)
        """, (provider_id, data['name'], data['baseUrl'], data.get('apiKey', ''), 1 if data.get('enabled', True) else 0))

        if 'models' in data and isinstance(data['models'], list):
            for model in data['models']:
                model_id = str(uuid.uuid4())
                target_role = model.get('targetRole', 'chat').lower()
                if target_role not in ['chat', 'vibe', 'agent']:
                    target_role = 'chat'

                await conn.execute("""
                    INSERT INTO upstream_models (id, provider_id, model_name, friendly_name, target_role)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(provider_id, model_name) DO UPDATE SET
                        friendly_name = excluded.friendly_name,
                        target_role = excluded.target_role;
                """, (model_id, provider_id, model.get('modelName'), model.get('friendlyName', model.get('modelName')), target_role))

        await conn.commit()

    logger.info(f"Registered upstream provider: {data.get('name')} ({provider_id})")
    return {"status": "success", "id": provider_id}

@app.delete("/api/providers/{provider_id}")
async def delete_provider(provider_id: str):
    async with get_system_db() as conn:
        cursor = await conn.execute("DELETE FROM upstream_providers WHERE id = ?;", (provider_id,))
        await conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Provider not found")

    return {"status": "deleted", "id": provider_id}

@app.get("/api/providers/{provider_id}/test")
async def test_provider_connection(provider_id: str):
    async with get_system_db() as conn:
        async with conn.execute("SELECT name, base_url, api_key FROM upstream_providers WHERE id = ?;", (provider_id,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Provider not found")
            row_dict = dict(row)

    base_url = row_dict["base_url"].rstrip("/")
    api_key = row_dict["api_key"]

    if base_url.endswith("/v1"):
        target_url = f"{base_url}/models"
    elif base_url.endswith("/chat/completions"):
        target_url = base_url.replace("/chat/completions", "/models")
    else:
        target_url = f"{base_url}/v1/models"

    headers = {
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:59056",
        "X-Title": "Mimir Engine"
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        response = await http_client.get(target_url, headers=headers, timeout=10.0)
        if response.status_code == 200:
            return {"status": "success", "message": f"Successfully connected to {row_dict['name']}!"}
        else:
            return {"status": "error", "message": f"HTTP {response.status_code}: {response.text}"}
    except Exception as e:
        logger.error(f"Provider test connection failed for {row_dict['name']}: {e}")
        return {"status": "error", "message": str(e)}

@app.get("/api/agents")
async def get_agents():
    async with get_system_db() as conn:
        async with conn.execute("SELECT * FROM agents ORDER BY created_at DESC;") as cursor:
            rows = await cursor.fetchall()
            results = []
            for row in rows:
                item = dict(row)
                item['config'] = json.loads(item['config']) if item['config'] else {}
                results.append(item)
            return results

@app.post("/api/agents")
async def create_agent(request: Request):
    data = await request.json()
    agent_id = str(uuid.uuid4())

    async with get_system_db() as conn:
        await conn.execute("""
            INSERT INTO agents (id, name, role, status, description, config)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            agent_id,
            data.get('name'),
            data.get('role', 'janitor'),
            data.get('status', 'idle'),
            data.get('description', ''),
            json.dumps(data.get('config', {}))
        ))
        await conn.commit()

    return {"status": "success", "id": agent_id}

# ── Fixed: Added verify_proxy_key dependency ────────────────────────────────
@app.post("/api/sql/query")
async def execute_raw_sql(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(verify_proxy_key)
):
    if not db.db_pool:
        raise HTTPException(status_code=500, detail="pgvector PostgreSQL pool not initialized")

    body = await request.json()
    sql_query = body.get("query", "").strip()

    if not sql_query:
        raise HTTPException(status_code=400, detail="Query cannot be empty")

    async with db.db_pool.acquire() as conn:
        try:
            if sql_query.lower().startswith("select") or sql_query.lower().startswith("with"):
                rows = await conn.fetch(sql_query)
                results = [dict(row) for row in rows]
                return {"status": "success", "columns": list(results[0].keys()) if results else [], "rows": results}
            else:
                status_tag = await conn.execute(sql_query)
                return {"status": "success", "message": f"Query executed successfully: {status_tag}"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

# ── Characters & Card Importer ──────────────────────────────────────────────
@app.get("/api/avatars/{filename}")
async def get_avatar(filename: str):
    path = os.path.join(AVATAR_DIR, os.path.basename(filename))
    if not os.path.exists(path):
        raise HTTPException(404, "Avatar not found")
    return FileResponse(path)

@app.get("/api/characters")
async def list_characters():
    async with get_system_db() as conn:
        async with conn.execute(
            "SELECT * FROM characters ORDER BY created_at DESC;"
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

@app.post("/api/characters")
async def create_character(request: Request):
    data = await request.json()
    char_id = str(uuid.uuid4())
    async with get_system_db() as conn:
        await conn.execute("""
            INSERT INTO characters (
                id, name, avatar_url, system_prompt, greeting, description,
                personality, scenario, mes_example, post_history_instructions,
                tags_json, raw_card_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            char_id,
            data["name"],
            data.get("avatarUrl"),
            data["systemPrompt"],
            data.get("greeting", "Hello."),
            data.get("description", ""),
            data.get("personality", ""),
            data.get("scenario", ""),
            data.get("mesExample", ""),
            data.get("postHistoryInstructions", ""),
            json.dumps(data.get("tags", [])),
            json.dumps(data),
        ))
        await conn.commit()
    return {"status": "success", "id": char_id}

@app.post("/api/characters/import")
async def import_character_card(
    file: UploadFile = File(None),
    payload_json: str = Form(None),
):
    raw_card = None
    avatar_url = None
    char_id = str(uuid.uuid4())

    if file is not None:
        raw_bytes = await file.read()
        filename = (file.filename or "").lower()

        if filename.endswith(".png") or raw_bytes.startswith(b"\x89PNG"):
            try:
                raw_card = extract_chara_from_png(raw_bytes)
            except Exception as e:
                raise HTTPException(400, f"Failed to parse PNG card: {e}")
            if not raw_card:
                raise HTTPException(400, "No 'chara' or 'ccv3' metadata found in PNG.")
            avatar_path = os.path.join(AVATAR_DIR, f"{char_id}.png")
            with open(avatar_path, "wb") as f:
                f.write(raw_bytes)
            avatar_url = f"/api/avatars/{char_id}.png"
        elif filename.endswith(".json"):
            raw_card = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        else:
            raise HTTPException(400, "Unsupported file type. Upload a .png or .json card.")
    elif payload_json:
        raw_card = json.loads(payload_json)
    else:
        raise HTTPException(400, "Provide a PNG/JSON file or form JSON.")

    char, lore_entries = normalize_st_card(raw_card)

    async with get_system_db() as conn:
        await conn.execute("""
            INSERT INTO characters (
                id, name, avatar_url, system_prompt, greeting, description,
                personality, scenario, mes_example, post_history_instructions,
                tags_json, raw_card_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            char_id,
            char["name"],
            avatar_url,
            char["system_prompt"],
            char["greeting"],
            char["description"],
            char["personality"],
            char["scenario"],
            char["mes_example"],
            char["post_history_instructions"],
            json.dumps(char["tags"]),
            json.dumps(char["raw_card"]),
        ))

        created_lorebook_id = None
        if lore_entries:
            created_lorebook_id = str(uuid.uuid4())
            await conn.execute("""
                INSERT INTO lorebooks (id, name, description, scope, owner_id)
                VALUES (?, ?, ?, 'character', ?)
            """, (
                created_lorebook_id,
                f"{char['name']} Lorebook",
                "Imported from character card.",
                char_id,
            ))

            for entry in lore_entries:
                entry_id = str(uuid.uuid4())
                await conn.execute("""
                    INSERT INTO lorebook_entries (
                        id, lorebook_id, keys_json, secondary_keys,
                        content, comment, enabled, constant, insertion_order
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    entry_id,
                    created_lorebook_id,
                    json.dumps(entry["keys"]),
                    json.dumps(entry["secondary_keys"]),
                    entry["content"],
                    entry["comment"],
                    entry["enabled"],
                    entry["constant"],
                    entry["insertion_order"],
                ))
        await conn.commit()

    # Vectorize embedded lorebook entries into memory_db
    if lore_entries and created_lorebook_id:
        embeddings = await asyncio.gather(*(generate_embedding(e["content"]) for e in lore_entries))
        save_tasks = []
        for entry, emb in zip(lore_entries, embeddings):
            doc_id = str(uuid.uuid4())
            save_tasks.append(save_memory_chunk(
                doc_id=doc_id,
                parent_id=char_id,
                session_id=f"lore_{created_lorebook_id}",
                persona="Lorebook",
                text_id=doc_id,
                content=entry["content"],
                embedding=emb,
                metadata={
                    "type": "lore",
                    "lorebook_id": created_lorebook_id,
                    "keys": entry["keys"],
                    "constant": bool(entry["constant"]),
                },
            ))
        await asyncio.gather(*save_tasks)

    return {
        "status": "success",
        "id": char_id,
        "name": char["name"],
        "avatarUrl": avatar_url,
        "lorebookId": created_lorebook_id,
        "loreEntriesImported": len(lore_entries),
    }

@app.get("/api/characters/{char_id}")
async def get_character(char_id: str):
    async with get_system_db() as conn:
        async with conn.execute("SELECT * FROM characters WHERE id = ?;", (char_id,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(404, "Character not found")
            return dict(row)

@app.delete("/api/characters/{char_id}")
async def delete_character(char_id: str):
    async with get_system_db() as conn:
        cur = await conn.execute("DELETE FROM characters WHERE id = ?;", (char_id,))
        await conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "Character not found")
    return {"status": "deleted", "id": char_id}

# ── Worldbooks / Lorebooks ──────────────────────────────────────────────────
@app.get("/api/lorebooks")
async def list_lorebooks():
    async with get_system_db() as conn:
        async with conn.execute("SELECT * FROM lorebooks ORDER BY created_at DESC;") as cursor:
            return [dict(r) for r in await cursor.fetchall()]

@app.post("/api/lorebooks/import")
async def import_lorebook_json(file: UploadFile = File(...), scope: str = Form("global"), owner_id: str = Form(None)):
    raw_bytes = await file.read()
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    lb_id = str(uuid.uuid4())
    name = (data.get("name") or file.filename or "Imported Worldbook").strip()
    description = data.get("description") or ""

    raw_entries = data.get("entries", {})
    entries_iter = raw_entries.values() if isinstance(raw_entries, dict) else raw_entries
    lore_entries = []
    for entry in entries_iter:
        if not isinstance(entry, dict):
            continue
        content = (entry.get("content") or "").strip()
        if not content:
            continue
        lore_entries.append({
            "keys": entry.get("keys") or entry.get("key") or [],
            "secondary_keys": entry.get("secondary_keys") or entry.get("keysecondary") or [],
            "content": content,
            "comment": entry.get("comment") or entry.get("name") or "",
            "enabled": 1 if not entry.get("disable", False) and entry.get("enabled", True) else 0,
            "constant": 1 if entry.get("constant", False) else 0,
            "insertion_order": int(entry.get("insertion_order", entry.get("order", 100))),
        })

    async with get_system_db() as conn:
        await conn.execute(
            "INSERT INTO lorebooks (id, name, description, scope, owner_id) VALUES (?, ?, ?, ?, ?);",
            (lb_id, name, description, scope if scope in ("global", "character", "world") else "global", owner_id),
        )
        for entry in lore_entries:
            await conn.execute("""
                INSERT INTO lorebook_entries (
                    id, lorebook_id, keys_json, secondary_keys,
                    content, comment, enabled, constant, insertion_order
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                str(uuid.uuid4()),
                lb_id,
                json.dumps(entry["keys"]),
                json.dumps(entry["secondary_keys"]),
                entry["content"],
                entry["comment"],
                entry["enabled"],
                entry["constant"],
                entry["insertion_order"],
            ))
        await conn.commit()

    if lore_entries:
        embeddings = await asyncio.gather(*(generate_embedding(e["content"]) for e in lore_entries))
        save_tasks = []
        for entry, emb in zip(lore_entries, embeddings):
            doc_id = str(uuid.uuid4())
            save_tasks.append(save_memory_chunk(
                doc_id=doc_id,
                parent_id=owner_id or lb_id,
                session_id=f"lore_{lb_id}",
                persona="Lorebook",
                text_id=doc_id,
                content=entry["content"],
                embedding=emb,
                metadata={
                    "type": "lore",
                    "lorebook_id": lb_id,
                    "keys": entry["keys"],
                    "constant": bool(entry["constant"]),
                },
            ))
        await asyncio.gather(*save_tasks)

    return {"status": "success", "id": lb_id, "name": name, "entriesImported": len(lore_entries)}

@app.get("/api/lorebooks/{lb_id}/entries")
async def list_lorebook_entries(lb_id: str):
    async with get_system_db() as conn:
        async with conn.execute(
            "SELECT * FROM lorebook_entries WHERE lorebook_id = ? ORDER BY insertion_order ASC;",
            (lb_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

@app.delete("/api/lorebooks/{lb_id}")
async def delete_lorebook(lb_id: str):
    async with get_system_db() as conn:
        cur = await conn.execute("DELETE FROM lorebooks WHERE id = ?;", (lb_id,))
        await conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "Lorebook not found")
    return {"status": "deleted", "id": lb_id}

# ── Conversations ───────────────────────────────────────────────────────────
@app.post("/api/characters/{char_id}/conversations")
async def create_conversation(char_id: str, request: Request):
    conv_id = str(uuid.uuid4())
    async with get_system_db() as conn:
        async with conn.execute(
            "SELECT greeting FROM characters WHERE id = ?;", (char_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(404, "Character not found")
            greeting = row["greeting"] or "Hello."

        await conn.execute(
            "INSERT INTO conversations (id, character_id) VALUES (?, ?);",
            (conv_id, char_id),
        )
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, 'assistant', ?);",
            (str(uuid.uuid4()), conv_id, greeting),
        )
        await conn.execute(
            "UPDATE conversations SET message_count = 1 WHERE id = ?;", (conv_id,)
        )
        await conn.commit()
    return {"status": "success", "id": conv_id, "characterId": char_id, "greeting": greeting}

@app.get("/api/characters/{char_id}/conversations")
async def list_conversations(char_id: str):
    async with get_system_db() as conn:
        async with conn.execute("""
            SELECT id, title, created_at, updated_at, message_count
            FROM conversations
            WHERE character_id = ?
            ORDER BY updated_at DESC;
        """, (char_id,)) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

# ── Messages ────────────────────────────────────────────────────────────────
@app.get("/api/conversations/{conv_id}/messages")
async def get_messages(conv_id: str):
    async with get_system_db() as conn:
        async with conn.execute("""
            SELECT id, role, content, created_at
            FROM messages
            WHERE conversation_id = ?
            ORDER BY created_at ASC;
        """, (conv_id,)) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

@app.post("/api/conversations/{conv_id}/messages")
async def save_message(conv_id: str, request: Request):
    data = await request.json()
    role = data.get("role")
    content = (data.get("content") or "").strip()
    if role not in ("user", "assistant", "system"):
        raise HTTPException(400, "Invalid role")
    if not content:
        raise HTTPException(400, "Empty content")

    msg_id = str(uuid.uuid4())
    async with get_system_db() as conn:
        async with conn.execute(
            "SELECT id FROM conversations WHERE id = ?;", (conv_id,)
        ) as cursor:
            if not await cursor.fetchone():
                raise HTTPException(404, "Conversation not found")
        await conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, ?, ?);",
            (msg_id, conv_id, role, content),
        )
        await conn.execute("""
            UPDATE conversations
            SET updated_at = DATETIME('now'), message_count = message_count + 1
            WHERE id = ?;
        """, (conv_id,))
        await conn.commit()
    return {"status": "success", "id": msg_id}

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CHANNEL_BLOCK_RE = re.compile(
    r"<\|?channel\|?>\s*(?:final|analysis|thought|commentary)?\s*<\|?channel\|?>",
    re.IGNORECASE,
)
_STRAY_TAGS_RE = re.compile(r"(?:</?think>|<\|?channel\|?>)", re.IGNORECASE)

def sanitize_llm_output(text: str) -> str:
    if not text:
        return ""
    text = _THINK_BLOCK_RE.sub("", text)
    text = _CHANNEL_BLOCK_RE.sub("", text)
    text = _STRAY_TAGS_RE.sub("", text)
    return text.strip()

def resolve_session_ids(request: Request, payload: dict) -> tuple[str, str]:
    parent_id = (
        request.headers.get("x-parent-id")
        or payload.get("user")
    )
    session_id = request.headers.get("x-session-id") or parent_id

    if not parent_id:
        messages = payload.get("messages", [])
        sys_msg = next(
            (m.get("content", "") for m in messages if m.get("role") == "system"),
            ""
        )
        if isinstance(sys_msg, str) and sys_msg.strip():
            digest = hashlib.sha256(sys_msg.strip()[:500].encode("utf-8")).hexdigest()[:12]
            parent_id = f"agna_{digest}"
            session_id = session_id or parent_id
        else:
            parent_id = "default_session"
            session_id = "default_session"

    return parent_id, session_id

@app.post("/v1/chat/completions")
async def proxy_chat_completions(request: Request, credentials: HTTPAuthorizationCredentials = Depends(verify_proxy_key)):
    payload = await request.json()
    requested_model = str(payload.get("model", "")).strip().lower()
    target_role = MODEL_ROLE_MAP.get(requested_model, "chat")

    await broadcast_log("INGRESS", f"Payload intercepted (Requested: '{requested_model}' -> Target Role: '{target_role}').")

    target_url = None
    api_key = ""
    upstream_model_name = None

    async with get_system_db() as conn:
        async with conn.execute("""
            SELECT p.base_url, p.api_key, m.model_name
            FROM upstream_models m
            JOIN upstream_providers p ON m.provider_id = p.id
            WHERE LOWER(m.model_name) = ? AND m.is_active = 1 AND p.enabled = 1
            ORDER BY m.created_at DESC LIMIT 1;
        """, (requested_model,)) as cursor:
            row = await cursor.fetchone()

        if not row:
            async with conn.execute("""
                SELECT p.base_url, p.api_key, m.model_name
                FROM upstream_models m
                JOIN upstream_providers p ON m.provider_id = p.id
                WHERE m.target_role = ? AND m.is_active = 1 AND p.enabled = 1
                ORDER BY m.created_at DESC LIMIT 1;
            """, (target_role,)) as cursor:
                row = await cursor.fetchone()

        if not row and target_role != "chat":
            async with conn.execute("""
                SELECT p.base_url, p.api_key, m.model_name
                FROM upstream_models m
                JOIN upstream_providers p ON m.provider_id = p.id
                WHERE m.is_active = 1 AND p.enabled = 1
                ORDER BY m.created_at DESC LIMIT 1;
            """) as cursor:
                row = await cursor.fetchone()

        if not row:
            async with conn.execute("""
                SELECT base_url, api_key FROM upstream_providers
                WHERE enabled = 1
                ORDER BY created_at DESC LIMIT 1;
            """) as cursor:
                row = await cursor.fetchone()

        if row:
            row_dict = dict(row)
            base_url = row_dict["base_url"].rstrip("/")
            if base_url.endswith("/chat/completions"):
                target_url = base_url
            elif base_url.endswith("/v1"):
                target_url = f"{base_url}/chat/completions"
            else:
                target_url = f"{base_url}/v1/chat/completions"
            api_key = row_dict["api_key"]
            upstream_model_name = row_dict.get("model_name")

    if not target_url:
        err_msg = f"No active upstream provider configured for role '{target_role}'. Please add one in Integrations Hub."
        logger.error(err_msg)
        await broadcast_log("ERROR", err_msg)

        async def error_generator():
            yield f'data: {json.dumps({"error": err_msg})}\n\n'.encode("utf-8")

        return StreamingResponse(error_generator(), media_type="text/event-stream")

    if upstream_model_name:
        payload["model"] = upstream_model_name
    elif payload.get("model") in MODEL_ROLE_MAP and "/" not in payload.get("model", ""):
        payload["model"] = "gpt-4o-mini"

    parent_id, session_id = resolve_session_ids(request, payload)
    if not payload.get("model"):
        payload["model"] = "gpt-4o-mini"

    # ── Server-enforced persona injection + {{char}}/{{user}} macros ────────
    char_id = request.headers.get("x-parent-id")
    if target_role == "chat" and char_id:
        async with get_system_db() as conn:
            async with conn.execute(
                "SELECT name, system_prompt FROM characters WHERE id = ?;", (char_id,)
            ) as cursor:
                char_row = await cursor.fetchone()
        if char_row:
            user_name = request.headers.get("x-user-name") or "User"
            resolved_prompt = apply_macros(char_row["system_prompt"], char_row["name"], user_name)
            existing = payload.get("messages", [])
            non_system = [m for m in existing if m.get("role") != "system"]
            payload["messages"] = [
                {"role": "system", "content": resolved_prompt}
            ] + non_system

    if target_role == "chat":
        await broadcast_log("VECTOR", f"Scanning pgvector for session: {session_id}")
        enriched_payload = await inject_memory_context(session_id, payload)
        await broadcast_log("INJECT", "Memory context woven into payload.")
    else:
        enriched_payload = payload

    headers = {
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:59056",
        "X-Title": "Mimir Engine"
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    async def stream_generator():
        MAX_RETRIES = 2
        retry_count = 0
        success = False
        full_response_text = ""
        active_model = payload.get("model", "unknown-upstream")

        # Extract last user message for two-sided embedding
        user_text = ""
        for m in reversed(enriched_payload.get("messages", [])):
            if m.get("role") == "user":
                c = m.get("content", "")
                if isinstance(c, str):
                    user_text = c
                elif isinstance(c, list):
                    user_text = " ".join(
                        p.get("text", "") for p in c
                        if isinstance(p, dict) and p.get("type") == "text"
                    )
                break
        clean_user = user_text.strip()

        while retry_count <= MAX_RETRIES and not success:
            byte_buffer = b""
            full_response_text = ""
            try:
                async with http_client.stream("POST", target_url, json=enriched_payload, headers=headers) as response:
                    if response.status_code >= 400:
                        error_body = await response.aread()
                        error_str = error_body.decode("utf-8", errors="replace")
                        if "context_length_exceeded" in error_str or "exceeds" in error_str or response.status_code == 413:
                            if retry_count < MAX_RETRIES and len(enriched_payload.get("messages", [])) > 2:
                                enriched_payload["messages"].pop(1)
                                retry_count += 1
                                continue
                        raise HTTPException(status_code=response.status_code, detail=error_str)

                    success = True
                    async for chunk in response.aiter_bytes():
                        yield chunk
                        byte_buffer += chunk
                        while b"\n" in byte_buffer:
                            raw_line, byte_buffer = byte_buffer.split(b"\n", 1)
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if line.startswith("data: ") and line != "data: [DONE]":
                                try:
                                    data = json.loads(line[6:])
                                    delta = data.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                    if delta:
                                        full_response_text += delta
                                except Exception:
                                    pass

                    if byte_buffer:
                        line = byte_buffer.decode("utf-8", errors="replace").strip()
                        if line.startswith("data: ") and line != "data: [DONE]":
                            try:
                                data = json.loads(line[6:])
                                delta = data.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                if delta:
                                    full_response_text += delta
                            except Exception:
                                pass

                if success and target_role == "chat":
                    clean_assistant = sanitize_llm_output(full_response_text)

                    embed_tasks = [
                        generate_embedding(clean_user) if clean_user else asyncio.sleep(0, result=None),
                        generate_embedding(clean_assistant) if clean_assistant else asyncio.sleep(0, result=None),
                    ]
                    eu, ea = await asyncio.gather(*embed_tasks)

                    persist_tasks = []
                    if clean_user and eu is not None:
                        u_doc_id = str(uuid.uuid4())
                        persist_tasks.append(save_memory_chunk(
                            doc_id=u_doc_id,
                            parent_id=parent_id,
                            session_id=session_id,
                            persona="User",
                            text_id=f"user_{u_doc_id[:12]}",
                            content=clean_user,
                            embedding=eu,
                            metadata={"role": target_role, "source": "user"},
                        ))
                    if clean_assistant and ea is not None:
                        a_doc_id = str(uuid.uuid4())
                        persist_tasks.append(save_memory_chunk(
                            doc_id=a_doc_id,
                            parent_id=parent_id,
                            session_id=session_id,
                            persona="Assistant",
                            text_id=f"assistant_{a_doc_id[:12]}",
                            content=clean_assistant,
                            embedding=ea,
                            metadata={"source_model": active_model, "role": target_role},
                        ))
                    if persist_tasks:
                        await asyncio.gather(*persist_tasks)

            except Exception as e:
                if retry_count >= MAX_RETRIES or (isinstance(e, HTTPException) and e.status_code < 400):
                    err_msg = str(e.detail) if isinstance(e, HTTPException) else str(e)
                    yield f'data: {json.dumps({"error": err_msg})}\n\n'.encode("utf-8")
                    break
                retry_count += 1
                await asyncio.sleep(1)

    return StreamingResponse(stream_generator(), media_type="text/event-stream")

@app.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def proxy_openai_routes(path: str, request: Request, credentials: HTTPAuthorizationCredentials = Depends(verify_proxy_key)):
    if path == "models" and request.method == "GET":
        return JSONResponse({
            "object": "list",
            "data": [
                {"id": "mimir-proxy", "object": "model", "created": 0, "owned_by": "mimir"},
                {"id": "mimir-vibe", "object": "model", "created": 0, "owned_by": "mimir"},
                {"id": "mimir-agent", "object": "model", "created": 0, "owned_by": "mimir"},
                {"id": "google/gemma-4-26b-a4b-it:free", "object": "model", "created": 0, "owned_by": "openrouter"},
                {"id": "cohere/north-mini-code:free", "object": "model", "created": 0, "owned_by": "openrouter"},
                {"id": "xingchen-agi/xing4.0-29b-a4b:free", "object": "model", "created": 0, "owned_by": "openrouter"}
            ]
        })

    return JSONResponse(status_code=404, content={"error": "Endpoint not found in Mimir Engine"})

@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    file_path = os.path.join("dist", full_path)
    if os.path.exists(file_path) and os.path.isfile(file_path):
        return FileResponse(file_path)
    return FileResponse("dist/index.html")

if os.path.exists("dist"):
    app.mount("/", StaticFiles(directory="dist", html=True), name="static")
