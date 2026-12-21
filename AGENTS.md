# AGENTS.md

Django Oscar Bluelight extends Django Oscar's offers and vouchers system with compound conditions/benefits, offer groups, and parent/child vouchers. It has a Python/Django backend (`server/oscarbluelight/`) and a TypeScript/React dashboard frontend (`client/src/`).

## Development Commands

Run backend Python commands inside Docker via `docker compose` (tests and migrations require PostgreSQL and Redis; `test` service `WORKDIR` is `/oscarbluelight/server` with `.venv/bin` on `PATH`):

```bash
# Tests
docker compose run --rm test python manage.py test oscarbluelight
docker compose run --rm test python manage.py test oscarbluelight.tests.offer.test_benefit_compound
docker compose run --rm test bash -c "coverage run manage.py test oscarbluelight -v 2 --buffer --noinput && coverage report"

# Full tox matrix (see server/tox.ini for environments)
docker compose run --rm test tox

# Type checking & linting (mypy/ruff config in server/pyproject.toml)
docker compose run --rm test mypy oscarbluelight sandbox
docker compose run --rm test ruff check oscarbluelight

# Migrations
docker compose run --rm test python manage.py makemigrations
docker compose run --rm test python manage.py migrate

# Sandbox dev server (http://localhost:8000)
docker compose up test
```

Frontend (`client/`; Node version pinned in `mise.toml`):

```bash
cd client && npm install
cd client && npm run lint

# Build production assets into server/oscarbluelight/static/
make statics
# or: docker compose run --rm -e NODE_ENV=production node webpack

# Watch mode
docker compose up node

# Update Spanish .po/.mo translations (client + server)
make translations
```

## Architecture

### Layout

- `server/oscarbluelight/` — main Django package:
  - `offer/`: `conditions.py` (`CompoundCondition`, nestable AND/OR), `benefits.py` (`CompoundBenefit`), `groups.py` (`OfferGroup` precedence/evaluation grouping), `results.py`, `signals.py`.
  - `voucher/`: `models.py` (parent/child bulk voucher generation; parent edits cascade to children and parents cannot be applied directly), `rules.py` (validation, including `django.contrib.auth.models.Group` restrictions).
  - `dashboard/`: `offers/`, `vouchers/`, `ranges/` dashboard apps with DRF APIs.
  - `caching.py`: offer application caching.
  - `mixins.py`: `BluelightBasketLineMixin`.
- `server/sandbox/` — reference Django Oscar site (`basket/`, `partner/`, `settings.py`).
- `client/src/` — React dashboard UI (`offergroups.tsx`), built by Webpack into `server/oscarbluelight/static/`. Rebuild statics after frontend changes.

### Integration & Runtime Invariants

- **Basket line mixin**: consumer projects must fork Oscar's `basket` app and mix `BluelightBasketLineMixin` into `Line` (see `server/sandbox/basket/models.py`).
- **App ordering & defaults**: consumer `settings.py` imports `oscarbluelight.defaults`, places `"oscarbluelight"` and `"thelabdb.pgviews"` before `"oscar"`, and swaps Oscar's `offer`, `voucher`, `dashboard.offers`, and `dashboard.vouchers` apps for `oscarbluelight.*` (see `server/sandbox/settings.py`).
- **PostgreSQL views**: `RangeProductSet` relies on `thelabdb.pgviews` materialized views for range product lookups; migrations include triggers and view definitions.
- **Background tasks**: uses `django-tasks` for async operations (such as bulk parent voucher cascades).
