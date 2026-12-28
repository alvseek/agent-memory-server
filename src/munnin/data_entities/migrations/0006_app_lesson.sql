-- App lessons: what an agent learned about how one app works, one sentence per row.
--
-- Numbered 0006 here and 0005 in the Postgres set, which runs one migration behind (see
-- 0005_tenant_sharing). The two files are twins of purpose, not of number.
--
-- Not a memory_record, because that belongs to one agent, and not a shared_record, because
-- shared knowledge is listed at every awakening. These rows are read only when somebody asks
-- for an app by name.
--
-- `access` names another app, so the profiles form a chain (tokopedia on chrome, chrome on
-- windows) that needs no table of relations. What holds everywhere has the words `shared` and
-- `general` instead of NULL, because NULLs never collide in a unique index.
--
-- The text of a row is never edited: a correction is a new row, and the old one gets a
-- `deleted_date`. So there is no modified_date.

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

-- One active row per tenant, app, access, section and text. The database holds this rule
-- because two workers can add the same lesson at the same moment. Partial, so that a
-- deleted lesson can be added again. It also serves the read by tenant and app.
CREATE UNIQUE INDEX IF NOT EXISTS idx_app_lesson_active
  ON app_lesson (user_id, app, access, section, lesson)
  WHERE deleted_date IS NULL;
