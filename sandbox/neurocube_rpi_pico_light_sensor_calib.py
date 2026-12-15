from machine import Pin, ADC
import utime
import sys
import uselect

# --- Pin Configurations ---
sensor = ADC(26)                              # DFR0026 analog signal on GP26 (ADC0)
ch1 = Pin(15, Pin.OUT, value=0)               # GP15 -> PC817 Ch 1 -> Cyton D12 (Light)
ch2 = Pin(14, Pin.OUT, value=0)               # GP14 -> PC817 Ch 2 -> Cyton D13 (Switch)
switch = Pin(16, Pin.IN, Pin.PULL_UP)         # GP16 <-> Key Switch <-> GND (Pressed = 0)

try:
    led = Pin("LED", Pin.OUT)
except TypeError:
    led = Pin(25, Pin.OUT)

# --- Non-blocking USB Serial Poller ---
serial_poll = uselect.poll()
serial_poll.register(sys.stdin, uselect.POLLIN)

# --- Contrast, Calibration & Trigger Parameters ---
TARGET_FLASHES = 5            # Auto-switch to Normal Mode after 5 high-contrast flashes
MIN_CALIB_SPAN = 4000         # Minimum White - Black ADC gap required to calibrate (0-65535)
CAL_DEBOUNCE_MS = 40          # Filters monitor PWM flicker during calibration
SWITCH_DEBOUNCE_MS = 150      # Filters mechanical key switch bounce
TRIGGER_PULSE_US = 150000     # 150 ms pulse (~37 samples at Cyton 250 Hz)
LOCKOUT_US = 200000           # 200 ms lockout (must exceed TRIGGER_PULSE_US)


def startup_pulse_test():
    """Pulses GP15 (D12) and GP14 (D13) once at boot to verify PC817 + Cyton wiring."""
    print("\n[BOOT] Self-test: Pulsing GP15 (D12) and GP14 (D13) HIGH for 1s...")
    print(f"[BOOT] GP16 Switch idle state = {switch.value()} (1 = unpressed)")
    ch1.value(1)
    ch2.value(1)
    led.value(1)
    utime.sleep_ms(1000)
    ch1.value(0)
    ch2.value(0)
    led.value(0)
    utime.sleep_ms(300)


def check_key_switch(now_ms, last_sw_ms, last_sw_state):
    """Returns (pressed_event, new_last_sw_ms, new_last_sw_state) for GP16."""
    sw_now = switch.value()
    pressed = False
    if sw_now == 0 and last_sw_state == 1:
        if utime.ticks_diff(now_ms, last_sw_ms) > SWITCH_DEBOUNCE_MS:
            pressed = True
            last_sw_ms = now_ms
    return pressed, last_sw_ms, sw_now


def run_calibration():
    """Tracks min/max light levels and refuses to calibrate until contrast >= MIN_CALIB_SPAN."""
    ch1.value(0)
    ch2.value(0)

    min_val = 65535
    max_val = 0
    flash_count = 0
    cal_is_white = False

    now_ms = utime.ticks_ms()
    last_edge_ms = now_ms
    last_blink_ms = now_ms
    last_print_ms = now_ms

    last_sw_ms = now_ms
    last_sw_state = switch.value()
    ch2_active = False
    last_ch2_us = 0

    print(
        f"\n[MODE] CALIBRATION: Needs Span >= {MIN_CALIB_SPAN} and "
        f"{TARGET_FLASHES} flashes..."
    )

    while True:
        now_ms = utime.ticks_ms()
        now_us = utime.ticks_us()
        reading = sensor.read_u16()

        # 1. Key switch still triggers GP14 -> Cyton D13 during calibration
        pressed, last_sw_ms, last_sw_state = check_key_switch(now_ms, last_sw_ms, last_sw_state)
        if pressed:
            ch2.value(1)
            ch2_active = True
            last_ch2_us = now_us
            print(f"[SWITCH] GP14 HIGH -> Cyton D13 LOW ({now_us} us)")

        if ch2_active and utime.ticks_diff(now_us, last_ch2_us) >= TRIGGER_PULSE_US:
            ch2.value(0)
            ch2_active = False

        # 2. Track darkest and brightest ADC readings
        if reading < min_val:
            min_val = reading
        if reading > max_val:
            max_val = reading

        span = max_val - min_val

        # 3. Only count flashes if contrast exceeds MIN_CALIB_SPAN
        if span >= MIN_CALIB_SPAN:
            mid = (min_val + max_val) >> 1
            margin = (span * 20) // 100   # 20% hysteresis band prevents noise triggers

            # Rising edge: High-contrast white flash started
            if not cal_is_white and reading > (mid + margin):
                if utime.ticks_diff(now_ms, last_edge_ms) > CAL_DEBOUNCE_MS:
                    cal_is_white = True
                    last_edge_ms = now_ms

            # Falling edge: Returned to black -> 1 valid flash counted
            elif cal_is_white and reading < (mid - margin):
                if utime.ticks_diff(now_ms, last_edge_ms) > CAL_DEBOUNCE_MS:
                    cal_is_white = False
                    last_edge_ms = now_ms
                    flash_count += 1
                    print(
                        f"Calibrating... Flash {flash_count}/{TARGET_FLASHES} | "
                        f"Min={min_val} | Max={max_val} | Span={span}"
                    )

                    if flash_count >= TARGET_FLASHES:
                        ch2.value(0)
                        high_thresh = mid + margin
                        low_thresh = mid - margin
                        print(
                            f"\n[MODE] NORMAL | Black={min_val}, White={max_val}, "
                            f"LowThresh={low_thresh}, HighThresh={high_thresh}"
                        )
                        return high_thresh, low_thresh
        else:
            # Reset any partial flash state if contrast is insufficient
            flash_count = 0
            cal_is_white = False

        # Print live contrast status every 500 ms
        if utime.ticks_diff(now_ms, last_print_ms) > 500:
            if span < MIN_CALIB_SPAN:
                print(
                    f"[CAL] Low contrast (Span={span} < {MIN_CALIB_SPAN}) | "
                    f"ADC={reading} | Min={min_val} | Max={max_val}"
                )
            else:
                print(
                    f"[CAL] Contrast OK (Span={span}) | Flashes={flash_count}/{TARGET_FLASHES} | "
                    f"ADC={reading}"
                )
            last_print_ms = now_ms

        if utime.ticks_diff(now_ms, last_blink_ms) > 250:
            led.toggle()
            last_blink_ms = now_ms

        # Serial commands: 'c' resets calibration, 'n' forces Normal Mode ONLY if contrast is high enough
        if serial_poll.poll(0):
            cmd = sys.stdin.read(1).lower()
            if cmd == 'c':
                min_val = 65535
                max_val = 0
                flash_count = 0
                cal_is_white = False
                print(f"\n[MODE] CALIBRATION: Reset — waiting for Span >= {MIN_CALIB_SPAN}...")
            elif cmd == 'n':
                if span >= MIN_CALIB_SPAN:
                    ch2.value(0)
                    mid = (min_val + max_val) >> 1
                    margin = (span * 20) // 100
                    high_thresh = mid + margin
                    low_thresh = mid - margin
                    print(
                        f"\n[MODE] NORMAL | Black={min_val}, White={max_val}, "
                        f"LowThresh={low_thresh}, HighThresh={high_thresh}"
                    )
                    return high_thresh, low_thresh
                else:
                    print(
                        f"[WARN] Contrast too low (Span={span} < {MIN_CALIB_SPAN}). "
                        "Refusing to enter Normal Mode."
                    )

        utime.sleep_us(200)


def run_normal(high_thresh, low_thresh):
    """Normal Mode: GP15 (D12) on white flash, GP14 (D13) on GP16 key switch."""
    ch1.value(0)
    ch2.value(0)
    led.value(0)

    is_white = False
    ch1_active = False
    ch2_active = False

    now_us = utime.ticks_us()
    last_trigger_us = utime.ticks_add(now_us, -LOCKOUT_US)
    last_ch2_us = last_trigger_us

    last_sw_ms = utime.ticks_ms()
    last_sw_state = switch.value()
    poll_divider = 0

    while True:
        reading = sensor.read_u16()
        now_us = utime.ticks_us()

        # 1. Light Sensor Rising Edge -> Pulse GP15 (ch1 -> Cyton D12)
        if not is_white and reading > high_thresh:
            if utime.ticks_diff(now_us, last_trigger_us) > LOCKOUT_US:
                ch1.value(1)
                led.value(1)
                is_white = True
                ch1_active = True
                last_trigger_us = now_us
                print(f"TRIGGER,{now_us},{reading}")

        # 2. Key Switch Press -> Pulse GP14 (ch2 -> Cyton D13)
        pressed, last_sw_ms, last_sw_state = check_key_switch(
            utime.ticks_ms(), last_sw_ms, last_sw_state
        )
        if pressed:
            ch2.value(1)
            ch2_active = True
            last_ch2_us = now_us
            print(f"SWITCH,{now_us}")

        # 3. End 150 ms TTL pulses independently
        if ch1_active and utime.ticks_diff(now_us, last_trigger_us) >= TRIGGER_PULSE_US:
            ch1.value(0)
            led.value(0)
            ch1_active = False

        if ch2_active and utime.ticks_diff(now_us, last_ch2_us) >= TRIGGER_PULSE_US:
            ch2.value(0)
            ch2_active = False

        # 4. Light Sensor Falling Edge -> Re-arm
        if is_white and reading < low_thresh:
            is_white = False

        # 5. Check serial ('c') every 256 loops
        poll_divider = (poll_divider + 1) & 0xFF
        if poll_divider == 0 and serial_poll.poll(0):
            if sys.stdin.read(1).lower() == 'c':
                ch1.value(0)
                ch2.value(0)
                led.value(0)
                return


# --- Run ---
startup_pulse_test()
while True:
    high_th, low_th = run_calibration()
    run_normal(high_th, low_th)