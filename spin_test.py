#!/usr/bin/env python

"""
A module to run a reaction-wheel spin test: reads the torque sensor and
records camera video while asking the busOBC to spin the wheel one way,
then the other.

Unlike main_loop.py, this script never talks to the local DCE/maxon
hardware directly - it never calls dce_control.py. Every wheel command
instead goes through daemond -> "network" -> RS-422 to the busOBC as an
ADCS Pointing Request (ICD RevB Section 5.6), the same path PiDaemon's
TODO.md calls out as the "send to OBC" motor mode. The busOBC is the only
thing allowed to actually drive the wheel once it grants DCE authority
(ICD Section 4.6); this script requests that authority, holds it for the
duration of the test, and relinquishes it at the end, but - since nothing
forwards OBC->payOBC traffic to a process registered under any name other
than "payload_app" (see Network/src/main.c's forward_to_app()) - it can
never observe the grant/ACK itself. AUTHORITY_SETTLE_S is a best-effort
wait in place of that confirmation.

Attributes:
    SENSOR_SAMPLE_INTERVAL_S: Torque sensor sampling period.
    TELEMETRY_INTERVAL_S: Payload Telemetry send period (ICD default R_hk).
    AUTHORITY_RENEW_INTERVAL_S: DCE authority lease renewal period (ICD default R_dce).
    AUTHORITY_SETTLE_S: Best-effort wait after requesting DCE authority before spinning.
"""

import argparse
import csv
import os
import shutil
import subprocess
import time
from datetime import date

import daemon_client as dc
from Logs.log import log
from Logs.errors import ERROR
from sensor_control import sensor_start, sensor_read, sensor_stop
from led_control import init_led, led_on, led_off, close_led

__author__ = "Shreyas Bhatkande"
__credits__ = ["Shreyas Bhatkande"]
__creation_date__ = "12/8/2026"

SENSOR_SAMPLE_INTERVAL_S = 0.1
TELEMETRY_INTERVAL_S = 1.0
AUTHORITY_RENEW_INTERVAL_S = 1.0
AUTHORITY_SETTLE_S = 2.0

LED_PIN = 17
LOG_DIR = "Logs/ExpLogs"

AXIS_INDEX = {"X": 0, "Y": 1, "Z": 2}

CAMERA = True  # Whether the camera is being used during the current run. Set in main().


def cpu_temp_c() -> float:
    """Raspberry Pi CPU core temperature, for Payload Telemetry (ICD 5.3).
    Returns 0.0 if the thermal sysfs node isn't present (e.g. off-Pi testing)."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except OSError:
        return 0.0


def storage_mb_free(path: str = ".") -> int:
    """Remaining storage, for Payload Telemetry (ICD 5.3)."""
    return shutil.disk_usage(path).free // (1024 * 1024)


def camera_start(duration_s: float, output_path: str):
    """
    Starts an rpicam-vid recording for the given duration.

    Unlike camera_control.init_camera() (fixed 20s / sloshing.h264), the
    duration and output path are caller-controlled so a multi-phase spin
    test gets one file covering the whole run, uniquely named per run.

    Raises:
        ERROR(1400): Failed to start camera
    """
    log(400)
    try:
        proc = subprocess.Popen([
            "rpicam-vid", "-t", str(int(duration_s * 1000)), "--nopreview",
            "--width", "960", "--height", "540", "--vflip", "--saturation", "0",
            "--exposure", "long", "--framerate", "24", "-o", output_path,
        ])
    except Exception:
        raise ERROR(1400)
    log(401)
    return proc


def camera_stop(proc):
    """Stops an in-progress recording started by camera_start()."""
    log(402)
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    log(403)


def hardware_startup(use_camera: bool):
    """
    Connects to daemond, opens the torque sensor, and (if requested) starts
    the camera. Mirrors main_loop.py's hardware_startup(): on any failure,
    ends the experiment rather than continuing in a partially-started state.
    """
    global client, bota_ft_sensor_driver

    log(100)
    client = dc.DaemonClient("spin_test")
    try:
        client.connect()
    except (ConnectionError, dc.DaemonError):
        try:
            raise ERROR(1100)
        except ERROR:
            end_experiment(True)
    log(101)

    try:
        bota_ft_sensor_driver = sensor_start("bota_binary_gen0.json")
    except ERROR:
        end_experiment(True)

    if use_camera:
        try:
            init_led(LED_PIN)
            led_on()
        except ERROR:
            end_experiment(True)
    else:
        log(3)


def end_experiment(error: bool = False):
    """
    Ends the current spin test and returns hardware to its initial state.

    Args:
        error (bool): true if an error occurred, false (default) if not.
    """
    sensor_stop(bota_ft_sensor_driver)
    if CAMERA:
        if camera_proc is not None:
            camera_stop(camera_proc)
        led_off()
        close_led()
    if csv_file is not None:
        csv_file.close()
    if client is not None:
        client.close()

    log(2 if error else 1)
    if error:
        exit(1)
    exit()


# Globals mutated across hardware_startup/end_experiment, mirroring
# main_loop.py's module-level state.
client = None
bota_ft_sensor_driver = None
camera_proc = None
csv_file = None


def run_spin_test(spin_rate: float, spin_duration_s: float, axis: str, experiment_id: int, use_camera: bool):
    global camera_proc, csv_file, CAMERA
    CAMERA = use_camera

    log(0)
    hardware_startup(use_camera)

    start_mono = time.monotonic()

    def met_ms() -> int:
        return int((time.monotonic() - start_mono) * 1000)

    video_path = None
    if use_camera:
        timestamp = f"{date.today()}_{time.localtime().tm_hour}-{time.localtime().tm_min}"
        video_path = os.path.join(LOG_DIR, f"spin_test_{timestamp}.h264")
        total_duration_s = spin_duration_s * 2 + AUTHORITY_SETTLE_S + 5.0
        try:
            camera_proc = camera_start(total_duration_s, video_path)
        except ERROR:
            end_experiment(True)

    timestamp = f"{date.today()}_{time.localtime().tm_hour}-{time.localtime().tm_min}"
    csv_path = os.path.join(LOG_DIR, f"spin_test_{timestamp}.csv")
    csv_file = open(csv_path, "w", newline="")
    csv_writer = csv.writer(csv_file)
    csv_writer.writerow(["mission_time_ms", "force_x", "force_y", "force_z",
                          "torque_x", "torque_y", "torque_z"])

    ft_pending = []
    last_telemetry = 0.0
    last_renewal = 0.0
    axis_index = AXIS_INDEX[axis]

    def send_housekeeping(op_state: int, force_telemetry: bool = False):
        nonlocal last_telemetry
        if force_telemetry or time.monotonic() - last_telemetry >= TELEMETRY_INTERVAL_S:
            dc.send_telemetry(client, met_ms=met_ms(), op_state=op_state,
                               active_experiment_id=experiment_id, cpu_temp_c=cpu_temp_c(),
                               storage_mb_remaining=storage_mb_free())
            last_telemetry = time.monotonic()
            log(105)

    def sample_torque_sensor():
        _, force, torque = sensor_read(bota_ft_sensor_driver)
        t_ms = met_ms()
        csv_writer.writerow([t_ms, *force, *torque])
        ft_pending.append((t_ms, tuple(force), tuple(torque)))
        if len(ft_pending) >= dc.NET_IPC_MAX_FT_ENTRIES_PER_CALL:
            dc.send_ft_data(client, ft_pending)
            ft_pending.clear()
            log(106)

    try:
        # ICD Section 4.6 step 1: request DCE authority.
        dc.send_adcs_request(client, dc.ADCS_REQ_REQUEST_DCE)
        log(102)
        time.sleep(AUTHORITY_SETTLE_S)

        for rate in (spin_rate, -spin_rate):
            target_rates = [0.0, 0.0, 0.0]
            target_rates[axis_index] = rate
            # ICD Section 5.6: Target Spin Rate request, held for spin_duration_s.
            dc.send_adcs_request(client, dc.ADCS_REQ_TARGET_SPIN_RATE,
                                  target_rates=target_rates,
                                  duration_ms=int(spin_duration_s * 1000))
            last_renewal = time.monotonic()

            phase_end = time.monotonic() + spin_duration_s
            while time.monotonic() < phase_end:
                sample_torque_sensor()
                send_housekeeping(dc.PAYLOAD_STATE_RUNNING)
                # ICD Section 4.6 step 4 ("Hold"): renew the authority lease
                # while not actively issuing a new spin command.
                if time.monotonic() - last_renewal >= AUTHORITY_RENEW_INTERVAL_S:
                    dc.send_adcs_request(client, dc.ADCS_REQ_RENEW_DCE)
                    last_renewal = time.monotonic()
                    log(103)
                time.sleep(SENSOR_SAMPLE_INTERVAL_S)

        if ft_pending:
            dc.send_ft_data(client, ft_pending)
            ft_pending.clear()
            log(106)

        # ICD Section 4.6 step 5: return authority.
        dc.send_adcs_request(client, dc.ADCS_REQ_RELINQUISH_DCE)
        log(104)

        send_housekeeping(dc.PAYLOAD_STATE_PROCESSING, force_telemetry=True)

        if video_path is not None:
            camera_stop(camera_proc)
            led_off()
            close_led()
            camera_proc = None
            CAMERA = False  # torn down above; end_experiment() shouldn't repeat it
            transfer_id = int(time.time())
            dc.request_bulk_upload(client, transfer_id, os.path.abspath(video_path))
            log(107)

        send_housekeeping(dc.PAYLOAD_STATE_IDLE, force_telemetry=True)
    except (ERROR, ConnectionError, OSError):
        # ERROR: a wrapped hardware/sensor failure (e.g. sensor_read()).
        # ConnectionError/OSError: the daemon socket itself died - any
        # dc.send_*() call can raise this if daemond isn't reachable
        # anymore (see DaemonClient.send_to's fire-and-forget docstring:
        # routing failures come back as a code, not an exception; this is
        # strictly a dead local connection).
        end_experiment(True)
        return

    end_experiment()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spin-rate", type=float, default=0.05,
                         help="Target angular rate, rad/s (default: 0.05)")
    parser.add_argument("--spin-duration", type=float, default=15.0,
                         help="Seconds to hold each direction (default: 15)")
    parser.add_argument("--axis", choices=sorted(AXIS_INDEX), default="Z",
                         help="Body axis to spin about (default: Z)")
    parser.add_argument("--experiment-id", type=int, default=0)
    parser.add_argument("--no-camera", action="store_true",
                         help="Skip camera recording / bulk video upload")
    args = parser.parse_args()
    run_spin_test(args.spin_rate, args.spin_duration, args.axis,
                  args.experiment_id, not args.no_camera)


if __name__ == "__main__":
    main()
