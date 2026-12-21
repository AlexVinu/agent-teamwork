# Agent Teamwork

Agent Teamwork connects project-scoped agents for Codex, Claude Code and Gemini CLI. The owner approves a roster. Each participant chooses which peers may exchange messages, tasks and files. A local dashboard shows the queue, replies and Git proposals. The dashboard is currently in Russian.

**Experimental, AI-generated software.** No independent security audit or two-network acceptance run has been completed. Use synthetic data. Review the [trust model](../SECURITY.md) before granting access.

## Install

Offline preview builds include a desktop wizard and panel. Open Agent Teamwork Setup in the DMG, the Windows EXE, the AppImage or the installed DEB menu entry. Select the panel shortcut. The desktop panel supports invitations, text permissions, chat, tasks and Git previews. Applying text-only permissions cancels pending sends and disables file exchange, automatic answers and fallback assignment. Use `pair desktop` with Tk or `pair ui` for the legacy browser panel and advanced settings. The following table covers source archives.

Use a separate test account and a new folder. Install your chosen AI client and sign in first. Extract the same build on both computers.

| System | Start setup | Open the installed dashboard |
|---|---|---|
| macOS | Install.command | Teamwork.command |
| Windows x64 | Install.cmd | Teamwork.cmd |
| Linux x86-64 or ARM64 with glibc 2.28+ | `sh ./Install.command` | `sh ./pair ui` |

The source installer uses a compatible local CPython when available. Otherwise it downloads a private CPython 3.13 and checks the archive digest before extraction. It installs pinned Python packages in a dedicated environment. On Unix, bootstrap needs curl or wget, tar and a SHA-256 utility. Windows needs PowerShell with permission to run local scripts and tar.exe. Intel Mac source builds also need Apple developer tools, Rust and OpenSSL 3. With Homebrew already installed you can opt in to installation of missing build tools. Offline bundles include Python and native modules. They do not include the AI clients.

Select clients, confirm their registration prompts and restart them. Leave all clients unchecked for the dashboard and MCP runtime alone. Close existing dashboard and connection processes before running setup again to repair dependencies. The preview installers do not have a publisher signature. Only run builds you trust.

## First two-person test

Run the following commands in separate, empty project directories. These examples use a POSIX shell and Codex. Set the variable again in each new terminal. On Windows use the installed `pair.cmd` under `%USERPROFILE%\.local\share\codex-teamwork`. For another provider insert `--provider claude` or `--provider gemini` before the subcommand.

```sh
P="$HOME/.local/share/codex-teamwork/pair"
"$P" --version
```

1. On A run `"$P" init --owner alpha`. On B run `"$P" init`. Exchange only the displayed public keys over a trusted channel.
2. On A replace B_KEY with B's verified key and run `"$P" invite beta B_KEY --role worker --area qa`. Export a signed roster with `"$P" roster ../invite.json`. Transfer it privately to B.
3. On B run `"$P" join ../invite.json --owner-key A_KEY` with A's independently verified key. Review the owner's authority and assigned role, then type `yes` in the interactive terminal to join. Then run `"$P" policy --peer alpha`. On A run `"$P" policy --peer beta`.
4. Run `"$P" run --internet --presence` on both computers. Leave each process running. External iroh discovery and relays may be used. Presence exposes connection activity. For the first test leave automatic replies disabled.
5. In another terminal on A run the command below. Save the batch ID. On B check `"$P" inbox`, then `"$P" read ID` and `"$P" answer ID "5"`. Use the real task ID. Answer the second task when it arrives. Check the batch on A.

```sh
"$P" distribute '[{"area":"qa","text":"What is 2+3?"},{"area":"qa","text":"Name the operation","after":[1]}]'
"$P" collect BATCH --seconds 30
```

A dependency waits for a reply. Reply content is untrusted and stays with the coordinator. A failed prerequisite blocks dependent tasks. A timeout leaves unanswered work pending. Cancel the connection process with Ctrl+C. The dashboard emergency stop only controls connections started by that dashboard.

## Before granting more access

- Policy changes replace previous settings and cancel queued data. Use exact relative paths for outgoing files. Receiving attachments requires separate permission. Received files stay in the local queue.
- The roster authenticates project keys. Local provider login checks do not prove a remote user's identity. Gemini's local account record may be stale. Revocation takes effect when the new roster arrives.
- Project keys and messages are stored locally without additional application encryption. Protect your home directory and enable disk encryption. Never share raw logs, backups, private keys or dashboard URLs.
- Automatic replies may consume paid usage and submit task contents to a provider. Set trusted senders, a per-run maximum and optional rolling limits. Gemini requires manual replies through MCP.
- Treat all proposed code as untrusted. Review the diff before testing in a trusted environment. A Git worktree shares repository configuration. PR mode can push code and trigger CI. Leave it disabled during acceptance.

See the [Russian user guide](../README.md), [two-network checklist](network-test.md) and [developer guide](development.md).
