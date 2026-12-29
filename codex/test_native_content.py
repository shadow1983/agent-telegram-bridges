import unittest

from native_content import (
    DEFAULT_TITLE,
    NOTIFICATION_LIMIT,
    NOTIFICATION_TEXT,
    OPEN_CODEX,
    REPLY_LIMIT,
    decision_text,
    format_multipart_reply,
    format_notification,
    format_reply,
    public_item,
    safe_title,
)


class NativeContentTests(unittest.TestCase):
    def test_title_is_a_short_display_name_or_safe_fallback(self):
        self.assertEqual(safe_title("  Transit · Minimap "), "Transit · Minimap")
        for value in (
            None, "New chat", "Please check the data and find the error", "Task\nPrivate prompt",
            "x" * 61, "SAMPLE_API_KEY = fixture-secret", "/Users/example/work/Project",
            "https://example.org/title",
        ):
            with self.subTest(value=value):
                self.assertEqual(safe_title(value), DEFAULT_TITLE)

    def test_cyrillic_content_passes_through_with_sensitive_input_filtered(self):
        title = "\u041c\u0438\u043d\u0438\u043a\u0430\u0440\u0442\u0430"
        message = "\u0413\u043e\u0442\u043e\u0432\u043e."
        token = "\u0442\u043e\u043a\u0435\u043d: synthetic-short"
        self.assertEqual(
            format_notification(title, "completed", f"{message}\n{token}"),
            f"✅ {title} · Done\n\n{message}\n\n{OPEN_CODEX}",
        )
        self.assertEqual(safe_title(f"\u041f\u0440\u043e\u0432\u0435\u0440\u044c {title}"), DEFAULT_TITLE)
        secret = "\u0441\u0435\u043a\u0440\u0435\u0442"
        self.assertEqual(
            format_notification(title, "decision", f"{secret}?"),
            f"❓ {title} · Reply needed\n\n{NOTIFICATION_TEXT['decision']}",
        )

    def test_fallback_is_headed_and_safe_for_absent_or_suspicious_content(self):
        heading = "✅ Project · Done\n\n"
        for value in (None, 123, {}, " ", "\x00data", "\ud800", "<think>private</think>",
                      "TOKEN=fixture-secret", "-----BEGIN PRIVATE KEY-----\nfixture"):
            with self.subTest(value=value):
                self.assertEqual(
                    format_notification("Project", "completed", value),
                    heading + NOTIFICATION_TEXT["completed"],
                )

    def test_checks_credentials_after_display_markdown_is_removed(self):
        for value in ("**Password**: synthetic-short", "*Password*: synthetic-short", "`TOKEN`=synthetic-short",
                      "[**Password**](https://docs.python.org/): synthetic-short",
                      "[**API key**](https://docs.python.org/) was set. `secret`=synthetic-short"):
            with self.subTest(value=value):
                result = format_notification("Project", "completed", f"Verified.\n{value}")
                self.assertIn("Verified.", result)
                self.assertIn(OPEN_CODEX, result)
                self.assertNotIn("synthetic-short", result)

    def test_public_item_fails_closed_on_nested_and_top_level_markers(self):
        for flag in ("hidden", "isHidden", "is_hidden", "isSubagent", "is_subagent",
                     "secret", "isSecret", "is_secret", "internal", "isInternal", "approval"):
            with self.subTest(flag=flag):
                self.assertFalse(public_item({flag: True}))
                self.assertTrue(public_item({flag: False}))
                self.assertIsNone(decision_text([{"title": "Question?", "options": [
                    {"label": "Choice", "metadata": {flag: True}},
                ]}]))
        self.assertFalse(public_item({"visibility": "internal"}))
        self.assertFalse(public_item({"type": "approval"}))
        self.assertFalse(public_item({"is_hidden": "false"}))
        self.assertTrue(public_item({"visibility": "public"}))

    def test_renders_visible_summary_and_public_links_as_plain_text(self):
        result = format_notification(
            "Project", "completed",
            "## Result\n\n**Checks passed.** [Pull request](https://github.com/org/repo/pull/12).\n"
            "Documentation https://docs.python.org/3/library/index.html?fixture=secret#section",
        )
        self.assertIn("Result\n\nChecks passed. Pull request — https://github.com/org/repo/pull/12.", result)
        self.assertIn("https://docs.python.org/3/library/index.html#section", result)
        self.assertNotIn("fixture=secret", result)

    def test_omits_private_paths_credentials_and_dumps(self):
        result = format_notification(
            "Project", "completed",
            "Verified.\nSAMPLE_API_KEY=fixture-secret-01\n"
            "Authorization: Bearer fixture-secret-02\n"
            "Built from [/Users/fixture/Documents/build.py](</Users/fixture/My Project/build.py:5>).\n"
            "Result at https://gitlab.workspace-demo.com/org/repo.\n"
            "Result at https://user:fixture-secret-03@docs.python.org/repo.\n"
            "<tool-result>fixture-tool-output</tool-result>\n"
            "<oai-mem-citation>fixture-private-citation</oai-mem-citation>\n"
            "```bash\nfixture-shell-output\n```\n"
            "DEBUG: fixture-log-output\n"
            "    fixture-indented-output\n"
            "-----BEGIN OPENSSH PRIVATE KEY-----\nfixture-key-output\n-----END OPENSSH PRIVATE KEY-----\n"
            "Ready for review.\nTool output:\nfixture-final-dump",
        )
        self.assertIn("Verified.", result)
        self.assertIn("Ready for review.", result)
        self.assertIn(OPEN_CODEX, result)
        for value in ("fixture", "/Users", "My Project", "gitlab.workspace-demo.com", "Bearer",
                      "DEBUG", "PRIVATE KEY", "oai-mem-citation", "Tool output"):
            self.assertNotIn(value, result)

    def test_questions_read_only_prompts_and_choice_labels(self):
        questions = [{"question": "Which mode should I enable?", "header": "private header",
                      "options": [{"label": "Brief", "description": "private option"},
                                  {"label": "Full"}]}]
        text = decision_text(questions)
        result = format_notification("Project", "decision", text)
        self.assertEqual(result, "❓ Project · Reply needed\n\nWhich mode should I enable?\n• Brief\n• Full")
        self.assertEqual(format_reply("Project", text, decision=True), result)
        self.assertEqual(
            decision_text([{"title": "Mode?", "options": ["Brief", "Full"]}]),
            "Mode?\n• Brief\n• Full",
        )
        for value in (None, "", [], [None], [questions[0] | {"isSecret": True}],
                      [questions[0] | {"is_secret": True}], [questions[0] | {"options": "unsupported"}]):
            with self.subTest(value=value):
                self.assertIsNone(decision_text(value))
        self.assertNotIn("password", format_notification("Project", "decision", "Enter the password for access."))

    def test_provider_controls_fallback_and_continuation_copy(self):
        for provider in ("Claude", "Antigravity"):
            with self.subTest(provider=provider):
                result = format_notification(None, "decision", None, provider=provider)
                self.assertTrue(result.startswith(f"❓ {provider} chat · Reply needed"))
                self.assertIn(f"Open the {provider} chat", result)
                self.assertNotIn("Codex", result)
                reply = format_reply("Project", "Success.\nPASSWORD=fixture-credential", provider=provider)
                self.assertTrue(reply.endswith(f"See the {provider} chat for details."))
                self.assertNotIn("Codex", reply)

    def test_multipart_uses_transport_limit_and_still_sanitizes(self):
        reply = "This text is safe. " * 300
        multipart = format_multipart_reply("Project", reply + "\n**Password**: synthetic-short",
                                           provider="Antigravity")
        self.assertIn(reply.strip(), multipart)
        self.assertNotIn("synthetic-short", multipart)
        self.assertTrue(multipart.endswith("See the Antigravity chat for details."))
        self.assertNotIn(reply, format_multipart_reply("Project", reply, input_limit=100))

    def test_limits_preserve_a_substantive_headed_excerpt(self):
        body = "Verified and documented. " * 300
        notification = format_notification("Project", "completed", body)
        reply = format_reply("Project", body)
        self.assertLessEqual(len(notification), NOTIFICATION_LIMIT)
        self.assertLessEqual(len(reply), REPLY_LIMIT)
        self.assertGreater(len(reply), len(notification))
        for value in (notification, reply):
            self.assertTrue(value.startswith("✅ Project · Done\n\nVerified"))
            self.assertTrue(value.endswith(OPEN_CODEX))


if __name__ == "__main__":
    unittest.main()
