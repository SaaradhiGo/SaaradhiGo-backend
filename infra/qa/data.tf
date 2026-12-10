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

# QA documents: private, versioned, encrypted, its own bucket.
resource "aws_s3_bucket" "media" {
  bucket = "${local.name}-media"
}

resource "aws_s3_bucket_versioning" "media" {
  bucket = aws_s3_bucket.media.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "media" {
  bucket = aws_s3_bucket.media.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "media" {
  bucket                  = aws_s3_bucket.media.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "media" {
  bucket = aws_s3_bucket.media.id
  rule {
    id     = "noncurrent-30-days"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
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
