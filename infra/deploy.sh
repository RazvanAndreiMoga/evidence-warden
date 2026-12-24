#!/usr/bin/env bash
# Deploy the site: the API's image, the stack, the data and the page (docs/deploy.md).
# Run by .github/workflows/deploy.yml, or by hand:  AWS_PROFILE=evidence-warden infra/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# This machine may know other AWS accounts, and none of them is this project's.
if [[ -z "${GITHUB_ACTIONS:-}" && "${AWS_PROFILE:-}" != evidence-warden ]]; then
  echo "Set AWS_PROFILE=evidence-warden: this deploys to the project's own account only." >&2
  exit 1
fi
export AWS_REGION=eu-central-1 AWS_PAGER="" PYTHONUTF8=1
export MSYS_NO_PATHCONV=1 # Git Bash would turn /evidence-warden/... into a Windows path

secret() { # name -> value, hidden in the workflow's log
  local value
  value=$(aws ssm get-parameter --name "/evidence-warden/$1" --with-decryption \
    --query Parameter.Value --output text)
  if [[ -n "${GITHUB_ACTIONS:-}" ]]; then echo "::add-mask::$value" >&2; fi
  printf %s "$value"
}

output() { # name -> value of the stack's output
  aws cloudformation describe-stacks --stack-name evidence-warden \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

echo "== image"
account=$(aws sts get-caller-identity --query Account --output text)
registry="$account.dkr.ecr.$AWS_REGION.amazonaws.com"
tag=$(git rev-parse --short=12 HEAD)-$(date -u +%Y%m%d%H%M%S)
aws ecr get-login-password | docker login --username AWS --password-stdin "$registry"
# Lambda takes a plain image, not an index with attestations.
docker buildx build --platform linux/arm64 --provenance=false --sbom=false --push \
  -f infra/Dockerfile -t "$registry/evidence-warden-api:$tag" .
digest=$(aws ecr describe-images --repository-name evidence-warden-api \
  --image-ids "imageTag=$tag" --query 'imageDetails[0].imageDigest' --output text)

echo "== stack"
aws cloudformation deploy --stack-name evidence-warden --template-file infra/template.yaml \
  --capabilities CAPABILITY_AUTO_EXPAND --no-fail-on-empty-changeset --parameter-overrides \
  "ImageUri=$registry/evidence-warden-api@$digest" "Release=$tag" \
  "OriginKey=$(secret ORIGIN_KEY)" "AlarmEmail=$(secret ALARM_EMAIL)" \
  ${STACK_PARAMETERS:-}

echo "== page"
DATABASE_URL=$(secret DATABASE_URL)
export DATABASE_URL # the API's own role, which can only read the content
uv run --locked warden site export
npm --prefix ui ci --no-fund --no-audit
npm --prefix ui run build

echo "== upload"
bucket=$(output Bucket)
# File names in assets/ carry a hash of their content. The new ones go first, the old ones last.
aws s3 sync ui/dist/assets "s3://$bucket/assets" --only-show-errors \
  --cache-control "public, max-age=31536000, immutable"
aws s3 sync ui/dist "s3://$bucket" --exclude "assets/*" --delete --only-show-errors \
  --cache-control "public, max-age=60, s-maxage=86400"
aws s3 sync ui/dist/assets "s3://$bucket/assets" --delete --only-show-errors \
  --cache-control "public, max-age=31536000, immutable"
invalidation=$(aws cloudfront create-invalidation --distribution-id "$(output Distribution)" \
  --paths "/*" --query Invalidation.Id --output text)
aws cloudfront wait invalidation-completed --distribution-id "$(output Distribution)" \
  --id "$invalidation"

echo "== check"
site=$(output SiteUrl)
expect() { # status, address. Not `-o /dev/null`, which Git Bash's curl can't open here.
  local got
  got=$(curl -s -w '\n%{http_code}' --max-time 90 "$2" | tail -n 1)
  echo "$got $2"
  [[ "$got" == "$1" ]] || { echo "expected $1" >&2; return 1; }
}
expect 200 "$site/"
expect 200 "$site/docs/encode/httpx/overview"
expect 200 "$site/data/index.json"
expect 200 "$site/api/status"
expect 403 "$(output FunctionUrl)api/status" # without CloudFront's key
echo "Deployed: $site"
