# AWS accounts (31 Dec 2026)

| Account | What lives there |
|---|---|
| 668506406280, Organization management (o-egu7qynco6) | ETicketsGo SES; SaaradhiGo **QA** for now (stack `saaradhigo-github-deploy`, role `saaradhigo-github-deploy-qa`, QA server, RDS, SES identities qa.saaradhigo.com / saaradhigo.com, production access case 179004517300982) |
| 965734827269, SaaradhiGo (member) | SaaradhiGo **production** (ap-south-1, backup copies in ap-south-2) and, later, QA |

`infra/production` refuses any account but 965734827269 (`allowed_account_ids`). Its state bucket is
`saaradhigo-tfstate-production-in-965734827269`, made by `infra/scripts/ensure-state.sh` on the first run.

## Bootstrap of 965734827269 (once, Srini)

In CloudShell of the management account:

```
curl -fsSL https://raw.githubusercontent.com/SaaradhiGo/SaaradhiGo-backend/<commit>/infra/bootstrap/new-account.sh | REF=<commit> bash
```

It enters the account through `OrganizationAccountAccessRole` and makes, in ap-south-1:

- stack `saaradhigo-github-deploy` (`github-oidc.yml`, `CreateQaRole=false`): OIDC provider,
  `saaradhigo-github-deploy` (environment `production-in`, main only, Srini as reviewer) and
  `saaradhigo-github-readonly` (read only; any job in environment `qa` of the backend repo);
- SES: saaradhigo.com and saaradhigo.in (Easy DKIM, MAIL FROM `mail.<domain>`), account suppression,
  topic `saaradhigo-prod-ses-events` and configuration set `saaradhigo-prod` (bounce, complaint, delivery,
  reject), adopted by `infra/production` on its first apply, which also subscribes the webhook;
- the SES production access request (`ses-production-access.json`).

GoDaddy: only the 6 DKIM CNAMEs it prints are new. MAIL FROM (`mail.<domain>` MX and SPF for
ap-south-1) and DMARC already exist and serve any account in that region; leave them as they are.

Afterwards run workflow **AWS account status** (read only) to see the roles, DKIM status and the case.

## Moving QA into 965734827269 (later, not now)

1. Back up QA: final `pg_dump` to S3, list the media buckets and the `/saaradhigo/qa/*` SSM names.
2. Update the stack with `CreateQaRole=true`, give environment `qa` a required reviewer, then set GitHub environment `qa` (backend and web) `AWS_DEPLOY_ROLE_ARN` to
   `arn:aws:iam::965734827269:role/saaradhigo-github-deploy-qa`. The next QA deploy creates a new state
   bucket and builds `infra/qa` there (server, RDS, ECR, configuration set `saaradhigo-qa`).
3. Email: apply `infra/email` there (identity qa.saaradhigo.com); Srini adds its 3 new DKIM CNAMEs.
   Production access is per account: this account's request covers QA too.
4. Copy data: SSM parameters (`/saaradhigo/qa/*`), media buckets (`aws s3 sync` under a temporary
   bucket policy for the new account), restore the dump into the new RDS.
5. Srini points `qa.saaradhigo.com` and `api.qa.saaradhigo.com` at the new server in GoDaddy.
6. Check QA end to end (sign-in, a trip, an email sample), then destroy QA in 668506406280 and remove
   the `saaradhigo-github-deploy` stack there. Nothing of ETicketsGo is touched at any step.
