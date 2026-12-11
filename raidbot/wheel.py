"""Draws the raffle wheel as a short spinning animation (GIF) plus a still of where it stopped.

Only draws: who wins is decided before this runs (see raffle.py). Every ticket is its own
thin slice, scattered around the wheel, in its owner's colour.
"""

import io
import math
import random

from PIL import Image, ImageDraw, ImageFont

W, H = 500, 620
R = 222                       # wheel radius
CX, CY = W // 2, 64 + R + 8   # wheel centre
BG = (23, 33, 43)             # close to Telegram's dark background
WHITE = (255, 255, 255)
PALETTE = [
    (239, 83, 80), (66, 165, 245), (102, 187, 106), (255, 167, 38), (171, 71, 188),
    (38, 198, 218), (236, 64, 122), (192, 202, 51), (141, 110, 99), (120, 144, 156),
    (255, 112, 67), (92, 107, 192), (0, 150, 136), (255, 202, 40), (126, 87, 194),
    (139, 195, 74),
]
SPIN_FRAMES = 54
FRAME_MS = 80
FINAL_MS = 6000
TURNS = 5
SPIN_SECONDS = SPIN_FRAMES * FRAME_MS / 1000  # how long the spin itself takes to watch


def _font(size: int):
    return ImageFont.load_default(size=size)  # built into Pillow, no system fonts needed


def short(name: str, limit: int) -> str:
    return name if len(name) <= limit else name[:limit - 1] + "…"


def scatter(owners: list, rng: random.Random) -> list[int]:
    """Positions of the tickets around the wheel: a shuffled list of ticket indexes, arranged so
    one person's tickets are rarely side by side."""
    order = list(range(len(owners)))
    rng.shuffle(order)
    n = len(order)
    for _ in range(4):
        moved = False
        for i in range(n):
            j = (i + 1) % n
            if n < 3 or owners[order[i]] != owners[order[j]]:
                continue
            same = owners[order[i]]
            for k in range(n):
                if (owners[order[k]] != same and owners[order[k - 1]] != same
                        and owners[order[(k + 1) % n]] != same):
                    order[j], order[k] = order[k], order[j]
                    moved = True
                    break
        if not moved:
            break
    return order


def _draw_wheel(labels: list[str], colors: list[tuple]) -> Image.Image:
    """The wheel at rest: slice 0 starts at 12 o'clock, going clockwise."""
    size = 2 * R + 4
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    n = len(labels)
    step = 360 / n
    c = size / 2
    for i in range(n):
        a0 = -90 + i * step  # PIL angles: 0 is 3 o'clock, clockwise
        if n == 1:
            d.ellipse([2, 2, size - 2, size - 2], fill=colors[i])
        else:
            d.pieslice([2, 2, size - 2, size - 2], a0, a0 + step, fill=colors[i], outline=BG, width=1)
    fsize = max(9, min(18, int(2 * math.pi * R * 0.7 / n) - 2))
    f = _font(fsize)
    for i, label in enumerate(labels):
        mid = -90 + (i + 0.5) * step
        text = short(label, 11)
        tw = int(d.textlength(text, font=f)) + 4
        txt = Image.new("RGBA", (tw, fsize + 6), (0, 0, 0, 0))
        ImageDraw.Draw(txt).text((2, 1), text, font=f, fill=WHITE, stroke_width=1, stroke_fill=(0, 0, 0))
        m = mid % 360
        turn = -mid if (m >= 270 or m <= 90) else 180 - mid  # never upside down
        rot = txt.rotate(turn, expand=True, resample=Image.BICUBIC)
        rr = R * 0.70
        x = c + rr * math.cos(math.radians(mid)) - rot.width / 2
        y = c + rr * math.sin(math.radians(mid)) - rot.height / 2
        img.alpha_composite(rot, (int(x), int(y)))
    d.ellipse([1, 1, size - 1, size - 1], outline=WHITE, width=4)
    d.ellipse([c - 34, c - 34, c + 34, c + 34], fill=BG, outline=WHITE, width=3)
    return img


def _frame(wheel: Image.Image, angle: float, title: str, line: str, color: tuple,
           sub: str = "", winner: bool = False) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((W / 2, 28), title, font=_font(24), fill=WHITE, anchor="mm")
    rotated = wheel.rotate(-angle, resample=Image.BICUBIC)  # positive angle turns it clockwise
    img.paste(rotated, (CX - wheel.width // 2, CY - wheel.height // 2), rotated)
    top = CY - R - 4
    d.polygon([(CX - 16, top - 22), (CX + 16, top - 22), (CX, top + 18)], fill=WHITE, outline=BG)
    d.text((CX, CY), "SPIN", font=_font(15), fill=WHITE, anchor="mm")
    y = H - 80
    if winner:
        d.rounded_rectangle([40, y - 26, W - 40, y + 26], 14, fill=color)
        d.text((W / 2, y), line, font=_font(26), fill=WHITE, anchor="mm")
        d.text((W / 2, y + 48), sub, font=_font(20), fill=WHITE, anchor="mm")
    else:
        d.text((W / 2, y), line, font=_font(26), fill=color, anchor="mm")
    return img


def _under_pointer(n: int, angle: float) -> int:
    """The slice under the pointer at the top once the wheel has turned `angle` degrees clockwise."""
    return int(((-angle) % 360) // (360 / n)) % n


def render_spin(owners: list, names: dict, colors: dict, win_ticket: int, title: str,
                rng: random.Random) -> tuple[bytes, bytes]:
    """Spin a wheel of tickets and stop on `win_ticket`.

    owners: who holds each ticket (any hashable id), names/colors: per owner.
    Returns (GIF of the spin, PNG of where it stopped).
    """
    order = scatter(owners, rng)
    n = len(order)
    labels = [names[owners[t]] for t in order]
    wheel = _draw_wheel(labels, [colors[owners[t]] for t in order])
    step = 360 / n
    slot = order.index(win_ticket)
    target = -((slot + rng.uniform(0.25, 0.75)) * step) % 360
    total = 360 * TURNS + target
    assert _under_pointer(n, total) == slot

    winner = owners[win_ticket]
    held = sum(1 for o in owners if o == winner)
    final = _frame(wheel, total, title, f"WINNER: {short(names[winner], 18)}", colors[winner],
                   f"{held} ticket{'' if held == 1 else 's'} out of {n}", winner=True)
    pal = final.quantize(colors=128, method=Image.Quantize.MEDIANCUT)
    frames, durations = [], []
    for k in range(SPIN_FRAMES + 1):
        eased = 1 - (1 - k / SPIN_FRAMES) ** 3  # fast start, slow finish
        angle = total * eased
        owner = owners[order[_under_pointer(n, angle)]]
        frame = _frame(wheel, angle, title, short(names[owner], 18), colors[owner])
        frames.append(frame.quantize(palette=pal, dither=Image.Dither.NONE))
        durations.append(FRAME_MS)
    frames.append(final.quantize(palette=pal, dither=Image.Dither.NONE))
    durations.append(FINAL_MS)
    gif = io.BytesIO()
    frames[0].save(gif, format="GIF", save_all=True, append_images=frames[1:], duration=durations,
                   loop=0, optimize=True)
    png = io.BytesIO()
    final.save(png, format="PNG", optimize=True)
    return gif.getvalue(), png.getvalue()
