# Deploy the core app to Vultr (Singapore) + Cloudflare R2

The manual for running NextRole's **core app** (frontend, backend agent server, core-server, Postgres, Redis) on one Vultr VPS, with binary artifacts in Cloudflare R2, Google-only sign-in, the model locked to the code default (`google_genai:gemini-helium`), and per-user usage quotas sized for a $100 LLM budget. The analytics stack (ClickHouse, Dagster, dbt, Cube, Superset) and the analytics agent are out of scope.

Production now runs this stack on Oracle Cloud. To deploy updates and operate it, see [`deploy/oracle/README.md`](../oracle/README.md).

```
Browser ──https──▶ Cloudflare (DNS + proxy, TLS) ──https──▶ Vultr VPS (Singapore)
                                                             Caddy :443
                                                               ├─ app.next-role.dev → frontend:3000 (Next.js + Better Auth)
                                                               └─ api.next-role.dev → backend:8000 (agent server, SSE)
                                                             core-server (gRPC) · Postgres 18 · Redis 8
backend ──S3 API──▶ Cloudflare R2 (uploads + rendered PDFs)
backend ──▶ Gemini API (gemini-helium) · LlamaParse · Tavily/TinyFish
```

Placeholders used below: `next-role.dev` (the zone already on Cloudflare), `app.` for the UI and `api.` for the agent server. Swap in your own names if they differ.

## Part 1 — What this folder adds

| File | Purpose |
| --- | --- |
| `docker-compose.yml` | Production stack: Caddy, frontend (`next build`, standalone), backend + core-server (no hot reload, no bind mounts), Postgres, Redis, and a one-shot `auth-migrate`. Core only: no SeaweedFS (R2 instead), no analytics stack, only `career_agent` registered. Only Caddy publishes a port. |
| `Caddyfile` | TLS with the Cloudflare Origin certificate, `app.` → frontend, `api.` → backend with SSE flushing, `404` for `/docs`, `/openapi.json`, `/metrics`, `/noauth`, and `/info` reduced to the two stream flags the frontend reads. |
| `.env.example` | Every production setting, with the recommended limits filled in. |
| `google-oauth-logo.png` | 120×120 logo for the Google consent screen (Part 3, step 4), cut from `docs/images/next-role-logo-transparent.png`. |

The shared-deployment limits are env flags in the app itself, **off by default**, so a local clone keeps every capability (README "Shared deployment limits"):

| Flag | Local default | This deployment | Effect |
| --- | --- | --- | --- |
| `AUTH_EMAIL_PASSWORD_ENABLED` | `true` | `false` | Google-only login; Better Auth's email endpoints are disabled, not just hidden |
| `MODEL_OVERRIDE_ENABLED` | `true` | `false` | The backend ignores per-run model choices, so a direct API call cannot pick a pricier model; Settings hides the fields |
| `QUOTA_*` | `0` (off) | Part 2 | Per-user and global limits, `429` with the reset time, "N runs left today" in the composer |

The production compose file also sets `REQUIRE_AUTH=true`, `LANGGRAPH_AUTH`, `disable_mcp` / `disable_a2a`, `CORS_ALLOW_ORIGINS`, and the frontend build arg `NEXT_PUBLIC_CONNECTION_SETTINGS_ENABLED=false` (Settings hides the Deployment URL / Assistant ID / LangSmith key fields and the app ignores stored values) itself, so they are not in `.env`. R2 needs no code: `OBJECT_STORE_*` takes its endpoint, region `auto` and path-style addressing as-is.

## Part 2 — Sizing the quota for a $100 budget

Gemini Helium [list prices](https://aistudio.google.com/docs/pricing): $1.50 / 1M input tokens, $7.50 / 1M output (thinking included), $0.075 / 1M cache reads. The career agent caches well (86% of input tokens were cache reads in local history), so cost is driven by how many subagents a run fans out to, not by message count.

| Run type | Example | Estimated cost |
| --- | --- | --- |
| Light | follow-up question, small edit to a file | $0.02 – $0.04 |
| Medium | parse a CV + JD, one research pass | $0.10 – $0.30 |
| Heavy | full prep: research + tailored resume + interview prep + battlecard (4 subagents) | $0.75 – $1.90 |

These are estimates, not measured on Gemini: local history ran on OpenAI models and its token counts exclude subagent calls, so treat them as a floor and re-check against the AI Studio [Spend page](https://aistudio.google.com/spend) after the first week.

A run-count cap alone does not protect the budget, because one heavy run costs as much as 50 light ones. The recommended design caps both, and adds a global ceiling:

| Limit | Default | Env var | What it buys |
| --- | --- | --- | --- |
| Runs per user, rolling 24 h | 10 | `QUOTA_RUNS_PER_DAY` | Simple rule users understand (≈ 2 roles prepped per day) |
| Runs per user, rolling 7 days | 30 | `QUOTA_RUNS_PER_WEEK` | Stops daily maximums every day |
| Est. spend per user, rolling 24 h | $1.50 | `QUOTA_USD_PER_DAY` | About one full prep per day |
| Est. spend per user, rolling 7 days | $4.00 | `QUOTA_USD_PER_WEEK` | Caps a single user at ~4% of the budget per week |
| Est. spend, all users, rolling 24 h | $3.00 | `QUOTA_GLOBAL_USD_PER_DAY` | **The real guarantee: the $100 budget lasts at least ~33 days whatever users do** |
| Concurrent runs per user | 1 | `QUOTA_MAX_CONCURRENT_RUNS` | No parallel fan-out from several tabs |

Quotas are checked when a run starts, so an in-flight run always finishes; the worst overshoot is one heavy run (~$1.90). A cap of 50 runs a week would be too generous on its own: 50 heavy runs can reach ~$95 from a single user.

Two more limits outside the app:

- **AI Studio spend cap** on a dedicated project (Part 3, step 5). The hard backstop if the app's meter is ever wrong.
- **Who can sign up.** With open Google sign-in, anyone with a Google account (or ten of them) shares your $3/day. Start as a closed beta: keep the Google OAuth app in **Testing** status, where only the test users you list (up to 100) can sign in. This needs no code. Publish the app to production later, once you want open sign-up (Part 3, step 4, "Open sign-up").

## Part 3 — Console setup, step by step

Do these in order. Keep a scratch note of every value marked **save**; they go into the server's `.env` in step 6.

### 1. Cloudflare R2 (artifact storage)

1. Cloudflare dashboard → **R2 Object Storage**. First time: accept the R2 plan (free tier: 10 GB storage, no egress fees).
2. **Create bucket** → name `next-role-artifacts` → Location: **Automatic**, with location hint **Asia-Pacific (APAC)** → Default storage class: Standard → **Create bucket**.
3. In the bucket → **Settings**: leave **Public access** disabled (R2.dev subdomain off, no custom domain). The backend reads and writes with API credentials; nothing is served publicly.
4. R2 overview → **Manage R2 API Tokens** (or *API* → *Manage API tokens*) → **Create API token**:
   - Permissions: **Object Read & Write**
   - Specify bucket(s): **Apply to specific buckets only** → `next-role-artifacts`
   - TTL: forever (rotate manually)
5. **Save** the *Access Key ID*, *Secret Access Key*, and the *S3 endpoint* `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`. The secret is shown once.

### 2. Vultr VPS (Singapore)

1. **SSH key**: **Account → SSH Keys** (under **OTHER**) **→ Add SSH Key**, or the add button in the deploy form's **SSH Keys** section. Paste a personal **public** key: the one-line `.pub` file, for example `pbcopy < ~/.ssh/id_ed25519.pub`; none yet → `ssh-keygen -t ed25519`. Never paste the private key (no `.pub`), and keep work keys off this box. Vultr installs account keys only at deploy time, and adding one to a running instance from the console reinstalls it, so add the key before **Deploy Now** (afterwards, use `ssh-copy-id`).
2. **Network → Firewall → Add Firewall Group** `next-role-web` with inbound IPv4 rules (and the same for IPv6):
   - SSH, TCP 22, source **My IP**
   - HTTPS, TCP 443, source **Cloudflare** (Vultr's built-in Cloudflare source list, so only Cloudflare can reach the origin)
   - Nothing else. Port 80 stays closed: TLS uses a Cloudflare Origin certificate (step 3), not ACME.
3. **Products → Deploy (+)**:
   - Type: **Cloud Compute – Shared CPU**, *Regular* or *High Performance*
   - Location: **Singapore**
   - Image: **Ubuntu 26.04 LTS x64** (standard support to 2031; Docker publishes packages for it). Not 26.10: an interim release with ~9 months of support. 24.04 LTS also works if you already have it.
   - Plan: **2 vCPU / 4 GB RAM** (≈ 80 GB SSD). The running stack needs ~1–1.5 GB; the headroom is for `next build` and WeasyPrint PDF renders. 2 GB is too tight to build the frontend.
   - Additional features: **Auto Backups** on (whole-disk daily snapshots, covers Postgres), **IPv6** on
   - SSH Keys: select yours. Firewall Group: `next-role-web`. Hostname: `next-role-prod`
   - **Deploy Now**. **Save** the public IPv4 (and IPv6).

### 3. Cloudflare DNS + TLS

1. Zone `next-role.dev` → **DNS → Records → Add record**, four times (IPv4 and IPv6 for each host):
   - `A` `app` → VPS IPv4, **Proxied** (orange cloud)
   - `A` `api` → VPS IPv4, **Proxied**
   - `AAAA` `app` → VPS IPv6, **Proxied**
   - `AAAA` `api` → VPS IPv6, **Proxied**
   - Never `@`: the bare domain is the landing site on Cloudflare Pages. With AAAA records Cloudflare may reach the origin over IPv6, so the `next-role-web` IPv6 rules (step 2) must mirror IPv4, or some requests fail with 52x.
2. **SSL/TLS → Overview**: encryption mode **Full (strict)**.
3. **SSL/TLS → Origin Server → Create Certificate**: RSA (2048), hostnames `app.next-role.dev`, `api.next-role.dev`, validity 15 years → **Create**. **Save** the certificate and private key as `origin.pem` and `origin-key.pem` (the key is shown once).
4. **SSL/TLS → Edge Certificates**: **Always Use HTTPS** on, **Minimum TLS Version** 1.2.
5. Abuse guard: **Security → Security rules → Create rule → Rate limiting rule**. The Free plan allows one rule, matching on path only (no hostname), so it covers the whole zone:
   - Name `per-ip flood guard`; match **URI Path** wildcard `/*` (or starts with `/`). Optional: **And** URI Path does not start with `/_next/`, so cached JS/CSS chunks don't count.
   - Characteristics **IP**; **100** requests per **10 s** → **Block** for **10 s**.
   - A first app load is ~30–60 requests, and users behind one office or mobile IP share the counter. If **Security → Events** shows real users blocked, raise it to 200. The in-app quota is the cost control; this only blunts floods.

Streaming works through the Cloudflare proxy: the agent server sends an SSE heartbeat every 5 s, well inside Cloudflare's 100 s idle timeout.

### 4. Google OAuth client

1. [Google Cloud Console](https://console.cloud.google.com/) → project picker → **New project** `next-role` → **Create**, then select it.
2. **Google Auth Platform → Branding** (first time: **Get started**): app name `NextRole`, support email, developer contact email. Optional: logo (`deploy/vultr/google-oauth-logo.png`; uploading it sends branding back for review, a few business days), home page `https://next-role.dev`.
3. **Audience**: User type **External**, Publishing status **Testing** → **Test users → Add users**: the Google emails of your beta users (max 100). This list is your allowlist (Part 2).
4. **Data Access**: scopes `openid`, `.../auth/userinfo.email`, `.../auth/userinfo.profile` only. They are non-sensitive, so no Google verification review is needed now or later.
5. **Clients → Create client** → Application type **Web application**, name `next-role-prod`:
   - Authorized JavaScript origins: `https://app.next-role.dev`
   - Authorized redirect URIs: `https://app.next-role.dev/api/auth/callback/google`
   - **Create** → **save** the *Client ID* and *Client secret*.

In Testing status users see a "Google hasn't verified this app" notice on first sign-in; that is expected for a closed beta. Publishing to production later requires a privacy policy URL on the consent screen (see Part 5).

#### Open sign-up (any Google account)

Better Auth creates the account on a user's first Google sign-in, so open sign-up is a Google-side change only: no code, `.env`, or redeploy. Do it at launch or any time later:

1. **Deploy the landing site** (`deploy/landing/`) so `https://next-role.dev/privacy` and `/terms` load and the home page footer links to both. Google's branding check fetches them.
2. **Branding**: home page `https://next-role.dev`, privacy policy `https://next-role.dev/privacy`, terms of service `https://next-role.dev/terms`, and `next-role.dev` under **Authorized domains**.
3. **Verify the domain** in [Google Search Console](https://search.google.com/search-console), signed in as an Owner or Editor of the Google Cloud project (the Cloudflare login email doesn't matter): **Add property → Domain** → `next-role.dev`, add the `google-site-verification=` TXT record on Cloudflare at `@`, **Verify**. Google asks for 24 hours after this before the next step.
4. **Audience → Publishing status → Publish app** (Testing → In production). The test-user list and its 100-user cap stop applying.
5. **Branding → Verify branding**. Until it passes, the consent screen shows the domain instead of `NextRole`; sign-in itself already works.

The scopes from step 4 are non-sensitive, so data access needs no verification; only the branding (name, links, and logo if you upload one) is reviewed. The user support email can only be the signed-in Google account or a Google Group it manages, so a forwarding-only address like `hello@next-role.dev` needs its own Google account ("Use your existing email" at sign-up) with Owner or Editor on the project before it can be picked.

With open sign-up one person can make several Google accounts, each with its own per-user quota. `QUOTA_GLOBAL_USD_PER_DAY` and the AI Studio spend cap still protect the budget, but a drained global cap blocks everyone until the 24 h window rolls; if that happens, tighten the per-user `QUOTA_*` values rather than raising the global one. Don't open email/password sign-up (`AUTH_EMAIL_PASSWORD_ENABLED=true`) for this: there is no email verification, so anyone can register any address and script throwaway accounts.

### 5. Google AI Studio (the Gemini API key)

1. [AI Studio → Projects](https://aistudio.google.com/projects): create or import a separate project `next-role-prod` and click **Set up billing**. New accounts prepay, with a first purchase of usually $5. **Don't run production on the Free Tier:** Google may use free-tier content to improve its products and have people review it, and its [terms](https://aistudio.google.com/docs/terms) require paid services for users in the EEA, Switzerland, and the UK. CVs are personal data.
2. [Spend](https://aistudio.google.com/spend) → **Monthly spend cap → Edit spend cap**: `$100` (or lower) for this project. Billing data lags by about 10 minutes, so spend can pass the cap slightly.
3. [API keys](https://aistudio.google.com/api-keys) → **Create API key** in project `next-role-prod` → **save** it. Use this key only on the server, never your local dev key.
4. On a prepaid account, watch the balance: at $0 every key on that billing account stops working (HTTP 402) until you add credits, and credits expire after 12 months.

Also create production keys for **LlamaCloud** (document parsing) and **Tavily** or **TinyFish** (web research). Both have free monthly tiers; check their quotas against the run caps above (one heavy run uses several searches; every uploaded CV/JD is one parse).

### 6. Server bootstrap (SSH, ~15 minutes)

Everything else is UI; this part is a few commands. All `docker compose` commands run from the repo root, and Compose reads `deploy/vultr/.env` on its own.

Optional, once per laptop: a `~/.ssh/config` entry, so `ssh next-role-prod` works. `IdentityFile` must be the private half of the key you added in step 2; `IdentitiesOnly` offers just that key, so a machine with several keys isn't cut off after too many failed attempts:

```
Host next-role-prod
  HostName <VPS_IPV4>
  User root
  IdentityFile ~/.ssh/id_ed25519
  IdentitiesOnly yes
```

```bash
ssh next-role-prod   # or: ssh -i ~/.ssh/id_ed25519 root@<VPS_IPV4>
```

A `root@…'s password:` prompt means the key was not accepted: fix `IdentityFile`, or install the key from the laptop with `ssh-copy-id -i ~/.ssh/id_ed25519.pub next-role-prod`. `ssh -o PasswordAuthentication=no next-role-prod true` must succeed before you turn passwords off below.

```bash
# Key-only SSH (only after the check above passes; 00- sorts before cloud-init's 50- file, and the first value wins)
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/00-hardening.conf
sshd -t && systemctl reload-or-restart ssh
sshd -T | grep -E '^(passwordauthentication|permitrootlogin)'   # expect: no, prohibit-password
```

Keep this session open and confirm `ssh next-role-prod` still works from a second terminal before logging out.

```bash
# Wait for first-boot provisioning (it holds the apt lock), then updates, a 2 GB swap file
# (insurance during next build), unattended security upgrades
cloud-init status --wait
apt-get update && apt-get -y upgrade
# Vultr's Ubuntu image may already ship an active /swapfile ("Text file busy"); only add one if none
swapon --show | grep -q . || { fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile \
  && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab; }
apt-get install -y unattended-upgrades git
```

```bash
# Docker Engine + Compose plugin (official convenience script)
curl -fsSL https://get.docker.com | sh
```

```bash
git clone https://github.com/tam159/next-role.git /opt/next-role
cd /opt/next-role
cp deploy/vultr/.env.example deploy/vultr/.env && chmod 600 deploy/vultr/.env
```

Put the Cloudflare Origin certificate from step 3 in place (the folder is gitignored):

```bash
mkdir -p /opt/next-role/deploy/vultr/certs && chmod 700 /opt/next-role/deploy/vultr/certs
nano /opt/next-role/deploy/vultr/certs/origin.pem       # paste the certificate
nano /opt/next-role/deploy/vultr/certs/origin-key.pem   # paste the private key
```

Fill `deploy/vultr/.env` (`nano deploy/vultr/.env`). Everything not listed keeps its `.env.example` value:

| Variable | Value |
| --- | --- |
| `APP_DOMAIN` / `API_DOMAIN` | `app.next-role.dev` / `api.next-role.dev` (the API URL is baked into the frontend at build time) |
| `GOOGLE_API_KEY` | Gemini API key from step 5 (not the OAuth client from step 4) |
| `LLAMA_CLOUD_API_KEY`, `TAVILY_API_KEY` or `TINYFISH_API_KEY` | production keys (`WEB_SEARCH_PROVIDER` picks one) |
| `POSTGRES_PASSWORD` | `openssl rand -hex 24` |
| `BETTER_AUTH_SECRET` | `openssl rand -base64 32` |
| `GOOGLE_AUTH_CLIENT_ID` / `GOOGLE_AUTH_CLIENT_SECRET` | from step 4 |
| `OBJECT_STORE_ENDPOINT` | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` |
| `OBJECT_STORE_ACCESS_KEY` / `OBJECT_STORE_SECRET_KEY` | R2 token from step 1 |
| `QUOTA_*` | keep the Part 2 defaults; adjust later from real usage |
| `LANGCHAIN_TRACING_V2` | `false` unless you will actually read traces: they contain users' CV text |

Build and start, then create the Better Auth tables once:

```bash
cd /opt/next-role
docker compose -f deploy/vultr/docker-compose.yml up -d --build
docker compose -f deploy/vultr/docker-compose.yml run --rm auth-migrate
docker compose -f deploy/vultr/docker-compose.yml ps
```

All services should report `healthy` within about two minutes of the build finishing (the first build takes several minutes on 2 vCPUs). `core-server` applies the agent server's schema migrations when it boots (`backend/storage/migrations/`, additive and idempotent); the `usage_ledger` table is created on the first run.

### 7. Smoke test

1. `https://app.next-role.dev` → the login page shows **only** "Continue with Google". Sign in with a test-user account; a Google account that is not on the test-user list must be refused by Google.
2. Upload a CV, ask for a short task. The file appears in Cloudflare → R2 → `next-role-artifacts` under `users/<id>/career_agent/…`, and a rendered PDF downloads.
3. The Settings dialog shows no model fields. Optional direct check: a run created with `"configurable": {"main_agent_model": "anthropic:claude-opus-5-5"}` still answers with Gemini Helium (check the `model` column of the ledger, step 5).
4. `https://api.next-role.dev/docs` and `/metrics` return `404`; `/ok` returns `200`.
5. Quota: the composer footer shows "10 runs left today". Temporarily set `QUOTA_RUNS_PER_DAY=2` and run `docker compose -f deploy/vultr/docker-compose.yml up -d backend`, send messages until the composer locks with the reset time, then restore the value. To inspect the ledger: `docker compose -f deploy/vultr/docker-compose.yml exec postgres psql -U next-role -c "select owner, kind, model, cost_usd, created_at from usage_ledger order by id desc limit 20"`.
6. Sign in with a second test user and confirm it sees none of the first user's threads or files.

## Part 4 — Operating it

### Deploying an update

Same steps for frontend and backend. Run them **on the server** (`ssh next-role-prod`), after the PR is merged.

**1. Preview**

```bash
cd /opt/next-role && git fetch && git log --oneline -1    # note this commit for rollback
git diff --stat HEAD origin/main -- backend/storage/migrations backend/init.sql deploy/vultr frontend/package.json
docker compose -f deploy/vultr/docker-compose.yml exec postgres psql -U next-role -c "select run_id, created_at from run where status = 'running'"
```

Wait until no run is `running`; a restart interrupts it and it may be re-run. Then check the diff:

| Changed | Do this |
| --- | --- |
| `backend/storage/migrations/` | Take a Vultr snapshot **before step 2** |
| `.env.example` | Add new settings to `deploy/vultr/.env` before step 2 |
| `better-auth` in `package.json`, or the `auth@` pin (keep the two in sync) | After step 2: `docker compose -f deploy/vultr/docker-compose.yml run --rm --build auth-migrate` |
| `Caddyfile` | After step 2: `docker compose -f deploy/vultr/docker-compose.yml up -d --force-recreate caddy` |
| `backend/init.sql` | Take a snapshot and apply the change by hand; it only runs on an empty database |

**2. Deploy** (the build runs only if the pull succeeds and matches `origin/main`)

```bash
git pull --ff-only && [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] && git log --oneline -1 \
  && docker compose -f deploy/vultr/docker-compose.yml up -d --build
```

Don't run `down` first (longer outage, clears Redis). **Never run `down -v`: it deletes the database.**

**3. Verify**

```bash
git log --oneline -1                          # the PR you deployed
docker compose -f deploy/vultr/docker-compose.yml ps    # all healthy (Caddy shows only "Up")
curl -fsS https://api.next-role.dev/ok        # "ok":true
# Migrations only: the highest version matches the newest file, dirty = f
ls backend/storage/migrations
docker compose -f deploy/vultr/docker-compose.yml exec postgres psql -U next-role -c "select * from schema_migrations order by version"
```

Then open an existing thread in the app and send a message.

**Rollback** (only if the update had no migration): `git switch --detach <previous-commit>`, then `docker compose -f deploy/vultr/docker-compose.yml up -d --build`. Once fixed, run `git switch main` and start again. If it had a migration, ship a fix instead; restoring the snapshot loses everything written to the server since.

### Day-to-day

- **Changing `.env`:** run the matching command from `/opt/next-role`. Don't use `restart`; it keeps the old values.

  ```bash
  # Backend, most settings: API keys, QUOTA_*, OBJECT_STORE_*, LANGCHAIN_*, WEB_SEARCH_PROVIDER, SANDBOX_PROVIDER
  docker compose -f deploy/vultr/docker-compose.yml up -d backend

  # Frontend: BETTER_AUTH_SECRET, GOOGLE_AUTH_CLIENT_ID, GOOGLE_AUTH_CLIENT_SECRET
  docker compose -f deploy/vultr/docker-compose.yml up -d frontend

  # Built into the frontend: AUTH_*_ENABLED, MODEL_OVERRIDE_ENABLED, APP_DOMAIN, API_DOMAIN
  docker compose -f deploy/vultr/docker-compose.yml up -d --build
  ```

  Don't change `POSTGRES_*` this way: the existing database keeps its old values, so the apps can't connect.
- **One-time: Better Auth 1.7.2 → 1.7.3+.** A stack first started on 1.7.2 has a `NOT NULL` `account.issuer` column that 1.7.3+ never writes, so every sign-up fails until it is relaxed. Run the cleanup before the rebuild. `git pull` alone doesn't touch the running containers, and the script is safe while 1.7.2 still serves:

  ```bash
  cd /opt/next-role && git pull
  docker compose -f deploy/vultr/docker-compose.yml exec -T postgres pg_dump -U next-role \
    -t '"user"' -t account -t session -t verification -t jwks > ~/auth-tables-$(date +%F).sql
  docker compose -f deploy/vultr/docker-compose.yml exec -T postgres psql -U next-role -v ON_ERROR_STOP=1 -f - \
    < frontend/scripts/better-auth-1.7.3-relax-account-issuer.sql
  docker compose -f deploy/vultr/docker-compose.yml up -d --build
  docker compose -f deploy/vultr/docker-compose.yml run --rm --build auth-migrate
  ```

  Then sign up a new test user and sign in with an existing one.
- **Logs:** `docker compose -f deploy/vultr/docker-compose.yml logs -f backend` (or `frontend`, `core-server`).
- **Spend:** check the AI Studio Spend page daily for the first week and compare with the ledger (`select sum(cost_usd) from usage_ledger where created_at > now() - interval '1 day'`); adjust `QUOTA_*` from real numbers. Apply quota changes with `docker compose -f deploy/vultr/docker-compose.yml up -d backend`.
- **Backups:** Vultr Auto Backups cover the disk (Postgres included). Before risky upgrades take a manual snapshot (instance → **Snapshots → Take Snapshot**). R2 objects are not in the Vultr backup; they are durable on their own, but deletions are permanent.
- **Uptime:** a free external monitor (for example UptimeRobot or Better Stack) on `https://api.next-role.dev/ok` and `https://app.next-role.dev/`.
- **Adding beta users:** Google Auth Platform → **Audience → Test users → Add users**. Nothing to change on the server. To let anyone sign up instead, publish the app (Part 3, step 4, "Open sign-up").
- **Rotating a secret:** update `.env`, then run the matching command under "Changing `.env`" (not for `POSTGRES_PASSWORD`). Rotating `BETTER_AUTH_SECRET` signs everyone out.

## Part 5 — Other points worth deciding before launch

- **Personal data.** Users upload CVs: names, contacts, work history. They reach your Postgres and R2, Google (Gemini API), LlamaCloud (parsing), the web-research provider (queries only), and LangSmith if tracing is on. The privacy notice covering this (what is stored, which processors see it, how to get it deleted) is `deploy/landing/privacy.html`, served at `https://next-role.dev/privacy`; Google requires it to publish the app beyond Testing. Keep it in sync when you add a processor (for example turning on LangSmith tracing) or change what is stored.
- **Account deletion.** There is no self-serve delete. The privacy policy promises deletion within 30 days of an email to `hello@next-role.dev`; handle requests by hand: delete the user's threads, the `users/<id>/` prefix in R2, the store rows, and the Better Auth `user` row.
- **Budget run-out behaviour.** When the prepaid balance is empty or the spend cap is reached, every run fails with a Gemini API error. The global quota should stop runs first, but check what the UI shows in that case.
- **Cost lever if the budget drains too fast.** Lower the reasoning effort for subagents before changing the model; caching is already high, and effort is the next biggest factor, because thinking is billed as output.
- **Single box, single point of failure.** Acceptable for a beta. The upgrade path is managed Postgres plus a second app VPS, not Kubernetes.
- **Analytics later.** When the analytics stack comes back, run it on a separate box that reads Postgres through the `analytics_ro` role, so it cannot starve the app of RAM.
