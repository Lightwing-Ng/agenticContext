"""Exercise saved-view validation during an independent WeChat account refresh.

Code version: v1.0.1-codex.0
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import time
from tests.unittest_runtime import unittest

from app.core.chat_history_browser import ChatHistoryPage
from app.core.wechat_archive import wechat_archive_path
from app.core.wechat_browser_read import WechatBrowserReadService


class CheckpointReadTests(unittest.TestCase):
    def test_refresh_progress_does_not_invalidate_a_conversation(self):
        self.check_update("account_refresh_checkpoints/account-progress-example.snapshot", True)

    def test_published_archive_changes_still_invalidate_a_conversation(self):
        self.check_update("history.sqlite3", False)

    def test_nested_names_are_not_exempt_from_validation(self):
        self.check_update("other/account_refresh_checkpoints/data.json", False)

    def check_update(self, relative, accepted):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            history = wechat_archive_path(root)
            history.parent.mkdir(parents=True)
            history.touch()
            target = history.parent / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"initial")
            page = ChatHistoryPage(
                items=(), total_count=0, conversation_count=1, current_page=1, total_pages=1,
                messaging={"resource_index_status": "absent"},
            )

            def load(_parameters):
                target.write_bytes(b"changed during read")
                return page

            service = WechatBrowserReadService(root, loader=load, validator=lambda _: None)
            params = {"session": "wechat:" + "a" * 64, "chat_kind": "all"}
            try:
                _, job = service.acquire(params, wait=False)
                deadline = time.monotonic() + 5
                while job["state"] == "running" and time.monotonic() < deadline:
                    time.sleep(0.005)
                    job = service.status(job["task_id"])
                if accepted:
                    self.assertEqual(job["state"], "succeeded", job["message"])
                    target.write_bytes(b"updated again before opening the page")
                    self.assertIs(service.acquire(params, wait=False)[0], page)
                else:
                    self.assertEqual(job.get("reason"), "source_generation_changed")
            finally:
                service.shutdown()


if __name__ == "__main__":
    unittest.main()
