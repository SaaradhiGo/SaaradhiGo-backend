# RDS Postgres 16, encrypted, 7-day point-in-time restore, copied to the DR region; the master password lives in Secrets Manager (RDS-managed).
resource "aws_db_subnet_group" "main" {
  name       = "${local.name}-db"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier                      = "${local.name}-db"
  engine                          = "postgres"
  engine_version                  = "16"
  instance_class                  = var.db_instance_class
  allocated_storage               = 20
  max_allocated_storage           = 100
  storage_type                    = "gp3"
  storage_encrypted               = true
  db_name                         = "saaradhigo"
  username                        = "saaradhigo"
  manage_master_user_password     = true
  multi_az                        = var.db_multi_az
  db_subnet_group_name            = aws_db_subnet_group.main.name
  vpc_security_group_ids          = [aws_security_group.data.id]
  backup_retention_period         = 7
  deletion_protection             = true
  skip_final_snapshot             = false
  final_snapshot_identifier       = "${local.name}-db-final"
  performance_insights_enabled    = true
  enabled_cloudwatch_logs_exports = ["postgresql"]
  auto_minor_version_upgrade      = true
  copy_tags_to_snapshot           = true
}

# Daily-and-continuous copy of the automated backups (snapshots and transaction logs) to the DR
# region in the same country, kept 7 days, encrypted with a key there (plan section 7). Replaces
# the planned CI copy job: no schedule and no second role. Hyderabad is opt-in (Srini, step B).
resource "aws_kms_key" "dr_backups" {
  provider                = aws.dr
  description             = "${local.name} RDS backup copies"
  enable_key_rotation     = true
  deletion_window_in_days = 30
}

resource "aws_kms_alias" "dr_backups" {
  provider      = aws.dr
  name          = "alias/${local.name}-rds-backups"
  target_key_id = aws_kms_key.dr_backups.key_id
}

resource "aws_db_instance_automated_backups_replication" "dr" {
  provider               = aws.dr
  source_db_instance_arn = aws_db_instance.main.arn
  kms_key_id             = aws_kms_key.dr_backups.arn
  retention_period       = 7
}

# Valkey 8 (Redis-compatible): one node (single-AZ is an accepted risk), encrypted at rest.
resource "aws_elasticache_subnet_group" "main" {
  name       = "${local.name}-cache"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_elasticache_replication_group" "main" {
  replication_group_id       = "${local.name}-cache"
  description                = "SaaradhiGo channels, cache and Celery broker"
  engine                     = "valkey"
  engine_version             = "8.0"
  parameter_group_name       = "default.valkey8"
  node_type                  = var.cache_node_type
  num_cache_clusters         = 1
  port                       = 6379
  subnet_group_name          = aws_elasticache_subnet_group.main.name
  security_group_ids         = [aws_security_group.data.id]
  at_rest_encryption_enabled = true
  # Plain TCP inside the private subnets, reachable only from the app security group: the app
  # builds the Celery broker URL as REDIS_URL + "/0", which a rediss:// URL with options breaks.
  transit_encryption_enabled = false
  snapshot_retention_limit   = 3
}

# Media and KYC documents: private, versioned, encrypted, in-region (DPDP data localisation).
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
    id     = "noncurrent-90-days"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }
}

# ECR repositories are shared by QA and production (the same digest ships to both), so CI creates
# them with their lifecycle rule: infra/scripts/ensure-registry.sh.
