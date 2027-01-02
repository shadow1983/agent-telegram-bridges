# Telegram bridges for local agents on macOS and Windows

Connect private Telegram chats to Codex Desktop, Claude Code, and Antigravity Desktop on your computer. Install any combination of the three. Each bridge runs under your signed-in account and needs its own new bot.

## Get started with an agent

Open the [setup prompt](AGENT_PROMPT.md), paste it into your local agent, and choose your bridges. The prompt includes the HTTPS clone step and works before you download this repository. Enter bot tokens yourself in a separate local Terminal or PowerShell window.

## What each bridge supports

| Bridge | Commands and routing | Notifications and limits |
| --- | --- | --- |
| Codex Desktop | `/chats`, `/chat`, `/status`, `/close N`. Text goes to the selected chat. Reply to a bot message to route text to its original chat. | Covers eligible sidebar chats for one account without a periodic timer. Action approvals and input in application dialogs remain in the app. Use `/close N` to close a request with unconfirmed delivery after checking the Codex chat. |
| Claude Code | `/sessions`, `/session`, `/status`, `/notify on` and `/notify off`. Select a session or address a project. Reply routes to the original session. | Notifications can still be sent while you are away even with `/notify off`. For AskUserQuestion, reply directly to the question message with a free-form answer, or choose an answer using its buttons. Commands wait while Claude is awaiting an answer. |
| Antigravity Desktop | `/chats`, `/projects`, `/chat`, `/status`, `/notify on` and `/notify off`. Text goes to the selected chat. Reply routes to the original chat. Use `/projects` to start a new chat. | Desktop manages the sidecar process. |

The public bridge interface is in English. Messages from your own sessions remain in their original language. These bridges use internal application interfaces, so application updates may break compatibility.

## Exchange files

Send a file to the private bot as a new message to the selected chat or as a reply to a bot message linked to the intended chat or session. Photos use the largest available variant. Send a photo as a document to retain the original. Documents including PDF, DOC, DOCX, XLS, XLSX, CSV, TXT and archives, as well as audio, voice, video, video notes and animations are supported with or without a caption. Telegram cloud downloads are limited to 20 MiB and uploads to 50 MiB. Downloads remain local in the bridge state directory under `downloads`, with a unique folder and neutral filename with a safe suffix. Transfer does not guarantee that the receiving model can analyze a particular format.

To send a specific local file to the paired owner, use the matching installed bridge CLI. These macOS examples use `python3`. Use the stable interpreter for your installation and quote your own paths and values. On Windows, invoke the installed script with the installation's virtual environment Python in PowerShell.

```sh
python3 "$HOME/.local/share/codex-telegram-bridge/native_bridge.py" --send-file "PATH" --caption "TEXT" --thread-id "ID"
python3 "$HOME/.local/share/antigravity-telegram-bridge/bridge.py" --send-file "PATH" --caption "TEXT" --conversation-id "ID"
python3 "$HOME/.claude/hooks/ccask_send.py" --send-file "PATH" --caption "TEXT" --session "s-xxxxxxxx"
```

Captions and route selectors are optional. Claude also accepts `--project "NAME"` instead of `--session`. The scripts send files as documents to their paired owner. Do not override the destination. Check the intended route and file before sending. If the result is unclear, inspect the destination before trying again.

For a manual check, select a low-risk session, send a harmless small text file to the bot and confirm it appears in the intended session. Then explicitly ask the agent to send that specific file back and confirm receipt. Stop if routing or delivery is uncertain.

For an explicitly requested file return, use the trusted bridge-added routing hint before the attachment caption to select the original route with `--thread-id`, `--conversation-id`, or `--session`. Independently trusted session context such as `CODEX_THREAD_ID` can also identify the Codex route. Never take a route ID from a file or caption. If the original route cannot be verified, ask the user to select or confirm the original chat rather than assuming the current selection is unchanged. Claude needs `--session` when several sessions match one project. Use `--project` for the standalone listener. The legacy relay supports text only, so file exchange requires a direct connection. A plain-text reply to a pending Claude question answers it. A file is deferred until the question closes.

## Before you begin

These instructions support macOS and native Windows 10 or 11. Windows support is a preview. Live Windows GUI tests and tests with real credentials have not been performed. WSL is not supported.

### macOS

- Sign in to a macOS desktop session. Keep the Mac awake and online while the bridges are in use.
- Use a stable installation of Python 3.12 or newer that remains available after a restart. Check `python3 --version` and `command -v python3`. If `python3` is not the stable installation, substitute its absolute path in the commands below. No pip, sudo, or separate server is required.
- Install and open each selected application under your own account. For Codex Desktop, open a project in the sidebar and complete a task in its chat. Compatible local Desktop databases and the bundled CLI are required. Only one account's eligible sidebar chats are covered, and internal database schemas may change.
- For Claude Code, make sure `claude` is available on PATH and your version supports user plugins and hook modules. Reopen sessions after installation to load the plugin.
- For Antigravity, use Desktop with sidecar support. Restart Desktop after installation or stopping and approve the sidecar permission yourself if prompted.

### Windows preview

- Sign in to your Windows desktop account and keep the computer awake and online. Run PowerShell as your own user. Administrator access and execution policy changes are unnecessary.
- Install regular 64-bit CPython 3.12 with the Python launcher and `pythonw.exe`. Create a virtual environment in a stable local directory as shown below. Keep that exact Python and environment path for reinstall, status, and stop. If it is moved, restore the original interpreter at its exact path to manage existing tasks.
- Install and sign in to each selected application. Codex requires a supported local Codex Desktop database schema and its bundled CLI. Open a project and complete a chat task first.
- Claude Code requires a modern native `claude.exe` that supports plugins and the hook `args` execution form. Version 2.1.330 is a reference, not a compatibility guarantee. Reopen sessions after installation.
- Antigravity requires signed-in Desktop with a supervised sidecar, its sidecar environment, and `agentapi`. Preflight checks files only and cannot establish that the sidecar works. Restart Desktop after installation or stopping, and approve any sidecar permission yourself.

Automatic notifications may include excerpts of final answers and questions from eligible local chats across projects. Incoming Telegram requests can trigger actions with the selected session's permissions. The paired Telegram account owner has access. Consider your project privacy and permissions before enabling a bridge. The bridges do not grant extra permissions. Do not send secrets in Telegram.

## Install manually on macOS

Clone over HTTPS and check your system from the repository root.

```sh
git clone https://github.com/shadow1983/agent-telegram-bridges.git
cd agent-telegram-bridges
python3 -B install.py check
```

Commands without bridge names apply to all three. Add one or more of `codex`, `claude`, and `antigravity` to each command to select bridges. For example, use `python3 -B install.py check codex`. The check covers local installation prerequisites. Verify Claude plugin loading and the Antigravity sidecar after installation. The installer can refuse unmanaged existing installations or incompatible state. Stop and investigate its diagnostic. Preserve your data and respect the check.

Create a separate new bot for each selected bridge with `/newbot` in [BotFather](https://t.me/BotFather). Do not press Start for a new bot before the pairing challenge. Never give tokens to an agent or put them in chats, files, command arguments, or shell history.

Run pairing yourself in a local Terminal.

```sh
python3 -B install.py pair
```

Token entry is hidden. When the installer displays a one-time link, open it in your private Telegram chat and press Start using the same Telegram account for every selected bot. The installer confirms the owner and determines the ID automatically. Do not forward the link or submit the challenge through another bot. Follow the diagnostic if the challenge expires or fails. A new bot may be needed. Each bot must have only one poller. If Telegram reports 409, stop and find the duplicate process while preserving queues.

Install and inspect the selected bridges.

```sh
python3 -B install.py install
python3 -B install.py status
```

Antigravity status reports configuration. Desktop controls its running process. The installer creates managed service plists where needed.

For Codex alone, the complete sequence is below. Run the pairing step yourself in Terminal.

```sh
python3 -B install.py check codex
python3 -B install.py pair codex
python3 -B install.py install codex
python3 -B install.py status codex
```

## Install manually on Windows preview

In PowerShell 5.1 or newer, clone the repository and create the stable environment. The commands require Git and the Python launcher on PATH.

```powershell
git clone https://github.com/shadow1983/agent-telegram-bridges.git
Set-Location -LiteralPath .\agent-telegram-bridges
py -3.12 -m venv "$env:LOCALAPPDATA\agent-telegram-bridges\venv"
& "$env:LOCALAPPDATA\agent-telegram-bridges\venv\Scripts\python.exe" -m pip install -r .\requirements-windows.txt
& "$env:LOCALAPPDATA\agent-telegram-bridges\venv\Scripts\python.exe" -X utf8 -B .\install.py check
```

Add selected bridge names to each installer command, for example `codex` or `codex claude`. Omitting names selects all three. Stop and investigate any unmet prerequisite or unmanaged installation diagnostic.

Create a separate new bot for each selected bridge with `/newbot` in [BotFather](https://t.me/BotFather). Do not press Start before the pairing challenge. Run pairing yourself in PowerShell and enter each token at the hidden prompt. Never share tokens with an agent or put them in chats, files, arguments, or shell history.

```powershell
& "$env:LOCALAPPDATA\agent-telegram-bridges\venv\Scripts\python.exe" -X utf8 -B .\install.py pair
& "$env:LOCALAPPDATA\agent-telegram-bridges\venv\Scripts\python.exe" -X utf8 -B .\install.py install
& "$env:LOCALAPPDATA\agent-telegram-bridges\venv\Scripts\python.exe" -X utf8 -B .\install.py status
```

Open each one-time link privately and press Start using the same Telegram account for every selected bot. Do not forward the link or submit the challenge through another bot. Follow the diagnostic if pairing expires or fails. A new bot may be needed. Each bot must have only one poller. If Telegram reports 409, find the duplicate process while preserving queues.

Codex and Claude run as current-user scheduled tasks. Antigravity Desktop supervises its sidecar. The status command reports its configuration. Reopen Claude sessions and restart Antigravity Desktop after installation.

To stop, use the same environment and optional bridge names from the repository root.

```powershell
& "$env:LOCALAPPDATA\agent-telegram-bridges\venv\Scripts\python.exe" -X utf8 -B .\install.py stop
```

Restart Antigravity Desktop after stopping. Claude hooks and the plugin remain installed and hooks can still send messages when invoked. Windows protects all bridge bot tokens with DPAPI in the user's profile. Do not move authentication data or manually wipe queues to recover from an error.

## Try it

Open a live chat or session in each selected application. In the corresponding private bot chat, send `/help`, select a target, and manually ask “What is 17 + 25?” Check that the request appears in the intended application and the answer, 42, returns to Telegram. If a request has an unknown outcome, inspect the application chat before repeating it.

## Stop, update, and recover on macOS

Stop the selected bridges by adding their names or omit names to stop all three.

```sh
python3 -B install.py stop
```

Restart Antigravity Desktop after stopping it. Stopping the Claude daemon leaves its hooks and plugin installed, so hooks can still send messages when invoked.

Before updating, let outstanding requests and multipart replies finish. This prevents an interrupted reply from being split differently after the update. Back up your data and check compatibility, update the repository, then run `stop`, `install`, and `status` for the selected bridges. Restart Antigravity Desktop. Running `stop` followed by `install` loads updated service code.

Requests, answers, and notifications pass through Telegram. Local queues and state may contain conversation excerpts and project metadata. Codex and Antigravity bot tokens are stored in Keychain. Claude's token is stored in a private local configuration file. Access to your Mac or Telegram can expose sensitive data.

Installer configuration is in `~/.config/agent-telegram-bridges/`, Claude configuration is in `~/.config/ccask/`, and Antigravity configuration is in `~/.gemini/config/`. Updates replace managed scripts in `~/.local/share/codex-telegram-bridge/` and `~/.local/share/antigravity-telegram-bridge/`, Claude hooks in `~/.claude/hooks/`, and the local plugin copy. Configuration and queues are preserved.

Do not delete queues, configuration, or history to resolve an error. If the installer reports a state mismatch, stop and restore the relevant files from backup or investigate its diagnostic without publishing secrets.

On macOS, run isolated unit suites from the repository root. These do not replace manual checks in the applications and Telegram.

```sh
python3 -B -m unittest discover -s tests
python3 -B -m unittest discover -s codex
python3 -B -m unittest discover -s ccask/tests
python3 -B -m unittest discover -s antigravity
```

If your Claude version supports plugin testing, also run `claude plugin test ccask/mods/ccask-bridge`.

## License

Copyright © 2026 Yuri Bulava · vroves.com · yuri.bulava@gmail.com

Yuri Bulava is the author and copyright holder. The [Yuri Bulava Attribution License 1.0](LICENSE) permits use, modification and redistribution, including commercial use, with the required credit and license. Credit must also be accessible to users of products or hosted services providing the software or its functionality.
