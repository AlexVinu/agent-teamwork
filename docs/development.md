# Developer guide

## Run locally

Use a disposable home or a separate development account when testing installation. From a clean checkout on Unix, the following installs the runtime without registering any client, then runs the tests.

```sh
./pair install runtime
PYTHONPATH=plugins/codex-pair/src "$HOME/.local/share/codex-teamwork/venv/bin/python" -B -m unittest discover -s tests
python3 scripts/check_public.py
node --check plugins/codex-pair/ui/app.js
```

On Windows use PowerShell and `./scripts/bootstrap.ps1 -Mode runtime`. Set `$env:PYTHONPATH = "plugins/codex-pair/src"` and run `& "$HOME/.local/share/codex-teamwork/venv/Scripts/python.exe" -B -m unittest discover -s tests`. The tests use temporary projects and synthetic identities. They need loopback sockets and Git. No live model call is required.

## Follow one task

1. The entry point in `plugins/codex-pair/main.py` selects the local provider account. The implementation modules live in `plugins/codex-pair/src/codex_pair`.
2. `agents.py` binds a profile to a local login. `membership.py` validates the signed project roster and checks assignment rules. `files.py` restricts paths and reads bounded text through platform-specific file handles.
3. `tools.py` defines the MCP schema. `dashboard.py` exposes the local browser API. The Tk panel in `desktop.py` calls the same Workspace directly. Run `tests/smoke_desktop.py` with the project runtime and a graphical session to exercise the wizard and panel without client registration. Owner-only actions such as changing the roster stay outside the MCP schema.
4. `store.py` queues each recipient's packet transactionally in SQLite. Batch IDs, prerequisites and attempt limits stay local. Keep status transitions consistent across SQL triggers, progress, collection and dashboard labels.
5. `link.py` handles iroh and delivery acknowledgements. `local.py` runs the local transport. Test both. A lost acknowledgement must allow replay without rerunning a job. Once transmission starts, retry only the same recipient.
6. `changes.py` checks the owner's reference and creates a separate proposal branch. `review.py` rechecks the proposal before inspection, assembly or checkout. Tests must preserve unrelated staged and unstaged work.

## Change and release checks

The repository uses allowlists in .gitignore and scripts/check_public.py. Add new public text files to both as needed. The public check reads the Git index. Stage only intended paths and inspect the staged diff. Never stage generated installers, local keys or test profiles.

For version changes, update the three manifests, package version, dashboard footer and README. The CLI and MCP share the package version. Run the public check before packaging. Use scripts/bundle.py for a standalone Python directory and macOS DMG. Use scripts/package.py for the Linux and Windows installers. See the [build instructions](../README.md) for prerequisites.

The native workflow tests installation and registration on disposable hosts. Read the status of each job for the exact commit. Cancelled or pending jobs supply no acceptance evidence. Verify fresh install, repair, offline startup and rollback separately from a successful package build. Complete [network acceptance](network-test.md) on the candidate. Keep signing credentials outside the repository. Publication and client directory submissions are separate operations.
