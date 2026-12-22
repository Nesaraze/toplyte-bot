-- Compatibility for databases where an older release already marked 019.sql
-- as applied but created a different Drive schema. New releases must still
-- have the outbox and keyword tables before accepting messages.
create table if not exists drive_outbox(
  id bigserial primary key,
  kind text not null check(kind in ('line','media')),
  u bigint not null,
  p bigint not null,
  day text not null,
  ts bigint not null,
  sender text,
  line text,
  media_kind text,
  ref text,
  saved boolean not null default false,
  event bigint,
  status text not null default 'pending',
  attempts int not null default 0,
  error text,
  file_id text,
  updated bigint not null default 0
);
create unique index if not exists drive_event on drive_outbox(event) where event is not null;
create index if not exists drive_pending on drive_outbox(status, kind, id);
create index if not exists drive_group on drive_outbox(kind, u, p, day);
create table if not exists keywords(
    id serial primary key,
    u bigint not null,
    word text not null,
    unique(u, word)
);
