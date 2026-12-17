import { spawnSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';
import type { Template } from 'aws-cdk-lib/assertions';
import { listFiles } from './constructs/python-bytecode-fixtures';

/** `.python-version` at the repo root, which `scripts/lambda-python-version.sh` reads for the shell builds. */
export function pythonVersionOfShellFile(): string {
  return fs.readFileSync(path.join(__dirname, '../.python-version'), 'utf8').trim();
}

/** `importlib.util.MAGIC_NUMBER` of `python`, as hex. */
export function lambdaPythonMagicNumber(python: string): string {
  const printed = spawnSync(python, ['-c', 'import importlib.util; print(importlib.util.MAGIC_NUMBER.hex())'], { encoding: 'utf8' });
  return printed.stdout.trim();
}

/** Every `lambda.Runtime.<NAME>` written in the deployed CDK sources under `root` (specs and fixtures left out), as `file: literal`, by file. */
export function firstPartyRuntimeLiterals(root: string): string[] {
  return listFiles(root)
    .filter((file) => file.endsWith('.ts') && !file.endsWith('.spec.ts') && !file.endsWith('-fixtures.ts'))
    .flatMap((file) => [...fs.readFileSync(path.join(root, file), 'utf8').matchAll(/lambda\.Runtime\.[A-Z0-9_]+/gu)]
      .map((match) => `${file}: ${match[0]}`));
}

/**
 * The runtimes of the template's own functions: those with a fixed
 * `CitationAnalysis-*` name. CDK's provider functions (custom resources,
 * bucket deployments, log retention) pick their own runtime.
 */
export function runtimesOfOurFunctions(template: Template): string[] {
  const functions = Object.values(template.findResources('AWS::Lambda::Function')) as {
    Properties: { FunctionName?: unknown; Runtime?: unknown };
  }[];
  return [...new Set(functions
    .filter((fn) => typeof fn.Properties.FunctionName === 'string' && fn.Properties.FunctionName.startsWith('CitationAnalysis-'))
    .map((fn) => String(fn.Properties.Runtime)))];
}

/** Every function runtime in the template, CDK's provider functions included, sorted. */
export function allFunctionRuntimes(template: Template): string[] {
  const functions = Object.values(template.findResources('AWS::Lambda::Function')) as { Properties: { Runtime?: unknown } }[];
  return [...new Set(functions.map((fn) => String(fn.Properties.Runtime)))].sort((left, right) => left.localeCompare(right));
}

/** The compatible runtimes of the template's own layers (`CitationAnalysis-*`); CDK's AWS CLI layer declares none. */
export function runtimesOfOurLayers(template: Template): string[] {
  const layers = Object.values(template.findResources('AWS::Lambda::LayerVersion')) as {
    Properties: { LayerName?: unknown; CompatibleRuntimes?: string[] };
  }[];
  return [...new Set(layers
    .filter((layer) => typeof layer.Properties.LayerName === 'string' && layer.Properties.LayerName.startsWith('CitationAnalysis-'))
    .flatMap((layer) => layer.Properties.CompatibleRuntimes ?? []))];
}
