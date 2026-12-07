# Deployment

## What exists

| Piece | File | State |
|---|---|---|
| Image | `deploy/Dockerfile` | multi-stage, non-root (uid 10001), healthcheck on `/healthz` |
| Build context filter | `.dockerignore` | keeps `.env`, `.git`, caches, data and tests out of the build |
| Compose | `deploy/compose.yaml` | API behind Caddy; read-only root filesystem, all capabilities dropped, `no-new-privileges`, named volumes for the audit log and caches |
| Settings | `.env.example` | copy to `.env` on the host; never commit `.env` |
| Smoke test | `scripts/smoke_test.sh` | runs in CI on every PR against the freshly built image |
| Deploy and rollback | `deploy/deploy.sh` | logic tested against a stub `docker` (`tests/unit/test_deploy_script.py`); **never run on a real host** |
| Alerts | `deploy/monitoring/alertmanager*.yml` | Alertmanager in the `monitoring` profile; the default delivers nothing, the webhook variant needs a secret file (docs/observability.md) |
| Publisher | compose profile `publisher` | the scheduled advice publisher in its own container (docs/home-assistant.md); dry run until its config says `publish = true` |

`/metrics` is blocked at the Caddy proxy (404 from outside) and meant to be scraped from
inside the network, for example by the optional Prometheus container (`--profile monitoring`, see docs/observability.md)
that targets `api:8000`.

## What the smoke test proves

It starts the image the way production runs it (`--read-only`, `--cap-drop ALL`,
`no-new-privileges`) on a small generated price file, then checks: `/healthz` answers,
`/readyz` is ready, the process is not root, a request without a key or with a wrong key
is a 401, an empty request is a 422, a plan request returns 200 with `X-Request-ID`,
and repeating it with the same `Idempotency-Key` is a byte-identical replay. It uses no
internet and no real prices, so it cannot fail because SMARD is down. It does **not**
test live SMARD fetching, the language-model backend, load, or TLS.

## Run it on a host

```bash
cp .env.example .env        # then set WATTMAGENT_API_KEYS to long random keys
cd deploy
TAG=latest docker compose up -d
curl -fsS http://localhost/healthz
```

Create keys with, for example, `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
Rotate a key by adding the new one next to the old (comma-separated), restarting, moving
clients over, then removing the old one.

## Release, roll forward, roll back

1. Tag `v0.2.0` on `main`: the Release workflow builds and pushes
   `ghcr.io/<owner>/<repo>:0.2.0` (and a `sha-...` tag).
2. On the host: `TAG=0.2.0 ./deploy.sh`. It pulls, starts the new tag, waits for
   `/healthz`, records the tag as good, and if the health check fails restarts the
   previous good tag. Only liveness decides the rollback: `/readyz` can fail because the
   price feed is down, and an older image would not fix that.
3. Manual rollback: `TAG=<previous> docker compose up -d api`.

## What `deploy.sh` does (and what its tests prove)

Before touching anything it checks the tag (letters, digits `. _ -` only), that `../.env` exists and
that `docker compose config` is valid; any failure stops with nothing changed. Then it pulls,
starts the new tag and waits for `/healthz` (30 tries, 2 s apart; `HEALTH_TRIES` and `HEALTH_SLEEP`
override). If healthy it records the tag in `.last_good_tag`. If not, it restarts the recorded
previous tag, checks that one is healthy too and says so, and exits non-zero either way; with no
previous tag it says there is nothing to roll back to. The tests run the real script against a stub
`docker` that records calls and fails where told. They prove the script's decisions, not Docker.

## Pinning the build inputs

The image installs from `requirements.lock` (exact versions, every hash checked) when that file is
in the repository, and from the newest allowed versions otherwise. Run the **Refresh pins**
workflow (Actions tab, Run workflow), download the `pins` artifact, then:

1. commit `requirements.lock` to the repository root;
2. put the line from `base-image-digest.txt` into the Dockerfile as the default of `ARG BASE_IMAGE=`
   (`python@sha256:...`), or pass `--build-arg BASE_IMAGE=...` in the release workflow.

The lock is made for Linux and Python 3.12, which is what the image is. The build backend
(hatchling) is still fetched unpinned while building the project. Refresh both pins on a schedule
you can keep, and rebuild when the base image gets security fixes.

## Security fixes in the image

The last stage runs `apt-get upgrade` so Debian fixes published after the base image was built are
included, and the CI image scan fails on any fixed HIGH or CRITICAL finding. A build cache can hide
newer fixes: on 2026-12-07 the scan failed on six OpenSSL findings although a fixed package existed,
most likely because CI reused an old cached upgrade layer. The Dockerfile now takes `APT_REFRESH`
(a value that only changes the cache key); CI and the release workflow pass the run id, so every run
upgrades afresh. For a local build use `--build-arg APT_REFRESH=$(date +%s)`. If a scan still fails
with "fixed" findings after this, the Debian mirror has not published the fix yet: rerun later
rather than ignoring the finding. This change was **not built here** (no Docker daemon in my
sandbox); CI is the first real build of it.

## Known gaps (also in docs/production-checklist.md)

- The lockfile and digest are supported but not committed yet (see above).
- `deploy.sh` has been tested only against a stub; the Alertmanager webhook has reached no real receiver.
- With `WATTMAGENT_STATE_FILE` set (the example `.env` does) the rate limit, idempotency keys
  and plans live in a SQLite file on the data volume: several workers in **one** container or on
  one host share it, and a restart keeps it. Several hosts or replicas still need a shared
  database or Redis; without the setting, state is in memory and one process only.
- No TLS configuration beyond Caddy's defaults for a real domain (`SITE_ADDRESS`).
