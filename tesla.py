#!/usr/bin/env python3
"""Tesla: a terminal model checker for a local NVIDIA proxy."""

import argparse
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from getpass import getpass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parent
ENV = Path(os.getenv("TESLA_ENV_FILE") or ROOT / ".env")
LATEST = ROOT / ".tesla" / "latest.json"
KEY_LINE = re.compile(r"^\s*(?:export\s+)?(NVIDIA_API_KEY(?:_([0-9]+))?)\s*=\s*(.*?)\s*$")
KEY = re.compile(r"nvapi-[A-Za-z0-9_-]+\Z")
MODEL = re.compile(r"[A-Za-z0-9_.:/-]{1,256}\Z")
CHAT, EMBED, COMPLETE, DECIDE, SYSTEM = ("/v1/" + path for path in (
    "chat/completions", "embeddings", "completions", "decisions", "systemone",
))
ROUTES = (CHAT, EMBED, COMPLETE, DECIDE, SYSTEM)
BANNER = (
    "████████╗███████╗███████╗██╗      █████╗",
    "╚══██╔══╝██╔════╝██╔════╝██║     ██╔══██╗",
    "   ██║   █████╗  ███████╗██║     ███████║",
    "   ██║   ██╔══╝  ╚════██║██║     ██╔══██║",
    "   ██║   ███████╗███████║███████╗██║  ██║",
    "   ╚═╝   ╚══════╝╚══════╝╚══════╝╚═╝  ╚═╝",
)
STATUS = {
    202: "PENDING", 400: "BAD REQUEST", 401: "KEY REJECTED", 402: "PAYMENT REQUIRED",
    403: "FORBIDDEN", 404: "NOT FOUND", 422: "BAD REQUEST", 429: "RATE LIMITED",
    503: "UNAVAILABLE", 504: "TIMEOUT",
}


def color(text, code):
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb":
        return f"\033[{code}m{text}\033[0m"
    return text


def write_private(path, content):
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def add_key():
    if not sys.stdin.isatty():
        raise ValueError("Use an interactive terminal to enter the key.")
    key = getpass("NVIDIA API key: ").strip()
    if not KEY.fullmatch(key):
        raise ValueError("Expected a key starting with nvapi-.")
    with ENV.with_name(ENV.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = ENV.read_bytes() if ENV.exists() else b""
        text = original.decode("utf-8-sig")
        values = dict(os.environ)
        for line in text.splitlines():
            if match := KEY_LINE.fullmatch(line):
                if key == match[3].split(" #", 1)[0].strip("'\""):
                    raise ValueError("This key already exists.")
                values.setdefault(match[1], match[3])
        entries = [match for name, value in values.items() if (match := KEY_LINE.fullmatch(f"{name}={value}"))]
        if any(key == entry[3] for entry in entries):
            raise ValueError("This key already exists.")
        slots = {int(entry[2] or 1) for entry in entries}
        for line in (os.getenv("DISABLED_KEYS", ""), *re.findall(r"^\s*(?:export\s+)?DISABLED_KEYS\s*=([^\n]*)", text, re.M)):
            slots.update(int(number) for number in re.findall(r"[0-9]+", line.split("#", 1)[0]))
        slot = max(slots, default=0) + 1
        name = "NVIDIA_API_KEY" if slot == 1 else f"NVIDIA_API_KEY_{slot}"
        newline = b"\r\n" if b"\r\n" in original else b"\n"
        separator = newline if original and not original.endswith(b"\n") else b""
        write_private(ENV, original + separator + f"{name}={key}".encode() + newline)
    print(f"Saved {name}.")


def request(port, path, payload=None, timeout=25):
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        if payload is None:
            connection.request("GET", path)
        else:
            connection.request("POST", path, json.dumps(payload), {
                "Content-Type": "application/json", "X-Tesla-Wait": "1",
            })
        response = connection.getresponse()
        try:
            data = json.loads(response.read())
        except (ValueError, UnicodeError):
            data = {}
        return response.status, response.headers, data if isinstance(data, dict) else {}
    finally:
        connection.close()


@contextmanager
def local_proxy(port):
    child = None
    try:
        script = os.getenv("TESLA_PROXY_SCRIPT")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        except ConnectionRefusedError:
            if not script:
                raise ValueError(f"Start your NVIDIA proxy on port {port} first.") from None
            child = subprocess.Popen([sys.executable, script, "--port", str(port)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(40):
                if child.poll() is not None:
                    raise ValueError(f"Could not start the local proxy on port {port}.")
                try:
                    request(port, "/healthz", timeout=0.5)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise ValueError("The local proxy did not start.")
        yield
    finally:
        if child and child.poll() is None:
            child.terminate()
            child.wait()


def probe(item, port):
    model = item["id"]
    row = {"id": model, "status": "UNSUPPORTED", "http": None, "latency_ms": None}
    kind = str(item.get("model_type") or "").lower()
    declared = item.get("supported_endpoints")
    if model == "nvidia/ai-synthetic-video-detector" or kind in {"audio", "image", "rerank", "video", "tts", "asr"}:
        return row, None
    if model == "nvidia/nemotron-3.5-decision-8b":
        route = SYSTEM
    elif isinstance(declared, list) and declared:
        route = next((path for path in ROUTES if path in declared), None)
        if route is None:
            return row, None
    elif kind in {"embedding", "embeddings"} or re.search(r"(?:^|[-/])(?:embed|embedqa)(?:[\d-]|$)", model) or model == "nvidia/nvclip":
        route = EMBED
    else:
        route = CHAT

    fields = {
        CHAT: ({"messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 32}, "choices"),
        COMPLETE: ({"prompt": "One plus one equals", "max_tokens": 12}, "choices"),
        EMBED: ({"input": ["Tesla connectivity check."]}, "data"),
        DECIDE: ({"state": "The sample says OK.", "questions": {"check": {"type": "noul", "instructions": "Does it say OK?"}}}, "answers"),
    }
    payload, result_field = fields[DECIDE if route == SYSTEM else route]
    payload["model"] = model
    if route == EMBED and model != "nvidia/nvclip":
        payload["input_type"] = "query"

    started = time.monotonic()
    retry = None
    try:
        code, headers, response = request(port, route, payload, timeout=80)
        row["http"] = code
        retry = headers.get("Retry-After")
        status = STATUS.get(code, "UPSTREAM ERROR" if code >= 500 else "HTTP ERROR")
        if code == 200:
            status = "ONLINE" if response.get(result_field) and not response.get("error") else "INVALID RESPONSE"
        elif code == 400 and "degraded function cannot be invoked" in str(response).lower():
            status = "DEGRADED"
        elif code == 503 and headers.get("X-Tesla-Config") == "missing-keys":
            status = "NO KEYS"
        row["status"] = status
    except TimeoutError:
        row["status"] = "TIMEOUT"
    except (OSError, HTTPException):
        row["status"] = "CONNECTION ERROR"
    row["latency_ms"] = round((time.monotonic() - started) * 1000)
    return row, retry


def pause_for_limit(header):
    if not header:
        return 15
    if header.isascii() and header.isdecimal():
        return min(int(header), 61) if len(header) < 10 else 61
    try:
        return (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return 15


def show_row(row):
    status = row["status"]
    shade = "92" if status == "ONLINE" else "33" if status in {"PENDING", "TIMEOUT", "DEGRADED", "RATE LIMITED"} else "90" if row["http"] is None else "91"
    code = row["http"] or "-"
    elapsed = "-" if row["latency_ms"] is None else f"{row['latency_ms']}ms"
    print(f"{color(f'{status:<17}', shade)} {str(code):>3} {elapsed:>8}  {row['id']}", flush=True)


def scan(port, match=""):
    rows = []
    note = ""
    with local_proxy(port):
        print("Reading NVIDIA model list…", flush=True)
        code, _, response = request(port, "/v1/models")
        if code != 200 or not isinstance(response.get("data"), list):
            raise ValueError(f"Expected a model catalog from the proxy (HTTP {code}).")
        catalog = {}
        for item in response["data"]:
            name = str(item.get("id", "")) if isinstance(item, dict) else ""
            if MODEL.fullmatch(name) and not name.startswith("nvapi-") and match.casefold() in name.casefold():
                catalog[name] = item
        if not catalog:
            raise ValueError("No models matched.")
        models = sorted(catalog)
        print(f"{len(models)} models\n")
        limited = False
        try:
            for index, name in enumerate(models, start=1):
                print(f"{index:>2}/{len(models)}  ", end="", flush=True)
                row, retry = probe(catalog[name], port)
                rows.append(row)
                show_row(row)
                if row["status"] in {"KEY REJECTED", "NO KEYS"}:
                    note = "Scan stopped because the proxy has no usable NVIDIA keys."
                    break
                if index == len(models) or row["status"] == "UNSUPPORTED":
                    continue
                if row["http"] == 429:
                    delay = max(2, pause_for_limit(retry))
                    if limited or delay > 60:
                        note = "Scan stopped after NVIDIA rate limiting."
                        break
                    print(f"Waiting {delay:.0f} seconds for NVIDIA rate limit")
                    limited = True
                else:
                    limited, delay = False, 2
                time.sleep(delay)
        except KeyboardInterrupt:
            print()
            note = "Scan interrupted."
    rows.extend({"id": name, "status": "NOT TESTED", "http": None, "latency_ms": None} for name in models[len(rows):])
    LATEST.parent.mkdir(mode=0o700, exist_ok=True)
    report = {"finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "filter": match, "models": rows, "note": note}
    write_private(LATEST, (json.dumps(report, indent=2) + "\n").encode())
    print(note or "Scan saved.")


def last():
    if not LATEST.is_file():
        raise ValueError("No saved scan yet.")
    report = json.loads(LATEST.read_text(encoding="utf-8"))
    print(color(f"LATEST SCAN  {report['finished_at']}", "36"))
    for row in report["models"]:
        show_row(row)
    if report.get("note"):
        print(report["note"])


def menu(port):
    for line, code in zip(BANNER, (45, 44, 43, 42, 41, 35)):
        print(color(line, f"1;38;5;{code}"))
    actions = {"1": lambda: scan(port), "2": last, "3": add_key}
    while True:
        print("\n1  Scan NVIDIA models\n2  Last scan\n3  Add NVIDIA key\n0  Exit")
        choice = input(color("tesla > ", "92")).strip()
        if choice == "0":
            return
        if choice in actions:
            try:
                actions[choice]()
            except (ValueError, OSError, HTTPException) as error:
                print(color(str(error), "91"), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(prog="tesla")
    parser.add_argument("command", nargs="?", choices=("scan", "last", "add-key"))
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--filter", default="", help="match part of a model ID when scanning")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1–65535")
    if args.command == "scan":
        scan(args.port, args.filter)
    elif args.command == "last":
        last()
    elif args.command == "add-key":
        add_key()
    elif sys.stdin.isatty():
        menu(args.port)
    else:
        parser.print_help()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, HTTPException, KeyError, TypeError) as error:
        sys.exit(str(error))
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
