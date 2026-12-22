-- Tracked keywords: admins get an alert when a word appears in a
-- monitored chat. One row per owner per word; matching is done in
-- Python against the decrypted text, deduped by core.alert().
create table keywords(
    id serial primary key,
    u bigint not null,
    word text not null,
    unique(u, word)
);
