-- Whether a processed email made it into the RAG index: 'indexed', 'failed'
-- (embedding or storage errored; the email itself was still processed), or
-- NULL (not applicable: ignored mail, or processed before RAG existed).
ALTER TABLE processed_emails ADD COLUMN rag_status VARCHAR(20);
