-- The search column records where each word came from, and the summary is searchable.
--
-- `search_tsv` is rebuilt on both record tables with weights: title and tags A, the summary
-- B, the text D. Ranking can then count a match in a title above one in a long episode.
-- 0001 left the summary out because the column did not exist yet; 0002 added the column
-- but not to the index.
--
-- What stays, so that the previous Munnin version still searches this store: the column's
-- name, the `simple` word rule (no word forms), and the flattening of every run of
-- non-letters and non-digits to a space, applied to each field on its own. A search with
-- `plainto_tsquery('simple', ...)` matches the same words as before, plus summary words;
-- weights only change `ts_rank`'s scores.
--
-- A generated expression cannot be altered in place before PostgreSQL 18, so the column is
-- dropped and added in one `ALTER TABLE` per table. Dropping it drops its GIN index, which
-- is then built again under the same name. The whole file is one transaction: both tables
-- stay locked (ACCESS EXCLUSIVE) until it commits, and a failure leaves the old column.

ALTER TABLE memory_record
  DROP COLUMN IF EXISTS search_tsv,
  ADD COLUMN search_tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('simple', regexp_replace(
      coalesce(title,'') || ' ' || coalesce(tags,''), '[^[:alnum:]]+', ' ', 'g')), 'A') ||
    setweight(to_tsvector('simple', regexp_replace(
      coalesce(content_summary,''), '[^[:alnum:]]+', ' ', 'g')), 'B') ||
    setweight(to_tsvector('simple', regexp_replace(
      coalesce(full_content,''), '[^[:alnum:]]+', ' ', 'g')), 'D')
  ) STORED;

ALTER TABLE shared_record
  DROP COLUMN IF EXISTS search_tsv,
  ADD COLUMN search_tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('simple', regexp_replace(
      coalesce(title,'') || ' ' || coalesce(tags,''), '[^[:alnum:]]+', ' ', 'g')), 'A') ||
    setweight(to_tsvector('simple', regexp_replace(
      coalesce(content_summary,''), '[^[:alnum:]]+', ' ', 'g')), 'B') ||
    setweight(to_tsvector('simple', regexp_replace(
      coalesce(full_content,''), '[^[:alnum:]]+', ' ', 'g')), 'D')
  ) STORED;

CREATE INDEX IF NOT EXISTS idx_memory_search ON memory_record USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_shared_search ON shared_record USING GIN (search_tsv);
