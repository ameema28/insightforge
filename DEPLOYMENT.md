# Deploying InsightForge to Google Cloud Run

This deploys the Streamlit app (with the in-process ADK pipeline) as one Cloud
Run service. Nothing here has been run against a real project yet; follow the
steps in order and check each result.

## What gets deployed
- One container from `dockerfile`: CPU only, runs as a non-root user (uid 10001), listens on `$PORT`.
- At most **one** instance (`--max-instances=1`), scaling to zero when idle (`--min-instances=0`).
- The Gemini key comes from **Secret Manager** at runtime. It is never a build input, an env-var value in the service config, or part of the image.
- With no key, the app runs in **Offline demo mode** (deterministic stand-ins, labelled in the UI).

## Settings (environment variables)
| Variable | Default | Meaning |
|---|---|---|
| `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) | unset | Gemini key. Unset, empty, a template placeholder (e.g. `your_..._here`) or shorter than 20 characters = offline demo mode. Set via Secret Manager only. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Model used by every agent. Change it here if a model is retired; no code change needed. |
| `INSIGHTFORGE_OFFLINE` | unset | `1` forces offline mode even when a key is set. |
| `RATE_LIMIT_PER_MIN` | `3` | Questions per browser session per minute. |
| `GLOBAL_LLM_CALLS_PER_MIN` | `13` | Model calls per minute, whole instance. |
| `GLOBAL_LLM_CALLS_PER_DAY` | `400` | Model calls per rolling 24 h, whole instance. |
| `MAX_LLM_CALLS_PER_QUESTION` | `8` | Hard cap per question; must be <= `GLOBAL_LLM_CALLS_PER_MIN` (checked at startup). |
| `MAX_QUESTION_CHARS` | `500` | Longest accepted question. |
| `MAX_UPLOAD_MB` | `10` | Largest upload. |
| `MAX_ROWS` | `50000` | Most rows in an upload. |
| `ALLOWED_EXTENSIONS` | `csv,xlsx` | Upload types (only csv, tsv, txt, xlsx are ever accepted). |
| `UPLOAD_DIR` | `<tmp>/insightforge-uploads` | Upload folder (one sub-folder per browser session). |
| `UPLOAD_TTL_MIN` / `SESSION_TTL_MIN` | `60` / `60` | Idle time before uploads / sessions are deleted. A session's upload folder counts as in use while it keeps asking questions; an expired session's uploads are deleted with it. |
| `INSIGHTFORGE_DATA_ROOTS` | the two bundled sample files + `UPLOAD_DIR` | Files/folders the data tools may read (`os.pathsep`-separated). Nothing else in the app folder is readable. |

The image starts Streamlit with `--client.toolbarMode=viewer` (no developer toolbar or Deploy button), `--client.showErrorDetails=none` (no tracebacks in the browser), `--server.fileWatcherType=none` and `--logger.hideWelcomeMessage=true` (no startup URL banner, which in headless mode would also look up the public IP with an outbound request).

## What the limits do and don't protect
- In live mode a question first **reserves** `MAX_LLM_CALLS_PER_QUESTION` calls from the global budget. Afterwards the reservation drops to the calls actually made: 0 for an off-topic question (fixed reply), 2 for data quality, 4 for stats and charts, 5 for a summary, plus 1-2 when the verifier retries the final step once.
- If the per-minute or per-day budget can't cover a question, it is **not sent to Gemini**. It is answered in offline demo mode instead (deterministic templates over pandas, no language model), and the answer says so. A question never stops half-way.
- With the defaults (13 per minute, 8 reserved per question), about **two live (Gemini) answers per minute** for the whole site when each uses 5 calls or fewer; further questions in that minute get labelled offline answers.
- **Model limits these defaults are sized for** (from Google AI Studio, checked by Amy on 2026-11-11; Google changes them, so check again before relying on them): `gemini-3.5-flash-lite` free tier, 15 requests per minute and 500 requests per day. The defaults (13 / 400) leave headroom. `gemini-2.5-flash` is no longer on the free tier.
- Offline mode (no valid key) makes no Gemini calls and doesn't use the global budget. The per-session limit (`RATE_LIMIT_PER_MIN`) still applies.
- Over the per-session limit, the visitor sees: "You've asked 3 questions in the last minute. Please wait a moment and try again."
- Text in uploaded data that looks like an instruction to the model (same patterns as the question check) is replaced in tool results before the model sees it. This is a regex list, not a complete defence.
- **The per-session limit can be bypassed:** opening a new browser session (for example, reloading the page) starts a fresh per-session counter. **The global per-minute and per-day caps are the real protection.**
- The global counters live in memory in the single instance. They reset when the instance restarts (with `--min-instances=0` that happens after it scales to zero). So the daily cap is a soft cap. The hard backstop is the quota on your Gemini API key; check it in Google AI Studio.

## Memory
Measured locally (Docker, 2026-11-10) as the container's cgroup `memory.peak`, with the idle Streamlit server plus one pipeline run on a 50,000-row, 2.94 MB CSV (offline mode, with a chart): **237.8 MiB**. The deploy uses `--memory=512Mi` (about 2.1× that). If logs show out-of-memory restarts, redeploy with `--memory=1Gi`.

## Before deploying: test the exact image locally
From the repo root, in PowerShell:
```powershell
docker build -t insightforge:local .
docker run --rm --network none -e COVERAGE_FILE=/tmp/.coverage `
  -v "${PWD}\tests:/src/tests:ro" insightforge:local `
  sh -c "cp -r /app /tmp/w && cp -r /src/tests /tmp/w/ && cd /tmp/w && python -m pytest -p no:cacheprovider --cov --cov-fail-under=70"
docker run --rm -e PORT=9090 -p 127.0.0.1:9090:9090 insightforge:local   # then open http://127.0.0.1:9090
```
`adk web` (the LLM-routed Orchestrator) still works locally from the repo root: `adk web`, then pick `agents`.

## 1. One-time project setup (Cloud Shell or a terminal with gcloud)
```bash
PROJECT_ID=your-project-id          # must have a billing account linked
REGION=us-central1
gcloud config set project "$PROJECT_ID"
gcloud services enable run.googleapis.com artifactregistry.googleapis.com \
  cloudbuild.googleapis.com secretmanager.googleapis.com
gcloud artifacts repositories create insightforge \
  --repository-format=docker --location="$REGION"
```

## 2. Store the Gemini key in Secret Manager (Amy does this; the key is never typed into a command line)
```bash
read -rs GEMINI_KEY          # paste the key, press Enter (nothing is shown)
printf '%s' "$GEMINI_KEY" | gcloud secrets create gemini-api-key \
  --replication-policy=automatic --data-file=-
unset GEMINI_KEY
```
Let the Cloud Run runtime service account (default compute account) read it:
```bash
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
RUNTIME_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
gcloud secrets add-iam-policy-binding gemini-api-key \
  --member="serviceAccount:${RUNTIME_SA}" --role=roles/secretmanager.secretAccessor
```

## 3. Build and deploy
**Option A (Cloud Build does everything):**
```bash
gcloud builds submit --config deployment/cloudbuild.yaml .
```
If the deploy step fails with a permission error, give the build's service account the deploy roles. Depending on the project's age and settings, builds run as `${RUNTIME_SA}` or as `${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com`; the build log shows which one.
```bash
BUILD_SA="${RUNTIME_SA}"
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${BUILD_SA}" --role=roles/run.admin
gcloud iam service-accounts add-iam-policy-binding "${RUNTIME_SA}" \
  --member="serviceAccount:${BUILD_SA}" --role=roles/iam.serviceAccountUser
```

**Option B (build, then deploy by hand):**
```bash
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/insightforge/app:v1"
gcloud builds submit --tag "$IMAGE" .      # needs a file named Dockerfile; otherwise use Option A
gcloud run deploy insightforge \
  --image="$IMAGE" --region="$REGION" \
  --allow-unauthenticated \
  --min-instances=0 --max-instances=1 \
  --cpu=1 --memory=512Mi \
  --timeout=3600 --session-affinity \
  --set-secrets=GOOGLE_API_KEY=gemini-api-key:latest \
  --set-env-vars=GEMINI_MODEL=gemini-3.5-flash-lite
```
- `--timeout=3600`: Streamlit keeps a websocket open for each visitor, and Cloud Run closes requests at the timeout (the visitor's page then reconnects).
- `--session-affinity`: keeps a visitor on the same instance.

## 4. Spending guard (recommended)
```bash
gcloud services enable billingbudgets.googleapis.com
gcloud billing budgets create --billing-account=YOUR_BILLING_ACCOUNT_ID \
  --display-name="insightforge" --budget-amount=5USD \
  --threshold-rule=percent=0.5 --threshold-rule=percent=1.0
```
Budgets send alerts; they don't stop spending.

## 5. Post-deploy smoke check
```bash
URL=$(gcloud run services describe insightforge --region="$REGION" --format='value(status.url)')
curl -fsS "$URL/_stcore/health"; echo        # expect: ok
```
Then in a browser:
1. Open `$URL`. The sidebar shows **"Live mode: Gemini (gemini-3.5-flash-lite)"**. If it says "Offline demo mode", the secret isn't reaching the service.
2. Click **"Sales sample"**, then ask: `How many rows does this file have?`
3. Expect three sections (Data Scout, Analyst, Report Writer), and the **Step trace** expander listing each agent, model and tool step.

Check the structured step logs:
```bash
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="insightforge" AND jsonPayload.event="tool"' \
  --limit=10 --format='value(jsonPayload)'
```
Each line has only: `event, agent, tool, duration_ms, status, error_type, mode, session` (a hash).

## Roll back or remove
```bash
gcloud run revisions list --service=insightforge --region="$REGION"
gcloud run services update-traffic insightforge --region="$REGION" --to-revisions=REVISION_NAME=100
# remove everything:
gcloud run services delete insightforge --region="$REGION"
gcloud artifacts repositories delete insightforge --location="$REGION"
gcloud secrets delete gemini-api-key
```

## Live evaluation (optional, uses the Gemini key)
```bash
GOOGLE_API_KEY=... python -m eval.run_live --split all --out ~/insightforge_eval_live.json
```
It pauses about a minute between questions, to stay inside the free tier.
