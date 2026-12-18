import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import type { IConstruct } from 'constructs';
import { LAMBDA_PYTHON_RUNTIME } from './python-bytecode';

/** The Node.js runtime CDK's own provider functions run here. */
export const LAMBDA_NODE_RUNTIME = lambda.Runtime.NODEJS_26_X;

/**
 * Moves the functions CDK creates for us onto the project's runtimes:
 * custom-resource providers and `AwsCustomResource` (CDK picks
 * `determineLatestNodeRuntime`, nodejs24.x in aws-cdk-lib 2.279) go to
 * `LAMBDA_NODE_RUNTIME`; `BucketDeployment` (CDK picks python3.13) goes to
 * `LAMBDA_PYTHON_RUNTIME`. None of those constructs takes a runtime option.
 * First-party functions already set `LAMBDA_PYTHON_RUNTIME`, so they are
 * untouched. A runtime CloudFormation receives as a token is left alone.
 */
export class LambdaRuntimesAspect implements cdk.IAspect {
  visit(node: IConstruct): void {
    if (!(node instanceof lambda.CfnFunction)) return;
    const runtime = node.runtime;
    if (runtime === undefined || cdk.Token.isUnresolved(runtime)) return;
    if (runtime.startsWith('nodejs')) node.runtime = LAMBDA_NODE_RUNTIME.name;
    else if (runtime.startsWith('python')) node.runtime = LAMBDA_PYTHON_RUNTIME.name;
  }
}

/** Applies `LambdaRuntimesAspect` to every stack of `app`, before CDK's own validating aspects. */
export function applyLambdaRuntimes(app: cdk.App): void {
  cdk.Aspects.of(app).add(new LambdaRuntimesAspect(), { priority: cdk.AspectPriority.MUTATING });
}
