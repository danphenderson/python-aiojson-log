# Contributing

## Local Setup

Create a virtual environment and install the package with test dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[test]'
python -m pip install build setuptools wheel
```

## Run The Test Suite

```bash
pytest
```

## Build The Package

```bash
python -m build --no-isolation
```

## Run The Examples

```bash
python examples/basic_service.py
python examples/exception_context.py
python examples/multiprocess_append.py
```

The Sentry example needs one extra dependency:

```bash
python -m pip install sentry-sdk
python examples/sentry_integration.py
```

## Release

Publishing a GitHub release uploads the package to PyPI through `.github/workflows/pypi_upload.yml`.

1. Set the version in `pyproject.toml` and the release date in `CHANGELOG.md`, then merge to `main`.
2. Publish a GitHub release from `main` with the tag `v<version>`, for example `v0.2.0`. The upload stops if the tag and version differ.

The workflow uses PyPI [trusted publishing](https://docs.pypi.org/trusted-publishers/). The publisher on PyPI must match this repository, the workflow file name `pypi_upload.yml` and the environment `pypi`.

## Expectations

- keep the package focused on append-only JSONL logging
- preserve the local-filesystem concurrency guarantees
- avoid adding built-in rotation without revisiting the concurrency model
- update docs and examples when the public API changes
