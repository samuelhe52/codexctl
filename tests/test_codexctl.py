import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import codexctl  # noqa: E402

TEST_ROLES = """
default_role = "implementer"

[roles.implementer]
model = "impl-model"
effort = "high"
tier = "default"

[roles.review]
model = "review-model"
effort = "xhigh"
tier = "default"

[roles.runner]
model = "runner-model"
effort = "low"
tier = "priority"
"""


def write_roles(text):
    """Point codexctl at a fresh config dir holding `text` as roles.toml (None: no file)."""
    d = tempfile.mkdtemp()
    os.environ["XDG_CONFIG_HOME"] = d
    if text is not None:
        os.makedirs(os.path.join(d, "codexctl"))
        with open(os.path.join(d, "codexctl", "roles.toml"), "w") as f:
            f.write(text)


# Never read the developer's real roles.toml.
write_roles(TEST_ROLES)


def server_frame(opcode, payload, fin=True):
    n = len(payload)
    hdr = bytes([(0x80 if fin else 0) | opcode])
    if n < 126:
        hdr += bytes([n])
    elif n < 65536:
        hdr += bytes([126]) + struct.pack(">H", n)
    else:
        hdr += bytes([127]) + struct.pack(">Q", n)
    return hdr + payload


class FakeDaemon:
    """Minimal app-server stand-in: WebSocket over a unix socket, scripted JSON-RPC replies."""

    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self.lock = threading.Lock()
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "d.sock")
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(self.path)
        self.srv.listen(8)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        f = conn.makefile("rb")
        while f.readline() not in (b"\r\n", b""):
            pass
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        while True:
            head = f.read(2)
            if len(head) < 2:
                return
            op, n = head[0] & 0x0F, head[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", f.read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", f.read(8))[0]
            mask = f.read(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(f.read(n)))
            if op != 0x1:
                continue
            msg = json.loads(payload)
            self.requests.append(msg)
            if "id" in msg:
                for chunk in self.handler(msg):
                    if isinstance(chunk, tuple):
                        delay, data, on_sent = chunk
                        threading.Timer(delay, self._send_later, (conn, data, on_sent)).start()
                    else:
                        with self.lock:
                            conn.sendall(chunk)

    def _send_later(self, conn, data, on_sent):
        on_sent()
        with self.lock:
            conn.sendall(data)

    def close(self):
        self.srv.close()


def reply(msg, result):
    return server_frame(0x1, json.dumps({"id": msg["id"], "result": result}).encode())


class FramingTest(unittest.TestCase):
    def run_cli(self, daemon, *argv):
        os.environ["CODEXCTL_SOCK"] = daemon.path
        buf = io.StringIO()
        with redirect_stdout(buf):
            try:
                codexctl.main(list(argv))
            except SystemExit:
                pass
        return json.loads(buf.getvalue())

    def test_fragmented_large_message_with_ping_and_interleaved_notification(self):
        big = [{"id": f"m{i}", "isDefault": i == 0, "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                "defaultReasoningEffort": "low", "serviceTiers": [{"id": "priority", "description": "x" * 900}]}
               for i in range(80)]

        def handler(msg):
            if msg["method"] == "model/list":
                body = json.dumps({"id": msg["id"], "result": {"data": big}}).encode()
                self.assertGreater(len(body), 65535)
                half = len(body) // 2
                yield server_frame(0x1, json.dumps({"method": "thread/status/changed", "params": {}}).encode())
                yield server_frame(0x1, body[:half], fin=False)
                yield server_frame(0x9, b"ping")
                yield server_frame(0x0, body[half:])
            else:
                yield reply(msg, {})

        d = FakeDaemon(handler)
        out = self.run_cli(d, "models")
        d.close()
        self.assertEqual(len(out["models"]), 80)
        self.assertEqual(out["models"][0]["serviceTiers"]["priority"], "x" * 900)

    def test_usage_errors_are_json_with_exit_1(self):
        for argv in (["nosuchcommand"], ["start", "--model", "x"], ["wait", "t", "--seconds", "soon"]):
            buf = io.StringIO()
            with redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
                codexctl.main(argv)
            self.assertEqual(cm.exception.code, 1, argv)
            self.assertIn("error", json.loads(buf.getvalue()))

    def test_rpc_error_becomes_json_error(self):
        def handler(msg):
            if msg["method"] == "thread/read":
                yield server_frame(0x1, json.dumps({"id": msg["id"], "error": {"message": "thread not loaded"}}).encode())
            else:
                yield reply(msg, {})

        d = FakeDaemon(handler)
        out = self.run_cli(d, "status", "t1")
        d.close()
        self.assertIn("thread not loaded", out["error"])


class OverridePersistenceTest(unittest.TestCase):
    def test_start_overrides_are_reapplied_when_queue_reloads_thread(self):
        state = {"loaded": True}

        def handler(msg):
            m = msg["method"]
            if m == "thread/start":
                yield reply(msg, {"thread": {"id": "t1"}, "model": "m", "sandbox": {"type": "dangerFullAccess"}})
            elif m == "thread/resume":
                yield reply(msg, {"sandbox": {"type": "dangerFullAccess"}})
            elif m == "turn/start":
                yield reply(msg, {"turn": {"id": "u1"}})
            elif m == "thread/read":
                yield reply(msg, {"thread": {"status": {"type": "idle" if state["loaded"] else "notLoaded"}}})
            elif m == "thread/turns/list":
                yield reply(msg, {"data": []})
            else:
                yield reply(msg, {})

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_STATE_HOME"] = tmp
            d = FakeDaemon(handler)
            t = FramingTest()
            t.run_cli(d, "start", "hi", "-c", 'a.b="x"', "-c", "n=3")
            state["loaded"] = False
            t.run_cli(d, "queue", "t1", "again")
            d.close()
            resumes = [r for r in d.requests if r.get("method") == "thread/resume"]
            self.assertEqual(resumes[0]["params"]["config"], {"a.b": "x", "n": 3})
            start = next(r for r in d.requests if r.get("method") == "thread/start")
            self.assertEqual(start["params"]["sandbox"], "danger-full-access")
            self.assertEqual(start["params"]["approvalPolicy"], "never")
            self.assertEqual(start["params"]["approvalsReviewer"], "auto_review")
            self.assertEqual(resumes[0]["params"]["sandbox"], "danger-full-access")
            self.assertEqual(resumes[0]["params"]["approvalPolicy"], "never")
            self.assertEqual(resumes[0]["params"]["approvalsReviewer"], "auto_review")
            turns = [r["params"] for r in d.requests if r.get("method") == "turn/start"]
            for tp in turns:
                self.assertEqual(tp["sandboxPolicy"], {"type": "dangerFullAccess"})
                self.assertEqual(tp["approvalPolicy"], "never")
                self.assertEqual(tp["approvalsReviewer"], "auto_review")


class PermissionPinningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["XDG_STATE_HOME"] = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def daemon(self, resume_sandbox, loaded=False):
        def handler(msg):
            m = msg["method"]
            if m == "thread/start":
                sandbox = {"type": codexctl.POLICY_TYPES[msg["params"]["sandbox"]]}
                if sandbox["type"] == "workspaceWrite":
                    sandbox["networkAccess"] = True
                yield reply(msg, {"thread": {"id": "t1"}, "sandbox": sandbox})
            elif m == "thread/resume":
                yield reply(msg, {"sandbox": resume_sandbox})
            elif m == "turn/start":
                yield reply(msg, {"turn": {"id": "u1"}})
            elif m == "thread/read":
                yield reply(msg, {"thread": {"status": {"type": "idle" if loaded else "notLoaded"}}})
            elif m == "thread/turns/list":
                yield reply(msg, {"data": []})
            else:
                yield reply(msg, {})
        return FakeDaemon(handler)

    def test_resume_with_wrong_sandbox_fails_closed(self):
        d = self.daemon({"type": "readOnly"})
        FramingTest().run_cli(d, "start", "hi", "--sandbox", "workspace-write")
        out = FramingTest().run_cli(d, "queue", "t1", "again")
        d.close()
        self.assertIn("expected 'workspace-write'", out["error"])
        self.assertEqual(sum(r.get("method") == "turn/start" for r in d.requests), 1)

    def test_queue_resends_exact_policy_from_start(self):
        d = self.daemon({"type": "workspaceWrite"}, loaded=True)
        FramingTest().run_cli(d, "start", "hi", "--sandbox", "workspace-write")
        out = FramingTest().run_cli(d, "queue", "t1", "again")
        d.close()
        self.assertEqual(out["sandbox"], "workspace-write")
        tp = [r["params"] for r in d.requests if r.get("method") == "turn/start"][-1]
        self.assertEqual(tp["sandboxPolicy"], {"type": "workspaceWrite", "networkAccess": True})

    def test_queue_reads_message_from_stdin(self):
        d = self.daemon({"type": "dangerFullAccess"}, loaded=True)
        with unittest.mock.patch("sys.stdin", io.StringIO("Slice 2 brief\n")):
            FramingTest().run_cli(d, "queue", "t1", "-")
        d.close()
        tp = [r["params"] for r in d.requests if r.get("method") == "turn/start"][-1]
        self.assertEqual(tp["input"], [{"type": "text", "text": "Slice 2 brief\n"}])

    def test_blank_message_is_rejected_before_contacting_daemon(self):
        d = self.daemon({"type": "dangerFullAccess"}, loaded=True)
        with unittest.mock.patch("sys.stdin", io.StringIO("  \n")):
            out = FramingTest().run_cli(d, "steer", "t1", "-")
        d.close()
        self.assertEqual(out["error"], "empty message on stdin")
        self.assertEqual(d.requests, [])

    def test_untracked_thread_gets_full_access_defaults(self):
        d = self.daemon({"type": "dangerFullAccess"})
        out = FramingTest().run_cli(d, "queue", "other", "go")
        d.close()
        self.assertEqual(out["sandbox"], "danger-full-access")
        self.assertEqual(out["approvalPolicy"], "never")
        self.assertEqual(out["approvalsReviewer"], "auto_review")
        resume = [r["params"] for r in d.requests if r.get("method") == "thread/resume"][-1]
        self.assertEqual(resume["sandbox"], "danger-full-access")
        self.assertEqual(resume["approvalPolicy"], "never")
        self.assertEqual(resume["approvalsReviewer"], "auto_review")
        tp = [r["params"] for r in d.requests if r.get("method") == "turn/start"][-1]
        self.assertEqual(tp["sandboxPolicy"], {"type": "dangerFullAccess"})
        self.assertEqual(tp["approvalPolicy"], "never")
        self.assertEqual(tp["approvalsReviewer"], "auto_review")

    def test_explicit_permission_overrides_survive_queue_and_reload(self):
        d = self.daemon({"type": "dangerFullAccess"})
        t = FramingTest()
        t.run_cli(d, "start", "hi", "--sandbox", "danger-full-access",
                  "--ask-for-approval", "never", "--approvals-reviewer", "user")
        out = t.run_cli(d, "queue", "t1", "go")
        d.close()
        self.assertEqual(out["approvalPolicy"], "never")
        self.assertEqual(out["approvalsReviewer"], "user")
        start = next(r["params"] for r in d.requests if r.get("method") == "thread/start")
        self.assertEqual(start["approvalPolicy"], "never")
        self.assertEqual(start["approvalsReviewer"], "user")
        resume = next(r["params"] for r in d.requests if r.get("method") == "thread/resume")
        self.assertEqual(resume["approvalPolicy"], "never")
        self.assertEqual(resume["approvalsReviewer"], "user")
        tp = [r["params"] for r in d.requests if r.get("method") == "turn/start"][-1]
        self.assertEqual(tp["sandboxPolicy"], {"type": "dangerFullAccess"})
        self.assertEqual(tp["approvalPolicy"], "never")
        self.assertEqual(tp["approvalsReviewer"], "user")

    def test_queue_permission_overrides_are_persisted_for_later_turns(self):
        d = self.daemon({"type": "workspaceWrite"}, loaded=True)
        t = FramingTest()
        t.run_cli(d, "queue", "other", "go", "--sandbox", "read-only",
                  "--ask-for-approval", "never", "--approvals-reviewer", "user")
        t.run_cli(d, "queue", "other", "again")
        d.close()
        for tp in (r["params"] for r in d.requests if r.get("method") == "turn/start"):
            self.assertEqual(tp["sandboxPolicy"], {"type": "readOnly"})
            self.assertEqual(tp["approvalPolicy"], "never")
            self.assertEqual(tp["approvalsReviewer"], "user")

    def test_legacy_saved_permissions_remain_pinned(self):
        codexctl.save_thread("legacy", sandbox="danger-full-access",
                             sandboxPolicy={"type": "dangerFullAccess"}, approvalPolicy="never")
        d = self.daemon({"type": "dangerFullAccess"})
        out = FramingTest().run_cli(d, "queue", "legacy", "go")
        d.close()
        self.assertEqual(out["sandbox"], "danger-full-access")
        self.assertEqual(out["approvalPolicy"], "never")


class ReviewTest(unittest.TestCase):
    def test_review_stays_connected_until_its_turn_completes(self):
        done = threading.Event()

        def notify(method, params):
            return server_frame(0x1, json.dumps({"method": method, "params": params}).encode())

        def handler(msg):
            m = msg["method"]
            if m == "thread/start":
                yield reply(msg, {"thread": {"id": "t1"}, "model": "m"})
            elif m == "review/start":
                yield reply(msg, {"reviewThreadId": "t1", "turn": {"id": "r1"}})
                yield notify("turn/completed", {"threadId": "t1", "turn": {"id": "inner", "status": "completed"}})
                yield (0.3, notify("turn/completed", {"threadId": "t1", "turn": {"id": "r1", "status": "completed"}}),
                       lambda: done.set())
            elif m == "thread/turns/list":
                items = [{"type": "exitedReviewMode"}, {"type": "agentMessage", "text": "no findings"}]
                yield reply(msg, {"data": [{"id": "r1", "status": "completed" if done.is_set() else "inProgress",
                                            "items": items if done.is_set() else []}]})
            else:
                yield reply(msg, {})

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_STATE_HOME"] = tmp
            d = FakeDaemon(handler)
            out = FramingTest().run_cli(d, "review", "--base", "main", "--effort", "high", "--wait", "5")
            d.close()
        self.assertTrue(out["finished"])
        self.assertEqual(out["review"], "no findings")
        start = next(r for r in d.requests if r.get("method") == "thread/start")
        self.assertEqual(start["params"]["sandbox"], "danger-full-access")
        self.assertEqual(start["params"]["serviceTier"], "default")
        self.assertEqual(start["params"]["approvalPolicy"], "never")
        self.assertEqual(start["params"]["approvalsReviewer"], "auto_review")
        self.assertEqual(start["params"]["config"], {"model_reasoning_effort": "high"})
        review = next(r for r in d.requests if r.get("method") == "review/start")
        self.assertEqual(review["params"]["target"], {"type": "baseBranch", "branch": "main"})

    def test_review_sandbox_and_tier_overrides_reach_daemon(self):
        def handler(msg):
            m = msg["method"]
            if m == "thread/start":
                yield reply(msg, {"thread": {"id": "t1"}, "model": "m"})
            elif m == "review/start":
                yield reply(msg, {"reviewThreadId": "t1", "turn": {"id": "r1"}})
                yield server_frame(0x1, json.dumps({"method": "turn/completed", "params": {
                    "threadId": "t1", "turn": {"id": "r1", "status": "completed"}}}).encode())
            elif m == "thread/turns/list":
                yield reply(msg, {"data": [{"id": "r1", "status": "completed", "items": [
                    {"type": "agentMessage", "text": "no findings"}]}]})
            else:
                yield reply(msg, {})

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_STATE_HOME"] = tmp
            for sandbox in ("read-only", "workspace-write"):
                with self.subTest(sandbox=sandbox):
                    d = FakeDaemon(handler)
                    try:
                        out = FramingTest().run_cli(d, "review", "--sandbox", sandbox,
                                                   "--tier", "priority", "--wait", "5")
                    finally:
                        d.close()
                    self.assertTrue(out["finished"])
                    start = next(r for r in d.requests if r.get("method") == "thread/start")
                    self.assertEqual(start["params"]["sandbox"], sandbox)
                    self.assertEqual(start["params"]["serviceTier"], "priority")
                    self.assertEqual(start["params"]["approvalPolicy"], "never")
                    self.assertEqual(start["params"]["approvalsReviewer"], "auto_review")


class WaitTest(unittest.TestCase):
    def notify(self, method, params):
        return server_frame(0x1, json.dumps({"method": method, "params": params}).encode())

    def daemon(self, done, active_on_wait=False, complete=True):
        items = [{"type": "commandExecution", "command": "ls", "exitCode": 0, "aggregatedOutput": "a"},
                 {"type": "commandExecution", "command": "pytest", "exitCode": 1, "aggregatedOutput": "x" * 5000},
                 {"type": "fileChange", "status": "completed", "changes": [{"path": "b.py"}, {"path": "a.py"}]},
                 {"type": "agentMessage", "text": "interim"}, {"type": "agentMessage", "text": "done: 1 failure"}]

        def handler(msg):
            m = msg["method"]
            if m == "thread/start":
                yield reply(msg, {"thread": {"id": "t1"}, "model": "m"})
            elif m in ("turn/start", "thread/resume"):
                if m == "turn/start":
                    yield reply(msg, {"turn": {"id": "u1"}})
                else:
                    yield reply(msg, {})
                if complete and (m == "turn/start" or active_on_wait):
                    yield (0.2, self.notify("turn/completed", {"threadId": "t1", "turn": {"id": "u1", "status": "completed"}}),
                           lambda: done.set())
            elif m == "thread/turns/list":
                finished = done.is_set() or not active_on_wait
                yield reply(msg, {"data": [{"id": "u1", "status": "completed" if finished else "inProgress",
                                            "items": items if finished else []}]})
            else:
                yield reply(msg, {})
        return FakeDaemon(handler)

    def run(self, result=None):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_STATE_HOME"] = tmp
            return super().run(result)

    def check_summary(self, out):
        self.assertTrue(out["finished"])
        self.assertEqual(out["turnStatus"], "completed")
        self.assertEqual(out["text"], "done: 1 failure")
        self.assertEqual(out["commands"], 2)
        self.assertEqual([f["command"] for f in out["failedCommands"]], ["pytest"])
        self.assertEqual(out["failedCount"], 1)
        self.assertEqual(len(out["failedCommands"][0]["output"]), 500)
        self.assertEqual(out["filesChanged"], ["a.py", "b.py"])

    def test_start_wait_returns_compact_result_when_turn_ends(self):
        done = threading.Event()
        d = self.daemon(done)
        out = FramingTest().run_cli(d, "start", "go", "--wait", "5")
        d.close()
        self.assertEqual(out["threadId"], "t1")
        self.check_summary(out)

    def test_wait_on_active_turn_blocks_until_it_completes(self):
        done = threading.Event()
        d = self.daemon(done, active_on_wait=True)
        out = FramingTest().run_cli(d, "wait", "t1", "--seconds", "5")
        d.close()
        self.assertTrue(done.is_set())
        self.check_summary(out)

    def test_wait_without_active_turn_returns_last_result(self):
        d = self.daemon(threading.Event())
        out = FramingTest().run_cli(d, "wait", "t1")
        d.close()
        self.check_summary(out)

    def test_wait_timeout_reports_turn_still_running(self):
        d = self.daemon(threading.Event(), active_on_wait=True, complete=False)
        out = FramingTest().run_cli(d, "wait", "t1", "--seconds", "1")
        d.close()
        self.assertFalse(out["finished"])
        self.assertEqual(out["turnId"], "u1")


class HandoffTest(unittest.TestCase):
    """Hand-off output says nothing will report the turn's end; waiting survives a missed event."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["XDG_STATE_HOME"] = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def daemon(self, turns, steer_error=False):
        """`turns` is the list thread/turns/list returns; nothing ever sends turn/completed."""
        def handler(msg):
            m = msg["method"]
            if m == "thread/start":
                yield reply(msg, {"thread": {"id": "t1"}, "model": "m"})
            elif m == "thread/read":
                yield reply(msg, {"thread": {"status": {"type": "idle"}}})
            elif m == "turn/start":
                yield reply(msg, {"turn": {"id": "u1"}})
            elif m == "turn/steer":
                if steer_error:
                    turns[-1]["status"] = "completed"
                    yield server_frame(0x1, json.dumps({"id": msg["id"], "error": {"message": "mismatch"}}).encode())
                else:
                    yield reply(msg, {"turnId": turns[-1]["id"]})
            elif m == "thread/turns/list":
                yield reply(msg, {"data": list(reversed(turns))})
            else:
                yield reply(msg, {})
        return FakeDaemon(handler)

    def run_cli(self, d, *argv):
        try:
            return FramingTest().run_cli(d, *argv)
        finally:
            d.close()

    def test_handoffs_name_the_wait_command(self):
        running = [{"id": "u0", "status": "inProgress", "items": []}]
        for argv, d in ((["start", "go"], self.daemon([])),
                        (["queue", "t1", "go"], self.daemon([])),
                        (["steer", "t1", "focus"], self.daemon(running))):
            with self.subTest(cmd=argv[0]):
                out = self.run_cli(d, *argv)
                self.assertEqual(out["next"], "codexctl wait t1")
                self.assertIn("nothing will notify you", out["note"])

    def test_queue_previous_turn_limit_and_old_alias(self):
        running = [{"id": "u0", "status": "inProgress", "items": []}]
        for flag in ("--max-wait-previous", "--wait"):
            with self.subTest(flag=flag):
                out = self.run_cli(self.daemon(running), "queue", "t1", "go", flag, "0")
                self.assertIn("nothing was queued", out["error"])

    def test_wait_on_a_turn_whose_completion_event_was_missed(self):
        # The turn is listed as running when `wait` looks for the active turn, then as completed.
        turns = [{"id": "u1", "status": "inProgress", "items": []}]
        calls = {"n": 0}
        real = codexctl.latest_turns

        def flip(c, tid, n, items=True):
            calls["n"] += 1
            if calls["n"] > 1:
                turns[0].update(status="completed", items=[{"type": "agentMessage", "text": "done"}])
            return real(c, tid, n, items)
        began = time.time()
        with unittest.mock.patch.object(codexctl, "latest_turns", flip):
            out = self.run_cli(self.daemon(turns), "wait", "t1", "--seconds", "30")
        self.assertLess(time.time() - began, 5)
        self.assertEqual((out["finished"], out["text"]), (True, "done"))

    def test_steer_on_a_turn_that_just_ended_says_nothing_was_sent(self):
        out = self.run_cli(self.daemon([{"id": "u0", "status": "inProgress", "items": []}], steer_error=True),
                           "steer", "t1", "focus")
        self.assertIn("nothing was sent", out["error"])



class RoleTest(unittest.TestCase):
    daemon = PermissionPinningTest.daemon

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["XDG_STATE_HOME"] = self.tmp.name

    def tearDown(self):
        write_roles(TEST_ROLES)
        self.tmp.cleanup()

    def turn_flags(self, d, method="turn/start"):
        p = [r["params"] for r in d.requests if r.get("method") == method][-1]
        return {k: p.get(k) for k in ("model", "effort", "serviceTier")}

    def test_start_without_flags_uses_default_role(self):
        d = self.daemon({"type": "dangerFullAccess"})
        out = FramingTest().run_cli(d, "start", "hi")
        d.close()
        self.assertEqual(out["role"], "implementer")
        self.assertEqual(self.turn_flags(d), {"model": "impl-model", "effort": "high", "serviceTier": "default"})
        start = next(r["params"] for r in d.requests if r.get("method") == "thread/start")
        self.assertEqual((start["model"], start["serviceTier"]), ("impl-model", "default"))

    def test_explicit_flags_override_only_their_own_setting(self):
        d = self.daemon({"type": "dangerFullAccess"})
        FramingTest().run_cli(d, "start", "hi", "--role", "runner", "--model", "other")
        d.close()
        self.assertEqual(self.turn_flags(d), {"model": "other", "effort": "low", "serviceTier": "priority"})

    def test_queue_keeps_thread_settings_unless_role_given(self):
        d = self.daemon({"type": "dangerFullAccess"}, loaded=True)
        out = FramingTest().run_cli(d, "queue", "t1", "go")
        self.assertNotIn("role", out)
        self.assertEqual(self.turn_flags(d), {"model": None, "effort": None, "serviceTier": None})
        out = FramingTest().run_cli(d, "queue", "t1", "go", "--role", "runner")
        d.close()
        self.assertEqual(out["role"], "runner")
        self.assertEqual(self.turn_flags(d), {"model": "runner-model", "effort": "low", "serviceTier": "priority"})

    def test_missing_presets_fail_before_contacting_daemon(self):
        write_roles(None)
        d = self.daemon({"type": "dangerFullAccess"})
        out = FramingTest().run_cli(d, "start", "hi", "--model", "m")
        self.assertIn("roles.toml", out["error"])
        self.assertEqual(d.requests, [])
        out = FramingTest().run_cli(d, "start", "hi", "--model", "m", "--effort", "high", "--tier", "default")
        d.close()
        self.assertNotIn("error", out)
        self.assertEqual(self.turn_flags(d), {"model": "m", "effort": "high", "serviceTier": "default"})

    def test_unknown_role_and_bad_presets_are_errors(self):
        d = self.daemon({"type": "dangerFullAccess"})
        out = FramingTest().run_cli(d, "start", "hi", "--role", "nope")
        self.assertIn("unknown role 'nope'", out["error"])
        write_roles('default_role = "x"\n[roles.a]\nmodel = "m"\neffort = "high"\ntier = "default"\n')
        out = FramingTest().run_cli(d, "start", "hi")
        self.assertIn("default_role 'x'", out["error"])
        write_roles('[roles.a]\nmodel = "m"\n')
        out = FramingTest().run_cli(d, "start", "hi", "--role", "a")
        d.close()
        self.assertIn("effort, tier", out["error"])
        self.assertEqual(d.requests, [])

    def test_roles_command_lists_presets(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            codexctl.main(["roles"])
        out = json.loads(buf.getvalue())
        self.assertEqual(out["defaultRole"], "implementer")
        self.assertEqual(out["roles"]["review"]["model"], "review-model")


if __name__ == "__main__":
    unittest.main()
