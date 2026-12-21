FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml /tmp/pyproject.toml
COPY docs/requirements.txt /tmp/docs-requirements.txt

RUN python -c "import tomllib; f = open('/tmp/pyproject.toml', 'rb'); data = tomllib.load(f); f.close(); deps = [*data['build-system']['requires'], *data['project']['optional-dependencies']['test'], *data['project']['optional-dependencies']['docs']]; print('\n'.join(deps))" > /tmp/check-requirements.txt \
    && python -m pip install --no-cache-dir -r /tmp/docs-requirements.txt -r /tmp/check-requirements.txt \
    && rm -f /tmp/pyproject.toml /tmp/docs-requirements.txt /tmp/check-requirements.txt

WORKDIR /workspace
