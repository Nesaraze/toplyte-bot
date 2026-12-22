create table prime_review(digest bytea primary key, packet bytea not null, first_seen bigint not null, last_seen bigint not null, attempts bigint not null default 1);
