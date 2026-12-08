-- AI 预付按量账本（第一期，最小版）。在 Supabase SQL Editor 执行一次即可。
-- 金额单位：integer micro-USD（1 USD = 1,000,000）。余额 = 已入账 - 已扣费；可用 = 余额 - 冻结。

create table if not exists public.wallets (
  user_id            uuid primary key references auth.users(id) on delete cascade,
  balance_micro_usd  bigint not null default 0 check (balance_micro_usd >= 0),
  held_micro_usd     bigint not null default 0 check (held_micro_usd >= 0),
  status             text   not null default 'active' check (status in ('active', 'frozen')),
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  check (held_micro_usd <= balance_micro_usd)
);

-- 充值批次（记录到期时间；第一期扣费不按批次消耗，只做留档，过期处理留到后续）
create table if not exists public.credit_lots (
  id                  uuid primary key default gen_random_uuid(),
  user_id             uuid not null references public.wallets(user_id),
  source              text not null check (source in ('stripe', 'grant', 'adjustment')),
  amount_micro_usd    bigint not null check (amount_micro_usd > 0),
  expires_at          timestamptz,
  external_ref        text unique,            -- Stripe event id 等
  created_at          timestamptz not null default now()
);

-- 只追加流水：每一笔都记录对余额、冻结的影响；幂等键唯一
create table if not exists public.ledger_entries (
  id               bigserial primary key,
  user_id          uuid not null references public.wallets(user_id),
  kind             text not null check (kind in ('grant', 'topup', 'hold', 'charge', 'release', 'refund', 'adjustment')),
  delta_balance    bigint not null default 0,
  delta_held       bigint not null default 0,
  balance_after    bigint not null,
  held_after       bigint not null,
  hold_id          uuid,
  idempotency_key  text not null unique,
  meta             jsonb not null default '{}'::jsonb,
  created_at       timestamptz not null default now()
);

create or replace function public.ledger_entries_append_only() returns trigger language plpgsql as $$
begin
  raise exception 'ledger_entries 只允许追加';
end $$;
drop trigger if exists ledger_entries_no_update on public.ledger_entries;
create trigger ledger_entries_no_update before update or delete on public.ledger_entries
  for each row execute function public.ledger_entries_append_only();

create table if not exists public.holds (
  id                 uuid primary key default gen_random_uuid(),
  user_id            uuid not null references public.wallets(user_id),
  amount_micro_usd   bigint not null check (amount_micro_usd > 0),
  charged_micro_usd  bigint,
  status             text not null default 'active' check (status in ('active', 'settled', 'released', 'expired')),
  idempotency_key    text not null unique,
  expires_at         timestamptz not null default now() + interval '15 minutes',
  created_at         timestamptz not null default now(),
  closed_at          timestamptz
);
create index if not exists holds_active_idx on public.holds (user_id) where status = 'active';

create table if not exists public.ai_calls (
  id                           uuid primary key default gen_random_uuid(),
  user_id                      uuid not null references public.wallets(user_id),
  hold_id                      uuid references public.holds(id),
  endpoint                     text,
  model                        text,
  input_tokens                 integer,
  output_tokens                integer,
  cache_creation_input_tokens  integer,
  cache_read_input_tokens      integer,
  upstream_cost_micro_usd      bigint,
  charged_micro_usd            bigint,
  request_id                   text,
  created_at                   timestamptz not null default now()
);

-- 价格表（第一期代码里 ledger.PRICES 为准；这里留档每次调价，便于对账）
create table if not exists public.price_book (
  model                         text not null,
  effective_from                timestamptz not null default now(),
  input_per_mtok_micro_usd      bigint not null,
  output_per_mtok_micro_usd     bigint not null,
  cache_write_per_mtok_micro_usd bigint not null,
  cache_read_per_mtok_micro_usd bigint not null,
  markup_bps                    integer not null,
  primary key (model, effective_from)
);
insert into public.price_book values
  ('claude-sonnet-5-5', '2026-12-08', 2000000, 10000000, 2500000, 100000, 15000)
on conflict do nothing;

alter table public.wallets enable row level security;
alter table public.credit_lots enable row level security;
alter table public.ledger_entries enable row level security;
alter table public.holds enable row level security;
alter table public.ai_calls enable row level security;
alter table public.price_book enable row level security;
drop policy if exists wallets_own on public.wallets;
create policy wallets_own on public.wallets for select using (auth.uid() = user_id);

-- ── 函数（只给 service_role 调用）──────────────────────────────────────────

create or replace function public._ledger_wallet(p_user uuid, p_grant bigint)
returns public.wallets language plpgsql security definer as $$
declare w public.wallets;
begin
  insert into public.wallets(user_id) values (p_user) on conflict do nothing;
  select * into w from public.wallets where user_id = p_user for update;
  if p_grant > 0 and not exists (select 1 from public.ledger_entries where idempotency_key = 'grant:' || p_user) then
    update public.wallets set balance_micro_usd = balance_micro_usd + p_grant, updated_at = now()
      where user_id = p_user returning * into w;
    insert into public.credit_lots(user_id, source, amount_micro_usd) values (p_user, 'grant', p_grant);
    insert into public.ledger_entries(user_id, kind, delta_balance, balance_after, held_after, idempotency_key)
      values (p_user, 'grant', p_grant, w.balance_micro_usd, w.held_micro_usd, 'grant:' || p_user);
  end if;
  return w;
end $$;

create or replace function public.ledger_balance(p_user uuid, p_grant bigint default 0)
returns jsonb language plpgsql security definer as $$
declare w public.wallets;
begin
  w := public._ledger_wallet(p_user, p_grant);
  return jsonb_build_object('balance_micro_usd', w.balance_micro_usd, 'held_micro_usd', w.held_micro_usd,
                            'available_micro_usd', w.balance_micro_usd - w.held_micro_usd);
end $$;

create or replace function public.ledger_hold(p_user uuid, p_amount bigint, p_idem text, p_daily_cap bigint, p_grant bigint default 0)
returns uuid language plpgsql security definer as $$
declare w public.wallets; h_id uuid; spent bigint;
begin
  select id into h_id from public.holds where idempotency_key = p_idem;
  if h_id is not null then return h_id; end if;
  w := public._ledger_wallet(p_user, p_grant);
  if w.status <> 'active' then raise exception 'WALLET_FROZEN'; end if;
  if w.balance_micro_usd - w.held_micro_usd < p_amount then raise exception 'INSUFFICIENT_FUNDS'; end if;
  select coalesce(-sum(delta_balance), 0) into spent from public.ledger_entries
    where user_id = p_user and kind = 'charge'
      and created_at >= date_trunc('day', now() at time zone 'Asia/Tokyo') at time zone 'Asia/Tokyo';
  if spent + w.held_micro_usd + p_amount > p_daily_cap then raise exception 'DAILY_CAP'; end if;
  insert into public.holds(user_id, amount_micro_usd, idempotency_key) values (p_user, p_amount, p_idem) returning id into h_id;
  update public.wallets set held_micro_usd = held_micro_usd + p_amount, updated_at = now() where user_id = p_user returning * into w;
  insert into public.ledger_entries(user_id, kind, delta_held, balance_after, held_after, hold_id, idempotency_key)
    values (p_user, 'hold', p_amount, w.balance_micro_usd, w.held_micro_usd, h_id, p_idem);
  return h_id;
end $$;

create or replace function public.ledger_settle(p_hold uuid, p_charge bigint, p_call jsonb)
returns jsonb language plpgsql security definer as $$
declare h public.holds; w public.wallets; c bigint;
begin
  select * into h from public.holds where id = p_hold for update;
  select * into w from public.wallets where user_id = h.user_id for update;
  if h.status = 'active' then
    c := least(p_charge, w.balance_micro_usd);
    update public.wallets set balance_micro_usd = balance_micro_usd - c,
           held_micro_usd = held_micro_usd - h.amount_micro_usd, updated_at = now()
      where user_id = h.user_id returning * into w;
    update public.holds set status = 'settled', charged_micro_usd = c, closed_at = now() where id = p_hold;
    insert into public.ledger_entries(user_id, kind, delta_balance, delta_held, balance_after, held_after, hold_id, idempotency_key, meta)
      values (h.user_id, 'charge', -c, -h.amount_micro_usd, w.balance_micro_usd, w.held_micro_usd, p_hold, 'settle:' || p_hold,
              jsonb_build_object('requested', p_charge));
    insert into public.ai_calls(user_id, hold_id, endpoint, model, input_tokens, output_tokens,
           cache_creation_input_tokens, cache_read_input_tokens, upstream_cost_micro_usd, charged_micro_usd, request_id)
      values (h.user_id, p_hold, p_call->>'endpoint', p_call->>'model', (p_call->>'input_tokens')::int,
              (p_call->>'output_tokens')::int, (p_call->>'cache_creation_input_tokens')::int,
              (p_call->>'cache_read_input_tokens')::int, (p_call->>'upstream_cost_micro_usd')::bigint, c, p_call->>'request_id');
  end if;
  return jsonb_build_object('balance_micro_usd', w.balance_micro_usd, 'held_micro_usd', w.held_micro_usd,
                            'available_micro_usd', w.balance_micro_usd - w.held_micro_usd);
end $$;

create or replace function public.ledger_release(p_hold uuid, p_reason text default '')
returns void language plpgsql security definer as $$
declare h public.holds; w public.wallets;
begin
  select * into h from public.holds where id = p_hold for update;
  if h.status <> 'active' then return; end if;
  update public.wallets set held_micro_usd = held_micro_usd - h.amount_micro_usd, updated_at = now()
    where user_id = h.user_id returning * into w;
  update public.holds set status = 'released', closed_at = now() where id = p_hold;
  insert into public.ledger_entries(user_id, kind, delta_held, balance_after, held_after, hold_id, idempotency_key, meta)
    values (h.user_id, 'release', -h.amount_micro_usd, w.balance_micro_usd, w.held_micro_usd, p_hold,
            'release:' || p_hold, jsonb_build_object('reason', p_reason));
end $$;

-- 兜底：释放超时未结算的冻结（建议用 pg_cron 每 5 分钟跑一次）
create or replace function public.ledger_expire_holds() returns integer language plpgsql security definer as $$
declare r record; n integer := 0;
begin
  for r in select id from public.holds where status = 'active' and expires_at < now() loop
    perform public.ledger_release(r.id, 'expired');
    n := n + 1;
  end loop;
  return n;
end $$;

create or replace function public.ledger_topup(p_user uuid, p_amount bigint, p_idem text, p_source text default 'stripe')
returns jsonb language plpgsql security definer as $$
declare w public.wallets;
begin
  w := public._ledger_wallet(p_user, 0);
  if not exists (select 1 from public.ledger_entries where idempotency_key = p_idem) then
    update public.wallets set balance_micro_usd = balance_micro_usd + p_amount, updated_at = now()
      where user_id = p_user returning * into w;
    insert into public.credit_lots(user_id, source, amount_micro_usd, external_ref) values (p_user, p_source, p_amount, p_idem);
    insert into public.ledger_entries(user_id, kind, delta_balance, balance_after, held_after, idempotency_key)
      values (p_user, 'topup', p_amount, w.balance_micro_usd, w.held_micro_usd, p_idem);
  end if;
  return jsonb_build_object('balance_micro_usd', w.balance_micro_usd, 'held_micro_usd', w.held_micro_usd,
                            'available_micro_usd', w.balance_micro_usd - w.held_micro_usd);
end $$;

revoke all on function public._ledger_wallet(uuid, bigint) from public, anon, authenticated;
revoke all on function public.ledger_balance(uuid, bigint) from public, anon, authenticated;
revoke all on function public.ledger_hold(uuid, bigint, text, bigint, bigint) from public, anon, authenticated;
revoke all on function public.ledger_settle(uuid, bigint, jsonb) from public, anon, authenticated;
revoke all on function public.ledger_release(uuid, text) from public, anon, authenticated;
revoke all on function public.ledger_expire_holds() from public, anon, authenticated;
revoke all on function public.ledger_topup(uuid, bigint, text, text) from public, anon, authenticated;
