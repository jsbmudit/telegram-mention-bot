"""Draws the raffle wheel. Each spin is a short MP4 clip (posted live, one by one); afterwards
the clips are joined into one video of the whole draw. If video can't be made at all, each
spin is a GIF instead. Every spin also gives a still of where the wheel stopped.

Only draws: who wins is decided before this runs (see raffle.py). Every ticket is its own
thin slice, scattered around the wheel, in its owner's colour.
"""

import io
import math
import os
import random
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFilter, ImageFont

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
    n = len(labels)
    step = 360 / n
    c = size / 2
    # Slices are drawn at 3x and scaled down, for smooth edges that don't flicker as the wheel turns.
    big = Image.new("RGBA", (size * 3, size * 3), (0, 0, 0, 0))
    bd = ImageDraw.Draw(big)
    for i in range(n):
        a0 = -90 + i * step  # PIL angles: 0 is 3 o'clock, clockwise
        box = [6, 6, size * 3 - 6, size * 3 - 6]
        if n == 1:
            bd.ellipse(box, fill=colors[i])
        else:
            bd.pieslice(box, a0, a0 + step, fill=colors[i])
    img = big.resize((size, size), Image.LANCZOS)
    d = ImageDraw.Draw(img)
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
    return img


def _frame(wheel: Image.Image, angle: float, title: str, line: str, color: tuple,
           sub: str = "", winner: bool = False, blur: float = 0) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((W / 2, 28), title, font=_font(24), fill=WHITE, anchor="mm")
    rotated = wheel.rotate(-angle, resample=Image.BICUBIC)  # positive angle turns it clockwise
    if blur >= 0.5:  # a fast-spinning wheel looks blurred, like a real one
        rotated = rotated.filter(ImageFilter.GaussianBlur(blur))
    img.paste(rotated, (CX - wheel.width // 2, CY - wheel.height // 2), rotated)
    # The rim, hub and pointer don't spin, so they're drawn on top, always sharp.
    d.ellipse([CX - R - 1, CY - R - 1, CX + R + 1, CY + R + 1], outline=WHITE, width=4)
    d.ellipse([CX - 34, CY - 34, CX + 34, CY + 34], fill=BG, outline=WHITE, width=3)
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


@dataclass
class Spin:
    """One spin of the wheel. owners: who holds each ticket on the wheel; names/colors: per owner."""
    owners: list
    names: dict
    colors: dict
    win_ticket: int
    title: str
    rng: random.Random


def _spin(spin: Spin):
    """(frames, final): a generator of RGB frames for the spin itself, then the still showing the winner."""
    order = scatter(spin.owners, spin.rng)
    n = len(order)
    names, colors, owners = spin.names, spin.colors, spin.owners
    wheel = _draw_wheel([names[owners[t]] for t in order], [colors[owners[t]] for t in order])
    step = 360 / n
    slot = order.index(spin.win_ticket)
    target = -((slot + spin.rng.uniform(0.25, 0.75)) * step) % 360
    total = 360 * TURNS + target
    assert _under_pointer(n, total) == slot

    winner = owners[spin.win_ticket]
    held = sum(1 for o in owners if o == winner)
    final = _frame(wheel, total, spin.title, f"WINNER: {short(names[winner], 18)}", colors[winner],
                   f"{held} ticket{'' if held == 1 else 's'} out of {n}", winner=True)

    def frames():
        for k in range(SPIN_FRAMES + 1):
            t = k / SPIN_FRAMES
            angle = total * (1 - (1 - t) ** 3)  # fast start, slow finish
            speed = 3 * total * (1 - t) ** 2 / SPIN_FRAMES  # degrees per frame right now
            owner = owners[order[_under_pointer(n, angle)]]
            yield _frame(wheel, angle, spin.title, short(names[owner], 18), colors[owner],
                         blur=min(3.0, speed / 12))

    return frames(), final


def render_spin(owners: list, names: dict, colors: dict, win_ticket: int, title: str,
                rng: random.Random) -> tuple[bytes, bytes]:
    """One spin as a GIF, plus a PNG of where it stopped. Used if the video can't be made."""
    frames, final = _spin(Spin(owners, names, colors, win_ticket, title, rng))
    pal = final.quantize(colors=128, method=Image.Quantize.MEDIANCUT)
    images = [f.quantize(palette=pal, dither=Image.Dither.NONE) for f in frames]
    images.append(final.quantize(palette=pal, dither=Image.Dither.NONE))
    durations = [FRAME_MS] * (len(images) - 1) + [FINAL_MS]
    gif = io.BytesIO()
    images[0].save(gif, format="GIF", save_all=True, append_images=images[1:], duration=durations,
                   loop=0, optimize=True)
    png = io.BytesIO()
    final.save(png, format="PNG", optimize=True)
    return gif.getvalue(), png.getvalue()


# ---------------------------------------------------------------- the whole draw as one video

HOLD_MS = 3000        # how long each winner stays on screen
CRF = 20              # video quality: lower is sharper and bigger
OPENING_MS = 3000
CLOSING_MS = 6000


class VideoError(Exception):
    pass


def ffmpeg_exe() -> str | None:
    """The video encoder: the system's ffmpeg, or the copy that comes with the imageio-ffmpeg package."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


CARD_LINES = 13  # most lines that fit on a card between the title and the footer


def card(title: str, lines: list[str], footer: str = "") -> Image.Image:
    """A plain card for the start and end of the video. Shows at most CARD_LINES lines."""
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.text((W / 2, 70), title, font=_font(34), fill=WHITE, anchor="mm")
    lines = lines[:CARD_LINES]
    size = 26 if len(lines) <= 8 else 20
    y = 140
    for line in lines:
        d.text((W / 2, y), line, font=_font(size), fill=WHITE, anchor="mm")
        y += size + 12
    if footer:
        d.text((W / 2, H - 40), footer, font=_font(18), fill=(170, 180, 190), anchor="mm")
    return img


def _encode(pieces) -> tuple[bytes, float]:
    """Encode (image, milliseconds) pieces as an MP4. Returns (video, length in seconds).

    Frames are streamed straight into the encoder, so memory stays low however long it is.
    Every clip is encoded the same way, so clips can be joined later without re-encoding.
    """
    exe = ffmpeg_exe()
    if not exe:
        raise VideoError("no video encoder (ffmpeg) found")
    frames_written = 0
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "clip.mp4")
        proc = subprocess.Popen(
            [exe, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
             "-r", f"{1000 / FRAME_MS:g}", "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(CRF),
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", out],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        try:
            for img, ms in pieces:
                data = img.tobytes()
                for _ in range(max(1, round(ms / FRAME_MS))):
                    proc.stdin.write(data)
                    frames_written += 1
            proc.stdin.close()
        except (BrokenPipeError, OSError) as e:
            proc.kill()
            raise VideoError(f"the video encoder stopped: {e}") from e
        err = proc.stderr.read().decode(errors="replace")[-300:]
        if proc.wait() != 0:
            raise VideoError(f"the video encoder failed: {err}")
        with open(out, "rb") as fh:
            return fh.read(), frames_written * FRAME_MS / 1000


def spin_clip(spin: Spin) -> tuple[bytes, bytes, float]:
    """One spin as a short MP4 that ends on the winner, plus a PNG still of the result.
    Returns (clip, still, clip length in seconds)."""
    frames, final = _spin(spin)
    clip, seconds = _encode([*((f, FRAME_MS) for f in frames), (final, HOLD_MS)])
    png = io.BytesIO()
    final.save(png, format="PNG", optimize=True)
    return clip, png.getvalue(), seconds


def card_clip(img: Image.Image, ms: int) -> tuple[bytes, float]:
    return _encode([(img, ms)])


def join_clips(clips: list[bytes]) -> bytes:
    """Put clips one after another in a single MP4, without re-encoding (so it's quick)."""
    exe = ffmpeg_exe()
    if not exe:
        raise VideoError("no video encoder (ffmpeg) found")
    with tempfile.TemporaryDirectory() as tmp:
        listing = []
        for i, clip in enumerate(clips):
            path = os.path.join(tmp, f"part{i:03d}.mp4")
            with open(path, "wb") as fh:
                fh.write(clip)
            listing.append(f"file '{path}'")
        list_path = os.path.join(tmp, "parts.txt")
        with open(list_path, "w") as fh:
            fh.write("\n".join(listing) + "\n")
        out = os.path.join(tmp, "draw.mp4")
        done = subprocess.run(
            [exe, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy",
             "-movflags", "+faststart", out],
            capture_output=True,
        )
        if done.returncode != 0:
            raise VideoError(f"joining the clips failed: {done.stderr.decode(errors='replace')[-300:]}")
        with open(out, "rb") as fh:
            return fh.read()


def render_video(spins: list[Spin], opening: Image.Image, closing: Image.Image) -> tuple[bytes, float]:
    """The whole draw in one go: opening card, every spin, closing card. Used by the server test run."""
    first, total = card_clip(opening, OPENING_MS)
    clips = [first]
    for spin in spins:
        clip, _, seconds = spin_clip(spin)
        clips.append(clip)
        total += seconds
    last, seconds = card_clip(closing, CLOSING_MS)
    clips.append(last)
    return join_clips(clips), total + seconds

if __name__ == "__main__":
    # A test run on the server: python -m raidbot.wheel
    # Makes a sample 12-prize draw video (10 people, 99 tickets) and says how long it took.
    import resource
    import time

    rng = random.Random(1)
    people = {i: (f"member{i}", 7 + i % 8) for i in range(1, 11)}
    pool = [uid for uid, (_, t) in people.items() for _ in range(t)]
    names = {uid: name for uid, (name, _) in people.items()}
    colors = {uid: PALETTE[uid % len(PALETTE)] for uid in people}
    spins = []
    for k in range(1, 13):
        pick = rng.randrange(len(pool))
        spins.append(Spin(list(pool), names, colors, pick, f"RAFFLE DRAW  ·  Prize {k} of 12", random.Random(k)))
        del pool[pick]
    started = time.time()
    video, seconds = render_video(spins, card("RAFFLE DRAW", ["Test run"]), card("WINNERS", ["Test run"]))
    out = os.path.join(tempfile.gettempdir(), "raffle_test.mp4")
    with open(out, "wb") as fh:
        fh.write(video)
    peak = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss + resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss) // 1024
    print(f"Made a {seconds:.0f} second video ({len(video) / 1e6:.1f} MB) in {time.time() - started:.0f} seconds, "
          f"using at most about {peak} MB of memory. Saved to {out}")
