from __future__ import annotations

import threading
import time
import multiprocessing as mp
import importlib.util
from pathlib import Path

import dearpygui.dearpygui as dpg
import numpy as np
from brainflow.board_shim import BoardIds, BoardShim, BrainFlowInputParams
from mne_lsl.lsl import StreamInfo, StreamInlet, StreamOutlet, resolve_streams

# --- Configuration ---
SERIAL_PORT = "/dev/ttyUSB0"  # Update for your OS (e.g., "COM3" on Windows, "/dev/cu.usbserial-*" on macOS)
BOARD_ID = BoardIds.CYTON_DAISY_BOARD.value
WINDOW_SECONDS = 5

STOP_BYTE_DEFAULT = 192  # 0xC0 (Default accelerometer mode)
STOP_BYTE_DIGITAL = 193  # 0xC1 (Standard Digital / Raw Aux mode)

# LSL Marker Configuration
PSYCHOPY_STREAM_NAME = "PsychoPy_Markers"
PSYCHOPY_PREFIX = "PSY_"
GPIO_STREAM_NAME = "GPIO_Markers"
GPIO_STREAM_TYPE = "Markers"
GPIO_STREAM_SOURCE_ID = "openbci_gpio_markers"
GPIO_DIGITAL_STREAM_NAME = "GPIO_Digital"
GPIO_DIGITAL_STREAM_SOURCE_ID = "openbci_gpio_digital"
D13_FALLING_MARKER = "keypress"
MAX_DISPLAYED_MARKERS = 50

# Indicator & Visualization Colors (RGBA)
COLOR_0_ON = (235, 75, 75, 255)      # Lit red for state 0
COLOR_0_BORDER = (255, 115, 115, 255)
COLOR_1_ON = (0, 220, 100, 255)      # Lit green for state 1
COLOR_1_BORDER = (80, 255, 150, 255)
COLOR_OFF = (45, 48, 55, 255)        # Unlit dark gray
COLOR_OFF_BORDER = (95, 100, 110, 255)
COLOR_OK = (0, 220, 100, 255)
COLOR_WARN = (245, 180, 50, 255)
COLOR_MODE = (255, 255, 255, 255)

# Fixed Pin Colors (D12 = Blue, D13 = Orange)
COLOR_D12 = (65, 165, 255, 255)
COLOR_D13 = (255, 145, 40, 255)
PIN_COLORS = {
    "D12": COLOR_D12,
    "D13": COLOR_D13,
}
PIN_LABELS = {
    "D12": "D12: Light Sensor",
    "D13": "D13: Key Press",
}


def _run_neurocube_calibration() -> None:
    """Run the standalone calibration experiment in its own GUI process."""
    calibration_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "neurocube"
        / "exps"
        / "neurocube_calibration.py"
    )
    spec = importlib.util.spec_from_file_location(
        "neurocube_calibration",
        calibration_path,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load calibration module: {calibration_path}")
    experiment = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(experiment)
    print(f"[PsychoPy] Running calibration module: {calibration_path}")
    experiment.main()


class PsychoPyExperiment:
    """Control the standalone PsychoPy calibration process."""

    def __init__(self) -> None:
        self._process: mp.Process | None = None

    @property
    def enabled(self) -> bool:
        return self._process is not None and self._process.exitcode is None

    def open(self) -> None:
        if self.enabled:
            return
        context = mp.get_context("spawn")
        self._process = context.Process(
            target=_run_neurocube_calibration,
            daemon=True,
        )
        self._process.start()

    def close(self) -> None:
        if self._process is None:
            return
        if self._process.is_alive():
            self._process.terminate()
            self._process.join()
        self._process = None

    def toggle(self) -> None:
        if self.enabled:
            self.close()
        else:
            self.open()


class PsychoPyLSLInlet:
    """Non-blocking LSL inlet wrapper that auto-connects to PsychoPy_Markers."""

    def __init__(self, stream_name: str) -> None:
        self.stream_name = stream_name
        self._inlet: StreamInlet | None = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._connect_loop, daemon=True)
        self._thread.start()

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._inlet is not None

    def _connect_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.connected:
                self._stop_event.wait(0.5)
                continue
            try:
                streams = resolve_streams(timeout=1.0, name=self.stream_name)
                if streams:
                    inlet = StreamInlet(streams[0])
                    inlet.open_stream(timeout=2.0)
                    with self._lock:
                        self._inlet = inlet
                    print(f"[LSL] Connected to '{self.stream_name}'.")
            except Exception as exc:
                print(f"[LSL] Waiting for '{self.stream_name}' ({exc})...")
                self._stop_event.wait(0.5)

    def pull_markers(self) -> list[str]:
        """Drain all currently available string markers without blocking."""
        markers: list[str] = []
        with self._lock:
            inlet = self._inlet
        if inlet is None:
            return markers

        while True:
            try:
                sample, timestamp = inlet.pull_sample(timeout=0.0)
            except Exception as exc:
                print(f"[LSL] Lost connection to '{self.stream_name}' ({exc}); reconnecting...")
                with self._lock:
                    self._inlet = None
                break

            if not timestamp or sample is None or len(sample) == 0:
                break

            raw_value = str(sample[0]).strip()
            if raw_value:
                markers.append(raw_value)

        return markers

    def close(self) -> None:
        self._stop_event.set()
        with self._lock:
            inlet = self._inlet
            self._inlet = None
        if inlet is not None:
            try:
                inlet.close_stream()
            except Exception:
                pass


def create_gpio_marker_outlet() -> StreamOutlet:
    """Create an LSL outlet publishing actual hardware GPIO falling-edge markers."""
    info = StreamInfo(
        name=GPIO_STREAM_NAME,
        stype=GPIO_STREAM_TYPE,
        n_channels=1,
        sfreq=0.0,
        dtype="string",
        source_id=GPIO_STREAM_SOURCE_ID,
    )
    return StreamOutlet(info)


def create_gpio_digital_outlet(sampling_rate: int) -> StreamOutlet:
    """Create an LSL outlet publishing the live D12 and D13 digital states."""
    info = StreamInfo(
        name=GPIO_DIGITAL_STREAM_NAME,
        stype="GPIO",
        n_channels=2,
        sfreq=sampling_rate,
        dtype="float32",
        source_id=GPIO_DIGITAL_STREAM_SOURCE_ID,
    )
    return StreamOutlet(info)


def create_line_series_theme(color: tuple[int, int, int, int]) -> int:
    """Create a Dear PyGui plot theme that locks a line series to a fixed RGBA color."""
    with dpg.theme() as theme_id:
        with dpg.theme_component(dpg.mvLineSeries):
            dpg.add_theme_color(dpg.mvPlotCol_Line, color, category=dpg.mvThemeCat_Plots)
    return theme_id


def strip_psychopy_prefix(marker: str) -> str:
    """Remove a leading 'PSY_' prefix (case-insensitive) for GPIO marker differentiation."""
    prefix_len = len(PSYCHOPY_PREFIX)
    if marker[:prefix_len].upper() == PSYCHOPY_PREFIX:
        stripped = marker[prefix_len:]
        return stripped if stripped else "D12"
    return marker


def append_marker(tag: str, message: str, marker_logs: dict[str, list[str]]) -> None:
    """Prepend the latest marker to the top of the log and autoscroll to the top."""
    log = marker_logs[tag]
    log.insert(0, message)
    if len(log) > MAX_DISPLAYED_MARKERS:
        del log[MAX_DISPLAYED_MARKERS:]

    dpg.delete_item(tag, children_only=True)
    for idx, entry in enumerate(log):
        dpg.add_selectable(
            label=entry,
            default_value=(idx == 0),
            parent=tag,
        )
    dpg.set_y_scroll(tag, 0.0)


def add_marker_line(
    edge_sample_idx: int,
    initial_x: float,
    marker_value: str,
    color: tuple[int, int, int, int],
    marker_lines: list[tuple[int, int, int]],
) -> None:
    """Add a labeled moving vertical marker line to the scrolling digital plot."""
    line_id = dpg.add_drag_line(
        label="",
        default_value=initial_x,
        color=color,
        vertical=True,
        parent="digital_plot",
    )
    annotation_id = dpg.add_plot_annotation(
        label=marker_value,
        default_value=(initial_x, 2.65),
        offset=(8, 0),
        color=color,
        clamped=False,
        parent="digital_plot",
    )
    marker_lines.append((edge_sample_idx, line_id, annotation_id))


def update_marker_lines(
    latest_sample_idx: int,
    sampling_rate: int,
    marker_lines: list[tuple[int, int, int]],
) -> None:
    """Scroll marker lines with the digital plot and delete lines outside the window."""
    active_lines: list[tuple[int, int, int]] = []
    for edge_sample_idx, line_id, annotation_id in marker_lines:
        relative_time = (edge_sample_idx - latest_sample_idx) / sampling_rate
        if relative_time < -WINDOW_SECONDS:
            for item_id in (line_id, annotation_id):
                if dpg.does_item_exist(item_id):
                    dpg.delete_item(item_id)
            continue

        if dpg.does_item_exist(line_id):
            dpg.set_value(line_id, relative_time)
            dpg.set_value(annotation_id, [relative_time, 2.65])
            active_lines.append((edge_sample_idx, line_id, annotation_id))

    marker_lines[:] = active_lines


def clear_marker_lines(marker_lines: list[tuple[int, int, int]]) -> None:
    """Remove all active vertical marker lines and annotations from the plot."""
    for _, line_id, annotation_id in marker_lines:
        for item_id in (line_id, annotation_id):
            if dpg.does_item_exist(item_id):
                dpg.delete_item(item_id)
    marker_lines.clear()


def update_pin_indicator(pin: str, state: int | None) -> None:
    """Toggle the dual 0 and 1 LED indicators (or turn both off when Digital Read is disabled)."""
    if state is None:
        dpg.configure_item(f"{pin}_led_0", fill=COLOR_OFF, color=COLOR_OFF_BORDER)
        dpg.configure_item(f"{pin}_led_1", fill=COLOR_OFF, color=COLOR_OFF_BORDER)
    elif state == 1:
        dpg.configure_item(f"{pin}_led_1", fill=COLOR_1_ON, color=COLOR_1_BORDER)
        dpg.configure_item(f"{pin}_led_0", fill=COLOR_OFF, color=COLOR_OFF_BORDER)
    else:
        dpg.configure_item(f"{pin}_led_0", fill=COLOR_0_ON, color=COLOR_0_BORDER)
        dpg.configure_item(f"{pin}_led_1", fill=COLOR_OFF, color=COLOR_OFF_BORDER)


def send_cyton_cmd(board: BoardShim, cmd: str) -> str:
    """Send a Cyton command safely even if leftover binary bytes sit in the RX buffer."""
    try:
        return board.config_board(cmd)
    except UnicodeDecodeError:
        return f"<sent {cmd!r} (flushed residual binary bytes)>"


def cycle_digital_mode(board: BoardShim, settle_s: float = 0.25) -> None:
    """Force a clean /0 -> /3 transition while the stream is stopped."""
    resp_off = send_cyton_cmd(board, "/0")
    time.sleep(settle_s)
    resp_on = send_cyton_cmd(board, "/3")
    time.sleep(settle_s)
    print(f"[Cyton] /0 -> {resp_off!r} | /3 -> {resp_on!r}")


def verify_digital_stream(board: BoardShim, stop_byte_ch: int, timeout_s: float = 1.5) -> tuple[bool, int | None]:
    """Wait briefly for streaming packets and verify stop byte == 193 (0xC1)."""
    deadline = time.time() + timeout_s
    last_seen = None
    while time.time() < deadline:
        sample = board.get_current_board_data(10)
        if sample.shape[1] > 0:
            last_seen = int(round(sample[stop_byte_ch, -1]))
            if last_seen == STOP_BYTE_DIGITAL:
                return True, last_seen
        time.sleep(0.05)
    return False, last_seen


def main() -> None:
    # 1. Initialize BrainFlow & LSL
    params = BrainFlowInputParams()
    params.serial_port = SERIAL_PORT

    board = BoardShim(BOARD_ID, params)
    sampling_rate = BoardShim.get_sampling_rate(BOARD_ID)
    other_channels = BoardShim.get_other_channels(BOARD_ID)
    buffer_size = sampling_rate * WINDOW_SECONDS

    # other_channels has 7 rows on Cyton (rows 12..18):
    # [0] = Stop byte (193 / 0xC1 in digital mode), [1..6] = 6 raw aux bytes
    stop_byte_ch = other_channels[0]
    digital_pins = {
        "D12": other_channels[2],
        "D13": other_channels[3],
    }
    digital_channel_indices = [stop_byte_ch, *other_channels[1:]]
    digital_rows = {
        channel_index: row_index
        for row_index, channel_index in enumerate(digital_channel_indices)
    }

    digital_mode_requested = {"enabled": True}
    dpg_created = False
    streaming = False

    # Rolling buffer & GPIO marker tracking state
    rolling_data: np.ndarray | None = None
    total_samples = 0
    prev_pin_bits: dict[str, int | None] = {pin: None for pin in digital_pins}
    marker_lines: list[tuple[int, int, int]] = []
    marker_logs: dict[str, list[str]] = {
        "psychopy_markers": [],
        "gpio_markers": [],
    }
    latest_psychopy_marker: str | None = None

    psychopy_inlet = PsychoPyLSLInlet(PSYCHOPY_STREAM_NAME)
    gpio_outlet = create_gpio_marker_outlet()
    gpio_digital_outlet = create_gpio_digital_outlet(sampling_rate)
    psychopy_experiment = PsychoPyExperiment()

    def safe_reconfigure(config_fn) -> None:
        """Stop stream cleanly, flush buffers, send command, and restart stream."""
        nonlocal streaming, rolling_data
        if streaming:
            board.stop_stream()
            streaming = False
            time.sleep(0.2)
            board.get_board_data()  # Drain BrainFlow's internal buffer
        rolling_data = None
        for pin in prev_pin_bits:
            prev_pin_bits[pin] = None
        if dpg_created:
            clear_marker_lines(marker_lines)
        config_fn()
        board.start_stream()
        streaming = True

    try:
        board.prepare_session()
        time.sleep(0.4)

        # Configure before streaming starts
        cycle_digital_mode(board, settle_s=0.25)

        board.start_stream()
        streaming = True

        ok, seen_byte = verify_digital_stream(board, stop_byte_ch, timeout_s=1.5)
        if not ok:
            print(f"[Cyton] Expected stop byte 193 (0xC1), saw {seen_byte}; stopping stream to retry /0 -> /3...")
            safe_reconfigure(lambda: cycle_digital_mode(board, settle_s=0.3))
            ok, seen_byte = verify_digital_stream(board, stop_byte_ch, timeout_s=1.5)
            if not ok:
                print(f"[Cyton] Warning: Stop byte is {seen_byte} instead of 193 (0xC1).")

        # Drain startup verification packets so the live loop starts clean
        board.get_board_data()

        # --- Dear PyGui Button Callbacks ---
        def toggle_digital_read_cb() -> None:
            if digital_mode_requested["enabled"]:
                safe_reconfigure(lambda: send_cyton_cmd(board, "/0"))
                digital_mode_requested["enabled"] = False
                dpg.configure_item("toggle_dig_btn", label="Turn Digital Read ON (/3)")
            else:
                safe_reconfigure(lambda: send_cyton_cmd(board, "/3"))
                digital_mode_requested["enabled"] = True
                dpg.configure_item("toggle_dig_btn", label="Turn Digital Read OFF (/0)")

        def cycle_digital_read_cb() -> None:
            safe_reconfigure(lambda: cycle_digital_mode(board, settle_s=0.25))
            digital_mode_requested["enabled"] = True
            dpg.configure_item("toggle_dig_btn", label="Turn Digital Read OFF (/0)")

        def toggle_psychopy_cb() -> None:
            psychopy_experiment.toggle()
            dpg.configure_item(
                "toggle_psychopy_btn",
                label=(
                    "Stop Calibration"
                    if psychopy_experiment.enabled
                    else "Start Calibration"
                ),
            )

        # 2. Setup Dear PyGui
        dpg.create_context()
        dpg_created = True
        dpg.create_viewport(
            title="OpenBCI Cyton - Digital (D12 / D13) & LSL Markers",
            width=1280,
            height=960,
        )

        x_init = np.linspace(-WINDOW_SECONDS, 0, buffer_size).tolist()
        y_init = np.zeros(buffer_size).tolist()

        pin_themes = {
            pin: create_line_series_theme(PIN_COLORS[pin])
            for pin in digital_pins
        }
        with dpg.font_registry():
            mode_font = dpg.add_font(
                str(Path(__file__).resolve().parents[1] / "resource" / "ProggyClean.ttf"),
                20,
            )

        with dpg.window(label="Cyton Monitor", tag="PrimaryWindow"):
            # Top control row
            with dpg.group(horizontal=True):
                dpg.add_button(
                    label="Turn Digital Read OFF (/0)",
                    tag="toggle_dig_btn",
                    callback=toggle_digital_read_cb,
                    width=205,
                    height=32,
                )
                dpg.add_button(
                    label="Cycle /0 -> /3",
                    tag="cycle_dig_btn",
                    callback=cycle_digital_read_cb,
                    width=140,
                    height=32,
                )
                dpg.add_button(
                    label="Stop Calibration",
                    tag="toggle_psychopy_btn",
                    callback=toggle_psychopy_cb,
                    width=175,
                    height=32,
                )

            with dpg.child_window(
                tag="mode_status_box",
                width=360,
                height=52,
                border=True,
                no_scrollbar=True,
            ):
                dpg.add_text("Mode: waiting...", tag="mode_status_text", color=COLOR_MODE)
                dpg.bind_item_font("mode_status_text", mode_font)

            # Digital input indicators
            with dpg.group(horizontal=True):
                dpg.add_text("Digital Inputs:")
                dpg.add_spacer(width=10)
                for pin in digital_pins:
                    dpg.add_text(f"{pin}:", color=PIN_COLORS[pin])
                    with dpg.drawlist(width=115, height=28):
                        dpg.draw_circle(
                            center=(14, 14),
                            radius=8,
                            color=COLOR_OFF_BORDER,
                            fill=COLOR_OFF,
                            tag=f"{pin}_led_0",
                        )
                        dpg.draw_text(pos=(27, 6), text="0", size=16, color=(230, 230, 230, 255))
                        dpg.draw_circle(
                            center=(66, 14),
                            radius=8,
                            color=COLOR_OFF_BORDER,
                            fill=COLOR_OFF,
                            tag=f"{pin}_led_1",
                        )
                        dpg.draw_text(pos=(79, 6), text="1", size=16, color=(230, 230, 230, 255))
                    dpg.add_spacer(width=15)

            # Live diagnostic status
            with dpg.group(horizontal=True):
                dpg.add_text("other_channels[1..6]: -", tag="raw_aux_text")

            dpg.add_text(
                f"LSL Inlet: searching for '{PSYCHOPY_STREAM_NAME}'... | LSL Outlet: '{GPIO_STREAM_NAME}'",
                tag="lsl_status_text",
                color=COLOR_WARN,
            )

            dpg.add_separator()

            # Digital pins plot (D12 Blue, D13 Orange, with moving marker lines)
            with dpg.plot(
                label="",
                height=250,
                width=-1,
                tag="digital_plot",
            ):
                dpg.add_plot_legend()
                dpg.add_plot_axis(dpg.mvXAxis, label="Time (s)", tag="dig_x_axis")
                dpg.set_axis_limits("dig_x_axis", -WINDOW_SECONDS, 0)

                with dpg.plot_axis(dpg.mvYAxis, label="State (0 / 1)", tag="dig_y_axis"):
                    dpg.set_axis_limits("dig_y_axis", -0.3, 2.8)
                    dpg.set_axis_ticks(
                        "dig_y_axis",
                        (
                            ("D12: 0", 0.0),
                            ("D12: 1", 1.0),
                            ("D13: 0", 1.5),
                            ("D13: 1", 2.5),
                        ),
                    )
                    for pin in digital_pins:
                        series_tag = f"dig_series_{pin}"
                        dpg.add_line_series(
                            x_init,
                            y_init,
                            label=PIN_LABELS[pin],
                            tag=series_tag,
                        )
                        dpg.bind_item_theme(series_tag, pin_themes[pin])

            dpg.add_separator()

            # Bottom Logging Mechanism (Newest at Top + Autoscroll to Top)
            with dpg.table(
                header_row=False,
                resizable=False,
                policy=dpg.mvTable_SizingStretchSame,
                borders_innerV=False,
                borders_outerV=False,
                borders_innerH=False,
                borders_outerH=False,
            ):
                dpg.add_table_column()
                dpg.add_table_column()
                with dpg.table_row():
                    with dpg.child_window(width=-1, height=220, border=True):
                        dpg.add_text("PsychoPy markers (LSL Inlet)", color=(255, 215, 0))
                        dpg.add_text(f"Stream: {PSYCHOPY_STREAM_NAME} (latest at top, logged as-is)")
                        dpg.add_separator()
                        dpg.add_child_window(
                            tag="psychopy_markers",
                            width=-1,
                            height=-1,
                            border=False,
                            horizontal_scrollbar=True,
                        )
                    with dpg.child_window(width=-1, height=220, border=True):
                        dpg.add_text("GPIO D12 / D13 markers (LSL Outlet)", color=(255, 120, 120))
                        dpg.add_text(
                            f"Stream: {GPIO_STREAM_NAME} | D12 (Blue) -> no '{PSYCHOPY_PREFIX}' | D13 (Orange) -> {D13_FALLING_MARKER}"
                        )
                        dpg.add_separator()
                        dpg.add_child_window(
                            tag="gpio_markers",
                            width=-1,
                            height=-1,
                            border=False,
                            horizontal_scrollbar=True,
                        )

        dpg.setup_dearpygui()
        dpg.show_viewport()
        dpg.set_primary_window("PrimaryWindow", True)
        psychopy_experiment.open()

        # Sentinel value distinct from None, 0, and 1 so initial LED update always runs
        last_pin_states: dict[str, object] = {pin: "UNSET" for pin in digital_pins}
        last_lsl_connected: bool | None = None
        started_at = time.monotonic()

        # 3. Main Render & Data Loop
        while dpg.is_dearpygui_running():
            elapsed = time.monotonic() - started_at

            # --- Update LSL Connection Status ---
            lsl_connected = psychopy_inlet.connected
            if lsl_connected != last_lsl_connected:
                if lsl_connected:
                    dpg.configure_item(
                        "lsl_status_text",
                        default_value=f"LSL Inlet: connected to '{PSYCHOPY_STREAM_NAME}' | LSL Outlet: '{GPIO_STREAM_NAME}'",
                        color=COLOR_OK,
                    )
                else:
                    dpg.configure_item(
                        "lsl_status_text",
                        default_value=f"LSL Inlet: searching for '{PSYCHOPY_STREAM_NAME}'... | LSL Outlet: '{GPIO_STREAM_NAME}'",
                        color=COLOR_WARN,
                    )
                last_lsl_connected = lsl_connected

            # --- Pull Incoming PsychoPy Markers from LSL (always log as-is & update latest) ---
            for psy_marker in psychopy_inlet.pull_markers():
                latest_psychopy_marker = psy_marker
                message = f"{elapsed:8.3f}s  PSY -> {psy_marker}"
                append_marker("psychopy_markers", message, marker_logs)
                print(message)

            # --- Drain Newly Arrived BrainFlow Samples ---
            new_data = board.get_board_data()
            n_new = new_data.shape[1]

            if n_new > 0:
                prev_total_samples = total_samples
                total_samples += n_new
                latest_sample_idx = total_samples - 1

                # Detect hardware falling edges (HIGH -> LOW) sample-by-sample
                new_is_digital = np.round(new_data[stop_byte_ch]).astype(np.int32) == STOP_BYTE_DIGITAL
                for k in range(n_new):
                    if new_is_digital[k]:
                        gpio_digital_outlet.push_sample(
                            [
                                float(new_data[digital_pins["D12"], k] > 0.5),
                                float(new_data[digital_pins["D13"], k] > 0.5),
                            ]
                        )
                    else:
                        gpio_digital_outlet.push_sample([0.0, 0.0])

                for k in range(n_new):
                    if not new_is_digital[k]:
                        for pin in prev_pin_bits:
                            prev_pin_bits[pin] = None
                        continue

                    edge_sample_idx = prev_total_samples + k
                    for pin, ch_idx in digital_pins.items():
                        curr_bit = int(new_data[ch_idx, k] > 0.5)
                        if prev_pin_bits[pin] == 1 and curr_bit == 0:
                            if pin == "D12":
                                gpio_marker = (
                                    strip_psychopy_prefix(latest_psychopy_marker)
                                    if latest_psychopy_marker is not None
                                    else "D12"
                                )
                            else:
                                gpio_marker = D13_FALLING_MARKER

                            gpio_outlet.push_sample([gpio_marker])
                            message = f"{elapsed:8.3f}s  {pin} -> {gpio_marker}"
                            append_marker("gpio_markers", message, marker_logs)
                            initial_x = (edge_sample_idx - latest_sample_idx) / sampling_rate
                            add_marker_line(
                                edge_sample_idx=edge_sample_idx,
                                initial_x=initial_x,
                                marker_value=gpio_marker,
                                color=PIN_COLORS[pin],
                                marker_lines=marker_lines,
                            )
                            print(message)

                        prev_pin_bits[pin] = curr_bit

                # Retain only the stop byte and auxiliary channels needed for digital state.
                digital_packet_data = new_data[digital_channel_indices, :]
                if rolling_data is None:
                    rolling_data = digital_packet_data[:, -buffer_size:]
                else:
                    rolling_data = np.concatenate(
                        (rolling_data, digital_packet_data),
                        axis=1,
                    )[:, -buffer_size:]

                data = rolling_data
                num_samples = data.shape[1]
                current_x = ((np.arange(num_samples, dtype=np.float64) - (num_samples - 1)) / sampling_rate).tolist()

                # Per-sample mask: True only for packets captured in Digital Mode (193 / 0xC1)
                is_digital_mask = (
                    np.round(data[digital_rows[stop_byte_ch]]).astype(np.int32)
                    == STOP_BYTE_DIGITAL
                )
                latest_is_digital = bool(is_digital_mask[-1])
                stop_byte = int(round(data[digital_rows[stop_byte_ch], -1]))

                if latest_is_digital:
                    dpg.configure_item(
                        "mode_status_text",
                        default_value=f"Mode: DIGITAL ({stop_byte} / 0xC1)",
                        color=COLOR_MODE,
                    )
                    raw_aux = [
                        int(round(data[digital_rows[other_channels[idx]], -1]))
                        for idx in range(1, len(other_channels))
                    ]
                    dpg.set_value("raw_aux_text", f"other_channels[1..6]: {raw_aux}")
                else:
                    dpg.configure_item(
                        "mode_status_text",
                        default_value=f"Mode: OFF / ACCEL ({stop_byte} / 0x{stop_byte:02X})",
                        color=COLOR_MODE,
                    )
                    dpg.set_value("raw_aux_text", "other_channels[1..6]: [paused - accel mode]")

                # --- Update Digital Channels (D12 & D13) and Indicators ---
                for i, (pin, ch_idx) in enumerate(digital_pins.items()):
                    raw_bits = (data[digital_rows[ch_idx]] > 0.5).astype(np.int32)
                    # Force 0 for any non-digital packets so accelerometer bytes never plot as spikes
                    pin_values = np.where(is_digital_mask, raw_bits, 0)
                    latest_val = int(pin_values[-1]) if latest_is_digital else None

                    if latest_val != last_pin_states[pin]:
                        update_pin_indicator(pin, latest_val)
                        last_pin_states[pin] = latest_val

                    y_dig = (pin_values.astype(np.float64) + i * 1.5).tolist()
                    dpg.set_value(f"dig_series_{pin}", [current_x, y_dig])

                # --- Move Vertical Marker Lines with the Rolling Window ---
                update_marker_lines(latest_sample_idx, sampling_rate, marker_lines)

            dpg.render_dearpygui_frame()

    finally:
        # 4. Clean Shutdown
        psychopy_inlet.close()
        psychopy_experiment.close()
        if streaming:
            try:
                board.stop_stream()
            except Exception:
                pass
        try:
            if board.is_prepared():
                board.release_session()
        except Exception:
            pass
        if dpg_created:
            dpg.destroy_context()


if __name__ == "__main__":
    main()