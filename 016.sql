alter table consent add column protected text not null default 'smart';
alter table events add column saved boolean not null default false;
alter table events add column delivered boolean not null default false;
create table media_cache(
 token text primary key,
 kind text not null,
 size int not null,
 name text not null default '',
 created bigint not null
);
