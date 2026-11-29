import os
from threading import Thread
from flask import Flask, jsonify, send_from_directory

try:
    from data import db
except ImportError:
    db = None


class WebServer:
    """Máy chủ Flask giữ bot hoạt động và cung cấp endpoint kiểm tra sức khỏe."""

    def __init__(self, host: str = "0.0.0.0", port: int = 8080):
        self.host = host
        self.port = port
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.docs_dir = os.path.join(base_dir, "docs")
        self.app = Flask(__name__)
        self._register_routes()

    def _register_routes(self) -> None:
        @self.app.route("/")
        def home():
            index_path = os.path.join(self.docs_dir, "index.html")
            if os.path.exists(index_path):
                return send_from_directory(self.docs_dir, "index.html")
            return "Discord bot is running smoothly."

        @self.app.route("/health")
        def health():
            db_ok = db.health_check() if db else False
            status_code = 200 if db_ok else 503
            return jsonify({"status": "ok" if db_ok else "degraded", "db": db_ok}), status_code

        @self.app.route("/privacy")
        def privacy():
            return send_from_directory(self.docs_dir, "privacy.html")

        @self.app.route("/terms")
        @self.app.route("/tos")
        def terms():
            return send_from_directory(self.docs_dir, "terms.html")

    def run(self) -> None:
        self.app.run(host=self.host, port=self.port)

    def start_background(self) -> Thread:
        t = Thread(target=self.run, daemon=True)
        t.start()
        return t


web_server = WebServer()
app = web_server.app


def keep_alive() -> None:
    web_server.start_background()
