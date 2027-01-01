-- 공고 수정 기능(v3.0) 설정. 여러 번 실행해도 안전하다.
-- 먼저 관리자기능 설정 SQL(jw_admins, jw_secrets, jw_is_admin)이 적용돼 있어야 한다.

create table if not exists public.jw_posting_edits (
  uid        text primary key check (uid ~ '^[0-9a-z]{8,40}$'),
  kind       text not null default 'edit' check (kind in ('edit', 'new')),
  hidden     boolean not null default false,
  fields     jsonb not null default '{}'::jsonb
             check (jsonb_typeof(fields) = 'object' and length(fields::text) < 8000),
  updated_at timestamptz not null default now(),
  updated_by text
);

alter table public.jw_posting_edits enable row level security;
revoke all on public.jw_posting_edits from anon, authenticated;
grant select, insert, update, delete on public.jw_posting_edits to authenticated;

drop policy if exists jw_posting_edits_admin_all on public.jw_posting_edits;
create policy jw_posting_edits_admin_all on public.jw_posting_edits
  for all to authenticated
  using ((select public.jw_is_admin())) with check ((select public.jw_is_admin()));

-- NAS 가 비밀 토큰으로 읽는다. 결과가 공개 파일에 반영되므로 수정한 사람은 돌려주지 않는다.
create or replace function public.jw_get_posting_edits(p_token text)
returns table(uid text, kind text, hidden boolean, fields jsonb)
language plpgsql stable security definer set search_path to 'public'
as $$
begin
  if p_token is null or not exists (
       select 1 from public.jw_secrets s where s.name = 'nas_token' and s.value = p_token) then
    raise exception 'invalid token' using errcode = '28000';
  end if;
  return query select e.uid, e.kind, e.hidden, e.fields from public.jw_posting_edits e;
end;
$$;
revoke all on function public.jw_get_posting_edits(text) from public;
grant execute on function public.jw_get_posting_edits(text) to anon, authenticated;
