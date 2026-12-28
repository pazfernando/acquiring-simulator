locals {
  tables = {
    journal          = { name = "${var.name_prefix}-journal", ttl = var.journal_ttl_attribute, pitr = true }
    events           = { name = "${var.name_prefix}-events", ttl = var.event_ttl_attribute, pitr = true }
    issuer_truth     = { name = "${var.name_prefix}-issuer-truth", ttl = null, pitr = false }
    registry         = { name = "${var.name_prefix}-registry", ttl = null, pitr = true }
    connections      = { name = "${var.name_prefix}-connections", ttl = var.connections_ttl_attribute, pitr = false }
    assertion_replay = { name = "${var.name_prefix}-assertion-replay", ttl = null, pitr = false }
  }
}

resource "aws_dynamodb_table" "this" {
  for_each = local.tables

  name             = each.value.name
  billing_mode     = "PAY_PER_REQUEST"
  hash_key         = "pk"
  range_key        = "sk"
  stream_enabled   = each.key == "events" && var.enable_event_stream
  stream_view_type = each.key == "events" && var.enable_event_stream ? "KEYS_ONLY" : null

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = var.enable_point_in_time_recovery && each.value.pitr
  }

  dynamic "ttl" {
    for_each = each.value.ttl == null ? [] : [each.value.ttl]

    content {
      attribute_name = ttl.value
      enabled        = true
    }
  }

  deletion_protection_enabled = false

  tags = merge(var.tags, {
    "Name"      = each.value.name
    "component" = "dynamodb-${each.key}"
  })
}
