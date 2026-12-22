create table release_request(singleton boolean primary key default true check(singleton), u bigint not null, created bigint not null);
