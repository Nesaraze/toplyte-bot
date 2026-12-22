alter table health add column detail varchar(200);
alter table consent add column media_days smallint not null default 30 check(media_days in (0,7,30));
alter table events add column media_sent boolean not null default false;
create index media_cleanup on events(msg) where media is not null;
alter table media_cache add column owner_id bigint;
create index media_owner on media_cache(owner_id,created);
