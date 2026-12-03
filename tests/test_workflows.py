import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from services.likes import Likes
from services.reports import export_records, report_markdown, statistics, summarize, weekly
from sources.files import preview_file
from sources.windows import ConnectionChanged, Post, WeChatWindow, connection_report, read_profile
from storage import Archive, Filters, Record, timestamp

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class WorkflowTest(unittest.TestCase):
    def test_delete_only_selected_moment_and_refresh_author_counts(self):
        from tempfile import TemporaryDirectory
        from storage import Record
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "test.sqlite3")
            rows = [Record("demo", "one", "作者", "作者", "", i, "text", str(i),
                           "test", str(i), {}) for i in (1, 2)]
            archive.ingest("moments", rows)
            archive.ingest("messages", rows)
            selected = archive.query("moments")[:1]
            self.assertEqual(archive.delete_moments(selected), 1)
            reopened = Archive(archive.path)
            self.assertEqual([r["body"] for r in reopened.query("moments")], ["1"])
            self.assertEqual(len(reopened.query("messages")), 2)
            self.assertEqual(reopened.scopes("moments")[0]["count"], 1)
            self.assertEqual(reopened.delete_moments(selected), 0)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.archive = Archive(self.folder / "test.sqlite3")

    def chat(self):
        return preview_file(EXAMPLES / "moect-chat.json", "sample_account").records

    def test_report_history_respects_selected_account(self):
        ids = [self.archive.save_summary("moments", Filters(account=name), "test", {})
               for name in ("甲", "乙", "")]
        self.archive.save_summary("messages", Filters(account="甲"), "test", {})
        for name, expected in [("甲", ids[:1]), ("乙", ids[1:2]), ("空账号", []), ("", ids[::-1])]:
            with self.subTest(account=name):
                self.assertEqual([r["id"] for r in self.archive.summaries("moments", name)], expected)

    def test_chat_preview_repeat_stats_and_export(self):
        records = self.chat()
        self.assertEqual(self.archive.query("messages"), [])
        self.assertEqual(self.archive.ingest("messages", records), 5)
        self.assertEqual(self.archive.ingest("messages", records), 0)
        rows = self.archive.query("messages", Filters(start="2026-11-30", end="2026-11-30"))
        self.assertEqual(len(rows), 5)
        self.assertEqual(len(self.archive.query("messages", Filters(keyword="收到了。"))), 2)
        info = statistics(rows)
        self.assertEqual(info["coverage"]["count"], 5)
        self.assertEqual(info["hours"], {"09:00": 5})
        self.assertEqual(info["senders"][0]["name"], "小林")
        self.assertEqual(self.archive.evidence(), [])
        self.assertEqual(len(self.archive.context(rows[2]["ref"])), 5)
        raw = self.folder / "records.json"
        export_records("messages", rows, raw)
        imported = preview_file(raw)
        self.assertEqual(len(imported.records), 5)
        self.assertEqual(self.archive.ingest("messages", imported.records), 0)
        markdown = self.folder / "records.md"
        export_records("messages", rows, markdown)
        self.assertIn("决定周三用版本 A 做演示。", markdown.read_text(encoding="utf-8"))

    def test_payload_identity_and_system_evidence(self):
        path = self.folder / "direct.json"
        item = {"time": "2026-12-01 07:30", "session": "private_friend", "sender": "小林",
                "text": "收到", "kind": "text"}
        status = {**item, "kind": "system", "text": "你还不是他（她）朋友。需要发送朋友验证。"}
        path.write_text(json.dumps({"messages": [item, item, status, {}]}, ensure_ascii=False), encoding="utf-8")
        result = preview_file(path, "account")
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(self.archive.ingest("messages", result.records), 3)
        self.assertEqual(self.archive.ingest("messages", result.records), 0)
        self.assertEqual(len(self.archive.query("messages", Filters(keyword="收到"))), 2)
        evidence = self.archive.evidence()
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["body"], status["text"])
        self.assertEqual(evidence[0]["status"], "需朋友验证 · 待复核")

    def test_transaction_rolls_back_on_invalid_record(self):
        normal = self.chat()[0]
        broken = Record("bad", None, "", "", "", normal.ts, "", "", "mock", "test", {})
        with self.assertRaises(Exception):
            self.archive.ingest("messages", [normal, broken])
        self.assertEqual(self.archive.query("messages"), [])
        self.assertEqual(self.archive.accounts(), [])

    def test_moments_owner_media_links_and_weekly(self):
        with self.assertRaisesRegex(ValueError, "账号"):
            preview_file(EXAMPLES / "moect-moments.json", "another_account")
        result = preview_file(EXAMPLES / "moect-moments.json")
        self.assertEqual(self.archive.ingest(result.dataset, result.records), 2)
        rows = self.archive.query("moments")
        self.assertEqual(rows[0]["details"]["media_status"], ["missing"])
        report = weekly(rows)
        self.assertEqual(report["coverage"]["count"], 2)
        self.assertIn("图片动态", report_markdown(report))
        self.assertIn("https://example.com/hike", report_markdown(report))
        self.assertIn("出游与户外", report_markdown(report))

    def test_api_summary_presets_and_http_response(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread
        from services.reports import API_PROVIDERS, ApiSummary

        payloads = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                payloads.append((self.path, self.headers.get("Authorization"), data))
                if data["model"] == "rate-limited":
                    self.send_error(429)
                    return
                document = {"topics": [], "decisions": [], "tasks": []}
                content = "```json\n" + json.dumps(document) + "\n```"
                self.send_response(200)
                self.end_headers()
                choice = {"message": {"content": content}}
                if data["model"] == "truncated":
                    choice.update(finish_reason="length", message={"content": "{"})
                self.wfile.write(json.dumps({"choices": [choice]}).encode())

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                for provider, (base, default, _) in API_PROVIDERS.items():
                    with self.subTest(provider=provider):
                        address = f"http://127.0.0.1:{server.server_port}/v1"
                        api = ApiSummary(provider, default or "fixture", address, "dummy")
                        self.assertEqual(api.url, (base or address) + "/chat/completions")
                        # Exercise the provider's request against the same local HTTP server.
                        api.url = address + "/chat/completions"
                        self.assertEqual(api.complete([{"id": "M1", "text": "demo"}])["topics"], [])
                        path, auth, data = payloads[-1]
                        self.assertEqual((path, auth, data["model"]), ("/v1/chat/completions", "Bearer dummy", api.model))
                        self.assertEqual(json.loads(data["messages"][-1]["content"])[0]["id"], "M1")
                for model, hint in [("truncated", "长度上限"), ("rate-limited", "HTTP 429")]:
                    with self.subTest(model=model), self.assertRaisesRegex(RuntimeError, hint):
                        ApiSummary("自定义", model, address, "dummy").complete([])
            finally:
                server.shutdown()
                worker.join()

    def test_summary_rejects_out_of_scope_refs_and_preserves_deadline(self):
        self.archive.ingest("messages", self.chat())
        records = self.archive.query("messages", Filters(keyword="负责"))
        ref = records[0]["ref"]

        def complete(batch):
            return {"topics": [{"text": "伪造引用", "source_ids": ["M999"]}],
                    "decisions": [{"text": "不合格", "source_ids": [ref, 1]}],
                    "tasks": [{"text": "整理演示材料", "owner": "小周", "deadline": "周二下午 5 点",
                               "source_ids": [ref, ref]},
                              {"text": "补充演示", "owner": "Alice", "deadline": "12月8日", "source_ids": [ref]}]}

        report = summarize(records, SimpleNamespace(model="test", complete=complete))
        self.assertEqual(report["excluded"], 2)
        self.assertEqual(report["tasks"][0]["deadline"], "周二下午 5 点")
        self.assertEqual(report["tasks"][0]["source_ids"], [ref])
        self.assertEqual(report["tasks"][1]["owner"], "未明确")
        self.assertEqual(report["tasks"][1]["deadline"], "未明确")
        number = self.archive.save_summary("messages", Filters(), "test", report)
        self.assertEqual(self.archive.summary(number), report)

    def test_like_allowlist_duplicates_and_queue_replay(self):
        t = timestamp("2026-11-30 11:30")
        item = Post("allowed_id", "同名好友", t, "正文")
        other = Post("different_id", "同名好友", t, "正文")
        photo = Post("allowed_id", "同名好友", t + 1, "")
        state = SimpleNamespace(posts=[item, item, other, photo], calls=0, binding=("binding",))

        def action(_target, _binding, _stopped):
            state.calls += 1
            return "done", "模拟复核为已赞"

        adapter = SimpleNamespace(account="account", profile_id="test", action=action,
                                  read_posts=lambda: (state.binding, state.posts, 0))
        likes = Likes(self.archive, adapter, {"allowed_id"})
        self.assertEqual([row[1] for row in likes.preview()[1]], ["review", "review", "review"])
        state.posts = [item, other, photo]
        with self.assertRaises(ConnectionChanged):
            likes.execute(item, ("wrong_account",), lambda: False)
        with self.assertRaises(ConnectionChanged):
            likes.execute(other, state.binding, lambda: False)
        self.assertEqual(likes.execute(item, state.binding, lambda: False)[0], "done")
        self.assertEqual(likes.preview()[1][0][1], "done")
        with self.assertRaises(ConnectionChanged):
            likes.execute(item, state.binding, lambda: False)
        self.assertEqual(state.calls, 1)

    def test_like_state_requires_recognized_accessible_label(self):
        def row(label):
            return SimpleNamespace(element_info=SimpleNamespace(automation_id="target", control_type="Button"),
                                   is_visible=lambda: True, is_enabled=lambda: True,
                                   window_text=lambda: label)
        rules = {"like": {"auto_id": "target"}, "unlike": {"auto_id": "target"}}
        card = SimpleNamespace(descendants=lambda: [row("取消赞")])
        self.assertTrue(WeChatWindow.state(card, rules)[1])
        card.descendants = lambda: [row("删除")]
        with self.assertRaises(ConnectionChanged):
            WeChatWindow.state(card, rules)

    def test_connection_reports_detected_version_even_when_minimized(self):
        report = {"session": 1, "unlocked": True,
                  "processes": [{"filename": "Weixin.exe", "pid": 2, "session": 1, "version": "4.1.15.13"}],
                  "windows": [{"name": "微信", "visible": True, "minimized": True}]}
        text = connection_report(report, "4.2.1.11")
        self.assertIn("4.1.15.13", text)
        self.assertIn("已最小化", text)
        self.assertIn("与当前微信版本不符", text)
        self.assertIn("当前没有检测到", connection_report(report | {"processes": [], "windows": []}))
        main = report["windows"][0] | {"minimized": False, "elements": [{"control_type": "Pane"}]}
        current = report | {"windows": [main], "processes": report["processes"] * 2}
        self.assertEqual(connection_report(current).count("4.1.15.13"), 1)
        self.assertIn("缺少实时提取或点赞所需的控件", connection_report(current))

    def test_profile_accepts_actual_4x_version(self):
        path = self.folder / "profile.json"
        for version in ("4.1.15.13", "4.2.1.11"):
            path.write_text(json.dumps({"version": version, "account_id": "example"}), encoding="utf-8")
            self.assertEqual(read_profile(path)["version"], version)
        path.write_text(json.dumps({"version": "3.9.11.17", "account_id": "example"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "实际微信 4.x"):
            read_profile(path)


if __name__ == "__main__":
    unittest.main()
