from __future__ import annotations

import math

from .raster import Raster, make_raster


def fill_rect(raster: Raster, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int, int]) -> None:
    x0 = max(0, x0)
    y0 = max(0, y0)
    x1 = min(raster.width - 1, x1)
    y1 = min(raster.height - 1, y1)
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            raster.set_pixel(x, y, color)


def draw_line(
    raster: Raster,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: tuple[int, int, int, int],
    thickness: int = 1,
) -> None:
    dx = abs(x1 - x0)
    dy = -abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    error = dx + dy
    x, y = x0, y0
    radius = thickness // 2
    while True:
        for oy in range(-radius, radius + 1):
            for ox in range(-radius, radius + 1):
                px, py = x + ox, y + oy
                if 0 <= px < raster.width and 0 <= py < raster.height:
                    raster.set_pixel(px, py, color)
        if x == x1 and y == y1:
            break
        e2 = 2 * error
        if e2 >= dy:
            error += dy
            x += sx
        if e2 <= dx:
            error += dx
            y += sy


def draw_antialiased_circle(
    raster: Raster,
    center_x: int,
    center_y: int,
    radius: int,
    color: tuple[int, int, int],
    maximum_alpha: int = 220,
) -> None:
    for y in range(center_y - radius - 1, center_y + radius + 2):
        for x in range(center_x - radius - 1, center_x + radius + 2):
            if not (0 <= x < raster.width and 0 <= y < raster.height):
                continue
            distance = math.hypot(x - center_x, y - center_y)
            coverage = max(0.0, min(1.0, radius + 0.5 - distance))
            alpha = int(round(maximum_alpha * coverage))
            if alpha > 0:
                raster.set_pixel(x, y, (color[0], color[1], color[2], alpha))


def make_demo_raster(width: int = 96, height: int = 64) -> tuple[Raster, list[dict]]:
    raster = make_raster(width, height, 4, 8)

    for y in range(height):
        for x in range(width):
            red = (x * 255) // (width - 1)
            green = (y * 255) // (height - 1)
            blue = ((x + y) * 255) // (width + height - 2)
            raster.set_pixel(x, y, (red, green, blue, 255))

    fill_rect(raster, 6, 6, 28, 22, (214, 48, 64, 255))
    fill_rect(raster, 6, 26, 22, 42, (32, 86, 220, 255))
    fill_rect(raster, 70, 8, 88, 20, (28, 176, 92, 255))
    fill_rect(raster, 70, 42, 88, 56, (245, 196, 42, 255))
    draw_line(raster, 10, 52, 86, 12, (18, 18, 24, 255), thickness=2)

    draw_antialiased_circle(raster, 48, 32, 19, (64, 140, 238), maximum_alpha=225)
    draw_antialiased_circle(raster, 18, 52, 8, (255, 255, 255), maximum_alpha=180)

    probe_points = [
        {"x": 47, "y": 32, "label": "A", "reason": "left pixel in correction block (2,2)"},
        {"x": 48, "y": 32, "label": "B", "reason": "right pixel in correction block (3,2)"},
    ]
    raster.set_pixel(47, 32, (12, 200, 80, 137))
    raster.set_pixel(48, 32, (24, 180, 90, 138))
    return raster, probe_points


def make_extended_raster(width: int = 16, height: int = 8) -> Raster:
    raster = make_raster(width, height, 4, 16)
    special = [0, 1, 255, 256, 1000, 32767, 65534, 65535]
    for y in range(height):
        for x in range(width):
            base = (x * 65535) // (width - 1)
            vertical = (y * 65535) // (height - 1)
            raster.set_pixel(x, y, (base, vertical, (base + vertical) & 0xFFFF, 65535))
    for index, value in enumerate(special):
        x = index % width
        y = index // width
        if y < height:
            raster.set_pixel(x, y, (value, value, value, value))
    return raster


def make_sharp_raster(width: int = 32, height: int = 32) -> Raster:
    raster = make_raster(width, height, 4, 8)
    for y in range(height):
        for x in range(width):
            raster.set_pixel(x, y, (0, 0, 0, 255))
    fill_rect(raster, 4, 4, 15, 15, (255, 255, 255, 255))
    fill_rect(raster, 16, 16, 27, 27, (255, 0, 0, 255))
    draw_line(raster, 0, 31, 31, 0, (0, 255, 0, 255), thickness=1)
    raster.set_pixel(16, 15, (0, 0, 255, 128))
    raster.set_pixel(16, 16, (0, 0, 255, 129))
    return raster
