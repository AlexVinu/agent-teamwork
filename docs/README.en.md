# Agent Teamwork

Agent Teamwork connects project-scoped agents for Codex, Claude Code and Gemini CLI. The owner approves a roster. Each participant chooses which peers may exchange messages, tasks and files. A local dashboard shows the queue, replies and Git proposals. Use the top menu **Настройки** → **English** to switch languages.

**Experimental, AI-generated software.** No independent security audit has been completed. Check your own devices before relying on delivery. Use synthetic data. Review the [trust model](../SECURITY.md) before granting access.

## Install

Offline preview builds include a desktop wizard and panel. Open Agent Teamwork Setup in the DMG, the Windows EXE, the AppImage or the installed DEB menu entry. Select the panel shortcut. Both `pair desktop` and `pair ui` open the same native Tk window. The following table covers source archives.

Use a separate test account and a new folder. Install your chosen AI client and sign in first. Extract the same build on both computers.

| System | Start setup | Open the installed dashboard |
|---|---|---|
| macOS | Install.command | Teamwork.command |
| Windows x64 | Install.cmd | Teamwork.cmd |
| Linux x86-64 or ARM64 with glibc 2.34+ | `sh ./Install.command` | `sh ./pair desktop` |

The source installer uses a compatible local CPython when available. Otherwise it downloads a private CPython 3.13 and checks the archive digest before extraction. It installs pinned Python packages in a dedicated environment. On Unix, bootstrap needs curl or wget, tar and a SHA-256 utility. Windows needs PowerShell with permission to run local scripts and tar.exe. Intel Mac source builds also need Apple developer tools, Rust and OpenSSL 3. With Homebrew already installed you can opt in to installation of missing build tools. Offline bundles include Python and native modules. They do not include the AI clients.

Select clients, confirm their registration prompts and restart them. Leave all clients unchecked for the dashboard and MCP runtime alone. Close existing dashboard and connection processes before running setup again to repair dependencies. The preview installers do not have a publisher signature. Only run builds you trust.

## Connect two people in the desktop app

1. **Owner** — choose **Create project**, pick a folder and review the name and visibility. Create the project. Under **Team**, select **Invite member** → **Create online link** → **Copy link**. Share the link privately and keep the form open. The default invitation works once, lasts 30 minutes and requires your approval. **Name, role and more…** offers alternative terms.
2. **Member** — select **Join with link**, pick a folder and choose **Check link from clipboard** or paste the link and choose **Check online…**. Verify the project ID over a separate channel. Check the lead, role, areas and visibility before selecting **Confirm and join**. The owner checks the applicant key and selects **Approve request**. Internet connections can disclose addresses and connection IDs to iroh discovery and relays.
3. **Both** — review **Member permissions** independently. Choose **Assign tasks** on the owner side and **Receive tasks** on the member side for a first task. Select **Confirm permissions**, or **Not now** to leave exchange closed. **Messages only**, **Both ways** and **Set manually** are also available. Project roles still apply. Admission alone grants no exchange rights.
4. **Both** — choose **Connect over the internet** separately. If you chose **Stay disconnected**, open connection settings from the top bar. A running connection does not tell you whether the other person has allowed the task or started automatic replies.
5. **First prompt** — open **Chat** → **Prompts and replies**, select a single recipient and **Prompt an agent**. Enter the task, select an area if needed, choose **Review delivery…** and check the recipient and text before you confirm. A prompt uses your project profile without invoking your model. The recipient can answer from the same chat or **Tasks** → **Reply**. **Direct message** sends a note without triggering automatic replies. **Group chat** is separate.

Reopen projects from the recent list for the selected profile. Under **Team**, select the member to revise permissions. The top menu **Preferences** → **More actions** offers key-based teams and older invitations. The next section uses that older protocol.

## Optional key-based CLI test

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
- Automatic replies may send tasks to the recipient’s provider. Codex requires a separate ChatGPT sign-in on the worker. On Plus and Pro, [usage beyond the included allowance](https://help.openai.com/en/articles/12642688-chatgpt-rate-card-for-plus-pro-and-business) can consume ChatGPT credits. Review automatic reload. Attempt limits do not set a spending cap.
- Treat all proposed code as untrusted. Review the diff before testing in a trusted environment. A Git worktree shares repository configuration. PR mode creates a local commit. Only confirm `pair publish ID` after inspecting that commit. The push may trigger CI. Leave it disabled during acceptance.

See the [Russian user guide](../README.md), [two-network checklist](network-test.md) and [developer guide](development.md).

## Local inference and coordination

In the profile menu choose **Local model**. Enter the model ID from your trusted loopback server, port, input byte limit and timeout. The adapter checks `/v1/models` and sends text to `/v1/chat/completions` on 127.0.0.1. It does not follow redirects, forward attachments to the model, run tools or switch providers. The server itself must be configured for offline use. The identity belongs to this device, model name and port. Use `pair stop-all` to stop all participating panels and workers in the installation.

For an independent check, set `review_of` to a previous 1-based part number in `pair_distribute`. The two parts have different assignees and cannot be reassigned automatically. Write self-contained instructions for the second agent. The first reply is not forwarded. Check `reservations` in the owner's status before requesting a Git edit.

## Review results in Git

Select **Git → Set up Git…** at the project root. For a new folder, confirm an empty first commit on `main`. Existing files stay untracked. In an existing repository, select a local branch or one of the two GitHub options. Leave the editable file list empty if you only need new files.

Open a file reply with **Open in Git** in chat or select **Tasks → Result**. Code, Unity scripts, model files and text attachments share a single list. For new files, enter a name such as `Lantern` or `Art/Lantern` in a tracked folder. A model adds a `.blend` and a `.glb`. A text attachment adds a `.txt`. Existing paths, ignored files and Git LFS filters are excluded. Review the paths and confirm the local branch. Chat text stays out of the commit.

Choose **Open result → Compare** to review the diff or binary file sizes and SHA-256 hashes. **Merge…** updates the working tree after confirmation. With a matching GitHub origin and base, use **Push branch…** for a manual PR or **Draft PR…** to push and create a draft via the GitHub CLI. After a merge on GitHub, choose **Verify branch…** or **Verify merged PR…**. Check the proposed local update before confirming.

## Models and routing

In a named project, select each other under **Team → Member permissions**. The lead chooses **Receive models…** and the Codex worker chooses **Create models…**. Both review and confirm independently. The worker starts **Preferences → Connection → Blender only…** for one trusted lead, a local Blender executable and a positive attempt limit. The lead selects **Blender model** in chat. Plain text tasks cannot start Blender. The reply returns a verified Git bundle over the project connection. The file pair and the bundle must each fit within 8 MiB. Verify the source before opening models and disable automatic script execution.

Enable `--presence --share-slot` to advertise availability to permitted senders. A free slot is a hint. Each local profile runs one automatic generation at a time across projects. For delegated subtasks, supply the inbound ID with `delegate --source ID` and omit attachments. Update both peers first.
