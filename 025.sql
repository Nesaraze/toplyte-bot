-- Receipt-level counts only, never message contents or peer identifiers.
create table drive_batches (
    sha text primary key,
    confirmed bigint not null,
    messages integer not null,
    files integer not null
);
create index drive_batches_time on drive_batches(confirmed);
