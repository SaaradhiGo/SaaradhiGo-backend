resource "random_password" "db" {
  length  = 32
  special = false
}

# Lean QA (Srini, 10 Dec): PostgreSQL 18 (as Railway QA) runs in a container on the server, its data on this volume
# rather than the root disk, so a replaced server re-attaches the same database. Never destroyed.
resource "aws_ebs_volume" "db" {
  availability_zone = local.azs[0]
  size              = var.db_volume_gb
  type              = "gp3"
  encrypted         = true
  tags              = { Name = "${local.name}-db" }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_volume_attachment" "db" {
  device_name                    = "/dev/sdf"
  volume_id                      = aws_ebs_volume.db.id
  instance_id                    = aws_instance.server.id
  stop_instance_before_detaching = true # Postgres shuts down cleanly before a replacement
}

# QA documents, as on Railway QA: public media and private KYC files in separate buckets; both
# private, versioned and encrypted (the app hands out signed links).
resource "aws_s3_bucket" "documents" {
  for_each = toset(["media", "kyc"])
  bucket   = "${local.name}-${each.key}"
}

resource "aws_s3_bucket_versioning" "documents" {
  for_each = aws_s3_bucket.documents
  bucket   = each.value.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  for_each = aws_s3_bucket.documents
  bucket   = each.value.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "documents" {
  for_each                = aws_s3_bucket.documents
  bucket                  = each.value.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "documents" {
  for_each = aws_s3_bucket.documents
  bucket   = each.value.id
  rule {
    id     = "noncurrent-30-days"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

moved {
  from = aws_s3_bucket.media
  to   = aws_s3_bucket.documents["media"]
}
moved {
  from = aws_s3_bucket_versioning.media
  to   = aws_s3_bucket_versioning.documents["media"]
}
moved {
  from = aws_s3_bucket_server_side_encryption_configuration.media
  to   = aws_s3_bucket_server_side_encryption_configuration.documents["media"]
}
moved {
  from = aws_s3_bucket_public_access_block.media
  to   = aws_s3_bucket_public_access_block.documents["media"]
}
moved {
  from = aws_s3_bucket_lifecycle_configuration.media
  to   = aws_s3_bucket_lifecycle_configuration.documents["media"]
}

# Nightly database dumps (files/db-backup.sh): private, encrypted, each kept 7 days. A dump to
# import (import/, e.g. the copy of Railway QA's database in Phase 2) is put here too.
resource "aws_s3_bucket" "backups" {
  bucket = "${local.name}-db-backups"
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "backups" {
  bucket                  = aws_s3_bucket.backups.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id
  rule {
    id     = "keep-7-days"
    status = "Enabled"
    filter {}
    expiration {
      days = 7
    }
  }
}
