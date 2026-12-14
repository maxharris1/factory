from __future__ import annotations

import json
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import qa_fixture_db

INDEX_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><link rel="icon" href="data:,"><title>Local Parity Fixture</title></head>
<body>
  <form id="note-form">
    <input id="note-body" name="body" type="text">
    <button id="note-submit" type="submit">Add</button>
  </form>
  <output id="note-result"></output>
  <script>
    document.getElementById("note-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const body = document.getElementById("note-body").value;
      const res = await fetch("/api/notes", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({body}),
      });
      const row = await res.json();
      console.log("note:" + row.id);
      const out = document.getElementById("note-result");
      out.textContent = JSON.stringify(row);
      out.dataset.noteId = String(row.id);
    });
  </script>
</body>
</html>
"""


def _lane_handle() -> qa_fixture_db.LaneHandle:
    return qa_fixture_db.LaneHandle(
        lane=os.environ["QA_LANE"],
        run_id=os.environ["QA_RUN_ID"],
        root=Path(os.environ["QA_LANE_ROOT"]),
        db=Path(os.environ["QA_LANE_DB"]),
    )


class ParityHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, status: int, content_type: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/":
            self._send(200, "text/html; charset=utf-8", INDEX_HTML.encode("utf-8"))
            return
        if self.path == "/api/notes":
            notes = qa_fixture_db.rows(_lane_handle(), "notes")
            self._send(200, "application/json", json.dumps({"notes": notes}).encode("utf-8"))
            return
        self._send(404, "application/json", b'{"error":"not found"}')

    def do_POST(self) -> None:
        if self.path != "/api/notes":
            self._send(404, "application/json", b'{"error":"not found"}')
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))["body"]
        with qa_fixture_db.open_readwrite(_lane_handle()) as conn:
            cur = conn.execute("INSERT INTO notes (body) VALUES (?)", (body,))
            conn.commit()
            row_id = cur.lastrowid
        self._send(201, "application/json", json.dumps({"id": row_id, "body": body}).encode("utf-8"))


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), ParityHandler)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    _, port = server.server_address
    print(f"ready: http://127.0.0.1:{port}/", flush=True)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
