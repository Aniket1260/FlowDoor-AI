# FlowDoor AI

WhatsApp-controlled job outreach & referral automation agent (Python + FastAPI + Composio Gmail + Meta WhatsApp Cloud API + Supabase).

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
