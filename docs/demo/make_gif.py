"""Turn the frames from record.py into a GIF: headless Chrome renders each SVG, Pillow assembles.

python make_gif.py <frames dir> <out.gif> <render scale, e.g. 2>
"""

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
OUT_WIDTH = 1100
TYPE_S = 0.045
WORK_MIN_S = 0.12
# Agent turns are sped up: a frame shows for at most this long, however long it took live.
WORK_MAX_S = 0.3
CHROME_ATTEMPTS = 3


def rasterize(svg: Path, scale: float) -> Path:
    png = svg.with_suffix(".png")
    if png.exists():
        return png
    match = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', svg.read_text())
    if match is None:
        raise ValueError(f"{svg} has no viewBox")
    width, height = (float(value) for value in match.groups())
    html = svg.with_suffix(".html")
    html.write_text(
        '<html><body style="margin:0;background:#0b0d10">'
        f'<img src="{svg.name}" style="width:{width}px;height:{height}px;display:block">'
        "</body></html>"
    )
    command = [
        CHROME,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--force-device-scale-factor={scale}",
        f"--window-size={int(width)},{int(height)}",
        "--virtual-time-budget=3000",
        f"--screenshot={png}",
        html.as_uri(),
    ]
    # Headless Chrome now and then hangs on a page; a fresh attempt works.
    for _ in range(CHROME_ATTEMPTS):
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=30)
            return png
        except subprocess.TimeoutExpired:
            continue
    raise RuntimeError(f"Chrome kept hanging on {svg}")


def duration(frame: dict) -> float:
    if frame["kind"] == "type":
        base = TYPE_S
    elif frame["kind"] == "work":
        base = min(max(frame["real"], WORK_MIN_S), WORK_MAX_S)
    else:
        base = 0.1
    return base + frame["hold"]


def shared_palette(images: list[Image.Image]) -> Image.Image:
    """One palette for every frame, so unchanged pixels match and the GIF stores only changes."""
    sample = [*images[:: max(1, len(images) // 12)], images[-1]]
    montage = Image.new("RGB", (OUT_WIDTH, sum(image.height for image in sample)))
    top = 0
    for image in sample:
        montage.paste(image, (0, top))
        top += image.height
    return montage.quantize(colors=256, method=Image.Quantize.MEDIANCUT)


def main(frames_dir: Path, out: Path, scale: float) -> None:
    frames = json.loads((frames_dir / "frames.json").read_text())
    with ThreadPoolExecutor(6) as pool:
        pngs = list(pool.map(lambda frame: rasterize(frames_dir / frame["file"], scale), frames))
    scaled = []
    for png in pngs:
        image = Image.open(png).convert("RGB")
        size = (OUT_WIDTH, round(image.height * OUT_WIDTH / image.width))
        scaled.append(image.resize(size, Image.Resampling.LANCZOS))
    palette = shared_palette(scaled)
    images = [image.quantize(palette=palette, dither=Image.Dither.NONE) for image in scaled]
    images[0].save(
        out,
        save_all=True,
        append_images=images[1:],
        loop=0,
        optimize=True,
        disposal=1,
        duration=[round(duration(frame) * 1000) for frame in frames],
    )
    total = sum(duration(frame) for frame in frames)
    print(f"{len(images)} frames, {total:.1f}s, {out.stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3]))
