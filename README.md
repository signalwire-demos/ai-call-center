# SignalWire AI Call Center

A production-ready demonstration of SignalWire's **Programmable Unified Communications (PUC)** platform: a hybrid call center where AI agents and human agents work together, built entirely on Call Fabric.

## Features

- **AI-First Call Handling**: Natural language triage replaces IVR menus. Callers speak naturally; AI routes them to the right department.
- **Configurable Queue System**: Four routing strategies (FIFO, Round-Robin, Priority, Skill-Based) with a per-queue AI specialist, SLA thresholds, a hold cap that offers a callback, and agent skill levels.
- **Browser-Based Agent Phone**: WebRTC softphone via Call Fabric SDK. Agents go online, receive calls, and manage interactions from the browser.
- **AI-to-Human Handoff**: AI agents gather context (name, department, urgency), then transfer to the human queue. Agents see full AI context when taking calls.
- **AI Takeover**: A supervisor can take over a call the AI is handling and talk to the caller directly.
- **Outbound Calling**: Click-to-call from contact profiles, with dedicated AI agents for outbound sales and support follow-ups.
- **Knowledge Base (RAG)**: Upload documents to per-agent knowledge bases backed by pgvector. AI agents query them at runtime for accurate answers.
- **Real-Time Dashboard**: Live call status, queue depth charts, call distribution analytics, and supervisor views via WebSocket.
- **Contact Management**: Automatic contact creation from inbound calls, interaction history, custom fields, and inline editing.
- **Live Transcription**: Real-time transcription display with AI-generated summaries.
- **Multilingual + Live Translate**: The receptionist speaks English, Spanish, and French and greets returning callers in their stored language. When a caller's language doesn't match an available human agent, real-time bidirectional speech translation starts automatically on conference join (10 languages configured by default), and agents can toggle or swap the pair mid-call. Known limit: the platform has no ASR language auto-detect, so a first-time caller who opens in another language is understood only once they say enough for the agent to switch; see FEATURES.md.
- **Any queue gets an AI specialist**: Create a queue in Settings and callers who pick the assistant reach a generic specialist that configures itself for that team per call. No code, no restart.
- **Routing you can audit**: Every transfer records where the caller actually went and why, and every AI agent registers when it takes the call. Both show in Call Detail.
- **External Tools (MCP Gateway)**: Customer-configurable per-agent integrations. Paste an MCP gateway URL into Settings and the bound AI specialists gain whatever tools that gateway exposes (Salesforce, Zendesk, custom internal systems) as SWAIG functions. A bundled DemoShop gateway demonstrates the feature out of the box. Agent Assist can use a gateway's tools too: on a live call it looks things up and prepares actions for the agent to confirm (needs `COACH_ENABLED=true`).

## How It Works

```
Caller dials in
    │
    ▼
SignalWire Phone Number
    │  webhook: /api/swml/initial-call
    ▼
Backend creates Call record, returns SWML
    │  transfer → /receptionist
    ▼
AI Triage Agent
    │  "Hi, what's your name?"
    │  "Which department: Sales, Support, or Billing?"
    │
    ├─► "I want a human" ──► transfer_to_human()
    │       │                    │  SWML transfer → /api/queues/sales/route
    │       │                    ▼
    │       │              Queue Router
    │       │                    │
    │       │     ┌──────────────┼──────────────┐
    │       │     ▼              ▼              ▼
    │       │  Agent         No agents       Hold cap reached
    │       │  available     (hold loop)     (callback offered)
    │       │     │
    │       │     ▼
    │       │  Socket notification → Agent accepts → Conference
    │       │
    └─► "AI can help" ──► transfer_to_ai_specialist()
            │  SWML transfer → /sales-ai or /support-ai
            ▼
        AI Specialist (with RAG knowledge base)
            │
            └─► Can escalate to human queue if needed
```

### AI Agent Routes

The AI agents service (port 8080) hosts these routes:

| Route | Agent | Purpose |
|-------|-------|---------|
| `/receptionist` | CallCenterTriageAgent | Main triage: collects name, routes to department |
| `/sales-ai` | SalesAISpecialist | AI sales specialist with product knowledge (RAG) |
| `/support-ai` | SupportAISpecialist | AI support specialist with troubleshooting docs (RAG) |
| `/specialist` | GenericAISpecialist | AI specialist for any other queue; team, knowledge base and tools resolve per call from the queue (`?queue=<slug>`) |
| `/outbound-sales` | OutboundSalesAgent | Proactive outbound sales calls |
| `/outbound-support` | OutboundSupportAgent | Outbound support follow-ups |

## Prerequisites

- **Docker Desktop**: [Install Docker](https://docs.docker.com/get-docker/)
- **SignalWire Account**: [Sign up free](https://signalwire.com)
- **ngrok**: for local development webhooks. [Install ngrok](https://ngrok.com/download)
- **Phone Number**: at least one SignalWire phone number

## Quick Start

### 1. Clone and Configure

```bash
git clone <repository-url>
cd ai-call-center

# Copy environment template
cp .env.example .env
```

### 2. Edit `.env` with Your Credentials

The backend refuses to start while any secret in the second block is blank,
`SWML_BASIC_AUTH_PASSWORD` aside, or while `PUBLIC_URL` (step 3) is unset. It
names the missing one in `docker compose logs backend`. The SignalWire values
in the first block are not checked at boot: the stack starts without them, and
the phone in the dashboard reports what SignalWire refused.

```bash
# From your SignalWire Dashboard (https://signalwire.com/signin)
SIGNALWIRE_SPACE=yourspace.signalwire.com
SIGNALWIRE_PROJECT_ID=your-project-id
SIGNALWIRE_API_TOKEN=PTxxxxxxxxxxxxxxxxxxxxxxxx
SIGNALWIRE_PHONE_NUMBER=+1234567890        # the number callers dial
SIGNALWIRE_FROM_NUMBER=+1234567890         # caller ID for outbound; usually the same number
VITE_SIGNALWIRE_HOST=yourspace.signalwire.com

# Secrets you generate (commands below)
SECRET_KEY=<random>
JWT_SECRET_KEY=<random>
WEBHOOK_AUTH_PASSWORD=<random>             # SignalWire replays this on webhooks (user is WEBHOOK_AUTH_USER)
INTERNAL_AUTH_PASSWORD=<random>            # backend-to-agents API + signs callback URLs; distinct from the above
SWML_BASIC_AUTH_PASSWORD=<random>          # written into the AI agents' tool URLs (see Security notes)
SUBSCRIBER_PASSWORD_KEY=<fernet key>       # encrypts agents' Call Fabric passwords at rest

# Your first login. Self-service signup is off by default; this account is
# created at boot (only if it does not already exist) and you add agents
# from Settings > User Management. Password must be at least 12 characters.
ADMIN_EMAIL=you@example.com
ADMIN_PASSWORD=<at least 12 characters>
```

**Generate the secrets:**
```bash
# Run five times, one value per SECRET_KEY / JWT_SECRET_KEY / WEBHOOK_AUTH_PASSWORD / INTERNAL_AUTH_PASSWORD / SWML_BASIC_AUTH_PASSWORD
python -c "import secrets; print(secrets.token_urlsafe(32))"

# Fernet key for SUBSCRIBER_PASSWORD_KEY
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

> No Python on your machine? `docker run --rm python:3.11-slim python -c "import secrets; print(secrets.token_urlsafe(32))"` works for the random values, and `docker run --rm python:3.11-slim sh -c "pip -q install cryptography && python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"` for the Fernet key.

> Putting it on a public host? Also set `SIGNALWIRE_SIGNING_KEY` (Dashboard > API) so the routes your phone numbers call accept only requests SignalWire signed. See [Security notes](#security-notes-for-a-public-deployment).

### 3. Start ngrok

SignalWire needs to reach your local services. In a separate terminal:

```bash
ngrok http 80
```

Copy the HTTPS URL (e.g., `https://abc123.ngrok-free.app`) and set it in `.env`:

```bash
PUBLIC_URL=https://abc123.ngrok-free.app
```

One value covers backend webhooks and AI-agent transfers, because nginx routes both through the same origin. (`EXTERNAL_URL` and `AGENT_BASE_URL` are also read, as fallbacks.)

> **When the tunnel URL changes** (every restart on a free ngrok plan) you have two options. Either update `PUBLIC_URL` and run `docker compose up -d` (a plain `restart` does not re-read `.env`), or, with the stack running, set it at runtime as a platform admin:
>
> ```bash
> curl -X PUT http://localhost:5000/api/admin/deployment/public-url \
>   -H "Authorization: Bearer <admin token>" -H "Content-Type: application/json" \
>   -d '{"url": "https://new123.ngrok-free.app"}'
> ```
>
> Either way the backend re-points every phone number and Fabric resource it manages at the new URL, so no dashboard edits are needed, and re-hosts anything else in the project that still pointed at the previous host: the numbers' status callbacks, which carry the webhook login, and other projects' numbers on the same tunnel. After an `.env` change the backend does this when it starts, comparing against the URL it last synced to. `GET` on the same route shows the current value plus the URL ngrok's local API reports.

### 4. Start Services

```bash
docker compose up -d

# Verify all services are healthy
docker compose ps

# Watch logs (optional)
docker compose logs -f
```

### 5. Create the SWML Resource (Required for Agent Phone)

The agent's browser phone needs a SignalWire resource that returns SWML for joining conferences. This is what connects the agent to customer calls.

1. Go to your [SignalWire Dashboard](https://signalwire.com/signin) > **Resources**
2. Click **Add New** > **Script** > **SWML Script**
3. Set the **Request URL** to:
   ```
   https://YOUR-NGROK-URL/api/conferences/agent-conference
   ```
4. Save and copy the assigned address (e.g., `/public/agent-conference-swml`)
5. Add to your `.env`:
   ```bash
   AGENT_CONFERENCE_RESOURCE=/public/agent-conference-swml
   ```
6. Recreate the backend to pick up the change (a plain `restart` does not re-read `.env`):
   ```bash
   docker compose up -d
   ```

> **What this does:** When an agent dials into a conference via Call Fabric, SignalWire hits this resource URL. The backend returns SWML that joins the agent to the correct interaction conference.

### 6. Configure SignalWire Phone Number

In your [SignalWire Dashboard](https://signalwire.com/signin):

1. Go to **Phone Numbers** > Select your number
2. Set **Handle Calls Using** to **a SWML Script**
3. Set **When a Call Comes In** to:
   ```
   https://YOUR-NGROK-URL/api/swml/initial-call
   ```

No status callback is needed. SignalWire sends no call-state webhook for a call answered by a SWML script (the number's status callback is for cXML handlers, and the Calling Handler's is for outbound SMS), so the backend works out when a caller hangs up from the events it does get: the AI's hangup hook, the hold queue's leave events, conference events, live transcription's call-end report and the hold loop's requests.

### Direct-to-Queue Routing (Optional)

If you want a phone number to skip AI entirely and route callers straight to a human agent queue, set the number's webhook to:

```
https://YOUR-NGROK-URL/api/queues/{queue-slug}/direct-inbound
```

Replace `{queue-slug}` with any active queue slug (e.g., `sales`, `support`, `billing`). Callers hear a brief hold message and enter the queue immediately. This uses the same agent assignment, conference, and hold loop logic as AI-routed calls, without the triage step.

### 7. Call Fabric Subscribers (automatic)

Nothing to do here. Each user gets a Call Fabric subscriber the first time
they open the dashboard: the backend creates it through the SignalWire API,
stores the credentials encrypted with `SUBSCRIBER_PASSWORD_KEY`, and mints
the browser token from them. If the browser console shows a 502 from
`/api/fabric/token`, your `SIGNALWIRE_PROJECT_ID` / `SIGNALWIRE_API_TOKEN`
are wrong or the token lacks Fabric permissions. A stuck registration can be
reset per user from **Settings > User Management**.

### 8. Access the Application

| Service | URL | Purpose |
|---------|-----|---------|
| Everything, via nginx | http://localhost | Agent dashboard, API and AI agents on one origin. Start here. |
| Agent Dashboard (direct) | http://localhost:3100 | The Vite dev server behind nginx |
| Backend API | http://localhost:5000 | REST API + WebSocket |
| AI Agents | http://localhost:8080 | AI agent endpoints |
| Health Check | http://localhost:8080/health | AI agents health status |

### 9. Log In and Go Online

1. Open **http://localhost**
2. Sign in with the `ADMIN_EMAIL` / `ADMIN_PASSWORD` you set in `.env`
3. Go to **Settings** (top navigation) > **User Management** and use **Add user** to create an account for each human agent (self-service signup is disabled unless you set `ALLOW_PUBLIC_REGISTRATION=true`)
4. Open the status menu in the header (it says **Offline**), tick the queues you answer under **My queues** (Sales, Support, Billing), and choose **Available**
5. Call your SignalWire number from any phone. The AI triages the call and routes it to you.

## Architecture

### Request Flow

```
                     Internet
                        │
                        ▼
┌─────────────────── ngrok ───────────────────┐
│                       │                      │
│    ┌──────────── nginx (port 80) ──────────┐ │
│    │                  │                     │ │
│    │   /api/*         │    /receptionist    │ │
│    │   /socket.io     │    /sales-ai        │ │
│    │       │          │    /support-ai       │ │
│    │       ▼          │    /outbound-*       │ │
│    │   backend        │        │            │ │
│    │   (Flask)        │        ▼            │ │
│    │   port 5000      │    ai-agents        │ │
│    │       │          │    (Python)          │ │
│    │       │          │    port 8080         │ │
│    │       ▼          │        │            │ │
│    │   ┌───────┐      │        │            │ │
│    │   │ Redis │◄─────┼────────┘            │ │
│    │   └───────┘      │                     │ │
│    │   ┌──────────┐   │                     │ │
│    │   │ Postgres │◄──┼────────┘            │ │
│    │   │ (pgvector)│  │                     │ │
│    │   └──────────┘   │                     │ │
│    └──────────────────┘                     │ │
│                                              │
│    frontend (React + Vite) ─── port 3100     │
└──────────────────────────────────────────────┘
```

### Key Technologies

| Component | Technology | Purpose |
|-----------|-----------|---------|
| Backend | Flask + Gunicorn | REST API, SWML generation, call orchestration |
| Frontend | React + TypeScript + Vite | Agent desktop, contact management, admin |
| AI Agents | SignalWire Agents SDK (Python) | Conversational AI with SWAIG functions |
| Database | PostgreSQL + pgvector | Data storage + vector search for RAG |
| Cache | Redis | Agent status, queue state, pub/sub |
| Proxy | nginx | Unified routing for all services |
| Real-time | Socket.IO | Live call updates, queue events, transcription |
| Browser Phone | SignalWire Call Fabric SDK | WebRTC calling from the browser |

## Project Structure

```
ai-call-center/
├── ai-agents/                 # Python AI agents
│   ├── main_agent.py          # All agents: triage, specialists, outbound
│   ├── caller_speech.py       # Reads the transcript: silence, language, requests for a person
│   ├── intake.py              # Department intake questions and what the caller already answered
│   ├── backend_link.py        # Credentials, signed callback URLs and per-call lookups to the backend
│   ├── knowledge.py           # Knowledge base: indexing, search, what is preloaded into a prompt
│   ├── mcp_tools.py           # External tools over MCP gateways
│   ├── admin_api.py           # Internal API the backend uses to index and search collections
│   ├── requirements.txt
│   └── Dockerfile
├── backend/                   # Flask backend
│   ├── app/
│   │   ├── api/
│   │   │   ├── swml.py        # Initial call SWML generation
│   │   │   ├── conferences.py # Agent conference SWML resource
│   │   │   ├── queues.py      # Queue routing + agent assignment
│   │   │   ├── calls.py       # Call management + outbound
│   │   │   ├── admin.py       # Admin API (queues, KB, phone config)
│   │   │   ├── ai_control.py  # AI takeover / handback
│   │   │   └── webhooks.py    # SignalWire status callbacks
│   │   ├── models/            # SQLAlchemy models
│   │   │   ├── call.py        # Call (CallLeg, Conference: call_leg.py, conference.py)
│   │   │   ├── user.py        # User (with subscriber fields)
│   │   │   ├── contact.py     # Contact + custom fields
│   │   │   └── queue.py       # Queue + QueueAgentAssignment
│   │   ├── services/
│   │   │   ├── queue_service.py       # Redis queue + routing strategies
│   │   │   ├── callcenter_socketio.py # Real-time events
│   │   │   └── redis_service.py       # Redis client helpers
│   │   └── utils/
│   │       ├── url_utils.py   # Public URL resolution, signed callback URLs
│   │       └── jwt_utils.py   # JWT auth
│   ├── migrations/            # Alembic database migrations
│   └── Dockerfile
├── frontend/                  # React + TypeScript
│   ├── src/
│   │   ├── pages/
│   │   │   ├── UnifiedAgentDesktop.tsx  # Main agent workspace
│   │   │   ├── Admin.tsx               # Admin settings
│   │   │   ├── Login.tsx / Register.tsx
│   │   ├── components/
│   │   │   ├── unified/       # Dashboard panels, queue list, charts
│   │   │   ├── contacts/      # Contact detail, interaction history
│   │   │   └── shared/        # Reusable components
│   │   ├── contexts/
│   │   │   ├── CallFabricContext.tsx  # Call Fabric SDK state
│   │   │   └── SocketContext.tsx      # WebSocket connection
│   │   └── stores/            # Zustand state management
│   └── Dockerfile
├── nginx/
│   └── nginx.conf             # Reverse proxy routing
├── scripts/
│   └── init.sql               # Database schema initialization
├── docker-compose.yml
├── .env.example
└── README.md
```

## Docker Services

| Container | Port | Purpose |
|-----------|------|---------|
| `callcenter-nginx` | 80 | Reverse proxy; all traffic enters here |
| `callcenter-frontend` | 3100 | React agent dashboard (Vite dev server; nginx proxies it on 80) |
| `callcenter-backend` | 5000 | Flask API + Socket.IO |
| `callcenter-agents` | 8080 | Python AI agents |
| `callcenter-postgres` | 5432 | PostgreSQL with pgvector |
| `callcenter-redis` | 6379 | Agent status, queues, pub/sub |

## Common Commands

```bash
# Start / stop
docker compose up -d
docker compose down

# View logs
docker compose logs -f backend
docker compose logs -f ai-agents

# Restart a single service (picks up code changes via volume mounts)
docker compose restart backend

# Full rebuild (needed after dependency changes)
docker compose up -d --build

# Reset everything (database, Redis, all state)
docker compose down -v
docker compose up -d

# Database shell
docker compose exec postgres psql -U ccuser -d callcenter

# Redis shell
docker compose exec redis redis-cli

# Backend shell
docker compose exec backend bash
```

## Environment Variables

### Required

| Variable | Description |
|----------|-------------|
| `SIGNALWIRE_SPACE` | Your SignalWire space (e.g., `yourspace.signalwire.com`) |
| `SIGNALWIRE_PROJECT_ID` | Project ID from SignalWire Dashboard |
| `SIGNALWIRE_API_TOKEN` | API token (starts with `PT`) |
| `SIGNALWIRE_PHONE_NUMBER` | Your SignalWire phone number (E.164) |
| `SUBSCRIBER_PASSWORD_KEY` | Fernet key for encrypting subscriber passwords |
| `SECRET_KEY` | Flask session secret |
| `JWT_SECRET_KEY` | Secret for JWT authentication tokens |
| `WEBHOOK_AUTH_PASSWORD` | HTTP Basic password SignalWire replays on webhook callbacks (`WEBHOOK_AUTH_USER` defaults to `signalwire`). Required unless `WEBHOOK_AUTH_REQUIRED=false` |
| `INTERNAL_AUTH_PASSWORD` | Secret for the private backend-to-agents API, and the key that signs the callback URLs handed to SignalWire. Keep it distinct from `WEBHOOK_AUTH_PASSWORD`. Required unless `WEBHOOK_URL_AUTH=basic` |
| `SWML_BASIC_AUTH_PASSWORD` | HTTP Basic password the AI agents write into their tool URLs. The agents don't check it; see [Security notes](#security-notes-for-a-public-deployment) |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | First admin account, seeded at boot if it does not exist. Without a password no account is created and nobody can log in |
| `VITE_SIGNALWIRE_HOST` | SignalWire space hostname (for frontend SDK) |
| `PUBLIC_URL` | Your public (ngrok) URL, for webhooks and AI-agent transfers. `EXTERNAL_URL` / `AGENT_BASE_URL` are also read, as fallbacks |
| `AGENT_CONFERENCE_RESOURCE` | SWML resource address from SignalWire Dashboard (e.g., `/public/agent-conference-swml`) |

### Optional

| Variable | Default | Description |
|----------|---------|-------------|
| `SIGNALWIRE_FROM_NUMBER` | `SIGNALWIRE_PHONE_NUMBER` | Caller ID for outbound calls; must be a number your space owns |
| `SWML_BASIC_AUTH_USER` | `agent` | HTTP Basic user paired with `SWML_BASIC_AUTH_PASSWORD` |
| `WEBHOOK_AUTH_USER` | `signalwire` | HTTP Basic user the platform replays on inbound webhooks. With `WEBHOOK_URL_AUTH=basic` the backend and agents embed the pair in the callback URLs they hand SignalWire. |
| `WEBHOOK_URL_AUTH` | `token` | How callback URLs handed to SignalWire are authenticated: `token` (signed, expiring, keyed by `INTERNAL_AUTH_PASSWORD`) or `basic` (the webhook password in the URL, which rendered SWML publishes) |
| `SIGNALWIRE_SIGNING_KEY` | (unset) | Your project's Signing Key (Dashboard > API). When set, the phone-number routes (`/api/swml/initial-call`, `/ai-specialist/<slug>`, `/queues/<slug>/direct-inbound`) refuse requests SignalWire didn't sign. Set it for anything public; `docker-compose.prod.yml` requires it |
| `ALLOW_PUBLIC_REGISTRATION` | `false` | Enable the self-service signup page. Leave off unless you front it with your own captcha and rate limiting |
| `WEBHOOK_AUTH_REQUIRED` | `true` | Enforce HTTP Basic on `/api/webhooks/*` and `/api/queues/<id>/route` callbacks. Default is enforce; set to `false` only as a temporary rollout downgrade until every producer (AI agents, `/api/swml/initial-call`, phone-number assigns) signs its callback URLs. `/api/internal/*` always enforces independent of this flag. |
| `CORS_ORIGINS` | `http://localhost,http://localhost:3000,http://localhost:3100,http://localhost:5173` | Comma-separated origin allowlist for the API and the live (Socket.IO) connection. `PUBLIC_URL`'s origin is always on it, so production needs nothing here unless the dashboard is served from another origin. Browsers reject `*` when credentials are enabled. |
| `DEMO_MCP_USER` / `DEMO_MCP_PASSWORD` | `demo` / `demo` (dev compose) | Login for the bundled DemoShop gateway. The backend sets the same pair on the bundled External Tools connection at every boot. `docker-compose.prod.yml` requires a password |
| `WEBHOOK_EVENT_RETENTION_DAYS` | (unset) | Every webhook from SignalWire is stored with its payload, which includes what callers said. Unset keeps them forever; a number of days deletes older ones hourly. A call older than that keeps its transcript, summary, notes and which AI agents handled it, but loses its event timeline |
| `WEBHOOK_CAPTURE_MAX_MB` | `20` | Size at which the debugging files in `backend/captures/` (raw post-prompt payloads) are rotated; one older copy is kept |
| `OPENAI_API_KEY` | (unset) | Optional. When set, user-entered contact + AI-message text runs through OpenAI's moderation endpoint. Without a key the regex blocklist is the only check. |

## Security notes for a public deployment

- The AI agent routes (`/receptionist`, `/sales-ai`, …) and their tool endpoints (`/<route>/swaig/`) answer anyone who reaches them. The SWML they return writes `SWML_BASIC_AUTH_USER` / `SWML_BASIC_AUTH_PASSWORD` into the tool URLs, but the agents don't check that pair (nginx would have to; see the commented `auth_basic` lines in `nginx/nginx.prod.conf`), so treat the agent routes and everything in their SWML as public. The callback URLs in it carry signed tokens that expire and work only for the path they were issued for (`WEBHOOK_URL_AUTH=token`, the default). The agents read a caller's records through `/api/internal/call-context`, which needs that call's own signed token. `WEBHOOK_URL_AUTH=basic` puts the webhook password in those URLs instead, which publishes it; don't use it on a public host.
- Numbers must be assigned through Settings > Phone Numbers (handler `/api/swml/initial-call`). If a number points straight at an agent route such as `/receptionist`, re-assign it there: such a call gets no knowledge base or external tools and cannot be handed to a person, because the agent holds no token for a call the backend never saw.
- Set `SIGNALWIRE_SIGNING_KEY`. The phone-number routes are what your numbers fetch when someone calls, so they can't carry credentials of ours; without the key anyone can post a made-up call to them, and the call token it returns can expose what we know about the number's caller.
- `WEBHOOK_AUTH_REQUIRED` defaults to enforce. Leave it there.
- Sign-in sessions: access tokens last 15 minutes and refresh tokens 30 days. Deactivating or deleting a user cuts their tokens off on the next request, but signing out only clears the browser; there is no server-side logout or refresh-token rotation, so a stolen refresh token works until it expires or the user is deactivated.
- Use `docker-compose.prod.yml` behind TLS for anything public; it refuses to boot without real secrets, `SIGNALWIRE_SIGNING_KEY` included. Leave `TRUSTED_PROXY_COUNT` at 1 unless a CDN sits in front of nginx; set too high, a client can pick the address the login rate limit sees.
- There is no public multi-tenant or demo mode in this repository; SignalWire's hosted demo is a private extension on the same core (`backend/app/hosted.py` is the seam).

## Troubleshooting

### Calls not reaching the app
- Open Settings > Phone Numbers as an admin: the Public URL card shows the origin in force and, in development, the tunnel ngrok is currently serving. If they differ, click "Use this URL"; if a number is marked drifted, "Re-point everything" fixes it.
- Without the UI: `GET /api/admin/deployment/public-url` shows the same, and `PUT` sets it.
- Check that your SignalWire phone number's webhook URL points to `<PUBLIC_URL>/api/swml/initial-call`
- Check backend logs: `docker compose logs -f backend`
- With `SIGNALWIRE_SIGNING_KEY` set, a `SignalWire signature ... (rejected)` line in the backend log means the key isn't your project's Signing Key, or the number calls a different address than your Public URL (the signature covers the full URL). Fix the key or the Public URL; leaving the key empty turns the check off.
- The AI agents log `webhook signature validation is disabled` at startup, once per agent. That's expected: the signing key goes to the backend only, and the agents' own check hasn't been tested on live calls, so don't give the agents the key. Their routes are public either way; see [Security notes](#security-notes-for-a-public-deployment).

### Backend exits at boot after updating
`Missing required environment variable: INTERNAL_AUTH_PASSWORD` means your `.env` has no value for it, which is common in an `.env` written for an earlier version. Generate a new value (Step 2), add `INTERNAL_AUTH_PASSWORD=<it>` to `.env` and run `docker compose up -d`, which also gives the AI agents the new value.

`SUBSCRIBER_PASSWORD_KEY is not a valid Fernet key` means the value is still the placeholder from an old `.env.example`, or a random string. It has to come from the Fernet command in Step 2.

### The login page says no admin account exists
The first admin is created at boot from `ADMIN_EMAIL` and `ADMIN_PASSWORD`, and only when the password is 12 characters or longer and no account already uses that address. Set both in `.env` and bring the stack up again with the command you started it with (`docker compose up -d` in development; add your `-f docker-compose.prod.yml` in production). `docker compose logs backend | grep seed_first_admin` shows what the last boot decided.

### Agent phone not working (no calls / "ending" immediately)
- Verify the **SWML resource** is set up in SignalWire Dashboard (see Step 5 above)
- Ensure the resource's Request URL points to your **current** ngrok URL: `https://YOUR-NGROK-URL/api/conferences/agent-conference`
- Check `AGENT_CONFERENCE_RESOURCE` in `.env` matches the resource address in the dashboard
- Check `VITE_SIGNALWIRE_HOST` in `.env` matches your SignalWire space
- Check browser console for WebRTC errors; the SDK needs about 10 seconds to initialize

### AI agent says "no agents available"
- Make sure you're **Available** (the status menu in the header) and have the caller's queue ticked under **My queues**
- After a call you're in **After Call** (wrap-up) for a minute, then back to **Available** automatically; choose **Available** to skip the rest
- Check Redis state: `docker compose exec redis redis-cli SMEMBERS agents:available`
- If stale data, flush it: `docker compose exec redis redis-cli FLUSHDB` and restart backend

### AI agents not responding
- Check agent health: `curl http://localhost:8080/health`
- Check logs: `docker compose logs ai-agents`
- Verify `PUBLIC_URL` (Settings > Phone Numbers > Public URL) is your current ngrok URL

### ngrok URL changed
When ngrok restarts you get a new URL. Set it once, either way below; the backend re-points the phone numbers and the agent-conference resource for you (no Dashboard edits):
- In **Settings > Phone Numbers**, the Public URL card shows the tunnel ngrok is serving: click **Use this URL**
- Or update `PUBLIC_URL` in `.env` and run `docker compose up -d` (a plain `restart` does not re-read `.env`)

### DemoShop tools fail (External Tools "Test" says 401)
The bundled connection's login has to match `DEMO_MCP_USER` / `DEMO_MCP_PASSWORD`. The backend sets it at boot from the same `.env`, so after changing either, run `docker compose up -d` (a plain `restart` does not re-read `.env`). If you edited the DemoShop connection's login in Settings, the next boot puts the `.env` pair back.

### Assist never opens its widget, or its settings show no tools
Assist uses the tools on gateways bound to it. In **Settings > External Tools**, edit the gateway and tick **Agent Assist**. The bundled DemoShop gateway is ticked for you (the backend's migrations do it at start-up, on an existing install too); a gateway you add is not. Assist itself needs `COACH_ENABLED=true`, and what it may do with each tool is under **Settings > Agent Assist > Scope and tools**.

### Database errors
```bash
# Reset database completely
docker compose down -v
docker compose up -d
```

## Development

Docker Compose is the only supported way to run the stack. The database's base schema comes from `scripts/init.sql`, which the Postgres container runs on an empty volume (the migrations build on it and cannot create a database from nothing), and nginx is what puts the dashboard, the API and the AI agents on the one origin SignalWire calls.

You still edit code on your machine. `backend/`, `ai-agents/` and `frontend/` are mounted into their containers:

- Frontend changes reload in the browser on save.
- Python changes need a restart: `docker compose restart backend` or `docker compose restart ai-agents`.
- A changed `.env` needs `docker compose up -d`. A plain `restart` does not re-read it.

The backend and agent tests run inside the containers, with the stack up. The frontend checks run on your machine and need Node.js 20 or newer:

```bash
make test            # backend and AI agents, in their containers
make test-frontend   # lint, typecheck, unit tests and build, on the host
```

## Resources

- [SignalWire Documentation](https://developer.signalwire.com)
- [SignalWire SDK for Python](https://github.com/signalwire/signalwire-python)
- [SWML Reference](https://developer.signalwire.com/sdks/reference/swml/overview)
- [Call Fabric SDK](https://developer.signalwire.com/sdks/reference/browser-sdk/00-getting-started)

## License

MIT License. See the LICENSE file for details.
