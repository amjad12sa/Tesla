"""Interactive dashboard for Tesla's scanner, credentials, and proxy."""

import errno
import socket
from datetime import datetime
from threading import Event, Thread

import requests
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.events import Resize
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, ContentSwitcher, DataTable, Footer, Input, Label, ProgressBar, Static
from textual.widgets.data_table import RowDoesNotExist
from werkzeug.serving import WSGIRequestHandler, make_server

import proxy
from tesla_config import add_key, config, key_entries
from tesla_scan import load_report, proxy_online, run_scan

MINT = "#80f7be"
MUTED = "#819b91"
AMBER = "#ffc27c"
ROSE = "#ff8c9a"
ONLINE = {"ONLINE", "LEGACY OK"}
STATUS_STYLES = {
    **dict.fromkeys(ONLINE, ("●", MINT)),
    **dict.fromkeys({"PENDING", "DEGRADED", "RATE LIMITED", "TIMEOUT"}, ("◐", AMBER)),
    **dict.fromkeys({"UNSUPPORTED", "NOT TESTED"}, ("·", MUTED)),
}


class ScanUpdate(Message):
    def __init__(self, kind, *data):
        self.kind = kind
        self.data = data
        super().__init__()


class QuietHTTP(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class AddKeyScreen(ModalScreen[str]):
    BINDINGS = [("escape", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        with Vertical(id="key-dialog"):
            yield Label("Add NVIDIA API key", classes="view-title")
            yield Label("Save to your local .env", classes="secondary")
            yield Input(placeholder="Paste your API key", password=True, id="secret")
            yield Static("", id="key-error", markup=False)
            with Horizontal(classes="actions"):
                yield Button("Save key", id="save-secret", classes="primary")
                yield Button("Cancel", id="close-secret")

    def on_mount(self):
        self.query_one("#secret", Input).focus()

    @on(Input.Submitted, "#secret")
    @on(Button.Pressed, "#save-secret")
    def save_secret(self):
        field = self.query_one("#secret", Input)
        try:
            name = add_key(field.value)
        except ValueError as exc:
            self.query_one("#key-error", Static).update(str(exc))
        except OSError:
            self.query_one("#key-error", Static).update("Could not write the local .env file.")
        else:
            field.value = ""
            self.dismiss(name)

    @on(Button.Pressed, "#close-secret")
    def close_secret(self):
        self.query_one("#secret", Input).value = ""
        self.dismiss(None)


class TeslaApp(App):
    TITLE = "Tesla · NVIDIA NIM"
    CSS_PATH = "tesla.tcss"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("f2", "open_view('models')", "Models"),
        Binding("f3", "open_view('keys')", "Keys"),
        Binding("f4", "open_view('proxy')", "Proxy"),
        Binding("f5", "start_scan", "Scan"),
        Binding("f6", "latest", "Last scan"),
        Binding("f10", "request_quit", "Quit"),
    ]

    def __init__(self):
        super().__init__()
        self.dashboard = None
        self.rows = []
        self.scanning = False
        self.cancel_scan = Event()
        self.quit_after_scan = False
        self.catalog_total = 0
        self.server = None
        self.server_port = None
        self.external_port = None
        self.results_filter = ""

    def compose(self) -> ComposeResult:
        with Horizontal(id="masthead"):
            yield Label("◆ TESLA", id="brand")
            yield Label("NVIDIA NIM", id="scope")
            yield Static("", id="uplink", markup=False)
        with Horizontal(id="body"):
            with Vertical(id="navigation"):
                yield Button("Models", id="nav-models", classes="nav current")
                yield Button("Keys", id="nav-keys", classes="nav")
                yield Button("Proxy", id="nav-proxy", classes="nav")
                yield Static("", id="slot-count", markup=False)
            with ContentSwitcher(initial="models", id="views"):
                with Vertical(id="models", classes="view"):
                    yield Label("Model scanner", classes="view-title")
                    with Horizontal(id="metrics"):
                        for label, slug in (("CATALOG", "total"), ("ONLINE", "online"), ("ATTENTION", "attention")):
                            with Horizontal(classes=f"metric metric-{slug}"):
                                yield Label("0", id=f"value-{slug}", classes="metric-value")
                                yield Label(label, classes="metric-name")
                    with Horizontal(classes="actions", id="scan-controls"):
                        yield Button("Scan", id="scan", classes="primary")
                        yield Button("Last scan", id="latest")
                        yield Button("Cancel", id="cancel", disabled=True)
                        yield Input(placeholder="Filter results", id="result-search")
                    yield Static("", id="scan-status", markup=False)
                    yield ProgressBar(total=0, show_eta=False, show_percentage=False, id="scan-progress")
                    yield DataTable(id="results", cursor_type="row", zebra_stripes=True)
                    yield Static("", id="model-detail", markup=False)
                with Vertical(id="keys", classes="view"):
                    yield Label("NVIDIA keys", classes="view-title")
                    with Horizontal(classes="actions"):
                        yield Button("Add key", id="add-key", classes="primary")
                        yield Static("", id="key-summary", markup=False)
                    yield DataTable(id="key-table", cursor_type="row", zebra_stripes=True)
                with Vertical(id="proxy", classes="view"):
                    yield Label("Local proxy", classes="view-title")
                    with Container(id="connection"):
                        yield Static("", id="connection-title", markup=False)
                        yield Static("", id="connection-url", markup=False)
                        yield Static("", id="connection-note", markup=False)
                    with Horizontal(classes="actions"):
                        yield Button("Start proxy", id="start-proxy", classes="primary")
                        yield Button("Stop proxy", id="stop-proxy", disabled=True)
        yield Footer()

    def on_mount(self):
        self.dashboard = self.screen
        self.dashboard.set_class(self.size.width < 90, "compact")
        results = self.dashboard.query_one("#results", DataTable)
        results.add_columns("STATUS", "MODEL", "HTTP", "LATENCY")
        self.dashboard.query_one("#key-table", DataTable).add_columns("VARIABLE", "CONFIGURATION")
        self.dashboard.query_one("#scan-progress", ProgressBar).display = False
        self.dashboard.query_one("#cancel", Button).display = False
        self.refresh_keys()
        self.refresh_proxy()
        self.action_latest()
        self.set_interval(3, self.refresh_proxy)
        self.dashboard.query_one("#scan", Button).focus()

    def on_resize(self, event: Resize):
        if self.dashboard is not None:
            self.dashboard.set_class(event.size.width < 90, "compact")

    def on_unmount(self):
        self.cancel_scan.set()
        self.stop_managed_proxy()

    @on(Button.Pressed, ".nav")
    def select_view(self, event: Button.Pressed):
        self.action_open_view(event.button.id.removeprefix("nav-"))

    def action_open_view(self, view):
        self.dashboard.query_one(ContentSwitcher).current = view
        for button in self.dashboard.query(".nav").results(Button):
            button.set_class(button.id == f"nav-{view}", "current")
        if view == "keys":
            self.refresh_keys()
            self.dashboard.query_one("#add-key", Button).focus()
        elif view == "proxy":
            self.refresh_proxy()
            target = "#stop-proxy" if self.server else "#start-proxy"
            self.dashboard.query_one(target, Button).focus()
        else:
            self.dashboard.query_one("#results", DataTable).focus()

    def update_metrics(self):
        online = sum(row["status"] in ONLINE for row in self.rows)
        for slug, value in (("total", self.catalog_total), ("online", online), ("attention", len(self.rows) - online)):
            self.dashboard.query_one(f"#value-{slug}", Label).update(str(value))

    def matches_filter(self, row):
        return self.results_filter in row["id"].casefold()

    @staticmethod
    def add_result(table, row):
        mark, color = STATUS_STYLES.get(row["status"], ("×", ROSE))
        status = Text(f"{mark} {row['status']}", style=color)
        latency = "—" if row["latency_ms"] is None else f"{row['latency_ms']:,} ms"
        table.add_row(status, Text(row["id"]), str(row["http"] or "—"), latency)

    def render_rows(self):
        table = self.dashboard.query_one("#results", DataTable)
        table.clear()
        for row in self.rows:
            if self.matches_filter(row):
                self.add_result(table, row)
        if not table.row_count:
            label = "No models match this filter." if self.rows else ""
            self.dashboard.query_one("#model-detail", Static).update(label)
        self.update_metrics()

    @on(Input.Changed, "#result-search")
    def filter_results(self, event: Input.Changed):
        self.results_filter = event.value.strip().casefold()
        self.render_rows()

    @on(DataTable.RowHighlighted, "#results")
    def show_row(self, event: DataTable.RowHighlighted):
        table = event.data_table
        try:
            _, model, http, latency = table.get_row(event.row_key)
        except RowDoesNotExist:
            return
        detail = model.copy()
        if http != "—":
            detail.append(f"  ·  HTTP {http}")
        if latency != "—":
            detail.append(f"  ·  {latency}")
        self.dashboard.query_one("#model-detail", Static).update(detail)

    def show_report(self, report):
        self.rows = report["models"] if report else []
        self.catalog_total = len(self.rows)
        if report:
            try:
                saved = datetime.fromisoformat(report["finished_at"]).astimezone().strftime("%d %b %Y · %H:%M")
            except ValueError:
                saved = report["finished_at"]
            status = f"Saved {saved}"
            if report.get("filter"):
                status += f"  ·  {report['filter']}"
            if report.get("note"):
                status += f"  ·  {report['note']}"
        else:
            status = "No saved scan. Select Scan to check the NVIDIA catalog."
        self.dashboard.query_one("#scan-status", Static).update(status)
        self.render_rows()

    @on(Button.Pressed, "#latest")
    def reload_latest(self):
        self.action_latest()

    def action_latest(self):
        if self.scanning:
            self.notify("The current scan is still running.", severity="warning")
            return
        if self.dashboard.query_one(ContentSwitcher).current != "models":
            self.action_open_view("models")
        try:
            self.show_report(load_report())
        except (ValueError, OSError) as exc:
            self.dashboard.query_one("#scan-status", Static).update(str(exc))

    @on(Button.Pressed, "#scan")
    def scan_clicked(self):
        self.action_start_scan()

    def action_start_scan(self):
        if self.scanning:
            return
        self.action_open_view("models")
        self.scanning = True
        self.cancel_scan.clear()
        self.dashboard.query_one("#scan", Button).disabled = True
        self.dashboard.query_one("#latest", Button).disabled = True
        cancel = self.dashboard.query_one("#cancel", Button)
        cancel.disabled = False
        cancel.display = True
        self.dashboard.query_one("#scan-status", Static).update("Fetching the NVIDIA catalog…")
        progress = self.dashboard.query_one("#scan-progress", ProgressBar)
        progress.update(total=None, progress=0)
        progress.display = True
        self.refresh_proxy()
        self.perform_scan(self.server_port or self.external_port)

    @work(thread=True, exit_on_error=False)
    def perform_scan(self, port):
        try:
            report = run_scan(port=port, notify=self.post_scan_update, cancel=self.cancel_scan)
        except (ValueError, OSError) as exc:
            self.post_scan_update("error", str(exc))
        except Exception:
            self.post_scan_update("error", "The scan could not finish. Try running `tesla scan` for diagnostics.")
        else:
            self.post_scan_update("finished", report)

    def post_scan_update(self, kind, *data):
        self.post_message(ScanUpdate(kind, *data))

    def on_scan_update(self, event: ScanUpdate):
        status = self.dashboard.query_one("#scan-status", Static)
        progress = self.dashboard.query_one("#scan-progress", ProgressBar)
        if event.kind == "catalog":
            base, self.catalog_total = event.data
            self.rows = []
            self.render_rows()
            progress.update(total=self.catalog_total, progress=0)
            status.update(f"Scanning via {base}")
        elif event.kind == "probe" and not self.cancel_scan.is_set():
            index, total, model = event.data
            status.update(f"{index}/{total}  ·  {model}")
        elif event.kind == "result":
            index, _, row = event.data
            self.rows.append(row)
            if self.matches_filter(row):
                self.add_result(self.dashboard.query_one("#results", DataTable), row)
            progress.update(progress=index)
            self.update_metrics()
        elif event.kind == "wait" and not self.cancel_scan.is_set():
            status.update(f"NVIDIA rate limit · waiting {event.data[0]:.0f} seconds")
        elif event.kind in {"finished", "error"}:
            self.scanning = False
            self.dashboard.query_one("#scan", Button).disabled = False
            self.dashboard.query_one("#latest", Button).disabled = False
            self.dashboard.query_one("#cancel", Button).display = False
            progress.display = False
            self.refresh_proxy()
            if event.kind == "finished":
                self.show_report(event.data[0])
            else:
                status.update(event.data[0])
                self.notify("Scan could not finish.", severity="error")
            if self.quit_after_scan:
                self.exit()

    @on(Button.Pressed, "#cancel")
    def cancel_clicked(self):
        self.cancel_scan.set()
        self.dashboard.query_one("#cancel", Button).disabled = True
        self.dashboard.query_one("#scan-status", Static).update("Finishing the current request before saving…")

    def refresh_keys(self):
        entries = key_entries(config())
        table = self.dashboard.query_one("#key-table", DataTable)
        table.clear()
        enabled = 0
        for _, name, _, disabled in entries:
            enabled += not disabled
            table.add_row(name, Text("DISABLED" if disabled else "ENABLED", style=AMBER if disabled else MINT))
        self.dashboard.query_one("#slot-count", Static).update(f"{enabled} enabled")
        self.dashboard.query_one("#key-summary", Static).update(f"{enabled} enabled  ·  {len(entries) - enabled} disabled")

    @on(Button.Pressed, "#add-key")
    def open_add_key(self):
        self.push_screen(AddKeyScreen(), self.key_saved)

    def key_saved(self, name):
        if name:
            self.refresh_keys()
            self.notify(f"{name} saved to .env.")

    def refresh_proxy(self):
        if not self.dashboard.query("#uplink"):
            return
        if self.server is None:
            with requests.Session() as session:
                session.trust_env = False
                self.external_port = next((port for port in (8080, 8081) if proxy_online(session, port)), None)
        text = self.dashboard.query_one("#uplink", Static)
        port = self.server_port or self.external_port
        if port:
            text.update(Text(f"● PROXY :{port}", style=MINT))
            self.dashboard.query_one("#connection-title", Static).update("Managed by this session" if self.server else "Proxy already running")
            self.dashboard.query_one("#connection-url", Static).update(f"http://127.0.0.1:{port}/v1")
            note = "The proxy stops when this dashboard exits." if self.server else "Started outside this dashboard."
        else:
            text.update(Text("○ PROXY OFFLINE", style=MUTED))
            self.dashboard.query_one("#connection-title", Static).update("Proxy stopped")
            self.dashboard.query_one("#connection-url", Static).update("")
            note = "Scans can start their own temporary proxy."
        self.dashboard.query_one("#connection-note", Static).update(note)
        self.dashboard.query_one("#start-proxy", Button).disabled = port is not None
        self.dashboard.query_one("#stop-proxy", Button).disabled = not self.server or self.scanning

    @on(Button.Pressed, "#start-proxy")
    def start_proxy(self):
        self.refresh_proxy()
        if self.server or self.external_port:
            return
        try:
            for port in (8080, 8081, 0):
                with socket.socket() as listener:
                    try:
                        listener.bind(("127.0.0.1", port))
                    except OSError as exc:
                        if exc.errno == errno.EADDRINUSE:
                            continue
                        raise
                    listener.listen()
                    self.server_port = listener.getsockname()[1]
                    self.server = make_server("127.0.0.1", self.server_port, proxy.app, threaded=True,
                                              request_handler=QuietHTTP, fd=listener.fileno())
                    break
        except (OSError, SystemExit):
            self.server_port = None
            self.notify("Could not start the local proxy.", severity="error")
            return
        if self.server:
            Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        self.refresh_proxy()

    @on(Button.Pressed, "#stop-proxy")
    def stop_proxy_clicked(self):
        self.stop_managed_proxy()
        self.refresh_proxy()

    def stop_managed_proxy(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.server_port = None

    def action_request_quit(self):
        if self.scanning:
            self.quit_after_scan = True
            self.cancel_clicked()
            self.notify("Stopping the scan before quitting.", severity="warning")
            return
        self.exit()
