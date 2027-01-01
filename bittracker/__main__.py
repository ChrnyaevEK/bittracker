"""Entry point: python3 -u -m bittracker (all configuration is done via the web UI)."""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import threading

from . import __version__
from .core.config import DEFAULT_SETTINGS_FILE, LiveConfig, TrackerConfig, load_saved_settings
from .runtime.engine import TrackerEngine
from .web.server import create_server


def _detect_local_ips() -> list[str]:
    ips: list[str] = []
    # Works offline even without a default gateway (e.g. Wi-Fi AP / isolated LAN).
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=1.0).strip()
        for token in out.split():
            if "." in token and not token.startswith("127.") and token not in ips:
                ips.append(token)
    except Exception:
        pass
    if not ips:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.1)
            sock.connect(("10.255.255.255", 1))
            ip = sock.getsockname()[0]
            sock.close()
            if ip and not ip.startswith("127."):
                ips.append(ip)
        except Exception:
            pass
    return ips or ["127.0.0.1"]


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-5s  %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    log = logging.getLogger("bittracker")

    cfg = TrackerConfig().clamped()
    saved = load_saved_settings(DEFAULT_SETTINGS_FILE)
    if saved:
        cfg = LiveConfig(cfg).update(saved)
        log.info("Loaded saved settings from %s (%d keys)", DEFAULT_SETTINGS_FILE, len(saved))

    log.info("Starting bittracker v%s (multi-target)", __version__)
    engine = TrackerEngine(cfg, settings_path=DEFAULT_SETTINGS_FILE)

    try:
        engine.start()
    except Exception as exc:
        log.error("Failed to start camera/tracker: %s", exc)
        return 1

    try:
        server = create_server(cfg.host, cfg.port, engine)
    except Exception as exc:
        log.error("Failed to bind HTTP server on %s:%d: %s", cfg.host, cfg.port, exc)
        engine.stop()
        return 1

    local_ips = _detect_local_ips()
    user = os.getenv("USER", "pi")
    host_name = socket.gethostname()
    log.info("Listening on  : %s:%d", cfg.host, cfg.port)
    for ip in local_ips:
        log.info("Web interface : http://%s:%d", ip, cfg.port)
    log.info("mDNS address  : http://%s.local:%d", host_name, cfg.port)
    log.info("SSH forward   : ssh -L %d:127.0.0.1:%d %s@%s", cfg.port, cfg.port, user, local_ips[0])
    log.info("Press Ctrl+C to stop.")

    shutdown_event = threading.Event()

    def _on_signal(signum, _frame) -> None:
        if not shutdown_event.is_set():
            log.info("Signal %s received — shutting down...", signum)
            shutdown_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    http_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="bittracker-http",
        daemon=True,
    )
    http_thread.start()

    try:
        while not shutdown_event.is_set():
            shutdown_event.wait(0.25)
    finally:
        engine.stop()
        server.shutdown()
        server.server_close()
        http_thread.join(timeout=2.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
