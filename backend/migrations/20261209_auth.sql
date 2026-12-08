-- 自有账号体系（backend/auth_api.py）在 Supabase Postgres 上的表结构。
-- 只有设置 AUTH_BACKEND=supabase 时才需要执行；默认后端是本机 sqlite（backend/auth_data/auth.sqlite3）。
-- 表名带 app_ 前缀，避免和 Supabase 自带的 auth.users / auth.sessions 混淆。
-- 所有表只允许 service_role（后端）访问：开启 RLS 且不建任何策略，anon / authenticated 一律拒绝。

create extension if not exists pgcrypto;

create table if not exists public.app_users (
  id                uuid primary key default gen_random_uuid(),
  email             text not null unique check (email = lower(email) and length(email) <= 254),
  password_hash     text,                       -- 'scrypt$N$r$p$salt$hash'；为空表示不能用密码登录
  email_verified_at timestamptz,
  disabled          boolean not null default false,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now()
);

create table if not exists public.app_sessions (
  id           uuid primary key default gen_random_uuid(),
  user_id      uuid not null references public.app_users(id) on delete cascade,
  token_hash   text not null unique,            -- SHA-256(令牌)，不存明文
  created_at   timestamptz not null default now(),
  expires_at   timestamptz not null,
  last_seen_at timestamptz,
  revoked_at   timestamptz,
  ip           text,
  user_agent   text
);
create index if not exists app_sessions_user_idx on public.app_sessions(user_id);

create table if not exists public.email_verifications (
  id          uuid primary key default gen_random_uuid(),
  user_id     uuid not null references public.app_users(id) on delete cascade,
  token_hash  text not null unique,
  created_at  timestamptz not null default now(),
  expires_at  timestamptz not null,
  used_at     timestamptz                       -- 一次性：用过即写入
);
create index if not exists email_verifications_user_idx on public.email_verifications(user_id);

create table if not exists public.user_projects (
  user_id     uuid primary key references public.app_users(id) on delete cascade,
  path        text not null,
  created_at  timestamptz not null default now()
);

alter table public.app_users           enable row level security;
alter table public.app_sessions        enable row level security;
alter table public.email_verifications enable row level security;
alter table public.user_projects       enable row level security;
revoke all on public.app_users, public.app_sessions, public.email_verifications, public.user_projects
  from public, anon, authenticated;

-- ── 业务表的外键从 auth.users 改指向 public.app_users ─────────────────────────
-- 背景：strategies / backtests 等表原来 references auth.users(id)；新账号的 UUID 不在 auth.users 里，
-- 不改外键的话新用户保存策略会失败。
-- ⚠️ 本段把外键改指 public.app_users，只适用于 AUTH_BACKEND=supabase（账号也存在 Supabase）。
--    如果账号后端用本机 sqlite、但策略仍存 Supabase，app_users 里没有这些用户，外键同样会失败——
--    那种情况请不要执行本段，改为只删除外键（见文件末尾注释里的替代 SQL）。
-- 1) 先把已有的 Supabase Auth 用户按原 UUID 导入 app_users（不导入密码：Supabase 用 bcrypt，
--    这些用户需用 backend/auth_admin.py set-password 重新设置密码），保证老数据归属不变；
-- 2) 再把外键改指 app_users（NOT VALID：不回扫历史行）。
insert into public.app_users (id, email, email_verified_at, created_at)
select u.id, lower(u.email), u.email_confirmed_at, coalesce(u.created_at, now())
from auth.users u
where u.email is not null
on conflict do nothing;

do $$
declare
  r record;
begin
  for r in
    select con.conname, cls.relname
    from pg_constraint con
    join pg_class cls on cls.oid = con.conrelid
    join pg_namespace ns on ns.oid = cls.relnamespace
    where con.contype = 'f'
      and ns.nspname = 'public'
      and con.confrelid = 'auth.users'::regclass
      and cls.relname in ('profiles', 'user_preferences', 'strategies', 'backtests',
                          'parameter_optimizations', 'wallets', 'subscriptions')
  loop
    execute format('alter table public.%I drop constraint %I', r.relname, r.conname);
    if r.relname = 'profiles' then
      execute format('alter table public.%I add constraint %I foreign key (id) references public.app_users(id) on delete cascade not valid', r.relname, r.conname);
    else
      execute format('alter table public.%I add constraint %I foreign key (user_id) references public.app_users(id) on delete cascade not valid', r.relname, r.conname);
    end if;
  end loop;
end $$;

-- ── 替代方案（仅 AUTH_BACKEND=sqlite 且策略存 Supabase 时使用；与上面的 do 块二选一）──
-- do $$
-- declare r record;
-- begin
--   for r in
--     select con.conname, cls.relname
--     from pg_constraint con
--     join pg_class cls on cls.oid = con.conrelid
--     join pg_namespace ns on ns.oid = cls.relnamespace
--     where con.contype = 'f' and ns.nspname = 'public'
--       and con.confrelid in ('auth.users'::regclass, 'public.app_users'::regclass)
--       and cls.relname in ('profiles', 'user_preferences', 'strategies', 'backtests',
--                           'parameter_optimizations', 'wallets', 'subscriptions')
--   loop
--     execute format('alter table public.%I drop constraint %I', r.relname, r.conname);
--   end loop;
-- end $$;
