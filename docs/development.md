# Developer guide

## Run locally

Use a disposable home or a separate development account when testing installation. From a clean checkout on Unix, the following installs the runtime without registering any client, then runs the tests.

```sh
./pair install runtime
PYTHONPATH=plugins/codex-pair/src "$HOME/.local/share/codex-teamwork/venv/bin/python" -B -m unittest discover -s tests
python3 scripts/check_public.py
"$HOME/.local/share/codex-teamwork/venv/bin/python" -IB tests/smoke_desktop.py
"$HOME/.local/share/codex-teamwork/venv/bin/python" -IB tests/smoke_onboarding.py
```

On Windows use PowerShell and `./scripts/bootstrap.ps1 -Mode runtime`. Set `$env:PYTHONPATH = "plugins/codex-pair/src"` and run `& "$HOME/.local/share/codex-teamwork/venv/Scripts/python.exe" -B -m unittest discover -s tests`. The tests use temporary projects and synthetic identities. They need loopback sockets and Git. No live model call is required.

Both smoke scripts need a graphical session with Tk. Use `xvfb-run -a` on a headless Linux machine. The onboarding test starts two short-lived processes with fake identities and real project keys on loopback only. It simulates the system folder dialog and transfer of the invitation. It checks refusal, local grants, startup, task delivery, replies, a cancelled prompt, retry and reopening. The standard desktop test covers both languages and themes at 800×500 and 1120×665. Remove disposable outputs when finished as described in [AGENTS.md](../AGENTS.md).

## Follow one task

1. The entry point in `plugins/codex-pair/main.py` selects the local provider account. The implementation modules live in `plugins/codex-pair/src/codex_pair`.
2. `agents.py` binds a profile to a local login. `membership.py` validates the signed project roster and checks assignment rules. `files.py` restricts paths and reads bounded text through platform-specific file handles.
3. `tools.py` defines the MCP schema. The Tk shell in `desktop.py` calls `dashboard.Workspace` directly. `ui_pages.py` handles navigation, `ui_shell.py` lays out sections and `ui_chat.py` routes direct prompts through the existing `consent.dispatch` preview and commit flow. Desktop-only views keep private replies separate from group chat. Owner-only actions such as changing the roster stay outside the MCP schema.
4. `store.py` queues each recipient's packet transactionally in SQLite. Batch IDs, prerequisites and attempt limits stay local. Keep status transitions consistent across SQL triggers, progress, collection and dashboard labels.
5. `link.py` handles iroh and delivery acknowledgements. `local.py` runs the local transport. Test both. A lost acknowledgement must allow replay without rerunning a job. Once transmission starts, retry only the same recipient.
6. `changes.py` checks the owner's reference and creates a separate proposal branch. `review.py` rechecks the proposal before inspection, assembly or checkout. Tests must preserve unrelated staged and unstaged work.

## Change and release checks

The repository uses allowlists in .gitignore and scripts/check_public.py. Add new public text files to both as needed. The public check reads the Git index. Stage only intended paths and inspect the staged diff. Never stage generated installers, local keys or test profiles.

For version changes, update the three manifests, package version and README. The CLI and MCP share the package version. Run the public check before packaging. Use scripts/bundle.py for a standalone Python directory and macOS DMG. Use scripts/package.py for the Linux and Windows installers. See the [build instructions](../README.md) for prerequisites.

The native workflow tests installation and registration on disposable hosts. Read the status of each job for the exact commit. Cancelled or pending jobs supply no acceptance evidence. Verify fresh install, repair, offline startup and rollback separately from a successful package build. Complete [network acceptance](network-test.md) on the candidate. Keep signing credentials outside the repository. Publication and client directory submissions are separate operations.

## Application-only updates

Use the runtime with cryptography installed. Inspect the index and run the public check first. Run `python scripts/sign_update.py PREVIOUS_VERSION KEY.pem FILE` with an encrypted Ed25519 private key outside the checkout. The script signs the indexed UTF-8 files under `plugins/codex-pair` except the machine-specific MCP configuration. The first 64 bytes are the signature over the remaining JSON bytes. Only issue a package when the runtime, data schema and client registrations remain compatible. The exact predecessor and increasing version are checked. Do not distribute test keys.

Test in a disposable installation with the trusted raw public key in `publisher.pub` under the installation base. Use `pair update FILE` for preflight and add `--apply` for interactive installation. Verify the retained backup under `previous-*/codex-pair`, client registration, interrupted tasks and manual restart. A full beta.3 installation copies a standalone recovery helper outside the plugin. Run the installed launcher after an interruption. If `pending-plugin` remains, the helper restores it under the same gate, retaining a displaced candidate in an unverified directory. Direct MCP and GUI entries do not run the recovery helper. Updating application files alone leaves older launchers untouched. A damaged filesystem may still require repair from a trusted installer.
