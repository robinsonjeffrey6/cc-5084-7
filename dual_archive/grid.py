from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    width: int
    height: int

    @property
    def x1(self) -> int:
        return self.x + self.width

    @property
    def y1(self) -> int:
        return self.y + self.height

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.x1 and self.y <= y < self.y1

    def intersection(self, other: "Rect") -> "Rect | None":
        x0 = max(self.x, other.x)
        y0 = max(self.y, other.y)
        x1 = min(self.x1, other.x1)
        y1 = min(self.y1, other.y1)
        if x0 >= x1 or y0 >= y1:
            return None
        return Rect(x0, y0, x1 - x0, y1 - y0)

    def to_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


@dataclass(frozen=True)
class Grid:
    tile_width: int
    tile_height: int
    origin_x: int = 0
    origin_y: int = 0

    def tile_coordinates(self, x: int, y: int) -> tuple[int, int]:
        return (
            (x - self.origin_x) // self.tile_width,
            (y - self.origin_y) // self.tile_height,
        )

    def tile_rect(self, tx: int, ty: int, image_width: int, image_height: int) -> Rect:
        x0 = self.origin_x + tx * self.tile_width
        y0 = self.origin_y + ty * self.tile_height
        x1 = min(x0 + self.tile_width, image_width)
        y1 = min(y0 + self.tile_height, image_height)
        return Rect(x0, y0, max(0, x1 - x0), max(0, y1 - y0))

    def overlapping_tiles(self, rect: Rect) -> list[tuple[int, int]]:
        if rect.width <= 0 or rect.height <= 0:
            return []
        tx0, ty0 = self.tile_coordinates(rect.x, rect.y)
        tx1, ty1 = self.tile_coordinates(rect.x1 - 1, rect.y1 - 1)
        return [(tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]

    def expanded_region(self, rect: Rect, image_width: int, image_height: int) -> Rect:
        tiles = self.overlapping_tiles(rect)
        if not tiles:
            raise ValueError("rectangle does not overlap any grid tile")
        rects = [self.tile_rect(tx, ty, image_width, image_height) for tx, ty in tiles]
        x0 = min(item.x for item in rects)
        y0 = min(item.y for item in rects)
        x1 = max(item.x1 for item in rects)
        y1 = max(item.y1 for item in rects)
        return Rect(x0, y0, x1 - x0, y1 - y0)

    def to_dict(self) -> dict:
        return {
            "tile_width": self.tile_width,
            "tile_height": self.tile_height,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
        }


def correction_block_rect(
    bx: int, by: int, block_size: int, width: int, height: int
) -> Rect:
    x = bx * block_size
    y = by * block_size
    return Rect(x, y, min(block_size, width - x), min(block_size, height - y))


def correction_grid(width: int, height: int, block_size: int) -> Grid:
    return Grid(block_size, block_size, 0, 0)


def correction_block_count(width: int, height: int, block_size: int) -> tuple[int, int]:
    return (
        (width + block_size - 1) // block_size,
        (height + block_size - 1) // block_size,
    )
