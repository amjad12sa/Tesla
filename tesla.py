#!/usr/bin/env python3
"""Tesla's terminal interface for NVIDIA inference and model health."""

import argparse
import sys
from collections import Counter
from getpass import getpass

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

import proxy
from tesla_config import add_key, config, key_entries
from tesla_scan import load_report, run_scan

ACCENT = "#80f7be"
SECONDARY = "#a4beb3"
STYLES = {
    "ONLINE": "bold bright_green", "RATE LIMITED": "bold yellow", "PENDING": "yellow",
    "DEGRADED": "bold yellow", "UNSUPPORTED": "dim", "NOT TESTED": "dim", "LEGACY OK": "green",
}
console = Console()
BANNER = (
    "████████╗███████╗███████╗██╗      █████╗",
    "╚══██╔══╝██╔════╝██╔════╝██║     ██╔══██╗",
    "   ██║   █████╗  ███████╗██║     ███████║",
    "   ██║   ██╔══╝  ╚════██║██║     ██╔══██║",
    "   ██║   ███████╗███████║███████╗██║  ██║",
    "   ╚═╝   ╚══════╝╚══════╝╚══════╝╚═╝  ╚═╝",
)


def display_report(report):
    rows = report["models"]
    heading = Text("LATEST SCAN", style=f"bold {ACCENT}")
    heading.append("  /  " + report["finished_at"], style="dim")
    table = Table(title=heading, title_justify="left", box=box.SIMPLE_HEAD,
                  header_style=f"bold {SECONDARY}", border_style=ACCENT)
    table.add_column("Model", overflow="fold")
    table.add_column("Status", no_wrap=True)
    table.add_column("HTTP", justify="right")
    table.add_column("Time", justify="right", no_wrap=True)
    for row in rows:
        latency = "—" if row["latency_ms"] is None else f"{row['latency_ms']:,} ms"
        table.add_row(Text(row["id"]), Text(row["status"], style=STYLES.get(row["status"], "red")),
                      str(row["http"] or "—"), latency)
    console.print(table)
    counts = Counter(row["status"] for row in rows)
    summary = Text("  //  ".join(f"{count} {status.lower()}" for status, count in counts.most_common()))
    scope = report.get("filter") or "all models"
    summary.append(f"  •  Scope: {scope}", style="dim")
    console.print(summary)
    if report.get("note"):
        console.print(Text(report["note"], style="yellow"))


def scan(port=None, query="", legacy=False):
    with console.status("Fetching the NVIDIA catalog…", spinner="dots", spinner_style=ACCENT) as progress:
        def update(kind, *data):
            if kind == "catalog":
                base, count = data
                console.print(Text(f"NVIDIA · {base} · {count} models", style=SECONDARY))
            elif kind == "probe":
                index, total, model = data
                progress.update(Text(f"{index}/{total}  {model}", style=ACCENT))
            elif kind == "result":
                index, total, row = data
                line = Text(f"{index:>2}/{total}  ", style="dim")
                line.append(f"{row['status']:<17}", style=STYLES.get(row["status"], "red"))
                line.append(row["id"])
                console.print(line)
            elif kind == "wait":
                progress.update(f"NVIDIA rate limit · waiting {data[0]:.0f} seconds")

        report = run_scan(port, query, notify=update, legacy=legacy)
    console.print()
    display_report(report)
    return 1 if report.get("note") else 0


def last():
    report = load_report()
    if report is None:
        raise ValueError("No saved scan. Run `tesla scan`.")
    display_report(report)


def save_key():
    if not sys.stdin.isatty():
        raise ValueError("Run add-key in an interactive terminal so the key can be entered privately.")
    name = add_key(getpass("NVIDIA API key (hidden): "))
    console.print(Text(f"Saved {name} in .env. Tesla picks it up on the next request.", style=ACCENT))


def keys():
    entries = key_entries(config())
    if not entries:
        console.print("No NVIDIA keys configured. Run `tesla add-key`.")
        return
    table = Table(title="NVIDIA KEY SLOTS", title_justify="left", box=box.SIMPLE_HEAD,
                  header_style=f"bold {SECONDARY}", border_style=ACCENT)
    table.add_column("Variable")
    table.add_column("Configuration")
    for _, name, _, disabled in entries:
        table.add_row(name, "[yellow]DISABLED[/]" if disabled else f"[{ACCENT}]ENABLED[/]")
    console.print(table)


def run_action(action):
    try:
        return action() or 0
    except (ValueError, OSError) as exc:
        console.print(Text(f"ERROR  //  {exc}", style="red"))
        return 1


def menu():
    colors = ("#34d6ff", "#35e8de", "#52f1bd", "#74f69f", "#a1fa87", "#c2fb77")
    console.print()
    for line, color in zip(BANNER, colors):
        console.print(Text(line, style=f"bold {color}"))

    options = {
        "1": ("Scan NVIDIA models", scan),
        "2": ("Show latest scan", last),
        "3": ("Add NVIDIA key", save_key),
        "4": ("List key slots", keys),
        "5": ("Start proxy", serve_from_menu),
    }
    while True:
        console.print()
        for number, (label, _) in options.items():
            console.print(f"[bright_cyan]{number}[/]  {label}")
        console.print("[dim]0  Exit[/]")
        choice = console.input("[bold bright_green]tesla > [/]").strip()
        if choice == "0":
            return 0
        if choice in options:
            run_action(options[choice][1])
        else:
            console.print("[yellow]Choose a number from 0 to 5.[/]")


def serve_from_menu():
    value = input("Local port [8080]: ").strip()
    if value and (not value.isascii() or not value.isdecimal() or len(value) > 5):
        raise ValueError("Choose a port from 1 to 65535.")
    port = int(value) if value else 8080
    if not 1 <= port <= 65535:
        raise ValueError("Choose a port from 1 to 65535.")
    try:
        proxy.serve(port)
    except SystemExit as exc:
        if exc.code:
            raise ValueError(f"Could not start the proxy on port {port}.") from None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tesla", description="Tesla · NVIDIA proxy console")
    commands = parser.add_subparsers(dest="command")
    scanner = commands.add_parser("scan", help="probe the current NVIDIA catalog through Tesla")
    scanner.add_argument("--filter", default="", help="match part of a model ID")
    scanner.add_argument("--port", type=int, help="require a running Tesla proxy on this port")
    commands.add_parser("last", help="view the latest saved scan")
    commands.add_parser("add-key", help="save a NVIDIA API key to .env")
    commands.add_parser("keys", help="show configured key slots")
    server = commands.add_parser("serve", help="start the Tesla proxy")
    server.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    if getattr(args, "port", None) is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.command is None and not sys.stdin.isatty():
        parser.print_help()
        return 0

    if args.command is None:
        return menu()

    if args.command == "scan":
        return run_action(lambda: scan(args.port, args.filter))
    if args.command == "serve":
        return run_action(lambda: proxy.serve(args.port))
    return run_action({"last": last, "add-key": save_key, "keys": keys}[args.command])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
