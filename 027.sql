-- Retire only the sharing grants installed by the former archive Mini App.
do $$
begin
    if exists (select 1 from migrations where name = '026.sql') then
        drop table if exists panel_access;
    end if;
end $$;
