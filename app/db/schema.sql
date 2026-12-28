-- FlowDoor AI - Supabase Postgres Schema
-- Run this SQL inside your Supabase project's SQL Editor.

create extension if not exists "pgcrypto";

-- 1. Discovered job openings & referral posts (all 6 sources)
create table if not exists opportunities (
    id uuid primary key default gen_random_uuid(),
    source text not null check (source in (
        'linkedin_referral',
        'linkedin_job',
        'x_post',
        'career_page',
        'naukri',
        'foundit'
    )),
    company_name text not null,
    company_size text not null default 'startup' check (company_size in ('startup', 'mid', 'large')),
    role_title text not null,
    location text,
    job_url text,
    post_text text,
    dedupe_key text not null unique,
    match_score integer not null default 0 check (match_score >= 0 and match_score <= 100),
    status text not null default 'new' check (status in ('new', 'enriched', 'queued', 'skipped')),
    created_at timestamptz not null default now()
);

create index if not exists idx_opportunities_status_score
    on opportunities (status, match_score desc);

-- Also applies to existing installations when this schema is run again.
alter table opportunities add column if not exists application_status text not null default 'saved';
alter table opportunities add column if not exists application_updated_at timestamptz;
alter table opportunities add column if not exists match_reason text;

-- 2. Enriched contacts for opportunities
create table if not exists contacts (
    id uuid primary key default gen_random_uuid(),
    opportunity_id uuid references opportunities(id) on delete cascade,
    full_name text,
    title text,
    email text not null,
    email_source text not null check (email_source in (
        'direct',
        'serper',
        'apollo',
        'hunter',
        'prospeo',
        'snov',
        'pattern',
        'manual'
    )),
    email_confidence integer not null default 100 check (email_confidence >= 0 and email_confidence <= 100),
    verified boolean not null default false,
    profile_url text,
    created_at timestamptz not null default now()
);

create index if not exists idx_contacts_opportunity on contacts (opportunity_id);
create index if not exists idx_contacts_email on contacts (email);

-- 3. Outreach threads (initial email + automated follow-ups)
create table if not exists outreach_threads (
    id uuid primary key default gen_random_uuid(),
    opportunity_id uuid references opportunities(id) on delete set null,
    contact_id uuid not null references contacts(id) on delete cascade,
    company_name text not null,
    role_title text not null,
    recipient_name text,
    recipient_email text not null,
    subject text not null,
    initial_draft_body text not null,
    gmail_thread_id text,
    last_message_id text,
    whatsapp_message_id text,
    status text not null default 'pending_approval' check (status in (
        'pending_approval',
        'editing',
        'held',
        'approved',
        'sent',
        'replied',
        'interview',
        'bounced',
        'closed',
        'skipped'
    )),
    followup_count integer not null default 0,
    next_followup_at timestamptz,
    created_at timestamptz not null default now(),
    sent_at timestamptz,
    updated_at timestamptz not null default now()
);

create index if not exists idx_threads_status on outreach_threads (status);
create index if not exists idx_threads_next_followup
    on outreach_threads (next_followup_at)
    where status = 'sent';
create index if not exists idx_threads_gmail_thread on outreach_threads (gmail_thread_id);

-- 4. Full email log (outbound initial/follow-up + inbound reply/bounce)
create table if not exists email_logs (
    id uuid primary key default gen_random_uuid(),
    thread_id uuid not null references outreach_threads(id) on delete cascade,
    direction text not null check (direction in ('outbound', 'inbound')),
    kind text not null check (kind in ('initial', 'followup', 'reply', 'bounce', 'ooo')),
    subject text,
    body_preview text,
    classification text,
    gmail_message_id text,
    created_at timestamptz not null default now()
);

create index if not exists idx_email_logs_thread on email_logs (thread_id, created_at desc);

-- 5. Daily usage & kill-switch state
create table if not exists daily_usage (
    usage_date date primary key,
    first_emails_sent integer not null default 0,
    followups_sent integer not null default 0,
    apollo_credits_used integer not null default 0,
    hunter_credits_used integer not null default 0,
    paused boolean not null default false,
    updated_at timestamptz not null default now()
);

-- 6. App runtime state (e.g., which thread the user is currently editing on WhatsApp)
create table if not exists bot_state (
    key text primary key,
    value text,
    updated_at timestamptz not null default now()
);

-- 7. Ensure service_role has full access (needed when auto-grant is off in Supabase)
grant usage on schema public to service_role;
grant all privileges on table
    opportunities,
    contacts,
    outreach_threads,
    email_logs,
    daily_usage,
    bot_state
to service_role;
