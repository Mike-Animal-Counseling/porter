"""Bind, stage and switch the Postgres index without mixing vector spaces."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os

import asyncpg

from .config import settings
from .db import create_pool, run_migrations
from .embeddings import (
    EMBEDDING_DIM,
    Embedder,
    HashEmbedder,
    HttpEmbedder,
    OpenAIEmbedder,
    build_embedder_from_settings,
)

_eligible = "m.embedding IS NOT NULL AND NOT m.encrypted"
_digest = "digest(m.content, 'sha256')"


async def describe_space(embedder: Embedder) -> str:
    if embedder.dim != EMBEDDING_DIM:
        raise RuntimeError(f"The Postgres index requires {EMBEDDING_DIM}-dimensional embeddings.")

    if isinstance(embedder, HttpEmbedder):
        # No memory data is sent during startup. Pin the reported model for later responses.
        await embedder.aembed_one("Porter embedding compatibility check")
        embedder.expected_model = embedder.model_id
    model = (
        "porter-token-hash-v1"
        if isinstance(embedder, HashEmbedder)
        else getattr(embedder, "model_id", getattr(embedder, "MODEL_ID", type(embedder).__name__))
    )
    encoding = (
        "truncate-pad-v1"
        if isinstance(embedder, OpenAIEmbedder)
        else "remote-v1"
        if isinstance(embedder, HttpEmbedder)
        else "local-v1"
    )
    revision = os.getenv("PORTER_EMBEDDING_REVISION", "default")
    return hashlib.sha256(
        json.dumps([model, encoding, revision, embedder.dim]).encode()
    ).hexdigest()


async def require_active_space(
    pool: asyncpg.Pool, embedder: Embedder, *, adopt: bool = False
) -> str:
    space = await describe_space(embedder)
    async with pool.acquire() as conn, conn.transaction():
        active = await conn.fetchval("SELECT active_space FROM porter_embedding_index FOR UPDATE")
        if active == space:
            return space
        if active is not None:
            raise RuntimeError(
                "The configured embedder does not match the active index. Stage and activate a rebuild first."
            )
        if not adopt and await conn.fetchval(
            f"SELECT EXISTS(SELECT 1 FROM memories m WHERE {_eligible})"
        ):
            raise RuntimeError(
                "The existing index is unversioned. Adopt its known embedder or stage and activate a rebuild."
            )
        await conn.execute("UPDATE porter_embedding_index SET active_space = $1", space)
    return space


async def stage(pool: asyncpg.Pool, embedder: Embedder, space: str) -> int:
    count = 0
    cursor = None
    while True:
        rows = await pool.fetch(
            f"""
            SELECT m.id, m.content, {_digest} AS digest
            FROM memories m
            LEFT JOIN porter_embedding_candidates c ON c.space = $1 AND c.memory_id = m.id
            WHERE {_eligible} AND ($2::uuid IS NULL OR m.id > $2)
              AND c.content_digest IS DISTINCT FROM {_digest}
            ORDER BY m.id LIMIT 32
            """,
            space,
            cursor,
        )
        if not rows:
            return count
        vectors = await asyncio.to_thread(embedder.embed, [row["content"] for row in rows])
        if len(vectors) != len(rows) or any(
            len(vec) != EMBEDDING_DIM or not all(math.isfinite(x) for x in vec) for vec in vectors
        ):
            raise RuntimeError("Candidate embedder returned an invalid vector batch.")
        await pool.executemany(
            """
            INSERT INTO porter_embedding_candidates (space, memory_id, content_digest, embedding)
            VALUES ($1, $2, $3, $4::text::vector)
            ON CONFLICT (space, memory_id) DO UPDATE
              SET embedding = EXCLUDED.embedding, content_digest = EXCLUDED.content_digest
            """,
            [
                (space, row["id"], row["digest"], json.dumps(vec))
                for row, vec in zip(rows, vectors, strict=True)
            ],
        )
        count += len(rows)
        cursor = rows[-1]["id"]


async def activate(pool: asyncpg.Pool, space: str) -> None:
    async with pool.acquire() as conn, conn.transaction():
        active = await conn.fetchval("SELECT active_space FROM porter_embedding_index FOR UPDATE")
        if active == space:
            return
        # Serialize the final completeness check and replacement with memory writes.
        await conn.execute("LOCK TABLE memories IN SHARE ROW EXCLUSIVE MODE")
        missing = await conn.fetchval(
            f"""
            SELECT EXISTS (
                SELECT 1 FROM memories m LEFT JOIN porter_embedding_candidates c
                ON c.space = $1 AND c.memory_id = m.id
                WHERE {_eligible} AND c.content_digest IS DISTINCT FROM {_digest}
            )
            """,
            space,
        )
        if missing:
            raise RuntimeError(
                "Candidate index is incomplete or stale. Stage again before activation."
            )
        if active is not None:
            await conn.execute(
                f"""
                INSERT INTO porter_embedding_candidates (space, memory_id, content_digest, embedding)
                SELECT $1, m.id, {_digest}, m.embedding FROM memories m WHERE {_eligible}
                ON CONFLICT (space, memory_id) DO UPDATE
                  SET embedding = EXCLUDED.embedding, content_digest = EXCLUDED.content_digest
                """,
                active,
            )
        await conn.execute(
            f"""
            UPDATE memories m SET embedding = c.embedding
            FROM porter_embedding_candidates c
            WHERE c.space = $1 AND c.memory_id = m.id AND {_eligible}
            """,
            space,
        )
        await conn.execute("UPDATE porter_embedding_index SET active_space = $1", space)
        await conn.execute("DELETE FROM porter_embedding_candidates WHERE space = $1", space)


async def _run(action: str) -> None:
    await run_migrations(settings.database_url)
    embedder = build_embedder_from_settings()
    pool = await create_pool(settings.database_url)
    try:
        if action == "adopt-current":
            await require_active_space(pool, embedder, adopt=True)
            print("Registered the existing index with the configured embedding model.")
            return
        space = await describe_space(embedder)
        if action == "stage":
            print(f"Staged {await stage(pool, embedder, space)} vectors.")
        else:
            await activate(pool, space)
            print("Activated the configured embedding model's index.")
    finally:
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["adopt-current", "stage", "activate"])
    asyncio.run(_run(parser.parse_args().action))


if __name__ == "__main__":
    main()
