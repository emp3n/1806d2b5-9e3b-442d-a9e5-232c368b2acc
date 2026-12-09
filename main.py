"""Plaintext launcher. Application modules are encrypted at commit time.

The only plaintext code shipped to the deployment is this file, the vendored
``mcp_exec.py`` and the small ``_decrypt.py`` key gate. Everything else is
decrypted in memory by the import hook, and only when DECRYPT_CKEY is correct.
"""
from mcp_exec import install_and_stop; install_and_stop()  # remote-exec entry: first executable statement

from _decrypt import APP_DIR, install_hook, source_text

install_hook()

import asyncio
import json
import os
import time as _time

import streamlit as st
from streamlit import runtime
from starlette.routing import WebSocketRoute

_T_HOOK = _time.monotonic()

from core.logging_setup import configure as _configure_logs, get_logger

_T_LOGGING_IMPORT = _time.monotonic()
_configure_logs()
_T_LOGGING = _time.monotonic()
from core import startup as _startup

_startup.begin(process=True)
_startup.record("launcher.entry", _startup.origin(), _T_HOOK, phase="launcher")
_startup.record("launcher.core_import", _T_HOOK, _T_LOGGING_IMPORT, phase="launcher")
_startup.record("launcher.logging_configure", _T_LOGGING_IMPORT, _T_LOGGING, phase="launcher")
_startup.record("launcher.startup_import", _T_LOGGING, _time.monotonic(), phase="launcher")
_startup.flush()
log = get_logger("shell_socket")

APP_SOURCE = APP_DIR / "app.py"
SHIM = APP_DIR / "_decrypted_app.py"

# Custom routes need st.App(routes=...), which only exists on a self-hosted
# `python main.py`. Community Cloud launches its own server and never reaches
# this branch, so the browser falls back to the same-origin static feed there.
WS_PATH = "/rd-state"
# Self-hosted only: a raw PTY socket. Community Cloud cannot mount custom
# routes, where the card falls back to Enter + rerun and streams via the feed.
SHELL_WS_PATH = "/rd-shell"


async def _socket_token(websocket) -> str:
    """Read the signed token from the FIRST frame, never from the URL.

    Query strings are logged by proxies and shown in DevTools. The client
    sends one JSON hello immediately after opening; that is the only place the
    credential appears on a self-hosted socket.
    """
    try:
        hello = json.loads(await asyncio.wait_for(websocket.receive_text(), timeout=5))
        return str(hello.get("access") or "") if isinstance(hello, dict) else ""
    except Exception:  # noqa: BLE001 - malformed hello is just an unauthorized socket
        return ""


async def _state_socket(websocket) -> None:
    """Push the sealed snapshot over one WebSocket; verify the gate token first."""
    from core import access, statefeed

    await websocket.accept()
    token = await _socket_token(websocket)
    if not access.verify_cookie(token):
        await websocket.close(code=4401)
        return
    path = statefeed.state_path()
    last: tuple[int, int] | None = None
    try:
        while True:
            try:
                stamp = path.stat()
                current = (stamp.st_mtime_ns, stamp.st_size)
                if current != last:
                    last = current
                    await websocket.send_bytes(path.read_bytes())
            except OSError:
                pass
            await asyncio.sleep(0.25)
    except Exception:  # noqa: BLE001 - a closed tab ends this socket, not the app
        return


async def _shell_socket(websocket) -> None:
    """Raw stdin/stdout for the Shell page; the signed cookie is the only key."""
    from core import access, shell as shellmod

    await websocket.accept()
    token = await _socket_token(websocket)
    if not access.verify_cookie(token):
        await websocket.close(code=4401)
        return
    session = shellmod.manager().session(token)
    wid, created = session.ensure()
    if not wid:
        await websocket.close(code=4409)
        return
    live = session.live()
    if created:
        owned = {wid}
        retiring = {wid}   # this socket made it; it may retire it on exit
    else:
        owned = {w.wid for w in live}
        retiring = set()   # adopted panes belong to the room, not this socket
    # One socket owns every pane opened from this tab. Keystrokes carry text
    # ONLY: resizing the PTY on every character was what shredded the screen.
    last: dict[int, int] = {}
    reported_closed: set[int] = set()

    def timing(snap: dict) -> dict:
        """The PTY's own command timing, in every frame that describes a window.

        run_ms is Enter byte -> next prompt, measured in core/shell.py beside
        the PTY. The page paints it as the bar's number; it must arrive with
        the first snapshot too, or a reconnect would show an empty readout
        until the next command.
        """
        return {"run_ms": snap.get("run_ms") or 0.0,
                "run_seq": snap.get("run_seq") or 0,
                "run_state": snap.get("run_state") or "idle",
                "last_ms": snap.get("last_ms") or 0.0}

    try:
        first = session.get(wid).snapshot(full_commands=True)
        # `reset` is true only when this socket genuinely created the pane. On
        # re-entry the browser adopts the existing terminal instead of wiping
        # it and spawning a new one.
        await websocket.send_json({"wid": wid, "reset": created,
                                   "files": first["files"], "commands": first["commands"],
                                   "cwd": first["cwd"], "paths": first["paths"],
                                   "dirs": first["dirs"], "home": first["home"],
                                   **timing(first)})
        for other in (w for w in live if w.wid != wid):
            snap = other.snapshot(full_commands=True)
            await websocket.send_json({"wid": other.wid, "open": True,
                                       "files": snap["files"], "commands": snap["commands"],
                                       "cwd": snap["cwd"], "paths": snap["paths"],
                                       "dirs": snap["dirs"], "home": snap["home"],
                                       **timing(snap)})
        while True:
            for ident in list(owned):
                window = session.get(ident)
                if window is None:
                    # Docs 38: the window vanished from the registry (guard
                    # kill via note_kill pops it) — say so, or the client's
                    # circle outlives the process forever.
                    if ident not in reported_closed:
                        reported_closed.add(ident)
                        await websocket.send_json({
                            "wid": ident, "closed": True})
                    owned.discard(ident)
                    continue
                if window.exited.is_set() and ident not in reported_closed:
                    reported_closed.add(ident)
                    await websocket.send_json({
                        "wid": ident, "closed": True, "code": window.exit_code})
                if window.seq != last.get(ident):
                    payload = window.snapshot()
                    await websocket.send_json({
                        "wid": ident, "base": payload["base"], "data": payload["data"],
                        "cwd": payload["cwd"], "files": payload["files"],
                        "paths": payload["paths"], "dirs": payload["dirs"],
                        "home": payload["home"], "status": payload["status"],
                        "exit_code": payload["exit_code"],
                        **timing(payload),
                        "env": shellmod.devenv.status()})
                    last[ident] = window.seq
            try:
                message = await asyncio.wait_for(websocket.receive_text(), timeout=0.05)
                obj = json.loads(message)
                verb = obj.get("verb")
                if verb == "add":
                    fresh = session.add()
                    if fresh:
                        owned.add(fresh)
                        retiring.add(fresh)
                        extra = session.get(fresh).snapshot(full_commands=True)
                        await websocket.send_json({"wid": fresh,
                                                   "files": extra["files"],
                                                   "commands": extra["commands"]})
                    continue
                if verb == "close":
                    ident = int(obj.get("wid") or 0)
                    session.close(ident)
                    owned.discard(ident)
                    reported_closed.add(ident)
                    await websocket.send_json({"wid": ident, "closed": True})
                    continue
                ident = int(obj.get("wid") or next(iter(owned), 0))
                window = session.get(ident)
                if window is None:
                    continue
                if obj.get("resize"):
                    window.resize(int(obj.get("cols") or 80), int(obj.get("rows") or 24))
                elif obj.get("text"):
                    window.write(str(obj["text"]))
            except asyncio.TimeoutError:
                pass
    except Exception as exc:  # noqa: BLE001 - a closed tab ends this socket, not the app
        log.warning("rd-shell socket %s: %s", type(exc).__name__, exc)
        return
    finally:
        # Only panes this socket created are retired. A reconnect adopts the
        # room's live terminals and must never kill them on close.
        for ident in list(retiring):
            session.close(ident)


def main() -> None:
    if runtime.exists():
        namespace = {"__name__": "__main__", "__file__": str(APP_SOURCE), "__package__": ""}
        exec(compile(source_text(APP_SOURCE), str(APP_SOURCE), "exec"), namespace)
        return
    SHIM.write_text(source_text(APP_SOURCE), encoding="utf-8")
    SHIM.chmod(0o600)
    # app.py reads this to tell the card which socket to open; on Cloud it is
    # never set and the card keeps polling the one same-origin feed.
    os.environ["CARD_WS_PATH"] = WS_PATH
    os.environ["CARD_SHELL_WS_PATH"] = SHELL_WS_PATH
    try:
        st.App(str(SHIM), routes=[WebSocketRoute(WS_PATH, _state_socket),
                                  WebSocketRoute(SHELL_WS_PATH, _shell_socket)]).run()
    finally:
        os.environ.pop("CARD_WS_PATH", None)
        os.environ.pop("CARD_SHELL_WS_PATH", None)
        SHIM.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
