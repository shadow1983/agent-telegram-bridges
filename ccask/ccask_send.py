#!/usr/bin/env python3
"""Send text or a local file to the Telegram owner on behalf of a project.

  echo "message" | python3 ccask_send.py --project NAME

Each message starts with "[NAME] ". NAME defaults to the current directory name.
Long text is split into messages of up to 4096 UTF-16 code units. Messages use
plain text. Stored message IDs let ccask_listen.py route replies to the project.

  python3 ccask_send.py --send-file PATH [--caption TEXT] [--project NAME | --session SESSION_KEY]

Send a local file explicitly as a Telegram document, without reading stdin.
Use --session with an s-xxxxxxxx key to route replies to that exact session.

  python3 ccask_send.py --outbox FILE

Send and remove a session reply that ccask-bridge wrote to outbox/. The first
line reads "✅ session title · Done". Renaming the file to *.sending gives one
sender ownership. The file also tracks how many parts were sent. After a
temporary error the daemon retries the restored file. It also retries
abandoned *.sending files. A permanent failure leaves a *.failed file.

Success exits with 0. Failure prints a short error to stderr and exits nonzero.
Sending is independent of away mode. The bot token stays private.
"""

import argparse
import os
import pathlib
import sys

import ccask_common as common
from telegram_content import format_multipart_reply, safe_title
import telegram_files

SENT, FAILED, RETRY = 0, 1, 3    # send_outbox results and exit codes


def give_up(claimed, home, name, token, chat_id):
    """Keep a permanently failed file as *.failed and notify the owner once."""
    os.rename(claimed, home.with_name(home.name + ".failed"))
    try:
        common.call(token, "sendMessage", {
            "chat_id": chat_id, "text": f"⚠️ Could not send the reply from session “{safe_title(name)}”."}, 20)
    except Exception:
        pass                                # The warning can also fail to send.
    return FAILED


def send_outbox(path, token, chat_id):
    """Send an outbox file or recover an abandoned *.sending file.

    Return SENT on success, RETRY after restoring the file, or FAILED.
    """
    home = path.with_name(path.name.split(".json")[0] + ".json")
    # A unique name lets exactly one sender claim an abandoned *.sending file.
    claimed = home.with_name(f"{home.name}.{os.getpid()}.{os.urandom(3).hex()}.sending")
    try:
        os.utime(path)                      # Measure *.sending age from the claim.
        os.rename(path, claimed)            # Exactly one sender claims the file.
    except FileNotFoundError:
        print(f"ccask_send: {path.name} is missing (already sent?)", file=sys.stderr)
        return FAILED
    msg = common.read_json(claimed, None)
    if not isinstance(msg, dict):
        msg = {}
    key, title = common.one_line(msg.get("key")), common.one_line(msg.get("title"))
    text = common.clean(msg["text"]) if isinstance(msg.get("text"), str) else ""
    # Keep the same chunk boundaries when an older reply is partly sent.
    sent = common.number(msg.get("sent"))
    version = 1 if sent and msg.get("v") != 2 else 2
    msg = {"v": version, "key": key, "title": title, "text": text, "silent": msg.get("silent") is True,
           "reply_to": common.number(msg.get("reply_to")), "sent": sent}
    if not text.strip():
        print(f"ccask_send: {home.name} contains no text", file=sys.stderr)
        return give_up(claimed, home, title or key, token, chat_id)

    if version == 1:
        rendered = f"✅ {title or f'[{key}]'}\n\n{text}"
    else:
        # Direct replies can span multiple parts beyond the notification limit.
        rendered = format_multipart_reply(title, text, provider="Claude")
    chunks = common.split_text(rendered)
    if version == 2 and len(chunks) > 1 and not sent:
        common.write_json(claimed, msg)
    for i, chunk in enumerate(chunks):
        if i < msg["sent"]:                 # Already sent on an earlier attempt.
            continue
        payload = {"chat_id": chat_id, "text": chunk}
        if i == 0 and msg["reply_to"]:
            payload["reply_parameters"] = {"message_id": msg["reply_to"],
                                           "allow_sending_without_reply": True}
        if msg["silent"]:
            payload["disable_notification"] = True
        try:
            res = common.call(token, "sendMessage", payload, 20)
            if not res.get("ok"):
                raise RuntimeError("Telegram returned ok=false")
        except Exception as e:
            print(f"ccask_send: Could not send {home.name} ({common.describe_error(e)}). "
                  f"Sent {i} of {len(chunks)} parts.", file=sys.stderr)
            common.write_json(claimed, dict(msg, sent=i))
            if common.is_permanent(e):
                return give_up(claimed, home, title or key, token, chat_id)
            os.rename(claimed, home)
            return RETRY
        try:
            common.record_sent(res["result"]["message_id"], key, title)
        except Exception:
            pass                            # Replies can still use the other routing rules.
        if i + 1 < len(chunks):
            common.write_json(claimed, dict(msg, sent=i + 1))   # Checkpoint for crash recovery.
    claimed.unlink(missing_ok=True)
    return SENT


def send_local_file(args, project):
    try:
        token, chat_id = common.load_config()
    except common.ConfigError as e:
        print(f"ccask_send: {e}", file=sys.stderr)
        return 2

    key = args.session or project
    caption = (args.caption or "").replace(token, "[redacted]")
    message_id = None
    try:
        with telegram_files.upload_lock(common.state_dir()):
            sessions = common.sessions()
            if common.is_session(key):
                key = key.lower()
                if not sessions.get(key, {}).get("live"):
                    print("ccask_send: The requested session is unavailable. Choose an open session.",
                          file=sys.stderr)
                    return FAILED
            elif not args.project:
                matches = [k for k, s in sessions.items()
                           if s["live"] and common.safe_project(s["project"]) == project]
                if len(matches) == 1:
                    key = matches[0]
                elif matches:
                    print("ccask_send: Several sessions match this project. Use --session to choose one.",
                          file=sys.stderr)
                    return FAILED
            message_id = telegram_files.send_file(token, chat_id, args.send_file, caption)
            common.record_sent(message_id, key, sessions.get(key, {}).get("title"))
    except Exception as e:
        if message_id is not None:
            message = "File sent to Telegram. Reply routing could not be saved. Do not resend the file."
        elif isinstance(e, telegram_files.FileError):
            message = str(e)
        else:
            message = "Could not access the local file upload state."
        print(f"ccask_send: {message}", file=sys.stderr)
        return FAILED
    return SENT


def main(argv=None, stdin=None):
    parser = argparse.ArgumentParser(description="Send text or a local file to the Telegram owner.")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--project", default="")
    target.add_argument("--session", type=str.lower, metavar="SESSION_KEY",
                        help="route file replies to a session key such as s-12345678")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--outbox", metavar="FILE", help="send a session reply from a file")
    mode.add_argument("--send-file", type=pathlib.Path, metavar="PATH",
                      help="send a local file to the owner as a Telegram document")
    parser.add_argument("--caption", help="add a caption to --send-file")
    parser.add_argument("--version", action="version", version=common.VERSION)
    args = parser.parse_args(argv)
    if args.session is not None and not common.is_session(args.session):
        parser.error("--session requires an s-xxxxxxxx session key")
    if (args.caption is not None or args.session is not None) and args.send_file is None:
        parser.error("--caption and --session require --send-file")
    if args.outbox:
        try:
            token, chat_id = common.load_config()
        except common.ConfigError as e:
            print(f"ccask_send: {e}", file=sys.stderr)
            return 2
        return send_outbox(pathlib.Path(args.outbox), token, chat_id)
    project = common.project_name(args.project)

    if args.send_file is not None:
        return send_local_file(args, project)

    text = (stdin or sys.stdin).read()
    if not text.strip():
        print("ccask_send: no text to send", file=sys.stderr)
        return 1
    try:
        token, chat_id = common.load_config()
    except common.ConfigError as e:
        print(f"ccask_send: {e}", file=sys.stderr)
        return 2

    try:
        known, _ = common.known_projects()
    except Exception:
        known = []
    if project not in known:
        print(f"ccask_send: project {project} is offline. Replies can reach it if its "
              f"listener starts within 15 minutes.", file=sys.stderr)

    prefix = f"[{project}] "
    chunks = common.split_text(text, common.TG_LIMIT - common.utf16_len(prefix))
    for i, chunk in enumerate(chunks):
        try:
            res = common.call(token, "sendMessage",
                              {"chat_id": chat_id, "text": prefix + chunk}, 20)
            if not res.get("ok"):
                raise RuntimeError("Telegram returned ok=false")
        except Exception as e:
            reason = str(e) if isinstance(e, RuntimeError) else common.describe_error(e)
            print(f"ccask_send: Could not send the message ({reason}). Sent {i} of {len(chunks)} parts.",
                  file=sys.stderr)
            return 1
        try:
            common.record_sent(res["result"]["message_id"], project)
        except Exception:
            pass                        # Replies can still use the other routing rules.
    return 0


if __name__ == "__main__":
    sys.exit(main())
