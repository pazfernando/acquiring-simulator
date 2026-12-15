resource "aws_secretsmanager_secret" "history_cursor" {
  count = var.environment == "test" ? 1 : 0
  name  = "/acq-sim/test/history-cursor"
  lifecycle { prevent_destroy = true }
}

ephemeral "random_password" "cursor" {
  count   = var.environment == "test" ? 1 : 0
  length  = 64
  special = false
}

resource "aws_secretsmanager_secret_version" "history_cursor" {
  count                    = var.environment == "test" ? 1 : 0
  secret_id                = aws_secretsmanager_secret.history_cursor[0].id
  secret_string_wo         = base64encode(ephemeral.random_password.cursor[0].result)
  secret_string_wo_version = 1
  lifecycle { prevent_destroy = true }
}
