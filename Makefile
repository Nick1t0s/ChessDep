up:        ; docker compose up -d --build
down:      ; docker compose down
logs:      ; docker compose logs -f --tail=100
test:      ; docker compose --profile test run --rm --build api-test; rc=$$?; docker compose --profile test rm -sfv postgres-test redis-test; exit $$rc
make-admin:; docker compose exec api python -m app.cli make-admin $(LOGIN)
.PHONY: up down logs test make-admin
