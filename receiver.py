#!/usr/bin/env python3
"""Minimal macOS receiver for ClipBridge (stdlib only).

Polls GET /clips, deduplicates by clip ID, prints/notifies incoming items,
and only writes to the macOS pasteboard on explicit user action or --auto-copy.
Never auto-opens URLs.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable


def _load_dotenv_minimal(path: str = ".env") -> None:
    """Load simple KEY=VALUE lines from .env without overriding existing env vars."""
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        return


def is_safe_http_url(text: str) -> bool:
    """Return True only for single-token http/https URLs with a host."""
    candidate = text.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return False
    parsed = urllib.parse.urlparse(candidate)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def copy_to_clipboard(text: str) -> bool:
    """Write text to macOS general pasteboard (NSPasteboard) via pbcopy."""
    if platform.system() != "Darwin":
        print("Clipboard copy via pbcopy is only supported on macOS.", file=sys.stderr)
        return False
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
        return True
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Failed to copy to clipboard: {exc}", file=sys.stderr)
        return False


def send_macos_notification(title: str, message: str) -> bool:
    """Display a macOS notification safely using osascript argv (no shell/script interpolation)."""
    if platform.system() != "Darwin":
        return False
    preview = message.replace("\n", " ").strip()
    if len(preview) > 120:
        preview = preview[:117] + "..."
    script = (
        "on run argv\n"
        "  display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run"
    )
    try:
        subprocess.run(
            ["osascript", "-e", script, title, preview],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def open_url_in_browser(text: str) -> bool:
    """Open an http/https URL in the default macOS browser after explicit user action."""
    if not is_safe_http_url(text):
        print("Refusing to open non-http(s) value.", file=sys.stderr)
        return False
    if platform.system() != "Darwin":
        print("Opening URL via `open` is only supported on macOS.", file=sys.stderr)
        return False
    try:
        subprocess.run(["open", text.strip()], check=True)
        return True
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Failed to open URL: {exc}", file=sys.stderr)
        return False


def fetch_clips(base_url: str, token: str, since_id: int, timeout: float = 5.0) -> dict[str, Any]:
    """Call GET /clips?since=<id> with X-Clip-Token header."""
    url = f"{base_url.rstrip('/')}/clips?since={since_id}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "X-Clip-Token": token,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def format_clip(clip: dict[str, Any]) -> str:
    clip_id = clip["id"]
    source = clip.get("source") or "unknown"
    text = clip["text"]
    tag = " [URL]" if is_safe_http_url(text) else ""
    created = clip.get("created_at", "")
    return f"[#{clip_id}]{tag} ({source} @ {created}) {text}"


@dataclass
class ClipReceiver:
    """Stateful deduplicating clip processor with safe opt-in clipboard behavior."""

    auto_copy: bool = False
    notify: bool = True
    since_id: int = 0
    seen_ids: set[int] = field(default_factory=set)
    clips_by_id: dict[int, dict[str, Any]] = field(default_factory=dict)
    latest_id: int | None = None
    copy_fn: Callable[[str], bool] = copy_to_clipboard
    notify_fn: Callable[[str, str], bool] = send_macos_notification
    open_fn: Callable[[str], bool] = open_url_in_browser
    print_fn: Callable[[str], None] = print
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def ingest_response(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Deduplicate incoming clips by ID, advance cursor, notify/print, and optionally copy."""
        incoming = payload.get("clips") or []
        new_clips: list[dict[str, Any]] = []
        with self._lock:
            for clip in incoming:
                clip_id = int(clip["id"])
                if clip_id in self.seen_ids:
                    continue
                self.seen_ids.add(clip_id)
                self.clips_by_id[clip_id] = clip
                self.latest_id = clip_id
                if clip_id > self.since_id:
                    self.since_id = clip_id
                new_clips.append(clip)

            server_latest = payload.get("latest_id")
            if isinstance(server_latest, int) and server_latest > self.since_id:
                self.since_id = server_latest

        for clip in new_clips:
            self.print_fn(format_clip(clip))
            if self.notify:
                title = "ClipBridge URL" if is_safe_http_url(clip["text"]) else "ClipBridge Clip"
                self.notify_fn(title, clip["text"])
            if self.auto_copy:
                if self.copy_fn(clip["text"]):
                    self.print_fn(f"  -> Copied clip #{clip['id']} to clipboard (--auto-copy).")
        return new_clips

    def _resolve_clip(self, clip_id: int | None) -> dict[str, Any] | None:
        with self._lock:
            target_id = self.latest_id if clip_id is None else clip_id
            if target_id is None:
                return None
            return self.clips_by_id.get(target_id)

    def copy_clip(self, clip_id: int | None = None) -> bool:
        clip = self._resolve_clip(clip_id)
        if clip is None:
            self.print_fn("No matching clip available to copy.")
            return False
        ok = self.copy_fn(clip["text"])
        if ok:
            self.print_fn(f"Copied clip #{clip['id']} to clipboard.")
        return ok

    def open_clip(self, clip_id: int | None = None) -> bool:
        clip = self._resolve_clip(clip_id)
        if clip is None:
            self.print_fn("No matching clip available to open.")
            return False
        if not is_safe_http_url(clip["text"]):
            self.print_fn(f"Clip #{clip['id']} is not a safe http/https URL; refusing to open.")
            return False
        ok = self.open_fn(clip["text"])
        if ok:
            self.print_fn(f"Opened clip #{clip['id']}.")
        return ok

    def recent_clips(self, count: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            ids = sorted(self.clips_by_id.keys())[-count:]
            return [self.clips_by_id[i] for i in ids]


def _parse_optional_id(arg: str) -> int | None:
    stripped = arg.strip()
    if not stripped:
        return None
    if stripped.startswith("#"):
        stripped = stripped[1:]
    try:
        return int(stripped)
    except ValueError:
        return -1


def run_interactive(receiver: ClipReceiver, base_url: str, token: str, interval: float, stop_event: threading.Event) -> None:
    def poll_loop() -> None:
        while not stop_event.is_set():
            try:
                data = fetch_clips(base_url, token, receiver.since_id)
                receiver.ingest_response(data)
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    print("ERROR: Unauthorized (401). Check CLIP_TOKEN.", file=sys.stderr)
                    stop_event.set()
                    return
                print(f"Poll error: HTTP {exc.code}", file=sys.stderr)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                print(f"Poll error: {exc}", file=sys.stderr)
            stop_event.wait(interval)

    poller = threading.Thread(target=poll_loop, daemon=True)
    poller.start()

    print(f"Listening on {base_url} every {interval:.1f}s (auto-copy={'ON' if receiver.auto_copy else 'OFF'}, auto-open=OFF).")
    if sys.stdin.isatty():
        print("Commands: c [id] = copy, o [id] = open URL, l = list recent, q = quit")
        while not stop_event.is_set():
            try:
                line = input().strip()
            except (EOFError, KeyboardInterrupt):
                stop_event.set()
                break
            if not line:
                continue
            parts = line.split(None, 1)
            cmd = parts[0].lower()
            arg = parts[1] if len(parts) > 1 else ""
            if cmd in ("q", "quit", "exit"):
                stop_event.set()
                break
            if cmd in ("l", "list"):
                recent = receiver.recent_clips()
                if not recent:
                    print("No clips received yet.")
                else:
                    for clip in recent:
                        print(format_clip(clip))
                continue
            if cmd in ("c", "copy"):
                cid = _parse_optional_id(arg)
                if cid == -1:
                    print("Usage: c [clip_id]")
                else:
                    receiver.copy_clip(cid)
                continue
            if cmd in ("o", "open"):
                cid = _parse_optional_id(arg)
                if cid == -1:
                    print("Usage: o [clip_id]")
                else:
                    receiver.open_clip(cid)
                continue
            print("Unknown command. Use: c [id], o [id], l, q")
    else:
        try:
            while not stop_event.is_set():
                stop_event.wait(0.5)
        except KeyboardInterrupt:
            stop_event.set()

    poller.join(timeout=1.0)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Poll a ClipBridge server and copy/open incoming items on explicit action."
    )
    parser.add_argument(
        "--url",
        default=os.getenv("CLIP_SERVER_URL", "http://127.0.0.1:8000"),
        help="Base URL of ClipBridge server (default: CLIP_SERVER_URL or http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds (default: 2.0)",
    )
    parser.add_argument(
        "--since",
        type=int,
        default=0,
        help="Start polling after this clip ID (default: 0)",
    )
    parser.add_argument(
        "--from-now",
        action="store_true",
        help="Skip existing clips on startup and only show newly arriving ones",
    )
    parser.add_argument(
        "--auto-copy",
        action="store_true",
        help="Explicit opt-in: automatically copy every new clip to macOS clipboard",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Disable macOS notification banners",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Poll once, print any new clips, and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _load_dotenv_minimal()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    token = os.getenv("CLIP_TOKEN", "")
    if not token:
        print("ERROR: CLIP_TOKEN environment variable is required.", file=sys.stderr)
        return 1
    if args.interval <= 0:
        print("ERROR: --interval must be > 0.", file=sys.stderr)
        return 1
    if args.since < 0:
        print("ERROR: --since must be >= 0.", file=sys.stderr)
        return 1

    since_id = args.since
    if args.from_now:
        try:
            initial = fetch_clips(args.url, token, 0)
            latest = initial.get("latest_id")
            if isinstance(latest, int):
                since_id = max(since_id, latest)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                print("ERROR: Unauthorized (401). Check CLIP_TOKEN.", file=sys.stderr)
                return 1
            print(f"ERROR: Could not fetch initial state (HTTP {exc.code}).", file=sys.stderr)
            return 1
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            print(f"ERROR: Could not connect to {args.url}: {exc}", file=sys.stderr)
            return 1

    receiver = ClipReceiver(
        auto_copy=args.auto_copy,
        notify=not args.no_notify,
        since_id=since_id,
    )

    if args.once:
        try:
            data = fetch_clips(args.url, token, receiver.since_id)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                print("ERROR: Unauthorized (401). Check CLIP_TOKEN.", file=sys.stderr)
                return 1
            print(f"ERROR: Poll failed (HTTP {exc.code}).", file=sys.stderr)
            return 1
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            print(f"ERROR: Poll failed: {exc}", file=sys.stderr)
            return 1
        receiver.ingest_response(data)
        return 0

    stop_event = threading.Event()
    run_interactive(receiver, args.url, token, args.interval, stop_event)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
