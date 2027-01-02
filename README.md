# FlowDoor AI

WhatsApp-controlled job outreach & referral automation agent (Python + FastAPI + Composio Gmail + Meta WhatsApp Cloud API + Supabase).

## Job search on Telegram

Send `find` to discover and score opportunities and prepare available outreach drafts. Send `jobs` for the top matching job links, including jobs where no email was found. Open the listing and apply yourself; the bot does not submit applications. Use the displayed ID with `applied <id>`, `interview <id>`, `rejected <id>`, `offer <id>`, `skip job <id>`, or `saved <id>`. Send `applications` to see tracked progress. Outreach drafts still require approval with Send / Edit / Skip.

For an existing Supabase database, rerun `app/db/schema.sql` to add the application tracking columns. Without Supabase, data is held in memory and is lost on restart. Configure a real profile and Serper or ATS boards in `data/profile.yaml`; search results and scores are leads, so check the job listing and fit yourself.

Additional Telegram commands:

Outreach drafts use a value-first approach: the model connects available company/job information to a relevant candidate proof point and a clear request. When a search provider is configured and dry-run is off, discovery may make up to `COMPANY_RESEARCH_MAX_QUERIES_PER_RUN` additional searches (default 3), once per company per run. Search snippets and source links appear with the draft for review; they are not verified facts. If research is unavailable or the limit is reached, drafts use the job details and profile instead. Existing discovery and contact enrichment can make additional provider calls beyond this research limit. Set the limit to 0 to disable extra research.

Indexed discovery and company research use Serper when configured. A sweep can issue 8–9 discovery searches plus up to 3 company-research searches; contact enrichment can make additional searches. Direct company-board feeds work without Serper.

- `today` and `weekly` show a daily action list and the last seven days of recorded outcomes. Application counts reflect the most recent status change, not a full event history. Scheduled summaries require `SCHEDULER_ENABLED=true`.
- `add job https://... | Company | Role | optional job description` saves a link. Include the job description for more useful AI assistance; pages are not automatically fetched.
- `fit <id>`, `resume <id>`, and `referral <id>` use your profile and saved job text. Add `| additional job or recipient details` to supply context. Resumes arrive as editable text files on Telegram; review them before use. Referral messages are drafts and are not sent to a contact.
- `filters` shows preferences. Set `filter roles DevOps Engineer, Cloud Engineer`, `filter locations Pune, Remote`, `filter experience 1-2 years`, `filter remote on`, or `filter exclude Company A, Company B`. `filter reset` restores profile defaults. These affect future searches; experience changes search terms and AI context, while the current early-career prefilter still excludes senior and high-experience roles.
- `boards` lists configured company feeds. Use `board add greenhouse stripe`, or the corresponding `lever`, `ashby`, or `smartrecruiters` company slug, and `board remove <type> <slug>` to remove it. These feeds are queried on the next discovery run; availability depends on the company. Serper also searches indexed Workday, Workable, iCIMS, Jobvite and other pages.

The default direct feeds include Cloudflare, Datadog, Grafana Labs, MongoDB, GitLab, Rubrik, Onehouse, Visa and ServiceNow. These company endpoints were checked when the list was added; an available feed does not imply an eligible opening. They are merged with profile boards until Telegram board settings are changed, at which point the saved list controls additions and removals. Serper is required for indexed job boards and broad company-careers searches; direct feeds do not require it.

## Phase 1 & 2 (Included Now)
- FastAPI backend with `/health` and Meta WhatsApp Cloud API webhook (`/webhooks/whatsapp`)
- Interactive **Send / Edit / Skip** draft approval cards
- Text commands: `send all`, `hold <company>`, `slots`, `stats`, `pause`, `resume`
- Daily first-email slot caps and automatic Day 3 / 7 / 12 follow-up scheduling
- Composio Gmail sender with resume PDF attachment (`data/resume.pdf`) and thread tracking
- Supabase Postgres schema (`app/db/schema.sql`) with automatic in-memory fallback for dry-run testing

## Quickstart

1. **Install dependencies**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. **Configure environment**
   - Copy `.env.example` to `.env` and fill in your keys (leave `DRY_RUN=true` while testing).
   - Copy `data/profile.example.yaml` to `data/profile.yaml` and drop your resume PDF at `data/resume.pdf`.
   - When ready for Supabase, run `app/db/schema.sql` in the Supabase SQL Editor.

3. **Run the server**
   ```powershell
   uvicorn app.main:app --reload --port 8000
   ```

4. **Run tests**
   ```powershell
   pytest -v
   ```

5. **Connect Meta WhatsApp Test Number**
   - Expose port `8000` with ngrok or Cloudflare Tunnel.
   - Set Callback URL to `https://<your-tunnel>/webhooks/whatsapp` and Verify Token to match `WHATSAPP_VERIFY_TOKEN` in `.env`.
   - Trigger a sample card via `POST /api/dev/send-test-draft`.


## High-volume application campaign (opt-in)

Set the following **service environment variables** (not in the public repository):

```env
MISSION_JANUARY_ENABLED=true
MISSION_SEARCH_QUERY_LIMIT=25
MISSION_RESULTS_PER_QUERY=10
MISSION_SCORE_LIMIT=80
```

Optionally set `MISSION_MIN_ANNUAL_COMPENSATION_INR` and `MISSION_NOTICE_DAYS` to your own thresholds. Unknown compensation, sponsorship and joining dates must be verified before applying. The mode searches five engineering families across Indian and remote jobs, public ATS feeds and indexed international sponsorship listings. Saved Telegram filters override defaults; inspect with `filters` and adjust or use `filter reset` if you intend to clear all overrides (including exclusions). International listings are not automatically verified to sponsor a visa.

- `find` runs discovery; `jobs`, `jobs 2`, `jobs 3` browse ten results at a time, up to the first 1,000 ranked records.
- Job cards suggest a resume family based on title; choose the appropriate private local PDF after reading the job description. PDFs are not stored in the public repository.
- `applied <id>`, `interview <id>`, `rejected <id>`, `offer <id>` track application status; `applications 2` pages through records.
- Search cap is **25 indexed queries per run** by default (plus free configured ATS reads), not a daily cap. Scoring is capped at 80 opportunities per run. These are upper bounds, not unique job or application guarantees. Repeated `find` runs consume provider credits. Check provider usage after a trial.
- Existing daily email caps, contact limits and draft-approval workflow are unchanged. Applying is manual. Turn the campaign off by setting `MISSION_JANUARY_ENABLED=false`.

### Duplicate vacancies

Discovery reuses existing opportunity IDs when a vacancy identity can be established. Tracking parameters are ignored, identity-bearing URL parameters are preserved, and explicit matching employer requisition IDs can link different sources. Opaque Google redirect aliases are paired with a direct listing only when employer/title match and exactly one compatible direct vacancy exists. Different or ambiguous requisitions are retained rather than risking the loss of real jobs. The system does not follow opaque links or claim to verify their destination.

The shortlist (`jobs`), morning digest and discovery pipeline collapse confident duplicates, prefer direct ATS links where available, and hide aliases of already tracked/skipped applications. Existing DB rows and application history are not deleted or merged; `applications` continues to show the original tracked records. The discovery report distinguishes raw postings from unique matches in that run (including existing matches). Matching against history is bounded by the first 1,000 ranked records. Email-address deduplication and sending/approval limits are unchanged.
