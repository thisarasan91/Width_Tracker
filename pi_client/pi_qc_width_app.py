"""Touchscreen QC width station for a Raspberry Pi 5 with a Picamera2 camera."""

from __future__ import annotations

import json
import math
import queue
import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

import cv2
import numpy as np

import edge_detect
import pi_width_cloud_app as loom
from qc_width_device_client import QCDeviceClient, QCDeviceClientError, measurement_timestamp_utc


BATCH_NUMBER_PATTERN = re.compile(r"[A-Za-z0-9]{0,100}")
QC_SETTINGS_FILE = "qc_edge_detect_settings.json"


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


def save_calibration(width_px: float) -> None:
    scale = loom.CALIBRATION_WIDTH_MM / width_px
    settings = loom.read_settings_json()
    settings.update(edge_detect.get_params(), use_mm=True, mm_per_pixel=scale)
    path = Path(edge_detect.get_settings_path())
    temporary_path = path.with_suffix(".tmp")
    temporary_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    temporary_path.replace(path)
    edge_detect.MM_PER_PIXEL = scale
    edge_detect.USE_MM = True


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

        self.network_events: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        self.network_active = False
        self.refresh_requested = False
        self.sync_requested = False

        self.camera_requests: queue.SimpleQueue[tuple[int, dict[str, Any]] | None] = queue.SimpleQueue()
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
            self.setup_actions, text="Calibrate", style="Touch.TButton", command=lambda: self.open_camera("calibration"),
        ).pack(side="left")

        self.camera_page = ttk.Frame(container)
        self.camera_page.columnconfigure(0, weight=1)
        self.camera_page.rowconfigure(2, weight=1)
        ttk.Label(self.camera_page, textvariable=self.camera_title, font=("TkDefaultFont", 14, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        ttk.Label(self.camera_page, textvariable=self.camera_status).grid(row=1, column=0, columnspan=2, sticky="w")
        self.preview = tk.Canvas(self.camera_page, width=1, height=1, background="#111827", highlightthickness=0)
        self.preview.grid(row=2, column=0, sticky="nsew", pady=5)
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
        camera_actions.grid(row=3, column=0, columnspan=2, sticky="ew")
        ttk.Button(camera_actions, text="Back", style="Touch.TButton", command=self.back).pack(side="left")
        self.camera_settings = ttk.Button(
            camera_actions, text="Camera settings", style="Touch.TButton", command=edge_detect.open_params_window,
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

    def open_camera(self, mode: str) -> None:
        self.mode = mode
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
        if mode == "batch":
            self.camera_status.set("Place the first tape")
            self.readings_panel.grid(row=2, column=1, sticky="nsew")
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
                self.camera_title.set(f"Calibrate with a {loom.CALIBRATION_WIDTH_MM:g} mm reference")
                self.camera_status.set("Place the reference on the center guide")

    def show_setup(self) -> None:
        if edge_detect.params_window_open:
            edge_detect.close_params_window()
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
        try:
            while (request := self.camera_requests.get()) is not None:
                generation, params = request
                try:
                    if camera is None:
                        camera = loom.init_camera()
                    frame = camera.capture_array()
                    result = edge_detect.detect_parallel_edges_and_width(frame, params)
                    alignment = loom.get_configured_alignment_status(frame, result)
                    display = loom.draw_detection_overlay(frame, result, params)
                except Exception as exc:
                    self.camera_events.put((generation, exc))
                else:
                    self.camera_events.put((generation, (display, result, alignment)))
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
                    self.live_width.set("")
                    self.camera_status.set(f"Camera unavailable. {data}")
                else:
                    self.show_frame(*data)

        if self.mode != "setup" and not self.camera_active and not self.camera_failed:
            self.camera_active = True
            self.camera_requests.put((self.camera_generation, edge_detect.get_params()))
        self.root.after(40, self.poll_events)

    def show_frame(self, frame: np.ndarray, result: dict[str, Any], alignment: dict[str, Any]) -> None:
        if self.mode == "manual":
            status = self.capture.update_manual_display(result, alignment)
        elif self.mode == "calibration":
            status = self.capture.update_measurement_capture(dict(result, width_mm=None), alignment)
            if self.capture.calibration_width_px is not None:
                try:
                    save_calibration(self.capture.calibration_width_px)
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
        preview = edge_detect.fit_to_screen(frame, self.preview.winfo_width(), self.preview.winfo_height())
        encoded, pixels = cv2.imencode(".ppm", preview)
        if encoded:
            self.preview_image = tk.PhotoImage(master=self.root, data=pixels.tobytes(), format="PPM")
            self.preview.itemconfigure(self.preview_item, image=self.preview_image)
            self.preview.coords(self.preview_item, self.preview.winfo_width() // 2, self.preview.winfo_height() // 2)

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
