# Performance Agent

Slack bot that answers performance questions from BigQuery with plain-language insights and charts.

Flow: Slack question → Cloud Run web endpoint → Claude (tool loop) → schema lookup → read-only SQL → chart → threaded Slack reply.
The server scales to zero: it starts when a question arrives and shuts down when idle.

## Files

- `app.py` – Slack Events endpoint (Flask), signature check, thread memory, message formatting
- `agent.py` – Claude tool-use loop, report mode, answer format, cost accounting
- `tools.py` – BigQuery tools (read-only, allowlist, cost cap), CSV/Excel export, charts
- `memory.py` – question log and few-shot reuse
- `business_context.md` – table guide and glossary; edit to improve answers
- `tracking.sql` – BigQuery views for usage, spend and themes
- `slack_manifest.yaml` – Slack app definition

## What changed in v14

- **`export_data` tool** – any answer longer than ~15 rows, or any request for a file, spreadsheet or
  download, is written to CSV or XLSX and attached to the thread. The rows never pass through the model,
  so a 5,000-row export costs about the same as a one-line answer.
- **Message splitting fixed** – long answers used to exceed Slack's 3,000-character block limit and fail
  with `msg_too_long` *after* the queries had run. Text is now split on line boundaries, code fences are
  reopened across parts, and a rejected block falls back to plain text rather than losing the answer.
- **Markdown tables are redrawn** as aligned monospace inside a code block; Slack cannot render pipes.
- **Thread memory** – the opening message of a thread is kept in full (`SLACK_FIRST_MSG_CHARS`, 9000) so a
  long brief survives follow-ups. Later messages are capped at `SLACK_MSG_CHARS` (2500).
- **Report mode** – a request with 3+ numbered parts lifts the short-answer, step and token caps for that
  turn only. Every firing is logged as `report mode on:`. Disable with `AGENT_REPORT_MODE=0`.
- **Cost per question** is computed from API usage and stored with every question.

## Setup

### 1. Slack app
1. https://api.slack.com/apps → Create New App → From manifest → paste `slack_manifest.yaml`.
2. Install App → copy the Bot token → `SLACK_BOT_TOKEN` (xoxb-).
3. Basic Information → App Credentials → copy **Signing Secret** → `SLACK_SIGNING_SECRET`.
4. Deploy first (Step 5), then Event Subscriptions → Request URL → `https://<service-url>/slack/events` → wait for "Verified".
5. Invite the bot to channels: `/invite @Performance Agent`.

### 2. Google Cloud service account
```bash
gcloud iam service-accounts create performance-agent --project scorecard-472412
SA=performance-agent@scorecard-472412.iam.gserviceaccount.com

gcloud projects add-iam-policy-binding scorecard-472412 --member=serviceAccount:$SA --role=roles/bigquery.jobUser
for P in scorecard-472412 marketing-477316 itemisedsales; do
  gcloud projects add-iam-policy-binding $P --member=serviceAccount:$SA --role=roles/bigquery.dataViewer
done
```
External tables (`*_ext`, Q1–Q3, PLU_Table, site_mapping) read Google Sheets: share those sheets with `$SA` as Viewer.

### 3. Anthropic API key
https://console.anthropic.com → API Keys → `ANTHROPIC_API_KEY`.

### 4. Run locally
```bash
cp .env.example .env   # fill values
pip install -r requirements.txt
gcloud auth application-default login --scopes=https://www.googleapis.com/auth/bigquery,https://www.googleapis.com/auth/drive.readonly,https://www.googleapis.com/auth/cloud-platform
set -a; source .env; set +a
python app.py
```

### 5. Deploy (Cloud Run, scale to zero)
```bash
gcloud services enable run.googleapis.com secretmanager.googleapis.com cloudbuild.googleapis.com --project scorecard-472412
for S in SLACK_BOT_TOKEN SLACK_SIGNING_SECRET ANTHROPIC_API_KEY; do
  read -s -p "$S: " V; echo; printf %s "$V" | gcloud secrets create $S --data-file=- --project scorecard-472412
  gcloud secrets add-iam-policy-binding $S --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor --project scorecard-472412
done

gcloud run deploy performance-agent --source . --project scorecard-472412 --region europe-west2 \
  --service-account $SA --min-instances 0 --max-instances 3 --no-cpu-throttling \
  --allow-unauthenticated --memory 1Gi --timeout 300 \
  --set-secrets SLACK_BOT_TOKEN=SLACK_BOT_TOKEN:latest,SLACK_SIGNING_SECRET=SLACK_SIGNING_SECRET:latest,ANTHROPIC_API_KEY=ANTHROPIC_API_KEY:latest \
  --set-env-vars "^|^BQ_BILLING_PROJECT=scorecard-472412|CLAUDE_MODEL=claude-sonnet-4-5|BQ_DATASETS=scorecard-472412.Scorecard_database,scorecard-472412.Onsite_sales_tracker,marketing-477316.Marketing_promo,itemisedsales.Itemised_Sales"
```
`--allow-unauthenticated` is required: Slack calls the URL. Requests are verified with the Slack signing secret, and anything unsigned is rejected with 401.
`--no-cpu-throttling` keeps the CPU running while the agent works after Slack has been acknowledged.

Cost: no instance runs while idle. Expect roughly $0.02 per active period plus Claude usage.

## Usage
- Channel: `@Performance Agent which 5 sites dropped most in GSV last week?`
- Follow-ups in the same thread need no mention.
- DM the bot directly.

Example questions:
- How did Deliveroo GSV trend over the last 12 weeks by estate?
- Which offer type gave the best GSV per £ of promo spend in August?
- Top 10 items by quantity for each brand last month
- Which sites are at churn risk and why?
- Compare uptime and rating for MAB vs LKN this week

## Safeguards
- SELECT only (verified by dry run), dataset allowlist, `BQ_MAX_BYTES_BILLED` cap (default 10 GB per query), 200-row result cap.
- `SLACK_ALLOWED_CHANNELS` restricts channels (comma-separated IDs).
- Every Slack request is signature-verified; retries and duplicate event IDs are ignored.

## Question memory
Set `MEMORY_TABLE` to a BigQuery table (`project.dataset.table`) the service account can write to:
- Every answered question is stored with the SQL that produced it.
- A new question is shown the 3 most similar past questions and their SQL, so the agent writes the right query sooner (fewer steps, lower cost).
- An identical question asked within `MEMORY_CACHE_HOURS` (default 6) returns the stored answer with no model call.
- Tunables: `MEMORY_EXAMPLES` (3), `MEMORY_MIN_SCORE` (0.3), `MEMORY_RECENT_LIMIT` (300), `MEMORY_CACHE_HOURS` (6). Unset `MEMORY_TABLE` to disable.
- Review what it has learned: `SELECT created_at, question, steps, tokens FROM <MEMORY_TABLE> ORDER BY created_at DESC`. Delete a row to make the agent forget that example.

## Token use and cost
- The system prompt, tools and the conversation prefix are cached, so each extra step of a question re-reads them at 10% of the input price.
- Caps per question: `AGENT_MAX_STEPS` 14, `AGENT_MAX_TOKENS` 2048, `AGENT_HISTORY_TURNS` 6, `AGENT_TOOL_RESULT_CHARS` 12000, `BQ_MAX_ROWS` 60.
- Report mode raises those to `AGENT_MAX_STEPS_REPORT` 22 and `AGENT_MAX_TOKENS_REPORT` 8000, and only fires on genuinely multi-part requests.
- Exports bypass the model entirely: `BQ_EXPORT_MAX_ROWS` 50000, `BQ_EXPORT_MAX_BYTES_BILLED` 20 GB.
- Every answer logs its cost: `gcloud run services logs read performance-agent --region europe-west2 | grep usage`.

## Usage tracking
Every question is already logged to `MEMORY_TABLE` with the user, channel, SQL, steps, tokens and cost.
Run `tracking.sql` once to add the new columns and create the views:

| View | Shows |
|---|---|
| `v_questions` | one row per question — who, when, what, cost |
| `v_daily` | questions, people and spend per day |
| `v_by_user` | who uses it and how much |
| `v_themes` | what people ask about, last 30 days |
| `v_repeats` | questions asked more than once — candidates for a dashboard tile |
| `v_problems` | questions that ran no query or hit the step limit |

```sql
SELECT * FROM `scorecard-472412.agent_memory.v_daily` LIMIT 30;
SELECT * FROM `scorecard-472412.agent_memory.v_questions` ORDER BY asked_at DESC LIMIT 50;
```

## Tuning
- Add definitions, targets and preferred tables to `business_context.md`.
- `CLAUDE_MODEL`: use the latest Sonnet for speed/cost or Opus for harder analysis (see docs.claude.com/en/docs/about-claude/models).
