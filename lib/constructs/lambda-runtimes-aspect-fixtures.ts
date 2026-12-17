import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as s3deploy from 'aws-cdk-lib/aws-s3-deployment';
import * as cr from 'aws-cdk-lib/custom-resources';
import { applyLambdaRuntimes } from './lambda-runtimes-aspect';

/** A stack holding one of each helper CDK creates functions for, synthesized with or without the aspect. */
export function synthesizeCdkHelpers(withAspect: boolean): Template {
  const app = new cdk.App();
  if (withAspect) applyLambdaRuntimes(app);
  const stack = new cdk.Stack(app, 'CdkHelpersStack', { env: { account: '123456789012', region: 'us-west-2' } });
  new cr.AwsCustomResource(stack, 'Call', {
    onCreate: { service: 'STS', action: 'GetCallerIdentity', physicalResourceId: cr.PhysicalResourceId.of('id') },
    policy: cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: cr.AwsCustomResourcePolicy.ANY_RESOURCE }),
  });
  const onEvent = new lambda.Function(stack, 'OnEvent', {
    runtime: lambda.Runtime.PYTHON_3_13,
    handler: 'index.handler',
    code: lambda.Code.fromInline('def handler(event, context):\n    return {}\n'),
  });
  new cr.Provider(stack, 'Provider', { onEventHandler: onEvent });
  new s3deploy.BucketDeployment(stack, 'Deploy', {
    sources: [s3deploy.Source.data('a.txt', 'a')],
    destinationBucket: s3.Bucket.fromBucketName(stack, 'Bucket', 'bucket'),
  });
  return Template.fromStack(stack);
}
