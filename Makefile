CONFIG ?= baseline
CONCURRENCY ?= 4
D = CONFIG=$(CONFIG) docker compose
P = $(D) exec -T app python
.PHONY: up health seed test eval load down clean switch demo rebuild gate summary
.env:
	python3 init.py
up: .env
	mkdir -p runs
	$(D) up -d --build --wait
gate: test summary
summary:
	python3 summary.py
health seed rebuild:
	$(P) common.py $@
test:
	$(P) -m pytest -q
switch:
	$(D) up -d --no-deps --force-recreate app
eval load demo:
	$(P) runner.py $@ $(CONFIG) $(CONCURRENCY)
down:
	$(D) --profile local --profile windows down
clean:
	$(D) --profile local --profile windows down -v
