"""Shared scanner and saved reports for Tesla's CLI and dashboard."""

import json
import logging
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Event, Thread

import requests
from werkzeug.serving import make_server

import proxy
from model_probes import has_inference_result, model_probe
from tesla_config import ROOT, STATE_DIR, atomic_write

LATEST = STATE_DIR / "latest.json"
LEGACY = ROOT / "working_models.txt"


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def status_for(code):
    labels = {
        202: "PENDING", 400: "BAD REQUEST", 401: "KEY REJECTED", 402: "PAYMENT REQUIRED",
        403: "FORBIDDEN", 404: "NOT FOUND", 422: "BAD REQUEST", 429: "RATE LIMITED",
        503: "UNAVAILABLE", 504: "TIMEOUT",
    }
    return labels.get(code, "UPSTREAM ERROR" if code >= 500 else "HTTP ERROR")


def upstream_degraded(response):
    try:
        data = response.json()
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    message = data.get("error") or data.get("detail") or data.get("message")
    if isinstance(message, dict):
        message = message.get("message")
    return isinstance(message, str) and "degraded function cannot be invoked" in message.casefold()


def probe_model(session, base, item):
    row = {"id": item["id"], "route": None, "status": "UNSUPPORTED", "http": None, "latency_ms": None}
    probe = model_probe(item)
    if probe is None:
        return row, None
    route, payload = probe
    row["route"] = route
    started = time.monotonic()
    retry = None
    try:
        with session.post(base + route, json=payload, headers={"X-Tesla-Wait": "1"},
                          timeout=(3, 80), allow_redirects=False) as response:
            row["http"] = response.status_code
            retry = response.headers.get("Retry-After")
            row["status"] = status_for(response.status_code)
            if response.status_code == 200:
                try:
                    valid = has_inference_result(route, response.json())
                except ValueError:
                    valid = False
                row["status"] = "ONLINE" if valid else "INVALID RESPONSE"
            elif response.status_code == 400 and upstream_degraded(response):
                row["status"] = "DEGRADED"
            elif response.status_code == 503 and response.headers.get("X-Tesla-Config") == "missing-keys":
                row["status"] = "NO KEYS"
    except requests.Timeout:
        row["status"] = "TIMEOUT"
    except requests.RequestException:
        row["status"] = "CONNECTION ERROR"
    row["latency_ms"] = round((time.monotonic() - started) * 1000)
    return row, retry


def retry_seconds(header):
    if header and header.isascii() and header.isdecimal() and len(header) <= 10:
        return int(header)
    if header:
        try:
            return max(0, (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return 15


def proxy_online(session, port):
    base = f"http://127.0.0.1:{port}"
    try:
        with session.get(base + "/healthz", timeout=(0.25, 0.5), allow_redirects=False) as response:
            return response.status_code == 200 and response.json().get("service") == "Tesla"
    except (requests.RequestException, ValueError, AttributeError):
        return False


@contextmanager
def scan_proxy(session, port):
    target = port or 8080
    if proxy_online(session, target):
        yield f"http://127.0.0.1:{target}"
        return
    if port is not None:
        raise ValueError(f"Tesla proxy is unavailable on port {port}. Start it with `tesla serve --port {port}`.")

    logger = logging.getLogger("werkzeug")
    previous_level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        with make_server("127.0.0.1", 0, proxy.app, threaded=True) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
    finally:
        logger.setLevel(previous_level)


def fetch_catalog(session, base, query):
    try:
        with session.get(base + "/v1/models", timeout=(3, 25), allow_redirects=False) as response:
            if response.status_code != 200:
                raise ValueError(f"Catalog request returned HTTP {response.status_code}.")
            catalog = response.json()
    except requests.exceptions.JSONDecodeError:
        raise ValueError("Tesla received invalid JSON from the catalog.") from None
    except requests.RequestException:
        raise ValueError("Could not fetch the model catalog through Tesla.") from None
    entries = catalog.get("data") if isinstance(catalog, dict) else None
    if not isinstance(entries, list):
        raise ValueError("Tesla received an invalid model catalog.")
    unique = {item["id"]: item for item in entries if isinstance(item, dict) and proxy.safe_model_id(item.get("id"))}
    if not unique:
        raise ValueError("NVIDIA returned an empty catalog.")
    return [unique[name] for name in sorted(unique) if query.casefold() in name.casefold()]


def run_scan(port=None, query="", notify=None, cancel=None, legacy=False):
    notify = notify or (lambda *_: None)
    cancel = cancel or Event()
    report = {"started_at": utc_now(), "filter": query, "models": []}
    rows = report["models"]
    with requests.Session() as session:
        session.trust_env = False
        with scan_proxy(session, port) as base:
            models = fetch_catalog(session, base, query)
            if not models:
                raise ValueError("No catalog models match that filter.")
            model_count = len(models)
            notify("catalog", base, model_count)
            consecutive_limits = 0
            try:
                for index, item in enumerate(models, start=1):
                    if cancel.is_set():
                        break
                    notify("probe", index, model_count, item["id"])
                    row, retry = probe_model(session, base, item)
                    rows.append(row)
                    notify("result", index, model_count, row)
                    if len(rows) == model_count or row["route"] is None:
                        continue
                    if row["status"] in {"KEY REJECTED", "NO KEYS"}:
                        report["note"] = "No usable NVIDIA keys. Check the configured keys or run `tesla add-key`."
                        break
                    if row["http"] == 429:
                        consecutive_limits += 1
                        delay = max(2, retry_seconds(retry))
                        if delay > 60 or consecutive_limits >= 2:
                            report["note"] = "Scan stopped after NVIDIA rate limiting."
                            break
                        notify("wait", delay)
                    else:
                        consecutive_limits = 0
                        delay = 2
                    if cancel.wait(delay):
                        break
            except KeyboardInterrupt:
                cancel.set()

    if cancel.is_set() and len(rows) < len(models):
        report["note"] = "Scan interrupted. Unchecked models are marked NOT TESTED."
    for item in models[len(rows):]:
        rows.append({"id": item["id"], "route": None, "status": "NOT TESTED", "http": None, "latency_ms": None})
    report["finished_at"] = utc_now()
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    atomic_write(LATEST, (json.dumps(report, indent=2) + "\n").encode())
    if legacy and not report.get("note"):
        online = sorted((row["latency_ms"], row["id"]) for row in rows if row["status"] == "ONLINE")
        atomic_write(LEGACY, "".join(f"{model}\n" for _, model in online).encode())
    return report


def load_report():
    if LATEST.exists():
        try:
            report = json.loads(LATEST.read_text(encoding="utf-8"))
            if isinstance(report["finished_at"], str) and isinstance(report["models"], list):
                fields = {"id", "status", "http", "latency_ms"}
                if all(isinstance(row, dict) and fields <= row.keys() for row in report["models"]):
                    return report
        except (ValueError, KeyError, TypeError):
            pass
        raise ValueError("The saved report could not be read. Run a scan to replace it.")
    if LEGACY.exists():
        models = [name for name in LEGACY.read_text(encoding="utf-8-sig").splitlines() if proxy.safe_model_id(name)]
        if models:
            return {
                "finished_at": datetime.fromtimestamp(LEGACY.stat().st_mtime, timezone.utc).isoformat(timespec="seconds"),
                "note": "Imported from working_models.txt. The old checker saved successful model IDs only.",
                "filter": "legacy results",
                "models": [{"id": model, "status": "LEGACY OK", "http": None, "latency_ms": None} for model in models],
            }
    return None
