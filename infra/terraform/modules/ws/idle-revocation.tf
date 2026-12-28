# OBS-24: run independently of the browser and of EVENT insertions.
# EventBridge starts a minute window; independent branches request sweeps
# 15 seconds apart. Transport jitter and sweep time must be measured in test.
locals {
  idle_name     = "${var.name_prefix}-ws-idle"
  idle_rule_arn = "arn:aws:events:${var.aws_region}:${var.aws_account_id}:rule/${local.idle_name}"
  idle_sfn_arn  = "arn:aws:states:${var.aws_region}:${var.aws_account_id}:stateMachine:${local.idle_name}"
  idle_callers = var.test_live == null ? {} : {
    events = {
      source = local.idle_rule_arn
      action = "states:StartExecution"
      target = local.idle_sfn_arn
    }
    states = {
      source = local.idle_sfn_arn
      action = "lambda:InvokeFunction"
      target = aws_lambda_function.notifier.arn
    }
  }
}

resource "aws_iam_role" "idle" {
  for_each = local.idle_callers
  name     = "${local.idle_name}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "${each.key}.amazonaws.com" }
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.aws_account_id }
        ArnEquals    = { "aws:SourceArn" = each.value.source }
      }
    }]
  })
  tags = var.tags
}

resource "aws_iam_policy" "idle" {
  for_each = local.idle_callers
  name     = "${local.idle_name}-${each.key}"
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = each.value.action, Resource = each.value.target }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "idle" {
  for_each   = local.idle_callers
  role       = aws_iam_role.idle[each.key].name
  policy_arn = aws_iam_policy.idle[each.key].arn
}

resource "aws_sfn_state_machine" "idle" {
  count    = var.test_live == null ? 0 : 1
  name     = local.idle_name
  role_arn = aws_iam_role.idle["states"].arn
  type     = "STANDARD"
  definition = jsonencode({
    QueryLanguage  = "JSONata"
    StartAt        = "Sweeps"
    TimeoutSeconds = 65
    States = {
      Sweeps = {
        Type = "Parallel"
        Branches = [for delay in [0, 15, 30, 45] : {
          StartAt = delay == 0 ? "Sweep${delay}" : "Wait${delay}"
          States = merge(delay == 0 ? {} : {
            "Wait${delay}" = { Type = "Wait", Seconds = delay, Next = "Sweep${delay}" }
            }, {
            "Sweep${delay}" = {
              Type           = "Task"
              Resource       = "arn:aws:states:::lambda:invoke"
              TimeoutSeconds = 18
              Arguments = {
                FunctionName = aws_lambda_function.notifier.arn
                Payload      = { task = "idle-revocation" }
              }
              Output = true
              Catch  = [{ ErrorEquals = ["States.ALL"], Output = false, Next = "Missed${delay}" }]
              End    = true
            }
            "Missed${delay}" = { Type = "Pass", End = true }
          })
        }]
        Next = "Check"
      }
      Check = {
        Type = "Choice"
        Choices = [{
          Condition = "{% false in $states.input %}"
          Next      = "Incomplete"
        }]
        Default = "Complete"
      }
      Incomplete = { Type = "Fail", Error = "IdleSweepFailed" }
      Complete   = { Type = "Succeed" }
    }
  })
  tags       = var.tags
  depends_on = [aws_iam_role_policy_attachment.idle]
}

resource "aws_cloudwatch_event_rule" "idle" {
  count               = var.test_live == null ? 0 : 1
  name                = local.idle_name
  schedule_expression = "rate(1 minute)"
  tags                = var.tags
}

resource "aws_cloudwatch_event_target" "idle" {
  count     = var.test_live == null ? 0 : 1
  rule      = aws_cloudwatch_event_rule.idle[0].name
  target_id = "idle-revocation"
  arn       = aws_sfn_state_machine.idle[0].arn
  role_arn  = aws_iam_role.idle["events"].arn
  input     = "{}"

  retry_policy {
    maximum_event_age_in_seconds = 60
    maximum_retry_attempts       = 0
  }
}

resource "aws_cloudwatch_metric_alarm" "idle" {
  for_each = var.test_live == null ? {} : {
    "schedule-failed" = {
      namespace = "AWS/Events", metric = "FailedInvocations", dimensions = { RuleName = local.idle_name }
    }
    "sweep-failed" = {
      namespace = "AWS/States", metric = "ExecutionsFailed", dimensions = { StateMachineArn = local.idle_sfn_arn }
    }
    "sweep-timed-out" = {
      namespace = "AWS/States", metric = "ExecutionsTimedOut", dimensions = { StateMachineArn = local.idle_sfn_arn }
    }
  }
  alarm_name          = "${local.idle_name}-${each.key}"
  namespace           = each.value.namespace
  metric_name         = each.value.metric
  dimensions          = each.value.dimensions
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  tags                = var.tags
}
