# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
resource "aws_sfn_state_machine" "this" {
  name     = local.state_machine_name
  role_arn = aws_iam_role.sfn.arn
  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.step_function.arn}:*"
    level                  = "ERROR"
    include_execution_data = true
  }
  definition = jsonencode({
    StartAt = "CheckAction"
    States = {
      CheckAction = {
        Type = "Choice"
        Choices = [for action in local.allowed_actions : {
          Variable = "$.action", StringEquals = action, Next = "SubmitJob"
        }]
        Default = "RecordWhyFolderStopped"
      }
      SubmitJob = {
        Type       = "Task"
        Comment    = "Sends the work to the executor once."
        Resource   = aws_lambda_function.this["prepare-and-submit"].arn
        ResultPath = "$.result"
        Catch = [
          { ErrorEquals = ["CredentialExpiredError"], ResultPath = "$.error", Next = "WhatHappened" },
          { ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "RecordWhyFolderStopped" },
        ]
        Next = "LookForResult"
      }
      LookForResult = {
        Type       = "Task"
        Comment    = "Looks for the finished marker of the executor."
        Resource   = aws_lambda_function.this["poll-done"].arn
        ResultPath = "$.probe"
        Retry      = [{ ErrorEquals = ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
        Catch = [
          { ErrorEquals = ["CredentialExpiredError"], ResultPath = "$.error", Next = "WhatHappened" },
          { ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "RecordWhyFolderStopped" },
        ]
        Next = "WhatHappened"
      }
      WhatHappened = {
        Type    = "Choice"
        Comment = "Current errors and retries before a stale pending probe can keep waiting."
        Choices = [
          {
            And = [
              { Variable = "$.error.Error", IsPresent = true },
              { Variable = "$.error.Error", StringEquals = "CredentialExpiredError" },
              # Only preparation can restart a mutation. Polling always has a result.
              { Variable = "$.result", IsPresent = false },
              { Variable = "$.probe", IsPresent = false },
              { Variable = "$.attempt", IsPresent = true },
              { Variable = "$.attempt", NumericLessThan = 1 },
            ]
            Next = "RecordRetry"
          },
          {
            And = [
              { Variable = "$.error.Error", IsPresent = true },
            ]
            Next = "RecordWhyFolderStopped"
          },
          {
            And = [
              { Variable = "$.probe.probe_status", IsPresent = true },
              { Variable = "$.probe.probe_status", StringEquals = "pending" },
              # Every path that WaitForResult reads: Catch cannot catch a missing one.
              { Variable = "$.probe.exec_id", IsPresent = true },
              { Variable = "$.probe.poll_seconds", IsPresent = true },
              { Variable = "$.probe.wake_expire_ttl", IsPresent = true },
            ]
            Next = "WaitForResult"
          },
          {
            And = [
              { Variable = "$.probe.probe_status", IsPresent = true },
              { Variable = "$.probe.probe_status", StringEquals = "pending" },
            ]
            Next = "WaitBeforeChecking"
          },
          {
            And = [
              { Variable = "$.probe.probe_status", IsPresent = true },
              { Variable = "$.probe.probe_status", StringEquals = "terminal" },
              { Variable = "$.probe.succeeded", IsPresent = true },
              { Variable = "$.probe.succeeded", BooleanEquals = false },
              { Variable = "$.probe.credential_expired", IsPresent = true },
              { Variable = "$.probe.credential_expired", BooleanEquals = true },
              { Variable = "$.probe.attempt", IsPresent = true },
              { Variable = "$.probe.attempt", NumericLessThan = 1 },
            ]
            # A failed step can report expiry after making changes.
            Next = local.mutation_lane ? "SaveFolderEvidence" : "RecordRetry"
          },
          {
            And = [
              { Variable = "$.probe.probe_status", IsPresent = true },
              { Variable = "$.probe.probe_status", StringEquals = "complete" },
            ]
            Next = "SaveFolderEvidence"
          },
          {
            And = [
              { Variable = "$.probe.probe_status", IsPresent = true },
              { Variable = "$.probe.probe_status", StringEquals = "terminal" },
            ]
            Next = "SaveFolderEvidence"
          },
          {
            And = [
              { Variable = "$.probe.probe_status", IsPresent = true },
              { Variable = "$.probe.probe_status", StringEquals = "expired" },
            ]
            Next = "RecordWhyFolderStopped"
          },
        ]
        Default = "RecordWhyFolderStopped"
      }
      # The wake Lambda ends this wait when the done marker lands. Without a wake-up
      # it times out. Either way LookForResult looks again, with the same input.
      WaitForResult = {
        Type     = "Task"
        Comment  = "The executor is still working. A finished marker ends this wait early."
        Resource = "arn:aws:states:::aws-sdk:dynamodb:putItem.waitForTaskToken"
        Parameters = {
          TableName = "${var.project_name}-run-registry"
          Item = {
            pk         = { "S.$" = "States.Format('wake#{}', $.probe.exec_id)" }
            sk         = { S = "meta" }
            task_token = { "S.$" = "$$.Task.Token" }
            expire_ttl = { "N.$" = "$.probe.wake_expire_ttl" }
          }
        }
        TimeoutSecondsPath = "$.probe.poll_seconds"
        ResultPath         = null
        Catch = [
          { ErrorEquals = ["States.Timeout"], ResultPath = null, Next = "LookForResult" },
          { ErrorEquals = ["States.ALL"], ResultPath = null, Next = "WaitBeforeChecking" },
        ]
        Next = "LookForResult"
      }
      WaitBeforeChecking = {
        Type    = "Wait"
        Comment = "The early wake-up is not available, so look again after a fixed time."
        Seconds = 30
        Next    = "LookForResult"
      }
      RecordRetry = {
        Type     = "Task"
        Comment  = "The credential expired before a change could start. Records one new attempt."
        Resource = aws_lambda_function.this["persist-retry-attempt"].arn
        Parameters = {
          "event.$"                = "$"
          "execution_started_at.$" = "$$.Execution.StartTime"
        }
        ResultPath = "$"
        Retry      = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "RetryNotRecorded" }]
        Next       = "SubmitJob"
      }
      RecordWhyFolderStopped = {
        Type     = "Task"
        Comment  = "Stores the reason and the links of the folder that stopped."
        Resource = aws_lambda_function.this["write-failure-manifest"].arn
        Parameters = {
          "event.$"                = "$"
          "execution_started_at.$" = "$$.Execution.StartTime"
        }
        Retry      = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "StopNotRecorded" }]
        ResultPath = "$.failure"
        Next       = "FolderStopped"
      }
      FolderStopped = {
        Type      = "Fail"
        Error     = "FolderExecutionFailed"
        CausePath = "$.failure.failure_cause"
      }
      RetryNotRecorded = {
        Type  = "Fail"
        Error = "RetryNotRecorded"
        Cause = "The expired credential needs a new attempt and it could not be recorded. Nothing was sent again."
      }
      StopNotRecorded = {
        Type  = "Fail"
        Error = "WriteFailureManifestFailed"
        Cause = "The folder stopped and the reason could not be stored."
      }
      SaveFolderEvidence = {
        Type     = "Task"
        Comment  = "Checks the files of the run and stores the folder result once."
        Resource = aws_lambda_function.this["collect"].arn
        Parameters = merge(
          {
            "exec_id.$"             = "$.probe.exec_id"
            "attempt.$"             = "$.probe.attempt"
            "succeeded.$"           = "$.probe.succeeded"
            "credential_expired.$"  = "$.probe.credential_expired"
            "steps.$"               = "$.probe.steps"
            "error.$"               = "$.probe.error"
            "step_failure.$"        = "$.probe.step_failure"
            "pointers.$"            = "$.probe.pointers"
            "action.$"              = "$.action"
            "repo_name.$"           = "$.repo_name"
            "commit_hash.$"         = "$.commit_hash"
            "account_id.$"          = "$.account_id"
            "folder.$"              = "$.folder"
            "run_id.$"              = "$.run_id"
            "deadline_at.$"         = "$.deadline_at"
            "submitted_at.$"        = "$.probe.submitted_at"
            "rules_commit.$"        = "$.rules_commit"
            "rules_tree.$"          = "$.rules_tree"
            "step_index.$"          = "$.step_index"
            "pipeline_plan_focus.$" = "$.pipeline_plan_focus"
          },
          # Only an apply or destroy runs a plan that an earlier run saved.
          { for name, path in { "source_plan_run_id.$" = "$.source_plan_run_id" } : name => path if local.mutation_lane },
        )
        Retry = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "RecordWhyFolderStopped" }]
        Next  = "ResultReturned"
      }
      ResultReturned = {
        Type    = "Pass"
        Comment = "A stored result goes back to the parent workflow. It can be a failed one."
        End     = true
      }
    }
  })

  depends_on = [aws_iam_role_policy.sfn]
}
