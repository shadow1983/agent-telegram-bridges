"""Synthetic pairing used only by the Codex bridge tests."""

from unittest.mock import patch

OWNER_ID = 424242
BOT_USERNAME = "FixtureBridgeBot"


def pair_test_bot(test):
    for module in ("telegram_transport", "native_bridge", "native_dispatch", "native_queue", "native_send"):
        override = patch(module + ".OWNER_ID", OWNER_ID)
        override.start()
        test.addCleanup(override.stop)
    override = patch("telegram_transport.BOT_USERNAME", BOT_USERNAME)
    override.start()
    test.addCleanup(override.stop)
