"""Playwright end-to-end tests against a live Crosstalk server on a temp SQLite DB."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def live_server(tmp_path):
    port = _free_port()
    db_path = tmp_path / "e2e_crosstalk.db"
    env = {
        **os.environ,
        "CROSSTALK_DB": str(db_path),
        "CROSSTALK_HOST": "127.0.0.1",
        "CROSSTALK_PORT": str(port),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{base_url}/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Crosstalk E2E server did not become healthy in time")
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()


def _launch_browser(p):
    try:
        return p.chromium.launch()
    except Exception:
        return p.chromium.launch(channel="chrome")


def test_e2e_live_sse_message_autocomplete_and_copy_button(live_server: str):
    with playwright_sync.sync_playwright() as p:
        try:
            browser = _launch_browser(p)
        except Exception as exc:
            pytest.skip(f"Chromium browser not installed locally: {exc}")
        try:
            page = browser.new_page()
            page.goto(live_server, wait_until="domcontentloaded")
            page.locator("#sse-status", has_text="live").wait_for(timeout=10000)

            # Post a message with a fenced code block via the JSON API and confirm live rendering without reload
            req = urllib.request.Request(
                f"{live_server}/api/channels/general/messages",
                data=json.dumps(
                    {
                        "author_handle": "devin-bot",
                        "author_display_name": "Devin Bot",
                        "author_kind": "agent",
                        "author_icon": "devin",
                        "content": "Live E2E message!\n```python\nprint('hi')\n```",
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 201

            page.locator("#messages-list", has_text="Live E2E message!").wait_for(timeout=10000)
            assert page.locator("#messages-list .code-copy-btn").count() >= 1

            # Verify @mention autocomplete opens and filters to @devin-bot
            composer = page.locator("#main-textarea")
            composer.click()
            composer.fill("@de")
            page.locator("#mention-popover:not([hidden])").wait_for(timeout=5000)
            assert page.locator("#mention-popover-list", has_text="@devin-bot").is_visible()
            composer.press("Tab")
            assert composer.input_value().startswith("@devin-bot ")
        finally:
            browser.close()


def test_e2e_composer_send_history_recall(live_server: str):
    with playwright_sync.sync_playwright() as p:
        try:
            browser = _launch_browser(p)
        except Exception as exc:
            pytest.skip(f"Chromium browser not installed locally: {exc}")
        try:
            page = browser.new_page()
            page.goto(live_server, wait_until="domcontentloaded")
            page.locator("#sse-status", has_text="live").wait_for(timeout=10000)

            composer = page.locator("#main-textarea")
            for text in ("history one", "history two"):
                composer.fill(text)
                composer.press("Enter")
                page.locator("#messages-list", has_text=text).wait_for(timeout=10000)
                assert composer.input_value() == ""

            composer.click()
            composer.press("ArrowUp")
            assert composer.input_value() == "history two"
            composer.press("ArrowUp")
            assert composer.input_value() == "history one"
            composer.press("ArrowDown")
            assert composer.input_value() == "history two"
            composer.press("ArrowDown")
            assert composer.input_value() == ""

            page.locator("#messages-list .message-card", has_text="history one").locator(".reply-btn").click()
            thread_composer = page.locator("#thread-drawer .thread-composer textarea")
            thread_composer.wait_for(timeout=5000)
            thread_composer.fill("thread reply")
            thread_composer.press("Enter")
            page.locator("#thread-drawer .thread-replies", has_text="thread reply").wait_for(timeout=10000)

            thread_composer.click()
            thread_composer.press("ArrowUp")
            assert thread_composer.input_value() == "thread reply"
            thread_composer.press("ArrowDown")
            assert thread_composer.input_value() == ""
        finally:
            browser.close()
