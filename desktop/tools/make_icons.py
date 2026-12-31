"""Draw the Elamness mark for the app, web screen, tray and Windows installer.

Run from desktop/:  uv run --with pillow python tools/make_icons.py
Then:               npx tauri icon src-tauri/icons/app-icon.png -o src-tauri/icons
"""

from pathlib import Path

from PIL import Image, ImageDraw

DESKTOP = Path(__file__).resolve().parents[1]
OUT = DESKTOP / "src-tauri" / "icons"
SCALE = 3  # Draw large, then shrink, for smooth edges.
BLUE, NIGHT = (75, 98, 192), (33, 46, 102)
INK, AMBER = (249, 251, 255), (255, 190, 75)

Color = tuple[int, int, int]
Box = tuple[float, float, float, float]


def blend(start: Color, end: Color, amount: float) -> Color:
    """Mix two colors for the tile and installer background."""
    return (
        round(start[0] + (end[0] - start[0]) * amount),
        round(start[1] + (end[1] - start[1]) * amount),
        round(start[2] + (end[2] - start[2]) * amount),
    )


def gradient(width: int, height: int) -> Image.Image:
    """Draw the blue field shared by the tile and installer."""
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for y in range(height):
        draw.line((0, y, width - 1, y), fill=blend(BLUE, NIGHT, y / (height - 1)))
    return image


def mark(draw: ImageDraw.ImageDraw, box: Box, ink: Color, dot: Color) -> None:
    """Draw an E with three lanes and a dot for the one that needs review."""
    x0, y0, x1, y1 = box
    width, height = x1 - x0, y1 - y0
    stroke = height * 0.20
    radius = stroke / 2
    step = (height - stroke) / 2

    draw.rounded_rectangle((x0, y0, x0 + stroke, y1), radius=radius, fill=ink)
    for row, length in enumerate((1.0, 0.56, 0.85)):
        top = y0 + row * step
        draw.rounded_rectangle(
            (x0, top, x0 + width * length, top + stroke), radius=radius, fill=ink
        )

    cx, cy = x0 + width * 0.85, y0 + height / 2
    dot_radius = stroke * 0.58
    draw.ellipse((cx - dot_radius, cy - dot_radius, cx + dot_radius, cy + dot_radius), fill=dot)


def app_icons() -> None:
    """Save the padded native icon and a compact tile for small UI uses."""
    size = 832 * SCALE
    tile = gradient(size, size)
    mark(ImageDraw.Draw(tile), (size * 0.225, size * 0.23, size * 0.775, size * 0.77), INK, AMBER)
    mask = Image.new("L", tile.size)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=184 * SCALE, fill=255)
    tile.putalpha(mask)

    app = Image.new("RGBA", (1024 * SCALE, 1024 * SCALE))
    app.paste(tile, (96 * SCALE, 96 * SCALE))
    app.resize((1024, 1024), Image.Resampling.LANCZOS).save(OUT / "app-icon.png", optimize=True)

    compact = tile.resize((64, 64), Image.Resampling.LANCZOS)
    for folder in (DESKTOP / "ui", DESKTOP.parent / "src" / "elamness" / "web"):
        compact.save(folder / "mark.png", optimize=True)


def tray_icon() -> None:
    """Draw a monochrome 2x template for the macOS menu bar to tint."""
    size = 44 * SCALE
    image = Image.new("RGBA", (size, size))
    black = (0, 0, 0)
    mark(ImageDraw.Draw(image), (7 * SCALE, 7 * SCALE, 37 * SCALE, 37 * SCALE), black, black)
    image.resize((44, 44), Image.Resampling.LANCZOS).save(OUT / "tray.png", optimize=True)


def installer_picture() -> None:
    """Draw the sidebar at the size and color depth required by NSIS."""
    width, height = 164 * SCALE, 314 * SCALE
    image = gradient(width, height)
    draw = ImageDraw.Draw(image)
    mark(draw, (42 * SCALE, 56 * SCALE, 122 * SCALE, 134 * SCALE), INK, AMBER)

    for row, end in enumerate((132, 88, 116)):
        top = (204 + row * 22) * SCALE
        ink = blend(blend(BLUE, NIGHT, top / height), INK, 0.22)
        draw.rounded_rectangle(
            (32 * SCALE, top, end * SCALE, top + 8 * SCALE), radius=4 * SCALE, fill=ink
        )
    image.resize((164, 314), Image.Resampling.LANCZOS).save(OUT / "installer.bmp")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    app_icons()
    tray_icon()
    installer_picture()
