"""验证导出失败后仍能离线下载 OpenSandbox 产物。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agent_app.artifacts import download_artifact, publish_local
from agent_app.conversation import Conversation, ConversationError
from agent_app.utils.task_files import TaskFileError


class LocalArtifactTest(unittest.TestCase):
    def test_export_conflict_preserves_downloadable_bytes_for_the_same_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "conversations.sqlite3"
            destination = root / "output" / "summary.bin"
            destination.parent.mkdir()
            destination.write_bytes(b"existing")
            content = b"\x00\xff\n"
            sandbox = SimpleNamespace(read_output_file=lambda _: content, trace=None)

            conversation = Conversation(database, "demo")
            try:
                with self.assertRaisesRegex(TaskFileError, "artifact_id=[0-9a-f]{32}"):
                    publish_local(sandbox, conversation, "summary.bin", destination)
                record, = conversation.local_artifacts()
                self.assertEqual(record["size_bytes"], len(content))
                self.assertEqual(destination.read_bytes(), b"existing")
            finally:
                conversation.close()

            conversation = Conversation(database, "demo")
            other = Conversation(database, "other")
            try:
                downloaded = download_artifact(conversation, record["artifact_id"], str(root / "retry"), None)
                self.assertEqual(downloaded.name, destination.name)
                self.assertEqual(downloaded.read_bytes(), content)
                with self.assertRaises(ConversationError):
                    download_artifact(other, record["artifact_id"], str(root / "other"), None)
            finally:
                other.close()
                conversation.close()
