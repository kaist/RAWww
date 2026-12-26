## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Чистая математика слоёв ретуши без ONNX Runtime.

Порт функций `retouch_core` из Фотокора: обратная функция soft-light,
8-связные компоненты маски дефектов, масштаб рабочего кадра и блендинг Heal.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np
from PIL import Image


@dataclass
class Component:
    """8-связный компонент бинарной маски в координатах рабочего кадра."""

    x0: int
    y0: int
    x1: int
    y1: int
    pixels: list[tuple[int, int]]


def _round_half_up(value: float) -> int:
    return int(math.floor(float(value) + 0.5))


def inverse_soft_light(base: np.ndarray, target: np.ndarray) -> np.ndarray:
    """Обратная к Retouch4me soft-light: значение слоя L (0..1) для target.

    Формула совпадает с `inverse_soft_light` в `engine/retouch/src/finish.rs`.
    """
    b = np.clip(np.asarray(base, dtype=np.float32), 0.0, 1.0)
    y = np.clip(np.asarray(target, dtype=np.float32), 0.0, 1.0)
    eps = np.float32(1e-6)
    brighter = y > b + eps
    darker = y < b - eps
    sqrt_b = np.sqrt(b)
    bright_den = np.float32(2.0) * sqrt_b - np.float32(2.0) * b
    with np.errstate(divide="ignore", invalid="ignore"):
        bright = np.where(
            np.abs(bright_den) < 1e-9,
            np.float32(1.0),
            (y - np.float32(2.0) * b + sqrt_b) / bright_den,
        )
        dark_den = np.float32(2.0) * b * (np.float32(1.0) - b)
        dark = np.where(
            np.abs(dark_den) < 1e-9,
            np.float32(0.0),
            (y - b * b) / dark_den,
        )
    layer = np.where(brighter, bright, np.where(darker, dark, np.float32(0.5)))
    return np.clip(layer, 0.0, 1.0).astype(np.float32)


def blend_heal(target: np.ndarray, healed: np.ndarray, mask: np.ndarray, strength: float) -> None:
    """Вписывает healed-пиксели через бинарную маску с прозрачностью 0..1."""
    strength = float(np.clip(strength, 0.0, 1.0))
    if strength <= 0.0:
        return
    selected = mask != 0
    if not selected.any():
        return
    if strength >= 0.999:
        target[selected] = healed[selected]
        return
    base = target[selected].astype(np.float32)
    fixed = healed[selected].astype(np.float32)
    mixed = base + (fixed - base) * np.float32(strength)
    target[selected] = np.clip(mixed, 0.0, 255.0).astype(np.uint8)


def heal_zoom(full_height: int, face_heights: list[float], target_px: float) -> float:
    """Масштаб рабочего кадра под высоту лица (порт `heal_zoom`, Auto)."""
    values = [float(h) for h in face_heights if math.isfinite(float(h)) and float(h) >= 1.0]
    if values:
        face_h = float(np.median(np.asarray(values, dtype=np.float32)))
    else:
        face_h = float(full_height) * 0.20
    face_h = max(face_h, 1.0)
    return min(max(float(target_px) / face_h, 0.02), 16.0)


def work_size(crop_w: int, crop_h: int, zoom: float, max_pixels: int) -> tuple[int, int]:
    """Ограничивает рабочий кадр детектора по пикселям (как `work_size`)."""
    scale = max(float(zoom), 0.01)
    width = max(1, _round_half_up(crop_w * scale))
    height = max(1, _round_half_up(crop_h * scale))
    pixels = width * height
    if pixels > max_pixels:
        scale *= math.sqrt(max_pixels / float(pixels))
        width = max(1, _round_half_up(crop_w * scale))
        height = max(1, _round_half_up(crop_h * scale))
    return width, height


def skin_region(mask: np.ndarray, width: int, height: int, margin: int):
    """Bounding box ненулевой кожи на уменьшении до 256 px плюс отступ.

    Возвращает `(x0, y0, x1, y1)` или `None`; повторяет `skin_region` из
    `engine/retouch/src/image.rs`, включая порог 8 у уменьшенной маски.
    """
    sw = min(width, 256)
    sh = min(height, 256)
    if sw == width and sh == height:
        small = mask
    else:
        small = np.asarray(
            Image.fromarray(mask, "L").resize((sw, sh), Image.Resampling.BOX),
            dtype=np.uint8,
        )
    ys, xs = np.nonzero(small >= 8)
    if not len(xs):
        return None
    min_x = int(xs.min())
    max_x = int(xs.max())
    min_y = int(ys.min())
    max_y = int(ys.max())
    x0 = max(0, (min_x * width) // sw - margin)
    y0 = max(0, (min_y * height) // sh - margin)
    x1 = min(width, ((max_x + 1) * width + sw - 1) // sw + margin)
    y1 = min(height, ((max_y + 1) * height + sh - 1) // sh + margin)
    return x0, y0, x1, y1


def components(binary: np.ndarray) -> list[Component]:
    """8-связные компоненты булевой маски (порт `components` из heal.rs)."""
    height, width = binary.shape
    if not binary.any():
        return []
    flat = np.flatnonzero(binary.ravel())
    if not len(flat):
        return []
    visited = bytearray(width * height)
    # Битовый массив удобнее bytearray для проверки соседей без NumPy-индексации.
    mask = bytearray(binary.astype(np.uint8).ravel().tobytes())
    result: list[Component] = []
    for start_value in flat:
        start = int(start_value)
        if visited[start]:
            continue
        visited[start] = 1
        stack = [start]
        pixels: list[tuple[int, int]] = []
        sx = start % width
        sy = start // width
        x0 = x1 = sx
        y0 = y1 = sy
        while stack:
            index = stack.pop()
            cy = index // width
            cx = index - cy * width
            pixels.append((cx, cy))
            if cx < x0:
                x0 = cx
            if cx > x1:
                x1 = cx
            if cy < y0:
                y0 = cy
            if cy > y1:
                y1 = cy
            for dy in (-1, 0, 1):
                ny = cy + dy
                if ny < 0 or ny >= height:
                    continue
                row = ny * width
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nx = cx + dx
                    if nx < 0 or nx >= width:
                        continue
                    nidx = row + nx
                    if mask[nidx] and not visited[nidx]:
                        visited[nidx] = 1
                        stack.append(nidx)
        result.append(Component(x0, y0, x1, y1, pixels))
    return result
