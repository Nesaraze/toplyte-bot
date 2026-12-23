-- Compatibility for older Release 42 databases which already marked the
-- timer-media migrations as applied but did not create all of their columns.
-- Keep this migration idempotent: fresh databases have already applied 016/018.
create table if not exists media_cache(
 token text primary key,
 kind text not null,
 size int not null,
 name text not null default '',
 created bigint not null,
 owner_id bigint
);
alter table events add column if not exists media bytea;
alter table events add column if not exists saved boolean not null default false;
alter table events add column if not exists delivered boolean not null default false;
alter table events add column if not exists media_sent boolean not null default false;
alter table consent add column if not exists media_since bigint;
alter table consent add column if not exists protected text not null default 'smart';
alter table consent add column if not exists media_days smallint not null default 30;
alter table media_cache add column if not exists owner_id bigint;
create index if not exists media_cleanup on events(msg) where media is not null;
create index if not exists media_owner on media_cache(owner_id,created);
update consent set media_since=greatest(since,extract(epoch from now())::bigint)
where policy='2' and media_since is null;
