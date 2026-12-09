#!/usr/bin/env python3
"""Send a task result to a Feishu custom bot."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True, help="Human-readable task name")
    parser.add_argument("--status", choices=("success", "failure"), required=True)
    parser.add_argument("--exit-code", type=int, required=True)
    parser.add_argument("--duration", type=float, required=True, help="Duration in seconds")
    parser.add_argument("--command", required=True)
    parser.add_argument("--started-at", required=True)
    parser.add_argument("--finished-at", required=True)
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--tail-lines", type=int, default=30)
    return parser.parse_args()


def _read_log_tail(path: Path | None, line_count: int) -> str | None:
    if path is None or line_count <= 0 or not path.is_file():
        return None
    lines = path.read_text(errors="replace").splitlines()
    if not lines:
        return None
    tail = "\n".join(lines[-line_count:])
    return tail[-6000:]


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _markdown(value: str) -> str:
    return value.replace("\\", "\\\\").replace("`", "\\`")


def _build_payload(args: argparse.Namespace, host: str, log_tail: str | None) -> dict:
    succeeded = args.status == "success"
    title = "任务完成" if succeeded else "任务失败"
    color = "green" if succeeded else "red"
    fields = [
        ("任务", args.name),
        ("状态", "成功" if succeeded else "失败"),
        ("退出码", str(args.exit_code)),
        ("耗时", _format_duration(args.duration)),
        ("主机", host),
        ("开始", args.started_at),
        ("结束", args.finished_at),
    ]
    details = "\n".join(f"**{label}**：{_markdown(value)}" for label, value in fields)
    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": details}},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**命令**\n`{_markdown(args.command)}`"},
        },
    ]
    if log_tail:
        log_tail = log_tail.replace("```", "'''\n")
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**日志末尾**\n```\n{log_tail}\n```"},
            }
        )
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
            "elements": elements,
        },
    }


def _sign_payload(payload: dict, secret: str | None) -> None:
    if not secret:
        return
    timestamp = str(int(time.time()))
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
    payload["timestamp"] = timestamp
    payload["sign"] = base64.b64encode(digest).decode()


def main() -> int:
    args = _parse_args()
    webhook = os.environ.get("FEISHU_WEBHOOK_URL")
    if not webhook:
        print("FEISHU_WEBHOOK_URL is not set; notification skipped.", file=sys.stderr)
        return 2
    if args.tail_lines < 0:
        print("--tail-lines must be non-negative.", file=sys.stderr)
        return 2

    payload = _build_payload(args, socket.gethostname(), _read_log_tail(args.log_file, args.tail_lines))
    _sign_payload(payload, os.environ.get("FEISHU_SECRET"))
    request = urllib.request.Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode())
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        print(f"Feishu notification failed: {error}", file=sys.stderr)
        return 1
    result_code = result.get("code", result.get("StatusCode", 0))
    if result_code != 0:
        print(f"Feishu notification rejected: {result}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
