"""Modern visual demo for the Mini Internet project.

The GUI uses the same Host, Router, LinkSender, routing, packet validation,
loss, and delay code as the command-line application.  Changes made in the
Routes and Link Conditions tabs are kept in memory and applied by restarting
the demo network; the JSON files are never modified.

Run from the repository root with:

    python gui_light.py
"""

import copy
import logging
import math
import queue
import threading
import time
from collections import deque
import tkinter as tk
from tkinter import messagebox, ttk

from config import Config
from host import Host
from packet import Packet, PacketError
from router import Router


BG = "#f3f6fa"
PANEL = "#ffffff"
PANEL_2 = "#e3ebf6"
CANVAS = "#ffffff"
TEXT = "#0b1527"
MUTED = "#35465d"
ACCENT = "#075d9e"
ACCENT_2 = "#5937a3"
GOOD = "#006644"
WARN = "#824500"
BAD = "#a91635"
GRID = "#788ba3"
ACK = "#9b2866"          # acknowledgments
RETRANSMIT = "#ad4900"  # retransmitted packets


class QueueLogHandler(logging.Handler):
    """Forward application log records to the Tk event loop."""

    def __init__(self, records):
        super().__init__()
        self.records = records

    def emit(self, record):
        try:
            self.records.put_nowait(record)
        except queue.Full:
            pass


def parse_event(message):
    """Parse the key=value event format emitted by link.event()."""
    fields = {}
    for token in message.split():
        if "=" in token:
            key, value = token.split("=", 1)
            fields[key] = value
    return fields


MAX_TRANSFER_MESSAGES = 100


def parse_transfer_settings(source, destination, message, count_text,
                            timeout_text, retries_text):
    """Validate the reliable-transfer inputs; raise ValueError with a GUI-ready message."""
    if source == destination:
        raise ValueError("Source and destination must be different hosts.")
    if not message:
        raise ValueError("Enter a message to send.")
    try:
        count = int(str(count_text).strip())
    except ValueError:
        raise ValueError("Message count must be a whole number.") from None
    if not 1 <= count <= MAX_TRANSFER_MESSAGES:
        raise ValueError(
            f"Message count must be between 1 and {MAX_TRANSFER_MESSAGES}."
        )
    try:
        timeout = float(str(timeout_text).strip())
    except ValueError:
        raise ValueError("Timeout must be a positive number.") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be a positive number.")
    try:
        max_retries = int(str(retries_text).strip())
    except ValueError:
        raise ValueError("Max retries must be a whole number.") from None
    if max_retries < 0:
        raise ValueError("Max retries must be zero or more.")
    try:
        Packet(source, destination, 8, "DATA", 0, 0, message).to_bytes()
    except PacketError as exc:
        raise ValueError(f"Message cannot be sent: {exc}") from None
    return {"messages": [message] * count, "timeout": timeout,
            "max_retries": max_retries}


class TransferMetrics:
    """Counters for the current reliable transfer, fed by parsed log events.

    Pure logic (no Tk): only events whose ``run_id`` matches the current run
    count, so late records from earlier GUI runs are ignored.
    """

    def __init__(self):
        self.reset()

    def reset(self, run_id=None, total=0):
        self.run_id, self.total = run_id, total
        self.delivered_keys = set()  # (src, msg_id, seq): a message counts once
        self.retries = self.duplicates = self.failures = 0

    @property
    def delivered(self):
        return len(self.delivered_keys)

    def apply(self, fields):
        """Update from one event; True if any counter changed."""
        if self.run_id is None or fields.get("run_id") != self.run_id:
            return False
        name = fields.get("event")
        if name == "transfer_start":
            count = fields.get("count", "")
            if not count.isdigit():
                return False
            self.total = int(count)
        elif name == "deliver" and fields.get("type") == "DATA":
            key = (fields.get("src"), fields.get("msg_id"), fields.get("seq"))
            if key in self.delivered_keys:
                return False
            self.delivered_keys.add(key)
        elif name == "retransmit":
            self.retries += 1
        elif name == "duplicate":
            self.duplicates += 1
        elif name == "failure":
            self.failures += 1
        else:
            return False
        return True

    def summary(self):
        return (f"Delivered: {self.delivered}/{self.total}   ·   Retries: {self.retries}"
                f"   ·   Duplicates: {self.duplicates}   ·   Failures: {self.failures}")


SCENARIOS = {
    "normal": {"label": "Normal delivery", "count": 4, "timeout": 0.3, "max_retries": 5},
    "dropped_data": {"label": "Dropped DATA", "count": 4, "timeout": 0.3, "max_retries": 5},
    "dropped_ack": {"label": "Dropped final DATA ACK", "count": 4, "timeout": 0.3, "max_retries": 5},
    "unreachable": {"label": "Unreachable destination (expected FAILED)", "count": 3,
                    "timeout": 0.3, "max_retries": 2},
}

FULL_LOG = "Full log"
PROBE_STEPS = ("1. Lower-path probe", "2. Upper-path probe",
               "3. Reverse-direction probe", "4. Best-effort drop")
TRANSFER_STEPS = dict(zip(SCENARIOS, ("5. Normal reliable transfer", "6. Dropped DATA",
                                     "7. Dropped final DATA ACK", "8. Unreachable destination")))
DEMO_STEPS = (*PROBE_STEPS, *TRANSFER_STEPS.values())


def demo_event_tag(step, fields):
    event_name = fields.get("event")
    if event_name in ("drop", "timeout", "failure"):
        return "warning"
    if step in PROBE_STEPS:
        if event_name == "forward" or (event_name == "send"
                                       and fields.get("device") == fields.get("src")):
            return "detail"
        if event_name == "probe_success":
            return "success"
    elif event_name in ("deliver", "transfer_complete"):
        return "success"
    elif event_name in ("retransmit", "duplicate"):
        return "warning"
    elif event_name == "send" and fields.get("duplicate") == "true":
        return "detail"
    return None


def build_scenario(name, base_network, base_routes, source, destination):
    """In-memory configuration for a reliable demo scenario.

    Always starts from deep copies of the given pristine data, so the inputs
    (and the JSON files they came from) are never modified and "normal"
    restores ordinary conditions and routes.
    """
    if name not in SCENARIOS:
        raise ValueError(f"Unknown scenario {name!r}")
    if source == destination:
        raise ValueError("Source and destination must be different hosts.")
    plan = dict(SCENARIOS[name])
    network = copy.deepcopy(base_network)
    routes = copy.deepcopy(base_routes)
    network["conditions"] = []

    def first_hop(host):
        hops = Config(network_data=network, route_data=routes).get_neighbors(host)
        if not hops:
            raise ValueError(f"{host} has no neighbor")
        return hops[0]

    if name in ("dropped_data", "dropped_ack"):
        data_drop = name == "dropped_data"
        sender = source if data_drop else destination
        target = ("DATA", 0) if data_drop else ("ACK", plan["count"] - 1)
        network["conditions"] = [{"from": sender, "to": first_hop(sender),
                                  "loss": 0, "delay_ms": 0, "seed": 0,
                                  "drop_once": target}]
    elif name == "unreachable":  # the source's first router forgets the destination
        routes[first_hop(source)].pop(destination, None)
    plan["network_data"], plan["route_data"] = network, routes
    return plan


class NetworkController:
    """Run the real network devices in background threads for the GUI."""

    def __init__(self):
        self.devices = {}
        self.threads = []
        self.config = None
        self.source = None
        self.destination = None
        self.run_id = None
        self.running = False
        self.mode = "best_effort"
        self.network_data = None
        self.route_data = None
        self.transfer_thread = None
        self._transfer_token = 0
        self._transfer_events = queue.Queue()

    @staticmethod
    def _run_device(device):
        try:
            device.run()
        except (OSError, ConnectionError):
            # Normal when the controller closes a socket during restart.
            pass
        except Exception:
            logging.getLogger(__name__).exception(
                "GUI device thread failed for %s", device.id
            )

    def start(self, network_data, route_data, source, destination,
              mode="best_effort", timeout=None, max_retries=None):
        if source == destination:
            raise ValueError("Source and destination hosts must be different")
        if mode not in ("best_effort", "reliable"):
            raise ValueError(f"Unknown mode {mode!r}")

        # Only pass what was asked for so best-effort Hosts keep their defaults.
        host_options = {}
        if mode != "best_effort":
            host_options["mode"] = mode
        if timeout is not None:
            host_options["timeout"] = timeout
        if max_retries is not None:
            host_options["max_retries"] = max_retries

        self.stop()
        self.mode = mode
        self.network_data = network_data
        self.route_data = route_data
        self.config = Config(network_data=network_data, route_data=route_data)
        self.source = source
        self.destination = destination
        self.run_id = f"gui-{int(time.time() * 1000)}"
        self.devices = {}
        self.threads = []

        # Routers always run.  Only the destination host runs its echo loop;
        # the source host is reserved for the probe started by the GUI.
        for device_id, entry in self.config.data["devices"].items():
            if entry["type"] == "router":
                self.devices[device_id] = Router(
                    device_id, self.config, run_id=self.run_id
                )

        for device_id, entry in self.config.data["devices"].items():
            if entry["type"] == "host":
                self.devices[device_id] = Host(
                    device_id, self.config, run_id=self.run_id, **host_options
                )

        for device_id, device in self.devices.items():
            if self.config.get_device(device_id)["type"] == "router":
                thread = threading.Thread(
                    target=self._run_device,
                    args=(device,),
                    name=f"router-{device_id}",
                    daemon=True,
                )
                self.threads.append(thread)
                thread.start()

        destination_thread = threading.Thread(
            target=self._run_device,
            args=(self.devices[destination],),
            name=f"host-{destination}",
            daemon=True,
        )
        self.threads.append(destination_thread)
        destination_thread.start()
        self.running = True

    def begin_transfer(self, messages):
        """Start a reliable transfer from the source in a background worker."""
        if not self.running or self.mode != "reliable":
            raise RuntimeError("The network is not running in reliable mode")
        if self.transfer_thread is not None and self.transfer_thread.is_alive():
            raise RuntimeError("A transfer is already running")
        token = self._transfer_token
        self.transfer_thread = threading.Thread(
            target=self._transfer_worker,
            args=(token, self.devices[self.source], list(messages), self.destination),
            name=f"transfer-{self.source}",
            daemon=True,
        )
        self.threads.append(self.transfer_thread)
        self.transfer_thread.start()

    def _transfer_worker(self, token, host, messages, destination):
        try:
            outcome = host.start_transfer(messages, destination)
        except Exception as exc:
            if token != self._transfer_token:
                return  # sockets were closed by stop(); expected, not an error
            outcome = {"status": "ERROR", "error": exc}
        if token == self._transfer_token:
            self._transfer_events.put((token, outcome))

    def poll_transfer(self):
        """Return the finished transfer's result dict, or None. Main-thread safe."""
        while True:
            try:
                token, outcome = self._transfer_events.get_nowait()
            except queue.Empty:
                return None
            if token == self._transfer_token:
                return outcome

    def probe(self, payload, timeout):
        if self.running and self.mode != "best_effort":
            # Restore an ordinary best-effort network before using Host.probe.
            self.start(self.network_data, self.route_data,
                       self.source, self.destination)
        if not self.running:
            raise RuntimeError("The network is not running")
        source_host = self.devices[self.source]
        if getattr(self, "observe_late", False):
            return source_host.probe_with_late(
                self.destination, payload, timeout=timeout, late_window=3.0
            )
        response = source_host.probe(self.destination, payload, timeout=timeout)
        return ("MATCHED", response) if response is not None else ("TIMEOUT", None)

    def stop(self):
        self.running = False
        self._transfer_token += 1  # any in-flight transfer is now stale
        devices = list(self.devices.values())
        self.devices = {}
        for device in devices:
            try:
                device.close()
            except OSError:
                pass
        for thread in self.threads:
            thread.join(timeout=1.0)
        self.threads = []
        self.transfer_thread = None
        while True:  # discard anything a stopped transfer left behind
            try:
                self._transfer_events.get_nowait()
            except queue.Empty:
                break


class _Job:
    """One visual-only animation on a directed link."""

    __slots__ = ("kind", "packet_type", "delay_ms", "seq", "retransmit",
                 "duplicate", "parts", "steps", "start", "end")

    def __init__(self, kind, packet_type=None, delay_ms=0.0, seq=None,
                 retransmit=False, duplicate=False):
        self.kind, self.packet_type, self.delay_ms = kind, packet_type, delay_ms
        self.seq, self.retransmit, self.duplicate = seq, retransmit, duplicate
        self.parts = []  # (canvas item, radius or None for text/line, y offset)
        self.start = self.end = None
        self.steps = 0


class PacketAnimator:
    """Bounded FIFO packet animations, one queue per directed link.

    Visual only: it reads already-parsed log events and never touches the
    network.  Packets on one link animate strictly one after another, links
    animate independently, and everything is driven by ``after`` callbacks.

    Styling: DATA, ACK and other packets have their own colors; a ``send``
    event flagged ``retransmit=true`` is drawn as a retransmission and one
    flagged ``duplicate=true`` (a re-ACK of duplicate DATA/FIN) gets a double
    ring; every packet carries its seq label.  The flags come from the send
    event itself, so link delays cannot attach them to the wrong packet.
    """

    STEP_MS = 30
    MOVE_STEPS = 20
    DELAY_MIN_STEPS, DELAY_MAX_STEPS = 5, 20   # 150-600 ms, whatever delay_ms is
    DROP_STEPS = 10
    MAX_PER_LINK = 40
    MAX_TOTAL = 200

    def __init__(self, canvas, after, positions):
        self.canvas, self.after, self.positions = canvas, after, positions
        self.queues = {}      # (source, next_hop) -> deque of waiting _Job
        self.active = set()   # links with a job currently on screen
        self.total = 0        # jobs waiting across all queues
        self.discarded = 0    # old visual entries dropped by the bounds
        self.closed = False

    def handle(self, event_fields):
        """Queue the visual for a send/delay/drop event.

        Returns True when the event was drawn on a link, False otherwise (the
        caller may then fall back to flashing the device).
        """
        name = event_fields.get("event")
        if self.closed or name not in ("send", "delay", "drop"):
            return False
        link = (event_fields.get("device"), event_fields.get("next_hop"))
        known = self.positions()
        if link[0] not in known or link[1] not in known:
            return False
        if name == "send":
            seq = event_fields.get("seq")
            job = _Job("send", event_fields.get("type"),
                       seq=seq if seq and seq.isdigit() else None,
                       retransmit=event_fields.get("retransmit") == "true",
                       duplicate=event_fields.get("duplicate") == "true")
        elif name == "delay":
            try:
                delay_ms = float(event_fields.get("delay_ms", 0))
            except ValueError:
                delay_ms = 0.0
            job = _Job("delay", delay_ms=delay_ms)
        else:
            job = _Job("drop")
        self._enqueue(link, job)
        return True

    def close(self):
        """Stop scheduling; pending callbacks become no-ops."""
        self.closed = True
        self.queues.clear()
        self.active.clear()
        self.total = 0

    def _enqueue(self, link, job):
        queue_ = self.queues.setdefault(link, deque())
        if len(queue_) >= self.MAX_PER_LINK:
            queue_.popleft()
            self.total -= 1
            self.discarded += 1
        queue_.append(job)
        self.total += 1
        if self.total > self.MAX_TOTAL:
            longest = max(self.queues, key=lambda key: len(self.queues[key]))
            self.queues[longest].popleft()
            self.total -= 1
            self.discarded += 1
        if link not in self.active:
            self._start_next(link)

    def _start_next(self, link):
        queue_ = self.queues.get(link)
        while queue_:
            job = queue_.popleft()
            self.total -= 1
            try:
                begun = self._begin(job, link)
            except tk.TclError:
                self.close()
                return
            if begun:
                self.active.add(link)
                self.after(self.STEP_MS, self._step, link, job, 1)
                return
        self.queues.pop(link, None)
        self.active.discard(link)

    @staticmethod
    def _packet_colors(job):
        if job.retransmit:
            return RETRANSMIT, BAD, 3
        if job.packet_type == "DATA":
            return ACCENT, "#ffffff", 1
        if job.packet_type == "ACK":
            return ACK, "#ffffff", 1
        return GOOD, "#ffffff", 1  # FIN and anything else

    def _begin(self, job, link):
        positions = self.positions()
        if link[0] not in positions or link[1] not in positions:
            return False  # layout changed since it was queued; skip it
        (x1, y1), (x2, y2) = positions[link[0]], positions[link[1]]
        job.start, job.end = (x1, y1), (x2, y2)
        canvas = self.canvas
        if job.kind == "send":
            job.steps = self.MOVE_STEPS
            fill, outline, width = self._packet_colors(job)
            job.parts.append((canvas.create_oval(
                x1 - 8, y1 - 8, x1 + 8, y1 + 8, fill=fill, outline=outline, width=width
            ), 8, 0))
            if job.duplicate:  # double ring around a duplicate acknowledgment
                for radius in (13, 18):
                    job.parts.append((canvas.create_oval(
                        x1 - radius, y1 - radius, x1 + radius, y1 + radius,
                        outline=ACK, width=2
                    ), radius, 0))
            if job.seq is not None:
                job.parts.append((canvas.create_text(
                    x1, y1 - 16, text=job.seq, fill=TEXT, font=("Segoe UI", 8, "bold")
                ), None, -16))
        elif job.kind == "delay":
            job.steps = max(self.DELAY_MIN_STEPS, min(
                self.DELAY_MAX_STEPS, round(job.delay_ms / self.STEP_MS)))
            mx, my = (x1 + x2) / 2, (y1 + y2) / 2
            job.parts.append((canvas.create_oval(
                mx - 8, my - 8, mx + 8, my + 8, fill=WARN, outline="#ffffff", width=1
            ), 8, 0))
        else:
            job.steps = self.DROP_STEPS
            job.parts.append((canvas.create_line(x1, y1, x2, y2, fill=BAD, width=5), None, 0))
        return True

    def _step(self, link, job, step):
        if self.closed:
            return
        try:
            if step > job.steps:
                for item, _, _ in job.parts:
                    self.canvas.delete(item)
                self.active.discard(link)
                self._start_next(link)
                return
            if job.kind == "send":
                fraction = step / job.steps
                x = job.start[0] + (job.end[0] - job.start[0]) * fraction
                y = job.start[1] + (job.end[1] - job.start[1]) * fraction
                for item, radius, dy in job.parts:
                    if radius is None:
                        self.canvas.coords(item, x, y + dy)
                    else:
                        self.canvas.coords(item, x - radius, y - radius,
                                           x + radius, y + radius)
            elif job.kind == "delay":
                self.canvas.itemconfigure(job.parts[0][0], width=1 + 2 * (step % 2))
            self.after(self.STEP_MS, self._step, link, job, step + 1)
        except tk.TclError:
            self.close()  # window closed or canvas gone


class NetworkGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Mini Internet · Network Visualizer")
        self._configure_window_for_screen()
        self.configure(bg=BG)

        self.file_config = Config()
        self.base_network = copy.deepcopy(self.file_config.data)
        self.base_routes = copy.deepcopy(self.file_config.route_data)
        self.network_data = copy.deepcopy(self.base_network)
        self.route_data = copy.deepcopy(self.base_routes)

        self.controller = NetworkController()
        self.records = queue.Queue(maxsize=3000)
        self.log_handler = QueueLogHandler(self.records)
        self.log_handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"
        ))
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self.log_handler)

        terminal_handler = logging.StreamHandler()
        terminal_handler.setFormatter(self.log_handler.formatter)
        root_logger.addHandler(terminal_handler)


        self.source_var = tk.StringVar(value="H1")
        self.destination_var = tk.StringVar(value="H2")
        self.message_var = tk.StringVar(value="Hello from the GUI")
        self.timeout_var = tk.StringVar(value="3.0")
        self.count_var = tk.StringVar(value="3")
        self.retries_var = tk.StringVar(value="3")
        self.observe_late_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Starting network…")
        self.result_var = tk.StringVar(value="No probe sent yet")
        self.path_var = tk.StringVar(value="Path: -")
        self.run_var = tk.StringVar(value="Run: -")
        self.packet_count_var = tk.StringVar(value="0 sent")
        self.drop_count_var = tk.StringVar(value="0 dropped")
        self.metrics = TransferMetrics()
        self.transfer_var = tk.StringVar(value="No reliable transfer yet")
        self.active_scenario = None
        self.probe_in_flight = False
        self.transfer_in_flight = False
        self.observe_late = False
        self.active_source = None
        self.active_destination = None
        self.node_items = {}
        self.node_positions = {}
        self.link_items = []
        self.full_log = deque(maxlen=700)
        self.demo_logs = {}
        self.active_demo_step = None
        self.demo_run_id = None
        self.log_view = tk.StringVar(value=FULL_LOG)

        self._configure_styles()
        self._build_layout()
        self.animator = PacketAnimator(self.canvas, self.after, lambda: self.node_positions)
        self._refresh_route_controls()
        self._refresh_condition_controls()
        self._draw_topology()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(75, self._drain_records)
        self.after(100, self._start_initial_network)

    def _configure_window_for_screen(self):
        """Choose a usable initial size for laptops, TVs, and monitors."""
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()

        # Leave room for the taskbar, window borders, and display scaling.
        minimum_width = min(900, max(760, screen_width - 30))
        minimum_height = min(620, max(560, screen_height - 100))
        self.target_width = min(1380, max(minimum_width, screen_width - 40))
        self.target_height = min(860, max(minimum_height, screen_height - 80))
        self.sidebar_width = min(320, max(250, int(self.target_width * 0.23)))

        left = max(0, (screen_width - self.target_width) // 2)
        top = max(0, (screen_height - self.target_height) // 2)
        self.geometry(f"{self.target_width}x{self.target_height}+{left}+{top}")
        self.minsize(minimum_width, minimum_height)

    def _configure_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=PANEL)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Card.TFrame", background=PANEL_2)
        style.configure("TLabel", background=PANEL, foreground=TEXT)
        style.configure("Muted.TLabel", background=PANEL, foreground=MUTED)
        style.configure("Title.TLabel", background=BG, foreground=TEXT,
                        font=("Segoe UI", 22, "bold"))
        style.configure("Subtitle.TLabel", background=BG, foreground=MUTED,
                        font=("Segoe UI", 10))
        style.configure("Section.TLabel", background=PANEL, foreground=ACCENT,
                        font=("Segoe UI", 10, "bold"))
        style.configure("TButton", background=PANEL_2, foreground=TEXT,
                        borderwidth=0, padding=(10, 7), font=("Segoe UI", 9))
        style.map("TButton", background=[("active", "#c7d8ed")],
                  foreground=[("disabled", "#536079")])
        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                        padding=(12, 8), font=("Segoe UI", 9, "bold"))
        style.map("Accent.TButton", background=[("active", "#064976")])
        style.configure("Danger.TButton", background="#ffe4e8", foreground="#88142d",
                        padding=(10, 7))
        style.configure("TEntry", fieldbackground="#f5f8fc", foreground=TEXT,
                        insertcolor=TEXT, borderwidth=0, padding=6)
        style.configure("TCombobox", fieldbackground="#f5f8fc", foreground=TEXT,
                        background=PANEL_2, arrowcolor=TEXT, borderwidth=0, padding=5)
        style.map("TCombobox", fieldbackground=[("readonly", "#f5f8fc")],
                  foreground=[("readonly", TEXT)])
        style.configure("Treeview", background="#f5f8fc", fieldbackground="#f5f8fc",
                        foreground=TEXT, borderwidth=0, rowheight=25)
        style.configure("Treeview.Heading", background=PANEL_2, foreground=MUTED,
                        borderwidth=0, font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", "#184976")],
                  foreground=[("selected", "#ffffff")])
        style.configure("TNotebook", background=PANEL, borderwidth=0)
        style.configure("TNotebook.Tab", background=PANEL_2, foreground=MUTED,
                        padding=(10, 7))
        style.map("TNotebook.Tab", background=[("selected", "#bad0ec")],
                  foreground=[("selected", TEXT)])

    def _build_layout(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        header = tk.Frame(self, bg=BG, height=76)
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        header.grid_propagate(False)
        ttk.Label(header, text="Mini Internet", style="Title.TLabel").pack(
            side="left", padx=(28, 8), pady=(15, 0)
        )
        ttk.Label(header, text="Visual network simulator", style="Subtitle.TLabel").pack(
            side="left", pady=(20, 0)
        )
        self.status_badge = tk.Label(
            header, textvariable=self.status_var, bg="#d6f3e6", fg=GOOD,
            font=("Segoe UI", 9, "bold"), padx=12, pady=6
        )
        self.status_badge.pack(side="right", padx=28, pady=19)

        # The controls are taller than the default window, so the sidebar
        # scrolls instead of squeezing its lower buttons out of view.
        shell = ttk.Frame(self, style="Panel.TFrame")
        shell.grid(row=1, column=0, sticky="nsew")
        shell.configure(width=self.sidebar_width)
        shell.grid_propagate(False)
        shell.rowconfigure(0, weight=1)
        shell.columnconfigure(0, weight=1)
        side_canvas = tk.Canvas(shell, bg=PANEL, highlightthickness=0, bd=0)
        side_scroll = ttk.Scrollbar(shell, orient="vertical", command=side_canvas.yview)
        side_canvas.configure(yscrollcommand=side_scroll.set)
        side_canvas.grid(row=0, column=0, sticky="nsew")
        side_scroll.grid(row=0, column=1, sticky="ns")
        self.sidebar = ttk.Frame(side_canvas, style="Panel.TFrame", padding=(20, 16))
        sidebar_window = side_canvas.create_window((0, 0), window=self.sidebar, anchor="nw")
        self.sidebar.bind("<Configure>", lambda _event: side_canvas.configure(
            scrollregion=side_canvas.bbox("all")))
        side_canvas.bind("<Configure>", lambda event: side_canvas.itemconfigure(
            sidebar_window, width=event.width))

        def wheel(event):
            if side_canvas.yview() != (0.0, 1.0):
                side_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

        shell.bind("<Enter>", lambda _event: shell.bind_all("<MouseWheel>", wheel))
        shell.bind("<Leave>", lambda _event: shell.unbind_all("<MouseWheel>"))
        self._build_sidebar()

        self.content = ttk.Frame(self, style="Panel.TFrame", padding=(0, 0, 20, 20))
        self.content.grid(row=1, column=1, sticky="nsew")
        self.content.rowconfigure(0, weight=1)
        self.content.rowconfigure(1, weight=0)
        self.content.columnconfigure(0, weight=1)
        self._build_content()

    def _build_sidebar(self):
        ttk.Label(self.sidebar, text="DEMO CONTROLS", style="Section.TLabel").pack(
            anchor="w", pady=(0, 12)
        )

        self._field_label("Source host")
        self.source_box = ttk.Combobox(
            self.sidebar, textvariable=self.source_var, values=self._host_ids(),
            state="readonly", width=24
        )
        self.source_box.pack(fill="x", pady=(0, 9))
        self.source_box.bind("<<ComboboxSelected>>", lambda _event: self._endpoints_changed())

        self._field_label("Destination host")
        self.destination_box = ttk.Combobox(
            self.sidebar, textvariable=self.destination_var, values=self._host_ids(),
            state="readonly", width=24
        )
        self.destination_box.pack(fill="x", pady=(0, 9))
        self.destination_box.bind("<<ComboboxSelected>>", lambda _event: self._endpoints_changed())

        self._field_label("Message")
        ttk.Entry(self.sidebar, textvariable=self.message_var).pack(fill="x", pady=(0, 9))

        self._field_label("Timeout (seconds)")
        ttk.Entry(self.sidebar, textvariable=self.timeout_var).pack(fill="x", pady=(0, 12))
        ttk.Checkbutton(
            self.sidebar, text="Observe late responses", variable=self.observe_late_var,
            command=lambda: setattr(self, "observe_late", self.observe_late_var.get())
        ).pack(anchor="w", pady=(0, 10))

        self.send_button = ttk.Button(
            self.sidebar, text="Send packet", style="Accent.TButton",
            command=self._send_probe
        )
        self.send_button.pack(fill="x", pady=(0, 14))

        ttk.Label(self.sidebar, text="RELIABLE TRANSFER", style="Section.TLabel").pack(
            anchor="w", pady=(0, 8)
        )
        self._field_label("Message count")
        ttk.Entry(self.sidebar, textvariable=self.count_var).pack(fill="x", pady=(0, 9))
        self._field_label("Max retries")
        ttk.Entry(self.sidebar, textvariable=self.retries_var).pack(fill="x", pady=(0, 9))
        self.transfer_button = ttk.Button(
            self.sidebar, text="Start reliable transfer", style="Accent.TButton",
            command=self._start_transfer
        )
        self.transfer_button.pack(fill="x", pady=(0, 4))
        self.stop_button = ttk.Button(
            self.sidebar, text="Stop transfer", command=self._stop_transfer,
            state="disabled"
        )
        self.stop_button.pack(fill="x", pady=(0, 14))

        ttk.Label(self.sidebar, text="RELIABLE SCENARIOS", style="Section.TLabel").pack(
            anchor="w", pady=(0, 6)
        )
        scenario_grid = tk.Frame(self.sidebar, bg=PANEL)
        scenario_grid.pack(fill="x", pady=(0, 14))
        scenario_grid.columnconfigure((0, 1), weight=1, uniform="scenario")
        for index, (key, text) in enumerate((
                ("normal", "Normal"), ("dropped_data", "Dropped DATA"),
                ("dropped_ack", "Dropped ACK"), ("unreachable", "Unreachable"))):
            ttk.Button(
                scenario_grid, text=text, command=lambda key=key: self._run_scenario(key)
            ).grid(row=index // 2, column=index % 2, sticky="ew", padx=1, pady=1)

        result_card = tk.Frame(self.sidebar, bg=PANEL_2, padx=12, pady=10)
        result_card.pack(fill="x", pady=(0, 16))
        tk.Label(result_card, text="LAST RESULT", bg=PANEL_2, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        tk.Label(result_card, textvariable=self.result_var, bg=PANEL_2, fg=TEXT,
                 font=("Segoe UI", 10), wraplength=260, justify="left").pack(anchor="w", pady=(4, 0))

        ttk.Label(self.sidebar, text="QUICK SCENARIOS", style="Section.TLabel").pack(
            anchor="w", pady=(0, 8)
        )
        ttk.Button(self.sidebar, text="Normal delivery", command=self._normal_preset).pack(
            fill="x", pady=2
        )
        ttk.Button(self.sidebar, text="Force a route drop", command=self._drop_preset).pack(
            fill="x", pady=2
        )
        ttk.Button(self.sidebar, text="Show a late response", command=self._late_preset).pack(
            fill="x", pady=2
        )

        ttk.Separator(self.sidebar).pack(fill="x", pady=16)
        ttk.Button(self.sidebar, text="Restart network", command=self._restart_network).pack(
            fill="x", pady=2
        )
        ttk.Button(self.sidebar, text="Reset all settings", command=self._reset_all).pack(
            fill="x", pady=2
        )

        footer = tk.Frame(self.sidebar, bg=PANEL)
        footer.pack(side="bottom", fill="x", pady=(16, 0))
        ttk.Label(footer, textvariable=self.path_var, style="Muted.TLabel",
                  wraplength=270, justify="left").pack(anchor="w")
        ttk.Label(footer, textvariable=self.run_var, style="Muted.TLabel").pack(
            anchor="w", pady=(7, 0)
        )

    def _build_content(self):
        visual = ttk.Frame(self.content, style="Card.TFrame", padding=14)
        visual.grid(row=0, column=0, sticky="nsew")
        visual.rowconfigure(1, weight=1)
        visual.columnconfigure(0, weight=1)

        top_row = ttk.Frame(visual, style="Card.TFrame")
        top_row.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        top_row.columnconfigure(0, weight=1)
        ttk.Label(top_row, text="Live topology", style="Section.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(top_row, text="Packets are animated from real send events", style="Muted.TLabel").grid(
            row=0, column=1, sticky="e"
        )

        self.canvas = tk.Canvas(visual, bg=CANVAS, highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.canvas.bind("<Configure>", lambda _event: self._draw_topology())

        stats = ttk.Frame(visual, style="Card.TFrame")
        stats.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        stats.columnconfigure(0, weight=1)
        stats.columnconfigure(1, weight=1)
        stats.columnconfigure(2, weight=1)
        self._stat(stats, 0, "ROUTE", self.path_var)
        self._stat(stats, 1, "TRAFFIC", self.packet_count_var)
        self._stat(stats, 2, "DROPS", self.drop_count_var)
        card = tk.Frame(stats, bg=PANEL_2, padx=10, pady=7)
        card.grid(row=1, column=0, columnspan=3, sticky="ew", padx=3, pady=(6, 0))
        tk.Label(card, text="RELIABLE TRANSFER", bg=PANEL_2, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        tk.Label(card, textvariable=self.transfer_var, bg=PANEL_2, fg=TEXT,
                 font=("Segoe UI", 9)).pack(anchor="w", pady=(2, 0))

        lower = ttk.Frame(self.content, style="Panel.TFrame")
        lower.grid(row=1, column=0, sticky="ew", pady=(14, 0))
        lower.columnconfigure(0, weight=1)
        lower.rowconfigure(0, weight=1)
        notebook = ttk.Notebook(lower)
        self.notebook = notebook
        notebook.grid(row=0, column=0, sticky="ew")
        self._build_routes_tab(notebook)
        self._build_conditions_tab(notebook)
        self._build_logs_tab(notebook)

    def _build_routes_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=10)
        notebook.add(tab, text="Routes")
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=1)

        editor = ttk.Frame(tab)
        editor.grid(row=0, column=0, sticky="ew", padx=(0, 18))
        editor.columnconfigure(1, weight=1)
        ttk.Label(editor, text="Router").grid(row=0, column=0, sticky="w", pady=3)
        self.route_router_var = tk.StringVar(value="A")
        self.route_router_box = ttk.Combobox(
            editor, textvariable=self.route_router_var, values=self._router_ids(),
            state="readonly", width=16
        )
        self.route_router_box.grid(row=0, column=1, sticky="ew", pady=3)
        self.route_router_box.bind("<<ComboboxSelected>>", lambda _event: self._refresh_route_controls())
        ttk.Label(editor, text="Destination").grid(row=1, column=0, sticky="w", pady=3)
        self.route_destination_var = tk.StringVar()
        self.route_destination_box = ttk.Combobox(
            editor, textvariable=self.route_destination_var, state="readonly", width=16
        )
        self.route_destination_box.grid(row=1, column=1, sticky="ew", pady=3)
        self.route_destination_box.bind("<<ComboboxSelected>>", lambda _event: self._refresh_route_hops())
        ttk.Label(editor, text="Next hop").grid(row=2, column=0, sticky="w", pady=3)
        self.route_hop_var = tk.StringVar()
        self.route_hop_box = ttk.Combobox(
            editor, textvariable=self.route_hop_var, state="readonly", width=16
        )
        self.route_hop_box.grid(row=2, column=1, sticky="ew", pady=3)
        ttk.Button(editor, text="Apply route + restart", command=self._set_route).grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0)
        )

        table_frame = ttk.Frame(tab)
        table_frame.grid(row=0, column=1, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        columns = ("router", "destination", "next_hop")
        self.route_tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=4)
        for column, heading in zip(columns, ("Router", "Destination", "Next hop")):
            self.route_tree.heading(column, text=heading)
            self.route_tree.column(column, width=110, anchor="w")
        self.route_tree.grid(row=0, column=0, sticky="ew")
        self.route_tree.bind("<<TreeviewSelect>>", self._select_route_row)

    def _build_conditions_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=10)
        notebook.add(tab, text="Link conditions")
        tab.columnconfigure(1, weight=1)

        form = ttk.Frame(tab)
        form.grid(row=0, column=0, sticky="nw", padx=(0, 18))
        labels = ("From", "To", "Loss (0–1)", "Delay (ms)", "Seed")
        for row, label in enumerate(labels):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=3)

        self.condition_from_var = tk.StringVar()
        self.condition_to_var = tk.StringVar()
        self.condition_loss_var = tk.StringVar(value="0.0")
        self.condition_delay_var = tk.StringVar(value="0")
        self.condition_seed_var = tk.StringVar(value="42")
        self.condition_from_box = ttk.Combobox(
            form, textvariable=self.condition_from_var, state="readonly", width=13
        )
        self.condition_to_box = ttk.Combobox(
            form, textvariable=self.condition_to_var, state="readonly", width=13
        )
        self.condition_from_box.grid(row=0, column=1, pady=3)
        self.condition_to_box.grid(row=1, column=1, pady=3)
        self.condition_from_box.bind("<<ComboboxSelected>>", lambda _event: self._refresh_condition_to())
        ttk.Entry(form, textvariable=self.condition_loss_var, width=15).grid(row=2, column=1, pady=3)
        ttk.Entry(form, textvariable=self.condition_delay_var, width=15).grid(row=3, column=1, pady=3)
        ttk.Entry(form, textvariable=self.condition_seed_var, width=15).grid(row=4, column=1, pady=3)
        ttk.Button(form, text="Add / update", command=self._set_condition).grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=(8, 3)
        )
        ttk.Button(form, text="Remove selected", command=self._remove_condition).grid(
            row=6, column=0, columnspan=2, sticky="ew", pady=3
        )
        ttk.Button(form, text="Apply conditions + restart", command=self._restart_network).grid(
            row=7, column=0, columnspan=2, sticky="ew", pady=(8, 3)
        )

        table_frame = ttk.Frame(tab)
        table_frame.grid(row=0, column=1, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        columns = ("from", "to", "loss", "delay", "seed")
        self.condition_tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=4)
        for column, heading, width in zip(
            columns, ("From", "To", "Loss", "Delay", "Seed"), (70, 70, 70, 80, 70)
        ):
            self.condition_tree.heading(column, text=heading)
            self.condition_tree.column(column, width=width, anchor="w")
        self.condition_tree.grid(row=0, column=0, sticky="ew")
        self.condition_tree.bind("<<TreeviewSelect>>", self._select_condition_row)

    def _build_logs_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=8)
        notebook.add(tab, text="Event log")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        controls = ttk.Frame(tab)
        controls.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(controls, text="Demo steps").pack(side="left", padx=(0, 8))
        selector = ttk.Combobox(controls, textvariable=self.log_view,
                                values=(FULL_LOG, *DEMO_STEPS), state="readonly", width=30)
        selector.pack(side="left")
        selector.bind("<<ComboboxSelected>>", self._render_log)
        ttk.Button(controls, text="Full log", command=self._show_full_log).pack(side="left", padx=6)
        ttk.Button(controls, text="Clear log", command=self._clear_log).pack(side="right")
        self.log_text = tk.Text(
            tab, height=7, bg=CANVAS, fg="#182a40", relief="flat", borderwidth=0,
            font=("Cascadia Mono", 9), wrap="none", state="disabled"
        )
        self.log_text.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=self.log_text.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(tab, orient="horizontal", command=self.log_text.xview)
        horizontal.grid(row=2, column=0, sticky="ew")
        self.log_text.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        self.log_text.tag_configure("warning", foreground=WARN)
        self.log_text.tag_configure("success", foreground=GOOD)
        self.log_text.tag_configure("detail", foreground=ACCENT)

    def _field_label(self, text):
        ttk.Label(self.sidebar, text=text, style="Muted.TLabel").pack(anchor="w", pady=(0, 4))

    @staticmethod
    def _stat(parent, column, title, variable):
        card = tk.Frame(parent, bg=PANEL_2, padx=10, pady=7)
        card.grid(row=0, column=column, sticky="ew", padx=3)
        tk.Label(card, text=title, bg=PANEL_2, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        tk.Label(card, textvariable=variable, bg=PANEL_2, fg=TEXT,
                 font=("Segoe UI", 9)).pack(anchor="w", pady=(2, 0))

    def _host_ids(self):
        return [name for name, entry in self.network_data["devices"].items()
                if entry["type"] == "host"]

    def _router_ids(self):
        return [name for name, entry in self.network_data["devices"].items()
                if entry["type"] == "router"]

    def _directed_links(self):
        result = []
        for link in self.network_data["links"]:
            result.append((link["a"], link["b"]))
            result.append((link["b"], link["a"]))
        return result

    def _start_initial_network(self):
        self._restart_network(show_errors=False)

    def _endpoints_changed(self):
        self._draw_topology()
        self.status_var.set("Endpoint change ready - network restarts on send")

    def _restart_network(self, show_errors=True):
        if self.transfer_in_flight:
            if show_errors:
                messagebox.showinfo("Transfer in progress", "Stop the transfer first.")
            return False
        if self.probe_in_flight:
            if show_errors:
                messagebox.showinfo("Probe in progress", "Wait for the current probe to finish.")
            return False
        source = self.source_var.get()
        destination = self.destination_var.get()
        if source == destination:
            if show_errors:
                messagebox.showerror("Invalid endpoints", "Source and destination must differ.")
            return False
        try:
            self.status_var.set("Restarting network…")
            self.update_idletasks()
            self.controller.start(self.network_data, self.route_data, source, destination)
            self.active_source = source
            self.active_destination = destination
            self.status_var.set("Network running")
            self.status_badge.configure(bg="#d6f3e6", fg=GOOD)
            self.run_var.set(f"Run: {self.controller.run_id}")
            self._draw_topology()
            return True
        except Exception as exc:
            self.status_var.set("Network failed to start")
            self.status_badge.configure(bg="#ffe3e9", fg=BAD)
            logging.getLogger(__name__).error("GUI could not start network: %s", exc)
            if show_errors:
                messagebox.showerror("Could not start network", str(exc))
            return False

    def _run_scenario(self, name):
        if self.probe_in_flight or self.transfer_in_flight:
            return
        source, destination = self.source_var.get(), self.destination_var.get()
        try:
            plan = build_scenario(name, self.base_network, self.base_routes,
                                  source, destination)
        except ValueError as exc:
            messagebox.showerror("Scenario unavailable", str(exc))
            return
        # In-memory only: the Routes/Conditions tabs show the scenario's settings.
        self.network_data, self.route_data = plan["network_data"], plan["route_data"]
        self.observe_late = False
        self.observe_late_var.set(False)
        self.count_var.set(str(plan["count"]))
        self.timeout_var.set(str(plan["timeout"]))
        self.retries_var.set(str(plan["max_retries"]))
        self._refresh_route_controls()
        self._refresh_condition_controls()
        self._start_transfer(scenario=name)

    def _start_transfer(self, scenario=None):
        if self.probe_in_flight or self.transfer_in_flight:
            return
        source, destination = self.source_var.get(), self.destination_var.get()
        try:
            settings = parse_transfer_settings(
                source, destination, self.message_var.get(), self.count_var.get(),
                self.timeout_var.get(), self.retries_var.get(),
            )
        except ValueError as exc:
            messagebox.showerror("Invalid transfer settings", str(exc))
            return
        try:
            self.status_var.set("Starting reliable transfer…")
            self.update_idletasks()
            self.controller.start(
                self.network_data, self.route_data, source, destination,
                mode="reliable", timeout=settings["timeout"],
                max_retries=settings["max_retries"],
            )
            self.active_source, self.active_destination = source, destination
            self.run_var.set(f"Run: {self.controller.run_id}")
            self._draw_topology()
            # Reset before the worker starts so every event of this run is counted.
            self.metrics.reset(self.controller.run_id, len(settings["messages"]))
            self.transfer_var.set(self.metrics.summary())
            self.active_scenario = SCENARIOS[scenario]["label"] if scenario else None
            self._begin_demo_log(TRANSFER_STEPS.get(scenario))
            self.controller.begin_transfer(settings["messages"])
        except Exception as exc:
            self.controller.stop()
            self.active_source = self.active_destination = None
            self.status_var.set("Transfer failed to start")
            self.status_badge.configure(bg="#ffe3e9", fg=BAD)
            logging.getLogger(__name__).error("GUI could not start transfer: %s", exc)
            messagebox.showerror("Could not start transfer", str(exc))
            return
        self.transfer_in_flight = True
        self._set_transfer_controls(running=True)
        prefix = f"{self.active_scenario}: " if self.active_scenario else ""
        self.result_var.set(f"{prefix}transferring {len(settings['messages'])} message(s)…")
        self.status_var.set("Reliable transfer running")
        self.status_badge.configure(bg="#d6f3e6", fg=GOOD)

    def _stop_transfer(self):
        if not self.transfer_in_flight:
            return
        self.controller.stop()
        # Force the next probe/send to start a fresh best-effort network.
        self.active_source = self.active_destination = None
        self.transfer_in_flight = False
        self._set_transfer_controls(running=False)
        self.result_var.set("Transfer stopped")
        self.status_var.set("Transfer stopped - network restarts on send")
        self.status_badge.configure(bg="#ffedc9", fg=WARN)

    def _poll_transfer(self):
        """Runs on the Tk thread; the worker only posts to a queue."""
        if not self.transfer_in_flight:
            return
        outcome = self.controller.poll_transfer()
        if outcome is None:
            return
        self.transfer_in_flight = False
        self.active_source = self.active_destination = None
        self._set_transfer_controls(running=False)
        status = outcome["status"]
        prefix = f"{self.active_scenario} - " if self.active_scenario else ""
        if status == "COMPLETE":
            self.result_var.set(f"{prefix}Transfer COMPLETE: {outcome['sent']}/{outcome['count']} acknowledged")
            self.status_var.set("Transfer complete")
            self.status_badge.configure(bg="#d6f3e6", fg=GOOD)
        elif status == "FAILED":
            self.result_var.set(f"{prefix}Transfer FAILED: {outcome['sent']}/{outcome['count']} acknowledged")
            self.status_var.set("Transfer failed")
            self.status_badge.configure(bg="#ffe3e9", fg=BAD)
        else:
            self.result_var.set(f"ERROR: {outcome.get('error')}")
            self.status_var.set("Transfer failed")
            self.status_badge.configure(bg="#ffe3e9", fg=BAD)

    def _transfer_lockable_widgets(self):
        kinds = (ttk.Button, ttk.Entry, ttk.Combobox, ttk.Checkbutton)
        roots = [self.sidebar]
        for tab_id in self.notebook.tabs():
            if self.notebook.tab(tab_id, "text") in ("Routes", "Conditions"):
                roots.append(self.notebook.nametowidget(tab_id))
        pending, found = list(roots), []
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            if isinstance(widget, kinds) and widget is not self.stop_button:
                found.append(widget)
        return found

    def _set_transfer_controls(self, running):
        for widget in self._transfer_lockable_widgets():
            widget.state(["disabled"] if running else ["!disabled"])
        self.stop_button.state(["!disabled"] if running else ["disabled"])

    def _send_probe(self):
        if self.probe_in_flight or self.transfer_in_flight:
            return
        message = self.message_var.get()
        if not message:
            messagebox.showerror("Message required", "Enter a message to send.")
            return
        try:
            timeout = float(self.timeout_var.get())
            if timeout <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid timeout", "Timeout must be a positive number.")
            return

        if (self.source_var.get(), self.destination_var.get()) != (
                self.active_source, self.active_destination):
            if not self._restart_network():
                return

        self._begin_demo_log(self._probe_demo_step())
        self.probe_in_flight = True
        self.send_button.configure(state="disabled")
        self.result_var.set(f"Sending {message!r}…")
        self.status_var.set("Probe in flight")
        thread = threading.Thread(
            target=self._probe_worker, args=(message, timeout), daemon=True
        )
        thread.start()

    def _probe_worker(self, message, timeout):
        try:
            result = self.controller.probe(message, timeout)
            error = None
        except Exception as exc:
            result = None
            error = exc
        self.after(0, self._probe_finished, message, result, error)

    def _probe_finished(self, message, result, error):
        self.probe_in_flight = False
        self.send_button.configure(state="normal")
        if error is not None:
            self.result_var.set(f"ERROR: {error}")
            self.status_var.set("Probe failed")
            self.status_badge.configure(bg="#ffe3e9", fg=BAD)
        else:
            state, response = result
            if state == "LATE":
                self.result_var.set(f"LATE response: {response!r}")
                self.status_var.set("Late response observed")
                self.status_badge.configure(bg="#ffedc9", fg=WARN)
            elif state == "TIMEOUT":
                self.result_var.set(f"TIMEOUT for {message!r}")
                self.status_var.set("Probe timed out")
                self.status_badge.configure(bg="#ffedc9", fg=WARN)
            else:
                self.result_var.set(f"MATCHED response: {response!r}")
                self.status_var.set("Packet matched")
                self.status_badge.configure(bg="#d6f3e6", fg=GOOD)

    def _normal_preset(self):
        self.observe_late = False
        self.observe_late_var.set(False)
        self.network_data["conditions"] = []
        self._refresh_condition_controls()
        self._restart_network()

    def _drop_preset(self):
        self.observe_late = False
        self.observe_late_var.set(False)
        path = self._compute_path()
        if len(path) < 3:
            messagebox.showinfo("No router path", "The selected endpoints have no usable route.")
            return
        source_router, next_hop = path[1], path[2]
        self.network_data["conditions"] = [{
            "from": source_router,
            "to": next_hop,
            "loss": 1.0,
            "delay_ms": 0,
            "seed": 42,
        }]
        self._refresh_condition_controls()
        self._restart_network()

    def _late_preset(self):
        self.observe_late = True
        self.observe_late_var.set(True)
        destination = self.destination_var.get()
        neighbors = self._neighbors(destination)
        if not neighbors:
            return
        self.network_data["conditions"] = [{
            "from": destination,
            "to": neighbors[0],
            "loss": 0.0,
            "delay_ms": 4000,
            "seed": 42,
        }]
        self._refresh_condition_controls()
        self._restart_network()

    def _reset_all(self):
        if self.probe_in_flight:
            messagebox.showinfo("Probe in progress", "Wait for the current probe to finish.")
            return
        self.network_data = copy.deepcopy(self.base_network)
        self.route_data = copy.deepcopy(self.base_routes)
        self.observe_late = False
        self.observe_late_var.set(False)
        self._refresh_route_controls()
        self._refresh_condition_controls()
        self._restart_network()

    def _set_route(self):
        router = self.route_router_var.get()
        destination = self.route_destination_var.get()
        next_hop = self.route_hop_var.get()
        if not all((router, destination, next_hop)):
            return
        if next_hop not in self._neighbors(router):
            messagebox.showerror("Invalid next hop", f"{next_hop} is not adjacent to {router}.")
            return
        self.route_data.setdefault(router, {})[destination] = next_hop
        self._refresh_route_controls()
        self._restart_network()

    def _refresh_route_controls(self):
        routers = self._router_ids()
        if hasattr(self, "route_router_box"):
            self.route_router_box["values"] = routers
        if not routers:
            return
        if self.route_router_var.get() not in routers:
            self.route_router_var.set(routers[0])
        router = self.route_router_var.get()
        destinations = list(self.route_data.get(router, {}))
        self.route_destination_box["values"] = destinations
        if destinations and self.route_destination_var.get() not in destinations:
            self.route_destination_var.set(destinations[0])
        self._refresh_route_hops()
        if hasattr(self, "route_tree"):
            for row in self.route_tree.get_children():
                self.route_tree.delete(row)
            for current_router in routers:
                for destination, hop in self.route_data.get(current_router, {}).items():
                    self.route_tree.insert("", "end", values=(current_router, destination, hop))

    def _refresh_route_hops(self):
        router = self.route_router_var.get()
        destination = self.route_destination_var.get()
        neighbors = self._neighbors(router)
        self.route_hop_box["values"] = neighbors
        current = self.route_data.get(router, {}).get(destination)
        self.route_hop_var.set(current if current in neighbors else (neighbors[0] if neighbors else ""))

    def _select_route_row(self, _event=None):
        selected = self.route_tree.selection()
        if not selected:
            return
        router, destination, hop = self.route_tree.item(selected[0], "values")
        self.route_router_var.set(router)
        self._refresh_route_controls()
        self.route_destination_var.set(destination)
        self._refresh_route_hops()
        self.route_hop_var.set(hop)

    def _refresh_condition_controls(self):
        devices = list(self.network_data["devices"])
        if hasattr(self, "condition_from_box"):
            self.condition_from_box["values"] = devices
            if self.condition_from_var.get() not in devices:
                self.condition_from_var.set(devices[0] if devices else "")
            self._refresh_condition_to()
        if hasattr(self, "condition_tree"):
            for row in self.condition_tree.get_children():
                self.condition_tree.delete(row)
            for rule in self.network_data.get("conditions", []):
                self.condition_tree.insert("", "end", values=(
                    rule["from"], rule["to"], rule["loss"], rule["delay_ms"], rule["seed"]
                ))

    def _refresh_condition_to(self):
        source = self.condition_from_var.get()
        neighbors = self._neighbors(source)
        self.condition_to_box["values"] = neighbors
        if self.condition_to_var.get() not in neighbors:
            self.condition_to_var.set(neighbors[0] if neighbors else "")

    def _set_condition(self):
        source = self.condition_from_var.get()
        destination = self.condition_to_var.get()
        try:
            loss = float(self.condition_loss_var.get())
            delay_ms = float(self.condition_delay_var.get())
            seed = int(self.condition_seed_var.get())
            if not 0 <= loss <= 1 or delay_ms < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid condition", "Use loss 0–1, nonnegative delay, and integer seed.")
            return
        if destination not in self._neighbors(source):
            messagebox.showerror("Invalid link", "Conditions must target a configured directed link.")
            return
        rule = {"from": source, "to": destination, "loss": loss,
                "delay_ms": delay_ms, "seed": seed}
        conditions = self.network_data.setdefault("conditions", [])
        for index, existing in enumerate(conditions):
            if existing["from"] == source and existing["to"] == destination:
                conditions[index] = rule
                break
        else:
            conditions.append(rule)
        self._refresh_condition_controls()

    def _remove_condition(self):
        selected = self.condition_tree.selection()
        if not selected:
            return
        source, destination, *_ = self.condition_tree.item(selected[0], "values")
        self.network_data["conditions"] = [
            rule for rule in self.network_data.get("conditions", [])
            if not (rule["from"] == source and rule["to"] == destination)
        ]
        self._refresh_condition_controls()

    def _select_condition_row(self, _event=None):
        selected = self.condition_tree.selection()
        if not selected:
            return
        source, destination, loss, delay_ms, seed = self.condition_tree.item(selected[0], "values")
        self.condition_from_var.set(source)
        self._refresh_condition_to()
        self.condition_to_var.set(destination)
        self.condition_loss_var.set(loss)
        self.condition_delay_var.set(delay_ms)
        self.condition_seed_var.set(seed)

    def _neighbors(self, device_id):
        return [
            link["b"] if link["a"] == device_id else link["a"]
            for link in self.network_data["links"]
            if device_id in (link["a"], link["b"])
        ]

    def _compute_path(self):
        source = self.source_var.get()
        destination = self.destination_var.get()
        if not source or not destination:
            return []
        path = [source]
        current = source
        visited = {source}
        for _ in range(len(self.network_data["devices"]) + 1):
            if current == destination:
                return path
            if self.network_data["devices"].get(current, {}).get("type") == "host":
                next_hops = self._neighbors(current)
                next_hop = next_hops[0] if next_hops else None
            else:
                next_hop = self.route_data.get(current, {}).get(destination)
            if not next_hop or next_hop in visited:
                return path
            path.append(next_hop)
            visited.add(next_hop)
            current = next_hop
        return path

    def _draw_topology(self):
        if not hasattr(self, "canvas"):
            return
        self.canvas.delete("all")
        actual_width = self.canvas.winfo_width()
        actual_height = self.canvas.winfo_height()
        width = (actual_width if actual_width > 50 else
                 max(480, self.target_width - self.sidebar_width - 60))
        height = (actual_height if actual_height > 50 else
                  max(260, self.target_height - 350))
        center_y = height / 2
        horizontal_margin = max(38, min(70, width * 0.08))
        left = horizontal_margin
        right = max(left + 1, width - horizontal_margin)
        span = right - left
        self.node_positions = {
            "H1": (left, center_y),
            "A": (left + span * 0.22, center_y),
            "B": (left + span * 0.44, height * 0.27),
            "C": (left + span * 0.44, height * 0.73),
            "D": (left + span * 0.68, center_y),
            "H2": (right, center_y),
        }
        path = self._compute_path()
        path_pairs = {frozenset((path[i], path[i + 1])) for i in range(len(path) - 1)}
        self.path_var.set("Path: " + (" → ".join(path) if path else "no route"))

        for link in self.network_data["links"]:
            first, second = link["a"], link["b"]
            if first not in self.node_positions or second not in self.node_positions:
                continue
            x1, y1 = self.node_positions[first]
            x2, y2 = self.node_positions[second]
            active = frozenset((first, second)) in path_pairs
            item = self.canvas.create_line(
                x1, y1, x2, y2, fill=ACCENT if active else GRID,
                width=4 if active else 2, capstyle="round"
            )
            self.link_items.append(item)
            for rule in self.network_data.get("conditions", []):
                if rule["from"] == first and rule["to"] == second:
                    if "drop_once" in rule:
                        packet_type, seq = rule["drop_once"]
                        label = f"Drop {packet_type} {seq} once"
                    else:
                        label = f"→ {rule['loss']:.0%} loss / +{rule['delay_ms']:g}ms"
                    self.canvas.create_text(
                        (x1 + x2) / 2, (y1 + y2) / 2 - 13,
                        text=label, fill=BAD if rule["loss"] or "drop_once" in rule else WARN,
                        font=("Segoe UI", 8, "bold")
                    )

        self.node_items = {}
        for device_id, (x, y) in self.node_positions.items():
            if device_id not in self.network_data["devices"]:
                continue
            is_host = self.network_data["devices"][device_id]["type"] == "host"
            fill = "#d5edff" if is_host else "#ece3ff"
            outline = ACCENT if is_host else ACCENT_2
            radius = 27 if is_host else 24
            oval = self.canvas.create_oval(
                x - radius, y - radius, x + radius, y + radius,
                fill=fill, outline=outline, width=2
            )
            self.node_items[device_id] = oval
            self.canvas.create_text(x, y - 1, text=device_id, fill=TEXT,
                                    font=("Segoe UI", 13, "bold"))
            label = "HOST" if is_host else "ROUTER"
            self.canvas.create_text(x, y + radius + 15, text=label, fill=MUTED,
                                    font=("Segoe UI", 8, "bold"))

        self.canvas.create_text(
            18, 18, anchor="nw", text="Blue = active route   •   Purple = router   •   packet motion = real UDP event",
            fill=MUTED, font=("Segoe UI", 9)
        )

    def _drain_records(self):
        self._consume_records()
        self.after(75, self._drain_records)

    def _consume_records(self):
        self._poll_transfer()
        metrics_changed = False
        try:
            while True:
                record = self.records.get_nowait()
                message = record.getMessage()
                fields = parse_event(message)
                self._append_log(self.log_handler.format(record), fields)
                event_name = fields.get("event")
                metrics_changed |= self.metrics.apply(fields)
                if event_name == "send":
                    self.packet_count_var.set(f"{self._increment_stat(self.packet_count_var.get())} sent")
                    self.animator.handle(fields)
                elif event_name == "delay":
                    self.animator.handle(fields)
                elif event_name == "drop":
                    self.drop_count_var.set(f"{self._increment_stat(self.drop_count_var.get())} dropped")
                    if not self.animator.handle(fields):
                        self._flash_device(fields.get("device"))
                elif event_name == "late_response":
                    self.status_var.set("Late response observed")
                    self.status_badge.configure(bg="#ffedc9", fg=WARN)
        except queue.Empty:
            pass
        if metrics_changed:
            self.transfer_var.set(self.metrics.summary())

    @staticmethod
    def _increment_stat(value):
        try:
            return int(value.split()[0]) + 1
        except (ValueError, IndexError):
            return 1

    def _flash_device(self, device_id):
        item = self.node_items.get(device_id)
        if item is None:
            return
        try:
            self.canvas.itemconfigure(item, outline=BAD, width=4)
            self.after(450, lambda: self.canvas.itemconfigure(
                item, outline=ACCENT if self.network_data["devices"].get(device_id, {}).get("type") == "host" else ACCENT_2,
                width=2
            ))
        except tk.TclError:
            pass

    def _probe_demo_step(self):
        path = self._compute_path()
        if any(rule["loss"] == 1 and (rule["from"], rule["to"]) in zip(path, path[1:])
               for rule in self.network_data["conditions"]):
            return PROBE_STEPS[3]
        if self.observe_late_var.get() or self.network_data["conditions"]:
            return None
        if path and (path[0], path[-1]) == ("H2", "H1"):
            return PROBE_STEPS[2]
        if path == ["H1", "A", "C", "D", "H2"]:
            return PROBE_STEPS[0]
        if path == ["H1", "A", "B", "D", "H2"]:
            return PROBE_STEPS[1]
        return None

    def _begin_demo_log(self, step):
        # Finish collecting queued events from the previous operation first.
        self._consume_records()
        self.active_demo_step = step
        self.demo_run_id = self.controller.run_id
        if step:
            self.demo_logs[step] = []
            self.log_view.set(step)
        else:
            self.log_view.set(FULL_LOG)
        self._render_log()

    def _append_log(self, line, fields):
        full = self.log_view.get() == FULL_LOG
        trim = len(self.full_log) == self.full_log.maxlen
        self.full_log.append(line)
        if full:
            self.log_text.configure(state="normal")
            if trim:
                self.log_text.delete("1.0", "2.0")
            self.log_text.insert("end", line + "\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        step = self.active_demo_step
        if step and fields.get("run_id") == self.demo_run_id:
            tag = demo_event_tag(step, fields)
            if tag:
                evidence = self.demo_logs[step]
                evidence.append((line, tag))
                if self.log_view.get() == step:
                    if len(evidence) == 1:
                        self._render_log()
                    else:
                        self.log_text.configure(state="normal")
                        self.log_text.insert("end", line + "\n", tag)
                        self.log_text.configure(state="disabled")

    def _render_log(self, _event=None):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        view = self.log_view.get()
        if view == FULL_LOG:
            if self.full_log:
                self.log_text.insert("end", "\n".join(self.full_log) + "\n")
            self.log_text.see("end")
        else:
            evidence = self.demo_logs.get(view)
            if evidence:
                for line, tag in evidence:
                    self.log_text.insert("end", line + "\n", tag)
            else:
                message = "Waiting for events..." if view == self.active_demo_step else "Run this demo step to see its events here."
                self.log_text.insert("end", message)
            self.log_text.see("1.0")
        self.log_text.configure(state="disabled")

    def _show_full_log(self):
        self.log_view.set(FULL_LOG)
        self._render_log()

    def _clear_log(self):
        self.full_log.clear()
        self._show_full_log()

    def _on_close(self):
        if self.probe_in_flight or self.transfer_in_flight:
            if not messagebox.askyesno("Operation in progress", "Stop the demo and close the GUI?"):
                return
        self.animator.close()
        self.controller.stop()
        logging.getLogger().removeHandler(self.log_handler)
        self.destroy()


if __name__ == "__main__":
    app = NetworkGUI()
    app.mainloop()
