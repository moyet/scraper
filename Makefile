.PHONY: venv run db-up db-down init add list docker-build docker-up

venv:
	python -m venv .venv
	. .venv/bin/activate && python -m pip install -U pip && python -m pip install -r requirements.txt

run:
	python -m app list

db-up:
	docker compose up -d db redis

db-down:
	docker compose down

init:
	python -m app init

add:
	@echo "Brug: make add TEXT='...'"
	@test -n "$(TEXT)"
	python -m app add "$(TEXT)"

list:
	python -m app list

docker-build:
	docker build -t python_project:latest .

docker-up:
	docker compose up --build
