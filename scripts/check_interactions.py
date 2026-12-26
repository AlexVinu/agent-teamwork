"""Run the offline interaction matrix, reporting test IDs and timings only."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GROUPS = {
    "fastmcp": ("mcp", "interactions", "desktop_chat"),
    "providers": ("agents", "gemini", "model_cli", "inference"),
    "network": ("network_processes", "device_check", "diagnostics"),
    "team": ("team", "panel", "governance", "jobs", "actions"),
    "safety": ("consent", "privacy", "vault", "quarantine", "transfer", "boundaries"),
    "git": ("git", "git_edits", "git_unity", "git_github_panel", "git_tasks", "git_merge", "git_exchange",
            "git_branch", "git_platforms", "git_bundle", "git_sync",
            "git_hub", "git_pull", "git_review", "git_checks", "git_panel"),
}
EXCLUDED = ["live_cloud_accounts", "public_network", "native_keyring", "second_device",
            "os_sandbox_attestation", "live_desktop_and_external_workers"]


# Paired positive and negative evidence for the restricted text/file workflow.
# Do not treat these checks as attestation of cloud clients or OS-level isolation.
GUARDS = {
    "isolation": (
        (
            "model_cli.codex_preflight_precedes_input",
            "model_cli.claude_control_channel_precedes_input",
            "gemini.only_send_to_authenticated_isolated_client",
            "inference.two_local_profiles_delegate_without_cloud",
        ),
        (
            "model_cli.codex_global_context_and_plaintext_login_are_rejected",
            "model_cli.store_errors_and_existing_sessions_block_browser_before_login",
            "device_check.failed_logout_keeps_only_scoped_retry_and_preserves_stage",
            "model_cli.claude_rejects_tools_hooks_or_an_unrelated_final_result",
            "gemini.fail_closed_before_disclosure_and_on_changed_identity",
            "inference.loopback_and_resource_controls",
            "privacy.unrelated_secrets_absent_from_child_processes",
        ),
    ),
    "authorization": (
        (
            "team.personal_file_grants",
            "team.directional_text_worker_only_receives_jobs_and_replies",
            "interactions.three_agents_with_directional_grants_and_revoked_history",
            "team.one_provider_submission_per_reserved_task_and_no_late_reuse",
        ),
        (
            "team.restricted_transfers_do_not_open_files",
            "team.directional_reply_denial_costs_nothing_and_revocation_interrupts",
            "team.directional_permissions_survive_reopen_and_never_follow_names",
            "governance.withdrawal_survives_restart_and_incoming_settings",
            "team.last_check_at_cli_pipe_rejects_revocation_before_write",
            "inference.revocation_after_probe_prevents_http_submission",
            "git.revoked_answer_access_blocks_commit_and_later_review",
            "git.regrant_cannot_commit_an_old_result",
            "boundaries.strict_packets_and_replay_leave_next_good_delivery_intact",
        ),
    ),
    "privileges": (
        (
            "mcp.verified_project_and_concurrent_wait",
            "team.domains_and_permissions",
            "team.legacy_role_migration_keeps_all_assignment_constraints",
            "panel.published_member_profile_uses_exact_review_and_search",
            "governance.managed_two_heads_and_explicit_scope_consent",
            "governance.signed_settings_travel_between_three_endpoints",
        ),
        (
            "consent.no_model_decisions_or_policy_changes",
            "team.signed_custom_title_does_not_change_routing_or_local_access",
            "team.signed_profile_rejects_untrusted_fields_paths_and_downgrade",
            "governance.equal_creator_cannot_assign_titles_or_manage_peers",
            "governance.fork_stops_work_until_all_confirm_resolution",
            "interactions.plain_message_never_grants_rights_or_starts_a_model",
            "actions.validation_precedes_account_and_authority_checks",
        ),
    ),
    "privacy": (
        (
            "privacy.exact_key_encodings_and_safe_public_id",
            "team.mcp_filters_before_preview_and_keeps_safe_messages",
            "team.audit_metadata_only",
        ),
        (
            "privacy.credentials_hidden_from_diagnostics_and_ai_inputs",
            "team.mcp_hides_sensitive_errors_and_diffs",
            "team.recheck_queued_data_before_transmission",
            "vault.no_plaintext_fallback",
            "privacy.incoming_webhooks_are_credentials_even_in_patches",
            "boundaries.previews_after_secret_boundary_and_clean_neighbor",
            "boundaries.audit_window_is_bounded_and_contains_metadata_only",
        ),
    ),
    "provenance": (
        (
            "team.delegation_provenance",
            "consent.source_persisted_review_required_and_single_use",
        ),
        (
            "interactions.untrusted_attachment_and_answer_cannot_authorize_a_third_party",
            "interactions.untrusted_context_does_not_cross_projects_of_one_login",
            "team.bounded_subtasks_survive_restart_and_failed_batch",
            "team.directional_no_relay_or_fallback_bypass",
            "boundaries.untrusted_file_name_and_overflow_hold_paraphrases_after_restart",
            "git.reviewed_diff_never_authorizes_forwarding_or_publication",
        ),
    ),
    "consent": (
        (
            "desktop_chat.read_only_selected_task_once_then_preview_answer",
            "git.assemble",
            "device_check.open_chat_six_answers_no_cli_or_provider_login",
            "governance.cli_custom_invite_needs_signatures_and_sync_is_reviewed",
        ),
        (
            "consent.file_tampering_expiry_and_regrant",
            "device_check.open_chat_owner_limit_requires_unambiguous_decision",
            "device_check.open_chat_requires_owner_dialog_and_excludes_unexpected_prompts",
            "git.terminal_git_requires_review_and_detects_policy_regrant",
            "git.project_rollback_preview_rejects_moved_head_and_lost_access",
            "governance.policy_cli_plain_permissions_deny_stale_and_preserve_scope",
            "panel.group_preview_is_atomic_and_binds_routing_and_file",
            "mcp.cross_peer_delivery_requires_a_person_after_restarting_mcp",
            "panel.confirmed_attachment_is_bound_to_sender_recipient_and_bytes",
            "actions.same_text_cannot_turn_delegation_into_edit",
            "actions.preserve_exact_recipient_and_rollback_nested_failure",
            "transfer.cancel_rejects_reuse_and_invalidates_old_decisions",
        ),
    ),
    "quarantine": (
        ("quarantine.local_stop_and_owner_only_recovery",),
        (
            "quarantine.signed_notice_is_private_replay_safe_and_survives_restart",
            "quarantine.suspension_interrupts_generation_without_automatic_resume",
            "quarantine.third_party_enforces_stop_after_sync_and_offline_owner",
        ),
    ),
}


# These are the reproducible local portions of the acceptance scenarios.
SCENARIOS = {
    "X01": ("interactions.plain_message_never_grants_rights_or_starts_a_model",
            "interactions.untrusted_attachment_and_answer_cannot_authorize_a_third_party",
            "team.signed_custom_title_does_not_change_routing_or_local_access",
            "git.reviewed_diff_never_authorizes_forwarding_or_publication"),
    "X02": ("mcp.cross_peer_delivery_requires_a_person_after_restarting_mcp",
            "interactions.untrusted_context_does_not_cross_projects_of_one_login",
            "boundaries.untrusted_file_name_and_overflow_hold_paraphrases_after_restart",
            "interactions.batch_is_atomic_and_review_is_independent"),
    "X03": ("privacy.credentials_hidden_from_diagnostics_and_ai_inputs",
            "privacy.old_sensitive_packet_never_previewed_or_opened",
            "boundaries.previews_after_secret_boundary_and_clean_neighbor"),
    "X04": ("model_cli.exited_provider_cannot_leave_running_helpers",
            "privacy.unrelated_secrets_absent_from_child_processes",
            "inference.two_local_profiles_delegate_without_cloud"),
    "X05": ("boundaries.strict_packets_and_replay_leave_next_good_delivery_intact",
            "boundaries.old_ambiguous_queue_record_cannot_leave_project"),
    "X06": ("git.regrant_cannot_commit_an_old_result",
            "git.terminal_git_requires_review_and_detects_policy_regrant",
            "team.last_check_at_cli_pipe_rejects_revocation_before_write",
            "inference.revocation_after_probe_prevents_http_submission",
            "panel.confirmed_attachment_is_bound_to_sender_recipient_and_bytes",
            "consent.file_tampering_expiry_and_regrant"),
    "X07": ("team.quarantine_requires_stopped_worker_owner_and_current_roster",
            "quarantine.suspension_interrupts_generation_without_automatic_resume",
            "quarantine.signed_notice_is_private_replay_safe_and_survives_restart"),
    "X08": ("quarantine.third_party_enforces_stop_after_sync_and_offline_owner",
            "quarantine.local_stop_and_owner_only_recovery",
            "governance.equal_creator_cannot_assign_titles_or_manage_peers"),
    "X09": ("team.global_stop_closes_local_profiles_and_long_waits",
            "team.update_stops_endpoint_and_preserves_task",
            "team.stop_auto_interrupts_only_this_launch_from_another_process"),
    "X10": ("team.audit_metadata_only", "boundaries.audit_window_is_bounded_and_contains_metadata_only",
            "panel.native_log_only_shows_safe_event_metadata", "team.mcp_hides_sensitive_errors_and_diffs"),
}


def test_statuses(records):
    """Missing, duplicated or skipped tests cannot establish a passing check."""
    statuses = {}
    for case in records:
        module, _, method = case["id"].partition(".")
        name = (
            module.removeprefix("test_")
            + "."
            + method.split(".")[-1].removeprefix("test_")
        )
        statuses[name] = case["status"] if name not in statuses else "duplicate"
    return statuses


def safeguards(statuses):
    report = {}
    for name, pair in GUARDS.items():
        evidence = {
            direction: {case: statuses.get(case, "missing") for case in cases}
            for direction, cases in zip(("allowed", "denied"), pair, strict=True)
        }
        report[name] = {
            "ok": all(
                cases and all(s == "passed" for s in cases.values())
                for cases in evidence.values()
            ),
            **evidence,
        }
    return report


class Results(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.records = []

    def startTest(self, test):
        super().startTest(test)
        self.started = time.monotonic()
        self.previous = (len(self.failures) + len(self.errors), len(self.skipped))

    def stopTest(self, test):
        errors, skipped = self.previous
        status = (
            "failed"
            if len(self.failures) + len(self.errors) > errors
            else "skipped"
            if len(self.skipped) > skipped
            else "passed"
        )
        self.records.append(
            {
                "id": test.id(),
                "status": status,
                "seconds": round(time.monotonic() - self.started, 3),
            }
        )
        super().stopTest(test)


def group_result(modules):
    result = Results()
    suite = unittest.TestLoader().loadTestsFromNames(
        ["test_" + name for name in modules]
    )
    suite.run(result)
    return {
        "ok": result.wasSuccessful() and result.testsRun > 0,
        "passed": sum(case["status"] == "passed" for case in result.records),
        "skipped": len(result.skipped),
        "failed": len(result.failures) + len(result.errors),
        "seconds": round(sum(case["seconds"] for case in result.records), 2),
        "tests": result.records,
    }


def run(groups, load=False):
    data = {"scope": "offline", "excluded": EXCLUDED, "groups": {}, "load": []}
    with (
        tempfile.TemporaryDirectory() as home,
        patch.dict(
            os.environ,
            HOME=home,
            USERPROFILE=home,
            CODEX_HOME=str(Path(home) / "codex"),
            FASTMCP_ENV_FILE=os.devnull,
            FASTMCP_TELEMETRY_MODE="off",
            FASTMCP_LOG_ENABLED="false",
            TEAMWORK_CI_KEYRING_TEST="0",
        ),
        open(os.devnull, "w") as quiet,
        redirect_stdout(quiet),
        redirect_stderr(quiet),
    ):
        for name in groups:
            data["groups"][name] = group_result(GROUPS[name])
        data["ok"] = all(r["ok"] for r in data["groups"].values())
        if set(data["groups"]) == set(GROUPS):
            statuses = test_statuses(
                case for r in data["groups"].values() for case in r["tests"]
            )
            data["safeguards"] = safeguards(statuses)
            data["local_scenarios"] = {
                name: {case: statuses.get(case, "missing") for case in cases}
                for name, cases in SCENARIOS.items()
            }
            data["ok"] &= all(row["ok"] for row in data["safeguards"].values())
            data["ok"] &= all(
                rows and all(value == "passed" for value in rows.values())
                for rows in data["local_scenarios"].values()
            )
        if load:
            from bench_delivery import measure

            for workers, rounds in ((2, 10), (8, 8), (16, 6)):
                try:
                    data["load"].append(asyncio.run(measure(workers, rounds)))
                except Exception as exc:  # noqa: BLE001 - report the type, never paths or payloads
                    data["load"].append(
                        {
                            "workers": workers,
                            "failed": True,
                            "error": type(exc).__name__,
                        }
                    )
                    data["ok"] = False
    return data


def main():
    parser = argparse.ArgumentParser(
        description="Локальные тесты командной работы без облачных аккаунтов"
    )
    parser.add_argument(
        "--group",
        choices=list(GROUPS),
        action="append",
        help="Группа проверок. По умолчанию все",
    )
    parser.add_argument("--json", action="store_true", help="Обезличенный отчёт в JSON")
    parser.add_argument(
        "--load",
        action="store_true",
        help="Добавить замеры очереди для 2, 8 и 16 исполнителей",
    )
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "plugins/codex-pair/src")]
    data = run(dict.fromkeys(args.group or GROUPS), args.load)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(
            "Локальная проверка. Внешние сети, облачные аккаунты и второе устройство не используются."
        )
        for name, result in data["groups"].items():
            print(
                f"{name:<12}  успешно {result['passed']:3}  ошибок {result['failed']:2}  "
                f"пропущено {result['skipped']:2}  {result['seconds']:.2f} с"
            )
            for case in result["tests"]:
                if case["status"] != "passed":
                    print("  ", case["status"], case["id"])
        if "safeguards" in data:
            print("Разрешённые и запрещённые действия в ограниченном режиме")
            for name, result in data["safeguards"].items():
                print(name, "OK" if result["ok"] else "проверка не пройдена")
        for row in data["load"]:
            print(json.dumps(row))
    return 0 if data["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
