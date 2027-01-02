# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
locals {
  read_outer_lane_actions = ["plan", "plan_destroy", "drift", "report"]

  read_outer_machine_suffix = {
    plan         = "plan"
    plan_destroy = "plan-destroy"
    drift        = "drift"
    report       = "report"
  }

  intent_request_machine_suffix = {
    apply   = "apply-request"
    destroy = "destroy-request"
  }

  github_pr_delivery_machine_name      = "${var.project_name}-github-pr"
  github_pr_delivery_step_function_arn = "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${local.github_pr_delivery_machine_name}"

  read_outer_step_function_arns = {
    for action, suffix in local.read_outer_machine_suffix :
    action => "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${var.project_name}-${suffix}"
  }

  intent_request_step_function_arns = {
    for action, suffix in local.intent_request_machine_suffix :
    action => "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${var.project_name}-${suffix}"
  }

  outer_render_pr_parameters = {
    defer_github_publication = true
    "webhook_info.$"         = "$.webhook_info"
    "settings.$"             = "$.settings"
    "action.$"               = "$.action"
    "run_id.$"               = "$.run_id"
    "deadline_at.$"          = "$.deadline_at"
    "notification_target.$"  = "$.notification_target"
    "steps.$"                = "$.steps"
    "step_count.$"           = "$.step_count"
    "outcomes.$"             = "$.outcomes"
    "skipped.$"              = "$.skipped"
    "no_op_reason.$"         = "$.no_op_reason"
    "folders.$"              = "$.folders"
    "all_flag.$"             = "$.all_flag"
    "affected_flag.$"        = "$.affected_flag"
    "pipeline_plan_focus.$"  = "$.pipeline_plan_focus"
    "execution_arn.$"        = "$$.Execution.Id"
  }

  outer_github_delivery_start_input = {
    publish_pending_github_pr = true
    "run_id.$"                = "$.run_id"
    "webhook_info.$"          = "$.webhook_info"
    "settings.$"              = "$.settings"
    "action.$"                = "$.action"
    "notification_target.$"   = "$.notification_target"
    "execution_arn.$"         = "$$.Execution.Id"
  }

  lambda_service_retry = [{
    ErrorEquals     = ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"]
    IntervalSeconds = 1
    MaxAttempts     = 3
    BackoffRate     = 2.0
  }]

  # How every parent run ends once its work is over. The work decides the color of the run.
  # The pull request comment never does.
  outer_ending_states = {
    RecordStoppedRun = {
      Type     = "Task"
      Comment  = "Saves why the run stopped, keeps finished folders and releases the locks."
      Resource = local.lambda_arns["render-pr"]
      Parameters = {
        record_stopped_run       = true
        defer_github_publication = true
        "state.$"                = "$"
        "execution_arn.$"        = "$$.Execution.Id"
      }
      ResultPath = "$.render_flags"
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "RecoverSavedResult" }]
      Next       = "IsDeliveryPending"
    }
    IsDeliveryPending = {
      Type = "Choice"
      Choices = [
        {
          And = [
            { Variable = "$.render_flags.pending_publication", IsPresent = true },
            { Variable = "$.render_flags.pending_publication", BooleanEquals = true },
          ]
          Next = "StartCommentDelivery"
        },
        {
          And = [
            { Variable = "$.render_flags.registry_only", IsPresent = true },
            { Variable = "$.render_flags.registry_only", BooleanEquals = true },
          ]
          Next = "DecideRunOutcome"
        },
      ]
      Default = "OutcomeUnavailable"
    }
    StartCommentDelivery = {
      Type     = "Task"
      Comment  = "Starts the workflow that posts the comment. It can be retried without repeating any command."
      Resource = "arn:aws:states:::states:startExecution"
      Parameters = {
        StateMachineArn = local.github_pr_delivery_step_function_arn
        "Name.$"        = "States.Format('pub-{}', $.run_id)"
        Input           = local.outer_github_delivery_start_input
      }
      ResultPath = null
      Retry = [
        { ErrorEquals = local.delivery_already_started_errors, MaxAttempts = 0 },
        {
          ErrorEquals     = ["States.ServiceException", "States.TaskFailed", "States.Timeout", "States.ThrottlingException", "States.SdkClientException"]
          IntervalSeconds = 2
          MaxAttempts     = 5
          BackoffRate     = 2.0
        },
      ]
      Catch = [
        { ErrorEquals = local.delivery_already_started_errors, ResultPath = null, Next = "DecideRunOutcome" },
        { ErrorEquals = ["States.ALL"], ResultPath = null, Next = "DeliveryStartFailed" },
      ]
      Next = "DecideRunOutcome"
    }
    DeliveryStartFailed = {
      Type      = "Fail"
      Comment   = "The commands are over. Only the start of the comment delivery was not confirmed."
      Error     = "GithubDeliveryStartFailed"
      CausePath = "States.Format('{} The delivery of its comment was not confirmed to start.', $.render_flags.outcome_cause)"
    }
    DecideRunOutcome = {
      Type    = "Choice"
      Comment = "Looks at the work only. A delivered comment never makes a failed run green."
      Choices = [
        {
          And = [
            { Variable = "$.render_flags.blocked", IsPresent = true },
            { Variable = "$.render_flags.blocked", BooleanEquals = true },
            { Variable = "$.render_flags.outcome_cause", IsPresent = true },
          ]
          Next = "Blocked"
        },
        {
          And = [
            { Variable = "$.render_flags.execution_failed", IsPresent = true },
            { Variable = "$.render_flags.execution_failed", BooleanEquals = true },
            { Variable = "$.render_flags.outcome_cause", IsPresent = true },
          ]
          Next = "RunFailed"
        },
        {
          And = [
            { Variable = "$.render_flags.execution_failed", IsPresent = true },
            { Variable = "$.render_flags.execution_failed", BooleanEquals = false },
            { Variable = "$.config_resolution_failed", IsPresent = false },
          ]
          Next = "Done"
        },
      ]
      Default = "OutcomeUnavailable"
    }
    Done = { Type = "Pass", End = true }
    Blocked = {
      Type      = "Fail"
      Comment   = "Another run holds a folder. Nothing failed here."
      Error     = "PipelineFailed"
      CausePath = "$.render_flags.outcome_cause"
    }
    RunFailed = {
      Type      = "Fail"
      Comment   = "A folder failed or its result is unknown. The cause names the first one."
      Error     = "PipelineFailed"
      CausePath = "$.render_flags.outcome_cause"
    }
    OutcomeUnavailable = {
      Type  = "Fail"
      Error = "OutcomeUnavailable"
      Cause = "The run ended without a readable outcome. Check its folders before you run it again."
    }
    RecoverSavedResult = {
      Type     = "Task"
      Comment  = "Looks for a result that was saved although its reply was lost. Never repeats a command."
      Resource = local.lambda_arns["render-pr"]
      Parameters = {
        recover_saved_result = true
        "state.$"            = "$"
      }
      ResultPath = "$.render_flags"
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteRecoveryFailed" }]
      Next       = "WasResultSaved"
    }
    NoteRecoveryFailed = {
      Type       = "Pass"
      Result     = { recovery = "uncertain", outcome_cause = "The run stopped while it saved its result." }
      ResultPath = "$.render_flags"
      Next       = "CloseRunAndUnlock"
    }
    WasResultSaved = {
      Type    = "Choice"
      Choices = [local.result_was_saved_choice]
      Default = "CloseRunAndUnlock"
    }
    CloseRunAndUnlock = {
      Type       = "Task"
      Resource   = local.lambda_arns["finalize-run"]
      ResultPath = null
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "CleanupFailed" }]
      Next       = "ResultUnavailable"
    }
    ResultUnavailable = {
      Type      = "Fail"
      Error     = "RenderPRFailed"
      CausePath = "States.Format('{} The result of this run could not be saved.', $.render_flags.outcome_cause)"
    }
    CleanupFailed = {
      Type      = "Fail"
      Error     = "FinalizeRunFailed"
      CausePath = "States.Format('{} The run could not be closed, so a folder can still be locked.', $.render_flags.outcome_cause)"
    }
  }

  # Step Functions reports a used execution name under the first name. The second is kept for older runs.
  delivery_already_started_errors = ["StepFunctions.ExecutionAlreadyExistsException", "States.ExecutionAlreadyExists"]

  result_was_saved_choice = {
    Variable     = "$.render_flags.recovery"
    StringEquals = "saved"
    Next         = "IsDeliveryPending"
  }

  save_result_states = {
    SaveResultAndUnlock = {
      Type       = "Task"
      Comment    = "Saves the outcome and the comment texts, then releases the locks. Posts nothing."
      Resource   = local.lambda_arns["render-pr"]
      Parameters = local.outer_render_pr_parameters
      ResultPath = "$.render_flags"
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteSaveFailed" }]
      Next       = "IsDeliveryPending"
    }
    NoteSaveFailed = {
      Type       = "Pass"
      Result     = { failed_step = "RenderPR", first_cause = "The run stopped while it saved its result." }
      ResultPath = "$.pipeline_failure"
      Next       = "RecoverSavedResult"
    }
  }

  resolve_folders_state = {
    Type     = "Task"
    Comment  = "Reads the folder settings, pins the work and locks every folder."
    Resource = local.lambda_arns["validate-and-resolve"]
    Catch = [
      { ErrorEquals = ["ConfigResolutionError"], ResultPath = null, Next = "KeepConfigError" },
      { ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteResolveFailed" },
    ]
    Next = "ShowProgressComment"
  }

  # A Catch cannot shape its input, so this task turns the failed resolution into a result to save.
  keep_config_error_state = {
    Type     = "Task"
    Resource = local.lambda_arns["render-pr"]
    Parameters = {
      normalize_config_error = true
      "state.$"              = "$"
    }
    Retry = local.lambda_service_retry
    Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteResolveFailed" }]
    Next  = "SaveResultAndUnlock"
  }

  note_resolve_failed_state = {
    Type = "Pass"
    Result = {
      failed_step = "ValidateAndResolve"
      first_cause = "The folders could not be resolved and locked. No folder was started."
    }
    ResultPath = "$.pipeline_failure"
    Next       = "RecordStoppedRun"
  }

  # The folder run returns a record. This task checks that the record belongs to this folder and attempt.
  keep_folder_result_parameters = {
    normalize_folder_outcome = true
    "state.$"                = "$"
  }

  read_outer_workflow_states = {
    ResolveFoldersAndLock = local.resolve_folders_state
    KeepConfigError       = local.keep_config_error_state
    NoteResolveFailed     = local.note_resolve_failed_state
    ShowProgressComment = {
      Type     = "Task"
      Comment  = "Shows the folders on the pull request. The run goes on when this fails."
      Resource = local.lambda_arns["render-pr"]
      Parameters = {
        placeholder             = true
        "webhook_info.$"        = "$.webhook_info"
        "settings.$"            = "$.settings"
        "action.$"              = "$.action"
        "run_id.$"              = "$.run_id"
        "notification_target.$" = "$.notification_target"
        "map_items.$"           = "$.map_items"
        "skipped.$"             = "$.skipped"
        "folders.$"             = "$.folders"
        "all_flag.$"            = "$.all_flag"
        "affected_flag.$"       = "$.affected_flag"
        "pipeline_plan_focus.$" = "$.pipeline_plan_focus"
        "execution_arn.$"       = "$$.Execution.Id"
        outcomes                = []
      }
      ResultPath = null
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "AnyFoldersToRun" }]
      Next       = "AnyFoldersToRun"
    }
    AnyFoldersToRun = {
      Type    = "Choice"
      Choices = [{ Variable = "$.map_items[0]", IsPresent = true, Next = "RunFoldersTogether" }]
      Default = "SaveResultAndUnlock"
    }
    RunFoldersTogether = {
      Type           = "Map"
      Comment        = "Runs the folders side by side. One failed folder does not stop the others."
      ItemsPath      = "$.map_items"
      MaxConcurrency = var.run_folder_max_concurrency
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
        "step_index.$"                 = "$$.Map.Item.Value.step_index"
        "rules_commit.$"               = "$.map_shared.rules_commit"
        "rules_tree.$"                 = "$.map_shared.rules_tree"
        "pipeline_plan_focus.$"        = "$$.Map.Item.Value.pipeline_plan_focus"
        "folder_config.$"              = "$$.Map.Item.Value.c"
        "execution_id.$"               = "$$.Map.Item.Value.e"
        "upstream_urls.$"              = "$.map_shared.upstream_urls"
        "repo_name.$"                  = "$.map_shared.repo_name"
        "git_url.$"                    = "$.map_shared.git_url"
        "commit_hash.$"                = "$.map_shared.commit_hash"
        "ssm_openci_tf_github_token.$" = "$.map_shared.ssm_openci_tf_github_token"
        "ssm_infracost_api_key.$"      = "$.map_shared.ssm_infracost_api_key"
      }
      Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteFoldersFailed" }]
      Iterator = {
        StartAt = "RunFolder"
        States = {
          RunFolder = {
            Type       = "Task"
            Comment    = "Green means that a result came back. The result itself can be a failed one."
            Resource   = "arn:aws:states:::states:startExecution.sync:2"
            Parameters = { "StateMachineArn" = var.run_folder_state_machine_arn, "Input.$" = "$" }
            ResultPath = "$.child_execution"
            Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "KeepFolderResult" }]
            Next       = "KeepFolderResult"
          }
          KeepFolderResult = {
            Type       = "Task"
            Resource   = local.lambda_arns["render-pr"]
            Parameters = local.keep_folder_result_parameters
            Retry      = local.lambda_service_retry
            Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "KeepUncheckedFolder" }]
            End        = true
          }
          KeepUncheckedFolder = {
            Type    = "Pass"
            Comment = "The result could not be checked. The other folders keep theirs."
            Parameters = {
              "folder.$"       = "$.folder"
              "account_id.$"   = "$.account_id"
              "execution_id.$" = "$.execution_id"
              "attempt.$"      = "$.attempt"
              "step_index.$"   = "$.step_index"
              status           = "infrastructure_error"
              succeeded        = false
              error            = "the folder result could not be checked"
            }
            End = true
          }
        }
      }
      Next = "SaveResultAndUnlock"
    }
    NoteFoldersFailed = {
      Type       = "Pass"
      Result     = { failed_step = "RunFolders", first_cause = "The folder loop stopped before it returned its results." }
      ResultPath = "$.pipeline_failure"
      Next       = "RecordStoppedRun"
    }
  }

  intent_request_workflow_states = {
    AskForApproval = {
      Type     = "Task"
      Comment  = "Checks the plan and asks for the approval. Changes nothing in the account."
      Resource = local.lambda_arns["intent-create"]
      Catch    = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NoteRequestFailed" }]
      Next     = "WasRequestAccepted"
    }
    WasRequestAccepted = {
      Type = "Choice"
      Choices = [
        {
          And = [
            { Variable = "$.intent_failed", IsPresent = true },
            { Variable = "$.intent_failed", BooleanEquals = true },
          ]
          Next = "RequestRefused"
        },
        {
          And = [
            { Variable = "$.intent_created", IsPresent = true },
            { Variable = "$.intent_created", BooleanEquals = true },
          ]
          Next = "Done"
        },
      ]
      Default = "NoteRequestFailed"
    }
    RequestRefused = {
      Type  = "Fail"
      Error = "IntentFailed"
      Cause = "The request was refused. The run has the recorded reason. Nothing was changed."
    }
    NoteRequestFailed = {
      Type       = "Pass"
      Result     = { failed_step = "CreateIntent", first_cause = "The approval request was not confirmed. Nothing was changed." }
      ResultPath = "$.pipeline_failure"
      Next       = "RecordStoppedRun"
    }
  }
}
