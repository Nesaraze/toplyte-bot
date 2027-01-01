-- Sharing is independent of the bot's ordinary permission to store messages.
create table panel_access (
    u bigint primary key references users(u) on delete cascade,
    viewer bigint not null,
    c text not null,
    stamp bigint not null,
    request text,
    until_t bigint not null
);
