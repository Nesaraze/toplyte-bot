-- References only. Committed alongside events, including late edits/deletes;
-- sequence allocation order is not necessarily commit order.
create table drive_delta (
    event bigint references events(id) on delete cascade,
    part text check (part in ('event','media')),
    retry_at bigint not null default 0,
    attempts int not null default 0,
    primary key(event,part)
);
create index drive_delta_due on drive_delta(retry_at,event);
