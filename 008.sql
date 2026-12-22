create table start_video(singleton boolean primary key default true check(singleton), media bytea not null);
