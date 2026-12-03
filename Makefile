OP  := x-operator-key: operator-dev-key
AG  := x-api-key: agent-dev-key
PY  := ./venv/bin/python

.PHONY: help venv up down reset restart build ps logs incident clear stop-incident scenarios faults approvals approve reject traffic dashboards check-dashboards test-faults drill openapi

help:
	@echo "make up                   start everything (docker compose up -d --build)"
	@echo "make down                 stop containers, keep data volumes"
	@echo "make reset                stop and delete all volumes, then start fresh"
	@echo "make incident NAME=x      start a predefined scenario (see make scenarios)"
	@echo "make clear                stop any scenario, remove all faults, restore deployments and tickets"
	@echo "make scenarios            list scenarios"
	@echo "make faults               list active faults (operator view)"
	@echo "make approvals            list actions awaiting human approval"
	@echo "make approve ID=act_x     approve a pending action"
	@echo "make reject ID=act_x      reject a pending action"
	@echo "make traffic M=3          scale traffic (multiplier), M=0.5 to halve"
	@echo "make logs S=payment-service   tail logs of a service"
	@echo "make drill                run the end-to-end drill over all scenarios"

venv:
	python3.14 -m venv venv && ./venv/bin/pip install -q -r requirements.txt

up:
	docker compose up -d --build
	@echo "Grafana http://localhost:3000  Prometheus http://localhost:9090  Loki http://localhost:3100"
	@echo "ops-api http://localhost:8000/docs  sim-admin http://localhost:8100/docs  entry http://localhost:8001/docs"

down:
	docker compose down

reset:
	docker compose down -v
	docker compose up -d --build

restart:
	docker compose restart

build:
	docker compose build

ps:
	docker compose ps

logs:
	docker compose logs -f --tail=50 $(S)

incident:
	@test -n "$(NAME)" || (echo "usage: make incident NAME=bad-deploy-payment" && exit 1)
	curl -sf -X POST -H "$(OP)" localhost:8100/scenarios/$(NAME)/start && echo

clear:
	curl -sf -X POST -H "$(OP)" localhost:8100/reset && echo
	curl -sf -X POST -H "$(OP)" localhost:8000/operator/reset && echo

stop-incident: clear

scenarios:
	curl -sf -H "$(OP)" localhost:8100/scenarios | $(PY) -m json.tool

faults:
	curl -sf -H "$(OP)" localhost:8100/faults | $(PY) -m json.tool

approvals:
	curl -sf -H "$(OP)" localhost:8000/operator/approvals | $(PY) -m json.tool

approve:
	@test -n "$(ID)" || (echo "usage: make approve ID=act_xxxx" && exit 1)
	curl -sf -X POST -H "$(OP)" localhost:8000/operator/approvals/$(ID)/approve | $(PY) -m json.tool

reject:
	@test -n "$(ID)" || (echo "usage: make reject ID=act_xxxx" && exit 1)
	curl -sf -X POST -H "$(OP)" localhost:8000/operator/approvals/$(ID)/reject | $(PY) -m json.tool

traffic:
	docker compose exec -T traffic-generator python -c "import urllib.request;print(urllib.request.urlopen(urllib.request.Request('http://localhost:8080/control?multiplier=$(or $(M),1)',method='POST')).read().decode())"

dashboards:
	$(PY) scripts/gen_dashboards.py

check-dashboards:
	$(PY) scripts/check_dashboards.py

test-faults:
	$(PY) scripts/test_faults.py

drill:
	$(PY) -u scripts/drill.py

openapi:
	$(PY) scripts/export_openapi.py
