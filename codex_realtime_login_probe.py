"""Probe Codex App Server authentication and the experimental realtime V3 surface.

This uses ChatGPT OAuth only; it never reads or sends an OpenAI API key.
Run:
    python codex_realtime_login_probe.py --login --probe-v3
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from queue import Empty, Queue
from typing import Any


class AppServer:
    def __init__(self) -> None:
        if not shutil.which("codex"):
            raise RuntimeError("Codex CLI was not found on PATH.")
        self.proc = subprocess.Popen(
            ["codex", "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self.messages: Queue[dict[str, Any]] = Queue()
        self.next_id = 1
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                self.messages.put(json.loads(line))
            except json.JSONDecodeError:
                print(f"[app-server text] {line.rstrip()}")

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            print(f"[app-server] {line.rstrip()}", file=sys.stderr)

    def send(self, method: str, params: dict[str, Any] | None = None, *, request: bool = True) -> int | None:
        message: dict[str, Any] = {"method": method, "params": params or {}}
        request_id: int | None = None
        if request:
            request_id = self.next_id
            self.next_id += 1
            message["id"] = request_id
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        return request_id

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30) -> dict[str, Any]:
        request_id = self.send(method, params)
        assert request_id is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                message = self.messages.get(timeout=max(0.1, deadline - time.monotonic()))
            except Empty:
                break
            if message.get("id") == request_id:
                return message
            self.show_notification(message)
        raise TimeoutError(f"Timed out waiting for {method}.")

    @staticmethod
    def show_notification(message: dict[str, Any]) -> None:
        method = message.get("method")
        if method:
            print(f"[event] {method}")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def result_or_error(response: dict[str, Any], label: str) -> dict[str, Any]:
    if "error" in response:
        error = response["error"]
        raise RuntimeError(f"{label} failed: {error.get('message', error)}")
    return response.get("result", {})


def wait_for_login(server: AppServer, seconds: int) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            message = server.messages.get(timeout=1)
        except Empty:
            continue
        if message.get("method") == "account/login/completed":
            return bool(message.get("params", {}).get("success"))
        server.show_notification(message)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Check ChatGPT-only App Server realtime V3 availability.")
    parser.add_argument("--login", action="store_true", help="Open ChatGPT OAuth if the App Server is not already logged in.")
    parser.add_argument("--probe-v3", action="store_true", help="Create a test thread and request an experimental WebRTC V3 session.")
    args = parser.parse_args()

    server = AppServer()
    try:
        init = result_or_error(
            server.request(
                "initialize",
                {
                    "clientInfo": {"name": "codex_realtime_login_probe", "title": "Codex Realtime Login Probe", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            ),
            "initialize",
        )
        server.send("initialized", request=False)
        print(f"Connected to App Server ({init.get('userAgent', 'version not reported')}).")

        account = result_or_error(server.request("account/read", {"refreshToken": True}), "account/read").get("account")
        if not account or account.get("type") != "chatgpt":
            print("No ChatGPT session is active. No API key was used.")
            if not args.login:
                print("Re-run with --login to test ChatGPT OAuth without an API key.")
                return 2
            login = result_or_error(
                server.request("account/login/start", {"type": "chatgpt", "useHostedLoginSuccessPage": True, "appBrand": "chatgpt"}),
                "ChatGPT login start",
            )
            auth_url = login.get("authUrl")
            if not auth_url:
                raise RuntimeError("App Server did not return a ChatGPT sign-in URL.")
            print("Opening the ChatGPT sign-in page. Complete login in the browser.")
            webbrowser.open(auth_url)
            if not wait_for_login(server, 180):
                raise RuntimeError("ChatGPT login did not complete within three minutes.")
            account = result_or_error(server.request("account/read", {"refreshToken": True}), "account/read").get("account")

        if not account or account.get("type") != "chatgpt":
            raise RuntimeError("The active App Server account is not a ChatGPT account.")
        print(f"PASS: ChatGPT authentication is active (plan: {account.get('planType', 'not reported')}). No API key was supplied.")

        models = result_or_error(server.request("model/list", {"includeHidden": True}), "model/list")
        audio_models = [
            m.get("id", m.get("model"))
            for m in models.get("data", models.get("models", []))
            if "audio" in m.get("inputModalities", m.get("input_modalities", []))
        ]
        print("Audio-capable models reported:" if audio_models else "No audio-capable models were reported:", ", ".join(filter(None, audio_models)) or "none")

        if not args.probe_v3:
            return 0

        thread = result_or_error(server.request("thread/start", {}), "thread/start").get("thread", {})
        thread_id = thread.get("id")
        if not thread_id:
            raise RuntimeError("App Server did not return a thread id.")

        # WebSocket needs no browser-side SDP offer. The server's started event reports
        # the negotiated version, so it is the smallest useful V3 availability probe.
        response = server.request(
            "thread/realtime/start",
            {
                "threadId": thread_id,
                "transport": {"type": "websocket"},
                "conversationVersion": "v3",
                "outputModality": "audio",
            },
            timeout=45,
        )
        if "error" in response:
            raise RuntimeError(f"Realtime V3 start was rejected: {response['error'].get('message', response['error'])}")
        print("PASS: App Server accepted the experimental realtime V3 start request.")
        return 0
    finally:
        server.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, TimeoutError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise SystemExit(1)
