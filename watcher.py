#!/usr/bin/env python3
"""
Apple TV → Samsung Frame Art Mode watcher

- Polls Apple TV power state via the pyatv Python library (Companion preferred,
  AirPlay as fallback).
- When Apple TV turns OFF, waits a bit, then restores Frame TV Art Mode.
- Always uses *fresh* SamsungTVWS connections to avoid stale sockets.
- Prints timestamped logs and never crashes the main loop.
"""

import asyncio
import os
import time
from datetime import datetime

import pyatv
from pyatv.const import PowerState
from pyatv.storage.file_storage import FileStorage
from samsungtvws import SamsungTVWS
import urllib3

urllib3.disable_warnings()

# === USER CONFIG ======================================================

# Frame TV (static IP recommended)
FRAME_IP = "192.168.68.XX"          # <-- set me, e.g. "192.168.68.78"

# Path to the token file you created when pairing with the Frame
TOKEN_FILE = "/home/youruser/frame_token.txt"   # <-- set me

# Apple TV identifier from `python -m pyatv.scripts.atvremote --scan-hosts ... wizard`
ATV_ID = "YOUR-APPLE-TV-ID"         # <-- set me

# (Optional) Apple TV static IP; speeds up discovery and avoids flakiness
ATV_IP = "192.168.68.XX"            # <-- set me (recommended)

# Path to the pyatv credentials file written by the pairing wizard
# Default location: ~/.pyatv.conf  (created automatically when you run the wizard)
ATV_CREDENTIALS_FILE = "~/.pyatv.conf"  # <-- change only if you moved the file

# How long to wait after Apple TV turns off before touching the Frame (seconds)
WAIT_AFTER_ATV_OFF = 5

# How many attempts to make when trying to enable art mode
ART_MODE_MAX_ATTEMPTS = 5

# ======================================================================


def log(msg: str) -> None:
    """Print with timestamp so journal logs are easy to scan."""
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {msg}", flush=True)


def get_tv() -> SamsungTVWS:
    """
    Create a *fresh* SamsungTVWS instance each time.

    This avoids issues where a long-lived connection goes stale and
    starts throwing `[Errno 113] No route to host` even though the TV
    is reachable again.
    """
    return SamsungTVWS(host=FRAME_IP, port=8002, token_file=TOKEN_FILE)


async def _fetch_atv_power_state() -> PowerState:
    """
    Connect to Apple TV via the pyatv Python library and return its PowerState.

    Loads stored credentials from ATV_CREDENTIALS_FILE (written by the pairing
    wizard) so that the Companion protocol can be used when available.  If the
    credentials file is missing or unreadable, pyatv falls back to AirPlay.

    Returns PowerState.Unknown when the device cannot be found or connected.
    """
    loop = asyncio.get_running_loop()
    hosts = [ATV_IP] if ATV_IP else None

    # Load stored credentials (written by `atvremote wizard`)
    storage = FileStorage(os.path.expanduser(ATV_CREDENTIALS_FILE), loop)
    try:
        await storage.load()
    except OSError:
        storage = None  # credentials file missing; AirPlay may still work

    scan_kwargs: dict = {"hosts": hosts, "identifier": ATV_ID}
    if storage is not None:
        scan_kwargs["storage"] = storage

    configs = await pyatv.scan(loop, **scan_kwargs)
    if not configs:
        return PowerState.Unknown

    config = configs[0]
    atv = await pyatv.connect(config, loop)
    try:
        return atv.power.power_state
    finally:
        atv.close()


def atv_on(max_retries: int = 5) -> bool:
    """
    Return True if Apple TV is ON, False otherwise.

    Retries up to max_retries times, sleeping 1 second between attempts.
    pyatv automatically prefers Companion (fast/accurate) when credentials are
    available and falls back to AirPlay for the remaining protocols.
    """
    for attempt in range(1, max_retries + 1):
        try:
            state = asyncio.run(_fetch_atv_power_state())
            if state == PowerState.On:
                return True
            if state == PowerState.Off:
                return False
        except Exception as e:
            if attempt > 1:
                log(f"ATV power state read failed (attempt {attempt}): {e}")
        if attempt < max_retries:
            time.sleep(1)

    log(f"tv power_state unresolved after {max_retries} attempts → assuming OFF")
    return False


def tv_status() -> str:
    """
    Return Frame TV power state string, e.g. 'on', 'standby', or 'unknown'.
    Uses a *fresh* SamsungTVWS connection to avoid stale sockets.
    """
    try:
        tv = get_tv()
        info = tv.rest_device_info()
        state = info["device"].get("PowerState", "unknown")
        return (state or "unknown").lower()
    except Exception as e:
        log(f"Error getting TV status: {e}")
        return "unknown"


def art_mode_is_on(max_retries: int = 20) -> bool:
    """
    Check if Frame is currently in Art Mode.

    Returns:
        True if art mode is on
        False if explicitly off, or if retries are exhausted.

    max_retries mainly avoids infinite loops if the TV vanishes
    from the network or keeps sending non-standard messages.
    """
    retries = 0
    while retries < max_retries:
        try:
            tv = get_tv()
            mode = tv.art().get_artmode()
            if mode in ("on", "off"):
                return mode == "on"
        except Exception as e:
            # Samsung sometimes sends event payloads instead of simple on/off,
            # and sometimes the TV is simply unreachable.
            log(f"Error getting art mode: {e}")

        retries += 1
        if retries > 1:
            log(f"Art mode check retry {retries}, TV status: {tv_status()}")
        time.sleep(1)

    log("Art mode check gave up after max retries.")
    return False


def tv_power_toggle() -> None:
    """Toggle TV power / Art mode via shortcuts().power()."""
    try:
        tv = get_tv()
        tv.shortcuts().power()
    except Exception as e:
        log(f"Error toggling TV power: {e}")


def main() -> None:
    log("Frame watcher started.")
    atv_has_been_on = False
    tv_has_been_sleeping = False

    while True:
        try:
            atv_state = atv_on()
            status = tv_status()

            # Apple TV is ON and Frame is not in deep standby
            if atv_state and status != "standby":
                if not atv_has_been_on:
                    log("tv turned ON")
                atv_has_been_on = True
                tv_has_been_sleeping = False

                # Poll more frequently when ATV is on (more responsive)
                time.sleep(0.5)

            # Apple TV is OFF or in standby
            elif not atv_state:
                # If we're already in art mode, just chill
                if art_mode_is_on(max_retries=5):
                    time.sleep(2)
                else:
                    if atv_has_been_on:
                        log("tv turned OFF → restoring Art Mode")
                        atv_has_been_on = False

                        # Give the Frame time to finish HDMI/CEC power-down
                        log(f"  - Waiting {WAIT_AFTER_ATV_OFF} seconds for Frame to settle...")
                        time.sleep(WAIT_AFTER_ATV_OFF)

                        # Try up to ART_MODE_MAX_ATTEMPTS times to ensure Art Mode sticks
                        for attempt in range(1, ART_MODE_MAX_ATTEMPTS + 1):
                            log(f"  - Attempt {attempt}: toggling power & checking Art Mode")
                            tv_power_toggle()
                            time.sleep(3)

                            if art_mode_is_on(max_retries=5):
                                log("✅ Art mode successfully enabled.")
                                break

                            log("  - Art mode still off, waiting before retry...")
                            time.sleep(3)
                        else:
                            log("❌ Gave up trying to restore Art Mode after max attempts")
                    else:
                        # Apple TV might be on again but Frame in standby
                        if atv_state and status == "standby":
                            log("tv ON but Frame in standby → waking Frame")
                            tv_power_toggle()
                            time.sleep(2)
                        else:
                            if not tv_has_been_sleeping:
                                log("Frame appears to be sleeping")
                            tv_has_been_sleeping = True
                            # ATV off and Frame sleeping: check less often
                            time.sleep(2)

            # Fallback: should rarely hit here, but don't spin hot
            else:
                time.sleep(1)

        except Exception as e:
            # Log and keep going; avoid crash loops
            log(f"[watcher loop] Unexpected error: {e}")
            time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopping watcher.")
