# Run production on Oracle Cloud

How to deploy updates to and operate the live app (`app.next-role.dev`, `api.next-role.dev`). It runs on one Oracle Cloud ARM VM in Singapore, behind Cloudflare, with files in Cloudflare R2.

The stack itself (Compose file, Caddyfile, `.env.example`) lives in [`deploy/vultr/`](../vultr/README.md); nothing in it is specific to Vultr. That runbook also covers first-time setup: R2, Google sign-in, API keys, and quotas.

## Connect

```bash
ssh ubuntu@next-role-oracle
```

`next-role-oracle` is an alias in the laptop's `~/.ssh/config`; `root` login is refused. Every server command below assumes this has been run first:

```bash
sudo -i
cd /opt/next-role
export COMPOSE_FILE=deploy/vultr/docker-compose.yml
```

## Deploy a new commit

Pushing to GitHub does **not** deploy anything. Once the commit is on `main` and CI is green, update the server by hand.

### 1. Check what is coming

```bash
git fetch && git log --oneline HEAD..origin/main    # the commits you are about to deploy
git log --oneline -1                                # note this one, for rollback
git diff --stat HEAD origin/main -- backend/storage/migrations backend/init.sql deploy/vultr frontend/package.json
docker compose exec postgres psql -U next-role -c "select run_id, created_at from run where status in ('running', 'pending')"
```

Wait until no run is listed, because a restart interrupts it. If the diff is empty, go to step 2. Otherwise:

| Changed | Extra step |
| --- | --- |
| `backend/storage/migrations/` | **Before** deploying, take a manual [backup](#backups). Migrations run on their own when `core-server` starts |
| `deploy/vultr/.env.example` | **Before** deploying, add the new settings to `deploy/vultr/.env` |
| `better-auth` in `frontend/package.json` | **After** deploying: `docker compose run --rm --build auth-migrate` |
| `deploy/vultr/Caddyfile` | **After** deploying: `docker compose up -d --force-recreate caddy` |
| `backend/init.sql` | Take a backup and apply the change by hand; the file only runs on an empty database |

### 2. Deploy

```bash
git pull --ff-only && docker compose up -d --build --wait
```

A full build takes about 4 minutes, and the old version keeps serving meanwhile. Expect a short interruption at the end, while the containers restart. Don't run `docker compose down` first, and **never run `down -v`: it deletes the database.**

### 3. Verify

```bash
docker compose ps                         # all healthy (Caddy shows only "Up")
curl -fsS https://api.next-role.dev/ok    # "ok":true
docker compose logs --since 5m backend
```

Then open an existing thread in the app and send a message.

### Shortcut

When step 1 shows nothing special, this does step 2 from the laptop:

```bash
ssh ubuntu@next-role-oracle 'sudo sh -c "cd /opt/next-role && git pull --ff-only && docker compose -f deploy/vultr/docker-compose.yml up -d --build --wait"'
```

### Roll back

Only if the update had **no** migration:

```bash
git switch --detach <previous-commit> && docker compose up -d --build --wait
```

Once a fix is on `main`, run `git switch main` and deploy as usual. If the update did have a migration, ship a fix instead; restoring a backup loses everything users did since.

## Day to day

- **Change a setting:** edit `deploy/vultr/.env`, then run the matching command. `docker compose restart` keeps the old values.

  | Setting | Command |
  | --- | --- |
  | API keys, `QUOTA_*`, `OBJECT_STORE_*`, `LANGCHAIN_*`, `WEB_SEARCH_PROVIDER` | `docker compose up -d backend` |
  | `BETTER_AUTH_SECRET` (signs everyone out), `GOOGLE_AUTH_*` | `docker compose up -d frontend` |
  | `AUTH_*_ENABLED`, `MODEL_OVERRIDE_ENABLED`, `APP_DOMAIN`, `API_DOMAIN` | `docker compose up -d --build` |
  | `POSTGRES_*` | Don't; the existing database keeps its old values |

- **Logs:** `docker compose logs -f backend` (or `frontend`, `core-server`, `caddy`).
- **LLM spend, last 24 hours:** `docker compose exec postgres psql -U next-role -c "select sum(cost_usd) from usage_ledger where created_at > now() - interval '1 day'"`
- **Disk:** check with `df -h /`. Old build layers pile up, so run `docker builder prune -f --max-used-space 8GB` now and then.
- **Ubuntu updates:** security updates install on their own. If `/var/run/reboot-required` exists, run `reboot` at a quiet time; the app starts again by itself.

## Backups

The backup policy `next-role-daily` copies the VM's whole disk, database included, every day at 03:00 Singapore time and keeps each copy for 30 hours. So there is always one, and anything noticed more than about a day later can't be undone.

- **Manual backup:** Oracle console → Compute → Instances → `next-role-prod` → **Storage** → the boot volume → create a **full** backup. Delete it when you no longer need it: Always Free covers 5 in total.
- **Restore** (not rehearsed yet): Storage → **Boot Volume Backups** → create a boot volume from the backup, then create an instance from that volume with the same shape, network, and `next-role-web` security group. If its public IP differs, update the Cloudflare `A` records and the SSH alias.

Files in R2 are not part of these backups.

## How it is set up

| Where | Setting |
| --- | --- |
| VM | `next-role-prod`: `VM.Standard.A1.Flex` (ARM), 2 OCPU / 12 GB, 47 GB disk, Ubuntu 26.04, 4 GB swap |
| Oracle firewall, port 443 | Network security group `next-role-web`: Cloudflare's [IPv4 ranges](https://www.cloudflare.com/ips-v4) only. Update it if that list changes |
| Oracle firewall, port 22 | Default security list: one home IP only |
| VM firewall | Oracle's default iptables. Don't install `ufw` or run `netfilter-persistent save`; either can break Docker's published port |
| Cloudflare DNS | Proxied `A` records for `app` and `api`. No `AAAA` records, because the VM has no IPv6 |
| Cloudflare SSL | **Full (strict)**, using the Origin certificate in `deploy/vultr/certs/` |
| Oracle budget | `any-charge`: emails the account owner on any charge. Check the A1 free tier in the rate card (Billing → **Subscriptions**) before adding or resizing VMs |

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| SSH times out | Your home IP changed. Update the port 22 rule: Networking → the VCN → **Default Security List** |
| Cloudflare error 521 or 522 | The VM or Caddy is down, or `next-role-web` is detached. Check `docker compose ps` |
| Cloudflare error 526 | The Origin certificate was rejected. Check `deploy/vultr/certs/` |
| Build fails with "no space left" | Run `docker builder prune -af`, then deploy again |
| Every run fails | An API key or its credit ran out. Check `docker compose logs --since 10m backend` |
