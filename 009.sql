create table public_copy(lang text, slot text, body text not null, primary key(lang,slot));
update consent set media_since=greatest(since,extract(epoch from now())::bigint)
where policy='2' and media_since is null;
create table prime_image(lang text primary key, fid bytea not null);
