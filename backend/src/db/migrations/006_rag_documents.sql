-- RAG document store: one row per source document (email, application, note)
-- and its embedded chunks. Every row carries user_id so retrieval can filter
-- on it in SQL; chunks repeat it so the vector search needs no join.
--
-- The vector width (768) must match the EMBEDDING_DIM setting. Changing the
-- embedding model to a different width needs a new migration and a re-embed.

CREATE TABLE rag_documents (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        UUID NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    application_id UUID REFERENCES applications (id) ON DELETE SET NULL,
    source_type    VARCHAR(20) NOT NULL
                   CHECK (source_type IN ('email', 'application', 'note')),
    source_id      VARCHAR(255) NOT NULL,
    title          TEXT,
    body           TEXT NOT NULL,
    body_hash      CHAR(64) NOT NULL,
    metadata       JSONB NOT NULL DEFAULT '{}',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, source_type, source_id)
);
CREATE INDEX rag_documents_user_application
    ON rag_documents (user_id, application_id);

CREATE TRIGGER rag_documents_updated_at
    BEFORE UPDATE ON rag_documents
    FOR EACH ROW
    EXECUTE FUNCTION set_updated_at();

CREATE TABLE rag_chunks (
    id          BIGSERIAL PRIMARY KEY,
    document_id UUID NOT NULL REFERENCES rag_documents (id) ON DELETE CASCADE,
    user_id     UUID NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    chunk_index INT NOT NULL,
    text        TEXT NOT NULL,
    embedding   vector(768) NOT NULL,
    UNIQUE (document_id, chunk_index)
);
CREATE INDEX rag_chunks_user ON rag_chunks (user_id);
CREATE INDEX rag_chunks_embedding
    ON rag_chunks USING hnsw (embedding vector_cosine_ops);
