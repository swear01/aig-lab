"""A stand-in for the model provider, to see which requests the real client sends. Nothing leaves this machine.

The client reaches it as its HTTPS proxy, so it believes that it talks to the provider directly. Every host is answered
here, with a certificate made for the test, and the login is made up.
"""

import base64
import http.server
import json
from pathlib import Path
import ssl
import subprocess
import threading
import time



def refuse(category):
    return dict(stop="refusal", details=dict(type="refusal", category=category, explanation="Flagged by the test."))


def say(text="Done.", tokens=10):
    return dict(stop="end_turn", content=dict(type="text", text=text), tokens=tokens)


def use(tool, tokens=10, **arguments):
    return dict(stop="tool_use", content=dict(type="tool_use", id=f"toolu_{time.time_ns()}", name=tool, input=arguments), tokens=tokens)


def fail(status, kind):
    return dict(status=status, error=dict(type=kind, message=f"{kind} from the test"))


def stream(model, number, answer):
    usage = dict(input_tokens=answer.get("tokens", 10), output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    events = [dict(type="message_start", message=dict(id=f"msg_{number}", type="message", role="assistant", model=model,
                                                      content=[], stop_reason=None, stop_sequence=None, usage=usage))]
    if block := answer.get("content"):
        text = block["type"] == "text"
        events += [dict(type="content_block_start", index=0, content_block=block | (dict(text="") if text else dict(input={}))),
                   dict(type="content_block_delta", index=0, delta=dict(type="text_delta", text=block["text"]) if text else
                        dict(type="input_json_delta", partial_json=json.dumps(block["input"]))),
                   dict(type="content_block_stop", index=0)]
    events += [dict(type="message_delta", delta=dict(stop_reason=answer["stop"], stop_sequence=None, stop_details=answer.get("details")),
                    usage=usage | dict(output_tokens=5)), dict(type="message_stop")]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


def codex_stream(number, answer):
    """The same answers in the form of the Responses API."""
    name = f"resp_{number}"
    if answer["stop"] == "refusal":
        events = [dict(type="response.failed", response=dict(id=name, error=dict(code=answer["details"]["category"], message="Flagged by the test.")))]
    else:
        block, tokens = answer["content"], answer["tokens"]
        item = dict(type="message", role="assistant", id=f"item_{number}", content=[dict(type="output_text", text=block["text"])]) \
            if block["type"] == "text" else dict(type="function_call", id=f"item_{number}", call_id=f"call_{number}",
                                                 name=block["name"].rpartition("__")[2], arguments=json.dumps(block["input"]))
        events = [dict(type="response.output_item.done", output_index=0, item=item),
                  dict(type="response.completed", response=dict(id=name, usage=dict(
                      input_tokens=tokens, input_tokens_details=dict(cached_tokens=0), output_tokens=5,
                      output_tokens_details=dict(reasoning_tokens=2), total_tokens=tokens + 5)))]
    events.insert(0, dict(type="response.created", response=dict(id=name)))
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


def plain(body, encoding):
    if encoding == "zstd":
        from compression import zstd
        return zstd.decompress(body)
    return body


class Provider:
    """`answer(body, number)` decides what each model request gets. `requests` holds the headers and bodies."""

    def __init__(self, folder, answer, pages={}):
        self.folder, self.answer, self.requests, self.others, self.pages = Path(folder), answer, [], [], pages
        lock, provider = threading.Lock(), self
        ca, key, cert = self.folder / "ca.pem", self.folder / "key.pem", self.folder / "cert.pem"
        new = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
        names = "DNS:api.anthropic.com,DNS:*.anthropic.com,DNS:*.claude.com,DNS:claude.ai,DNS:chatgpt.com,DNS:*.openai.com"
        for command in ([*new, "-subj", "/CN=test", "-keyout", self.folder / "ca.key", "-out", ca],
                        [*new, "-subj", "/CN=provider", "-CA", ca, "-CAkey", self.folder / "ca.key", "-keyout", key, "-out", cert,
                         "-addext", "basicConstraints=critical,CA:FALSE", "-addext", f"subjectAltName={names}"]):
            subprocess.run(command, check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_CONNECT(self):
                self.send_response(200)
                self.end_headers()
                try:
                    self.connection = context.wrap_socket(self.connection, server_side=True)
                except OSError:
                    self.close_connection = True
                    return
                self.rfile, self.wfile = self.connection.makefile("rb"), self.connection.makefile("wb", 0)
                self.close_connection = False

            def finish(self):
                super().finish()
                self.connection.close()

            def reply(self, status, kind, data, headers={}):
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                codex = self.command == "POST" and self.path.endswith("/codex/responses")
                if not codex and (not self.path.startswith("/v1/messages") or "count_tokens" in self.path):
                    provider.others.append((self.command, self.headers.get("host"), self.path))
                    page = provider.pages.get(self.path.partition("?")[0])
                    return self.reply(200 if page else 404, "application/json", json.dumps(page or {}).encode())
                body = json.loads(plain(body, self.headers.get("content-encoding")))
                with lock:
                    provider.requests.append(dict(headers=dict(self.headers), body=body))
                    number = len(provider.requests)
                    answer = provider.answer(body, number)
                if "error" in answer:
                    return self.reply(answer["status"], "application/json", json.dumps(dict(type="error", error=answer["error"])).encode())
                self.reply(200, "text/event-stream", codex_stream(number, answer) if codex else stream(body["model"], number, answer),
                           {"openai-model": answer.get("served", body["model"])} if codex else {})

            do_POST = do_PUT = do_HEAD = do_GET

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        # Whatever the machine sets, no request may get past this proxy.
        proxies = dict.fromkeys(("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"), f"http://127.0.0.1:{self.server.server_port}") | dict(NO_PROXY="")
        self.env = proxies | {name.lower(): value for name, value in proxies.items()} | dict.fromkeys(("NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "CODEX_CA_CERTIFICATE"), str(ca))

    def models(self):
        return [request["body"]["model"] for request in self.requests]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def login(home):
    """A made-up subscription login."""
    (home / ".claude").mkdir(parents=True)
    (home / ".claude/.credentials.json").write_text(json.dumps(dict(claudeAiOauth=dict(
        accessToken="sk-ant-oat01-test", refreshToken="sk-ant-ort01-test", expiresAt=int(time.time() + 86400) * 1000,
        scopes=["user:inference", "user:profile"], subscriptionType="max", rateLimitTier="default_claude_max_20x"))))
    (home / ".claude.json").write_text(json.dumps(dict(hasCompletedOnboarding=True, oauthAccount=dict(
        emailAddress="user@example.com", accountUuid="00000000-0000-4000-8000-000000000001",
        organizationUuid="00000000-0000-4000-8000-000000000002"))))


def codex_login(home, email="user@example.com"):
    """A made-up ChatGPT login."""
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    claims = {"email": email, "exp": int(time.time()) + 86400,
              "https://api.openai.com/auth": dict(chatgpt_plan_type="pro", chatgpt_account_id="acc", chatgpt_user_id="u")}
    token = f"{part(dict(alg='none'))}.{part(claims)}.{part('')}"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex/auth.json").write_text(json.dumps(dict(
        auth_mode="chatgpt", OPENAI_API_KEY=None, last_refresh=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        tokens=dict(id_token=token, access_token=token, refresh_token="test", account_id="acc"))))


def codex_pages(used=12, credits=False):
    """What the client asks about its account."""
    account = dict(id="acc", account_id="acc", account_user_id="u", name="x", structure="personal", is_deactivated=False,
                   is_fedramp_compliant_workspace=False, workspace_backend_origin="NO_CONSTRAINT",
                   account_routing_override="NO_CONSTRAINT", plan_type="pro")
    window = dict(used_percent=used, limit_window_seconds=18000, reset_after_seconds=100, reset_at=int(time.time()) + 100)
    return {"/backend-api/wham/accounts/check": dict(accounts=[account], default_account_id="acc", account_ordering=["acc"]),
            "/backend-api/wham/usage": dict(plan_type="pro", credits=dict(has_credits=credits, unlimited=False, balance=None),
                                            rate_limit=dict(allowed=used < 100, limit_reached=used >= 100, primary_window=window,
                                                            secondary_window=None))}
