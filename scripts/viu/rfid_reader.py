#!/usr/bin/env python3
"""RC522 reader bridge; install mfrc522 and RPi.GPIO in the reader environment."""
import json
import logging
import os
import signal
import time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError, URLError

LOG = logging.getLogger("viu-rfid")
RUNNING = True


def stop(*_):
    global RUNNING
    RUNNING = False


def main():
    import RPi.GPIO as GPIO
    from mfrc522 import SimpleMFRC522

    secret = Path(os.environ.get("VIU_RFID_READER_SECRET_FILE",
                                 "/etc/printstash-viu/reader.secret")).read_text().strip()
    if len(secret) < 32:
        raise SystemExit("Reader secret must contain at least 32 characters")
    opener = build_opener(ProxyHandler({}))
    url = "http://127.0.0.1:3000/api/v1/auth/rfid/scan"
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    reader = SimpleMFRC522()
    previous = None
    last_seen = 0.0
    try:
        while RUNNING:
            uid = reader.read_id_no_block()
            now = time.monotonic()
            if uid is None:
                if now - last_seen >= 0.75:
                    previous = None
            else:
                last_seen = now
                if uid != previous:
                    previous = uid
                    request = Request(
                        url, data=json.dumps({"uid": str(uid)}).encode(),
                        headers={"Content-Type": "application/json", "X-RFID-Secret": secret},
                        method="POST",
                    )
                    try:
                        with opener.open(request, timeout=4) as response:
                            LOG.info("Card accepted: HTTP %s", response.status)
                    except HTTPError as exc:
                        LOG.warning("Card request rejected: HTTP %s", exc.code)
                    except (URLError, TimeoutError, OSError):
                        LOG.warning("Reader cannot reach PrintStash; remove and rescan card")
            time.sleep(0.12)
    finally:
        GPIO.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
