"""真实 Docker 集成测试。每个用例启动自己的本机服务和临时 SQLite。"""

import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection, RemoteDisconnected
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from agent_app.sandbox import sandbox_execution, sandbox_files
from agent_app.sandbox.docker import MANAGED_CONTAINER_LABEL


class SandboxServiceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sandbox-manager-test-")
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "sessions.sqlite3"
        self.log = Path(temporary.name) / "server.log"
        self.process = None
        self.addCleanup(self.remove_test_containers)
        self.addCleanup(self.stop_service)

    def start_service(self, idle_ttl=60, *, command_timeout=5):
        with self.log.open("w") as log_file:
            self.process = subprocess.Popen(
                [
                    sys.executable, "-B", "-m", "agent_app.sandbox.service", "--port", "0", "--db", str(self.database),
                    "--idle-ttl", str(idle_ttl), "--command-timeout", str(command_timeout),
                ],
                stdout=log_file, stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.process.poll() is None:
            match = re.search(r"监听 (http://127\.0\.0\.1:\d+)", self.log.read_text())
            if match:
                self.base_url = match.group(1)
                return
            time.sleep(0.05)
        self.fail("服务未启动\n" + self.log.read_text())

    def stop_service(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)

    def remove_test_containers(self):
        if not self.database.exists():
            return
        with closing(sqlite3.connect(self.database)) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'sessions'").fetchone()
            records = list(db.execute("SELECT container_name FROM sessions")) if table else []
        for (name,) in records:
            ids = subprocess.check_output(
                ["docker", "container", "ls", "-aq", "--no-trunc", "--filter",
                 f"label={MANAGED_CONTAINER_LABEL}={name}"],
                text=True, timeout=10,
            ).split()
            if ids:
                subprocess.run(["docker", "rm", "--force", *ids], check=True, timeout=10, stdout=subprocess.DEVNULL)

    def request(self, method, path="/sandboxes/demo", body=None, *, content_type="application/json"):
        """提交测试请求，返回状态码和 JSON 或原始文件。"""
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        request = Request(
            self.base_url + path,
            data=body,
            headers={"Content-Type": content_type},
            method=method,
        )
        try:
            response = build_opener(ProxyHandler({})).open(request, timeout=15)
        except HTTPError as error:
            response = error
        with response:
            if response.headers.get_content_type() == "application/json":
                return response.status, json.load(response)
            return response.status, response.read()

    def create(self, session_id="demo"):
        """申请就绪沙箱并返回容器 ID。"""
        status, body = self.request("POST", "/sandboxes", {"session_id": session_id})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "ready")
        return body["container_id"]

    def execute(self, code, session_id="demo"):
        """在指定会话执行代码并返回执行结果。"""
        status, body = self.request("POST", f"/sandboxes/{session_id}/exec", {"code": code})
        self.assertEqual(status, 200, body)
        return body

    def wait_for_execution(self):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with closing(sqlite3.connect(self.database)) as db:
                state = db.execute("SELECT state FROM sessions WHERE session_id = 'demo'").fetchone()
            if state == ("executing",):
                return
            time.sleep(0.05)
        self.fail("服务未进入 executing\n" + self.log.read_text())

    def test_parallel_create_and_restart_reuse_container(self):
        self.start_service()
        with ThreadPoolExecutor(max_workers=6) as callers:
            first, *rest = callers.map(lambda _: self.create(), range(6))
        self.assertTrue(first)
        self.assertEqual(rest, [first] * 5)
        self.assertEqual(self.execute("open('report.txt', 'w').write('5050')")["exit_code"], 0)
        syntax_error = self.execute("print(")
        self.assertEqual(syntax_error["state"], "failed")
        self.assertNotEqual(syntax_error["exit_code"], 0)
        self.assertIn("SyntaxError", syntax_error["stderr"])
        self.stop_service()

        self.start_service()
        status, body = self.request("GET")
        self.assertEqual(status, 200)
        self.assertEqual(body["container_id"], first)
        self.assertTrue(body["container_running"])
        self.assertEqual(self.create(), first)
        self.assertEqual(self.execute("print(open('report.txt').read())")["stdout"], "5050\n")
        for _ in range(2):
            self.assertEqual(self.request("DELETE")[0], 200)
        self.assertEqual(self.request("GET")[0], 404)

    def test_idle_collection_waits_for_execution(self):
        self.start_service(idle_ttl=2)
        container_id = self.create()
        with ThreadPoolExecutor(max_workers=1) as callers:
            result = callers.submit(self.execute, "import time; time.sleep(3.2); print('finished')")
            self.wait_for_execution()
            time.sleep(2.1)
            running = subprocess.check_output(
                ["docker", "inspect", "--format", "{{.State.Running}}", container_id],
                text=True, timeout=10,
            )
            self.assertEqual(running.strip(), "true")
            self.assertEqual(result.result(timeout=8)["stdout"], "finished\n")
        self.assertEqual(self.request("GET")[0], 200)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.request("GET")[0] == 404:
                break
            time.sleep(0.2)
        else:
            self.fail("空闲容器未被回收\n" + self.log.read_text())
        self.assertNotEqual(
            subprocess.run(["docker", "inspect", container_id], capture_output=True, timeout=10).returncode, 0
        )

    def test_interrupted_execution_requires_explicit_release(self):
        self.start_service()
        container_id = self.create()
        with ThreadPoolExecutor(max_workers=1) as callers:
            response = callers.submit(
                self.request, "POST", "/sandboxes/demo/exec",
                {"execution_id": "interrupted-1", "code": "import time; time.sleep(3.2)"},
            )
            self.wait_for_execution()
            self.process.kill()
            self.process.wait(timeout=5)
            with self.assertRaises((RemoteDisconnected, ConnectionResetError, URLError)):
                response.result(timeout=8)

        self.start_service(idle_ttl=1)
        time.sleep(1.2)
        status, body = self.request("GET")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "interrupted")
        self.assertEqual(body["container_id"], container_id)
        status, outcome = self.request("GET", "/sandboxes/demo/executions/interrupted-1")
        self.assertEqual(status, 200, outcome)
        self.assertEqual(outcome["state"], "interrupted")
        self.assertIsNone(outcome["exit_code"])
        status, outcome = self.request("POST", "/sandboxes/demo/exec", {
            "execution_id": "interrupted-1", "code": "import time; time.sleep(3.2)",
        })
        self.assertEqual(status, 409, outcome)
        self.assertEqual(outcome["state"], "interrupted")
        self.assertEqual(self.request("POST", "/sandboxes", {"session_id": "demo"})[0], 409)
        self.assertEqual(self.request("DELETE")[0], 200)
        self.assertEqual(self.request("GET")[0], 404)

    def test_disconnected_client_can_resume_query_without_running_again(self):
        """验证客户端主动断开后，使用同一执行 ID 不会重复写文件。"""
        self.start_service()
        self.create()
        body = {
            "execution_id": "write-once",
            "code": "import time; time.sleep(1.5)\nwith open('writes.txt', 'a') as file:\n    file.write('one\\n')",
        }
        exec_path = "/sandboxes/demo/exec"
        execution_path = "/sandboxes/demo/executions/write-once"
        with closing(HTTPConnection(self.base_url.removeprefix("http://"), timeout=3)) as client:
            client.request("POST", exec_path, json.dumps(body), {"Content-Type": "application/json"})
            self.wait_for_execution()
            status, outcome = self.request("GET", execution_path)
            self.assertEqual((status, outcome["state"]), (200, "running"))

        status, outcome = self.request("POST", exec_path, body)
        self.assertEqual((status, outcome["state"]), (200, "succeeded"))
        self.assertEqual(self.request("GET", execution_path), (200, outcome))
        self.assertEqual(self.execute("print(open('writes.txt').read(), end='')")["stdout"], "one\n")
        status, _ = self.request("POST", exec_path, {**body, "code": "print('different')"})
        self.assertEqual(status, 409)

    def test_distinguishes_missing_package_and_bounds_output(self):
        """验证 Python 错误归类，以及两个输出流分别截断。"""
        self.start_service()
        self.create()
        result = self.execute("import sandbox_study_missing_package")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["infrastructure_error"], "")
        self.assertIn("ModuleNotFoundError", result["stderr"])
        result = self.execute("import sys; print('a' * 20000); print('b' * 20000, file=sys.stderr)")
        self.assertEqual(result["state"], "succeeded")
        for stream in ("stdout", "stderr"):
            self.assertEqual(len(result[stream].encode()), sandbox_execution.OUTPUT_LIMIT)
            self.assertTrue(result[f"{stream}_truncated"])

    def test_bash_reuses_workspace_and_execution_id(self):
        """验证 Bash 在会话工作区运行，重复提交和跨类型提交都不会重跑。"""
        self.start_service()
        self.create()
        path = "/sandboxes/demo/commands"
        body = {"execution_id": "bash-write", "command": "[[ $PWD == /workspace ]] && printf 'one\\n' >> note.txt"}
        status, result = self.request("POST", path, body)
        self.assertEqual((status, result["state"], result["exit_code"]), (200, "succeeded", 0))
        self.assertEqual(self.request("POST", path, body), (200, result))
        self.assertEqual(self.request("GET", "/sandboxes/demo/executions/bash-write"), (200, result))
        self.assertEqual(self.request("POST", path, {**body, "command": "printf 'two\\n'"})[0], 409)
        self.assertEqual(self.request("POST", "/sandboxes/demo/exec", {
            "execution_id": body["execution_id"], "code": body["command"],
        })[0], 409)
        status, result = self.request("POST", path, {"command": "cat note.txt"})
        self.assertEqual((status, result["stdout"]), (200, "one\n"))
        self.create("other")
        status, result = self.request("POST", "/sandboxes/other/commands", {"command": "test ! -e note.txt"})
        self.assertEqual((status, result["state"]), (200, "succeeded"))

    def test_named_artifacts_survive_container_release(self):
        """具名产物限于输出目录，并在容器释放后按会话列出和下载。"""
        self.start_service()
        self.create()
        command = "mkdir -p output; printf 'result' > output/summary.txt; ln -s /etc/hostname output/link"
        self.assertEqual(self.request("POST", "/sandboxes/demo/commands", {"command": command})[1]["state"], "succeeded")
        endpoint = "/sandboxes/demo/artifacts/files"
        for invalid in ("../summary.txt", "link", "/etc/hostname"):
            self.assertEqual(self.request("POST", endpoint, {"filename": invalid})[0], 400)
        status, report = self.request("POST", endpoint, {"filename": "summary.txt"})
        self.assertEqual((status, report["filename"], report["size_bytes"]), (201, "summary.txt", 6))
        artifact_id = report["artifact_id"]
        self.assertEqual(self.request("DELETE")[0], 200)
        status, listing = self.request("GET", "/sandboxes/demo/artifacts")
        self.assertEqual(status, 200)
        self.assertEqual([(x["artifact_id"], x["filename"], x["size_bytes"]) for x in listing["artifacts"]],
                         [(artifact_id, "summary.txt", 6)])
        self.assertEqual(self.request("GET", f"/sandboxes/demo/artifacts/{artifact_id}"), (200, b"result"))
        self.assertEqual(self.request("GET", "/sandboxes/other/artifacts")[1]["artifacts"], [])
        self.assertEqual(self.request("GET", f"/sandboxes/other/artifacts/{artifact_id}")[0], 404)

    def test_bash_rejects_invalid_input_and_reports_bounded_failure(self):
        """验证参数校验，以及 Bash 非零退出仍返回独立的有界输出。"""
        self.start_service()
        self.create()
        path = "/sandboxes/demo/commands"
        for invalid in ({"code": "print(1)"}, {"command": " "}, {"command": "\x00"},
                        {"command": "\ud800"}, {"command": "pwd", "cwd": "/"}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request("POST", path, invalid)[0], 400)
        command = "python3 -c \"import sys; print('a' * 20000); print('b' * 20000, file=sys.stderr)\"; exit 7"
        status, result = self.request("POST", path, {"command": command})
        self.assertEqual((status, result["state"], result["exit_code"]), (200, "failed", 7))
        self.assertEqual(result["infrastructure_error"], "")
        for stream, char in (("stdout", "a"), ("stderr", "b")):
            self.assertEqual(result[stream], char * sandbox_execution.OUTPUT_LIMIT)
            self.assertTrue(result[f"{stream}_truncated"])

    def test_bash_timeout_removes_container_and_preserves_result(self):
        """验证 Bash 按指定时限清理容器，清理后仍能查询执行结果。"""
        self.start_service(command_timeout=2)
        container_id = self.create()
        status, result = self.request("POST", "/sandboxes/demo/commands", {
            "execution_id": "bash-slow", "command": "sleep 10",
        })
        self.assertEqual((status, result["state"], result["exit_code"]), (502, "timed_out", None))
        self.assertIn("超过 2 秒", result["infrastructure_error"])
        self.assertEqual(self.request("GET", "/sandboxes/demo/executions/bash-slow"), (200, result))
        self.assertEqual(self.request("GET")[0], 404)
        self.assertNotEqual(subprocess.run(["docker", "inspect", container_id], capture_output=True,
                                           timeout=10).returncode, 0)

    def test_missing_container_rejects_execution_before_recording_intent(self):
        """验证旧绑定仍在、容器已丢失时，不会启动这次执行。"""
        self.start_service()
        container_id = self.create()
        subprocess.run(["docker", "rm", "-f", container_id], check=True, capture_output=True, timeout=10)
        self.assertEqual(self.request("GET")[1]["state"], "missing")
        status, _ = self.request("POST", "/sandboxes/demo/exec", {
            "execution_id": "no-container", "code": "print(1)",
        })
        self.assertEqual(status, 409)
        self.assertEqual(self.request("GET", "/sandboxes/demo/executions/no-container")[0], 404)

    def test_timeout_removes_container_and_keeps_published_report(self):
        """验证超时后容器清理、执行结果查询和容器外报告的寿命。"""
        self.start_service()
        container_id = self.create()
        result = self.execute("from pathlib import Path; Path('output').mkdir(); "
                              "Path('output/report.txt').write_text('already published')")
        self.assertEqual(result["exit_code"], 0)
        status, report = self.request("POST", "/sandboxes/demo/artifacts")
        self.assertEqual(status, 201)
        artifact_path = f"/sandboxes/demo/artifacts/{report['artifact_id']}"
        status, result = self.request("POST", "/sandboxes/demo/exec", {
            "execution_id": "slow", "code": "import time; time.sleep(10)",
        })
        self.assertEqual((status, result["state"]), (502, "timed_out"))
        self.assertIsNone(result["exit_code"])
        self.assertEqual(self.request("GET", "/sandboxes/demo/executions/slow"), (200, result))
        self.assertEqual(self.request("GET")[0], 404)
        self.assertEqual(self.request("POST", "/sandboxes/demo/exec", {"code": "print(1)"})[0], 404)
        self.assertNotEqual(subprocess.run(["docker", "inspect", container_id],
                                           capture_output=True, timeout=10).returncode, 0)
        self.assertEqual(self.request("GET", artifact_path), (200, b"already published"))

    def test_report_download_survives_container_deletion_and_service_restart(self):
        """验证同名报告分别发布，以及回收后的下载和显式导入。"""
        self.start_service()
        report_code = (
            "import csv\n"
            "from pathlib import Path\n"
            "with Path('input/input.csv').open() as source:\n"
            "    total = sum(int(row['value']) for row in csv.DictReader(source))\n"
            "Path('output').mkdir()\n"
            "Path('output/report.txt').write_text(f'total={total}\\n')\n"
            "Path('output/draft.txt').write_text('not published')\n"
        )
        downloads = {}
        for session_id, csv_data in [("a", b"value\n10\n20\n"), ("b", b"value\n40\n")]:
            self.create(session_id)
            base = f"/sandboxes/{session_id}"
            status, body = self.request("POST", f"{base}/input", csv_data, content_type="text/csv")
            self.assertEqual(status, 200, body)
            self.assertEqual(body["path"], "/workspace/input/input.csv")
            result = self.execute(report_code, session_id)
            self.assertEqual(result["exit_code"], 0, result)
            status, body = self.request("POST", f"{base}/artifacts")
            self.assertEqual(status, 201, body)
            downloads[session_id] = body["artifact_id"]

        self.assertNotEqual(downloads["a"], downloads["b"])
        artifact = f"/sandboxes/a/artifacts/{downloads['a']}"
        self.assertEqual(self.request("GET", artifact), (200, b"total=30\n"))
        self.assertEqual(self.request("GET", f"/sandboxes/b/artifacts/{downloads['b']}"), (200, b"total=40\n"))
        self.assertEqual(self.request("GET", f"/sandboxes/b/artifacts/{downloads['a']}")[0], 404)
        self.assertEqual(self.request("DELETE", "/sandboxes/a")[0], 200)
        self.stop_service()
        self.start_service()
        self.assertEqual(self.request("GET", "/sandboxes/a")[0], 404)
        self.assertEqual(self.request("GET", artifact), (200, b"total=30\n"))

        self.create("a")
        status, body = self.request("POST", f"{artifact}/restore")
        self.assertEqual(status, 200, body)
        result = self.execute(
            "from pathlib import Path; print(Path('input/report.txt').read_text().strip()); "
            "print(Path('output/draft.txt').exists())", "a",
        )
        self.assertEqual(result["stdout"], "total=30\nFalse\n", result)

    def test_rejected_files_do_not_publish_artifacts(self):
        """验证 CSV 大小和可发布报告类型、大小的限制。"""
        self.start_service()
        self.create()
        input_path = "/sandboxes/demo/input"
        publish_path = "/sandboxes/demo/artifacts"
        self.assertEqual(self.request("POST", input_path, b"value\n10\n")[0], 415)
        self.assertEqual(self.request("POST", input_path, b"x" * 32769, content_type="text/csv")[0], 413)
        self.assertEqual(self.request("POST", publish_path)[0], 404)
        result = self.execute("from pathlib import Path; Path('output').mkdir(); "
                              "Path('output/report.txt').symlink_to('/etc/hostname')")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(self.request("POST", publish_path)[0], 400)
        result = self.execute("from pathlib import Path; report = Path('output/report.txt'); "
                              "report.unlink(); report.write_bytes(b'x' * 1048577)")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(self.request("POST", publish_path)[0], 413)
        self.assertFalse(self.database.with_name(f"{self.database.name}.artifacts").exists())


class ArtifactStorageTest(unittest.TestCase):
    def test_interrupted_publication_leaves_no_downloadable_file(self):
        """验证写完临时文件后发布失败时不会留下半份报告。"""
        with tempfile.TemporaryDirectory() as temporary:
            storage = Path(temporary)
            with patch.object(sandbox_files.os, "replace", side_effect=OSError("publication failed")):
                with self.assertRaises(OSError):
                    sandbox_files.publish_report(storage, "demo", b"report contents")
            self.assertEqual(list((storage / "demo").iterdir()), [])


class ExecutionRunnerTest(unittest.TestCase):
    def test_docker_error_has_no_python_exit_code(self):
        """验证 Docker 执行通道失败不会冒充 Python 非零退出。"""
        failure = subprocess.CompletedProcess([], 1, b"", b"Cannot connect to the Docker daemon")
        with patch.object(sandbox_execution.subprocess, "run", return_value=failure):
            result = sandbox_execution.run_python(SimpleNamespace(container_id="example"), "print(1)")
        self.assertEqual(result.state, "infrastructure_error")
        self.assertIsNone(result.exit_code)
        self.assertIn("Docker daemon", result.infrastructure_error)


if __name__ == "__main__":
    unittest.main()
