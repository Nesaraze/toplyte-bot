create table pending_deletes(u bigint,c text,p bigint,m bigint,received bigint,upd bigint,primary key(u,c,p,m));
create index owner_links on links(u);
create index owner_jobs on jobs(u);
create index by_peer on msgs(p);
create index buttons_owner on buttons(u);
create index payment_owner on payments(u);
