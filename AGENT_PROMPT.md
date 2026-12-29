# Copyable setup prompt

Copy the entire block into a local agent on your Mac or Windows computer. Change the bridge selection if you wish. Windows is a preview. See the [Windows workflow](README.md#install-manually-on-windows-preview).

```text
Help me install agent-telegram-bridges on this computer. I select all three bridges,
codex, claude, and antigravity, but I may choose a subset. Discover whether this is
macOS or native Windows 10 or 11. Do not use WSL. If needed, clone the repository from
https://github.com/shadow1983/agent-telegram-bridges.git over HTTPS. Read README.md and
check the prerequisites for my selected bridges and signed-in desktop account.

On macOS use a stable Python 3.12+ executable and the macOS workflow without pip. On
Windows follow the preview workflow in PowerShell, using regular 64-bit CPython 3.12,
pythonw.exe, a stable local virtual environment, and requirements-windows.txt. Use
-X utf8 -B for Windows installer commands. Check that selected applications meet the
README requirements. Antigravity preflight checks files only, so its supervised sidecar
and agentapi still need manual verification. Run install.py check for my selection.
Stop and explain any unmet requirement or unmanaged installation conflict.

Before pairing, explain the privacy and permissions described in the README. Automatic
notifications can include excerpts and questions from eligible local chats, and incoming
requests can trigger actions with the selected session's permissions. Never approve
permissions automatically.

Ask me to create a separate new bot for each bridge with /newbot at
https://t.me/BotFather. I must not press Start before the pairing challenge. Print a
ready-to-run pairing command for my own local Terminal or PowerShell using the actual
quoted absolute repository and Python paths and my selected bridge names, without
placeholders. Use separate lines for changing directory and running the command in
Windows PowerShell 5.1. I will run it, enter tokens privately, and complete the challenge
in Telegram using the same account for each bot. Do not run pairing or ask for or read
tokens, links, IDs, or private configs. Wait for me to confirm pairing is complete.

Run install and status for the selected bridges with the same Python. On Windows keep
the same stable Python and virtual environment path for reinstall, status, and stop.
If moved, restore the original interpreter at its exact path to manage tasks. Do not
move authentication data or manually wipe queues. Ask me to reopen Claude sessions and
restart Antigravity Desktop when applicable, and approve any sidecar prompt myself.
Explain the manual smoke test from the README. I will send /help, select a chat, and ask
“What is 17 + 25?” The expected answer is 42. Do not send Telegram messages for me.
Show me the stop command and explain the Claude hooks and Antigravity restart limits.
Report what you checked and what I still need to verify manually.
```
