import { describe, expect, it } from 'vitest';
import { binAppSource } from '../api-stack-fixtures';
import { allFunctionRuntimes } from '../lambda-runtimes-fixtures';
import { synthesizeCdkHelpers } from './lambda-runtimes-aspect-fixtures';

describe('LambdaRuntimesAspect', () => {
  it('leaves CDK on nodejs24.x and python3.13 for its helpers when not applied', () => {
    expect(allFunctionRuntimes(synthesizeCdkHelpers(false))).toStrictEqual(['nodejs24.x', 'python3.13']);
  });

  it('moves AwsCustomResource, Provider, BucketDeployment and a python3.13 function to nodejs26.x and python3.15', () => {
    expect(allFunctionRuntimes(synthesizeCdkHelpers(true))).toStrictEqual(['nodejs26.x', 'python3.15']);
  });

  it('is applied to the whole app in bin/, so it reaches all six stacks', () => {
    expect(binAppSource()).toMatch(/const app = new cdk\.App\(\);\n(?:\/\/[^\n]*\n)*applyLambdaRuntimes\(app\);/u);
  });
});
