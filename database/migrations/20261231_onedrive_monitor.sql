-- SCRUM-215. Only aggregate observations. No Graph tokens or paths.
CREATE TABLE IF NOT EXISTS core_onedrive_checks (
    day date PRIMARY KEY,
    observed_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL CHECK (status IN ('ok','warning','incomplete')),
    counts jsonb NOT NULL,
    issues text[] NOT NULL
);
