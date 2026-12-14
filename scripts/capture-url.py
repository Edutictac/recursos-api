#!/usr/bin/env python3
"""Capture a public activity page through an allowlist proxy.

Chromium has no direct DNS, runs in a disposable container and may only reach
the proxy, which in turn allows the hosts approved by the caller and never
private addresses.
"""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import uuid
from urllib.parse import urlsplit

from PIL import Image, ImageStat


def capture(url: str, output: Path, image: str, proxy: str, hosts: list[str], timeout: int,
            any_public: bool = False) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL no válida")
    if not any_public and parsed.hostname.lower() not in {h.lower() for h in hosts}:
        raise ValueError("host no permitido")
    proxy_parts = urlsplit(f"http://{proxy}")
    if proxy_parts.hostname not in ("127.0.0.1", "::1") or not proxy_parts.port:
        raise ValueError("El proxy debe ser local")
    if output.exists():
        raise ValueError("El destino ya existe")
    container = "recursos-capture-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="recursos-capture-") as temp:
        output_dir = Path(temp) / "output"
        output_dir.mkdir(mode=0o777)
        os.chmod(temp, 0o711)
        command = [
            "docker", "run", "--rm", "--name", container, "--network=host", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=512",
            "--memory=768m", "--cpus=1", "--user", f"{os.getuid()}:{os.getgid()}",
            "--env", "HOME=/tmp", "--env", "XDG_CONFIG_HOME=/tmp/config", "--env", "XDG_CACHE_HOME=/tmp/cache",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m,mode=1777", "--shm-size=128m",
            "--mount", f"type=bind,src={output_dir},dst=/output", image,
            "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
            "--hide-scrollbars", "--mute-audio", "--no-first-run", "--disable-background-networking", "--user-data-dir=/tmp/chrome", "--window-size=1280,720",
            "--virtual-time-budget=8000",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            f"--proxy-server=http://{proxy}",
            "--screenshot=/output/capture.png", url,
        ]
        try:
            result = subprocess.run(command, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            subprocess.run(["docker", "rm", "-f", container], timeout=15,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        generated = output_dir / "capture.png"
        if result.returncode or not generated.is_file() or generated.stat().st_size < 1000:
            raise RuntimeError("No se ha podido generar la captura")
        with Image.open(generated) as picture:
            picture.verify()
        with Image.open(generated) as picture:
            if picture.format != "PNG" or picture.width < 300 or picture.height < 200:
                raise RuntimeError("Captura inválida")
            if max(ImageStat.Stat(picture.convert("RGB").resize((64, 64))).stddev) < 3:
                raise RuntimeError("La captura está vacía")
        output.write_bytes(generated.read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("output", type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--proxy", required=True, help="127.0.0.1:puerto")
    parser.add_argument("--allow-host", action="append", default=[])
    parser.add_argument("--any-public", action="store_true",
                        help="qualsevol host públic: el proxy ha d'estar en mode PROXY_ALLOW_ANY_PUBLIC")
    parser.add_argument("--timeout", type=int, default=50)
    args = parser.parse_args()
    if not args.allow_host and not args.any_public:
        parser.error("cal --allow-host o --any-public")
    capture(args.url, args.output.resolve(), args.image, args.proxy, args.allow_host, args.timeout, args.any_public)
