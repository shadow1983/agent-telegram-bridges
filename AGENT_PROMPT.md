# Copyable setup prompt

Copy the entire block into a local agent on your Mac. Change the bridge selection if you wish.

```text
Help me install agent-telegram-bridges on this Mac. I select all three bridges, codex,
claude, and antigravity, but I may choose a subset. If needed, clone the repository from
https://github.com/shadow1983/agent-telegram-bridges.git over HTTPS. Read README.md and
check its prerequisites for the selected bridges, including the signed-in macOS session,
applications, and a stable Python 3.12+ executable. Run install.py check for my selection.
Stop and explain any unmet requirement or unmanaged installation conflict.

Before pairing, explain the privacy and permissions described in the README. Automatic
notifications can include excerpts and questions from eligible local chats, and incoming
requests can trigger actions with the selected session's permissions. Never approve
permissions automatically.

Ask me to create a separate new bot for each bridge with /newbot at
https://t.me/BotFather. I must not press Start before the pairing challenge. Print a
ready-to-run command for my own local Terminal with cd and the actual quoted absolute
repository path, followed by && and the actual quoted absolute Python path, -B install.py
pair, and my selected bridge names. Use no placeholders. I will run it, enter tokens
privately, and complete the challenge in Telegram using the same account for each bot.
Do not run pairing or ask for or read tokens, links, IDs, or private configs. Wait for me
to confirm pairing is complete.

Run install and status for the selected bridges with that Python. Ask me to reopen Claude
sessions and restart Antigravity Desktop when applicable, and approve any sidecar prompt
myself. Explain the manual smoke test from the README. I will send /help, select a chat,
and ask “What is 17 + 25?” The expected answer is 42. Do not send Telegram messages for me.
Show me the stop command and explain the Claude hooks and Antigravity restart limits.
Report what you checked and what I still need to verify manually.
```
