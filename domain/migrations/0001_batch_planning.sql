-- Joint batch planning: soft reservations for site capacity and physical cloth.
CREATE TABLE batch_plans(
  code TEXT PRIMARY KEY,
  origin_plan TEXT REFERENCES batch_plans(code),
  as_of INTEGER NOT NULL,
  scope_json TEXT NOT NULL,
  placed_count INTEGER NOT NULL CHECK(placed_count>=0),
  total_retention REAL NOT NULL,
  snapshot TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('active','superseded','closed'))
);
CREATE TABLE batch_reservations(
  id INTEGER PRIMARY KEY,
  plan TEXT NOT NULL REFERENCES batch_plans(code),
  docket TEXT NOT NULL REFERENCES stage_dockets(code),
  destination TEXT NOT NULL REFERENCES shore_positions(code),
  cloth TEXT NOT NULL REFERENCES wind_cloths(code),
  bulletin TEXT NOT NULL REFERENCES wind_bulletins(code),
  quote TEXT NOT NULL REFERENCES reroute_quotes(code),
  chance REAL NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('reserved','signed','released'))
);
-- A waiting display holds at most one live reservation at a time.
CREATE UNIQUE INDEX active_batch_reservation ON batch_reservations(docket) WHERE state='reserved';
-- Cloth exclusivity and release sweeps look up live reservations by physical cloth.
CREATE INDEX live_batch_cloth ON batch_reservations(cloth,state);
CREATE INDEX batch_plan_lines ON batch_reservations(plan,state);
