"""Log notifications received from the Zabbix webhook inside Compose."""
import datetime
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/alerts":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                raise ValueError("invalid length")
            message = json.loads(self.rfile.read(length))
            status = message["status"]
            if status not in {"PROBLEM", "RESOLVED"}:
                raise ValueError("invalid status")
            event = {
                "at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
                "status": status,
                "event_id": str(message["event_id"]),
                "subject": str(message["subject"]),
                "body": str(message["body"]),
            }
        except (ValueError, KeyError, TypeError, UnicodeError):
            self.send_error(400)
            return
        print(json.dumps(event, ensure_ascii=False), flush=True)
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", 8080), Receiver) as server:
        server.serve_forever()
