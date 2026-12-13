# USA (from the US launch): AWS Oregon, DeepTrics LLC, Stripe. Its own database, Valkey, S3 and
# SSM path; US data stays in the US (backups in Ohio) except email, sent via SES Mumbai. Domain saaradhigo.com
# (India is saaradhigo.in). The OIDC role does not cover us-west-2 yet.
market    = "us"
region    = "us-west-2"
dr_region = "us-east-2"
vpc_cidr  = "10.41.0.0/16"
