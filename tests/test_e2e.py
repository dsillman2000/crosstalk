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


def test_e2e_thread_drawer_scroll_stays_within_viewport(live_server: str):
    with playwright_sync.sync_playwright() as p:
        try:
            browser = _launch_browser(p)
        except Exception as exc:
            pytest.skip(f"Chromium browser not installed locally: {exc}")
        try:
            # Create a root message and enough long replies to overflow the thread drawer.
            root_req = urllib.request.Request(
                f"{live_server}/api/channels/general/messages",
                data=json.dumps(
                    {
                        "author_handle": "alice",
                        "author_display_name": "Alice",
                        "author_kind": "human",
                        "content": "Thread root for scroll containment test",
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(root_req, timeout=5) as resp:
                root_id = json.loads(resp.read().decode())["id"]

            for i in range(25):
                reply_req = urllib.request.Request(
                    f"{live_server}/api/channels/general/messages",
                    data=json.dumps(
                        {
                            "author_handle": "bob",
                            "author_display_name": "Bob",
                            "author_kind": "agent",
                            "parent_id": root_id,
                            "content": f"Thread reply #{i + 1}\n\nLine two of reply #{i + 1} for extra vertical height.",
                        }
                    ).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(reply_req, timeout=5) as resp:
                    assert resp.status == 201

            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.goto(live_server, wait_until="domcontentloaded")
            page.locator("#sse-status", has_text="live").wait_for(timeout=10000)

            root_card = page.locator("#messages-list .message-card", has_text="Thread root for scroll containment test")
            body_box = root_card.locator(".message-body").bounding_box()
            reply_btn = root_card.locator(".reply-btn")
            reply_box = reply_btn.bounding_box()
            assert body_box is not None and reply_box is not None
            assert reply_box["y"] >= body_box["y"] + body_box["height"] - 2

            reply_btn.click()
            thread_scroll = page.locator("#thread-scroll")
            thread_scroll.wait_for(timeout=5000)
            page.locator("#thread-drawer .thread-replies", has_text="Thread reply #25").wait_for(timeout=5000)

            # Scroll past the bottom of the thread drawer using wheel events.
            box = thread_scroll.bounding_box()
            assert box is not None
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            for _ in range(10):
                page.mouse.wheel(0, 800)

            metrics = page.evaluate(
                """() => {
                    const vh = window.innerHeight;
                    const shell = document.querySelector('.app-shell').getBoundingClientRect();
                    const mainPane = document.querySelector('.main-pane').getBoundingClientRect();
                    const drawer = document.querySelector('#thread-drawer').getBoundingClientRect();
                    const composer = document.querySelector('#thread-drawer .thread-composer').getBoundingClientRect();
                    const scrollEl = document.querySelector('#thread-scroll');
                    return {
                        vh,
                        docScrollTop: document.documentElement.scrollTop,
                        bodyScrollTop: document.body.scrollTop,
                        docScrollHeight: document.documentElement.scrollHeight,
                        shellBottom: shell.bottom,
                        mainBottom: mainPane.bottom,
                        drawerBottom: drawer.bottom,
                        composerBottom: composer.bottom,
                        threadScrollTop: scrollEl.scrollTop,
                        threadScrollHeight: scrollEl.scrollHeight,
                        threadClientHeight: scrollEl.clientHeight,
                    };
                }"""
            )
            assert metrics["threadScrollHeight"] > metrics["threadClientHeight"]
            assert metrics["threadScrollTop"] > 0
            assert metrics["docScrollTop"] == 0
            assert metrics["bodyScrollTop"] == 0
            assert metrics["docScrollHeight"] <= metrics["vh"] + 1
            assert metrics["shellBottom"] <= metrics["vh"] + 1
            assert metrics["mainBottom"] <= metrics["vh"] + 1
            assert metrics["drawerBottom"] <= metrics["vh"] + 1
            assert metrics["composerBottom"] <= metrics["vh"] + 1
        finally:
            browser.close()


def test_e2e_message_menu_copy_markdown_and_plain_text(live_server: str):
    with playwright_sync.sync_playwright() as p:
        try:
            browser = _launch_browser(p)
        except Exception as exc:
            pytest.skip(f"Chromium browser not installed locally: {exc}")
        try:
            raw_md = 'Here is **bold** and `"quoted"` text:\n\n```python\nprint("hello")\n```'
            req = urllib.request.Request(
                f"{live_server}/api/channels/general/messages",
                data=json.dumps(
                    {
                        "author_handle": "devin-bot",
                        "author_display_name": "Devin Bot",
                        "author_kind": "agent",
                        "content": raw_md,
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 201

            context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
            page = context.new_page()
            page.goto(live_server, wait_until="domcontentloaded")
            page.locator("#sse-status", has_text="live").wait_for(timeout=10000)

            card = page.locator("#messages-list .message-card", has_text="Here is bold")
            card.wait_for(timeout=10000)
            card.hover()

            # Open message hamburger menu and copy raw markdown
            card.locator(".msg-menu-trigger").click()
            menu = card.locator(".msg-menu")
            assert menu.is_visible()
            menu.get_by_role("menuitem", name="Copy markdown").click()
            assert not menu.is_visible()
            card.locator(".msg-menu-trigger", has_text="Copied").wait_for(timeout=3000)
            copied_md = page.evaluate("() => navigator.clipboard.readText()")
            assert copied_md == raw_md

            # Copy plain text
            card.locator(".msg-menu-trigger").click()
            menu.get_by_role("menuitem", name="Copy plain text").click()
            card.locator(".msg-menu-trigger", has_text="Copied").wait_for(timeout=3000)
            copied_text = page.evaluate("() => navigator.clipboard.readText()")
            assert "Here is bold" in copied_text
            assert "**bold**" not in copied_text
        finally:
            browser.close()
