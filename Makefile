.PHONY: infra-up infra-down sync sync-embed probe migrate load-data seed-users dev dev-lite feishu-test feishu-bot lint typecheck test

infra-up:
	docker compose -f docker/compose.infra.yml up -d

infra-down:
	docker compose -f docker/compose.infra.yml down

sync:
	uv --project backend sync

sync-embed:
	uv --project embedding_svc sync

probe:
	uv --project backend run python scripts/probe_env.py

migrate:
	cd backend && uv run alembic upgrade head

load-data:
	uv --project backend run python scripts/load_olist.py

seed-users:
	uv --project backend run python scripts/seed_users.py

dev:
	uv --project backend run honcho -f Procfile.dev start

dev-lite:
	uv --project backend run honcho -f Procfile.lite start

feishu-test:
	uv --project backend run python scripts/test_feishu_bot.py --check

feishu-bot:
	uv --project backend run python -m app.workers.feishu_bot

lint:
	uv --project backend run ruff check --config backend/pyproject.toml backend/app scripts tests

typecheck:
	cd backend && uv run mypy app

test:
	cd backend && uv run pytest -c pyproject.toml ../tests/unit ../tests/integration/test_auth_rls.py
