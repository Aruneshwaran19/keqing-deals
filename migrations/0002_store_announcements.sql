CREATE TABLE IF NOT EXISTS epic_settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  channel TEXT,
  enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0,1))
);
INSERT OR IGNORE INTO epic_settings (id) VALUES (1);

CREATE TABLE IF NOT EXISTS offer_announcements (
  platform TEXT NOT NULL CHECK (platform IN ('steam', 'epic')),
  offer_key TEXT NOT NULL,
  offer_id TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  recorded_at INTEGER NOT NULL,
  reservation TEXT,
  PRIMARY KEY (platform, offer_key)
);
CREATE INDEX IF NOT EXISTS announcements_by_offer
  ON offer_announcements(platform, offer_id, expires_at);
