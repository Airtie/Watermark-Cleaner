"""Draws the app icon and writes AppIcon.icns. Developer tool: the finished .icns is already in the
project, so nobody needs to run this. Needs Pillow:  python3 make_icon.py
"""
import io
import struct
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

S = 2048  # draw big, shrink for smoothness


def draw() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # Rounded square with a vertical gradient (macOS icon grid: ~824/1024 of the canvas)
    m = int(S * 0.098)
    box = (m, m, S - m, S - m)
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    top, bottom = (36, 99, 235), (14, 165, 140)
    for y in range(S):
        t = y / S
        gd.line([(0, y), (S, y)], fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) + (255,))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=int(S * 0.185), fill=255)
    img.paste(grad, (0, 0), mask)

    # soft shadow under the page
    sh = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((int(S * .30), int(S * .20), int(S * .70), int(S * .80)), radius=int(S * .03), fill=(0, 0, 0, 90))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(S * 0.02)), (0, int(S * 0.012)))

    d = ImageDraw.Draw(img)
    px0, py0, px1, py1 = int(S * .30), int(S * .19), int(S * .70), int(S * .79)
    fold = int(S * .10)
    page = [(px0, py0), (px1 - fold, py0), (px1, py0 + fold), (px1, py1), (px0, py1)]
    d.polygon(page, fill=(255, 255, 255, 255))
    d.polygon([(px1 - fold, py0), (px1 - fold, py0 + fold), (px1, py0 + fold)], fill=(214, 224, 240, 255))
    # text lines
    for i, w in enumerate((0.62, 0.50, 0.56, 0.40)):
        y = int(S * (0.31 + i * 0.065))
        d.rounded_rectangle((px0 + int(S * .045), y, px0 + int(S * .045) + int((px1 - px0 - S * .09) * w), y + int(S * .020)),
                            radius=int(S * .01), fill=(190, 202, 222, 255))
    # faded diagonal "watermark" band being wiped away
    band = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bd = ImageDraw.Draw(band)
    bd.rounded_rectangle((int(S * .26), int(S * .45), int(S * .74), int(S * .53)), radius=int(S * .04), fill=(36, 99, 235, 70))
    band = band.rotate(28, center=(S // 2, int(S * .49)), resample=Image.BICUBIC)
    clip = Image.new("L", (S, S), 0)
    ImageDraw.Draw(clip).polygon(page, fill=255)
    img.paste(band, (0, 0), Image.composite(band.split()[3], Image.new("L", (S, S), 0), clip))
    # green check badge
    cx, cy, r = int(S * .62), int(S * .70), int(S * .135)
    d.ellipse((cx - r - 14, cy - r - 14, cx + r + 14, cy + r + 14), fill=(255, 255, 255, 255))
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(22, 163, 74, 255))
    d.line([(cx - r * .45, cy + r * .02), (cx - r * .10, cy + r * .38), (cx + r * .50, cy - r * .32)],
           fill=(255, 255, 255, 255), width=int(S * .032), joint="curve")
    for p in ((cx - r * .45, cy + r * .02), (cx + r * .50, cy - r * .32)):
        rr = S * .016
        d.ellipse((p[0] - rr, p[1] - rr, p[0] + rr, p[1] + rr), fill=(255, 255, 255, 255))
    return img.resize((1024, 1024), Image.LANCZOS)


def png_bytes(img: Image.Image, size: int) -> bytes:
    buf = io.BytesIO()
    img.resize((size, size), Image.LANCZOS).save(buf, "PNG", optimize=True)
    return buf.getvalue()


def write_icns(img: Image.Image, path: Path) -> None:
    # type code -> pixel size (PNG payloads; supported since macOS 10.7)
    entries = [(b"icp4", 16), (b"icp5", 32), (b"icp6", 64), (b"ic07", 128), (b"ic08", 256), (b"ic09", 512),
               (b"ic10", 1024), (b"ic11", 32), (b"ic12", 64), (b"ic13", 256), (b"ic14", 512)]
    body = b"".join(t + struct.pack(">I", 8 + len(p)) + p for t, p in ((t, png_bytes(img, s)) for t, s in entries))
    path.write_bytes(b"icns" + struct.pack(">I", 8 + len(body)) + body)


if __name__ == "__main__":
    here = Path(__file__).parent
    icon = draw()
    icon.save(here / "icon-1024.png")
    write_icns(icon, here / "AppIcon.icns")
    print("wrote", here / "AppIcon.icns")
