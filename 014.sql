alter table prime_review add column refund_key bytea;
create index prime_early_refunds on prime_review(refund_key) where refund_key is not null;
