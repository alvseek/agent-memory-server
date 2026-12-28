-- App lessons: what an agent learned about how one app works, one sentence per row.
--
-- The Postgres twin of `migrations/0006_app_lesson.sql`, which says why this is a table of
-- its own, what `access` is, and why its rows are never edited. Numbered 0005 because this
-- set runs one migration behind. Dates stay TEXT (ISO-8601), as everywhere in this schema.

CREATE TABLE IF NOT EXISTS app_lesson (
  uuid         TEXT PRIMARY KEY,
  user_id      TEXT NOT NULL,           -- tenant; stamped server-side, never from caller
  app          TEXT NOT NULL,           -- one plain name, such as tokopedia; never a path
  access       TEXT NOT NULL,           -- the app it is reached through, or `shared`
  section      TEXT NOT NULL,           -- a part of the app, such as message, or `general`
  lesson       TEXT NOT NULL,
  created_date TEXT NOT NULL,           -- with microseconds: where two disagree, the newer wins
  deleted_date TEXT,                    -- non-NULL = tombstone, excluded from all reads
  FOREIGN KEY (user_id) REFERENCES account(user_id)
);

-- One active row per tenant, app, access, section and text, also when two connections add
-- it at the same moment. Partial, so that a deleted lesson can be added again. An index row
-- may hold about 2,700 bytes; the service's limits on names and lessons keep it below that.
CREATE UNIQUE INDEX IF NOT EXISTS idx_app_lesson_active
  ON app_lesson (user_id, app, access, section, lesson)
  WHERE deleted_date IS NULL;
