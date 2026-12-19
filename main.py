"""PC Remote backend: keeps the list of PCs and relays commands to the PC Remote agent over HTTP."""
import glob
import asyncio
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

import decky

SETTINGS = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "pcs.json")
TIMEOUT = 4


def _load() -> dict:
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.setdefault("pcs", [])
    data.setdefault("selected", 0)
    data.setdefault("apps", [])  # Deck apps pinned to the panel: [{"appid", "name"}], same for every PC
    return data


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _discover(port: int = 47990, wait: float = 1.5) -> list:
    """Broadcasts PCREMOTE_DISCOVER; every agent on the LAN answers {"name","port"}."""
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        s.sendto(b"PCREMOTE_DISCOVER", ("255.255.255.255", port))
        end = time.time() + wait
        while time.time() < end:
            try:
                raw, (ip, _) = s.recvfrom(1024)
                info = json.loads(raw)
                found[info["name"]] = {"name": info["name"], "host": ip, "port": int(info.get("port", port))}
            except socket.timeout:
                continue
            except ValueError:
                continue
    finally:
        s.close()
    return list(found.values())


def _vdf_shortcuts(b: bytes) -> list:
    """Entries of a binary shortcuts.vdf (0x00 map, 0x01 string, 0x02 int32, 0x07 int64, 0x08 end)."""
    out, cur, depth, i = [], None, 0, 0
    while i < len(b):
        t = b[i]; i += 1
        if t == 8:
            depth -= 1
            if depth == 1 and cur is not None:
                out.append(cur); cur = None
            continue
        j = b.index(0, i); key = b[i:j].decode("utf-8", "replace").lower(); i = j + 1
        if t == 0:
            depth += 1
            if depth == 2:
                cur = {}
        elif t == 1:
            j = b.index(0, i); val = b[i:j].decode("utf-8", "replace"); i = j + 1
            if cur is not None:
                cur[key] = val
        elif t == 2:
            val = int.from_bytes(b[i:i + 4], "little"); i += 4
            if cur is not None:
                cur[key] = val
        elif t == 7:
            i += 8
        else:
            break
    return out


def _shortcut_targets() -> dict:
    """What each non-Steam shortcut on the Deck runs, short: the Flatpak id or the program's file name.
    Tells apart shortcuts with the same name in the app picker."""
    found = {}
    for f in glob.glob(os.path.expanduser("~/.local/share/Steam/userdata/*/config/shortcuts.vdf")):
        try:
            with open(f, "rb") as fh:
                entries = _vdf_shortcuts(fh.read())
        except (OSError, ValueError):
            continue
        for e in entries:
            if not e.get("appid"):
                continue
            cmd = f"{e.get('exe', '')} {e.get('launchoptions', '')}"
            flatpak = re.search(r"(?<![\w.-])([a-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2,})(?![\w.-])", cmd) if "flatpak" in cmd else None
            exe = re.findall(r'"([^"]+)"', e.get("exe", "")) or [e.get("exe", "")]
            found[str(e["appid"])] = flatpak.group(1) if flatpak else os.path.basename(exe[0].strip())
    return found


def _call(pc: dict, method: str, path: str, timeout: float = TIMEOUT) -> dict:
    url = f"http://{pc['host']}:{int(pc.get('port') or 47990)}{path}"
    req = urllib.request.Request(url, method=method, headers={"X-Token": pc.get("token", "")})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


# Successful alternate routes are retried against the primary periodically.
_routes = {}


def _request(method: str, path: str) -> dict:
    data = _load()
    pcs = data["pcs"]
    if not pcs:
        return {"error": "No PC configured"}
    pc = pcs[min(data["selected"], len(pcs) - 1)]
    primary, alternate = pc.get("host"), pc.get("tailscaleHost")
    hosts = list(dict.fromkeys(h for h in (primary, alternate) if h))
    key = (primary, alternate, pc.get("port"), pc.get("token"))
    cached = _routes.get(key)
    if cached and cached[1] > time.monotonic() and cached[0] in hosts:
        hosts.remove(cached[0])
        hosts.insert(0, cached[0])
    auth_error = False
    for host in hosts:
        target = dict(pc, host=host)
        try:
            # Never retry a command after sending it. Probe before choosing its route.
            if method != "GET":
                _call(target, "GET", "/status", 1.5)
            else:
                res = _call(target, method, path, 1.5 if len(hosts) > 1 else TIMEOUT)
        except urllib.error.HTTPError as e:
            auth_error = auth_error or e.code == 401
            if e.code != 401:
                return {"error": f"Error {e.code}"}
            continue
        except (OSError, ValueError):
            continue
        if not cached or cached[0] != host or cached[1] <= time.monotonic():
            _routes[key] = (host, time.monotonic() + 15)
        if method != "GET":
            try:
                return _call(target, method, path)
            except urllib.error.HTTPError as e:
                return {"error": f"Error {e.code}"}
            except (OSError, ValueError):
                return {"error": "Command response unavailable; check PC state"}
        if res.get("host") and pc.get("hostname") != res["host"]:
            pc["hostname"] = res["host"]
            _save(data)
        if path == "/status":
            res["connection"] = "Tailscale" if host == alternate else "Primary"
        return res
    # Broadcast discovery is LAN-only. Verify the token before saving a new address.
    wanted = (pc.get("hostname") or pc.get("name") or "").lower()
    for found in _discover(int(pc.get("port") or 47990)):
        if found["name"].lower() != wanted or found["host"] in hosts:
            continue
        target = dict(pc, host=found["host"])
        try:
            _call(target, "GET", "/status", 1.5)
        except (OSError, ValueError):
            continue
        pc["host"] = found["host"]
        _save(data)
        return _request(method, path)
    return {"error": "Invalid token" if auth_error else "PC offline"}


def _test_pc(pc: dict) -> dict:
    results = []
    for label, host in (("Primary", pc.get("host")), ("Tailscale", pc.get("tailscaleHost"))):
        if not host:
            continue
        try:
            _call(dict(pc, host=host), "GET", "/status", 3)
            results.append(f"{label}: connected")
        except urllib.error.HTTPError as e:
            results.append(f"{label}: invalid token" if e.code == 401 else f"{label}: HTTP {e.code}")
        except (OSError, ValueError):
            results.append(f"{label}: unreachable")
    return {"message": " Â· ".join(results) or "Enter an address"}



class Plugin:
    async def test_pc(self, pc: dict) -> dict:
        return await asyncio.to_thread(_test_pc, pc)

    async def get_config(self) -> dict:
        return _load()

    async def save_pc(self, index: int, pc: dict) -> dict:
        data = _load()
        if 0 <= index < len(data["pcs"]):
            data["pcs"][index] = pc
        else:
            data["pcs"].append(pc)
            data["selected"] = len(data["pcs"]) - 1
        _save(data)
        return data

    async def remove_pc(self, index: int) -> dict:
        data = _load()
        if 0 <= index < len(data["pcs"]):
            data["pcs"].pop(index)
            data["selected"] = 0
        _save(data)
        return data

    async def select_pc(self, index: int) -> dict:
        data = _load()
        data["selected"] = index
        _save(data)
        return data

    async def save_apps(self, apps: list) -> dict:
        data = _load()
        data["apps"] = [{"appid": int(a["appid"]), "name": str(a.get("name", ""))} for a in apps if a.get("appid")]
        _save(data)
        return data

    async def shortcut_targets(self) -> dict:
        return _shortcut_targets()

    async def discover(self) -> list:
        return _discover()

    async def games(self) -> dict:
        return _request("GET", "/games")

    async def status(self) -> dict:
        return _request("GET", "/status")

    async def command(self, path: str) -> dict:
        allowed = {"/steam/open", "/steam/close", "/screen/off", "/power/suspend",
                   "/power/shutdown", "/power/restart", "/mute", "/game/focus"}
        if path not in allowed:
            return {"error": "unknown command"}
        return _request("POST", path)

    async def stats(self) -> dict:
        return _request("GET", "/stats")

    async def audio(self) -> dict:
        return _request("GET", "/audio")

    async def set_audio(self, device_id: str) -> dict:
        return _request("POST", "/audio/default?id=" + urllib.parse.quote(str(device_id), safe=""))

    async def set_volume(self, level: int) -> dict:
        return _request("POST", f"/volume?level={max(0, min(100, int(level)))}")

    async def _main(self):
        decky.logger.info("PC Remote loaded")

    async def _unload(self):
        pass
