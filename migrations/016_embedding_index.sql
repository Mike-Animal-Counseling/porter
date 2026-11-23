-- One active vector space per database. Candidate vectors never enter live search.
CREATE TABLE porter_embedding_index (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    active_space text
);
INSERT INTO porter_embedding_index (singleton) VALUES (true);

CREATE TABLE porter_embedding_candidates (
    space text NOT NULL,
    memory_id uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    content_digest bytea NOT NULL,
    embedding vector(1024) NOT NULL,
    PRIMARY KEY (space, memory_id)
);
