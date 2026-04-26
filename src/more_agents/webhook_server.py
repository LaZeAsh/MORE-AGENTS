from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from more_agents.config import AppConfig
from more_agents.conflict_app import ConflictWebhookApp
from more_agents.github_app import GitHubAppAuthenticator, verify_webhook_signature


def serve_webhooks(root: Path, config: AppConfig, host: str, port: int) -> None:
    app = ConflictWebhookApp(root, config)
    auth = GitHubAppAuthenticator(config.github_app)
    secret = auth.webhook_secret()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/webhook":
                print(f"[more-agents] rejected path {self.path}", flush=True)
                self.send_error(404)
                return
            length = int(self.headers.get("content-length", "0"))
            body = self.rfile.read(length)
            signature = self.headers.get("X-Hub-Signature-256")
            if not verify_webhook_signature(secret, body, signature):
                print("[more-agents] rejected webhook: invalid signature", flush=True)
                self.send_error(401, "Invalid GitHub webhook signature.")
                return
            event = self.headers.get("X-GitHub-Event", "")
            delivery_id = self.headers.get("X-GitHub-Delivery", "")
            print(
                f"[more-agents] webhook received event={event} delivery={delivery_id}",
                flush=True,
            )
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception as exc:
                print(
                    f"[more-agents] invalid webhook payload delivery={delivery_id}: {exc}",
                    flush=True,
                )
                self.send_response(400)
                self.end_headers()
                self.wfile.write(str(exc).encode("utf-8"))
                return
            Thread(
                target=_process_delivery,
                args=(app, event, delivery_id, payload),
                daemon=True,
            ).start()
            self.send_response(202)
            self.end_headers()
            self.wfile.write(json.dumps({"accepted": True}).encode("utf-8"))

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    server.serve_forever()


def _process_delivery(
    app: ConflictWebhookApp,
    event: str,
    delivery_id: str,
    payload: dict,
) -> None:
    try:
        run = asyncio.run(app.handle(event=event, delivery_id=delivery_id, payload=payload))
    except Exception as exc:
        print(f"[more-agents] webhook failed delivery={delivery_id}: {exc}", flush=True)
        return
    if run:
        print(
            "[more-agents] run accepted "
            f"delivery={delivery_id} run_id={run.run_id} status={run.checklist.status}",
            flush=True,
        )
    else:
        print(f"[more-agents] webhook ignored event={event} delivery={delivery_id}", flush=True)
