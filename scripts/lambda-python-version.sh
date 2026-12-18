# Sourced by the layer builds and the bytecode scripts: the Python every
# first-party Lambda function and layer runs, read from the repo's
# `.python-version` (which uv, pyenv and actions/setup-python read too).
# lib/constructs/python-bytecode.ts declares the same runtime for CDK
# (LAMBDA_PYTHON_RUNTIME, the magic number); lib/lambda-runtimes.spec.ts
# fails while the two differ.
LAMBDA_PYTHON_VERSION="$(tr -d '[:space:]' < "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.python-version")"
LAMBDA_PYTHON_IMAGE="public.ecr.aws/lambda/python:${LAMBDA_PYTHON_VERSION}"
LAMBDA_PYTHON_MAJOR="${LAMBDA_PYTHON_VERSION%%.*}"
LAMBDA_PYTHON_MINOR="${LAMBDA_PYTHON_VERSION#*.}"
