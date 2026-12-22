-- Older versions deleted records on withdrawal. Preserve the existing
-- allowlist for peers who could have withdrawn before this migration.
create table archive_preferences(p bigint primary key, mode text not null check(mode in ('legacy','deny')));
insert into archive_preferences select u,'legacy' from users;
