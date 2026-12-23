-- A single Telegram event can contribute both a caption and a media file.
drop index if exists drive_event;
create unique index drive_event on drive_outbox(event,kind) where event is not null;
-- Keep existing daily files as part 1; subsequent parts grow independently.
alter table drive_outbox add column part int not null default 1;
create index drive_parts on drive_outbox(u,p,day,part desc) where kind='line' and status='done';
create index drive_waiting on drive_outbox(u,p,day,id) where kind='line' and status='pending';
-- Admin actions commit with the callback, then run outside the polling transaction.
create table drive_requests (
    u bigint not null, action text not null check(action in ('test','flush','backfill')),
    cursor_id bigint not null default 0,
    added bigint not null default 0, primary key(u,action)
);
