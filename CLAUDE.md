# Pheral backend

Django + DRF + Channels, deployed on Render. Mobile API under `/api/v1/` (modules: `api.py`, `api_more.py`, `pin.py`, `features.py`). Render only runs `migrate`, so every model change needs a committed migration (`python manage.py makemigrations pheral`).

## Rules
- Never commit secrets. Keep this repo private. Flutterwave keys, webhook hash, Django SECRET_KEY, Cloudinary, Termii and DB credentials live in Render env vars only.
- Money is server-enforced (Pocket levels, limits, PIN via `@requires_pin`, `@idempotent`). Every user has exactly one wallet in their home currency; cross-currency only through Send abroad.
- Regulation wording: "Pheral is a messaging app, not a bank. Payments in Pocket are processed by Flutterwave."
- `features.py` holds reactions, Star, delete account, online/last seen, privacy switch and link previews. `presence_core.py` keeps online state in the cache. `star_core.py` handles Star and disappearing-message purge.
- Link previews fetch outside URLs: keep the public-host check (`_host_is_public`) and redirect re-checks.
- Public pages: `/privacy/`, `/terms/`, `/delete-account/`, `/join/<code>/`, `/u/<username>/` (QR landing). Legal text is a draft until the lawyer approves it.
- The repo root has stray junk files (e.g. `(i`, `=code,`, `this.copied`); safe to delete.
