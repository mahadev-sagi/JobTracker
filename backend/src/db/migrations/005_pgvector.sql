-- pgvector: enables the `vector` column type and distance operators used for
-- retrieval (RAG). Idempotent so it is safe on re-runs; tests wipe the public
-- schema (which drops the extension) and this migration re-creates it.
CREATE EXTENSION IF NOT EXISTS vector;
