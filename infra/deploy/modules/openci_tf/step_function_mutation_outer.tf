# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
locals {
  # Apply and destroy share one graph. Their names, folder workflows, roles and log groups stay apart.
  mutation_outer_lanes = {
    apply = {
      check_action     = "IsThisAnApply"
      folder_loop      = "ApplyFoldersInOrder"
      folder_task      = "ApplyFolder"
      confirm_stage    = "ConfirmApplyIntent"
      folder_workflow  = var.run_folder_apply_state_machine_arn
      wrong_action     = "This workflow runs a confirmed apply only. Nothing was started."
      approval_refused = "The apply was refused. The run has the recorded reason. Nothing was changed."
    }
    destroy = {
      check_action     = "IsThisADestroy"
      folder_loop      = "DestroyFoldersInOrder"
      folder_task      = "DestroyFolder"
      confirm_stage    = "ConfirmDestroyIntent"
      folder_workflow  = var.run_folder_destroy_state_machine_arn
      wrong_action     = "This workflow runs a confirmed destroy only. Nothing was started."
      approval_refused = "The destroy was refused. The run has the recorded reason. Nothing was changed."
    }
  }

  mutation_outer_render_pr_parameters = merge(
    local.outer_render_pr_parameters,
    {
      "requested_comment_id.$"   = "$.requested_comment_id"
      "requested_comment_body.$" = "$.requested_comment_body"
      "intent_comment_id.$"      = "$.intent_comment_id"
      "consumed_confirm_token.$" = "$.consumed_confirm_token"
    },
  )

  # A lost result of an apply or destroy is also told on the pull request.
  mutation_outer_ending_states = merge(local.outer_ending_states, {
    SaveResultAndUnlock = merge(local.save_result_states.SaveResultAndUnlock, {
      Parameters = local.mutation_outer_render_pr_parameters
    })
    NoteSaveFailed = local.save_result_states.NoteSaveFailed
    WasResultSaved = {
      Type = "Choice"
      Choices = [
        local.result_was_saved_choice,
        { Variable = "$.render_flags.recovery", StringEquals = "absent", Next = "WarnResultNotSaved" },
      ]
      Default = "CloseRunAndUnlock"
    }
    WarnResultNotSaved = {
      Type     = "Task"
      Resource = local.lambda_arns["render-pr"]
      Parameters = {
        record_stopped_run = true
        "state.$"          = "$"
        "execution_arn.$"  = "$$.Execution.Id"
      }
      ResultPath = null
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "CloseRunAndUnlock" }]
      Next       = "CloseRunAndUnlock"
    }
  })

  mutation_outer_definitions = {
    for action, lane in local.mutation_outer_lanes : action => {
      StartAt = lane.check_action
      States = merge(local.mutation_outer_ending_states, {
        (lane.check_action) = {
          Type = "Choice"
          Choices = [{
            And = [
              { Variable = "$.intent_confirm", IsPresent = true },
              { Variable = "$.intent_confirm", BooleanEquals = true },
              { Variable = "$.action", IsPresent = true },
              { Variable = "$.action", StringEquals = action },
            ]
            Next = "ConfirmApproval"
          }]
          Default = "NoteWrongAction"
        }
        ConfirmApproval = {
          Type     = "Task"
          Comment  = "Uses the approval once and checks that its plan is still the one to run."
          Resource = local.lambda_arns["intent-confirm"]
          Catch    = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteConfirmFailed" }]
          Next     = "WasApprovalAccepted"
        }
        WasApprovalAccepted = {
          Type = "Choice"
          Choices = [
            {
              And = [
                { Variable = "$.intent_failed", IsPresent = true },
                { Variable = "$.intent_failed", BooleanEquals = true },
              ]
              Next = "ApprovalRefused"
            },
            {
              And = [
                { Variable = "$.intent_confirmed", IsPresent = true },
                { Variable = "$.intent_confirmed", BooleanEquals = true },
              ]
              Next = "ResolveFoldersAndLock"
            },
          ]
          Default = "NoteConfirmFailed"
        }
        ApprovalRefused       = { Type = "Fail", Error = "IntentFailed", Cause = lane.approval_refused }
        ResolveFoldersAndLock = local.resolve_folders_state
        KeepConfigError       = local.keep_config_error_state
        NoteResolveFailed     = local.note_resolve_failed_state
        ShowProgressComment = {
          Type     = "Task"
          Comment  = "Shows the folders on the pull request. The run goes on when this fails."
          Resource = local.lambda_arns["render-pr"]
          Parameters = {
            placeholder                = true
            "webhook_info.$"           = "$.webhook_info"
            "settings.$"               = "$.settings"
            "action.$"                 = "$.action"
            "run_id.$"                 = "$.run_id"
            "notification_target.$"    = "$.notification_target"
            "map_items.$"              = "$.map_items"
            "skipped.$"                = "$.skipped"
            "folders.$"                = "$.folders"
            "all_flag.$"               = "$.all_flag"
            "affected_flag.$"          = "$.affected_flag"
            "requested_comment_id.$"   = "$.requested_comment_id"
            "requested_comment_body.$" = "$.requested_comment_body"
            "intent_comment_id.$"      = "$.intent_comment_id"
            "consumed_confirm_token.$" = "$.consumed_confirm_token"
            "execution_arn.$"          = "$$.Execution.Id"
            outcomes                   = []
          }
          ResultPath = null
          Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = lane.folder_loop }]
          Next       = lane.folder_loop
        }
        (lane.folder_loop) = {
          Type           = "Map"
          Comment        = "Runs one folder at a time. The first folder without a confirmed success stops the rest."
          ItemsPath      = "$.map_items"
          MaxConcurrency = 1
          ResultPath     = "$.outcomes"
          ItemSelector = {
            "run_id.$"                     = "$$.Map.Item.Value.run_id"
            "folder.$"                     = "$$.Map.Item.Value.folder"
            "account_id.$"                 = "$$.Map.Item.Value.account_id"
            "account_binding.$"            = "$$.Map.Item.Value.b"
            "action.$"                     = "$$.Map.Item.Value.action"
            "attempt.$"                    = "$$.Map.Item.Value.attempt"
            "budget.$"                     = "$$.Map.Item.Value.budget"
            "deadline_at.$"                = "$$.Map.Item.Value.deadline_at"
            "step_index.$"                 = "$.step_index"
            "pipeline_plan_focus.$"        = "$$.Map.Item.Value.pipeline_plan_focus"
            "folder_config.$"              = "$$.Map.Item.Value.c"
            "execution_id.$"               = "$$.Map.Item.Value.e"
            "folder_pin.$"                 = "$$.Map.Item.Value.folder_pin"
            "source_plan_run_id.$"         = "$$.Map.Item.Value.source_plan_run_id"
            "grace_seconds.$"              = "$$.Map.Item.Value.grace_seconds"
            "command_context.$"            = "$$.Map.Item.Value.command_context"
            "run_folders.$"                = "$.folders"
            "upstream_urls.$"              = "$.map_shared.upstream_urls"
            "repo_name.$"                  = "$.map_shared.repo_name"
            "git_url.$"                    = "$.map_shared.git_url"
            "commit_hash.$"                = "$.map_shared.commit_hash"
            "ssm_openci_tf_github_token.$" = "$.map_shared.ssm_openci_tf_github_token"
            "ssm_infracost_api_key.$"      = "$.map_shared.ssm_infracost_api_key"
            "rules_commit.$"               = "$.map_shared.rules_commit"
            "rules_tree.$"                 = "$.map_shared.rules_tree"
          }
          Catch = [
            { ErrorEquals = ["FolderExecutionFailed", "FolderResultNotConfirmed"], ResultPath = "$.pipeline_failure", Next = "NoteWhichFolderStopped" },
            { ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteFoldersFailed" },
          ]
          Iterator = {
            StartAt = "TimeToCancel"
            States = {
              TimeToCancel = {
                Type        = "Wait"
                Comment     = "Nothing of this folder has started. Stop the run here to keep it that way."
                SecondsPath = "$.grace_seconds"
                Next        = lane.folder_task
              }
              (lane.folder_task) = {
                Type       = "Task"
                Comment    = "Green means that a result came back. The result itself can be a failed one."
                Resource   = "arn:aws:states:::states:startExecution.sync:2"
                Parameters = { "StateMachineArn" = lane.folder_workflow, "Input.$" = "$" }
                ResultPath = "$.child_execution"
                Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "KeepFolderResult" }]
                Next       = "KeepFolderResult"
              }
              KeepFolderResult = {
                Type       = "Task"
                Comment    = "Checks the returned result against the saved evidence of this run, folder, account and plan."
                Resource   = local.lambda_arns["render-pr"]
                Parameters = local.keep_folder_result_parameters
                ResultPath = "$.kept"
                Retry      = local.lambda_service_retry
                Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FolderResultNotConfirmed" }]
                Next       = "DidFolderSucceed"
              }
              DidFolderSucceed = {
                Type = "Choice"
                Choices = [
                  {
                    And = [
                      { Variable = "$.kept.status", IsPresent = false },
                      { Variable = "$.kept.output.succeeded", IsPresent = true },
                      { Variable = "$.kept.output.succeeded", BooleanEquals = true },
                      { Variable = "$.kept.output.exec_id", IsPresent = true },
                      { Variable = "$.kept.output.exec_id", StringEqualsPath = "$.kept.execution_id" },
                      { Variable = "$.kept.folder", StringEqualsPath = "$.folder" },
                      { Variable = "$.kept.account_id", StringEqualsPath = "$.account_id" },
                    ]
                    Next = "FolderFinished"
                  },
                  { Variable = "$.kept.stop_reason", IsPresent = true, Next = "StopAtThisFolder" },
                ]
                Default = "FolderResultNotConfirmed"
              }
              FolderFinished = { Type = "Pass", OutputPath = "$.kept", End = true }
              StopAtThisFolder = {
                Type      = "Fail"
                Comment   = "No later folder starts."
                Error     = "FolderExecutionFailed"
                CausePath = "States.Format('Stopped at folder {}: {}.', $.folder, $.kept.stop_reason)"
              }
              FolderResultNotConfirmed = {
                Type      = "Fail"
                Comment   = "No later folder starts. This folder can have succeeded."
                Error     = "FolderResultNotConfirmed"
                CausePath = "States.Format('Stopped at folder {}: its result could not be checked.', $.folder)"
              }
            }
          }
          Next = "SaveResultAndUnlock"
        }
        NoteWrongAction = {
          Type       = "Pass"
          Result     = { failed_step = "RouteAction", first_cause = lane.wrong_action }
          ResultPath = "$.pipeline_failure"
          Next       = "RecordStoppedRun"
        }
        NoteConfirmFailed = {
          Type       = "Pass"
          Result     = { failed_step = lane.confirm_stage, first_cause = "The approval could not be confirmed. No folder was started." }
          ResultPath = "$.pipeline_failure"
          Next       = "RecordStoppedRun"
        }
        NoteWhichFolderStopped = {
          Type = "Pass"
          Parameters = {
            failed_step     = "RunFoldersSequential"
            "first_cause.$" = "$.pipeline_failure.Cause"
          }
          ResultPath = "$.pipeline_failure"
          Next       = "RecordStoppedRun"
        }
        NoteFoldersFailed = {
          Type       = "Pass"
          Result     = { failed_step = "RunFoldersSequential", first_cause = "The folder loop stopped before it returned its results." }
          ResultPath = "$.pipeline_failure"
          Next       = "RecordStoppedRun"
        }
      })
    }
  }
}

resource "aws_iam_role" "stepfunction_apply" {
  name = "${var.project_name}-stepfunction-apply-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "states.amazonaws.com" }
    }]
  })
  tags = var.tags
}

resource "aws_iam_role" "stepfunction_destroy" {
  name = "${var.project_name}-stepfunction-destroy-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "states.amazonaws.com" }
    }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy" "stepfunction_apply" {
  name = "${var.project_name}-stepfunction-apply-policy"
  role = aws_iam_role.stepfunction_apply.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = values(local.lambda_arns) },
      { Effect = "Allow", Action = ["states:StartExecution"], Resource = [var.run_folder_apply_state_machine_arn, local.github_pr_delivery_step_function_arn] },
      { Effect = "Allow", Action = ["states:DescribeExecution", "states:StopExecution"], Resource = "arn:aws:states:*:*:execution:${element(split(":", var.run_folder_apply_state_machine_arn), 6)}:*" },
      { Effect = "Allow", Action = ["events:PutTargets", "events:PutRule", "events:DescribeRule"], Resource = "arn:aws:events:*:*:rule/StepFunctionsGetEventsForStepFunctionsExecutionRule" },
      { Effect = "Allow", Action = ["logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery", "logs:ListLogDeliveries", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:DescribeLogGroups"], Resource = "*" },
    ]
  })
}

resource "aws_iam_role_policy" "stepfunction_destroy" {
  name = "${var.project_name}-stepfunction-destroy-policy"
  role = aws_iam_role.stepfunction_destroy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = values(local.lambda_arns) },
      { Effect = "Allow", Action = ["states:StartExecution"], Resource = [var.run_folder_destroy_state_machine_arn, local.github_pr_delivery_step_function_arn] },
      { Effect = "Allow", Action = ["states:DescribeExecution", "states:StopExecution"], Resource = "arn:aws:states:*:*:execution:${element(split(":", var.run_folder_destroy_state_machine_arn), 6)}:*" },
      { Effect = "Allow", Action = ["events:PutTargets", "events:PutRule", "events:DescribeRule"], Resource = "arn:aws:events:*:*:rule/StepFunctionsGetEventsForStepFunctionsExecutionRule" },
      { Effect = "Allow", Action = ["logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery", "logs:ListLogDeliveries", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:DescribeLogGroups"], Resource = "*" },
    ]
  })
}

resource "aws_cloudwatch_log_group" "step_function_apply" {
  name              = "/aws/vendedlogs/states/${var.project_name}-apply"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "step_function_destroy" {
  name              = "/aws/vendedlogs/states/${var.project_name}-destroy"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_sfn_state_machine" "openci_tf_apply" {
  name       = "${var.project_name}-apply"
  role_arn   = aws_iam_role.stepfunction_apply.arn
  definition = jsonencode(local.mutation_outer_definitions["apply"])
  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.step_function_apply.arn}:*"
    level                  = "ERROR"
    include_execution_data = false
  }
  tags = merge(var.tags, { Name = "${var.project_name}-apply" })
}

resource "aws_sfn_state_machine" "openci_tf_destroy" {
  name       = "${var.project_name}-destroy"
  role_arn   = aws_iam_role.stepfunction_destroy.arn
  definition = jsonencode(local.mutation_outer_definitions["destroy"])
  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.step_function_destroy.arn}:*"
    level                  = "ERROR"
    include_execution_data = false
  }
  tags = merge(var.tags, { Name = "${var.project_name}-destroy" })
}
