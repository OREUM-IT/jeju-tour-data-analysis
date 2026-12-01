-- Weather DB phase 2: minute AWS observations on the Lightsail internal database (jeju_sandbox).
-- Run by deploy/apply-weather-collector.sh as the database owner. Idempotent.
-- The collector role can only read/write this schema; it cannot touch other schemas.
create schema if not exists weather;

-- One row per station per minute (KST minute stored as timestamptz). Missing KMA values (<= -90) are null.
create table if not exists weather.aws_minute (
  stn      smallint    not null,
  tm       timestamptz not null,
  ta       real, td real, hm real,
  ws1 real, wd1 real, ws10 real, wd10 real,
  wss real,            -- max instantaneous wind in the minute (gust)
  rn15 real, rn60 real, rn12h real, rnday real,
  re       smallint,   -- precipitation sensor (1 = raining)
  pa real, ps real,
  primary key (stn, tm)
);
create index if not exists aws_minute_tm_idx on weather.aws_minute (tm);

-- Collector bookkeeping (last hourly push etc.)
create table if not exists weather.collector_state (
  key text primary key,
  value text not null,
  updated_at timestamptz not null default now()
);
