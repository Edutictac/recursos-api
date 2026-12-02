#!/usr/bin/env python3
"""Capture a public web ZIP in a networkless, disposable browser container.

This is the capture primitive, not a scheduler or catalogue publisher. The caller
must supply an already downloaded public ZIP and decide whether to publish it.
"""
import argparse
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tempfile
import uuid
import zipfile

MAX_ARCHIVE = 20 * 1024 * 1024
MAX_EXPANDED = 100 * 1024 * 1024
MAX_FILES = 2000


def unpack(source: Path, destination: Path) -> str:
    if source.stat().st_size > MAX_ARCHIVE:
        raise ValueError("El ZIP supera el tamaño permitido")
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_FILES or sum(e.file_size for e in entries) > MAX_EXPANDED:
            raise ValueError("El ZIP descomprimido supera los límites")
        names = set()
        for info in entries:
            name = info.filename
            path = PurePosixPath(name)
            mode = info.external_attr >> 16
            if (not name or "\\" in name or path.is_absolute() or ".." in path.parts
                    or len(path.parts) > 16 or stat.S_ISLNK(mode) or name in names):
                raise ValueError("El ZIP contiene rutas no permitidas")
            names.add(name)
        html = [e.filename for e in entries if not e.is_dir() and PurePosixPath(e.filename).name.lower() == "index.html"]
        if len(html) != 1 or len(PurePosixPath(html[0]).parts) > 2:
            raise ValueError("Se necesita un único index.html en la raíz o una carpeta")
        for info in entries:
            target = destination.joinpath(*PurePosixPath(info.filename).parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as inp, target.open("xb") as out:
                    while chunk := inp.read(65536):
                        out.write(chunk)
        return html[0]


def capture(source: Path, output: Path, image: str, timeout: int) -> None:
    if output.exists():
        raise ValueError("El destino ya existe")
    with tempfile.TemporaryDirectory(prefix="recursos-capture-") as temp:
        base = Path(temp)
        source_dir, output_dir = base / "input", base / "output"
        source_dir.mkdir(mode=0o755)
        output_dir.mkdir(mode=0o777)
        # Docker accede al árbol, pero no a ficheros del usuario fuera del ZIP.
        os.chmod(base, 0o711)
        entry = unpack(source, source_dir)
        os.chmod(output_dir, 0o777)
        container = "recursos-capture-" + uuid.uuid4().hex
        command = ["docker", "run", "--rm", "--name", container, "--network=none", "--read-only",
                   "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=128",
                   "--memory=768m", "--cpus=1", "--user", f"{os.getuid()}:{os.getgid()}",
                   "--env", "HOME=/tmp", "--env", "XDG_CONFIG_HOME=/tmp/config", "--env", "XDG_CACHE_HOME=/tmp/cache",
                   "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m,mode=1777", "--shm-size=128m",
                   "--mount", f"type=bind,src={source_dir},dst=/input,readonly",
                   "--mount", f"type=bind,src={output_dir},dst=/output", image,
                   "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                   "--hide-scrollbars", "--mute-audio", "--no-first-run", "--disable-background-networking",
                   "--user-data-dir=/tmp/chrome", "--window-size=1280,720", "--virtual-time-budget=5000",
                   "--screenshot=/output/capture.png", "file:///input/" + entry]
        try:
            result = subprocess.run(command, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            subprocess.run(["docker", "rm", "-f", container], timeout=15,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        generated = output_dir / "capture.png"
        if result.returncode or not generated.is_file() or generated.stat().st_size < 1000:
            raise RuntimeError("No se ha podido generar la captura")
        # Validar que Chromium ha producido PNG y que no es una página uniforme.
        from PIL import Image, ImageStat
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
    parser.add_argument("zip", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--image", required=True, help="Imagen Docker de captura")
    parser.add_argument("--timeout", type=int, default=45)
    args = parser.parse_args()
    capture(args.zip.resolve(), args.output.resolve(), args.image, args.timeout)
