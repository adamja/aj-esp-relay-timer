#!/usr/bin/env python3
"""
Bulk ESPHome OTA runner

- Discovers esp-relay-timer-*.yaml files at repo root (or include explicit files/patterns)
- Runs "esphome run" for each file in parallel with limited concurrency
- Colorized per-device prefixed output and aggregated logfile
- Optional ping pre-check to skip offline devices

Usage (from repo root):
  python scripts/bulk_esphome_run.py --dry-run --verbose
  python scripts/bulk_esphome_run.py -j 3 --retries 1
  python scripts/bulk_esphome_run.py --glob 'esp-relay-timer-[0-9][0-9].yaml' esp-relay-timer-1.yaml

Notes:
  - Default upload target is OTA (override via --device)
  - Requires: Python 3.9+, esphome CLI in PATH
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import glob as pyglob
import logging
import os
import sys
import json
import yaml
from pathlib import Path
from typing import Tuple, Optional

DEFAULT_GLOB = "esp-relay-timer-*.yaml"

# ANSI colors for label prefixes
ANSI_COLORS = [
    "\x1b[31m",  # red
    "\x1b[32m",  # green
    "\x1b[33m",  # yellow
    "\x1b[34m",  # blue
    "\x1b[35m",  # magenta
    "\x1b[36m",  # cyan
    "\x1b[91m",  # bright red
    "\x1b[92m",  # bright green
    "\x1b[93m",  # bright yellow
    "\x1b[94m",  # bright blue
    "\x1b[95m",  # bright magenta
    "\x1b[96m",  # bright cyan
]
ANSI_RESET = "\x1b[0m"

NO_COLOR = False  # set at runtime


def color_for(label: str) -> str:
    return ANSI_COLORS[hash(label) % len(ANSI_COLORS)]


def colorize(text: str, label: str) -> str:
    if NO_COLOR:
        return text
    return f"{color_for(label)}{text}{ANSI_RESET}"


def format_prefixed(prefix: str, text: str) -> str:
    # Color only the [prefix], keep content default
    if NO_COLOR:
        return f"[{prefix}] {text}"
    return f"{color_for(prefix)}[{prefix}]{ANSI_RESET} {text}"


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Bulk ESPHome OTA runner")
    p.add_argument("files", nargs="*", help="Additional YAML files or patterns to include (in addition to discovery)")
    p.add_argument("--glob", default=DEFAULT_GLOB, help=f"Glob for discovery (default: {DEFAULT_GLOB})")
    p.add_argument("-j", "--jobs", type=int, default=min(4, os.cpu_count() or 2), help="Max concurrent runs")
    p.add_argument("--dry-run", action="store_true", help="Print what would run without executing")
    p.add_argument("--extra", default="", help="Extra args to pass to esphome (e.g. --log-level INFO)")
    p.add_argument("--device", default="OTA", help="Upload target (default: OTA). Examples: OTA, 192.168.1.50, esp-node.local")
    p.add_argument("--retries", type=int, default=0, help="Retries per file on failure")
    p.add_argument("--verbose", action="store_true", help="Print full command lines during dry-run")
    p.add_argument("--host-template", default="{label}.local", help="Template to derive host for display/ping (default: {label}.local)")
    p.add_argument("--ping-timeout-ms", type=int, default=1000, help="Ping timeout in milliseconds")
    p.add_argument("--no-ping", dest="ping", action="store_false", help="Disable ping pre-check")
    p.add_argument("--no-color", action="store_true", help="Disable ANSI colors in output")
    p.add_argument("--log-file", default="scripts/bulk_esphome_run.log", help="Path to aggregated log file")
    p.add_argument("--secrets-file", default="secrets.yaml", help="Path to secrets.yaml file (default: secrets.yaml)")
    p.add_argument("--mqtt-broker", default="", help="MQTT broker address (overrides secrets.yaml)")
    p.add_argument("--mqtt-port", type=int, default=0, help="MQTT broker port (overrides secrets.yaml, default from secrets or 1883)")
    p.add_argument("--mqtt-username", default="", help="MQTT username (overrides secrets.yaml)")
    p.add_argument("--mqtt-password", default="", help="MQTT password (overrides secrets.yaml)")
    p.add_argument("--mqtt-timeout", type=int, default=5, help="MQTT discovery timeout in seconds (default: 5)")
    p.add_argument("--no-mqtt", action="store_true", help="Disable MQTT discovery even if secrets.yaml exists")
    p.add_argument("--venv", default="", help="Path to Python venv to activate (e.g., .venv or C:\\path\\to\\venv)")
    return p


async def run_cmd(cmd: list[str], prefix: str, venv_path: str = "") -> int:
    # If venv provided, we need to activate the venv first
    # In Git Bash, we can't easily activate in a subprocess, so we'll use the venv's python directly
    if venv_path:
        venv = Path(venv_path).resolve()
        
        # Get the python executable from the venv
        if os.name == "nt":
            python_exe = venv / "Scripts" / "python.exe"
        else:
            python_exe = venv / "bin" / "python"
        
        # Replace the first element (esphome command) with the venv's python running esphome
        # The cmd is typically: ["esphome", "run", "file.yaml", "--device", "OTA"]
        if cmd[0] == "esphome":
            # Use the venv's python to run esphome module
            cmd = [str(python_exe), "-m", "esphome"] + cmd[1:]
    
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(Path.cwd()),
    )
    assert proc.stdout
    async for line in proc.stdout:
        text = line.decode(errors='ignore')
        sys.stdout.write(format_prefixed(prefix, text))
        sys.stdout.flush()
        logging.getLogger("bulk_esphome_run").info("[%s] %s", prefix, text.rstrip("\n"))
    rc = await proc.wait()
    return rc


async def ping_host(host: str, timeout_ms: int) -> bool:
    # Cross-platform ping
    is_windows = os.name == "nt" or sys.platform.startswith("win")
    if is_windows:
        cmd = ["ping", "-n", "1", "-w", str(max(1, int(timeout_ms))), host]
    else:
        timeout_s = max(1, int(round(timeout_ms / 1000)))
        cmd = ["ping", "-c", "1", "-W", str(timeout_s), host]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        rc = await proc.wait()
        return rc == 0
    except FileNotFoundError:
        # If ping isn't available, don't block deployments
        return True


def load_secrets(secrets_path: Path) -> dict:
    """Load secrets from YAML file."""
    try:
        if secrets_path.exists():
            with open(secrets_path, 'r', encoding='utf-8') as f:
                secrets = yaml.safe_load(f)
                if isinstance(secrets, dict):
                    return secrets
    except Exception as e:
        print(f"Warning: Failed to load secrets from {secrets_path}: {e}", file=sys.stderr)
    return {}


async def discover_mqtt_devices(broker: str, port: int, username: str, password: str, timeout: int, labels: list[str]) -> dict[str, Optional[str]]:
    """
    Connect to MQTT and discover device IPs from status topics.
    Returns dict mapping label -> IP (or None if not found/offline)
    """
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        print("Warning: paho-mqtt not installed. Install with: pip install paho-mqtt", file=sys.stderr)
        return {}
    
    discovered: dict[str, Optional[str]] = {}
    online_status: dict[str, bool] = {}
    
    def on_connect(client, userdata, flags, rc):
        if rc == 0:
            # Subscribe to IP address and status topics for all devices
            for label in labels:
                client.subscribe(f"{label}/sensor/esp_ip_address/state")
                client.subscribe(f"{label}/status")
            print(f"MQTT: Connected, subscribed to {len(labels)} device topics")
        else:
            print(f"MQTT connection failed with code {rc}", file=sys.stderr)
    
    def on_message(client, userdata, msg):
        topic = msg.topic
        
        # Parse device label from topic
        parts = topic.split('/')
        if not parts:
            return
        label = parts[0]
        
        if label not in labels:
            return
        
        try:
            payload_str = msg.payload.decode().strip()
            
            # Check if this is an IP address topic
            if topic.endswith('/sensor/esp_ip_address/state'):
                # Payload should be the IP address directly
                if payload_str and '.' in payload_str:
                    discovered[label] = payload_str
                    print(f"MQTT: Found {label} -> {payload_str}")
            
            # Check if this is a status topic
            elif topic.endswith('/status'):
                is_online = payload_str.lower() == 'online'
                online_status[label] = is_online
                if not is_online and label in discovered:
                    # Device went offline, remove from discovered
                    print(f"MQTT: {label} is offline, removing from discovered")
                    del discovered[label]
                    
        except (UnicodeDecodeError, Exception) as e:
            pass
    
    client = mqtt.Client()
    if username:
        client.username_pw_set(username, password)
    
    client.on_connect = on_connect
    client.on_message = on_message
    
    try:
        client.connect(broker, port, keepalive=timeout + 5)
        client.loop_start()
        
        # Wait for discovery
        await asyncio.sleep(timeout)
        
        client.loop_stop()
        client.disconnect()
        
        # Only return devices that are both discovered and online (or status unknown)
        online_devices = {k: v for k, v in discovered.items() 
                         if online_status.get(k, True)}  # Assume online if no status received
        
        print(f"MQTT discovery: found {len(online_devices)}/{len(labels)} online devices")
        return online_devices
    except Exception as e:
        print(f"MQTT discovery failed: {e}", file=sys.stderr)
        return {}



async def worker(
    queue: asyncio.Queue[Tuple[list[str], str, str, int]],
    sem: asyncio.Semaphore,
    results: dict[str, int],
    max_retries: int,
    do_ping: bool,
    ping_timeout_ms: int,
    venv_path: str,
):
    while True:
        item = await queue.get()
        if item is None:  # type: ignore
            queue.task_done()
            break
        cmd, label, host, attempt = item
        async with sem:
            if do_ping:
                alive = await ping_host(host, ping_timeout_ms)
                if not alive:
                    sys.stdout.write(colorize(f"[{label}] Host offline, skipping: {host}\n", label))
                    sys.stdout.flush()
                    results[label] = 99
                    queue.task_done()
                    continue
            rc = await run_cmd(cmd, label, venv_path)
            results[label] = rc
            if rc != 0 and attempt < max_retries:
                # requeue with incremented attempt
                await queue.put((cmd, label, host, attempt + 1))
        queue.task_done()


async def main_async(args) -> int:
    global NO_COLOR
    NO_COLOR = args.no_color

    # Validate venv path if provided
    venv_path = args.venv
    if venv_path:
        venv = Path(venv_path).resolve()
        
        # Check for python executable in venv
        if os.name == "nt":
            python_exe = venv / "Scripts" / "python.exe"
        else:
            python_exe = venv / "bin" / "python"
        
        if not venv.exists():
            print(f"Error: venv path does not exist: {venv}", file=sys.stderr)
            return 1
        if not python_exe.exists():
            print(f"Error: Python executable not found in venv: {python_exe}", file=sys.stderr)
            return 1
        
        print(f"Using venv: {venv}")

    # Configure logging
    logger = logging.getLogger("bulk_esphome_run")
    logger.setLevel(logging.INFO)
    log_path = Path(args.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not any(isinstance(h, logging.FileHandler) and getattr(h, 'baseFilename', None) == str(log_path) for h in logger.handlers):
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(fh)

    # Load secrets from secrets.yaml
    secrets_path = Path(args.secrets_file)
    secrets = load_secrets(secrets_path)
    
    # Merge secrets with command-line args (args take precedence)
    mqtt_broker = args.mqtt_broker or secrets.get('mqtt_broker', '')
    mqtt_port = args.mqtt_port if args.mqtt_port > 0 else int(secrets.get('mqtt_port', 1883))
    mqtt_username = args.mqtt_username or secrets.get('mqtt_username', '')
    mqtt_password = args.mqtt_password or secrets.get('mqtt_password', '')
    
    if mqtt_broker and not args.no_mqtt:
        logger.info("MQTT config loaded: broker=%s, port=%d, username=%s", mqtt_broker, mqtt_port, mqtt_username or "(none)")

    root = Path.cwd()
    # Discover files via glob
    discovered: list[Path] = sorted(root.glob(args.glob)) if args.glob else []
    # Expand provided positional args (supporting wildcards)
    provided: list[Path] = []
    for pattern in args.files:
        if any(ch in pattern for ch in ("*", "?", "[")):
            provided += [Path(p) for p in pyglob.glob(pattern)]
        else:
            provided.append(Path(pattern))
    # Merge and de-duplicate by resolved absolute path
    files: list[Path] = []
    seen: set[str] = set()
    for f in discovered + provided:
        try:
            key = str(f.resolve())
        except Exception:
            key = str(f)
        if key in seen:
            continue
        if not f.exists():
            print(f"Warning: file not found: {f}", file=sys.stderr)
            continue
        files.append(f)
        seen.add(key)
    files = sorted(files, key=lambda p: p.stem)

    if not files:
        print("No files found.")
        return 1

    # Build tasks
    tasks: list[Tuple[list[str], str, str]] = []
    for f in files:
        label = f.stem
        extra_parts = args.extra.split() if args.extra else []
        # Detect if device/upload target already provided in extras
        has_device = any(
            part == "--device"
            or part.startswith("--device=")
            or part == "--upload-port"
            or part.startswith("--upload-port=")
            for part in extra_parts
        )
        device_parts: list[str] = [] if has_device or not args.device else ["--device", str(args.device)]
        # Place extra args before the file and device after the file
        # Always add --no-logs to suppress log streaming during upload
        cmd = ["esphome", "run", "--no-logs", *extra_parts, str(f), *device_parts]
        host = args.host_template.format(label=label)
        tasks.append((cmd, label, host))

    print("Planned tasks:")
    logger.info("Planning %d tasks (discovered=%d, provided=%d)", len(tasks), len(discovered), len(provided))
    for cmd, label, host in tasks:
        print(colorize(f" - {label} -> {host}", label))
        if args.verbose and args.dry_run:
            print("   ", " ".join(cmd))
            logger.info("DRYRUN %s: %s", label, " ".join(cmd))

    if args.dry_run:
        # For a more useful dry-run, attempt to discover IPs via MQTT (if configured)
        # and perform a quick ping to show which targets are actually reachable.
        mqtt_ips: dict[str, Optional[str]] = {}
        if mqtt_broker and not args.no_mqtt:
            print(f"Discovering devices via MQTT broker {mqtt_broker}:{mqtt_port}...")
            labels = [label for _, label, _ in tasks]
            mqtt_ips = await discover_mqtt_devices(
                mqtt_broker,
                mqtt_port,
                mqtt_username,
                mqtt_password,
                args.mqtt_timeout,
                labels,
            )

        # Build and display mapping (label -> resolved host/ip) and online status
        print("\nDry-run device mapping:")
        for cmd, label, host in tasks:
            resolved = mqtt_ips.get(label) or host
            # Try ping only if ping checks are enabled
            if getattr(args, "ping", True):
                ok = await ping_host(resolved, args.ping_timeout_ms)
            else:
                ok = True
            status = "online" if ok else "offline"
            print(colorize(f" - {label}: {resolved} ({status})", label))
            if args.verbose:
                print("    ", " ".join(cmd if not mqtt_ips.get(label) else [p if p != "--device" else p for p in cmd]))

        return 0

    # MQTT device discovery (if broker specified)
    mqtt_ips: dict[str, Optional[str]] = {}
    if mqtt_broker and not args.no_mqtt:
        print(f"Discovering devices via MQTT broker {mqtt_broker}:{mqtt_port}...")
        labels = [label for _, label, _ in tasks]
        mqtt_ips = await discover_mqtt_devices(
            mqtt_broker,
            mqtt_port,
            mqtt_username,
            mqtt_password,
            args.mqtt_timeout,
            labels
        )
    
    # Update tasks to use discovered IPs as device targets
    updated_tasks: list[Tuple[list[str], str, str]] = []
    for cmd, label, host in tasks:
        discovered_ip = mqtt_ips.get(label)
        if discovered_ip:
            # Replace --device argument with discovered IP
            new_cmd = []
            skip_next = False
            device_replaced = False
            for i, part in enumerate(cmd):
                if skip_next:
                    skip_next = False
                    continue
                if part == "--device":
                    new_cmd.append("--device")
                    new_cmd.append(discovered_ip)
                    skip_next = True
                    device_replaced = True
                elif part.startswith("--device="):
                    new_cmd.append(f"--device={discovered_ip}")
                    device_replaced = True
                else:
                    new_cmd.append(part)
            
            # If no --device was in the command but we have IP, add it
            if not device_replaced and discovered_ip:
                # Insert before the YAML file (last argument)
                new_cmd.insert(-1, "--device")
                new_cmd.insert(-1, discovered_ip)
            
            updated_tasks.append((new_cmd, label, discovered_ip))
            logger.info("Updated %s to use IP: %s", label, discovered_ip)
        else:
            updated_tasks.append((cmd, label, host))
    
    tasks = updated_tasks

    # Preflight ping: check all hosts before starting any compile/upload
    online: list[Tuple[list[str], str, str]] = []
    offline: list[Tuple[list[str], str, str]] = []
    
    if getattr(args, "ping", True):
        async def ping_one(t: Tuple[list[str], str, str]) -> Tuple[Tuple[list[str], str, str], bool]:
            cmd, label, host = t
            # host is already the IP from MQTT discovery or template fallback
            ok = await ping_host(host, args.ping_timeout_ms)
            return (t, ok)
        results_ping = await asyncio.gather(*[ping_one(t) for t in tasks])
        for t, ok in results_ping:
            if ok:
                online.append(t)
            else:
                offline.append(t)
        # Print and record offline skips
        for _, label, host in offline:
            msg = f"[{label}] Host offline (preflight), skipping: {host}"
            print(colorize(msg + "", label))
            logging.getLogger("bulk_esphome_run").info("SKIP_OFFLINE %s %s", label, host)
        # Overwrite tasks with only online
        tasks = online
    else:
        online = tasks[:]

    queue: asyncio.Queue[Tuple[list[str], str, str, int]] = asyncio.Queue()
    for cmd, label, host in tasks:
        await queue.put((cmd, label, host, 0))

    # Start workers
    sem = asyncio.Semaphore(max(1, args.jobs))
    results: dict[str, int] = {}
    # Mark preflight offline nodes in results with code 99
    for _, label, _ in offline:
        results[label] = 99
    workers = [
        asyncio.create_task(
            worker(queue, sem, results, args.retries, getattr(args, "ping", True), args.ping_timeout_ms, venv_path)
        )
        for _ in range(max(1, args.jobs))
    ]

    # Sentinel to stop workers
    for _ in workers:
        await queue.put(None)  # type: ignore

    await queue.join()

    for w in workers:
        w.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await w

    # Summary
    print("\nSummary:")
    failures = 0
    for label, rc in results.items():
        status = "OK" if rc == 0 else f"FAIL ({rc})"
        if rc != 0:
            failures += 1
        line = f" - {label}: {status}"
        print(colorize(line, label))
        logging.getLogger("bulk_esphome_run").info("RESULT %s: %s", label, status)

    return 0 if failures == 0 else 2


def main() -> int:
    parser = build_argparser()
    args = parser.parse_args()
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("Interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
