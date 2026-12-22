create table if not exists html_consent(
 u bigint primary key references users(u) on delete cascade,
 version int not null, since bigint, nonce text
);
