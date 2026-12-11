-- mcp-money: da eseguire nel SQL Editor di Supabase (si può rieseguire senza danni)
create table if not exists accounts (
  id text primary key, name text, owner text, kind text, currency text,
  sort double precision, active boolean default true, quick boolean default false, reserved double precision default 0, reserved_label text, in_banks boolean
);
alter table accounts add column if not exists quick boolean default false;
alter table accounts add column if not exists reserved double precision default 0;
alter table accounts add column if not exists reserved_label text;
alter table accounts add column if not exists in_banks boolean;
create table if not exists snapshots (
  id text primary key, month text, account_id text, balance double precision, currency text
);
alter table snapshots add column if not exists currency text;
create table if not exists months (
  id text primary key, fx_gbp double precision, fx_usd double precision, fx_buoni double precision
);
alter table months add column if not exists fx_usd double precision;
alter table months add column if not exists fx_buoni double precision;
create table if not exists movements (
  id text primary key, month text, owner text, type text, label text,
  amount double precision, rec_id text, to_owner text, received boolean default true
);
alter table movements add column if not exists received boolean default true;
alter table movements add column if not exists to_owner text;
create table if not exists recurring (
  id text primary key, owner text, label text, amount double precision, active boolean default true
);

alter table accounts enable row level security;
alter table snapshots enable row level security;
alter table months enable row level security;
alter table movements enable row level security;
alter table recurring enable row level security;

grant usage on schema public to service_role;
grant all on all tables in schema public to service_role;
grant all on all sequences in schema public to service_role;
alter default privileges in schema public grant all on tables to service_role;
alter default privileges in schema public grant all on sequences to service_role;
notify pgrst, 'reload schema';
