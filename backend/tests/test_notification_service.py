import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services import notification_service


class TelegramNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_formats_and_escapes_message_with_details_and_topic(self):
        response = MagicMock()
        client = MagicMock()
        client.post = AsyncMock(return_value=response)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock(return_value=None)

        with (
            patch.object(notification_service.httpx, "AsyncClient", return_value=context),
            patch.object(notification_service, "_get_server_name", return_value="host<&"),
        ):
            await notification_service.send_telegram(
                "token",
                "chat",
                "42",
                "WARNING",
                "Mount **media<&>** failed",
                {"Mount Point": "/mnt/<media>&", "Issue": "I/O <error>"},
            )

        args, kwargs = client.post.await_args
        self.assertEqual(args[0], "https://api.telegram.org/bottoken/sendMessage")
        self.assertEqual(kwargs["data"]["chat_id"], "chat")
        self.assertEqual(kwargs["data"]["message_thread_id"], "42")
        self.assertEqual(kwargs["data"]["parse_mode"], "HTML")
        self.assertEqual(kwargs["timeout"], 10)
        text = kwargs["data"]["text"]
        self.assertIn("⚠️ <b>NFS-MergerFS Manager</b>\n\n", text)
        self.assertIn("📊 <b>Status:</b> WARNING", text)
        self.assertIn("🖥 <b>Server:</b> host&lt;&amp;", text)
        self.assertIn("ℹ️ <b>Meldung:</b> Mount <b>media&lt;&amp;&gt;</b> failed", text)
        self.assertIn("📂 <b>Mount Point:</b> /mnt/&lt;media&gt;&amp;", text)
        self.assertIn("❌ <b>Issue:</b> I/O &lt;error&gt;", text)
        self.assertIn("\n\n🕐 <i>", text)
        response.raise_for_status.assert_called_once()

    async def test_no_details_or_topic(self):
        client = MagicMock()
        client.post = AsyncMock(return_value=MagicMock())
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=client)
        context.__aexit__ = AsyncMock(return_value=None)

        with (
            patch.object(notification_service.httpx, "AsyncClient", return_value=context),
            patch.object(notification_service, "_get_server_name", return_value="host"),
        ):
            await notification_service.send_telegram(
                "token", "chat", "", "INFO", "Test message"
            )

        data = client.post.await_args.kwargs["data"]
        self.assertNotIn("message_thread_id", data)
        self.assertIn("ℹ️ <b>Meldung:</b> Test message\n\n🕐", data["text"])


if __name__ == "__main__":
    unittest.main()
