# AGENTS.md: Qasida App

Briefing for an AI assistant opening this repo (written 2026-12-17). If code and this file disagree, the code wins; fix this file in the same change.

## Start here
- **What it is:** a searchable library of qasidas, naats and devotional poetry: crawls public sources politely, cleans and de-duplicates texts, pairs originals with transliterations and translations, serves full-text search, poets, collections, favourites and an admin for curation (README has the details).
- **Stack / layout:** Django 6.1, PostgreSQL 15, Redis, Celery (worker + beat), gunicorn behind nginx, WhiteNoise. App code in `core/` (crawler sources in `core/sources.py`), project settings in `qasida_app/`, `templates/`, `nginx/`, `entrypoint.sh`. `.env.prod.example` lists every production setting (placeholders only).
- This repo is one of the owner's homelab projects (GitHub `Nissaar/<name>`). The whole homelab is documented in the private repo `Nissaar/self-hosted` (`AGENTS.md` root map, `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`); you do not need it to work here.
- **Checks before a PR (CI runs the same):** `python manage.py makemigrations --check --dry-run` and `python manage.py test core --noinput` (workflow `Tests`; locally `docker compose up --build`, see README).
- Gemini is used only when an editor asks for it (OCR / text extraction); never add model calls to background jobs. Crawlers must keep honouring robots.txt and rate limits.

## Deploy path (production service)
- Push to `main` runs `Build image` (GitHub Actions) which publishes `ghcr.io/nissaar/qasida_app` to ghcr.io. The owner's server pulls that image through its own tooling; since 16 Dec 2026 a new image is deployed by itself (database dump first, 60-second checks, automatic rollback, one message to the owner). So a green merge to `main` reaches production within minutes: do not merge anything you would not want live.
- **A rollback puts the previous image back but does NOT undo database migrations.** Keep every migration backward compatible with the previous release (add columns/tables first, drop or rename in a later release), or an automatic rollback leaves a broken database.
- Optional error reporting through `SENTRY_DSN` (the DSN lives only in the server's env file).

## Rules (always)
- **No private details in this public repo or its PRs**: no server IPs or hostnames, SSH details, env-file paths, tokens, DSNs, recovery codes, tailnet names. Use placeholders. Real values live outside git.
- Stage files by name (`git status --short` first, never `git add -A`); no signature or attribution lines in commits, PRs or release notes; keep commit titles plain.
- Everything must stay free: no new paid service, no new hosted dependency without the owner's say.
- Floating image tags are the owner's decision (no pinning).
- Docs change in the same PR as the code: this file and `README.md` must stay true.
- `Mirror to GitLab` may show red: GitLab refuses the force-push to its protected branch. It says nothing about your change; do not "fix" it in code.
