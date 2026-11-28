#!/usr/bin/env python3
"""Exercise outbound fetch through `celld dev` (requires celld and esbuild).

Run with CELLD pointing to a built celld binary; CELLD_ESBUILD may select esbuild.
"""
import http.server
import os
import pathlib
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request


class Upstream(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path in ("/headers", "/abort"):
            time.sleep(2)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.path == "/progress":
                for _ in range(7):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.3)
            elif self.path == "/stall":
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(2)
                self.wfile.write(b"y")
            else:
                self.wfile.write(b"ok")
        except (BrokenPipeError, ConnectionResetError):
            pass


WORKER = r'''
export default {
  async fetch(request) {
    const input = new URL(request.url);
    const target = input.searchParams.get("target");
    const redirect = input.searchParams.get("redirect") || "follow";
    try {
      const options = { redirect };
      if (input.searchParams.has("abort")) options.signal = AbortSignal.timeout(250);
      const response = await fetch(target, options);
      return new Response("ok:" + response.status + ":" + await response.text());
    } catch (error) {
      return new Response("error:" + error.name + ":" + error.message);
    }
  }
};
'''


class FetchTimeout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        project = pathlib.Path(cls.temp.name)
        (project / "wrangler.jsonc").write_text(
            '{"name":"fetch-timeout-test","main":"index.js",'
            '"compatibility_date":"2026-01-01"}'
        )
        (project / "index.js").write_text(WORKER)
        cls.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.base = f"http://127.0.0.1:{port}/"
        cls.origin = f"http://127.0.0.1:{cls.upstream.server_port}"
        cls.log = (project / "celld.log").open("w+")
        env = os.environ.copy()
        env["CELLD_FETCH_TIMEOUT_S"] = "1"
        cls.process = subprocess.Popen(
            [os.environ.get("CELLD", "celld"), "dev", str(project), "--port", str(port), "--no-watch"],
            env=env, stdout=cls.log, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if cls.process.poll() is not None:
                break
            try:
                cls.request("/ready")
                return
            except (OSError, urllib.error.URLError):
                time.sleep(0.1)
        cls.log.flush()
        raise RuntimeError("celld failed to start: " + (project / "celld.log").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.process.terminate()
        try:
            cls.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.process.kill()
            cls.process.wait()
        cls.upstream.shutdown()
        cls.upstream.server_close()
        cls.log.close()
        cls.temp.cleanup()

    @classmethod
    def request(cls, path, **params):
        query = urllib.parse.urlencode({"target": cls.origin + path, **params})
        with urllib.request.urlopen(cls.base + "?" + query, timeout=8) as response:
            return response.read().decode()

    def test_progress_outlives_old_total_timeout(self):
        for redirect in ("follow", "manual", "error"):
            with self.subTest(redirect=redirect):
                start = time.monotonic()
                self.assertEqual(self.request("/progress", redirect=redirect), "ok:200:xxxxxxx")
                self.assertGreater(time.monotonic() - start, 1.0)

    def test_stalled_body_errors(self):
        self.assertTrue(self.request("/stall").startswith("error:"))

    def test_waiting_for_headers_times_out(self):
        self.assertTrue(self.request("/headers").startswith("error:"))

    def test_abort_remains_effective(self):
        start = time.monotonic()
        result = self.request("/abort", abort="1")
        self.assertTrue(result.startswith("error:TimeoutError:"), result)
        self.assertLess(time.monotonic() - start, 1.0)


if __name__ == "__main__":
    unittest.main()
