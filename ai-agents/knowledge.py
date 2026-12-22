"""The knowledge base: embedding and indexing documents, vector search, the
per-agent collection assignments, and what is loaded into a prompt before
the first turn.
"""
import json
import os
import re
import threading
import time
from signalwire.core.function_result import FunctionResult

from backend_link import (
    BACKEND_URL,
    _internal_auth,
)
from caller_speech import (
    _fillers,
)


DATABASE_URL = os.getenv('DATABASE_URL', '')
EMBEDDING_MODEL_NAME = 'sentence-transformers/all-MiniLM-L6-v2'
EMBEDDING_DIM = 384

# Defends against SQL injection where collection_name is interpolated into
# the chunks_<name> table identifier (psycopg2 can't parameterize idents).
_COLLECTION_NAME_RE = re.compile(r'^[a-zA-Z0-9_-]+$')

# Cosine-similarity floor for search_knowledge results. Nearest-neighbour
# search always returns its k nearest rows, however far away they are, so
# without a floor an off-topic question ("what time do you close?", "how do
# I file my taxes?") comes back as five confident-looking knowledge-base
# excerpts under a preamble telling the model to answer from them. The model
# then makes things up, and the no-results guidance (offer a human instead
# of guessing) never fires.
#
# Measured against the seeded product KB with all-MiniLM-L6-v2: on-topic
# questions scored 0.49-0.69, clearly off-topic ones 0.05-0.31. The gap is
# real but not wide, so this sits nearer the noise: a marginal excerpt the
# model can ignore costs less than wrongly telling a caller we have nothing.
# Re-measure if the embedding model changes; the scale of these numbers is
# model-specific.
KB_MIN_SCORE = 0.30

# A knowledge-base collection up to this size rides in the specialist's
# prompt whole (preload_collection_knowledge), so no answer depends on the
# model electing a search_knowledge call. The stock collections are about
# 14,000 characters each (~3,500 tokens). A bigger collection falls back to
# the passages matching the caller's reason plus the search tool.
KB_PRELOAD_MAX_CHARS = 20000

# Global embedding model (loaded lazily)
_embedding_model = None


def get_embedding_model():
    """Lazily load the sentence-transformers embedding model."""
    global _embedding_model
    if _embedding_model is None:
        try:
            from sentence_transformers import SentenceTransformer
            print(f"Loading embedding model: {EMBEDDING_MODEL_NAME}...", flush=True)
            _embedding_model = SentenceTransformer(EMBEDDING_MODEL_NAME)
            print("Embedding model loaded successfully.", flush=True)
        except ImportError:
            print("Warning: sentence-transformers not installed. Reindex will not work.", flush=True)
            return None
    return _embedding_model


def chunk_text(text, max_sentences=5):
    """Split text into chunks of max_sentences sentences."""
    sentences = re.split(r'(?<=[.!?])\s+', text.strip())
    chunks = []
    for i in range(0, len(sentences), max_sentences):
        chunk = ' '.join(sentences[i:i + max_sentences])
        if chunk.strip():
            chunks.append(chunk.strip())
    if not chunks and text.strip():
        chunks = [text.strip()]
    return chunks


def _ensure_chunks_table(cur, table_name):
    """Extensions + chunks table DDL shared by full reindex and the
    single-document interaction upsert."""
    cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
    cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS {table_name} (
            id SERIAL PRIMARY KEY,
            content TEXT NOT NULL,
            processed_content TEXT,
            embedding vector({EMBEDDING_DIM}),
            filename TEXT,
            section TEXT,
            tags JSONB DEFAULT '[]'::jsonb,
            metadata JSONB DEFAULT '{{}}'::jsonb,
            metadata_text TEXT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)


def do_reindex(collection_name, documents, connection_string):
    """Reindex documents into pgvector.

    Creates/updates the chunks_{collection_name} table with embeddings.
    """
    import psycopg2
    from psycopg2.extras import execute_values

    model = get_embedding_model()
    if model is None:
        raise RuntimeError("Embedding model not available")

    conn = psycopg2.connect(connection_string)
    cur = conn.cursor()

    table_name = f"chunks_{collection_name}"

    _ensure_chunks_table(cur, table_name)

    # Create collection_config table if needed
    cur.execute("""
        CREATE TABLE IF NOT EXISTS collection_config (
            collection_name TEXT PRIMARY KEY,
            model_name TEXT,
            embedding_dimensions INTEGER,
            chunking_strategy TEXT,
            languages JSONB,
            created_at TIMESTAMP DEFAULT NOW(),
            metadata JSONB DEFAULT '{}'::jsonb
        )
    """)

    # Clear existing chunks for this collection
    cur.execute(f"DELETE FROM {table_name}")

    # Process each document
    total_chunks = 0
    for doc in documents:
        chunks = chunk_text(doc['content'])
        if not chunks:
            continue

        # Generate embeddings for all chunks at once
        embeddings = model.encode(chunks)

        # Prepare values for bulk insert
        values = []
        for chunk_content, embedding in zip(chunks, embeddings):
            values.append((
                chunk_content,
                chunk_content.lower(),
                embedding.tolist(),
                doc['title'],
                doc['title'],
                json.dumps([]),
                json.dumps({'title': doc['title']}),
                doc['title'].lower(),
            ))

        execute_values(cur, f"""
            INSERT INTO {table_name}
            (content, processed_content, embedding, filename, section, tags, metadata, metadata_text)
            VALUES %s
        """, values, template="(%s, %s, %s::vector, %s, %s, %s::jsonb, %s::jsonb, %s)")

        total_chunks += len(chunks)

    # Update collection config
    cur.execute("""
        INSERT INTO collection_config (collection_name, model_name, embedding_dimensions, chunking_strategy)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (collection_name) DO UPDATE SET
            model_name = EXCLUDED.model_name,
            embedding_dimensions = EXCLUDED.embedding_dimensions,
            chunking_strategy = EXCLUDED.chunking_strategy
    """, (collection_name, EMBEDDING_MODEL_NAME, EMBEDDING_DIM, 'sentence'))

    # Create text search index if not exists. The pg_trgm extension may not
    # be installed on every environment. That's recoverable (vector search
    # still works without it), so log and carry on.
    try:
        cur.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_{collection_name}_content_trgm
            ON {table_name} USING gin (content gin_trgm_ops)
        """)
    except Exception as exc:
        print(f"trgm index creation skipped (non-fatal): {exc}", flush=True)

    conn.commit()
    cur.close()
    conn.close()

    print(f"Reindexed {total_chunks} chunks for collection '{collection_name}'", flush=True)
    return total_chunks


def do_search(collection_name, query, top_k, connection_string, contact_id=None):
    """Vector similarity search against chunks_<collection>. Returns [] if
    the chunks table doesn't exist, which is a normal state for an unindexed
    collection, not an error.

    ``contact_id`` restricts results to rows whose metadata carries that
    contact: the strict tenant/person filter for caller-history search. It is
    always server-derived (never model/caller input) at the call sites.
    """
    import psycopg2

    if not _COLLECTION_NAME_RE.match(collection_name):
        raise ValueError(f"Invalid collection_name: {collection_name!r}")

    model = get_embedding_model()
    if model is None:
        raise RuntimeError("Embedding model not available")

    query_embedding = model.encode([query])[0].tolist()
    table_name = f"chunks_{collection_name}"

    conn = psycopg2.connect(connection_string)
    try:
        cur = conn.cursor()
        cur.execute("SELECT to_regclass(%s)", (table_name,))
        if cur.fetchone()[0] is None:
            return []
        where_sql = ""
        params = [query_embedding]
        if contact_id is not None:
            where_sql = "WHERE metadata->>'contact_id' = %s "
            params.append(str(contact_id))
        params.extend([query_embedding, top_k])
        cur.execute(
            f"SELECT content, filename, section, metadata, "
            f"1 - (embedding <=> %s::vector) AS score "
            f"FROM {table_name} "
            f"{where_sql}"
            f"ORDER BY embedding <=> %s::vector LIMIT %s",
            tuple(params),
        )
        return [
            {
                'content': row[0],
                'filename': row[1],
                'section': row[2],
                'metadata': row[3],
                'score': float(row[4]),
            }
            for row in cur.fetchall()
        ]
    finally:
        cur.close()
        conn.close()


# ---------------------------------------------------------------------------
# Knowledge-base assignment cache
#
# KB bindings resolve per request inside the dynamic-config callback (see
# attach_knowledge_search), so an admin reassignment in Settings > Agents
# applies to new calls within _KB_TTL_SECONDS, with no container restart. The
# cache is stale-while-revalidate: requests never block on the backend; a
# failed refresh keeps serving the last good map and retries next window.
# ---------------------------------------------------------------------------
_KB_TTL_SECONDS = 30.0
_kb_cache = {'map': {}, 'fetched_at': 0.0}
_kb_refresh_lock = threading.Lock()
_kb_refreshing = False
_kb_last_logged = {}


def _fetch_kb_assignments():
    """GET the full agent-to-collection map from the backend's internal API.

    Uses the same segregated internal service credentials as the MCP gateway
    fetch (the admin-facing endpoint needs a user JWT, which the agents don't
    have). Returns None on any failure so
    callers keep the previous map instead of blanking a working one.
    """
    import requests
    auth = _internal_auth()
    try:
        resp = requests.get(
            f"{BACKEND_URL}/api/internal/agent-assignments",
            auth=auth,
            timeout=5,
        )
        if resp.ok:
            assignments = resp.json().get('assignments', [])
            return {
                a['agent_id']: a['collection_name']
                for a in assignments
                if a.get('agent_id') and a.get('collection_name')
            }
        print(f"Warning: agent-assignments fetch returned HTTP {resp.status_code}", flush=True)
    except Exception as e:
        print(f"Warning: agent-assignments fetch failed: {e}", flush=True)
    return None


def _refresh_kb_cache_async():
    """Kick a single-flight background refresh of the assignment cache."""
    global _kb_refreshing
    with _kb_refresh_lock:
        if _kb_refreshing:
            return
        _kb_refreshing = True

    def worker():
        global _kb_refreshing
        import time
        try:
            fresh = _fetch_kb_assignments()
            if fresh is not None:
                _kb_cache['map'] = fresh
            # Stamp even on failure so a down backend is retried once per
            # TTL window instead of on every request.
            _kb_cache['fetched_at'] = time.time()
        finally:
            with _kb_refresh_lock:
                _kb_refreshing = False

    threading.Thread(target=worker, daemon=True).start()


def get_kb_collection(agent_id):
    """Resolve an agent's assigned collection from the cache (never blocks)."""
    import time
    if time.time() - _kb_cache['fetched_at'] > _KB_TTL_SECONDS:
        _refresh_kb_cache_async()
    return _kb_cache['map'].get(agent_id)


def prime_kb_assignments():
    """Synchronously load assignments at boot so first calls bind correctly."""
    import time
    for attempt in range(3):
        fresh = _fetch_kb_assignments()
        if fresh is not None:
            _kb_cache['map'] = fresh
            _kb_cache['fetched_at'] = time.time()
            print(f"KB assignments primed: {fresh or '(none, fallbacks in effect)'}", flush=True)
            return
        time.sleep(2 * (attempt + 1))
    print(
        "Warning: KB assignments could not be primed; fallback collections "
        "serve until a background refresh succeeds.",
        flush=True,
    )


def _format_grounding_section(reason: str, results) -> str:
    """The KB passages that match the caller's stated reason, as the model
    should read them: this is what we know, answer from it, and anything it
    does not cover is a lookup or an honest "we don't have that", never a
    process improvised from general knowledge."""
    rows = [r for r in (results or []) if r.get('content')]
    if not rows:
        return ''
    lines = []
    for r in rows:
        section = r.get('section') or r.get('filename') or ''
        prefix = f"[{section}] " if section else ''
        lines.append(f"- {prefix}{str(r['content']).strip()}")
    return (
        f"The caller was transferred about: {reason.strip()}\n\n"
        "These company documents are the closest match. They describe THIS "
        "company's own products and policies - answer from them:\n\n"
        + "\n".join(lines)
        + "\n\nIf the caller's question is covered here, answer it directly "
        "in your first sentence. If it is not, call search_knowledge before "
        "saying anything you are not sure of. Never describe a process, policy "
        "or step that is not in company documents or a tool result.\n"
        "These policies apply ONLY to products in our catalog. If the caller's "
        "product is not one we sell, none of this applies to it: say we do not "
        "sell it, so we have no warranty, return or support terms for it, and "
        "offer the nearest product we do sell."
    )


# (collection, reason) -> (fetched_at, section). A call re-renders its
# specialist SWML rarely, but the same reason recurs across calls in a demo
# and the query is an embedding plus a pgvector scan.
_grounding_cache: dict = {}
_GROUNDING_TTL_SECONDS = 600


def preload_reason_grounding(agent, collection, body_params) -> None:
    """Put the KB passages for the caller's stated reason in the prompt.

    A model that must choose a tool call before it has anything to say will
    sometimes say something from nothing instead. Asked for the return
    process, the support specialist can skip search_knowledge, though the KB
    has a returns-policy document, and recite a generic list ending in
    "contact customer service". The catalog rides in the sales prompt for
    that reason; the passages matching this caller's reason ride in the
    specialist prompt for the same one.

    The reason comes from triage (global_data.reason on the transfer); no
    reason, no preload. One pgvector query per render, top 3 at
    KB_MIN_SCORE. Failures are non-fatal, since the search_knowledge tool
    is still bound.
    """
    if not collection or not DATABASE_URL:
        return
    if not getattr(agent, '_inbound_caller_memory', False):
        return  # specialists only; outbound agents carry human-vetted ctx
    body_params = body_params or {}
    # The callback also runs before every SWAIG execution, where no prompt is
    # rendered, so an embedding and pgvector query there is pure cost.
    # Function POSTs carry the function name; renders do not.
    if body_params.get('function'):
        return
    global_data = body_params.get('global_data') or {}
    reason = str(global_data.get('reason') or '').strip()
    if len(reason) < 4:
        return
    cache_key = (collection, reason.lower())
    now = time.time()
    cached = _grounding_cache.get(cache_key)
    if cached and now - cached[0] < _GROUNDING_TTL_SECONDS:
        section = cached[1]
    else:
        try:
            results = do_search(collection, reason, 3, DATABASE_URL)
            results = [r for r in results if r.get('score', 0) >= KB_MIN_SCORE]
            section = _format_grounding_section(reason, results)
        except Exception as e:
            print(f"reason grounding skipped ({collection}): {e}", flush=True)
            return
        _grounding_cache[cache_key] = (now, section)
        if len(_grounding_cache) > 512:
            _grounding_cache.clear()
    if not section:
        return
    try:
        agent.prompt_add_section("Company Knowledge For This Call", section)
    except Exception as e:
        print(f"reason grounding: prompt_add_section failed: {e}", flush=True)


def read_whole_collection(collection, connection_string, max_chars):
    """Every indexed passage of a collection as [(title, text)], documents
    in index order. [] when the collection has no index yet; None when it
    holds more than ``max_chars`` of text (too big to carry in a prompt)."""
    if not _COLLECTION_NAME_RE.match(collection):
        raise ValueError(f"Invalid collection_name: {collection!r}")
    import psycopg2

    table_name = f"chunks_{collection}"
    conn = psycopg2.connect(connection_string)
    try:
        cur = conn.cursor()
        cur.execute("SELECT to_regclass(%s)", (table_name,))
        if cur.fetchone()[0] is None:
            return []
        cur.execute(f"SELECT coalesce(sum(length(content)), 0) FROM {table_name}")
        if cur.fetchone()[0] > max_chars:
            return None
        cur.execute(f"SELECT filename, section, content FROM {table_name} ORDER BY id")
        rows = cur.fetchall()
    finally:
        conn.close()
    documents: dict = {}
    for filename, section, content in rows:
        text = str(content or '').strip()
        if text:
            documents.setdefault(filename or section or '', []).append(text)
    return [(title, ' '.join(parts)) for title, parts in documents.items()]


def _format_collection_section(documents) -> str:
    """The whole collection, framed as everything the knowledge base knows:
    a fact missing here is unknown, neither something to fill in nor proof
    that we don't offer it (otherwise "Can I buy an extended warranty?" gets
    "No, we do not offer one" from documents that never mention it)."""
    blocks = []
    for title, text in documents:
        blocks.append(f"### {title}\n{text}" if title else text)
    return (
        "This is our whole knowledge base: searching it will not find anything "
        "more. These documents describe THIS company's own products and "
        "policies. Answer from them.\n\n"
        + "\n\n".join(blocks)
        + "\n\nIf the caller asks about a policy, service, process or detail "
        "these documents do not mention, you do not know it - which is not "
        "the same as us not offering it. Say you don't have that detail on "
        "hand, give what the documents do say, and offer someone on the team "
        "who can check. Never say we do not offer something only because it "
        "is not written here, never fill the gap from general knowledge, and "
        "never answer with what is 'usually' or 'generally' true, in any "
        "language.\n"
        "These policies apply ONLY to products in our catalog. If the caller's "
        "product is not one we sell, none of this applies to it: say we do not "
        "sell it, so we have no warranty, return or support terms for it, and "
        "offer the nearest product we do sell."
    )


# collection -> (fetched_at, section or None). Short-lived: an admin's KB
# edit reaches new calls within a minute.
_collection_cache: dict = {}
_COLLECTION_TTL_SECONDS = 60


def preload_collection_knowledge(agent, collection, body_params) -> bool:
    """Put the agent's whole knowledge-base collection in the prompt when it
    is small enough (KB_PRELOAD_MAX_CHARS). True when it did, so the caller
    can skip the reason-matched passages it already contains.

    The reason preload only holds what matches the reason triage wrote (and
    the English-only embedding barely matches a reason in Spanish), so every
    other fact still needs the model to choose a lookup. It often doesn't:
    asked "¿Tienen garantía?", a specialist will answer "generally the
    warranty covers manufacturing defects" without searching. The catalog
    rides in the prompt for the same reason.
    """
    if not collection or not DATABASE_URL:
        return False
    # Renders only: the callback also runs before every SWAIG execution,
    # where no prompt is rendered (see preload_reason_grounding).
    if (body_params or {}).get('function'):
        return False
    now = time.time()
    cached = _collection_cache.get(collection)
    if cached and now - cached[0] < _COLLECTION_TTL_SECONDS:
        section = cached[1]
    else:
        try:
            documents = read_whole_collection(collection, DATABASE_URL, KB_PRELOAD_MAX_CHARS)
        except Exception as e:
            print(f"collection preload skipped ({collection}): {e}", flush=True)
            return False
        if documents is None:
            print(f"collection preload: {collection} is over {KB_PRELOAD_MAX_CHARS} "
                  "characters, using reason-matched passages", flush=True)
        section = _format_collection_section(documents) if documents else None
        _collection_cache[collection] = (now, section)
        if len(_collection_cache) > 512:
            _collection_cache.clear()
    if not section:
        return False
    try:
        agent.prompt_add_section("Company Knowledge", section)
    except Exception as e:
        print(f"collection preload: prompt_add_section failed: {e}", flush=True)
        return False
    return True


# Signs that a knowledge-base query is still in Spanish or French: accented
# letters or their commonest small words. The search model is English-only
# (all-MiniLM-L6-v2): "garantía de auriculares" scores 0.08 against the
# warranty document that "warranty headphones" finds at 0.67.
_UNTRANSLATED_QUERY = re.compile(
    r"[áéíóúñüàâçèêëîïôûœ¿¡]"
    r"|\b(?:de|del|la|las|los|el|una|para|por|que|qué|cuánto|tienen|le|les|des|du|pour|avec|est-ce)\b",
    re.IGNORECASE,
)


def attach_knowledge_search(agent, collection_override=None):
    """Register search_knowledge on the per-request ephemeral agent.

    Called from the dynamic-config callback, which the SDK runs on a fresh
    ephemeral copy for both SWML renders and SWAIG executions, so the tool
    is registered with the current collection at execution time too.

    The tool must not also be registered at boot: _create_ephemeral_copy
    re-loads boot registrations into each copy first, so a boot-registered
    search_knowledge would make this define_tool raise "already exists"
    (caught below), leaving every call bound to the boot collection.

    Agents opt in by setting ``_kb_agent_id`` (assignment slug) and
    optionally ``_kb_fallback_collection`` in __init__.
    ``collection_override`` is the per-call tenant assignment from
    call-context (physical collection name); without it the template
    cache / fallback applies.

    This does not use ``add_skill("native_vector_search")``, which cannot
    answer a question against our collections. That skill picks the
    query-time embedding model from ``SearchEngine.config
    .get('embedding_model')``, but the SDK's own pgvector backend
    publishes that value under the key ``model_name``, so the lookup
    returns None and the query falls through to the SDK default,
    all-mpnet-base-v2 at 768 dimensions. Our chunk tables are written by
    do_reindex with all-MiniLM-L6-v2 at 384, so every search raises
    ``different vector dimensions 384 and 768`` inside the skill, which
    swallows it into "I encountered an issue while searching".

    So we query through :func:`do_search`, the same function that backs
    search_caller_history, using the same model that wrote the index and
    with no hidden dependency on an SDK default matching ours.
    """
    agent_id = getattr(agent, '_kb_agent_id', None)
    if not agent_id:
        return
    if not DATABASE_URL:
        print(f"Warning: DATABASE_URL not set, skipping knowledge search for {agent_id}", flush=True)
        return

    collection = (
        collection_override
        or get_kb_collection(agent_id)
        or getattr(agent, '_kb_fallback_collection', None)
    )
    if not collection:
        return None

    # Tool description and empty-result text are the LLM's routing table for
    # this tool, so agents may override both (e.g. the sales specialist points
    # catalog/pricing questions at the live shop tools instead). A bare "No
    # information found" leaves the model free to improvise ("I can't access
    # pricing", or an invented product), so a miss prescribes the next move
    # instead of just reporting the miss.
    description = getattr(agent, '_kb_tool_description', None) or (
        "Search the knowledge base for relevant information. Use this when "
        "the customer asks questions about products, services, "
        "troubleshooting, or anything you need to look up."
    )
    no_results_message = getattr(agent, '_kb_no_results_message', None) or (
        "No knowledge-base entry matched '{query}'. Tell the caller you "
        "don't have that detail on hand (never say you 'can't access' "
        "information) and offer to connect them with a specialist who can "
        "help. Do not invent an answer."
    )

    def _miss(query):
        # str.format on an agent-authored template: a stray brace in an
        # override would raise mid-call and surface to the caller as a
        # failed tool. The unformatted text is still usable guidance.
        try:
            return FunctionResult(no_results_message.format(query=query))
        except Exception:
            return FunctionResult(no_results_message)

    def _handle_search_knowledge(args, raw_data):
        query = (args.get('query') or '').strip()
        if not query:
            return FunctionResult("Please provide a search query.")
        try:
            results = do_search(collection, query, 5, DATABASE_URL)
        except Exception as exc:
            print(f"search_knowledge failed for {collection}: {exc}", flush=True)
            # Same shape as a miss on purpose: the model's next move should
            # be to offer a human, not to tell the caller our database is
            # down. An empty index and a broken index look identical to the
            # caller, and both are our problem, not theirs.
            return _miss(query)
        results = [r for r in results if r.get('score', 0) >= KB_MIN_SCORE]
        if not results and _UNTRANSLATED_QUERY.search(query):
            # The tool asks for English, but a model answering in Spanish
            # still searches in Spanish, misses documents such as the
            # warranty policy and then improvises one.
            return FunctionResult(
                f"NOT_ENGLISH: the documents are searched in English, and "
                f"'{query}' is not English. Call search_knowledge again right "
                "away with the same question in English (e.g. 'garantía' is "
                "'warranty'), then answer the caller in their language."
            )
        if not results:
            return _miss(query)
        lines = []
        for r in results:
            section = r.get('section') or r.get('filename') or ''
            prefix = f"[{section}] " if section else ""
            lines.append(f"- {prefix}{r['content']}")
        return FunctionResult(
            "Knowledge base results (answer from these; do not invent "
            "details they don't contain):\n" + "\n".join(lines)
        )

    try:
        agent.define_tool(
            name="search_knowledge",
            description=description,
            parameters={
                "query": {
                    "type": "string",
                    "description": (
                        "What to look up, in the caller's own terms, written in "
                        "English whatever language the caller speaks: the search "
                        "only understands English ('¿tienen garantía?' is 'warranty')"
                    ),
                }
            },
            handler=_handle_search_knowledge,
            required=["query"],
            # Per-tool fillers (fillers are opt-in per tool; no agent sets
            # language-level function_fillers). A KB lookup is a real 1-2s
            # wait where the persona plausibly speaks.
            fillers=_fillers(
                ["Let me check on that for you.", "One moment while I look that up."],
                ["Déjame revisarlo.", "Un momento mientras lo busco."],
                ["Je vérifie pour vous.", "Un instant, je regarde."],
            ),
        )
        # Runs on every request, so log only when the binding changes.
        if _kb_last_logged.get(agent_id) != collection:
            _kb_last_logged[agent_id] = collection
            print(f"Knowledge search for {agent_id} -> collection '{collection}'", flush=True)
    except Exception as e:
        print(f"Warning: Failed to attach knowledge search for {agent_id}: {e}", flush=True)
    return collection
