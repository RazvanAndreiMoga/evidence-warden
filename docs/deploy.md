# Deploying the public site

What runs where, and why: [spec](specs/m7-ui-deploy.md) and [ADR-0002](adr/0002-hosting-and-db.md). In short, CloudFront serves the page and its data from S3, and passes `/api/*` and `/mcp` to one Lambda function, which reads a Neon database. The documentation is written and checked on your own machine; the site only shows it and answers questions.

Run the commands in bash or zsh (on Windows: Git Bash), from the repository's root. You need the tools of the [README](../README.md#run-it-locally), Node 24 and AWS CLI 2.32 or newer. In Git Bash, first run `export MSYS_NO_PATHCONV=1`: without it, names like `/evidence-warden/api` turn into Windows paths.

## Once

### 1. AWS

1. Create an account of your own and choose the **paid plan**. The free plan [ends after six months](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html) and closes the account, with the site in it. The paid plan gets the same starting credits.
2. Turn on MFA for the root user. In IAM, create a user for yourself with console access and the policy `AdministratorAccess`, and turn on MFA for it too. Don't use the root user again.
3. Sign in on your machine as that user:

   ```sh
   aws login --profile evidence-warden --region eu-central-1
   aws sts get-caller-identity --profile evidence-warden
   ```

   The second command must show your new account's number. The sign-in stores no lasting key. Run it again when the sign-in has expired. The profile must have this name: the scripts refuse any other, so that they can't reach another account by accident.

### 2. Neon

Create a project with Postgres 16 in **AWS Europe Central 1 (Frankfurt)**. The free plan is enough: the content takes 130 to 190 MB of its 1 GB.

### 3. Model keys

- **Anthropic:** a new workspace with a monthly spending limit of about $25, and a key in that workspace. The app stops at $21 by itself; this limit holds even if the app fails.
- **Voyage AI:** your development key works. A second key can be replaced on its own.

### 4. Secrets

```sh
cp infra/site.env.example .env.site
```

Fill in every line of `.env.site`, which git ignores. Then:

```sh
export AWS_PROFILE=evidence-warden
uv run --env-file .env.site warden site load --to SITE_DATABASE_URL
uv run --env-file .env.site warden site secrets
```

`site secrets` puts the keys into AWS's SSM Parameter Store. `site load` takes about a minute. It copies the pages, sentences and code from the local database (`DATABASE_URL` in `.env`), and nothing else. It also creates the database role that the API uses, which can read the content but not change it.

### 5. The first deployment

```sh
aws cloudformation deploy --stack-name evidence-warden-bootstrap \
  --template-file infra/bootstrap.yaml --capabilities CAPABILITY_NAMED_IAM --region eu-central-1
infra/deploy.sh
```

The first command creates the image registry and the two roles. The script builds the image, creates the stack, uploads the page and checks the result; its last line is the site's address. The first run takes longest, because the image is built for arm64 under emulation and CloudFront has to be set up.

### 6. Deploying from GitHub

This lets the `deploy` workflow sign in to AWS with a short-lived token, only from `main`:

```sh
repo=RazvanAndreiMoga/evidence-warden
gh api -X PUT "repos/$repo/environments/production" \
  -F 'deployment_branch_policy[protected_branches]=false' \
  -F 'deployment_branch_policy[custom_branch_policies]=true'
gh api -X POST "repos/$repo/environments/production/deployment-branch-policies" -f name=main
gh variable set AWS_DEPLOY_ROLE --repo "$repo" --body "$(aws cloudformation describe-stacks \
  --stack-name evidence-warden-bootstrap --region eu-central-1 --output text \
  --query "Stacks[0].Outputs[?OutputKey=='DeployRoleArn'].OutputValue")"
```

In a fork, pass your own repository to `bootstrap.yaml` as `GitHubRepository`, written as the `sub_claim_prefix` that `gh api repos/<owner>/<name>/actions/oidc/customization/sub` shows, without `repo:`.

## Updates

| What changed | What to do |
|---|---|
| Code or the page | Merge to `main`, then start the workflow: `gh workflow run deploy` |
| The documentation (new pages, a new release of a repository) | `warden site load` as in step 4, then the workflow |
| A key | Change it in `.env.site`, run `warden site secrets`, then the workflow, so that the function starts again with the new key |
| The roles (`infra/bootstrap.yaml`) | The first command of step 5 |

**Going back:** revert the change on `main` and start the workflow. From your own machine, `git switch --detach <commit>` and `infra/deploy.sh` do the same.

## Settings and the off switch

The spending cap, the AWS budget and the number of parallel copies are parameters of the stack. **A changed parameter keeps its value in later deployments** until you set it again.

```sh
export AWS_PROFILE=evidence-warden AWS_REGION=eu-central-1
set_parameter() {
  aws cloudformation deploy --stack-name evidence-warden --template-file infra/template.yaml \
    --capabilities CAPABILITY_AUTO_EXPAND --parameter-overrides "$@"
}
```

`set_parameter DayCapUsd=0` closes Ask, while the documentation and MCP stay open. `set_parameter DayCapUsd=0.7` opens it again.

To stop the API at once, MCP included, while the documentation stays readable:

```sh
aws lambda put-function-concurrency --function-name evidence-warden-api \
  --reserved-concurrent-executions 0
```

This starts it again:

```sh
aws lambda delete-function-concurrency --function-name evidence-warden-api
```

A new AWS account allows few parallel copies of all functions together. Once that limit is raised to 1,000, set `ReservedConcurrency=3`.

## Testing the limits

**The spending cap** (about 3 cents):

1. Ask one question on the site. Sonnet answers, for about 2 cents; the page shows the exact cost.
2. Set `DayCapUsd` to that cost plus 0.022, for example `set_parameter DayCapUsd=0.04` after $0.018. The Ask page now names Haiku. (Every question reserves money before it starts, $0.02 on Haiku.)
3. Ask again until the page says that today's budget is used up. That takes one to three questions.
4. `set_parameter DayCapUsd=0.7`. Ask is open again.

**The budget alarm:** `set_parameter BudgetUsd=0.01`, and wait for the e-mail. AWS updates budgets [up to three times a day](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-best-practices.html), and the account must have cost a cent first, so this can take a day or more. Then `set_parameter BudgetUsd=11`.

## Looking at it

`aws logs tail /evidence-warden/api --since 1d` shows starts and errors, never questions. The spending is in the database (Neon's SQL Editor):

```sql
select day, alias, count(*), sum(coalesce(cost_usd, reserved_usd)) as usd
from api_spend group by day, alias order by day;
```

## Taking the site down

With `AWS_PROFILE` and `AWS_REGION` set as above:

```sh
aws s3 rm "s3://evidence-warden-$(aws sts get-caller-identity --query Account --output text)" --recursive
aws cloudformation delete-stack --stack-name evidence-warden
aws cloudformation wait stack-delete-complete --stack-name evidence-warden
aws cloudformation delete-stack --stack-name evidence-warden-bootstrap
aws ssm delete-parameters --names /evidence-warden/{DATABASE_URL,ANTHROPIC_API_KEY,VOYAGE_API_KEY,ORIGIN_KEY,ALARM_EMAIL}
```

Then delete the Neon project and the two model keys.
