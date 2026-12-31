# AWS accounts (31 Dec 2026)

| Account | What lives there |
|---|---|
| 668506406280, Organization management (o-egu7qynco6) | ETicketsGo SES; SaaradhiGo **QA** for now (stack `saaradhigo-github-deploy`, role `saaradhigo-github-deploy-qa`, QA server, RDS, SES qa.saaradhigo.com, production access case 179004517300982) |
| 965734827269, SaaradhiGo (member) | SaaradhiGo **production** (ap-south-1, backup copies in ap-south-2) and, later, QA |

Domains, both ours: qa.saaradhigo.com (QA), saaradhigo.com (US PROD), saaradhigo.in (India PROD email).

`infra/production` refuses any account but 965734827269 (`allowed_account_ids`). Its state bucket is
`saaradhigo-tfstate-production-in-965734827269`, made by `infra/scripts/ensure-state.sh` on the first run.

## Bootstrap of 965734827269 (once; BhojanGo's method, `docs/runbooks/aws-setup.md` in BhojanGo)

Signed in to the **management account 668506406280**, in the AWS console:

1. Organizations > AWS accounts: note the OU that holds `SaaradhiGo` (965734827269), e.g. the Root `r-xxxx`.
2. Organizations > Services: **CloudFormation StackSets** says *Access enabled* (already on for NivasGo and
   BhojanGo; if not, Enable trusted access).
3. Region selector > **Asia Pacific (Mumbai)** > CloudFormation > StackSets > **Create StackSet**:
   - Permissions: **Service-managed permissions**. Template is ready > Upload a template file >
     `infra/bootstrap/github-oidc.yml` > Next.
   - StackSet name `saaradhigo-github-deploy`; leave the parameter at its default > Next.
   - Options: leave as is; Execution configuration **Inactive** > Next.
   - Deployment targets: **Deploy to organizational units** > the OU from step 1 > Account filter type
     **Intersection** > `965734827269`. **Automatic deployment: Deactivated.**
   - Regions: **Asia Pacific (Mumbai)** only. Deployment options: defaults > Next.
   - Tick "I acknowledge that AWS CloudFormation might create IAM resources with custom names" > Submit.
   - Tab **Stack instances**: wait for `965734827269 / ap-south-1` = **CURRENT**.

It makes the GitHub OIDC provider, `saaradhigo-github-deploy` (environment `production-in`: main only,
so only a release Srini approves reaches it) and `saaradhigo-github-readonly`. The qa role is left out in this account by
the template itself until QA moves.

After that everything runs in CI. With the next dev -> main release Srini approves, job `prod-email`
(`deploy.yml`) creates the SES identities saaradhigo.com and saaradhigo.in (DKIM, MAIL FROM
`mail.<domain>`), prints their 6 DKIM CNAMEs for GoDaddy (MAIL FROM, SPF and DMARC records already exist;
leave them) and files the SES production access request once (`infra/email/production-access.json`).
The topic, configuration set and webhook come with the production apply at launch (`ses_monitoring.tf`).
Workflow **AWS account status** (read only) shows the roles, DKIM status and the case any time.

## Moving QA into 965734827269 (later, not now)

1. Back up QA: final `pg_dump` to S3, list the media buckets and the `/saaradhigo/qa/*` SSM names.
2. Give environment `qa` a required reviewer; remove the account test from condition `WithQa` in
   `github-oidc.yml` and update the StackSet; set environment `qa` (backend and web) `AWS_DEPLOY_ROLE_ARN` to
   `arn:aws:iam::965734827269:role/saaradhigo-github-deploy-qa`. The next QA deploy creates a new state
   bucket and builds `infra/qa` there (server, RDS, ECR, configuration set `saaradhigo-qa`).
3. Email: the QA deploy applies `infra/email` there with `domains=["qa.saaradhigo.com"]` and
   `adopt_saaradhigo_com=false`; Srini adds its 3 new DKIM CNAMEs. Production access is per account.
4. Copy data: SSM parameters (`/saaradhigo/qa/*`), media buckets (`aws s3 sync` under a temporary
   bucket policy for the new account), restore the dump into the new RDS.
5. Srini points `qa.saaradhigo.com` and `api.qa.saaradhigo.com` at the new server in GoDaddy.
6. Check QA end to end (sign-in, a trip, an email sample), then destroy QA in 668506406280 and delete
   the `saaradhigo-github-deploy` stack there. Nothing of ETicketsGo is touched at any step.
