"""The internal HTTP API on port 8081 that the backend uses to index and
search knowledge base collections.
"""
import hmac
import os

import knowledge
from knowledge import (
    _COLLECTION_NAME_RE,
    _ensure_chunks_table,
    do_reindex,
    get_embedding_model,
)


def _admin_request_authorized(request) -> bool:
    """HTTP Basic gate for the admin API.

    Same trust principal as the backend's ``require_internal_auth``: the
    segregated INTERNAL_AUTH service credentials (WEBHOOK_AUTH fallback,
    mirroring ``_internal_auth()``). Fail-closed: unconfigured credentials
    reject every request rather than leaving the reindex/search/interaction
    surface open, since these endpoints read and write caller memory, not
    just product KB.
    """
    import base64 as _b64

    expected_user = os.getenv('INTERNAL_AUTH_USER') or os.getenv('WEBHOOK_AUTH_USER')
    expected_pw = os.getenv('INTERNAL_AUTH_PASSWORD') or os.getenv('WEBHOOK_AUTH_PASSWORD')
    if not expected_user or not expected_pw:
        print(
            '[admin_api] rejecting request: INTERNAL_AUTH_*/WEBHOOK_AUTH_* not '
            'configured; admin API is fail-closed.',
            flush=True,
        )
        return False
    header = request.headers.get('authorization') or ''
    if not header.lower().startswith('basic '):
        return False
    try:
        decoded = _b64.b64decode(header[6:].strip()).decode('utf-8')
        user, _, pw = decoded.partition(':')
        # Compare as bytes: hmac.compare_digest raises TypeError on str with
        # any non-ASCII character, which would turn a wrong-credential 401
        # into a 500, and would break every admin call outright if the
        # operator chose a non-ASCII password.
        return (
            hmac.compare_digest(user.encode('utf-8'), expected_user.encode('utf-8'))
            and hmac.compare_digest(pw.encode('utf-8'), expected_pw.encode('utf-8'))
        )
    except Exception:
        return False


def start_admin_api():
    """Start a lightweight FastAPI server for admin operations (reindex)."""
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    import uvicorn

    admin_app = FastAPI(title="AI Agents Admin API")

    def _reject_unauthorized(request):
        """None when authorized; a 401 response otherwise. /admin/health
        stays open for container healthchecks; it returns no data."""
        if _admin_request_authorized(request):
            return None
        return JSONResponse(
            {'error': 'unauthorized'},
            status_code=401,
            headers={'WWW-Authenticate': 'Basic realm="ai-agents-admin"'},
        )

    @admin_app.post("/reindex")
    async def reindex(request: Request):
        denied = _reject_unauthorized(request)
        if denied is not None:
            return denied
        try:
            data = await request.json()
            collection_name = data.get('collection_name')
            documents = data.get('documents', [])

            if not collection_name:
                return JSONResponse({'error': 'collection_name is required'}, status_code=400)
            # The collection name is interpolated into SQL identifiers
            # (chunks_{name}), so apply the same guard do_search has. Without
            # it this endpoint is open to SQL-identifier injection.
            if not _COLLECTION_NAME_RE.match(collection_name):
                return JSONResponse({'error': 'invalid collection_name'}, status_code=400)
            if not documents:
                return JSONResponse({'error': 'No documents provided'}, status_code=400)
            if not knowledge.DATABASE_URL:
                return JSONResponse({'error': 'DATABASE_URL not configured'}, status_code=500)

            chunks_indexed = do_reindex(collection_name, documents, knowledge.DATABASE_URL)

            return JSONResponse({
                'success': True,
                'collection_name': collection_name,
                'documents_processed': len(documents),
                'chunks_indexed': chunks_indexed,
            })
        except Exception as e:
            import traceback
            traceback.print_exc()
            return JSONResponse({'error': f'{type(e).__name__} (details in the ai-agents log)'},
                                status_code=500)

    @admin_app.post("/search")
    async def search(request: Request):
        denied = _reject_unauthorized(request)
        if denied is not None:
            return denied
        try:
            data = await request.json()
            collection_name = data.get('collection_name')
            query = (data.get('query') or '').strip()
            top_k = data.get('top_k', 5)

            if not collection_name:
                return JSONResponse({'error': 'collection_name is required'}, status_code=400)
            if not query:
                return JSONResponse({'error': 'query is required'}, status_code=400)
            if not isinstance(top_k, int) or top_k < 1 or top_k > 50:
                top_k = 5
            if not knowledge.DATABASE_URL:
                return JSONResponse({'error': 'DATABASE_URL not configured'}, status_code=500)

            results = knowledge.do_search(collection_name, query, top_k, knowledge.DATABASE_URL)
            return JSONResponse({
                'success': True,
                'collection_name': collection_name,
                'query': query,
                'results': results,
            })
        except ValueError as e:
            return JSONResponse({'error': str(e)}, status_code=400)
        except Exception as e:
            import traceback
            traceback.print_exc()
            return JSONResponse({'error': f'{type(e).__name__} (details in the ai-agents log)'},
                                status_code=500)

    @admin_app.post("/index-interaction")
    async def index_interaction(request: Request):
        """Single-document upsert into an interaction-history collection.

        Auth-gated like every admin endpoint: this one WRITES caller
        memory that later renders into prompts; poisoning it is prompt
        injection with a paper trail.

        Called by the backend at call end with one summary doc per call,
        keyed by metadata.call_id (re-posting the same call replaces its
        row). Unlike /reindex this never drops the collection; it's an
        incremental writer for the per-workspace caller-history index.
        """
        denied = _reject_unauthorized(request)
        if denied is not None:
            return denied
        try:
            data = await request.json()
            collection_name = data.get('collection_name')
            content = (data.get('content') or '').strip()
            metadata = data.get('metadata') or {}

            if not collection_name or not _COLLECTION_NAME_RE.match(collection_name):
                return JSONResponse({'error': 'invalid collection_name'}, status_code=400)
            if not content:
                return JSONResponse({'error': 'content is required'}, status_code=400)
            if not str(metadata.get('call_id') or '').strip():
                return JSONResponse({'error': 'metadata.call_id is required'}, status_code=400)
            if not str(metadata.get('contact_id') or '').strip():
                return JSONResponse({'error': 'metadata.contact_id is required'}, status_code=400)
            if not knowledge.DATABASE_URL:
                return JSONResponse({'error': 'DATABASE_URL not configured'}, status_code=500)

            model = get_embedding_model()
            if model is None:
                return JSONResponse({'error': 'embedding model unavailable'}, status_code=503)

            import json as _json

            import psycopg2
            embedding = model.encode([content])[0].tolist()
            table_name = f"chunks_{collection_name}"
            conn = psycopg2.connect(knowledge.DATABASE_URL)
            try:
                cur = conn.cursor()
                # DDL in its own transaction: table, then the partial unique
                # expression index that makes the write below a real upsert
                # (DELETE then INSERT races under concurrent finalizers).
                _ensure_chunks_table(cur, table_name)
                index_name = f"uq_{table_name}_call_id"
                cur.execute("SELECT to_regclass(%s)", (index_name,))
                if cur.fetchone()[0] is None:
                    # Once per collection: rows written before the index
                    # existed may already be duplicated by call_id, which
                    # would make CREATE UNIQUE INDEX fail. Collapse them
                    # (newest id wins) and then create the index. Gated on
                    # index absence so the O(n^2)-ish self-join never runs
                    # on the steady-state path, since this endpoint fires on
                    # every call end.
                    cur.execute(
                        f"DELETE FROM {table_name} a USING {table_name} b "
                        f"WHERE a.id < b.id "
                        f"AND a.metadata->>'call_id' IS NOT NULL "
                        f"AND a.metadata->>'call_id' = b.metadata->>'call_id'"
                    )
                    cur.execute(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
                        f"ON {table_name} (((metadata->>'call_id'))) "
                        f"WHERE metadata->>'call_id' IS NOT NULL"
                    )
                conn.commit()

                cur.execute(
                    f"INSERT INTO {table_name} "
                    f"(content, processed_content, embedding, filename, section, "
                    f"tags, metadata, metadata_text) "
                    f"VALUES (%s, %s, %s::vector, %s, %s, %s::jsonb, %s::jsonb, %s) "
                    f"ON CONFLICT ((metadata->>'call_id')) "
                    f"WHERE metadata->>'call_id' IS NOT NULL "
                    f"DO UPDATE SET "
                    f"content = EXCLUDED.content, "
                    f"processed_content = EXCLUDED.processed_content, "
                    f"embedding = EXCLUDED.embedding, "
                    f"metadata = EXCLUDED.metadata, "
                    f"metadata_text = EXCLUDED.metadata_text, "
                    f"created_at = NOW()",
                    (
                        content,
                        content.lower(),
                        embedding,
                        f"call-{metadata['call_id']}",
                        'interaction',
                        _json.dumps([]),
                        _json.dumps({k: str(v) for k, v in metadata.items()}),
                        content.lower(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
            return JSONResponse({'success': True, 'collection_name': collection_name})
        except Exception as e:
            import traceback
            traceback.print_exc()
            return JSONResponse({'error': f'{type(e).__name__} (details in the ai-agents log)'},
                                status_code=500)

    @admin_app.get("/admin/health")
    async def admin_health():
        return {"status": "healthy", "service": "ai-agents-admin"}

    # Pre-warm the embedding model so the first /reindex or /search call doesn't
    # eat the 10-30s cold load. Without this, the first request hits the Flask
    # proxy's 10s timeout and returns 503 even though /search succeeds.
    try:
        get_embedding_model()
    except Exception as e:
        print(f"[admin_api] Pre-warm of embedding model failed (non-fatal): {e}", flush=True)

    uvicorn.run(admin_app, host="0.0.0.0", port=8081, log_level="info")
