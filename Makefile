.PHONY: dev test deb clean

dev:
	uv venv -p /usr/bin/python3.12 .venv && uv pip install -p .venv/bin/python -e '.[dev]'

test:
	.venv/bin/python -m pytest -q

deb:
	./packaging/build-deb.sh

clean:
	rm -rf build dist .pytest_cache
