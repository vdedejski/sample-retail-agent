#!/bin/sh
# Runs once (aws-init service) against MinIO (S3) + dynamodb-local.
# Provisions INFRASTRUCTURE only — the S3 bucket and the DynamoDB tables. The
# seed DATA (golden trios → S3/Qdrant, persona/prefs → Postgres, prompts →
# Langfuse) is loaded separately by `python scripts/seed_backends.py`, so there
# is one clear place for provisioning and one for seeding.
set -e

S3=http://minio:9000
DDB=http://dynamodb-local:8000

echo "aws-init: waiting for MinIO..."
until aws --endpoint-url "$S3" s3 ls >/dev/null 2>&1; do sleep 2; done
echo "aws-init: waiting for DynamoDB..."
until aws --endpoint-url "$DDB" dynamodb list-tables >/dev/null 2>&1; do sleep 2; done

aws --endpoint-url "$S3" s3 mb s3://retail-agent 2>/dev/null || true

aws --endpoint-url "$DDB" dynamodb create-table \
  --table-name saved_reports \
  --attribute-definitions \
      AttributeName=user,AttributeType=S \
      AttributeName=id,AttributeType=S \
  --key-schema \
      AttributeName=user,KeyType=HASH \
      AttributeName=id,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST 2>/dev/null || true

aws --endpoint-url "$DDB" dynamodb create-table \
  --table-name candidate_trios \
  --attribute-definitions AttributeName=id,AttributeType=S \
  --key-schema AttributeName=id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST 2>/dev/null || true

# Note: personas + user_prefs live in Postgres (relational config), not DynamoDB.
echo "aws-init: done — infra ready (S3 bucket + DynamoDB tables saved_reports, candidate_trios)."
echo "aws-init: now load the seed data with: python scripts/seed_backends.py"
