"""Conservative checks for the exact staged release, without printing matches."""

import base64
import hashlib
import json
import re
import runpy
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "plugins/codex-pair/"
EXPECTED = {
    PLUGIN + "src/codex_pair/model_cli.py",
    PLUGIN + "src/codex_pair/blender_assets.py",
    PLUGIN + "src/codex_pair/ui_pages.py",
    PLUGIN + "src/codex_pair/ui_chat.py",
    PLUGIN + "src/codex_pair/ui_shell.py",
    PLUGIN + "src/codex_pair/blender_git.py",
    PLUGIN + "src/codex_pair/blender_panel.py",
    PLUGIN + "src/codex_pair/blender_process.py",
    PLUGIN + "src/codex_pair/blender_scene.py",
    PLUGIN + "src/codex_pair/blender_spec.py",
    "tests/test_blender.py",
    "tests/smoke_onboarding.py",
    PLUGIN + "src/codex_pair/terminal.py",
    PLUGIN + "src/codex_pair/codex_profile.py",
    PLUGIN + "src/codex_pair/device_check.py",
    PLUGIN + "src/codex_pair/diagnostics.py",
    PLUGIN + "src/codex_pair/jobs.py",
    PLUGIN + "src/codex_pair/screens.py",
    PLUGIN + "src/codex_pair/code_trial.py",
    "tests/test_device_check.py",
    "tests/test_diagnostics.py",
    "tests/test_jobs.py",
    "tests/test_actions.py",
    "tests/check_translations.py",
    "tests/check_git_privacy.py",
    "tests/test_boundaries.py",
    "tests/check_properties.py",
    "tests/requirements-properties.txt",
    "tests/codex_loopback.py",
    "tests/device_cli.py",
    "tests/headless_clients.py",
    "tests/provider_loopback.py",
    "tests/test_interactions.py",
    "tests/bench_delivery.py",
    "scripts/check_interactions.py",
    PLUGIN + "src/codex_pair/quarantine.py",
    "tests/test_quarantine.py",
    "tests/test_governance.py",
    PLUGIN + "src/codex_pair/project_roster.py",
    PLUGIN + "src/codex_pair/project_leadership.py",
    PLUGIN + "src/codex_pair/project_profiles.py",
    PLUGIN + "src/codex_pair/project_revisions.py",
    PLUGIN + "src/codex_pair/project_removal.py",
    "tests/test_project_removal.py",
    PLUGIN + "src/codex_pair/profile_dialogs.py",
    "tests/test_project_profiles.py",
    "tests/test_project_leadership.py",
    PLUGIN + "src/codex_pair/project_resolution.py",
    PLUGIN + "src/codex_pair/project_join.py",
    PLUGIN + "src/codex_pair/project_connection.py",
    PLUGIN + "src/codex_pair/project_terminal.py",
    "tests/test_project_terminal.py",
    "tests/test_project_connection.py",
    PLUGIN + "src/codex_pair/project_dialogs.py",
    "tests/test_project_join.py",
    "tests/test_model_cli.py",
    "tests/check_clients.py",
    PLUGIN + "src/codex_pair/consent.py",
    "tests/test_consent.py",
    "tests/network_acceptance.py",
    "tests/project_network.py",
    "tests/git_network.py",
    PLUGIN + "src/codex_pair/cli_process.py",
    PLUGIN + "src/codex_pair/submission.py",
    PLUGIN + "src/codex_pair/activity.py",
    PLUGIN + "src/codex_pair/gemini.py",
    "tests/test_gemini.py",
    PLUGIN + "src/codex_pair/reassignment.py",
    PLUGIN + "src/codex_pair/resources.py",
    "tests/test_network_processes.py",
    PLUGIN + "src/codex_pair/synchronization.py",
    PLUGIN + "src/codex_pair/transfer.py",
    "tests/test_transfer.py",
    PLUGIN + "src/codex_pair/language.py",
    PLUGIN + "src/codex_pair/appearance.py",
    "tests/test_appearance.py",
    PLUGIN + "src/codex_pair/controls.py",
    PLUGIN + "src/codex_pair/permissions.py",
    PLUGIN + "src/codex_pair/contact_access.py",
    "tests/test_contact_access.py",
    PLUGIN + "src/codex_pair/planning.py",
    "scripts/removal.py",
    "tests/test_removal.py",
    PLUGIN + "src/codex_pair/privacy.py",
    "tests/test_privacy.py",
    PLUGIN + "src/codex_pair/vault.py",
    "tests/fake_vault.py",
    "tests/test_vault.py",
    PLUGIN + "src/codex_pair/mcp_server.py",
    PLUGIN + "src/codex_pair/desktop_chat.py",
    PLUGIN + "src/codex_pair/desktop_export.py",
    "tests/test_desktop_chat.py",
    "tests/test_mcp.py",
    PLUGIN + "src/codex_pair/invites.py",
    PLUGIN + "src/codex_pair/inference.py",
    "tests/test_inference.py",
    PLUGIN + "src/codex_pair/maintenance.py",
    PLUGIN + "src/codex_pair/update.py",
    PLUGIN + "src/codex_pair/codex_refresh.py",
    "tests/test_codex_refresh.py",
    "tests/installed_projects.py",
    "tests/test_update.py",
    "tests/test_update_state.py",
    PLUGIN + "src/codex_pair/catalog.py",
    "tests/test_catalog.py",
    "scripts/sign_update.py",
    PLUGIN + "src/codex_pair/presets.py",
    PLUGIN + "src/codex_pair/roles.py",
    PLUGIN + "src/codex_pair/governance.py",
    PLUGIN + "src/codex_pair/settings.py",
    PLUGIN + "src/codex_pair/team_controls.py",
    PLUGIN + "src/codex_pair/member_editor.py",
    PLUGIN + "src/codex_pair/directory.py",
    "tests/smoke_desktop.py",
    "scripts/graphical.py",
    PLUGIN + "src/codex_pair/desktop.py",
    "docs/network-test.md",
    "docs/tester.md",
    "docs/README.en.md",
    "docs/development.md",
    "docs/license-audit.md",
    "docs/queue.md",
    PLUGIN + "src/codex_pair/discovery.py",
    ".github/workflows/native.yml",
    "tests/test_workflow.py",
    "Install.cmd",
    "Teamwork.cmd",
    "pair.cmd",
    "scripts/intel.py",
    PLUGIN + "src/codex_pair/native.py",
    ".gitignore",
    "AGENTS.md",
    ".gitattributes",
    ".claude-plugin/marketplace.json",
    "plugins/claude/.claude-plugin/plugin.json",
    "plugins/claude/.mcp.json",
    "gemini-extension.json",
    "tests/test_install.py",
    "tests/installed_lifecycle.py",
    PLUGIN + "skills/teamwork-settings/SKILL.md",
    ".agents/plugins/marketplace.json",
    "README.md",
    "ROADMAP.md",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "SECURITY.md",
    "Install.command",
    "Teamwork.command",
    PLUGIN + "src/codex_pair/dashboard.py",
    PLUGIN + "ui/teamwork.svg",
    "tests/test_panel.py",
    "tests/test_agents.py",
    "pair",
    "requirements.txt",
    "requirements.in",
    "tests/requirements-build.txt",
    "tests/check_lock.py",
    "tests/test_lock.py",
    "scripts/install.py",
    "scripts/bundle.py",
    "scripts/Guest.command",
    "scripts/guest_chat.py",
    "scripts/package.py",
    "scripts/windows.iss",
    "scripts/bench_queue.py",
    "scripts/bootstrap.ps1",
    "scripts/bootstrap.sh",
    "scripts/check_public.py",
    "scripts/license_audit.py",
    "tests/test_licenses.py",
    "tests/test_team.py",
    "tests/test_git.py",
    "tests/test_git_edits.py",
    PLUGIN + "src/codex_pair/git_edits.py",
    PLUGIN + "src/codex_pair/git_unity.py",
    "tests/test_git_unity.py",
    "tests/test_git_github_panel.py",
    "tests/test_git_branch.py",
    "tests/test_git_platforms.py",
    "tests/test_git_tasks.py",
    "tests/test_git_merge.py",
    "tests/test_git_exchange.py",
    "tests/test_git_bundle.py",
    "tests/test_git_sync.py",
    PLUGIN + "src/codex_pair/git_sync.py",
    PLUGIN + "src/codex_pair/git_hub.py",
    PLUGIN + "src/codex_pair/git_pull.py",
    PLUGIN + "src/codex_pair/git_review.py",
    PLUGIN + "src/codex_pair/git_renew.py",
    PLUGIN + "src/codex_pair/git_results.py",
    "tests/test_git_results.py",
    PLUGIN + "src/codex_pair/git_checks.py",
    PLUGIN + "src/codex_pair/git_panel.py",
    PLUGIN + "src/codex_pair/git_dialogs.py",
    "tests/test_git_panel.py",
    PLUGIN + "src/codex_pair/git_sandbox.py",
    "tests/test_git_checks.py",
    "tests/test_git_review.py",
    "tests/test_git_renew.py",
    "tests/test_git_reassignment.py",
    "tests/test_git_pull.py",
    "tests/test_git_hub.py",
    PLUGIN + "src/codex_pair/git_bundle.py",
    PLUGIN + "src/codex_pair/git_full.py",
    PLUGIN + "src/codex_pair/git_archive.py",
    PLUGIN + "src/codex_pair/git_stream.py",
    PLUGIN + "src/codex_pair/git_exchange.py",
    PLUGIN + "src/codex_pair/git_merge.py",
    PLUGIN + "src/codex_pair/git_tasks.py",
    PLUGIN + "src/codex_pair/git_data.py",
    PLUGIN + "src/codex_pair/git_process.py",
    "tests/test_git_process.py",
    PLUGIN + "src/codex_pair/changes.py",
    PLUGIN + "src/codex_pair/review.py",
    PLUGIN + "src/codex_pair/agents.py",
    PLUGIN + "src/codex_pair/local.py",
}
EXPECTED.update(
    PLUGIN + path
    for path in [
        "main.py",
        ".mcp.json",
        ".codex-plugin/plugin.json",
        "skills/pair/SKILL.md",
    ]
)
EXPECTED.update(
    PLUGIN + "src/codex_pair/" + name + ".py"
    for name in ["__init__", "account", "files", "link", "membership", "store", "tools"]
)

PATTERNS = {
    "local path": r"/(?:Users|home)/[^/\s]+/|[A-Za-z]:\\Users\\",
    "email": r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+",
    "private key": r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----",
    "token": r"\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ[a-zA-Z0-9_]{8,}\.eyJ)[\w.-]{16,}",
    "credential URL": r"https?://[^/\s]+:[^/\s]+@",
    "network address": r"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b",
    "key or digest": r"(?<![\da-fA-F])[a-fA-F0-9]{64,}(?![\da-fA-F])",
}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def main():
    files = set(git("ls-files", "-z").decode().strip("\0").split("\0"))
    if files != EXPECTED:
        raise SystemExit(
            f"Unexpected file list. Missing {len(EXPECTED - files)}, extra {len(files - EXPECTED)}."
        )
    errors = []
    review = runpy.run_path(str(ROOT / "scripts/license_audit.py"))
    review["verify_review"](*(git("show", ":" + name).decode("utf-8")
                              for name in ("requirements.txt", "THIRD_PARTY_NOTICES.md", "LICENSE")))
    version = json.loads(git("show", ":gemini-extension.json"))["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z]+\.[0-9]+)?", version):
        raise SystemExit("Unexpected version")
    for manifest in (PLUGIN + ".codex-plugin/plugin.json", "plugins/claude/.claude-plugin/plugin.json"):
        if json.loads(git("show", ":" + manifest))["version"] != version:
            errors.append((manifest, "version mismatch"))
    for name in (PLUGIN + "src/codex_pair/__init__.py", "README.md"):
        if version not in git("show", ":" + name).decode():
            errors.append((name, "version mismatch"))
    for path in sorted(files):
        if not git("ls-files", "--stage", "--", path).startswith(
            (b"100644 ", b"100755 ")
        ):
            errors.append((path, "unexpected mode"))
        text = git("show", ":" + path).decode()
        if path in ("requirements.txt", "tests/requirements-build.txt", "tests/requirements-properties.txt"):
            text = re.sub(r"--hash=sha256:[0-9a-f]{64}\b", "", text)
        if path == "README.md" and "проект — полный вайбкод" not in text.lower():
            errors.append((path, "missing notice"))
        if "\x00" in text:
            errors.append((path, "binary"))
        for label, pattern in PATTERNS.items():
            checked = text
            # The exact reviewed license texts contain public upstream attributions.
            # Never exempt our prose, unrelated files or any other secret pattern.
            if label == "email" and path == "THIRD_PARTY_NOTICES.md":
                blocks = re.findall(r"^~~~~text\n(.*?)^~~~~$", text, flags=re.M | re.S)
                addresses = sorted(re.findall(pattern, "\n".join(blocks)))
                digest = hashlib.sha256("\n".join(addresses).encode()).digest()
                if base64.b64encode(digest) != b"ffe/xmyHmKVbziYLKAyoVIE1Afq3THY7I+mO9e8k9Fc=":
                    errors.append((path, "unexpected attribution addresses"))
                checked = re.sub(r"^~~~~text\n.*?^~~~~$", "", text, flags=re.M | re.S)
            if re.search(pattern, checked):
                errors.append((path, label))
    if errors:
        raise SystemExit(str(errors))
    git("diff", "--cached", "--check")
    print(
        f"OK: {len(files)} staged text files, expected paths, no matching secret or private data patterns."
    )


if __name__ == "__main__":
    main()
