"""PostgreSQL async adapter for healthcare agent inference logging."""

import logging
import os

logger = logging.getLogger("healthcare.db")

_pool = None


async def init_pool():
    global _pool
    host = os.environ.get("POSTGRES_HOST", "")
    if not host:
        logger.info("No POSTGRES_HOST set — database logging disabled")
        return

    import asyncpg
    dsn = (
        f"postgresql://{os.environ.get('POSTGRES_USER', 'triforce')}"
        f":{os.environ.get('POSTGRES_PASSWORD', 'dev-only')}"
        f"@{host}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'triforce')}"
    )
    try:
        _pool = await asyncpg.create_pool(dsn, min_size=1, max_size=5, command_timeout=10)
        async with _pool.acquire() as connection:
            async with connection.transaction():
                # Both replicas may start together. Keep migration atomic and serialized.
                await connection.execute("SELECT pg_advisory_xact_lock(781203)")
                await connection.execute("""
                    CREATE TABLE IF NOT EXISTS inference_log (
                        id BIGSERIAL PRIMARY KEY, agent_name TEXT, model TEXT,
                        task_type TEXT, latency_ms DOUBLE PRECISION,
                        accelerator TEXT DEFAULT 'cpu', input_tokens INTEGER DEFAULT 0,
                        output_tokens INTEGER DEFAULT 0, kv_cache_hit BOOLEAN DEFAULT false,
                        created_at TIMESTAMPTZ DEFAULT now());
                    ALTER TABLE inference_log ADD COLUMN IF NOT EXISTS agent_name TEXT;
                    ALTER TABLE inference_log ADD COLUMN IF NOT EXISTS input_tokens INTEGER DEFAULT 0;
                    ALTER TABLE inference_log ADD COLUMN IF NOT EXISTS output_tokens INTEGER DEFAULT 0;
                    ALTER TABLE inference_log ADD COLUMN IF NOT EXISTS cost_estimate NUMERIC(10,6);
                    CREATE INDEX IF NOT EXISTS idx_inference_log_agent_created
                        ON inference_log (agent_name, created_at DESC);
                    CREATE TABLE IF NOT EXISTS classification_cache (
                        text_hash TEXT PRIMARY KEY, classification TEXT NOT NULL,
                        confidence FLOAT DEFAULT 1.0, hit_count INTEGER DEFAULT 0,
                        created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now());
                    CREATE TABLE IF NOT EXISTS applied_migrations (
                        name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now());
                    INSERT INTO applied_migrations(name) VALUES ('002_inference_log_columns')
                        ON CONFLICT DO NOTHING;
                """)
        logger.info("PostgreSQL pool initialized")
    except Exception as e:
        logger.warning("PostgreSQL connection failed: %s", e)
        if _pool:
            await _pool.close()
            _pool = None


async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


async def log_inference(agent_name: str, model: str, task_type: str,
                        latency_ms: int, accelerator: str = "cpu",
                        input_tokens: int = 0, output_tokens: int = 0,
                        kv_cache_hit: bool = False):
    if not _pool:
        return
    try:
        await _pool.execute(
            """INSERT INTO inference_log
               (agent_name, model, task_type, latency_ms, accelerator,
                input_tokens, output_tokens, kv_cache_hit)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
            agent_name, model, task_type, latency_ms, accelerator,
            input_tokens, output_tokens, kv_cache_hit,
        )
    except Exception as e:
        logger.warning("Failed to log inference: %s", e)


async def get_inference_stats(window_minutes: int = 5):
    if not _pool:
        return {}
    try:
        row = await _pool.fetchrow(
            """SELECT
                COUNT(*) as total_requests,
                COALESCE(percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms), 0) as median_latency_ms,
                COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms), 0) as p95_latency_ms,
                COUNT(*) FILTER (WHERE accelerator = 'cpu') as cpu_requests,
                COUNT(*) FILTER (WHERE accelerator = 'gpu') as gpu_requests,
                COUNT(*) FILTER (WHERE kv_cache_hit = true) as cache_hits,
                COALESCE(SUM(input_tokens), 0) as total_input_tokens,
                COALESCE(SUM(output_tokens), 0) as total_output_tokens
               FROM inference_log
               WHERE created_at > now() - make_interval(mins => $1)""",
            window_minutes
        )
        last = await _pool.fetchrow(
            "SELECT latency_ms, model, task_type FROM inference_log ORDER BY created_at DESC LIMIT 1"
        )
        total = row["total_requests"]
        return {
            "total_requests": total,
            "avg_latency_ms": float(row["median_latency_ms"]),
            "p95_latency_ms": float(row["p95_latency_ms"]),
            "cpu_requests": row["cpu_requests"],
            "gpu_requests": row["gpu_requests"],
            "kv_cache_hit_rate": row["cache_hits"] / total if total > 0 else 0,
            "total_input_tokens": row["total_input_tokens"],
            "total_output_tokens": row["total_output_tokens"],
            "last_request_ms": last["latency_ms"] if last else 0,
            "last_request_model": last["model"] if last else "",
            "window_minutes": window_minutes,
        }
    except Exception as e:
        logger.warning("Failed to get stats: %s", e)
        return {}
