"""Tests for ccask_listen.py session routing and ccask_send.py with a fake Telegram API."""

import contextlib
import fcntl
import io
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import ccask_common as common
import ccask_listen as listen
import ccask_send as send
from fake_telegram import CHAT, OTHER_CHAT, TOKEN, TelegramTestCase
from test_ccask_characterization import CCASK, QUESTION, ask_event, nonce_of, run_ccask


class ListenBase(TelegramTestCase):
    def setUp(self):
        super().setUp()
        for name, value in (("YIELD_GAP", 0.05), ("LOCK_RETRY", 0.05),
                            ("ERROR_PAUSE", 0.05), ("INBOX_CHECK", 0.05)):
            p = mock.patch.object(listen, name, value)
            p.start()
            self.addCleanup(p.stop)
        common.write_json(listen.path("menu.json"), listen.BOT_COMMANDS)   # Menu already installed

    # --- Full listener flow ---
    def run_listen(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = listen.main(list(args), out=out)
        self.outputs += [out.getvalue(), err.getvalue()]
        return code, json.loads(out.getvalue()), err.getvalue()

    def start_listener(self, project, timeout=15):
        box = {"out": io.StringIO()}

        def body():
            box["code"] = listen.main(["--project", project, "--timeout", str(timeout)],
                                      out=box["out"])
        box["thread"] = threading.Thread(target=body, daemon=True)
        box["thread"].start()
        return box

    def result(self, box, wait=10):
        box["thread"].join(wait)
        self.assertFalse(box["thread"].is_alive(), 'listener did not finish')
        self.outputs.append(box["out"].getvalue())
        return json.loads(box["out"].getvalue())

    def wait_registered(self, n):
        for _ in range(200):
            if len(list(common.listeners_dir().glob("*.json"))) >= n:
                return
            time.sleep(0.02)
        self.fail('listeners did not register')

    # --- Router directly, without threads ---
    def fake_listener(self, project):
        """Register another session with a live PID that does not poll."""
        reg = common.listeners_dir() / f"{os.getpid()}-fake{project}.json"
        common.write_json(reg, {"pid": os.getpid(), "start": common.proc_start(os.getpid()),
                                "project": project})
        listen.touch_seen([project])
        return reg

    def poller(self):
        p = listen.Poller("123456:FAKE-TOKEN-must-never-be-printed", str(CHAT))
        self.addCleanup(p.close)
        return p

    def inbox(self, project):
        return [json.loads(f.read_text()) for f in
                sorted(common.inbox_dir(project).glob("*.json"))] \
            if common.inbox_dir(project).exists() else []

    def last_buttons(self):
        return [row[0] for row in self.tg.sent[-1]["reply_markup"]["inline_keyboard"]]

    def tap(self, label_part):
        btn = next(b for b in self.last_buttons() if label_part in b["text"])
        self.tg.add_callback(btn["callback_data"])

    def current(self):
        return common.read_json(listen.path("current.json"), {}).get("project")


class SingleListener(ListenBase):
    def test_free_text_from_our_chat(self):
        self.tg.add_message('  hello, Claude  ')
        code, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(code, 0)
        self.assertEqual(res["from"], "telegram")
        self.assertEqual(res["project"], "p")
        self.assertEqual(res["text"], 'hello, Claude')
        self.assertEqual(res["message_id"], 1)
        self.assertIsInstance(res["date"], int)
        self.assertEqual(self.tg.updates, [])            # Confirmed
        for _, payload in self.tg.calls:                 # Do not change allowed_updates
            self.assertNotIn("allowed_updates", payload)
        self.assertEqual(list(common.listeners_dir().glob("*.json")), [])  # Unregistered

    def test_project_defaults_to_cwd_name(self):
        self.tg.add_message("x")
        with mock.patch.object(os, "getcwd", return_value="/a/b/myproj"):
            _, res, _ = self.run_listen("--timeout", "5")
        self.assertEqual(res["project"], "myproj")

    def test_other_chats_ignored(self):
        self.tg.add_message("someone else's secret", chat_id=OTHER_CHAT)
        code, res, err = self.run_listen("--timeout", "1", "--project", "p")
        self.assertEqual((code, res), (0, {"from": "telegram", "project": "p", "text": None}))
        self.assertNotIn('secret', self.outputs[0] + err)
        self.assertEqual(self.inbox("p"), [])

    def test_ccask_callback_answered_stale_not_acted_on(self):
        self.tg.add_callback("abcd1234:0")               # Tap on a closed ccask.py question
        self.tg.add_message('text')
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], 'text')
        self.assertEqual([p.get("text") for p in self.tg.payloads("answerCallbackQuery")],
                         ['Expired'])
        for m in ("editMessageText", "sendMessage"):
            self.assertNotIn(m, self.tg.methods())

    def test_second_message_waits_in_inbox(self):
        self.tg.add_message('first')
        self.tg.add_message('second')
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], 'first')
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], 'second')
        _, res, _ = self.run_listen("--timeout", "1", "--project", "p")
        self.assertIsNone(res["text"])

    def test_no_duplicate_when_confirm_fails(self):
        self.tg.add_message('once')
        self.tg.fail_confirm = True
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], 'once')
        self.assertEqual(len(self.tg.updates), 1)        # Telegram still holds it
        self.tg.fail_confirm = False
        _, res, _ = self.run_listen("--timeout", "1", "--project", "p")
        self.assertIsNone(res["text"])                   # But not delivered twice
        self.assertEqual(oct(os.stat(listen.path("routed.json")).st_mode & 0o777), "0o600")

    def test_old_messages_ignored(self):
        self.tg.add_message('16 minutes ago', date=time.time() - 16 * 60)
        self.tg.add_message('14 minutes ago', date=time.time() - 14 * 60)
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], '14 minutes ago')

    def test_timeout(self):
        t0 = time.time()
        code, res, _ = self.run_listen("--timeout", "1", "--project", "p")
        self.assertEqual((code, res["text"]), (0, None))
        self.assertGreaterEqual(time.time() - t0, 1)
        self.assertLess(time.time() - t0, 4)

    def test_waits_while_question_holds_shared_lock(self):
        fd = os.open(str(common.shared_lock_path()), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)                   # ccask.py is asking a question
        self.tg.add_message('after the question')
        threading.Timer(1.0, lambda: fcntl.flock(fd, fcntl.LOCK_UN)).start()
        t0 = time.time()
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertGreaterEqual(time.time() - t0, 1.0)
        self.assertEqual(res["text"], 'after the question')
        self.assertEqual(self.tg.conflicts, 0)

    def test_missing_config(self):
        self.config.write_text("{}")
        code, res, err = self.run_listen("--timeout", "1", "--project", "p")
        self.assertEqual((code, res["text"], res["error"]), (1, None, "config"))
        self.assertIn("bot_token", err)


class Routing(ListenBase):
    """Router directly: inbox routing, recipient prompt, current project, and /sessions."""

    def setUp(self):
        super().setUp()
        self.fake_listener("alpha")
        self.fake_listener("beta")
        self.p = self.poller()

    def step(self):
        self.p.chunk(time.time() + 5)

    def test_reply_routes_to_sender_project(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(send.main(["--project", "beta"], stdin=io.StringIO('done')), 0)
        mid = 500                                        # First fake sendMessage
        self.tg.add_message('but why?', reply_to=mid)
        self.step()
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['but why?'])
        self.assertEqual(self.inbox("alpha"), [])

    def test_prefix_routes_and_strips(self):
        self.tg.add_message('/bet  run the tests')
        self.tg.add_message('ALPHA: and this')
        self.tg.add_message('/alp@MyBot third')
        self.step()
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['run the tests'])
        self.assertEqual([m["text"] for m in self.inbox("alpha")], ['and this', 'third'])

    def test_ambiguous_prefix_not_used(self):
        self.fake_listener("alpine")
        self.tg.add_message('al: to someone of two')       # alpha and alpine are ambiguous
        self.step()
        self.assertEqual(self.tg.sent[-1]["text"].split("\n")[0], 'Who should receive this?')

    def test_ask_tap_routes_and_becomes_current(self):
        self.tg.add_message('unaddressed')
        self.step()
        self.assertEqual(self.tg.sent[-1]["text"], 'Who should receive this?\n\nunaddressed')
        self.assertEqual({b["text"] for b in self.last_buttons()}, {"alpha", "beta"})
        self.assertEqual(self.inbox("alpha") + self.inbox("beta"), [])
        self.tap("beta")
        self.step()
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['unaddressed'])
        self.assertEqual(self.current(), "beta")
        self.assertIn("answerCallbackQuery", self.tg.methods())

        asked = len(self.tg.sent)                        # Continue without a question
        self.tg.add_message('and more')
        self.step()
        self.assertEqual(len(self.tg.sent), asked)
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['unaddressed', 'and more'])

    def test_untapped_ask_expires(self):
        with mock.patch.object(listen, "ASK_TTL", 0.5):
            self.tg.add_message("nobody's")
            self.step()
            time.sleep(0.6)
            self.step()
        self.assertEqual(self.inbox("alpha") + self.inbox("beta"), [])
        edits = [p for m, p in self.tg.calls if m == "editMessageText"]
        self.assertIn('Message undelivered. The recipient picker timed out', edits[-1]["text"])
        self.assertIn('Message undelivered. Send it again using', self.tg.sent[-1]["text"])
        self.assertEqual(self.p.pending(), {})
        self.tap_after_expiry()

    def tap_after_expiry(self):
        btn = self.tg.sent[0]["reply_markup"]["inline_keyboard"][0][0]
        self.tg.add_callback(btn["callback_data"])       # Late tap delivers nothing
        self.step()
        self.assertEqual(self.inbox("alpha") + self.inbox("beta"), [])

    def test_sessions_lists_marks_and_switches(self):
        listen.Poller.set_current(self.p, "alpha")
        self.tg.add_message("/sessions")
        self.step()
        self.assertIn("✅ alpha", self.tg.sent[-1]["text"])
        self.assertEqual([b["text"] for b in self.last_buttons()], ["✅ alpha", "beta"])
        self.tap("beta")
        self.step()
        self.assertEqual(self.current(), "beta")
        self.tg.add_message("/s")
        self.step()
        self.assertEqual([b["text"] for b in self.last_buttons()], ["alpha", "✅ beta"])
        self.tg.add_message('unaddressed')
        self.step()
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['unaddressed'])
        self.assertEqual(self.inbox("alpha"), [])      # /sessions is not delivered anywhere

    def test_current_expires_after_idle(self):
        common.write_json(listen.path("current.json"),
                          {"project": "alpha", "at": time.time() - 31 * 60})
        self.tg.add_message('unaddressed again')
        self.step()
        self.assertEqual(self.tg.sent[-1]["text"].split("\n")[0], 'Who should receive this?')

    def test_current_dropped_when_project_gone_15_min(self):
        listen.Poller.set_current(self.p, "alpha")
        for reg in common.listeners_dir().glob("*alpha.json"):
            reg.unlink()
        common.write_json(listen.path("seen.json"),
                          {"alpha": time.time() - 16 * 60, "beta": time.time()})
        self.fake_listener("gamma")
        self.tg.add_message('who for?')
        self.step()
        self.assertEqual(self.tg.sent[-1]["text"].split("\n")[0], 'Who should receive this?')
        self.assertEqual({b["text"] for b in self.last_buttons()}, {"beta", "gamma"})

    def test_reply_and_prefix_override_current_without_changing_it(self):
        listen.Poller.set_current(self.p, "alpha")
        with contextlib.redirect_stderr(io.StringIO()):
            send.main(["--project", "beta"], stdin=io.StringIO('question'))
        self.tg.add_message('reply to the message', reply_to=500)
        self.tg.add_message('beta: with a prefix')
        self.tg.add_message('unaddressed')
        self.step()
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['reply to the message', 'with a prefix'])
        self.assertEqual([m["text"] for m in self.inbox("alpha")], ['unaddressed'])
        self.assertEqual(self.current(), "alpha")

    def test_sessions_with_nobody(self):
        for reg in common.listeners_dir().glob("*.json"):
            reg.unlink()
        common.write_json(listen.path("seen.json"), {})
        self.tg.add_message("/sessions")
        self.step()
        self.assertEqual(self.tg.sent[-1]["text"], listen.NO_SESSIONS)

    def test_stale_registration_cleaned(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        ghost = common.listeners_dir() / f"{dead.pid}-ghost.json"
        common.write_json(ghost, {"pid": dead.pid, "start": "x", "project": "ghost"})
        listen.touch_seen(["ghost"])
        for reg in common.listeners_dir().glob("*beta.json"):
            reg.unlink()
        common.write_json(listen.path("seen.json"), {"alpha": time.time(), "ghost": time.time()})
        self.tg.add_message('to someone')
        self.step()
        self.assertFalse(ghost.exists())
        self.assertEqual([m["text"] for m in self.inbox("alpha")], ['to someone'])  # The only one


class Commands(ListenBase):
    """Bot commands and command menu: /session /status /help /start."""

    def setUp(self):
        super().setUp()
        self.p = self.poller()

    def step(self):
        self.p.chunk(time.time() + 5)

    def say(self, text, **extra):
        before = len(self.tg.sent)
        self.tg.add_message(text, **extra)
        self.step()
        return self.tg.sent[before:]

    def assert_only_reply(self, sent, text):
        self.assertEqual([m["text"] for m in sent], [text])
        self.assertNotIn("reply_markup", sent[0])
        for name in ("alpha", "beta"):
            self.assertEqual(self.inbox(name), [])

    def two(self):
        self.fake_listener("alpha")
        self.fake_listener("beta")

    def test_session_nobody(self):
        self.assert_only_reply(self.say("/session"), listen.NO_SESSIONS)

    def test_session_current(self):
        self.two()
        self.p.set_current("beta")
        at = common.read_json(listen.path("current.json"), {})["at"]
        self.assert_only_reply(self.say("/session"), 'Current session · beta')
        self.assertEqual(common.read_json(listen.path("current.json"), {})["at"], at)  # Not renewed

    def test_session_single(self):
        self.fake_listener("alpha")
        self.assert_only_reply(
            self.say("/session"),
            'Only one session is listening. Unaddressed messages go to alpha.')

    def test_session_not_chosen(self):
        self.two()
        self.assert_only_reply(self.say("/session"), 'Choose a current session with /sessions.')
        self.assertIsNone(self.current())

    def test_status_with_away(self):
        self.two()
        self.p.set_current("alpha")
        with mock.patch.object(listen, "away_status", return_value='Mode: off'):
            sent = self.say("/status")
        self.assert_only_reply(sent, 'Sessions listening on Telegram\n✅ alpha\n· beta'
                                     '\n\nNotifications · on\nMode: off')

    def test_status_without_away(self):
        self.two()
        with mock.patch.object(listen, "away_status", return_value=""):
            sent = self.say("/status")
        self.assert_only_reply(sent, 'Sessions listening on Telegram\n· alpha\n· beta'
                                     '\n\nNotifications · on')

    def test_status_nobody_and_busy_mark(self):
        with mock.patch.object(listen, "away_status", return_value=""):
            self.assert_only_reply(self.say("/status"),
                                   listen.NO_SESSIONS + '\n\nNotifications · on')
            self.fake_listener("alpha")
            common.write_json(listen.path("seen.json"),
                              {"alpha": time.time(), "gamma": time.time()})
            sent = self.say("/status")
        self.assertIn('· gamma (busy, ⏸)', sent[0]["text"])
        self.assertNotIn('Tap', sent[0]["text"])

    def test_notify_show_and_toggle(self):
        self.two()
        on, off = listen.NOTIFY_TEXTS[True], listen.NOTIFY_TEXTS[False]
        self.assert_only_reply(self.say("/notify"), on)          # Enabled by default
        self.assertFalse(common.notify_path().exists())
        for text, reply, state in (("/notify off", off, False), ("/notify", off, False),
                                   ("/Notify@SomeBot  ON ", on, True)):
            self.assert_only_reply(self.say(text), reply)
            self.assertEqual(common.read_json(common.notify_path(), None), {"on": state})
        with mock.patch.object(listen, "away_status", return_value=""):
            self.say("/notify off")
            self.assertTrue(self.say("/status")[0]["text"].endswith('Notifications · off'))

    def test_notify_bad_argument(self):
        self.two()
        for text in ('/notify yes', "/notify on now", "/notify\noff please"):
            self.assert_only_reply(self.say(text), listen.NOTIFY_USAGE)
        self.assertFalse(common.notify_path().exists())
        self.assertIn("/notify on|off", listen.HELP)
        self.assertIn({"command": "notify", "description": 'Task completion notifications'},
                      listen.BOT_COMMANDS)

    def test_away_status_runs_script(self):
        res = mock.Mock(stdout='  result \n')
        with mock.patch.object(listen.subprocess, "run", return_value=res) as run:
            self.assertEqual(listen.away_status(), 'result')
        self.assertEqual(run.call_args[0][0][1:], [str(listen.pathlib.Path(listen.__file__)
                                                       .with_name("ccask_away.py")), "status"])
        with mock.patch.object(listen.subprocess, "run", side_effect=OSError):
            self.assertEqual(listen.away_status(), "")

    def test_help_start_and_variants(self):
        self.two()
        for text in ("/help", "/start", "/help@SomeBot", "/HELP", "  /Start  "):
            self.assert_only_reply(self.say(text), listen.HELP)
        self.assertIn('/status — Show open sessions and where questions go', listen.HELP)

    def test_sessions_and_s_unchanged(self):
        self.two()
        self.p.set_current("alpha")
        sent = self.say("/sessions")
        self.assertEqual([b["text"] for b in self.last_buttons()], ["✅ alpha", "beta"])
        self.assertIn('Tap', sent[0]["text"])
        sent = self.say("/S@SomeBot")
        self.assertEqual([b["text"] for b in self.last_buttons()], ["✅ alpha", "beta"])
        self.assertEqual(self.inbox("alpha") + self.inbox("beta"), [])

    def test_captioned_photo_with_command_is_not_a_command(self):
        self.two()
        self.p.set_current("alpha")
        sent = self.say(None, caption="/help", photo=[{"file_id": "x"}])
        self.assertEqual(sent, [])
        self.assertEqual([(m["text"], m.get("has_attachment")) for m in self.inbox("alpha")],
                         [("/help", True)])

    def test_forwarded_command_is_plain_text(self):
        self.two()
        self.p.set_current("alpha")
        sent = self.say("/status", forward_origin={"type": "user"})
        self.assertEqual(sent, [])
        self.assertEqual([(m["text"], m.get("forwarded")) for m in self.inbox("alpha")],
                         [("/status", True)])

    def test_command_with_text_is_routed(self):
        self.two()
        self.assertEqual(self.say('/status hello'), [self.tg.sent[0]])   # Recipient prompt
        self.assertEqual(self.tg.sent[0]["text"].split("\n")[0], 'Who should receive this?')
        self.p.set_current("alpha")
        self.assertEqual(self.say('/status hello'), [])
        self.assertEqual([m["text"] for m in self.inbox("alpha")], ['/status hello'])
        self.assertEqual(self.say('/beta hello'), [])
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['hello'])

    def test_temporary_send_error_retries_command(self):
        self.tg.fail_send_at = 0
        self.tg.send_error = 500
        self.tg.add_message("/help")
        self.step()
        self.assertEqual(self.tg.sent[0]["text"], listen.HELP)       # An attempt was made
        self.step()
        self.assertEqual([m["text"] for m in self.tg.sent], [listen.HELP, listen.HELP])

    # --- Command menu ---
    def test_ensure_menu_once(self):
        listen.path("menu.json").unlink()
        listen.ensure_menu(TOKEN)
        self.assertEqual(self.tg.methods(), ["setMyCommands", "setChatMenuButton"])
        self.assertEqual(self.tg.payloads("setMyCommands"), [{"commands": listen.BOT_COMMANDS}])
        self.assertEqual(self.tg.payloads("setChatMenuButton"),
                         [{"menu_button": {"type": "commands"}}])
        self.assertEqual(common.read_json(listen.path("menu.json"), None), listen.BOT_COMMANDS)
        listen.ensure_menu(TOKEN)
        self.assertEqual(len(self.tg.calls), 2)

    def test_ensure_menu_changed_list_is_resent(self):
        common.write_json(listen.path("menu.json"), [{"command": "old", "description": "x"}])
        listen.ensure_menu(TOKEN)
        self.assertEqual(self.tg.methods(), ["setMyCommands", "setChatMenuButton"])

    def test_ensure_menu_failure_is_silent_and_unmarked(self):
        listen.path("menu.json").unlink()
        self.tg.fail_menu = True
        listen.ensure_menu(TOKEN)
        self.assertEqual(self.tg.methods(), ["setMyCommands"])
        self.assertFalse(listen.path("menu.json").exists())

    def test_postman_registers_menu(self):
        listen.path("menu.json").unlink()
        self.tg.add_message('hello')
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], 'hello')
        self.assertEqual(self.tg.methods()[:2], ["setMyCommands", "setChatMenuButton"])
        self.assertEqual(common.read_json(listen.path("menu.json"), None), listen.BOT_COMMANDS)


def load_ccask_functions():
    """Access ccask.py functions without running main(); the hook script cannot be imported directly."""
    src = pathlib.Path(CCASK).read_text(encoding="utf-8")
    ns = {"__name__": "ccask_functions"}
    exec(compile(src[:src.index("\ndef main(")], CCASK, "exec"), ns)
    return ns


class Daemon(ListenBase):
    """ccask_listen.py --daemon: persistent router without a project."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(listen, "away_status", return_value="")
        patch.start()
        self.addCleanup(patch.stop)
        err = mock.patch.object(sys, "stderr", io.StringIO())
        err.start()
        self.addCleanup(err.stop)

    def start_listener(self, project, timeout=15):
        box = super().start_listener(project, timeout)
        self.addCleanup(self.halt, box)          # The thread must not outlive the test
        return box

    def start_daemon(self, *flags):
        box = {"out": io.StringIO()}

        def body():
            box["code"] = listen.main(["--daemon"], out=box["out"])
        box["thread"] = threading.Thread(target=body, daemon=True)
        box["thread"].start()
        self.addCleanup(self.halt, box)          # On startup with any test path
        return box

    def halt(self, box):
        """Stop the thread: while the flag is set, EVERY getUpdates returns 401.
        Fail the test if the thread does not exit, avoiding a live daemon in another HOME."""
        if self.tg.get_error_always is None:
            self.tg.get_error_always = 401
        box["thread"].join(10)
        self.assertFalse(box["thread"].is_alive(), 'thread did not finish')

    def stop(self, box):
        """Stop the daemon and return its exit code. stdout must be empty."""
        self.halt(box)
        self.assertEqual(box["out"].getvalue(), "")
        return box["code"]

    def wait_for(self, cond, what='condition'):
        for _ in range(300):
            if cond():
                return
            time.sleep(0.02)
        self.fail(f"timed out: {what}")

    def test_answers_commands_and_notes_nobody(self):
        box = self.start_daemon()
        self.tg.add_message("/help")
        self.tg.add_message("/status")
        self.tg.add_message('hello')
        self.wait_for(lambda: len(self.tg.sent) >= 3, 'three bot messages')
        texts = [m["text"] for m in self.tg.sent]
        self.assertEqual(texts[0], listen.HELP)
        self.assertEqual(texts[1], listen.NO_SESSIONS + '\n\nNotifications · on')
        self.assertEqual(texts[2], '⚠️ Message undelivered. No open sessions.')
        self.assertEqual(self.stop(box), 0)

    def test_plain_text_reaches_listener_daemon_stays_postman(self):
        box = self.start_daemon()
        self.wait_for(lambda: "getUpdates" in self.tg.methods(), 'daemon became the router')
        lb = self.start_listener("alpha", timeout=10)
        self.wait_registered(2)
        self.tg.add_message('hello, alpha')
        self.assertEqual(self.result(lb)["text"], 'hello, alpha')
        self.assertTrue(box["thread"].is_alive())
        self.assertEqual(self.tg.conflicts, 0)
        self.assertEqual(self.stop(box), 0)

    def test_registration_is_not_a_project(self):
        ns = load_ccask_functions()
        box = self.start_daemon()
        self.wait_registered(1)
        regs = list(common.listeners_dir().glob("*.json"))
        self.assertEqual([r.name for r in regs], [f"{os.getpid()}-daemon.json"])
        info = common.read_json(regs[0], None)
        self.assertEqual(set(info), {"pid", "start", "started"})
        self.assertTrue(ns["listeners_running"]())
        self.assertEqual(common.known_projects(), ([], set()))
        self.assertEqual(self.stop(box), 0)
        self.assertEqual(list(common.listeners_dir().glob("*.json")), [])

    def test_waits_for_poller_lock_then_takes_over(self):
        holder = common.open_lock(listen.path("poller.lock"))
        self.assertTrue(common.try_lock(holder))
        try:
            box = self.start_daemon()
            self.wait_registered(1)
            time.sleep(0.3)
            self.assertEqual(self.tg.calls, [])          # Waits without polling Telegram
            self.assertTrue(box["thread"].is_alive())
        finally:
            os.close(holder)                             # Router listener stopped
        self.wait_for(lambda: "getUpdates" in self.tg.methods(), 'daemon acquired the lock')
        self.assertEqual(self.stop(box), 0)

    def test_fatal_error_exits_3_without_stdout(self):
        self.tg.get_error_always = 401
        box = self.start_daemon()
        self.assertEqual(self.stop(box), 0)          # Restarting will not help because launchd leaves it alone
        self.assertIn("error=unauthorized", sys.stderr.getvalue())
        self.assertEqual(list(common.listeners_dir().glob("*.json")), [])

    def test_exit_codes_by_error(self):
        for code, want in ((401, 0), (403, 0), (404, 0), (409, 3)):
            self.tg.get_error_always = code
            box = self.start_daemon()
            self.assertEqual(self.stop(box), want, code)
            self.tg.get_error_always = None
        out = io.StringIO()                          # Without --daemon, always 3 and JSON
        self.tg.get_error_always = 401
        self.assertEqual(listen.main(["--timeout", "5", "--project", "p"], out=out), 3)
        self.assertEqual(json.loads(out.getvalue())["error"], "unauthorized")

    def test_menu_retried_without_restart(self):
        listen.path("menu.json").unlink()
        self.tg.fail_menu = True
        with mock.patch.object(listen, "MENU_RETRY", 0.1):
            box = self.start_daemon()
            self.wait_for(lambda: "setMyCommands" in self.tg.methods(), 'first attempt')
            self.assertFalse(listen.path("menu.json").exists())
            self.tg.fail_menu = False
            self.wait_for(lambda: listen.path("menu.json").exists(), 'repeat registration')
            self.assertEqual(common.read_json(listen.path("menu.json"), None),
                             listen.BOT_COMMANDS)
            self.assertTrue(box["thread"].is_alive())
            self.assertEqual(self.stop(box), 0)

    def test_project_named_status(self):
        self.fake_listener("status")
        box = self.start_daemon()
        self.tg.add_message("/status hi")
        self.tg.add_message("/status")
        self.wait_for(lambda: self.inbox("status") and self.tg.sent, 'both messages')
        self.assertEqual([m["text"] for m in self.inbox("status")], ["hi"])
        self.assertEqual(len(self.tg.sent), 1)
        self.assertTrue(self.tg.sent[0]["text"].startswith('Sessions listening on Telegram'))
        self.assertEqual(self.stop(box), 0)

    def test_missing_config_exits_1_without_stdout(self):
        self.config.unlink()
        out = io.StringIO()
        self.assertEqual(listen.main(["--daemon"], out=out), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("ccask_listen:", sys.stderr.getvalue())

    def test_registers_menu_when_becoming_postman(self):
        listen.path("menu.json").unlink()
        box = self.start_daemon()
        self.wait_for(lambda: listen.path("menu.json").exists(), 'menu')
        self.assertEqual(common.read_json(listen.path("menu.json"), None), listen.BOT_COMMANDS)
        self.assertEqual(self.stop(box), 0)

    def test_project_less_registration_in_common(self):
        self.fake_listener("alpha")
        reg = common.listeners_dir() / f"{os.getpid()}-daemon.json"
        common.write_json(reg, {"pid": os.getpid(), "start": common.proc_start(os.getpid()),
                                "started": time.time()})
        self.assertEqual(common.live_projects(), {"alpha"})
        self.assertTrue(reg.exists())                    # Leave the live session alone
        self.assertEqual(common.known_projects(), (["alpha"], {"alpha"}))
        listen.tidy()
        self.assertTrue(reg.exists())


class CcaskMenuCommands(ListenBase):
    """A menu command during a question is not an answer."""

    config_extra = {"wait_timeout_sec": 2}

    def setUp(self):
        super().setUp()
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))

    def ask_with(self, *texts):
        def script(p):
            if "reply_markup" in p:
                for t in texts:
                    self.tg.add_message(t, reply_to=self.tg.last_sent_message_id)
        self.tg.on_send = script
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        return json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"]

    def test_command_spooled_when_listeners_running(self):
        self.fake_listener("alpha")
        answers = self.ask_with("/status", 'my own option')
        self.assertEqual(answers, {'Which option?': 'my own option'})
        spooled = [common.read_json(f, {}) for f in common.spool_dir().glob("*.json")]
        self.assertEqual([u["message"]["text"] for u in spooled], ["/status"])

    def test_command_ignored_without_listeners(self):
        answers = self.ask_with("/help@SomeBot", 'my own option')
        self.assertEqual(answers, {'Which option?': 'my own option'})
        self.assertFalse(common.spool_dir().exists() and list(common.spool_dir().glob("*.json")))

    def test_notify_with_argument_is_not_an_answer(self):
        answers = self.ask_with("/notify off", 'my own option')
        self.assertEqual(answers, {'Which option?': 'my own option'})

    def test_command_with_text_is_still_an_answer(self):
        self.assertEqual(self.ask_with('/status hello'), {'Which option?': '/status hello'})

    def test_command_patterns_identical(self):
        ns = load_ccask_functions()
        ccask_re = ns["COMMAND_RE"]
        self.assertEqual((ccask_re.pattern, ccask_re.flags),
                         (listen.COMMAND_RE.pattern, listen.COMMAND_RE.flags))
        self.assertEqual(ns["FORWARD_KEYS"], listen.FORWARD_KEYS)

    def test_forwarded_command_is_spooled_even_when_replying_to_question(self):
        self.fake_listener("alpha")

        def script(p):
            if "reply_markup" in p:
                message_id = self.tg.last_sent_message_id
                self.tg.add_message("/status", reply_to=message_id, forward_origin={"type": "user"})
                self.tg.add_message('my own option', reply_to=message_id)
        self.tg.on_send = script
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {'Which option?': 'my own option'})
        spooled = [common.read_json(f, {})["message"] for f in common.spool_dir().glob("*.json")]
        self.assertEqual([(m["text"], m["forward_origin"]) for m in spooled],
                         [("/status", {"type": "user"})])

    def test_end_to_end_command_during_question(self):
        """With the daemon running, defer /status during a question and route the answer to the question.
        The router then answers /status once without putting it in an inbox."""
        reg = common.listeners_dir() / f"{os.getpid()}-daemon.json"
        common.write_json(reg, {"pid": os.getpid(), "start": common.proc_start(os.getpid()),
                                "started": time.time()})
        self.fake_listener("alpha")

        def script(p):
            if "reply_markup" in p and 'Which' in p["text"]:
                self.tg.add_message("/status")
                self.tg.add_message('my own option', reply_to=self.tg.last_sent_message_id)
        self.tg.on_send = script
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {'Which option?': 'my own option'})
        self.assertEqual(len(list(common.spool_dir().glob("*.json"))), 1)
        self.tg.on_send = None
        before = len(self.tg.sent)
        p = self.poller()
        with mock.patch.object(listen, "away_status", return_value=""):
            for _ in range(3):
                p.chunk(time.time() + 2)
        replies = [m["text"] for m in self.tg.sent[before:]]
        self.assertEqual(replies, ['Sessions listening on Telegram\n· alpha'
                                   '\n\nNotifications · on'])
        self.assertEqual(self.inbox("alpha"), [])
        self.assertEqual(list(common.spool_dir().glob("*.json")), [])


class TwoSessions(ListenBase):
    """Real listeners running in threads."""

    def test_reply_routes_to_right_listener(self):
        with contextlib.redirect_stderr(io.StringIO()):
            send.main(["--project", "beta"], stdin=io.StringIO('my report'))
        a = self.start_listener("alpha", timeout=3)
        b = self.start_listener("beta", timeout=10)
        self.wait_registered(2)
        self.tg.add_message('thanks', reply_to=500)
        self.assertEqual(self.result(b)["text"], 'thanks')
        self.assertIsNone(self.result(a)["text"])
        self.assertEqual(self.tg.conflicts, 0)

    def test_poller_exit_hands_over_nothing_lost_or_doubled(self):
        a = self.start_listener("alpha", timeout=15)
        b = self.start_listener("beta", timeout=15)
        self.wait_registered(2)
        self.tg.add_message('alpha: one')
        self.tg.add_message('beta: two')
        self.tg.add_message('alpha: three')                # Remains in alpha's inbox
        ra, rb = self.result(a), self.result(b)
        self.assertEqual((ra["text"], rb["text"]), ('one', 'two'))
        c = self.start_listener("alpha", timeout=5)
        self.assertEqual(self.result(c)["text"], 'three')
        d = self.start_listener("beta", timeout=1)
        self.assertIsNone(self.result(d)["text"])
        self.assertEqual(self.tg.conflicts, 0)

    def test_handover_when_poller_leaves_first(self):
        a = self.start_listener("alpha", timeout=15)
        self.wait_registered(1)
        time.sleep(0.2)                                  # alpha is the router
        b = self.start_listener("beta", timeout=15)
        self.wait_registered(2)
        self.tg.add_message('alpha: go away')
        self.assertEqual(self.result(a)["text"], 'go away')
        self.tg.add_message('beta: you are the router now')
        self.assertEqual(self.result(b)["text"], 'you are the router now')

    def test_inbox_kept_for_listener_started_later(self):
        with contextlib.redirect_stderr(io.StringIO()):
            send.main(["--project", "beta"], stdin=io.StringIO('went to think'))
        a = self.start_listener("alpha", timeout=3)
        self.wait_registered(1)
        self.tg.add_message('and here is the answer', reply_to=500)
        time.sleep(0.5)
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['and here is the answer'])
        b = self.start_listener("beta", timeout=5)
        self.assertEqual(self.result(b)["text"], 'and here is the answer')
        self.assertIsNone(self.result(a)["text"])


class SharingWithCcask(ListenBase):
    """A listener and the real ccask.py share one fake bot."""

    config_extra = {"wait_timeout_sec": 6}

    def go_away(self):
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        listen.YIELD_GAP = 0.3                   # Time window in which ccask.py acquires the lock

    def test_tap_reaches_question_text_reaches_listener(self):
        self.go_away()

        def tap(p):
            if "reply_markup" in p and p["reply_markup"]["inline_keyboard"]:
                self.tg.add_callback(nonce_of(p) + ":0")
        self.tg.on_send = tap
        box = self.start_listener("p", timeout=20)
        self.wait_registered(1)
        time.sleep(0.3)

        hook_out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(hook_out)
        self.assertEqual(json.loads(hook_out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {'Which option?': 'First'})
        self.assertTrue(box["thread"].is_alive())        # Listener did not receive the tap
        self.tg.add_message('and now a question for you')
        self.assertEqual(self.result(box)["text"], 'and now a question for you')
        self.assertEqual(self.tg.conflicts, 0)

    def test_free_text_answer_not_redelivered_to_listener(self):
        self.go_away()
        self.tg.on_send = lambda p: self.tg.add_message('my own option', reply_to=self.tg.last_sent_message_id) \
            if "reply_markup" in p else None
        box = self.start_listener("p", timeout=4)
        self.wait_registered(1)
        time.sleep(0.3)
        hook_out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(hook_out)
        self.assertEqual(json.loads(hook_out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {'Which option?': 'my own option'})
        self.assertIsNone(self.result(box)["text"])

    def test_ccask_drain_and_question_pass_listener_updates_on(self):
        """Text queued before the question and recipient taps during it are preserved."""
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        self.fake_listener("alpha")
        self.fake_listener("beta")
        common.write_json(listen.path("pending.json"), {"m1": {
            "kind": "ask", "projects": ["alpha", "beta"], "message_id": 9,
            "expires": time.time() + 60,
            "item": {"update_id": 1, "message_id": 1, "date": int(time.time()), "text": 'waiting'}}})
        self.tg.add_message('beta: arrived before the question')   # ccask.py will not discard it

        def script(p):
            if "reply_markup" in p:
                self.tg.add_callback("route:m1:0", message_id=9)  # Tap the recipient prompt for alpha
                self.tg.add_callback(nonce_of(p) + ":1")
        self.tg.on_send = script
        hook_out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(hook_out)
        self.assertEqual(json.loads(hook_out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {'Which option?': 'Second'})
        self.assertEqual(len(list(common.spool_dir().glob("*.json"))), 2)

        self.tg.on_send = None
        p = self.poller()
        p.chunk(time.time() + 5)
        self.assertEqual([m["text"] for m in self.inbox("beta")], ['arrived before the question'])
        self.assertEqual([m["text"] for m in self.inbox("alpha")], ['waiting'])
        self.assertEqual(list(common.spool_dir().glob("*.json")), [])


class SendTests(TelegramTestCase):
    def run_send(self, text, *args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = send.main(list(args), stdin=io.StringIO(text))
        self.outputs.append(err.getvalue())
        return code, err.getvalue()

    def test_short_with_prefix_and_recorded(self):
        code, _ = self.run_send('answer *as is*', "--project", "p")
        self.assertEqual(code, 0)
        self.assertEqual(self.tg.sent, [{"chat_id": str(CHAT), "text": '[p] answer *as is*'}])
        self.assertEqual(common.sent_project(500), "p")

    def test_split_at_4096_each_prefixed(self):
        code, _ = self.run_send("a" * 5000, "--project", "p")
        self.assertEqual(code, 0)
        self.assertEqual([len(p["text"]) for p in self.tg.sent], [4096, 912])
        self.assertTrue(all(p["text"].startswith("[p] ") for p in self.tg.sent))
        self.assertTrue(all("parse_mode" not in p for p in self.tg.sent))
        self.assertEqual((common.sent_project(500), common.sent_project(501)), ("p", "p"))

    def test_split_counts_utf16_and_prefers_newline(self):
        chunks = common.split_text("😀" * 3000)          # Two UTF-16 units per character
        self.assertEqual([len(c) for c in chunks], [2048, 952])
        text = "x" * 3000 + "\n" + "y" * 3000
        self.assertEqual(common.split_text(text), ["x" * 3000 + "\n", "y" * 3000])
        self.assertEqual("".join(common.split_text("b" * 9000)), "b" * 9000)

    def test_empty_stdin(self):
        code, _ = self.run_send("  \n", "--project", "p")
        self.assertEqual(code, 1)
        self.assertEqual(self.tg.calls, [])

    def test_failure_reports_without_token(self):
        self.tg.fail_send_at = 1
        code, err = self.run_send("z" * 5000, "--project", "p")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 400", err)
        self.assertIn('1 of 2', err)


if __name__ == "__main__":
    unittest.main()
