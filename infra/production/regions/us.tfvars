# USA (from the US launch): AWS Oregon, DeepTrics LLC, Stripe. Its own database, Valkey, S3, SES
# and SSM path; US data stays in the US (backup copies in Ohio). Host names www-us / api-us /
# admin-us until the owner confirms them. The OIDC role does not cover us-west-2 yet.
market      = "us"
region      = "us-west-2"
dr_region   = "us-east-2"
host_suffix = "-us"
vpc_cidr    = "10.41.0.0/16"
