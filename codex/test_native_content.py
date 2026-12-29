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
        self.assertEqual(safe_title("  Транспорт · Миникарта "), "Транспорт · Миникарта")
        for value in (
            None, "Новый чат", "Проверь данные и найди ошибку", "Task\nPrivate prompt",
            "x" * 61, "SAMPLE_API_KEY = fixture-secret", "/Users/example/work/Project",
            "https://example.org/title",
        ):
            with self.subTest(value=value):
                self.assertEqual(safe_title(value), DEFAULT_TITLE)

    def test_fallback_is_headed_and_safe_for_absent_or_suspicious_content(self):
        heading = "✅ Проект · Готово\n\n"
        for value in (None, 123, {}, " ", "\x00data", "\ud800", "<think>private</think>",
                      "TOKEN=fixture-secret", "-----BEGIN PRIVATE KEY-----\nfixture"):
            with self.subTest(value=value):
                self.assertEqual(
                    format_notification("Проект", "completed", value),
                    heading + NOTIFICATION_TEXT["completed"],
                )

    def test_checks_credentials_after_display_markdown_is_removed(self):
        for value in ("**Password**: synthetic-short", "*Password*: synthetic-short", "`TOKEN`=synthetic-short",
                      "[**Password**](https://docs.python.org/): synthetic-short",
                      "[**API key**](https://docs.python.org/) was set. `secret`=synthetic-short"):
            with self.subTest(value=value):
                result = format_notification("Проект", "completed", f"Проверено.\n{value}")
                self.assertIn("Проверено.", result)
                self.assertIn(OPEN_CODEX, result)
                self.assertNotIn("synthetic-short", result)

    def test_public_item_fails_closed_on_nested_and_top_level_markers(self):
        for flag in ("hidden", "isHidden", "is_hidden", "isSubagent", "is_subagent",
                     "secret", "isSecret", "is_secret", "internal", "isInternal", "approval"):
            with self.subTest(flag=flag):
                self.assertFalse(public_item({flag: True}))
                self.assertTrue(public_item({flag: False}))
                self.assertIsNone(decision_text([{"title": "Вопрос?", "options": [
                    {"label": "Выбор", "metadata": {flag: True}},
                ]}]))
        self.assertFalse(public_item({"visibility": "internal"}))
        self.assertFalse(public_item({"type": "approval"}))
        self.assertFalse(public_item({"is_hidden": "false"}))
        self.assertTrue(public_item({"visibility": "public"}))

    def test_renders_visible_summary_and_public_links_as_plain_text(self):
        result = format_notification(
            "Проект", "completed",
            "## Результат\n\n**Проверки прошли.** [Пул-реквест](https://github.com/org/repo/pull/12).\n"
            "Документация https://docs.python.org/3/library/index.html?fixture=secret#section",
        )
        self.assertIn("Результат\n\nПроверки прошли. Пул-реквест — https://github.com/org/repo/pull/12.", result)
        self.assertIn("https://docs.python.org/3/library/index.html#section", result)
        self.assertNotIn("fixture=secret", result)

    def test_omits_private_paths_credentials_and_dumps(self):
        result = format_notification(
            "Проект", "completed",
            "Проверено.\nSAMPLE_API_KEY=fixture-secret-01\n"
            "Authorization: Bearer fixture-secret-02\n"
            "Собрано из [/Users/fixture/Documents/build.py](</Users/fixture/My Project/build.py:5>).\n"
            "Результат в https://gitlab.workspace-demo.com/org/repo.\n"
            "Результат в https://user:fixture-secret-03@docs.python.org/repo.\n"
            "<tool-result>fixture-tool-output</tool-result>\n"
            "<oai-mem-citation>fixture-private-citation</oai-mem-citation>\n"
            "```bash\nfixture-shell-output\n```\n"
            "DEBUG: fixture-log-output\n"
            "    fixture-indented-output\n"
            "-----BEGIN OPENSSH PRIVATE KEY-----\nfixture-key-output\n-----END OPENSSH PRIVATE KEY-----\n"
            "Готово к проверке.\nTool output:\nfixture-final-dump",
        )
        self.assertIn("Проверено.", result)
        self.assertIn("Готово к проверке.", result)
        self.assertIn(OPEN_CODEX, result)
        for value in ("fixture", "/Users", "My Project", "gitlab.workspace-demo.com", "Bearer",
                      "DEBUG", "PRIVATE KEY", "oai-mem-citation", "Tool output"):
            self.assertNotIn(value, result)

    def test_questions_read_only_prompts_and_choice_labels(self):
        questions = [{"question": "Какой режим включить?", "header": "private header",
                      "options": [{"label": "Краткий", "description": "private option"},
                                  {"label": "Полный"}]}]
        text = decision_text(questions)
        result = format_notification("Проект", "decision", text)
        self.assertEqual(result, "❓ Проект · Нужен ответ\n\nКакой режим включить?\n• Краткий\n• Полный")
        self.assertEqual(format_reply("Проект", text, decision=True), result)
        self.assertEqual(
            decision_text([{"title": "Режим?", "options": ["Краткий", "Полный"]}]),
            "Режим?\n• Краткий\n• Полный",
        )
        for value in (None, "", [], [None], [questions[0] | {"isSecret": True}],
                      [questions[0] | {"is_secret": True}], [questions[0] | {"options": "unsupported"}]):
            with self.subTest(value=value):
                self.assertIsNone(decision_text(value))
        self.assertNotIn("секрет", format_notification("Проект", "decision", "Введите секрет для доступа."))

    def test_provider_controls_fallback_and_continuation_copy(self):
        for provider in ("Claude", "Antigravity"):
            with self.subTest(provider=provider):
                result = format_notification(None, "decision", None, provider=provider)
                self.assertTrue(result.startswith(f"❓ Чат {provider} · Нужен ответ"))
                self.assertIn(f"Откройте чат {provider}", result)
                self.assertNotIn("Codex", result)
                reply = format_reply("Проект", "Успех.\nPASSWORD=fixture-credential", provider=provider)
                self.assertTrue(reply.endswith(f"Подробности в чате {provider}."))
                self.assertNotIn("Codex", reply)

    def test_multipart_uses_transport_limit_and_still_sanitizes(self):
        reply = "Есть безопасный текст. " * 300
        multipart = format_multipart_reply("Проект", reply + "\n**Password**: synthetic-short",
                                           provider="Antigravity")
        self.assertIn(reply.strip(), multipart)
        self.assertNotIn("synthetic-short", multipart)
        self.assertTrue(multipart.endswith("Подробности в чате Antigravity."))
        self.assertNotIn(reply, format_multipart_reply("Проект", reply, input_limit=100))

    def test_limits_preserve_a_substantive_headed_excerpt(self):
        body = "Проверено и задокументировано. " * 300
        notification = format_notification("Проект", "completed", body)
        reply = format_reply("Проект", body)
        self.assertLessEqual(len(notification), NOTIFICATION_LIMIT)
        self.assertLessEqual(len(reply), REPLY_LIMIT)
        self.assertGreater(len(reply), len(notification))
        for value in (notification, reply):
            self.assertTrue(value.startswith("✅ Проект · Готово\n\nПроверено"))
            self.assertTrue(value.endswith(OPEN_CODEX))


if __name__ == "__main__":
    unittest.main()
