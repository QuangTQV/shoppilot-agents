# ADR-0008: Hybrid retrieval in Postgres; humans resolve policy conflicts

Status: accepted

**Decision.** KB chunks are stored with a pgvector embedding (HNSW) and a `tsvector` (GIN); retrieval merges both
rankings with reciprocal rank fusion (k = 60), filtered by shop and `active` documents in SQL. Re-ingesting a document with the same title creates a new
version (the old one is archived). A *different* document on a topic that already has an active one goes to
`conflict_review` (the system does not judge which text is right); only an owner activates one, which archives the
other. The reply validator accepts only citations of chunks retrieved in the same run.

**Consequences.** No extra infrastructure; conflicting policies never reach drafts silently.
