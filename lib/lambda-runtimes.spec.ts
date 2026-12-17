import * as fs from 'node:fs';
import * as path from 'node:path';
import { describe, expect, it } from 'vitest';
import { synthesizeDashboardStacks } from './api-stack-fixtures';
import {
  LAMBDA_PYTHON_RUNTIME, LAMBDA_PYTHON_VERSION, PYTHON_BYTECODE_TAG, findLambdaPython
} from './constructs/python-bytecode';
import {
  allFunctionRuntimes, firstPartyRuntimeLiterals, lambdaPythonMagicNumber, pythonVersionOfShellFile, runtimesOfOurFunctions,
  runtimesOfOurLayers
} from './lambda-runtimes-fixtures';

/**
 * 2.56.0: every first-party Lambda function and layer runs one Python,
 * declared once in TypeScript (`lib/constructs/python-bytecode.ts`) and once
 * for the shell builds (`scripts/lambda-python-version.sh`).
 */
describe('Lambda Python runtime', () => {
  it('is Python 3.15', () => {
    expect(LAMBDA_PYTHON_RUNTIME.name).toBe('python3.15');
  });

  it('names the same version as .python-version, which the shell builds and CI read', () => {
    expect(pythonVersionOfShellFile()).toBe(LAMBDA_PYTHON_VERSION);
  });

  it('expects the bytecode tag CPython 3.15 writes', () => {
    expect(PYTHON_BYTECODE_TAG).toBe('cpython-315');
  });

  it.runIf(findLambdaPython() !== null)('expects the magic number of the local CPython 3.15 (needs one; Docker-only machines skip it)', () => {
    expect(lambdaPythonMagicNumber(findLambdaPython() ?? '')).toBe('520e0d0a');
  });

  it('is the only Lambda runtime spelled out in the deployed CDK code, so no function can pin another', () => {
    const literals = firstPartyRuntimeLiterals(path.join(__dirname));
    expect(literals).toStrictEqual([
      'constructs/lambda-runtimes-aspect.ts: lambda.Runtime.NODEJS_26_X',
      'constructs/python-bytecode.ts: lambda.Runtime.PYTHON_3_15',
    ]);
  });
});

describe('synthesized dashboard stacks', () => {
  const stacks = synthesizeDashboardStacks('RuntimeTest');

  it('run every first-party function of the main stack on python3.15', () => {
    expect(runtimesOfOurFunctions(stacks.mainTemplate)).toStrictEqual(['python3.15']);
  });

  it('declare python3.15 as the only compatible runtime of every first-party layer', () => {
    expect(runtimesOfOurLayers(stacks.mainTemplate)).toStrictEqual(['python3.15']);
  });

  it('run the functions CDK creates in the main stack on nodejs26.x or python3.15', () => {
    expect(allFunctionRuntimes(stacks.mainTemplate)).toStrictEqual(['nodejs26.x', 'python3.15']);
  });

  it('run the API stack config.json bucket deployment on python3.15', () => {
    expect(allFunctionRuntimes(stacks.apiTemplate)).toStrictEqual(['python3.15']);
  });
});

describe('the repo toolchain files', () => {
  it('derive the Lambda image from .python-version in scripts/lambda-python-version.sh', () => {
    const text = fs.readFileSync(path.join(__dirname, '../scripts/lambda-python-version.sh'), 'utf8');
    expect(text).toContain('LAMBDA_PYTHON_IMAGE="public.ecr.aws/lambda/python:${LAMBDA_PYTHON_VERSION}"');
  });

  it('pin Node 26 in .node-version', () => {
    expect(fs.readFileSync(path.join(__dirname, '../.node-version'), 'utf8').trim()).toBe('26');
  });
});
