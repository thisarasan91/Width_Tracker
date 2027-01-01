"""Touchscreen QC width station for a Raspberry Pi 5 with a Picamera2 camera."""

from __future__ import annotations

import json
import math
import os
import queue
import re
import threading
import tkinter as tk
from dataclasses import asdict, dataclass
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, Callable

import cv2
import numpy as np

import edge_detect
import pi_width_cloud_app as loom
from qc_calibration import (
    MIN_CHECKERBOARD_VIEWS, CheckerboardView, DistortionCalibration, calibrate_distortion,
    find_checkerboard, is_new_checkerboard_view,
)
from qc_camera_focus import CameraFocus, FocusPreview, FocusRange
from qc_width_device_client import QCDeviceClient, QCDeviceClientError, measurement_timestamp_utc


BATCH_NUMBER_PATTERN = re.compile(r"[A-Za-z0-9]{0,100}")
QC_SETTINGS_FILE = "qc_edge_detect_settings.json"
CALIBRATION_PASSWORD_PATH = Path(__file__).with_name("qc_calibration_password.json")
DEFAULT_RESOLUTION = (edge_detect.CAP_W, edge_detect.CAP_H)
WIDTH_REFERENCE_PATTERN = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,2})?")


def load_camera_settings() -> None:
    default_settings = loom.read_settings_json()
    edge_detect.SETTINGS_FILE = QC_SETTINGS_FILE
    settings_path = Path(edge_detect.get_settings_path())
    if not settings_path.exists():
        # Reuse the detector defaults and calibrate against this fixture's camera.
        default_settings["use_mm"] = False
        settings_path.write_text(json.dumps(default_settings, indent=2), encoding="utf-8")
    edge_detect.load_params_from_file()
    loom.load_alignment_settings()


def save_calibration(width_px: float, reference_width: float) -> None:
    scale = reference_width / width_px
    settings = loom.read_settings_json()
    settings.update(edge_detect.get_params(), use_mm=True, mm_per_pixel=scale, calibration_width_mm=reference_width)
    write_camera_settings(settings)
    edge_detect.MM_PER_PIXEL = scale
    edge_detect.USE_MM = True


def write_camera_settings(settings: dict[str, Any]) -> None:
    path = Path(edge_detect.get_settings_path())
    temporary_path = path.with_suffix(".tmp")
    temporary_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    temporary_path.replace(path)


def load_calibration_password(path: Path = CALIBRATION_PASSWORD_PATH) -> str:
    try:
        with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
            json.dump({"password": "1111"}, file, indent=2)
    except FileExistsError:
        pass

    data = json.loads(path.read_text(encoding="utf-8"))
    password = data.get("password") if isinstance(data, dict) else None
    if not isinstance(password, str) or not password.strip():
        raise ValueError("Set a password string in qc_calibration_password.json.")
    return password


def paint_preview(canvas: tk.Canvas, item: int, frame: np.ndarray) -> tk.PhotoImage | None:
    width, height = canvas.winfo_width(), canvas.winfo_height()
    if width <= 1 or height <= 1:
        return None
    preview = edge_detect.fit_to_screen(frame, width, height)
    encoded, pixels = cv2.imencode(".ppm", preview)
    if not encoded:
        return None
    image = tk.PhotoImage(master=canvas, data=pixels.tobytes(), format="PPM")
    canvas.itemconfigure(item, image=image)
    canvas.coords(item, width // 2, height // 2)
    return image


@dataclass(frozen=True)
class CameraRequest:
    generation: int
    lens_position: float | None
    params: dict[str, Any] | None = None
    autofocus: bool = False
    resolution: tuple[int, int] = DEFAULT_RESOLUTION
    distortion: DistortionCalibration | None = None
    checkerboard: tuple[int, int] | None = None
    views: tuple[np.ndarray, ...] = ()


@dataclass(frozen=True)
class MeasurementFrame:
    image: np.ndarray
    result: dict[str, Any]
    alignment: dict[str, Any]
    resolution: tuple[int, int]
    resolutions: tuple[tuple[int, int], ...]


def resolution_label(size: tuple[int, int]) -> str:
    return f"{size[0]} × {size[1]}"


class FocusDialog(tk.Toplevel):
    def __init__(
        self, root: tk.Tk, position: float | None, save: Callable[[], None], cancel: Callable[[], None],
    ) -> None:
        super().__init__(root)
        self.title("Set Focus")
        self.transient(root)
        self.protocol("WM_DELETE_WINDOW", cancel)
        self.bind("<Escape>", lambda _event: cancel())
        self.geometry(f"{min(root.winfo_width() - 32, 760)}x{min(root.winfo_height() - 48, 430)}")

        self.requested_position = position
        self.preview_position: float | None = None
        self.limits: FocusRange | None = None
        self.autofocus_pending = False
        self.autofocus_running = False
        self.preview_image: tk.PhotoImage | None = None
        self.position = tk.DoubleVar(self)
        self.position_label = tk.StringVar(self)
        self.status = tk.StringVar(self, "Opening camera…")

        panel = ttk.Frame(self, padding=12)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        ttk.Label(panel, text="Place the reference at the measurement position.").grid(row=0, column=0, sticky="w")
        self.canvas = tk.Canvas(panel, width=1, height=1, background="#111827", highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky="nsew", pady=6)
        self.preview_item = self.canvas.create_image(0, 0)

        manual = ttk.Frame(panel)
        manual.grid(row=2, column=0, sticky="ew")
        manual.columnconfigure(1, weight=1)
        self.minus = ttk.Button(manual, text="−", width=3, style="Touch.TButton", command=lambda: self.nudge(-0.1))
        self.minus.grid(row=0, column=0)
        self.slider = ttk.Scale(manual, orient="horizontal", variable=self.position, command=self.adjust_focus)
        self.slider.grid(row=0, column=1, sticky="ew", padx=8)
        self.plus = ttk.Button(manual, text="+", width=3, style="Touch.TButton", command=lambda: self.nudge(0.1))
        self.plus.grid(row=0, column=2)
        ttk.Label(manual, textvariable=self.position_label, width=12, anchor="e").grid(row=0, column=3, padx=(6, 0))

        ttk.Label(panel, textvariable=self.status, wraplength=650).grid(row=3, column=0, sticky="w", pady=4)
        actions = ttk.Frame(panel)
        actions.grid(row=4, column=0, sticky="ew")
        self.autofocus_button = ttk.Button(actions, text="Autofocus", style="Touch.TButton", command=self.start_autofocus)
        self.autofocus_button.pack(side="left")
        self.save_button = ttk.Button(actions, text="Save Focus", style="Touch.TButton", command=save)
        self.save_button.pack(side="left", padx=8)
        ttk.Button(actions, text="Cancel", style="Touch.TButton", command=cancel).pack(side="right")
        self.update_buttons()
        self.grab_set()

    def update_buttons(self) -> None:
        ready = self.limits is not None and not self.autofocus_running
        for widget in (self.minus, self.plus, self.slider, self.autofocus_button):
            widget.state(["!disabled" if ready else "disabled"])
        can_save = ready and self.preview_position is not None and self.preview_position == self.requested_position
        self.save_button.state(["!disabled" if can_save else "disabled"])

    def set_position(self, position: float) -> None:
        self.requested_position = position
        self.position.set(position)
        self.position_label.set(f"{position:.2f} D")

    def adjust_focus(self, value: str) -> None:
        if self.limits is None:
            return
        position = min(self.limits.maximum, max(self.limits.minimum, round(float(value), 2)))
        self.set_position(position)
        self.status.set("Adjusting focus…")
        self.update_buttons()

    def nudge(self, amount: float) -> None:
        self.adjust_focus(str(self.position.get() + amount))

    def start_autofocus(self) -> None:
        self.autofocus_pending = self.autofocus_running = True
        self.status.set("Autofocus running…")
        self.update_buttons()

    def take_request(self, generation: int, resolution: tuple[int, int]) -> CameraRequest:
        request = CameraRequest(generation, self.requested_position, autofocus=self.autofocus_pending, resolution=resolution)
        self.autofocus_pending = False
        return request

    def show_preview(self, preview: FocusPreview) -> None:
        if self.limits is None:
            self.limits = preview.limits
            self.slider.configure(from_=self.limits.minimum, to=self.limits.maximum)
            self.set_position(preview.position)
            self.status.set("Adjust focus or select Save Focus.")
        if preview.autofocus_message:
            self.autofocus_running = False
            self.set_position(preview.position)
            self.status.set(preview.autofocus_message)

        self.preview_position = preview.position
        if self.status.get() == "Adjusting focus…" and self.requested_position == self.preview_position:
            self.status.set("Select Save Focus to keep this position.")
        self.update_buttons()
        self.preview_image = paint_preview(self.canvas, self.preview_item, preview.frame) or self.preview_image

    def show_error(self, message: str) -> None:
        self.limits = None
        self.status.set(message)
        self.update_buttons()


class CheckerboardDialog(tk.Toplevel):
    def __init__(self, root: tk.Tk, close: Callable[[], None]) -> None:
        super().__init__(root)
        self.title("Checkerboard Calibration")
        self.transient(root)
        self.protocol("WM_DELETE_WINDOW", close)
        self.bind("<Escape>", lambda _event: close())
        self.geometry(f"{min(root.winfo_width() - 32, 760)}x{min(root.winfo_height() - 48, 430)}")
        self.columns = tk.IntVar(self, 9)
        self.rows = tk.IntVar(self, 6)
        self.status = tk.StringVar(self, "Show the printed checkerboard to the camera.")
        self.view_status = tk.StringVar(self)
        self.latest: CheckerboardView | None = None
        self.views: list[np.ndarray] = []
        self.solving = False
        self.solve_requested = False
        self.preview_image: tk.PhotoImage | None = None

        panel = ttk.Frame(self, padding=10)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        pattern = ttk.Frame(panel)
        pattern.grid(row=0, column=0, sticky="ew")
        ttk.Label(pattern, text="Inner corners").pack(side="left", padx=(0, 8))
        self.pattern_inputs = []
        for label, variable in (("Columns", self.columns), ("Rows", self.rows)):
            ttk.Label(pattern, text=label).pack(side="left", padx=(0, 4))
            spinbox = ttk.Spinbox(pattern, from_=3, to=20, textvariable=variable, width=4, state="readonly")
            spinbox.pack(side="left", padx=(0, 10))
            self.pattern_inputs.append(spinbox)
        self.canvas = tk.Canvas(panel, width=1, height=1, background="#111827", highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky="nsew", pady=5)
        self.preview_item = self.canvas.create_image(0, 0)
        ttk.Label(panel, textvariable=self.view_status).grid(row=2, column=0, sticky="w")
        ttk.Label(panel, textvariable=self.status, wraplength=640).grid(row=3, column=0, sticky="w", pady=3)

        actions = ttk.Frame(panel)
        actions.grid(row=4, column=0, sticky="ew")
        self.capture_button = ttk.Button(actions, text="Capture View", style="Touch.TButton", command=self.capture_view)
        self.capture_button.pack(side="left")
        self.solve_button = ttk.Button(actions, text="Calibrate & Save", style="Touch.TButton", command=self.solve)
        self.solve_button.pack(side="left", padx=6)
        self.reset_button = ttk.Button(actions, text="Reset Views", style="Touch.TButton", command=self.reset)
        self.reset_button.pack(side="left")
        ttk.Button(actions, text="Cancel", style="Touch.TButton", command=close).pack(side="right")
        self.update_controls()
        self.grab_set()

    def pattern(self) -> tuple[int, int]:
        return self.columns.get(), self.rows.get()

    def update_controls(self) -> None:
        detected = self.latest is not None and self.latest.pattern == self.pattern() and self.latest.corners is not None
        self.capture_button.state(["!disabled" if detected and not self.solving else "disabled"])
        self.solve_button.state(["!disabled" if len(self.views) >= MIN_CHECKERBOARD_VIEWS and not self.solving else "disabled"])
        self.reset_button.state(["!disabled" if self.views and not self.solving else "disabled"])
        for spinbox in self.pattern_inputs:
            spinbox.state(["disabled" if self.views else "!disabled"])
        detection = "Checkerboard detected" if detected else "Looking for the checkerboard"
        self.view_status.set(f"{detection}  |  Views: {len(self.views)} / {MIN_CHECKERBOARD_VIEWS} minimum")

    def show_view(self, view: CheckerboardView) -> None:
        self.latest = view
        self.update_controls()
        self.preview_image = paint_preview(self.canvas, self.preview_item, view.preview) or self.preview_image

    def capture_view(self) -> None:
        view = self.latest
        if view is None or view.pattern != self.pattern() or view.corners is None:
            return
        if not is_new_checkerboard_view(view, self.views):
            self.status.set("Move or tilt the board before capturing another view.")
            return
        self.views.append(view.corners)
        self.status.set("Move the board around the frame and tilt it at different angles.")
        self.update_controls()

    def solve(self) -> None:
        self.solving = self.solve_requested = True
        self.status.set("Calculating lens correction…")
        self.update_controls()

    def reset(self) -> None:
        self.views.clear()
        self.status.set("Show the printed checkerboard to the camera.")
        self.update_controls()

    def show_error(self, message: str) -> None:
        self.solving = False
        self.status.set(message)
        self.update_controls()


class QCCapture(loom.WidthCloudApp):
    """Use the existing stability, countdown, alignment and removal checks."""

    def begin(self, mode: str = "setup") -> None:
        self.reset_program_state()
        self.state = mode
        self.calibration_width_px: float | None = None
        self.message = "Place next tape"

    def apply_detection(self, result: dict[str, Any], alignment_status: dict[str, Any]) -> tuple[float | None, str, bool]:
        width, unit, can_capture = super().apply_detection(result, alignment_status)
        if self.state == "batch" and width is not None and (
            unit != "mm" or not math.isfinite(width) or not 0 < round(width, 2) < 10_000_000_000
        ):
            self.latest_width = None
            return width, unit, False
        return width, unit, can_capture

    def capture_current_reading(self, value: float, unit: str) -> None:
        self.reset_capture_state()
        if self.state == "calibration":
            self.calibration_width_px = value
            return

        rounded_width = round(value, 2)
        self.latest_width = rounded_width
        self.latest_unit = unit
        self.readings.append({
            "width_mm": rounded_width,
            "measured_at_utc": measurement_timestamp_utc(),
            "source": "automatic",
        })
        self.awaiting_tape_removal = True
        self.message = "Remove tape"


class QCWidthApp:
    def __init__(self, root: tk.Tk, client: QCDeviceClient) -> None:
        self.root = root
        self.client = client
        self.capture = QCCapture()
        self.mode = "setup"
        self.article_ids: dict[str, str] = {}
        self.article_list_open = False
        self.active_article_id: str | None = None
        self.active_batch_number = ""
        self.last_saved_batch: tuple[str, int] | None = None
        settings = loom.read_settings_json()
        position = settings.get("lens_position")
        self.saved_lens_position = float(position) if type(position) in (int, float) and math.isfinite(position) else None
        dimensions = settings.get("camera_resolution")
        self.resolution = (
            (dimensions[0], dimensions[1]) if isinstance(dimensions, list) and len(dimensions) == 2
            and all(type(value) is int and value > 0 for value in dimensions) else DEFAULT_RESOLUTION
        )
        self.requested_resolution = self.resolution
        self.resolutions: tuple[tuple[int, int], ...] = ()
        self.distortion = DistortionCalibration.load(settings.get("distortion_calibration"), self.resolution)
        width = loom.parse_float(settings.get("calibration_width_mm"), loom.CALIBRATION_WIDTH_MM)
        self.reference_width = round(width if width is not None and 0.01 <= width <= 10000 else 100, 2)
        self.calibration_running = False
        self.focus_dialog: FocusDialog | None = None
        self.checkerboard_dialog: CheckerboardDialog | None = None

        self.network_events: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        self.network_active = False
        self.refresh_requested = False
        self.sync_requested = False

        self.camera_requests: queue.SimpleQueue[CameraRequest | None] = queue.SimpleQueue()
        self.camera_events: queue.SimpleQueue[tuple[int, Any]] = queue.SimpleQueue()
        self.camera_active = False
        self.camera_failed = False
        self.camera_generation = 0
        self.preview_image: tk.PhotoImage | None = None

        self.article_number = tk.StringVar(root)
        self.batch_number = tk.StringVar(root)
        self.article_status = tk.StringVar(root, "Loading article numbers…")
        self.queue_status = tk.StringVar(root)
        self.notice = tk.StringVar(root)
        self.camera_title = tk.StringVar(root)
        self.camera_status = tk.StringVar(root)
        self.live_width = tk.StringVar(root)
        self.reading_count = tk.StringVar(root)

        self.build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        try:
            self.show_articles(self.client.cached_articles())
            self.update_queue_status()
        except QCDeviceClientError as exc:
            self.notice.set(str(exc))

        self.camera_thread = threading.Thread(target=self.camera_worker, daemon=True)
        self.camera_thread.start()
        self.poll_events()
        self.periodic_sync()

    def build_ui(self) -> None:
        self.root.title("QC Width Tracker")
        self.root.geometry("800x480")
        style = ttk.Style(self.root)
        style.configure("Touch.TButton", padding=(9, 7), font=("TkDefaultFont", 12))
        style.configure("Keyboard.TButton", padding=(3, 6), font=("TkDefaultFont", 12))

        container = ttk.Frame(self.root, padding=(14, 8))
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(1, weight=1)
        ttk.Label(container, text="QC Width Tracker", font=("TkDefaultFont", 19, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 5)
        )
        ttk.Label(container, textvariable=self.queue_status, wraplength=650).grid(row=2, column=0, sticky="w")
        ttk.Label(container, textvariable=self.notice, wraplength=650).grid(row=3, column=0, sticky="w")

        self.setup_page = ttk.Frame(container)
        self.setup_page.columnconfigure(1, weight=1)
        self.setup_page.grid(row=1, column=0, sticky="nsew")
        ttk.Label(self.setup_page, text="Elastic article number").grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.article_picker = ttk.Button(
            self.setup_page, text="Select article number ▾", width=24, style="Touch.TButton",
            command=self.toggle_article_list, state="disabled",
        )
        self.article_picker.grid(row=0, column=1, sticky="ew")
        ttk.Button(
            self.setup_page, text="Refresh articles", style="Touch.TButton",
            command=lambda: self.request_network(refresh=True),
        ).grid(row=0, column=2, padx=(8, 0))
        ttk.Label(self.setup_page, textvariable=self.article_status, wraplength=650).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(1, 4)
        )

        self.article_menu = ttk.Frame(self.setup_page)
        self.article_menu.columnconfigure(0, weight=1)
        self.article_menu.rowconfigure(0, weight=1)
        self.article_list = tk.Listbox(
            self.article_menu, width=1, height=6, font=("TkDefaultFont", 18), exportselection=False,
            background="#ffffff", foreground="#111827", selectbackground="#1d4ed8", selectforeground="#ffffff",
        )
        self.article_list.grid(row=0, column=0, sticky="nsew")
        vertical = tk.Scrollbar(self.article_menu, orient="vertical", width=26, command=self.article_list.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = tk.Scrollbar(self.article_menu, orient="horizontal", command=self.article_list.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.article_list.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.article_list.bind("<ButtonRelease-1>", self.choose_article)
        self.article_list.bind("<Return>", lambda _event: self.choose_article())
        self.article_list.bind("<Escape>", self.close_article_list)

        self.batch_input = ttk.Frame(self.setup_page)
        self.batch_input.columnconfigure(1, weight=1)
        ttk.Label(self.batch_input, text="Batch number").grid(row=0, column=0, sticky="w", padx=(0, 12))
        validator = self.root.register(lambda proposed: BATCH_NUMBER_PATTERN.fullmatch(proposed) is not None)
        self.batch_entry = ttk.Entry(
            self.batch_input, textvariable=self.batch_number, font=("TkDefaultFont", 14),
            validate="key", validatecommand=(validator, "%P"),
        )
        self.batch_entry.grid(row=0, column=1, sticky="ew")
        self.batch_entry.bind("<Return>", lambda _event: self.start_batch())

        keyboard = ttk.Frame(self.batch_input)
        keyboard.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.letter_keys: list[tuple[str, ttk.Button]] = []
        self.uppercase = True
        for column in range(20):
            keyboard.columnconfigure(column, weight=1, uniform="key")
        for row, keys in enumerate(("1234567890", "QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM")):
            for column, character in enumerate(keys):
                button = ttk.Button(
                    keyboard, text=character, width=2, style="Keyboard.TButton", takefocus=False,
                    command=lambda key=character: self.type_key(key),
                )
                button.grid(row=row, column=column * 2, columnspan=2, sticky="ew", padx=2, pady=2)
                if character.isalpha():
                    self.letter_keys.append((character, button))
        self.case_button = ttk.Button(
            keyboard, text="abc", style="Keyboard.TButton", takefocus=False, command=self.toggle_case,
        )
        self.case_button.grid(row=2, column=18, columnspan=2, sticky="ew", padx=2, pady=2)
        ttk.Button(
            keyboard, text="Backspace", style="Keyboard.TButton", takefocus=False, command=self.backspace,
        ).grid(row=3, column=14, columnspan=4, sticky="ew", padx=2, pady=2)
        ttk.Button(
            keyboard, text="Clear", style="Keyboard.TButton", takefocus=False,
            command=lambda: self.batch_number.set(""),
        ).grid(row=3, column=18, columnspan=2, sticky="ew", padx=2, pady=2)

        self.setup_actions = ttk.Frame(self.setup_page)
        self.setup_actions.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(5, 0))
        self.start_button = ttk.Button(
            self.setup_actions, text="Start batch", style="Touch.TButton", command=self.start_batch,
        )
        self.start_button.pack(side="left", padx=(0, 8))
        self.start_button.state(["disabled"])
        ttk.Button(
            self.setup_actions, text="Manual", style="Touch.TButton", command=lambda: self.open_camera("manual"),
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            self.setup_actions, text="Calibrate", style="Touch.TButton", command=self.unlock_calibration,
        ).pack(side="left")

        self.camera_page = ttk.Frame(container)
        self.camera_page.columnconfigure(0, weight=1)
        self.camera_page.rowconfigure(3, weight=1)
        ttk.Label(self.camera_page, textvariable=self.camera_title, font=("TkDefaultFont", 14, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        ttk.Label(self.camera_page, textvariable=self.camera_status, wraplength=720).grid(
            row=1, column=0, columnspan=2, sticky="w",
        )
        self.calibration_controls = ttk.Frame(self.camera_page)
        self.calibration_controls.columnconfigure(0, weight=1)
        self.resolution_button = ttk.Button(
            self.calibration_controls, style="Touch.TButton", command=self.toggle_resolutions, state="disabled",
        )
        self.resolution_button.grid(row=0, column=0, sticky="w")
        self.reference_button = ttk.Button(
            self.calibration_controls, style="Touch.TButton", command=self.edit_reference_width,
        )
        self.reference_button.grid(row=0, column=1, sticky="w", padx=6)
        self.checkerboard_button = ttk.Button(
            self.calibration_controls, text="Checkerboard Calibration", style="Touch.TButton", command=self.open_checkerboard,
        )
        self.checkerboard_button.grid(row=0, column=2, sticky="e")
        self.resolution_menu = ttk.Frame(self.calibration_controls)
        self.resolution_menu.columnconfigure(0, weight=1)
        self.resolution_list = tk.Listbox(
            self.resolution_menu, height=4, font=("TkDefaultFont", 15), exportselection=False,
            background="#ffffff", foreground="#111827", selectbackground="#1d4ed8", selectforeground="#ffffff",
        )
        self.resolution_list.grid(row=0, column=0, sticky="ew")
        resolution_scroll = tk.Scrollbar(self.resolution_menu, width=24, command=self.resolution_list.yview)
        resolution_scroll.grid(row=0, column=1, sticky="ns")
        self.resolution_list.configure(yscrollcommand=resolution_scroll.set)
        self.resolution_list.bind("<ButtonRelease-1>", self.select_resolution)
        self.resolution_list.bind("<Return>", lambda _event: self.select_resolution())

        self.preview = tk.Canvas(self.camera_page, width=1, height=1, background="#111827", highlightthickness=0)
        self.preview.grid(row=3, column=0, sticky="nsew", pady=5)
        self.preview_item = self.preview.create_image(0, 0)

        self.readings_panel = ttk.Frame(self.camera_page, padding=(8, 5, 0, 5))
        self.readings_panel.columnconfigure(0, weight=1)
        self.readings_panel.rowconfigure(1, weight=1)
        ttk.Label(self.readings_panel, textvariable=self.reading_count).grid(row=0, column=0, columnspan=2, sticky="w")
        self.readings_list = tk.Listbox(self.readings_panel, width=18, height=4, font=("TkDefaultFont", 12))
        self.readings_list.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        scrollbar = ttk.Scrollbar(self.readings_panel, orient="vertical", command=self.readings_list.yview)
        scrollbar.grid(row=1, column=1, sticky="ns", pady=(4, 0))
        self.readings_list.configure(yscrollcommand=scrollbar.set)

        camera_actions = ttk.Frame(self.camera_page)
        camera_actions.grid(row=4, column=0, columnspan=2, sticky="ew")
        ttk.Button(camera_actions, text="Back", style="Touch.TButton", command=self.back).pack(side="left")
        self.camera_settings = ttk.Button(
            camera_actions, text="Camera settings", style="Touch.TButton", command=edge_detect.open_params_window,
        )
        self.focus_button = ttk.Button(camera_actions, text="Set Focus", style="Touch.TButton", command=self.open_focus)
        self.calibrate_button = ttk.Button(
            camera_actions, text="Start Calibration", style="Touch.TButton", command=self.start_calibration,
        )
        self.save_button = ttk.Button(camera_actions, text="SAVE", style="Touch.TButton", command=self.save_batch)
        ttk.Label(camera_actions, textvariable=self.live_width, font=("TkDefaultFont", 20, "bold")).pack(
            side="right", padx=12
        )

    def show_articles(self, articles: list[dict[str, str]]) -> None:
        previous_numbers = tuple(self.article_ids)
        self.article_ids = {article["article_number"]: article["id"] for article in articles}
        if tuple(self.article_ids) != previous_numbers:
            self.article_list.delete(0, tk.END)
            self.article_list.insert(tk.END, *self.article_ids)
        if self.article_number.get() not in self.article_ids:
            self.article_number.set("")
        if not self.article_ids:
            self.article_list_open = False
        self.article_picker.state(["!disabled" if self.article_ids else "disabled"])
        self.update_article_controls()
        self.article_status.set(
            f"{len(articles)} article numbers available" if articles else "Add an elastic article number in the web app"
        )

    def toggle_article_list(self) -> None:
        if self.article_list_open:
            self.close_article_list()
            return

        self.article_list_open = True
        self.update_article_controls()
        self.article_list.selection_clear(0, tk.END)
        selected = self.article_number.get()
        if selected in self.article_ids:
            index = list(self.article_ids).index(selected)
            self.article_list.selection_set(index)
            self.article_list.activate(index)
            self.article_list.see(index)
        self.article_list.focus_set()

    def close_article_list(self, _event: tk.Event | None = None) -> str:
        self.article_list_open = False
        self.update_article_controls()
        self.article_picker.focus_set()
        return "break"

    def choose_article(self, event: tk.Event | None = None) -> None:
        if event is None:
            selection = self.article_list.curselection()
            if not selection:
                return
            index = selection[0]
        else:
            index = self.article_list.nearest(event.y)
            bounds = self.article_list.bbox(index)
            if bounds is None or not bounds[1] <= event.y < bounds[1] + bounds[3]:
                return

        self.article_number.set(self.article_list.get(index))
        self.close_article_list()
        self.batch_entry.focus_set()

    def update_article_controls(self) -> None:
        label = self.article_number.get() or "Select article number"
        self.article_picker.configure(text=f"{label} {'▴' if self.article_list_open else '▾'}")
        self.setup_page.rowconfigure(2, weight=int(self.article_list_open))
        if self.article_list_open:
            self.batch_input.grid_remove()
            self.setup_actions.grid_remove()
            self.article_menu.grid(row=2, column=0, columnspan=3, sticky="nsew")
            return

        self.article_menu.grid_remove()
        self.setup_actions.grid()
        if self.article_number.get() in self.article_ids:
            self.batch_input.grid(row=2, column=0, columnspan=3, sticky="ew")
            self.start_button.state(["!disabled"])
        else:
            self.batch_input.grid_remove()
            self.start_button.state(["disabled"])

    def type_key(self, character: str) -> None:
        if self.batch_entry.selection_present():
            self.batch_entry.delete("sel.first", "sel.last")
        self.batch_entry.insert("insert", character if self.uppercase else character.lower())
        self.batch_entry.focus_set()

    def backspace(self) -> None:
        if self.batch_entry.selection_present():
            self.batch_entry.delete("sel.first", "sel.last")
        elif self.batch_entry.index("insert") > 0:
            self.batch_entry.delete(self.batch_entry.index("insert") - 1)
        self.batch_entry.focus_set()

    def toggle_case(self) -> None:
        self.uppercase = not self.uppercase
        for character, button in self.letter_keys:
            button.configure(text=character if self.uppercase else character.lower())
        self.case_button.configure(text="abc" if self.uppercase else "ABC")

    def start_batch(self) -> None:
        article_number = self.article_number.get()
        article_id = self.article_ids.get(article_number)
        batch_number = self.batch_number.get()
        if not article_id:
            self.notice.set("Select an elastic article number")
            return
        if not batch_number or BATCH_NUMBER_PATTERN.fullmatch(batch_number) is None:
            self.notice.set("Enter a batch number using letters and digits")
            self.batch_entry.focus_set()
            return
        if not edge_detect.USE_MM or not math.isfinite(edge_detect.MM_PER_PIXEL):
            self.notice.set("Calibrate the camera before starting a batch")
            return

        self.active_article_id = article_id
        self.active_batch_number = batch_number
        self.open_camera("batch")
        self.camera_title.set(f"Article {article_number}   ·   Batch {batch_number}")

    def unlock_calibration(self) -> None:
        try:
            password = load_calibration_password()
        except (OSError, ValueError):
            self.notice.set("Could not read the calibration password. Check qc_calibration_password.json.")
            return

        def submit(value: str) -> str | None:
            if value != password:
                return "Incorrect password"
            self.open_camera("calibration")
            return None

        self.prompt_calibration_value("Calibration Password", "Enter calibration password", "Unlock", "", submit, masked=True)

    def prompt_calibration_value(
        self, title: str, label: str, action: str, initial: str,
        submit: Callable[[str], str | None], *, masked: bool = False,
    ) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.transient(self.root)
        entered = tk.StringVar(dialog, initial)
        prompt = tk.StringVar(dialog, label)
        panel = ttk.Frame(dialog, padding=14)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, textvariable=prompt).grid(row=0, column=0, columnspan=3, pady=(0, 6))
        entry = ttk.Entry(panel, textvariable=entered, show="*" if masked else "", font=("TkDefaultFont", 16))
        entry.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(0, 6))

        def confirm(_event: tk.Event | None = None) -> None:
            error = submit(entered.get())
            if error:
                prompt.set(error)
                if masked:
                    entered.set("")
                entry.focus_set()
                return
            dialog.destroy()

        def type_key(key: str) -> None:
            if entry.selection_present():
                entry.delete("sel.first", "sel.last")
            entry.insert("insert", key)

        def backspace() -> None:
            if entry.selection_present():
                entry.delete("sel.first", "sel.last")
            elif entry.index("insert") > 0:
                entry.delete(entry.index("insert") - 1)

        for index, digit in enumerate("1234567890"):
            row, column = divmod(index, 3)
            ttk.Button(
                panel, text=digit, style="Touch.TButton", command=lambda key=digit: type_key(key),
            ).grid(row=row + 2, column=column, sticky="ew", padx=2, pady=2)
        if not masked:
            ttk.Button(panel, text=".", style="Touch.TButton", command=lambda: type_key(".")).grid(
                row=5, column=1, sticky="ew", padx=2, pady=2,
            )
        ttk.Button(
            panel, text="Backspace", style="Touch.TButton", command=backspace,
        ).grid(row=6, column=0, columnspan=3, sticky="ew", padx=2, pady=2)
        ttk.Button(panel, text=action, style="Touch.TButton", command=confirm).grid(
            row=5, column=2, sticky="ew", padx=2, pady=2,
        )
        ttk.Button(panel, text="Cancel", style="Touch.TButton", command=dialog.destroy).grid(
            row=7, column=0, columnspan=3, sticky="ew", pady=(6, 0),
        )
        dialog.bind("<Return>", confirm)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()
        entry.focus_set()
        entry.selection_range(0, tk.END)

    def edit_reference_width(self) -> None:
        self.pause_calibration()

        def submit(text: str) -> str | None:
            if not WIDTH_REFERENCE_PATTERN.fullmatch(text.strip()) or not 0 < float(text) <= 10000:
                return "Enter a positive width in mm with up to 2 decimals"
            self.reference_width = float(text)
            self.update_calibration_controls()
            return None

        self.prompt_calibration_value(
            "Reference Width", "Enter the reference width in mm", "Apply", f"{self.reference_width:.2f}", submit,
        )

    def open_camera(self, mode: str) -> None:
        self.mode = mode
        self.calibration_running = False
        self.camera_generation += 1
        self.camera_failed = False
        self.capture.begin(mode)
        self.notice.set("")
        self.live_width.set("")
        self.readings_list.delete(0, tk.END)
        self.reading_count.set("Readings (0)")
        self.camera_page.grid(row=1, column=0, sticky="nsew")
        self.setup_page.grid_remove()
        self.preview.itemconfigure(self.preview_item, image="")
        self.preview_image = None
        self.focus_button.pack_forget()
        self.calibrate_button.pack_forget()
        self.calibration_controls.grid_remove()
        self.resolution_menu.grid_remove()
        if mode == "batch":
            self.camera_status.set("Place the first tape")
            self.readings_panel.grid(row=3, column=1, sticky="nsew")
            self.save_button.state(["disabled"])
            self.save_button.pack(side="left", padx=8)
            self.camera_settings.pack_forget()
        else:
            self.readings_panel.grid_remove()
            self.save_button.pack_forget()
            self.camera_settings.pack(side="left", padx=8)
            if mode == "manual":
                self.camera_title.set("Manual live width")
                self.camera_status.set("Place tape to view the current width")
            else:
                self.camera_title.set("QC Calibration")
                self.calibration_controls.grid(row=2, column=0, columnspan=2, sticky="ew")
                self.pause_calibration()
                self.focus_button.pack(side="left", padx=8)
                self.calibrate_button.pack(side="left", padx=8)

    def update_calibration_controls(self) -> None:
        changing = self.requested_resolution != self.resolution
        self.resolution_button.configure(text=f"Resolution {resolution_label(self.requested_resolution)} ▾")
        self.resolution_button.state(["!disabled" if self.resolutions and not changing else "disabled"])
        self.reference_button.configure(text=f"Reference {self.reference_width:.2f} mm")
        for button in (self.focus_button, self.checkerboard_button, self.calibrate_button):
            button.state(["disabled" if changing else "!disabled"])
        if self.calibration_running:
            self.calibrate_button.state(["disabled"])

    def pause_calibration(self) -> None:
        self.calibration_running = False
        self.update_calibration_controls()
        self.camera_status.set("Place the reference on the center guide, then select Start Calibration")

    def toggle_resolutions(self) -> None:
        if self.resolution_menu.winfo_manager():
            self.resolution_menu.grid_remove()
            return
        self.resolution_list.delete(0, tk.END)
        self.resolution_list.insert(tk.END, *(resolution_label(size) for size in self.resolutions))
        self.resolution_menu.grid(row=1, column=0, columnspan=3, sticky="ew")
        self.resolution_list.focus_set()

    def select_resolution(self, event: tk.Event | None = None) -> None:
        choice = self.resolution_list.curselection()
        if event is not None:
            index = self.resolution_list.nearest(event.y)
            bounds = self.resolution_list.bbox(index)
            if bounds is None or not bounds[1] <= event.y < bounds[1] + bounds[3]:
                return
            choice = (index,)
        if not choice:
            return
        self.resolution_menu.grid_remove()
        self.requested_resolution = self.resolutions[choice[0]]
        self.pause_calibration()
        if self.requested_resolution != self.resolution:
            self.camera_generation += 1
            self.camera_failed = False
            self.camera_status.set("Opening the selected resolution…")

    def start_calibration(self) -> None:
        self.capture.begin("calibration")
        self.calibration_running = True
        self.camera_failed = False
        self.calibrate_button.state(["disabled"])

    def update_optics(self, **updates: Any) -> None:
        settings = loom.read_settings_json()
        settings.update(updates, use_mm=False)
        write_camera_settings(settings)
        edge_detect.USE_MM = False

    def confirm_resolution(self, resolution: tuple[int, int]) -> None:
        try:
            self.update_optics(camera_resolution=resolution, distortion_calibration=None)
        except OSError as exc:
            self.requested_resolution = self.resolution
            self.notice.set(f"Could not save resolution. {exc}")
        else:
            self.resolution = resolution
            self.distortion = None
            self.notice.set("Resolution saved. Run width calibration before measuring.")
        self.pause_calibration()

    def open_checkerboard(self) -> None:
        if self.mode != "calibration" or self.checkerboard_dialog is not None:
            return
        if edge_detect.params_window_open:
            edge_detect.close_params_window()
        self.resolution_menu.grid_remove()
        self.pause_calibration()
        self.camera_failed = False
        self.camera_generation += 1
        self.checkerboard_dialog = CheckerboardDialog(self.root, self.close_checkerboard)

    def close_checkerboard(self) -> None:
        if self.checkerboard_dialog is None:
            return
        self.checkerboard_dialog.destroy()
        self.checkerboard_dialog = None
        self.camera_generation += 1
        self.camera_failed = False

    def save_distortion(self, calibration: DistortionCalibration) -> None:
        try:
            self.update_optics(distortion_calibration=asdict(calibration))
        except OSError as exc:
            if self.checkerboard_dialog is not None:
                self.checkerboard_dialog.show_error(f"Could not save lens correction. {exc}")
            return
        self.distortion = calibration
        self.close_checkerboard()
        self.notice.set(f"Lens correction saved ({calibration.rms_error:.2f} px error). Run width calibration next.")

    def open_focus(self) -> None:
        if self.mode != "calibration" or self.focus_dialog is not None:
            return
        if edge_detect.params_window_open:
            edge_detect.close_params_window()
        self.resolution_menu.grid_remove()
        self.pause_calibration()
        self.camera_failed = False
        self.camera_generation += 1
        self.focus_dialog = FocusDialog(self.root, self.saved_lens_position, self.save_focus, self.close_focus)

    def close_focus(self) -> None:
        if self.focus_dialog is None:
            return
        self.focus_dialog.destroy()
        self.focus_dialog = None
        self.camera_generation += 1
        self.camera_failed = False
        self.pause_calibration()

    def save_focus(self) -> None:
        dialog = self.focus_dialog
        if dialog is None or dialog.preview_position is None or dialog.save_button.instate(["disabled"]):
            return
        position = dialog.preview_position
        try:
            if position != self.saved_lens_position:
                self.update_optics(lens_position=position, distortion_calibration=None)
                self.distortion = None
        except OSError as exc:
            dialog.status.set(f"Could not save focus. {exc}")
            return
        self.saved_lens_position = position
        self.close_focus()
        self.notice.set(f"Focus saved at {position:.2f} D. Select Start Calibration with the reference in place.")

    def show_setup(self) -> None:
        self.close_focus()
        self.close_checkerboard()
        if edge_detect.params_window_open:
            edge_detect.close_params_window()
        self.requested_resolution = self.resolution
        self.mode = "setup"
        self.camera_generation += 1
        self.capture.begin()
        self.camera_page.grid_remove()
        self.setup_page.grid()

    def can_discard(self) -> bool:
        return not self.capture.readings or messagebox.askyesno(
            "Discard unsaved readings?", "Leave this batch and discard its unsaved readings?", parent=self.root
        )

    def back(self) -> None:
        if self.can_discard():
            self.show_setup()

    def save_batch(self) -> None:
        if self.mode != "batch" or not self.active_article_id or not self.capture.readings:
            return
        try:
            batch_id = self.client.enqueue_batch(
                self.active_article_id, self.active_batch_number, self.capture.readings
            )
        except QCDeviceClientError as exc:
            self.notice.set(f"Could not save this batch. {exc}")
            return

        count = len(self.capture.readings)
        self.last_saved_batch = (batch_id, count)
        self.notice.set(f"{count} readings saved on this Pi. Syncing…")
        self.batch_number.set("")
        self.show_setup()
        self.update_queue_status()
        self.request_network(sync=True)

    def update_queue_status(self) -> None:
        try:
            count = self.client.pending_count()
        except QCDeviceClientError as exc:
            self.queue_status.set(str(exc))
        else:
            self.queue_status.set(f"Batches waiting to sync: {count}")

    def request_network(self, *, refresh: bool = False, sync: bool = False) -> None:
        self.refresh_requested |= refresh
        self.sync_requested |= sync
        if self.network_active or not (self.refresh_requested or self.sync_requested):
            return
        self.network_active = True
        threading.Thread(
            target=self.network_worker, args=(self.refresh_requested, self.sync_requested), daemon=True,
        ).start()
        self.refresh_requested = self.sync_requested = False

    def network_worker(self, refresh: bool, sync: bool) -> None:
        try:
            if sync:
                try:
                    self.network_events.put(("sync", self.client.sync_pending()))
                except QCDeviceClientError as exc:
                    self.network_events.put(("sync_error", str(exc)))
            if refresh:
                try:
                    self.network_events.put(("articles", self.client.refresh_articles()))
                except QCDeviceClientError as exc:
                    self.network_events.put(("articles_error", str(exc)))
        finally:
            self.network_events.put(("done", None))

    def periodic_sync(self) -> None:
        self.request_network(refresh=True, sync=True)
        self.root.after(int(loom.LOCAL_SYNC_INTERVAL_SECONDS * 1000), self.periodic_sync)

    def camera_worker(self) -> None:
        camera = None
        focus = None
        configured_resolution = None
        resolutions = None
        cached_distortion = None
        maps = None
        try:
            while (request := self.camera_requests.get()) is not None:
                try:
                    if camera is None:
                        camera = edge_detect.Picamera2()
                    if resolutions is None:
                        supported = {tuple(mode["size"]) for mode in camera.sensor_modes if "size" in mode}
                        supported.add(DEFAULT_RESOLUTION)
                        resolutions = tuple(sorted(supported, key=lambda size: (size[0] * size[1], size)))
                    if request.resolution not in resolutions:
                        raise ValueError("Select an available camera resolution.")
                    if configured_resolution != request.resolution:
                        if configured_resolution is not None:
                            camera.stop()
                        configured_resolution = None
                        focus = None
                        camera.configure(camera.create_preview_configuration(
                            main={"size": request.resolution, "format": "RGB888"},
                            controls={"FrameRate": edge_detect.FPS},
                        ))
                        camera.start()
                        configured_resolution = request.resolution
                    if focus is None:
                        focus = CameraFocus(camera)
                    if request.checkerboard is not None and request.views:
                        data = calibrate_distortion(request.resolution, request.checkerboard, request.views)
                    elif request.params is None and request.checkerboard is None:
                        data = focus.preview(request.lens_position, request.autofocus)
                    else:
                        focus.lock(request.lens_position)
                        frame = camera.capture_array()
                        if (frame.shape[1], frame.shape[0]) != request.resolution:
                            raise ValueError("The camera did not produce the selected resolution.")
                        if request.checkerboard is not None:
                            data = find_checkerboard(frame, request.checkerboard)
                        else:
                            if cached_distortion != request.distortion:
                                maps = request.distortion.maps() if request.distortion is not None else None
                                cached_distortion = request.distortion
                            if maps is not None:
                                frame = cv2.remap(frame, *maps, interpolation=cv2.INTER_LINEAR)
                            result = edge_detect.detect_parallel_edges_and_width(frame, request.params)
                            alignment = loom.get_configured_alignment_status(frame, result)
                            display = loom.draw_detection_overlay(frame, result, request.params)
                            data = MeasurementFrame(display, result, alignment, request.resolution, resolutions)
                except Exception as exc:
                    self.camera_events.put((request.generation, exc))
                else:
                    self.camera_events.put((request.generation, data))
        finally:
            if camera is not None:
                camera.stop()
                camera.close()

    def poll_events(self) -> None:
        while not self.network_events.empty():
            event, data = self.network_events.get_nowait()
            if event == "articles":
                self.show_articles(data)
            elif event == "articles_error":
                message = "Using cached article numbers" if self.article_ids else "Connect to load article numbers"
                self.article_status.set(f"{message}. {data}")
            elif event == "sync":
                self.update_queue_status()
                if self.last_saved_batch and self.last_saved_batch[0] in data.uploaded_batch_ids:
                    self.notice.set(f"{self.last_saved_batch[1]} readings synced to the web app")
                    self.last_saved_batch = None
                if data.error and data.pending_count:
                    self.queue_status.set(f"Batches saved on this Pi: {data.pending_count}. Sync will retry. {data.error}")
                    if self.last_saved_batch:
                        self.notice.set(f"{self.last_saved_batch[1]} readings saved on this Pi")
            elif event == "sync_error":
                self.queue_status.set(f"Sync will retry. {data}")
            elif event == "done":
                self.network_active = False
                self.request_network()

        if not self.camera_events.empty():
            generation, data = self.camera_events.get_nowait()
            self.camera_active = False
            if generation == self.camera_generation:
                if isinstance(data, Exception):
                    self.camera_failed = True
                    if self.focus_dialog is not None:
                        self.focus_dialog.show_error(str(data))
                    elif self.checkerboard_dialog is not None:
                        self.camera_failed = not self.checkerboard_dialog.solving
                        self.checkerboard_dialog.show_error(str(data))
                    elif self.requested_resolution != self.resolution:
                        self.requested_resolution = self.resolution
                        self.camera_failed = False
                        self.pause_calibration()
                        self.notice.set(f"Could not switch resolution. {data}")
                    else:
                        self.live_width.set("")
                        self.camera_status.set(f"Camera unavailable. {data}")
                elif isinstance(data, DistortionCalibration):
                    self.save_distortion(data)
                elif self.checkerboard_dialog is not None:
                    self.checkerboard_dialog.show_view(data)
                elif self.focus_dialog is not None:
                    self.focus_dialog.show_preview(data)
                else:
                    if self.resolutions != data.resolutions:
                        self.resolutions = data.resolutions
                        self.update_calibration_controls()
                    if self.resolution != data.resolution:
                        self.confirm_resolution(data.resolution)
                    self.show_frame(data.image, data.result, data.alignment)

        if self.mode != "setup" and not self.camera_active and not self.camera_failed:
            self.camera_active = True
            if self.checkerboard_dialog is not None:
                dialog = self.checkerboard_dialog
                views = tuple(dialog.views) if dialog.solve_requested else ()
                dialog.solve_requested = False
                self.camera_requests.put(CameraRequest(
                    self.camera_generation, self.saved_lens_position, resolution=self.resolution,
                    checkerboard=dialog.pattern(), views=views,
                ))
            elif self.focus_dialog is not None:
                self.camera_requests.put(self.focus_dialog.take_request(self.camera_generation, self.resolution))
            else:
                self.camera_requests.put(CameraRequest(
                    self.camera_generation, self.saved_lens_position, edge_detect.get_params(),
                    resolution=self.requested_resolution,
                    distortion=self.distortion if self.requested_resolution == self.resolution else None,
                ))
        self.root.after(40, self.poll_events)

    def show_frame(self, frame: np.ndarray, result: dict[str, Any], alignment: dict[str, Any]) -> None:
        if self.mode == "manual":
            status = self.capture.update_manual_display(result, alignment)
        elif self.mode == "calibration":
            status = self.camera_status.get()
            if self.calibration_running:
                status = self.capture.update_measurement_capture(dict(result, width_mm=None), alignment)
                if self.capture.calibration_width_px is not None:
                    try:
                        save_calibration(self.capture.calibration_width_px, self.reference_width)
                    except OSError as exc:
                        self.camera_failed = True
                        status = f"Could not save calibration. {exc}"
                    else:
                        self.notice.set(f"Calibration saved at {edge_detect.MM_PER_PIXEL:.6f} mm/px")
                        self.show_setup()
                        return
        else:
            existing_count = len(self.capture.readings)
            status = self.capture.update_measurement_capture(result, alignment)
            if len(self.capture.readings) > existing_count:
                count = existing_count + 1
                reading = self.capture.readings[-1]
                self.readings_list.insert(tk.END, f"{count}.  {reading['width_mm']:.2f} mm")
                self.readings_list.see(tk.END)
                self.reading_count.set(f"Readings ({count})")
                self.save_button.state(["!disabled"])

        self.camera_status.set(status)
        width, unit = self.capture.latest_width, self.capture.latest_unit
        self.live_width.set(f"{width:.2f} {unit}" if width is not None else "")
        self.preview_image = paint_preview(self.preview, self.preview_item, frame) or self.preview_image

    def close(self) -> None:
        if not self.can_discard():
            return
        if edge_detect.params_window_open:
            edge_detect.close_params_window()
        self.root.destroy()


def main() -> None:
    edge_detect.setup_external_display()
    root = tk.Tk()
    try:
        load_camera_settings()
        client = QCDeviceClient()
    except (OSError, QCDeviceClientError) as exc:
        messagebox.showerror("QC Width Tracker", str(exc), parent=root)
        root.destroy()
        raise SystemExit(1) from exc

    root.attributes("-fullscreen", True)
    root.bind("<Escape>", lambda _event: root.attributes("-fullscreen", False))
    root.bind("<F11>", lambda _event: root.attributes("-fullscreen", not root.attributes("-fullscreen")))
    edge_detect.params_root = root
    app = QCWidthApp(root, client)
    try:
        root.mainloop()
    finally:
        app.camera_requests.put(None)
        app.camera_thread.join(timeout=2)


if __name__ == "__main__":
    main()
