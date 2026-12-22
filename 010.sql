CREATE TABLE IF NOT EXISTS gold_icons (
 singleton boolean primary key default true check(singleton),
 pack text not null, ids jsonb, enabled boolean not null default false
);
