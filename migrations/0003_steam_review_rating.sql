ALTER TABLE settings ADD COLUMN min_rating INTEGER NOT NULL DEFAULT 7
  CHECK (min_rating IN (0, 6, 7, 8, 9));
