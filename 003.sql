create table starts(u bigint,src text,t bigint,upd bigint primary key);
create index src_dates on starts(src,t);
create table restrictions(u bigint primary key,until_t bigint);
