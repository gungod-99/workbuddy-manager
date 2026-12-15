#!/usr/bin/env python3
"""Supervise sing-box for WB global egress and hot-reload on config changes.

Why a tiny supervisor instead of letting the web panel invoke systemctl:
  * workbuddy-web runs unprivileged with NoNewPrivileges=true and has no sudo.
  * Manager writes sing-box.json atomically into its own data directory; this
    daemon validates the new file with `sing-box check` before swapping the
    child process, so a broken config never tears down a working proxy.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


_stop = False


def _on_signal(_signum: int, _frame: object) -> None:
    global _stop
    _stop = True


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _check_config(binary: str, config_path: Path) -> tuple[bool, str]:
    try:
        res = subprocess.run(
            [binary, 'check', '-c', str(config_path)],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    if res.returncode == 0:
        return True, ''
    detail = (res.stderr or res.stdout or '').strip()
    return False, detail[:400]


def _terminate(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sing-box', required=True, help='Path to sing-box binary')
    parser.add_argument('--config', required=True, help='Path to sing-box JSON config')
    parser.add_argument('--poll', type=float, default=1.0, help='Config poll interval in seconds')
    args = parser.parse_args()

    binary = args.sing_box
    config_path = Path(args.config)
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    proc: subprocess.Popen | None = None
    active_hash: str | None = None
    bad_hash: str | None = None
    backoff = 1.0

    print(f'[wb-global-proxy] watching {config_path} using {binary}', flush=True)

    try:
        while not _stop:
            current_hash = _digest(config_path)

            if current_hash is None:
                if proc is not None:
                    print('[wb-global-proxy] config removed, stopping sing-box', flush=True)
                    _terminate(proc)
                    proc = None
                    active_hash = None
                time.sleep(max(0.5, args.poll))
                continue

            need_start = proc is None or proc.poll() is not None
            config_changed = current_hash != active_hash and current_hash != bad_hash

            if config_changed:
                ok, err = _check_config(binary, config_path)
                if not ok:
                    print(f'[wb-global-proxy] rejecting invalid config: {err}', file=sys.stderr, flush=True)
                    bad_hash = current_hash
                else:
                    bad_hash = None
                    if proc is not None:
                        print('[wb-global-proxy] config updated, reloading sing-box', flush=True)
                        _terminate(proc)
                        proc = None
                    need_start = True

            if need_start and current_hash != bad_hash:
                ok, err = _check_config(binary, config_path)
                if not ok:
                    print(f'[wb-global-proxy] cannot start with invalid config: {err}', file=sys.stderr, flush=True)
                    bad_hash = current_hash
                else:
                    if proc is not None and proc.poll() is not None:
                        print(f'[wb-global-proxy] sing-box exited rc={proc.returncode}, restarting in {backoff:.0f}s',
                              file=sys.stderr, flush=True)
                        time.sleep(backoff)
                        backoff = min(backoff * 2, 15.0)
                    else:
                        backoff = 1.0
                    if _stop:
                        break
                    proc = subprocess.Popen([binary, 'run', '-c', str(config_path)])
                    active_hash = current_hash
                    print(f'[wb-global-proxy] started sing-box pid={proc.pid}', flush=True)
                    backoff = 1.0

            time.sleep(max(0.2, args.poll))
    finally:
        _terminate(proc)
        print('[wb-global-proxy] stopped', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
