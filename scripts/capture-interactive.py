#!/usr/bin/env python3
"""Capture a shared Gemini app (share.gemini.google) after its consent dialogs.

Same isolation as capture-url.py: Chromium runs in a disposable container with
no direct DNS and only reaches the proxy given by the caller. The page is driven
through the DevTools protocol on a loopback port: the script closes the
"app created by another person" notice and Google's cookie dialog (rejecting
optional cookies), checks that the page really contains an app and saves a
screenshot. A shared conversation, with no app inside, is not an educational
resource: it exits with code 3 so the batch can report it.
"""
import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import urllib.request
import uuid
from urllib.parse import urlsplit

import websockets
from PIL import Image, ImageStat

GEMINI_HOSTS = {"share.gemini.google", "gemini.google.com", "g.co"}
NOT_RESOURCE = 3

CLICK = """(labels => {
  const wanted = labels.map(l => l.toLowerCase());
  for (const button of document.querySelectorAll('button')) {
    const text = (button.innerText || '').trim().toLowerCase();
    if (wanted.includes(text) && button.offsetParent !== null) { button.click(); return text; }
  }
  return '';
})"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def page_socket(port: int, deadline: float) -> str:
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as response:
                for target in json.load(response):
                    if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                        return target["webSocketDebuggerUrl"]
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("Chromium no respon")


class Session:
    def __init__(self, ws):
        self.ws, self.next_id = ws, 0

    async def call(self, method: str, **params):
        self.next_id += 1
        await self.ws.send(json.dumps({"id": self.next_id, "method": method, "params": params}))
        while True:
            message = json.loads(await self.ws.recv())
            if message.get("id") == self.next_id:
                if "error" in message:
                    raise RuntimeError(message["error"].get("message", "error de DevTools"))
                return message.get("result", {})

    async def click(self, *labels: str) -> str:
        result = await self.call("Runtime.evaluate", expression=f"{CLICK}({json.dumps(list(labels))})",
                                 returnByValue=True)
        return result.get("result", {}).get("value") or ""


def frame_urls(tree: dict) -> list[str]:
    urls = [tree.get("frame", {}).get("url", "")]
    for child in tree.get("childFrames", []) or []:
        urls += frame_urls(child)
    return urls


def has_app(tree: dict) -> bool:
    for child in tree.get("childFrames", []) or []:
        frame = child.get("frame", {})
        url = frame.get("url", "")
        if url.startswith("blob:") or "usercontent" in url:
            return True
        if has_app(child):
            return True
    return False


DEBUG = os.environ.get("CAPTURE_DEBUG") == "1"


async def drive(ws_url: str, url: str) -> bytes:
    async with websockets.connect(ws_url, max_size=32 * 1024 * 1024, open_timeout=10) as ws:
        session = Session(ws)
        await session.call("Page.enable")
        await session.call("Page.navigate", url=url)
        await asyncio.sleep(8)
        for labels in (("Continue", "Continuar", "Continua"), ("Reject all", "Rechazar todo", "Rebutja-ho tot")):
            clicked = await session.click(*labels)
            if DEBUG:
                print("click", labels[0], "->", repr(clicked), flush=True)
            if clicked:
                await asyncio.sleep(3)
        # L'aplicació va en un iframe d'un altre origen (procés a part): s'espera fins que aparega al DOM.
        iframes: list[str] = []
        for _ in range(20):
            await asyncio.sleep(1)
            iframes = (await session.call("Runtime.evaluate", returnByValue=True,
                       expression="[...document.querySelectorAll('iframe')].map(f => f.src || '')")).get("result", {}).get("value") or []
            if any(src.startswith("blob:") or "usercontent" in src for src in iframes):
                await asyncio.sleep(6)  # que l'aplicació acabe de pintar-se
                break
        tree = (await session.call("Page.getFrameTree")).get("frameTree", {})
        if DEBUG:
            print("frames", [u[:90] for u in frame_urls(tree)], flush=True)
            print("iframes", [u[:90] for u in iframes], flush=True)
            shot = await session.call("Page.captureScreenshot", format="png")
            Path(os.environ.get("CAPTURE_DEBUG_PNG", "/tmp/capture-debug.png")).write_bytes(base64.b64decode(shot["data"]))
        if not has_app(tree) and not any(src.startswith("blob:") or "usercontent" in src for src in iframes):
            raise LookupError("no és una aplicació: és una conversa de Gemini compartida")
        shot = await session.call("Page.captureScreenshot", format="png")
        return base64.b64decode(shot["data"])


def capture(url: str, output: Path, image: str, proxy: str, timeout: int) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in GEMINI_HOSTS:
        raise ValueError("només enllaços compartits de Gemini")
    proxy_parts = urlsplit(f"http://{proxy}")
    if proxy_parts.hostname not in ("127.0.0.1", "::1") or not proxy_parts.port:
        raise ValueError("El proxy debe ser local")
    if output.exists():
        raise ValueError("El destino ya existe")
    port = free_port()
    container = "recursos-capture-" + uuid.uuid4().hex
    command = [
        "docker", "run", "--rm", "-d", "--name", container, "--network=host", "--read-only",
        "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=512",
        "--memory=768m", "--cpus=1", "--user", f"{os.getuid()}:{os.getgid()}",
        "--env", "HOME=/tmp", "--env", "XDG_CONFIG_HOME=/tmp/config", "--env", "XDG_CACHE_HOME=/tmp/cache",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m,mode=1777", "--shm-size=128m", image,
        "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
        "--hide-scrollbars", "--mute-audio", "--no-first-run", "--disable-background-networking",
        "--user-data-dir=/tmp/chrome", "--window-size=1280,720", "--lang=ca",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        f"--proxy-server=http://{proxy}",
        "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={port}", "about:blank",
    ]
    try:
        subprocess.run(command, check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + timeout
        ws_url = page_socket(port, deadline)
        data = asyncio.run(asyncio.wait_for(drive(ws_url, url), max(10, deadline - time.monotonic())))
    finally:
        subprocess.run(["docker", "rm", "-f", container], timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    with tempfile.NamedTemporaryFile(suffix=".png") as temporary:
        temporary.write(data)
        temporary.flush()
        with Image.open(temporary.name) as picture:
            picture.verify()
        with Image.open(temporary.name) as picture:
            if picture.format != "PNG" or picture.width < 300 or picture.height < 200:
                raise RuntimeError("Captura inválida")
            if max(ImageStat.Stat(picture.convert("RGB").resize((64, 64))).stddev) < 3:
                raise RuntimeError("La captura está vacía")
    output.write_bytes(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("output", type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--proxy", required=True, help="127.0.0.1:puerto (proxy en mode PROXY_ALLOW_ANY_PUBLIC)")
    parser.add_argument("--timeout", type=int, default=50)
    args = parser.parse_args()
    try:
        capture(args.url, args.output.resolve(), args.image, args.proxy, args.timeout)
    except LookupError as exc:
        print(f"NO_RESOURCE: {exc}", flush=True)
        raise SystemExit(NOT_RESOURCE)
