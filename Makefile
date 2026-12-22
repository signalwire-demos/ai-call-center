# SignalWire AI Call Center Makefile
#
# Thin wrappers over `docker compose`. Everything here assumes the stack in
# docker-compose.yml; see README.md for the one-time SignalWire setup.
.PHONY: help setup up down restart rebuild logs logs-backend logs-agents logs-frontend ps \
        test test-backend test-agents test-frontend db-upgrade db-reset \
        shell-backend shell-agents shell-db shell-redis health

help:
	@echo "SignalWire AI Call Center"
	@echo "========================="
	@echo ""
	@echo "Quick start:"
	@echo "  make setup          - Create .env from .env.example (then edit it)"
	@echo "  make up             - Build and start every service"
	@echo "  make health         - Curl the backend and AI-agent health endpoints"
	@echo ""
	@echo "Run:"
	@echo "  make down           - Stop the stack (data volumes are kept)"
	@echo "  make restart        - Restart every container"
	@echo "  make rebuild        - Rebuild images and restart (after dependency changes)"
	@echo "  make ps             - Show container status"
	@echo "  make logs           - Follow all logs (logs-backend / logs-agents / logs-frontend)"
	@echo ""
	@echo "Test:"
	@echo "  make test           - Backend + AI-agent unit tests, inside the containers"
	@echo "  make test-frontend  - Frontend lint, typecheck, unit tests and build (needs Node on the host)"
	@echo ""
	@echo "Database:"
	@echo "  make db-upgrade     - Apply Alembic migrations (the backend does this at boot too)"
	@echo "  make db-reset       - DESTROY all data and start fresh"
	@echo ""
	@echo "Shells:"
	@echo "  make shell-backend / shell-agents / shell-db / shell-redis"
	@echo ""

setup:
	@if [ ! -f .env ]; then \
		cp .env.example .env; \
		echo "Created .env from .env.example - edit it before 'make up' (see README.md, Quick Start)"; \
	else \
		echo ".env already exists - leaving it alone"; \
	fi

up:
	docker compose up -d --build
	@echo ""
	@docker compose ps
	@echo ""
	@echo "Open the app:     http://localhost        (nginx: dashboard + API + AI agents)"
	@echo "Frontend direct:  http://localhost:3100"
	@echo "Backend API:      http://localhost:5000"
	@echo "AI agents:        http://localhost:8080"
	@echo ""
	@echo "'make logs' to follow output; 'make health' once the containers report healthy."

down:
	docker compose down

restart:
	docker compose restart

rebuild:
	docker compose up -d --build --force-recreate

ps:
	docker compose ps

logs:
	docker compose logs -f

logs-backend:
	docker compose logs -f backend

logs-agents:
	docker compose logs -f ai-agents

logs-frontend:
	docker compose logs -f frontend

health:
	@echo "backend:   $$(curl -s -o /dev/null -w '%{http_code}' http://localhost:5000/health)"
	@echo "ai-agents: $$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/health)"

# Unit tests run inside the containers so they see the same interpreter and
# dependencies the services do. The stack must be up.
test: test-backend test-agents

test-backend:
	docker compose exec backend pytest

test-agents:
	docker compose exec ai-agents pytest

test-frontend:
	cd frontend && npm ci && npm run lint && npm run typecheck && npm test && npm run build

db-upgrade:
	docker compose exec backend flask db upgrade

db-reset:
	@echo "WARNING: this deletes the database, Redis state and the DemoShop data."
	@printf "Type y to confirm: "; IFS= read -r REPLY || REPLY=; \
	if [ "$$REPLY" = y ] || [ "$$REPLY" = Y ]; then \
		docker compose down -v; \
		docker compose up -d; \
		echo "Stack recreated on empty volumes; the backend applies migrations at boot."; \
	else \
		echo "Nothing was deleted."; \
	fi

shell-backend:
	docker compose exec backend /bin/bash

shell-agents:
	docker compose exec ai-agents /bin/bash

shell-db:
	docker compose exec postgres psql -U $${POSTGRES_USER:-ccuser} -d $${POSTGRES_DB:-callcenter}

shell-redis:
	docker compose exec redis redis-cli
