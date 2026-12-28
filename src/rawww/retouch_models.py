## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Модельные этапы ретуши и их слоевое смешивание.

Порт Android-пайплайна Фотокора (Rust): Heal 120/133, Skin Tone, Mattifier и
Dodge & Burn работают на CPU через ONNX Runtime, а результат каждого этапа
хранится отдельным слоем. Силы ползунков меняют только прозрачность/смешивание
готовых слоёв, поэтому повторный инференс при движении ползунка не нужен.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import threading

import numpy as np
from PIL import Image

from .retouch_core_math import (
    StrengthField,
    blend_heal,
    components,
    heal_zoom,
    inverse_soft_light,
    skin_region,
    stage_active,
    work_size,
)


MODEL_FILES = {
    "segmenter": "selfie_multiclass_256x256.onnx",
    "face_parser": "face_parsing_resnet18.onnx",
    "clean_backdrop": "retouch_clean_backdrop.onnx",
    "clean_aux": "retouch_clean_backdrop_aux.onnx",
    "fabric_main": "retouch_fabric.onnx",
    "fabric_aux": "retouch_fabric_aux.onnx",
    "heal_det": "retouch_heal_det.ort",
    "heal_inpaint": "retouch_heal_inpaint.ort",
    "skin_tone": "retouch_skintone.ort",
    "mattifier": "retouch_mattifier.ort",
    "dodge_burn": "retouch_dodgeburn.ort",
    "gender": "retouch_gender.ort",
}

# Геометрия тайлов AILayers: модель видит окно 832×832, а перекрытие краёв
# задаёт запас вокруг рабочего ядра. Fabric и Clean Backdrop используют разные
# ядра и разные масштабы сетки (у Fabric он зависит от размера кадра).
TILE_WINDOW = 832
FABRIC_TILE_CORE = 512
FABRIC_TILE_MARGIN = 160
CLEAN_TILE_CORE = 448
CLEAN_TILE_MARGIN = 192
AUX_INPUT_SIZE = 256
CLEAN_SCALE_TILES = {"large": 3, "medium": 2, "small": 1}
FABRIC_SCALE_MODES = {"closeup": 1, "half_length": 2, "full_length": 3}

# Параметры рабочего кадра моделей совпадают с Android-версией.
SKIN_MODEL_TARGET_FACE_PX = 400.0
SKIN_WORK_MAX_PIXELS = 2_400_000
SKIN_MODEL_PAD = 32
DODGE_MODEL_PAD = 32
DODGE_WORK_MAX_PIXELS = 2_500_000
MAX_WORK_PIXELS = 2_400_000
MAX_HEAL_COMPONENTS = 160
HEAL_PATCH = 128
HEAL_SESSIONS = 4
HEAL_SENSITIVITY = 0.75
GENDER_INPUT_SIZE = 96
GENDER_FACE_SCALE = 1.5


@dataclass
class HealLayer:
    """Полный healed-кадр и бинарная маска дефектов 0/255."""

    image: np.ndarray
    mask: np.ndarray


@dataclass
class SkinToneLayer:
    """Soft-light слой Skin Tone в рабочем разрешении (offset = 2*L - 1)."""

    width: int
    height: int
    offsets: np.ndarray
    # Кэш увеличенных плоскостей для превью (только для небольших кадров).
    _resized: tuple[tuple[int, int], list[np.ndarray]] | None = field(
        default=None, init=False, repr=False
    )


@dataclass
class MattifierLayer:
    """RGBA-слой Mattifier, уже увеличенный до размера кадра."""

    layer: np.ndarray
    alpha: np.ndarray


@dataclass
class DodgeBurnLayer:
    """Одноканальная карта Dodge & Burn в рабочем разрешении."""

    width: int
    height: int
    mask: np.ndarray
    # Кэш увеличенной карты для превью (только для небольших кадров).
    _resized: tuple[tuple[int, int], np.ndarray] | None = field(
        default=None, init=False, repr=False
    )


@dataclass
class RgbaLayer:
    """Готовый RGBA-слой обычного смешивания (Fabric и Clean Backdrop).

    `image` — RGB uint8 кадра, `alpha` — маска 0/252/255: 252 на граничном
    пикселе соответствует альфе 0.99 из оригинального плагина.
    """

    image: np.ndarray
    alpha: np.ndarray


@dataclass
class RetouchCache:
    """Кэш слоёв для одного кадра; переживает движение ползунков в превью.

    При смене базиса (включении/выключении Clean Backdrop, Heal или Fabric)
    зависимые модельные слои сбрасываются: они считаются от полного результата
    предыдущих этапов. Слой Clean Backdrop и healed-кадр остаются в кэше и
    переиспользуются при возврате этапа. Scale/Automask меняют сам слой, поэтому
    их изменение тоже сбрасывает зависимые этапы.
    """

    clean: RgbaLayer | None = None
    clean_key: tuple[str, bool] | None = None
    clean_mask_key: bool | None = None
    fabric: RgbaLayer | None = None
    fabric_key: str | None = None
    fabric_mask_key: bool | None = None
    heal: HealLayer | None = None
    base_clean: bool | None = None
    base_heal: bool | None = None
    base_fabric: bool | None = None
    tone: SkinToneLayer | None = None
    mattifier: MattifierLayer | None = None
    dodge: DodgeBurnLayer | None = None


# ------------------------------------------------ Fabric и Clean Backdrop

def clean_tile_scale(scale: str) -> int:
    """Масштаб тайлов Clean Backdrop: крупные/средние/мелкие загрязнения → 3/2/1."""
    return CLEAN_SCALE_TILES.get(str(scale), CLEAN_SCALE_TILES["large"])


def fabric_auto_mode(prediction: float) -> int:
    """Определяет режим Fabric Auto по предсказанию aux-модели (как в плагине)."""
    value = float(prediction)
    if value > 0.25:
        return 1
    if value > 0.14:
        return 2
    if value > 0.001:
        return 3
    return 1


def fabric_tile_scale(
    width: int,
    height: int,
    scale: str,
    auto_prediction: float | None = None,
) -> int:
    """Масштаб тайлов Fabric: явный режим или Auto по размеру лица с кадра."""
    mode = FABRIC_SCALE_MODES.get(str(scale))
    if mode is None:
        mode = fabric_auto_mode(float(auto_prediction) if auto_prediction is not None else 0.0)
    average = (int(width) + int(height)) // 2
    return max(1, min(25, average // (500 * mode)))


def build_layer_alpha(active: np.ndarray) -> np.ndarray:
    """Собирает альфу RGBA-слоя: 255 внутри, 252 на границе, 0 снаружи.

    Граничный проход повторяет цикл плагина по плоскому индексу от W+1 до
    H*W-W-1: из-за этого пиксели у самого края кадра остаются без ореола, а
    соседство считается в том числе через границу строки. Это не ошибка порта:
    именно так оригинальный плагин формирует маску 0.99.
    """
    height, width = active.shape[:2]
    flat = np.ascontiguousarray(active, dtype=bool).reshape(-1)
    alpha = np.where(flat, 255, 0).astype(np.uint8)
    start = width + 1
    stop = height * width - width - 1
    if stop > start:
        neighbors = np.zeros(flat.size, dtype=bool)
        neighbors[start:stop] = (
            flat[start - 1:stop - 1]
            | flat[start + 1:stop + 1]
            | flat[start - width:stop - width]
            | flat[start + width:stop + width]
        )
        halo = neighbors & ~flat
        halo[:start] = False
        halo[stop:] = False
        alpha[halo] = 252
    return alpha.reshape(height, width)


def _area_downscale_256(rgb: np.ndarray) -> np.ndarray:
    """Точное усреднение по целым блокам кадра до 256×256 для aux-моделей.

    Повторяет `0x133510` из плагина: границы блоков — floor(src*i/dst), при
    выходе за край берётся крайний пиксель, веса внутри блока равные.
    """
    source = np.asarray(rgb)
    height, width = source.shape[:2]
    dst_w = dst_h = AUX_INPUT_SIZE

    def spans(length: int, target: int) -> tuple[np.ndarray, np.ndarray]:
        starts = np.array([min((length * i) // target, length - 1) for i in range(target)], dtype=np.int32)
        ends = np.array([(length * (i + 1)) // target for i in range(target)], dtype=np.int32)
        for index in range(target):
            if ends[index] >= length:
                ends[index] = length
                starts[index] = min(starts[index], length - 1)
            if ends[index] == starts[index]:
                ends[index] = starts[index] + 1
        return starts, ends

    x0, x1 = spans(width, dst_w)
    y0, y1 = spans(height, dst_h)
    dx = (x1 - x0).astype(np.float64)
    out = np.empty((dst_h, dst_w, 3), dtype=np.float32)
    for yy in range(dst_h):
        top = int(y0[yy])
        bottom = int(y1[yy])
        rows = source[top:bottom].astype(np.int32)
        prefix = np.empty((bottom - top, width + 1, 3), dtype=np.int32)
        prefix[:, 0, :] = 0
        np.cumsum(rows, axis=1, dtype=np.int32, out=prefix[:, 1:, :])
        sums = prefix[:, x1, :] - prefix[:, x0, :]
        total = sums.sum(axis=0, dtype=np.int64)
        area = dx * (bottom - top)
        out[yy] = (total / (area[:, None] * 255.0)).astype(np.float32)
    return out


def _bilinear_upscale_mask(aux: np.ndarray, width: int, height: int) -> np.ndarray:
    """Увеличивает маску субъекта 256×256 до кадра (координата -0.25, усечение)."""
    mask = np.asarray(aux, dtype=np.float32)
    sh, sw = mask.shape
    sx = (np.arange(width, dtype=np.float32) * np.float32(sw / width) - np.float32(0.25)).astype(np.float32)
    fx0 = np.floor(sx).astype(np.int32)
    wx = (sx - fx0.astype(np.float32)).astype(np.float32)
    x0 = np.clip(fx0, 0, sw - 1)
    x1 = np.clip(fx0 + 1, 0, sw - 1)
    sy = (np.arange(height, dtype=np.float32) * np.float32(sh / height) - np.float32(0.25)).astype(np.float32)
    fy0 = np.floor(sy).astype(np.int32)
    wy = (sy - fy0.astype(np.float32)).astype(np.float32)
    y0 = np.clip(fy0, 0, sh - 1)
    y1 = np.clip(fy0 + 1, 0, sh - 1)
    out = np.empty((height, width), dtype=np.uint8)
    chunk = max(32, min(512, 2_000_000 // max(1, width)))
    for top in range(0, height, chunk):
        bottom = min(top + chunk, height)
        iy0 = y0[top:bottom]
        iy1 = y1[top:bottom]
        wy_values = wy[top:bottom, None]
        top_row = mask[iy0][:, x0] * (np.float32(1.0) - wx)[None, :] + mask[iy0][:, x1] * wx[None, :]
        bottom_row = mask[iy1][:, x0] * (np.float32(1.0) - wx)[None, :] + mask[iy1][:, x1] * wx[None, :]
        values = top_row * (np.float32(1.0) - wy_values) + bottom_row * wy_values
        np.clip(values, 0.0, 1.0, out=values)
        values *= np.float32(255.0)
        out[top:bottom] = np.floor(values).astype(np.uint8)
    return out


def _global_box_grid(
    rgb: np.ndarray,
    scale: int,
    core: int,
    margin: int,
    window: int,
) -> tuple[np.ndarray, int, int]:
    """Строит компактную сетку блочных средних scale×scale для всех тайлов.

    Ячейка сетки с индексом g — среднее окна `[g*scale, (g+1)*scale)` с
    репликацией краёв кадра. По краям добавлены отдельные ячейки-повторы:
    строка/столбец 0 — край кадра до нуля, последняя — край после конца.
    Сетка считается один раз на кадр, поэтому перекрытия тайлов не заставляют
    заново усреднять одни и те же строки.
    """
    height, width = rgb.shape[:2]
    n_full_x, rem_x = divmod(width, scale)
    nx = n_full_x + (1 if rem_x else 0)
    work_width = nx + 2
    ny, rem_y = divmod(height, scale)
    if rem_y:
        ny += 1
    grid = np.zeros((ny + 2, work_width, 3), dtype=np.float32)
    hrow_first: np.ndarray | None = None
    hrow_last: np.ndarray | None = None
    last_block = (height - 1) // scale
    blocks_per_batch = max(1, min(64, 256 // max(1, scale)))
    denom = np.float32(scale) * np.float32(255.0)
    block = 0
    while block < ny:
        batch_end = min(ny, block + blocks_per_batch)
        row_start = block * scale
        row_end = min(height, batch_end * scale)
        count = row_end - row_start
        rows = rgb[row_start:row_end]
        work = np.empty((count, work_width, 3), dtype=np.int32)
        if n_full_x:
            work[:, 1:1 + n_full_x, :] = rows[:, :n_full_x * scale].reshape(
                count, n_full_x, scale, 3
            ).sum(axis=2, dtype=np.int32)
        if rem_x:
            work[:, 1 + n_full_x, :] = (
                rows[:, n_full_x * scale:, :].sum(axis=1, dtype=np.int32)
                + np.int32(scale - rem_x) * rows[:, -1, :].astype(np.int32)
            )
        work[:, 0, :] = rows[:, 0, :].astype(np.int32) * np.int32(scale)
        work[:, 1 + nx, :] = rows[:, -1, :].astype(np.int32) * np.int32(scale)
        hrows = work.astype(np.float32) / denom
        if row_start == 0:
            hrow_first = hrows[0].copy()
        if row_end == height:
            hrow_last = hrows[-1].copy()
        full = count // scale
        if full:
            grouped = hrows[:full * scale].reshape(full, scale, work_width, 3).sum(axis=1)
            grid[1 + block:1 + block + full] += grouped
        used = full * scale
        if used < count:
            grid[1 + block + full] += hrows[used:].sum(axis=0)
        block = batch_end
    assert hrow_first is not None and hrow_last is not None
    partial = height - last_block * scale
    if partial < scale:
        grid[1 + last_block] += np.float32(scale - partial) * hrow_last
    grid[1:1 + ny] *= np.float32(1.0 / scale)
    grid[0] = hrow_first
    grid[ny + 1] = hrow_last
    return grid, ny, nx


def _tiled_apply(
    runner: "ModelRunner",
    key: str,
    rgb: np.ndarray,
    scale: int,
    core: int,
    margin: int,
    consume,
    *,
    window: int = TILE_WINDOW,
) -> None:
    """Пропускает кадр через модель тайлами AILayers и отдаёт готовые ядра.

    Для scale > 1 оригинальное ядро берёт `pred_up + original - small_up`:
    модель работает на уменьшенном окне, а к результату возвращается разница
    с уменьшенным оригиналом, чтобы не терять мелкую текстуру. Вызывающий
    `consume` получает только рабочие ядра без перекрытия, поэтому полный
    float-результат кадра можно не хранить.
    """
    height, width = rgb.shape[:2]
    grid_core = core * scale
    cols = (width + grid_core - 1) // grid_core
    rows = (height + grid_core - 1) // grid_core
    small_grid: np.ndarray | None = None
    ny_blocks = 0
    nx_blocks = 0
    if scale > 1:
        small_grid, ny_blocks, nx_blocks = _global_box_grid(rgb, scale, core, margin, window)
    col_indices: list[np.ndarray] = []
    if scale > 1:
        for col_index in range(cols):
            global_cols = col_index * core - margin + np.arange(window, dtype=np.int64)
            col_indices.append(
                np.where(global_cols < 0, 0, np.where(global_cols < nx_blocks, global_cols + 1, nx_blocks + 1))
            )
    for row_index in range(rows):
        if scale > 1:
            assert small_grid is not None
            global_rows = row_index * core - margin + np.arange(window, dtype=np.int64)
            row_indices = np.where(
                global_rows < 0, 0,
                np.where(global_rows < ny_blocks, global_rows + 1, ny_blocks + 1),
            )
        for col_index in range(cols):
            wy0 = (row_index * core - margin) * scale
            wx0 = (col_index * core - margin) * scale
            if scale == 1:
                y_idx = np.clip(np.arange(wy0, wy0 + window), 0, height - 1)
                x_idx = np.clip(np.arange(wx0, wx0 + window), 0, width - 1)
                small = rgb[y_idx][:, x_idx].astype(np.float32) / np.float32(255.0)
            else:
                assert small_grid is not None
                small = small_grid[row_indices[:, None], col_indices[col_index][None, :]]
            tensor = np.ascontiguousarray(small.transpose(2, 0, 1)[None], dtype=np.float32)
            outputs = runner.run_image(key, tensor)
            pred = np.asarray(outputs[0], dtype=np.float32)
            while pred.ndim > 3:
                pred = pred[0]
            if pred.ndim != 3 or pred.shape[0] != 3:
                raise RuntimeError(f"Модель {key} вернула неожиданную форму {pred.shape}")
            pred_hwc = np.ascontiguousarray(pred.transpose(1, 2, 0))
            gy0 = max(0, row_index * grid_core)
            gy1 = min(height, (row_index + 1) * grid_core)
            gx0 = max(0, col_index * grid_core)
            gx1 = min(width, (col_index + 1) * grid_core)
            if gy0 >= gy1 or gx0 >= gx1:
                continue
            if scale == 1:
                py0 = gy0 - wy0
                px0 = gx0 - wx0
                proc = pred_hwc[py0:py0 + (gy1 - gy0), px0:px0 + (gx1 - gx0)]
                orig = rgb[gy0:gy1, gx0:gx1].astype(np.float32) / np.float32(255.0)
                consume(gy0, gy1, gx0, gx1, proc, orig)
                continue
            # Ядро тайла начинается с локального (0, 0), а координата
            # билинейной выборки равна margin + i + r/scale - 0.25. Поэтому
            # для каждой субпиксельной фазы r это обычный сдвиг на целую
            # ячейку и постоянный вес: выборки идут подряд, без сеточной
            # индексации на каждом пикселе.
            visible_cols = gx1 - gx0
            visible_rows = gy1 - gy0
            x_shift = []
            x_weight = []
            for phase in range(scale):
                q = phase / float(scale) - 0.25
                shift = int(np.floor(q))
                x_shift.append(margin + shift)
                x_weight.append(np.float32(q - shift))
            y_shift = []
            y_weight = []
            for phase in range(scale):
                q = phase / float(scale) - 0.25
                shift = int(np.floor(q))
                y_shift.append(margin + shift)
                y_weight.append(np.float32(q - shift))
            # Разность моделей линейна по билинейной интерполяции: одна
            # интерполяция вместо двух (pred_up - small_up).
            delta = pred_hwc - small
            horizontal = np.empty((window, visible_cols, 3), dtype=np.float32)
            for phase in range(scale):
                if phase >= visible_cols:
                    break
                count = (visible_cols - phase + scale - 1) // scale
                start = x_shift[phase]
                weight = x_weight[phase]
                values = (
                    delta[:, start:start + count] * (np.float32(1.0) - weight)
                    + delta[:, start + 1:start + 1 + count] * weight
                )
                horizontal[:, phase::scale] = values
            cells_per_chunk = max(1, 64 // scale)
            for cell_start in range(0, (visible_rows + scale - 1) // scale, cells_per_chunk):
                cell_end = min((visible_rows + scale - 1) // scale, cell_start + cells_per_chunk)
                top = cell_start * scale
                bottom = min(visible_rows, cell_end * scale)
                rows_count = bottom - top
                if rows_count <= 0:
                    break
                gtop = gy0 + top
                gbottom = gy0 + bottom
                orig = rgb[gtop:gbottom, gx0:gx1].astype(np.float32) / np.float32(255.0)
                proc = np.empty((rows_count, visible_cols, 3), dtype=np.float32)
                for phase in range(scale):
                    if phase >= rows_count:
                        break
                    count = (rows_count - phase + scale - 1) // scale
                    start = y_shift[phase] + cell_start
                    weight = y_weight[phase]
                    values = (
                        horizontal[start:start + count] * (np.float32(1.0) - weight)
                        + horizontal[start + 1:start + 1 + count] * weight
                    )
                    proc[phase::scale] = orig[phase::scale] + values
                consume(gtop, gbottom, gx0, gx1, proc, orig)


def clean_backdrop_layer(
    runner: "ModelRunner",
    rgb: np.ndarray,
    scale: str = "large",
    automask: bool = True,
) -> RgbaLayer:
    """Считает слой Clean Backdrop (live-модель + маска субъекта)."""
    height, width = rgb.shape[:2]
    tile_scale = clean_tile_scale(scale)
    subject: np.ndarray | None = None
    if automask:
        aux_input = _area_downscale_256(rgb)
        aux_tensor = np.ascontiguousarray(aux_input.transpose(2, 0, 1)[None], dtype=np.float32)
        outputs = runner.run_image("clean_aux", aux_tensor)
        pred = np.asarray(outputs[0], dtype=np.float32)
        while pred.ndim > 2:
            pred = pred[0]
        subject = _bilinear_upscale_mask(pred, width, height)
    image = np.empty_like(rgb)
    active = np.zeros((height, width), dtype=np.uint8)

    def consume(y0: int, y1: int, x0: int, x1: int, proc: np.ndarray, orig: np.ndarray) -> None:
        processed = proc
        np.clip(processed, 0.0, 1.0, out=processed)
        if subject is not None:
            mask = subject[y0:y1, x0:x1].astype(np.float32) / np.float32(255.0)
            correction = orig - processed
            correction *= mask[..., None]
            processed += correction
        difference = processed - orig
        np.abs(difference, out=difference)
        active[y0:y1, x0:x1] = difference.sum(axis=2) > np.float32(0.01)
        quantized = processed * np.float32(255.0)
        quantized += np.float32(0.5)
        np.floor(quantized, out=quantized)
        np.clip(quantized, 0.0, 255.0, out=quantized)
        image[y0:y1, x0:x1] = quantized.astype(np.uint8)

    _tiled_apply(runner, "clean_backdrop", rgb, tile_scale, CLEAN_TILE_CORE, CLEAN_TILE_MARGIN, consume)
    return RgbaLayer(image, build_layer_alpha(active))


def fabric_layer(
    runner: "ModelRunner",
    rgb: np.ndarray,
    scale: str = "auto",
) -> RgbaLayer:
    """Считает слой Fabric; Auto берёт масштаб из aux-модели."""
    height, width = rgb.shape[:2]
    prediction: float | None = None
    if str(scale) not in FABRIC_SCALE_MODES:
        aux_input = _area_downscale_256(rgb)
        aux_tensor = np.ascontiguousarray(aux_input.transpose(2, 0, 1)[None], dtype=np.float32)
        outputs = runner.run_image("fabric_aux", aux_tensor)
        prediction = float(np.asarray(outputs[0], dtype=np.float32).reshape(-1)[0])
    tile_scale = fabric_tile_scale(width, height, scale, prediction)
    image = np.empty_like(rgb)
    active = np.zeros((height, width), dtype=np.uint8)

    def consume(y0: int, y1: int, x0: int, x1: int, proc: np.ndarray, orig: np.ndarray) -> None:
        processed = proc
        np.clip(processed, 0.0, 1.0, out=processed)
        difference = processed - orig
        np.abs(difference, out=difference)
        active[y0:y1, x0:x1] = difference.sum(axis=2) > np.float32(0.01)
        quantized = processed * np.float32(255.0)
        quantized += np.float32(0.5)
        np.floor(quantized, out=quantized)
        np.clip(quantized, 0.0, 255.0, out=quantized)
        image[y0:y1, x0:x1] = quantized.astype(np.uint8)

    _tiled_apply(runner, "fabric_main", rgb, tile_scale, FABRIC_TILE_CORE, FABRIC_TILE_MARGIN, consume)
    return RgbaLayer(image, build_layer_alpha(active))


def blend_normal_layer(
    target: np.ndarray,
    layer: RgbaLayer,
    strength: float | StrengthField,
    *,
    exclude_skin: bool = False,
    skin: np.ndarray | None = None,
    restrict: np.ndarray | None = None,
) -> None:
    """Накладывает RGBA-слой обычным смешиванием с учётом силы, кожи и области.

    `exclude_skin` соответствует MaskNotSkin: пиксели кожи, волос и деталей
    лица (skin=255) не меняются. `restrict` — мягкая маска разрешённой
    области: для Fabric это одежда, поэтому фон остаётся нетронутым. Смешивание
    идёт по альфе слоя (0/252/255) и силе Alpha1, поэтому движение ползунка не
    требует повторного инференса.
    """
    if isinstance(strength, StrengthField):
        if strength.maximum <= 0.0:
            return
    else:
        strength = float(np.clip(strength, 0.0, 1.0))
        if strength <= 0.0:
            return
    height, width = target.shape[:2]
    if layer.image.shape != target.shape:
        raise ValueError("RGB-слой не совпадает с размером кадра")
    if layer.alpha.shape != (height, width):
        raise ValueError("маска слоя не совпадает с размером кадра")
    if exclude_skin and skin is None:
        exclude_skin = False
    if exclude_skin and skin.shape != (height, width):
        raise ValueError("маска кожи не совпадает с размером кадра")
    if restrict is not None and restrict.shape != (height, width):
        raise ValueError("маска области не совпадает с размером кадра")
    chunk = 256
    for top in range(0, height, chunk):
        bottom = min(top + chunk, height)
        weight = layer.alpha[top:bottom].astype(np.float32)
        weight /= np.float32(255.0)
        if isinstance(strength, StrengthField):
            weight = weight * strength.rows(top, bottom)
        else:
            weight = weight * np.float32(strength)
        if exclude_skin:
            inverse = (np.float32(255.0) - skin[top:bottom].astype(np.float32)) / np.float32(255.0)
            weight = weight * inverse
        if restrict is not None:
            weight = weight * (restrict[top:bottom].astype(np.float32) / np.float32(255.0))
        active = weight > 0.0
        if not active.any():
            continue
        base = target[top:bottom].astype(np.float32)
        layer_rgb = layer.image[top:bottom].astype(np.float32)
        diff = layer_rgb - base
        diff *= weight[..., None]
        base += diff
        np.clip(base, 0.0, 255.0, out=base)
        quantized = np.floor(base + np.float32(0.5)).astype(np.uint8)
        window = target[top:bottom]
        if active.all():
            window[...] = quantized
        else:
            np.copyto(window, quantized, where=active[..., None])


def _round_half_up(value: float) -> int:
    return int(math.floor(float(value) + 0.5))


def _resize_rgb(rgb: np.ndarray, width: int, height: int) -> np.ndarray:
    if rgb.shape[1] == width and rgb.shape[0] == height:
        return np.ascontiguousarray(rgb)
    return np.asarray(
        Image.fromarray(rgb, "RGB").resize((width, height), Image.Resampling.BILINEAR),
        dtype=np.uint8,
    )


def _resize_u8(values: np.ndarray, width: int, height: int) -> np.ndarray:
    if values.shape[1] == width and values.shape[0] == height:
        return np.ascontiguousarray(values)
    return np.asarray(
        Image.fromarray(values, "L").resize((width, height), Image.Resampling.BILINEAR),
        dtype=np.uint8,
    )


def _resize_f32_plane(plane: np.ndarray, width: int, height: int) -> np.ndarray:
    """Билинейно увеличивает float32-карту средствами Pillow (быстрый C-путь)."""
    source = np.ascontiguousarray(plane, dtype=np.float32)
    if plane.shape[1] == width and plane.shape[0] == height:
        return np.ascontiguousarray(source)
    resized = Image.fromarray(source, "F").resize((width, height), Image.Resampling.BILINEAR)
    return np.ascontiguousarray(resized, dtype=np.float32)


# Увеличенные слои держим в кэше только для превью: полный 24-мегапиксельный
# кадр не должен получать лишние сотни мегабайт постоянных float32-копий.
_RESIZE_CACHE_PIXELS = 3_000_000


def _apply_soft_light_plane(
    window: np.ndarray,
    blend: np.ndarray,
    strength: float | np.ndarray,
    mask: np.ndarray | None = None,
) -> None:
    """Оптимизированный soft-light для одного цветового канала окна кадра."""
    if isinstance(strength, np.ndarray):
        blend = blend * strength
    else:
        blend = blend * np.float32(strength)
    if mask is not None:
        if not mask.any():
            return
        blend = blend * (mask.astype(np.float32) * np.float32(1.0 / 255.0))
    base = window.astype(np.float32)
    base *= np.float32(1.0 / 255.0)
    neg = blend < 0.0
    coeff = np.where(neg, base * (np.float32(1.0) - base), np.sqrt(base) - base)
    coeff *= blend
    coeff += base
    np.clip(coeff, 0.0, 1.0, out=coeff)
    coeff *= np.float32(255.0)
    coeff += np.float32(0.5)
    quantized = coeff.astype(np.uint8)
    silent = np.abs(blend) < np.float32(1e-4)
    if silent.any():
        np.copyto(window, quantized, where=~silent)
    else:
        window[...] = quantized


def apply_skin_tone_layer(
    target: np.ndarray,
    layer: SkinToneLayer,
    strength: float | StrengthField,
    mask: np.ndarray | None = None,
) -> None:
    """Накладывает soft-light слой Skin Tone на full-resolution кадр.

    `mask` — маска кожи 0..255 в размере кадра (как в оригинальном Skin Tone):
    ею масштабируется прозрачность слоя, поэтому губы, глаза, брови, волосы и
    фон остаются нетронутыми. `strength` может быть числом или пространственной
    силой `StrengthField` по маскам пола.
    """
    if isinstance(strength, StrengthField):
        if strength.maximum <= 0.0:
            return
    else:
        strength = float(np.clip(strength, 0.0, 1.0))
        if strength <= 0.0:
            return
    height, width = target.shape[:2]
    if mask is not None:
        if mask.shape != (height, width):
            raise ValueError("маска кожи не совпадает с размером кадра")
    cacheable = width * height <= _RESIZE_CACHE_PIXELS
    if cacheable and layer._resized is not None and layer._resized[0] == (width, height):
        planes = layer._resized[1]
    else:
        planes = [
            _resize_f32_plane(layer.offsets[:, :, channel], width, height)
            for channel in range(3)
        ]
        if cacheable:
            layer._resized = ((width, height), planes)
    chunk = 256
    for top in range(0, height, chunk):
        bottom = min(top + chunk, height)
        mask_chunk = None if mask is None else mask[top:bottom]
        if mask_chunk is not None and not mask_chunk.any():
            continue
        strength_chunk = strength.rows(top, bottom) if isinstance(strength, StrengthField) else strength
        for channel in range(3):
            _apply_soft_light_plane(
                target[top:bottom, :, channel],
                planes[channel][top:bottom],
                strength_chunk,
                mask_chunk,
            )


def apply_dodge_burn_mask(
    target: np.ndarray,
    layer: DodgeBurnLayer,
    strength: float | StrengthField,
    mask: np.ndarray | None = None,
) -> None:
    """Увеличивает карту Dodge & Burn и смешивает soft-light только по активным пикселям.

    `mask` — всегда включённый в оригинальном приложении режим «только кожа»:
    маска кожи 0..255 ограничивает эффект, не изменяя фон и одежду.
    """
    if isinstance(strength, StrengthField):
        if strength.maximum <= 0.0:
            return
    else:
        strength = float(np.clip(strength, 0.0, 1.0))
        if strength <= 0.0:
            return
    height, width = target.shape[:2]
    if mask is not None and mask.shape != (height, width):
        raise ValueError("маска кожи не совпадает с размером кадра")
    cacheable = width * height <= _RESIZE_CACHE_PIXELS
    if cacheable and layer._resized is not None and layer._resized[0] == (width, height):
        plane = layer._resized[1]
    else:
        plane = _resize_f32_plane(layer.mask, width, height)
        if cacheable:
            layer._resized = ((width, height), plane)
    chunk = 256
    for top in range(0, height, chunk):
        bottom = min(top + chunk, height)
        value = plane[top:bottom]
        mask_chunk = None if mask is None else mask[top:bottom]
        if mask_chunk is None:
            active = np.ones(value.shape, dtype=bool)
        else:
            active = mask_chunk > 0
        if not active.any():
            continue
        strength_chunk = strength.rows(top, bottom) if isinstance(strength, StrengthField) else strength
        ys, xs = np.nonzero(active)
        blend = value[ys, xs]
        if isinstance(strength_chunk, np.ndarray):
            blend = blend * strength_chunk[ys, xs] * np.float32(2.0)
        else:
            blend = blend * np.float32(strength_chunk * 2.0)
        if mask_chunk is not None:
            blend = blend * (mask_chunk[ys, xs].astype(np.float32) * np.float32(1.0 / 255.0))
        window = target[top:bottom]
        base = window[ys, xs].astype(np.float32)
        base *= np.float32(1.0 / 255.0)
        neg = blend < 0.0
        coeff = np.where(neg[:, None], base * (np.float32(1.0) - base), np.sqrt(base) - base)
        coeff *= blend[:, None]
        coeff += base
        np.clip(coeff, 0.0, 1.0, out=coeff)
        coeff *= np.float32(255.0)
        # Оригинальное OpenCL-ядро пишет float soft-light в UNORM8 с усечением.
        window[ys, xs] = coeff.astype(np.uint8)


def blend_mattifier(
    target: np.ndarray,
    layer: MattifierLayer,
    strength: float | StrengthField,
) -> None:
    """Смешивает RGBA-слой Mattifier по Darken с учётом альфы и силы."""
    if isinstance(strength, StrengthField):
        if strength.maximum <= 0.0:
            return
    else:
        strength = float(np.clip(strength, 0.0, 1.0))
        if strength <= 0.0:
            return
    height, width = target.shape[:2]
    chunk = 256
    for top in range(0, height, chunk):
        bottom = min(top + chunk, height)
        strength_chunk = strength.rows(top, bottom) if isinstance(strength, StrengthField) else strength
        alpha = layer.alpha[top:bottom].astype(np.float32)
        if isinstance(strength_chunk, np.ndarray):
            alpha = alpha * strength_chunk * np.float32(1.0 / 255.0)
        else:
            alpha = alpha * np.float32(strength_chunk / 255.0)
        window = target[top:bottom]
        darkened = np.minimum(window, layer.layer[top:bottom])
        base = window.astype(np.float32)
        diff = darkened.astype(np.float32)
        diff -= base
        diff *= alpha[..., None]
        base += diff
        np.clip(base, 0.0, 255.0, out=base)
        quantized = base.astype(np.uint8)
        active = alpha > 0.0
        if active.all():
            window[...] = quantized
        elif active.any():
            np.copyto(window, quantized, where=active[..., None])


def _lazy_import_ort():
    import onnxruntime as ort

    return ort


def _session_options(ort, threads: int):
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, int(threads))
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    options.log_severity_level = 3
    return options


class ModelRunner:
    """Ленивые сессии моделей ретуши для одного процесса-воркера.

    Тяжёлые тайловые модели Fabric и Clean Backdrop на Windows идут через
    DirectML (`ModelSession`), а остальные этапы и запасной путь работают на
    CPU. Сессии создаются по требованию и остаются в памяти: перезагрузка
    модели на каждый кадр дала бы заметную постоянную задержку. Арена и
    memory pattern у CPU-сессий отключены, чтобы память активаций возвращалась
    системе после каждого этапа.
    """

    GPU_MODELS = ("clean_backdrop", "clean_aux", "fabric_main", "fabric_aux")

    def __init__(self, models_dir: Path, threads: int | None = None) -> None:
        self.models_dir = Path(models_dir)
        cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 4
        self.threads = max(1, min(4, int(threads if threads is not None else cpus)))
        self._lock = threading.Lock()
        self._sessions: dict[str, object] = {}
        self._inputs: dict[str, list[str]] = {}
        self._inpaint_sessions: list[object] | None = None
        self._inpaint_inputs: list[str] | None = None

    @property
    def has_gpu(self) -> bool:
        """Есть ли уже загруженная GPU-сессия тайловых моделей."""
        return any(bool(getattr(self._sessions.get(key), "gpu", False)) for key in self.GPU_MODELS)

    def path(self, key: str) -> Path:
        return self.models_dir / MODEL_FILES[key]

    def missing(
        self,
        keys: tuple[str, ...] = (
            "segmenter", "face_parser", "clean_backdrop", "clean_aux",
            "fabric_main", "fabric_aux", "heal_det", "heal_inpaint",
            "skin_tone", "mattifier", "dodge_burn", "gender",
        ),
    ) -> list[str]:
        return [MODEL_FILES[key] for key in keys if not self.path(key).is_file()]

    def _session(self, key: str):
        session = self._sessions.get(key)
        if session is None:
            with self._lock:
                session = self._sessions.get(key)
                if session is None:
                    ort = _lazy_import_ort()
                    path = self.path(key)
                    if not path.is_file():
                        raise RuntimeError(f"Не найдена ONNX-модель: {path.name}")
                    if key in self.GPU_MODELS:
                        from .onnx_sessions import ModelSession

                        gpu_options = ort.SessionOptions()
                        gpu_options.intra_op_num_threads = 1
                        gpu_options.inter_op_num_threads = 1
                        gpu_options.enable_cpu_mem_arena = False
                        gpu_options.enable_mem_pattern = False
                        gpu_options.graph_optimization_level = (
                            ort.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
                        )
                        gpu_options.log_severity_level = 3
                        cpu_options = _session_options(ort, self.threads)
                        session = ModelSession(
                            path,
                            gpu_options,
                            prefer_gpu=True,
                            cpu_model=path,
                            cpu_options=cpu_options,
                            use_cache=False,
                        )
                    else:
                        options = _session_options(ort, self.threads)
                        session = ort.InferenceSession(
                            str(path), options, providers=["CPUExecutionProvider"]
                        )
                    self._sessions[key] = session
                    self._inputs[key] = [item.name for item in session.get_inputs()]
        return session, self._inputs[key]

    def _inpaint(self):
        if self._inpaint_sessions is None:
            with self._lock:
                if self._inpaint_sessions is None:
                    ort = _lazy_import_ort()
                    path = self.path("heal_inpaint")
                    if not path.is_file():
                        raise RuntimeError(f"Не найдена ONNX-модель: {path.name}")
                    options = _session_options(ort, 1)
                    sessions = [
                        ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
                        for _ in range(HEAL_SESSIONS)
                    ]
                    names = [item.name for item in sessions[0].get_inputs()]
                    self._inpaint_sessions = sessions
                    self._inpaint_inputs = names
        return self._inpaint_sessions, self._inpaint_inputs

    def run_image(self, key: str, tensor: np.ndarray) -> list[np.ndarray]:
        session, names = self._session(key)
        return session.run(None, {names[0]: tensor})

    def run_heal_inpaint(self, jobs: list[tuple[np.ndarray, np.ndarray]]):
        """Считает патчи 128×128 четырьмя одно-поточными сессиями."""
        if not jobs:
            return []
        sessions, names = self._inpaint()
        outputs: list[object] = [None] * len(jobs)
        workers = min(len(sessions), len(jobs))

        def work(worker_index: int, indices: list[int]) -> None:
            session = sessions[worker_index]
            for index in indices:
                image, mask = jobs[index]
                feeds = {
                    names[0]: image[None, ...],
                    names[1]: mask[None, None, ...],
                }
                outputs[index] = session.run(None, feeds)[0][0]

        # Делим патчи на непрерывные куски, как Android-версия: так каждая
        # сессия получает одинаковую долю работы без общей очереди.
        per = math.ceil(len(jobs) / workers)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="retouch-inpaint") as pool:
            futures = []
            for worker_index in range(workers):
                start = worker_index * per
                end = min(len(jobs), start + per)
                if start >= end:
                    break
                futures.append(pool.submit(work, worker_index, list(range(start, end))))
            for future in futures:
                future.result()
        return outputs  # type: ignore[return-value]


# ------------------------------------------------------------ gender input

def gender_input(rgb: np.ndarray, box) -> np.ndarray | None:
    """Готовит квадратный кроп лица 96×96 для модели пола Arams.

    Как ``batchCropAndFitImageAreaToFile`` + ``getFaceGender``: вокруг центра
    рамки берётся квадрат со стороной ``1.5 * max(ширина, высота)``, он
    вписывается в 96×96 с чёрным фоном; цвета остаются RGB 0..255 float32 без
    деления на 255 — именно так обучена ``genderage_0_255_c_last``.
    """
    left, top, right, bottom = (float(value) for value in box[:4])
    width, height = right - left, bottom - top
    side = GENDER_FACE_SCALE * max(abs(width), abs(height))
    if not math.isfinite(side) or side <= 1e-3:
        return None
    cx, cy = (left + right) / 2.0, (top + bottom) / 2.0
    x0, y0 = cx - side / 2.0, cy - side / 2.0
    x1, y1 = cx + side / 2.0, cy + side / 2.0
    frame = rgb
    pad_left = max(0, math.ceil(-x0))
    pad_top = max(0, math.ceil(-y0))
    pad_right = max(0, math.ceil(x1 - rgb.shape[1]))
    pad_bottom = max(0, math.ceil(y1 - rgb.shape[0]))
    if pad_left or pad_top or pad_right or pad_bottom:
        frame = np.pad(
            rgb,
            ((pad_top, pad_bottom), (pad_left, pad_right), (0, 0)),
            mode="constant",
            constant_values=0,
        )
        x0 += pad_left
        x1 += pad_left
        y0 += pad_top
        y1 += pad_top
    image = Image.fromarray(frame, "RGB")
    crop = image.resize(
        (GENDER_INPUT_SIZE, GENDER_INPUT_SIZE),
        Image.Resampling.LANCZOS,
        box=(x0, y0, x1, y1),
    )
    return np.ascontiguousarray(np.asarray(crop, dtype=np.float32))


def classify_gender(runner: ModelRunner, rgb: np.ndarray, box) -> str:
    """Определяет пол лица: ``male``, ``female`` или ``unknown``.

    Модель возвращает три числа: ``s[1] > s[0]`` — мужчина, иначе женщина
    (третье число — возраст, для ретуши не используется). Любая ошибка
    инференса оставляет лицо неопределённым, и тогда работают настройки
    «Все лица».
    """
    tensor = gender_input(rgb, box)
    if tensor is None:
        return "unknown"
    try:
        outputs = runner.run_image("gender", tensor[None, ...])
        if not outputs:
            return "unknown"
        scores = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
    except Exception:
        return "unknown"
    if scores.size < 2 or not np.isfinite(scores[:2]).all():
        return "unknown"
    return "male" if float(scores[1]) > float(scores[0]) else "female"


# ---------------------------------------------------------------- model input

def _skin_model_input(
    rgb: np.ndarray,
    faces,
    target_face_px: float,
    max_pixels: int,
    pad: int,
    multiple: int,
    *,
    fixed_zoom: float | None = None,
):
    height, width = rgb.shape[:2]
    if fixed_zoom is None:
        face_heights = [max(0.0, float(box[3] - box[1])) for box in faces]
        zoom = heal_zoom(height, face_heights, target_face_px)
    else:
        zoom = fixed_zoom
    ww, wh = work_size(width, height, zoom, max_pixels)
    work = _resize_rgb(rgb, ww, wh)
    cw = ww + 2 * pad
    ch = wh + 2 * pad
    pw = ((cw + multiple - 1) // multiple) * multiple
    ph = ((ch + multiple - 1) // multiple) * multiple
    canvas = np.pad(
        work,
        ((pad, ph - wh - pad), (pad, pw - ww - pad), (0, 0)),
        mode="edge",
    )
    tensor = np.ascontiguousarray(canvas.transpose(2, 0, 1)[None], dtype=np.float32) / np.float32(255.0)
    return tensor, pw, ph, ww, wh


def skin_tone_layer(runner: ModelRunner, rgb: np.ndarray, faces) -> SkinToneLayer:
    """Возвращает soft-light слой Skin Tone в рабочем разрешении."""
    tensor, pw, ph, ww, wh = _skin_model_input(
        rgb, faces, SKIN_MODEL_TARGET_FACE_PX, SKIN_WORK_MAX_PIXELS, SKIN_MODEL_PAD, 16
    )
    outputs = runner.run_image("skin_tone", tensor)
    pred = outputs[0]
    if pred.ndim == 4:
        pred = pred[0]
    core_input = tensor[0, :, SKIN_MODEL_PAD:SKIN_MODEL_PAD + wh, SKIN_MODEL_PAD:SKIN_MODEL_PAD + ww]
    core_pred = pred[:, SKIN_MODEL_PAD:SKIN_MODEL_PAD + wh, SKIN_MODEL_PAD:SKIN_MODEL_PAD + ww]
    base = core_input.transpose(1, 2, 0).astype(np.float32)
    target = core_pred.transpose(1, 2, 0).astype(np.float32)
    # Как в оригинальном приложении: из скорректированного RGB строим
    # Soft Light слой обратной функцией, затем применяем его к кадру.
    layer = inverse_soft_light(base, target)
    offsets = np.ascontiguousarray(layer * np.float32(2.0) - np.float32(1.0), dtype=np.float32)
    return SkinToneLayer(ww, wh, offsets)


def mattifier_layer(runner: ModelRunner, rgb: np.ndarray, faces) -> MattifierLayer:
    """Возвращает RGBA-слой Mattifier, увеличенный до полного кадра."""
    tensor, pw, ph, ww, wh = _skin_model_input(
        rgb, faces, SKIN_MODEL_TARGET_FACE_PX, SKIN_WORK_MAX_PIXELS, SKIN_MODEL_PAD, 16
    )
    outputs = runner.run_image("mattifier", tensor)
    pred = outputs[0]
    if pred.ndim == 4:
        pred = pred[0]
    core = pred[:, SKIN_MODEL_PAD:SKIN_MODEL_PAD + wh, SKIN_MODEL_PAD:SKIN_MODEL_PAD + ww]
    rgb_work = np.floor(core[:3].transpose(1, 2, 0) * np.float32(255.0) + 0.5).clip(0, 255).astype(np.uint8)
    alpha_work = np.floor(core[3] * np.float32(255.0) + 0.5).clip(0, 255).astype(np.uint8)
    height, width = rgb.shape[:2]
    layer = _resize_rgb(rgb_work, width, height)
    alpha = _resize_u8(alpha_work, width, height)
    return MattifierLayer(layer, alpha)


def dodge_burn_layer(runner: ModelRunner, rgb: np.ndarray, faces) -> DodgeBurnLayer:
    """Возвращает карту Dodge & Burn в рабочем разрешении.

    Как и оригинальный плагин, модель работает по всему кадру в нативном
    разрешении (без масштабирования под лицо); на мобильном кадр ограничен
    ~2,5 Мп.
    """
    tensor, pw, ph, ww, wh = _skin_model_input(
        rgb, faces, SKIN_MODEL_TARGET_FACE_PX, DODGE_WORK_MAX_PIXELS, DODGE_MODEL_PAD, 32,
        fixed_zoom=1.0,
    )
    outputs = runner.run_image("dodge_burn", tensor)
    pred = outputs[0]
    while pred.ndim > 2:
        pred = pred[0]
    core = pred[DODGE_MODEL_PAD:DODGE_MODEL_PAD + wh, DODGE_MODEL_PAD:DODGE_MODEL_PAD + ww]
    return DodgeBurnLayer(ww, wh, np.ascontiguousarray(core, dtype=np.float32))


# ---------------------------------------------------------------------- heal

def _heal_detector_input(rgb: np.ndarray, work_rgb: np.ndarray, ww: int, wh: int):
    ph = ((wh + 15) // 16) * 16
    pw = ((ww + 15) // 16) * 16
    canvas = np.pad(work_rgb, ((0, ph - wh), (0, pw - ww), (0, 0)), mode="edge")
    tensor = np.ascontiguousarray(canvas.transpose(2, 0, 1)[None], dtype=np.float32) / np.float32(255.0)
    return tensor, pw, ph


def _heal_inpaint_jobs(rgb: np.ndarray, comps_full: list[list[tuple[int, int]]], width: int, height: int, face_heights: list[float]):
    zoom = heal_zoom(height, face_heights, 1024.0)
    base_win = max(8, min(1024, _round_half_up(128.0 / zoom)))
    jobs: list[tuple[np.ndarray, np.ndarray, list[tuple[int, int]], tuple[int, int], int]] = []
    for pixels in comps_full:
        xs = [p[0] for p in pixels]
        ys = [p[1] for p in pixels]
        bx0, bx1 = min(xs), max(xs)
        by0, by1 = min(ys), max(ys)
        bbox_w = bx1 - bx0 + 1
        bbox_h = by1 - by0 + 1
        win = min(max(base_win, bbox_w + 8, bbox_h + 8), width, height, 512)
        win = max(8, win)
        if win > width or win > height or bbox_w > win or bbox_h > win:
            continue
        cx = (bx0 + bx1) // 2
        cy = (by0 + by1) // 2
        px0 = min(max(0, cx - win // 2), width - win)
        py0 = min(max(0, cy - win // 2), height - win)
        window = rgb[py0:py0 + win, px0:px0 + win]
        resized = _resize_rgb(window, HEAL_PATCH, HEAL_PATCH)
        image = resized.transpose(2, 0, 1).astype(np.float32) / np.float32(255.0)
        patch_mask = np.zeros((HEAL_PATCH, HEAL_PATCH), dtype=np.float32)
        z = HEAL_PATCH / float(win)
        for fx, fy in pixels:
            u0 = math.floor((fx - px0) * z)
            u1 = math.ceil((fx + 1 - px0) * z)
            v0 = math.floor((fy - py0) * z)
            v1 = math.ceil((fy + 1 - py0) * z)
            x0 = min(max(u0, 0), HEAL_PATCH - 1)
            x1 = min(max(u1, x0 + 1), HEAL_PATCH)
            y0 = min(max(v0, 0), HEAL_PATCH - 1)
            y1 = min(max(v1, y0 + 1), HEAL_PATCH)
            patch_mask[y0:y1, x0:x1] = 1.0
        for channel in range(3):
            image[channel][patch_mask > 0.0] = 0.0
        jobs.append((image, patch_mask, pixels, (px0, py0), win))
    return jobs


def heal_layer(runner: ModelRunner, rgb: np.ndarray, skin: np.ndarray, faces) -> HealLayer:
    """Порт Heal: детектор 120 и inpaint 133 по маске дефектов."""
    height, width = rgb.shape[:2]
    if width < 16 or height < 16:
        return HealLayer(rgb, np.zeros((height, width), dtype=np.uint8))
    face_heights = [max(0.0, float(box[3] - box[1])) for box in faces]
    det_zoom = heal_zoom(height, face_heights, 600.0)
    region = skin_region(skin, width, height, 16)
    if region is None:
        return HealLayer(rgb, np.zeros((height, width), dtype=np.uint8))
    sx0, sy0, sx1, sy1 = region
    crop_w, crop_h = sx1 - sx0, sy1 - sy0
    if crop_w <= 0 or crop_h <= 0:
        return HealLayer(rgb, np.zeros((height, width), dtype=np.uint8))
    ww, wh = work_size(crop_w, crop_h, det_zoom, MAX_WORK_PIXELS)
    scale_x = ww / float(crop_w)
    scale_y = wh / float(crop_h)
    crop = rgb[sy0:sy1, sx0:sx1]
    skin_crop = skin[sy0:sy1, sx0:sx1]
    work_rgb = _resize_rgb(crop, ww, wh)
    work_skin = _resize_u8(skin_crop, ww, wh)
    tensor, pw, ph = _heal_detector_input(rgb, work_rgb, ww, wh)
    outputs = runner.run_image("heal_det", tensor)
    prob = outputs[0]
    while prob.ndim > 2:
        prob = prob[0]
    threshold = 0.006 + (1.0 - HEAL_SENSITIVITY) * 0.176
    peak_min = max(threshold * 2.0, 0.12)
    binary = (work_skin >= 16) & (prob[:wh, :ww] > threshold)
    if not binary.any():
        return HealLayer(rgb, np.zeros((height, width), dtype=np.uint8))

    accepted: list[tuple[list[tuple[int, int]], float, int]] = []
    for component in components(binary):
        pixels = component.pixels
        peak = max(float(prob[y, x]) for x, y in pixels)
        if peak < peak_min or len(pixels) < 2:
            continue
        full_w = math.ceil((component.x1 + 1) / scale_x) - math.floor(component.x0 / scale_x)
        full_h = math.ceil((component.y1 + 1) / scale_y) - math.floor(component.y0 / scale_y)
        if full_w >= 128 or full_h >= 128:
            continue
        accepted.append((pixels, peak, len(pixels)))
    if not accepted:
        return HealLayer(rgb, np.zeros((height, width), dtype=np.uint8))
    if len(accepted) > MAX_HEAL_COMPONENTS:
        accepted.sort(key=lambda item: item[1] * item[2], reverse=True)
        accepted = accepted[:MAX_HEAL_COMPONENTS]

    mask_full = np.zeros((height, width), dtype=np.uint8)
    comps_full: list[list[tuple[int, int]]] = []
    for pixels, _peak, _area in accepted:
        full: list[tuple[int, int]] = []
        for wx, wy in pixels:
            cx0 = math.floor(wx / scale_x)
            cx1 = min(math.ceil((wx + 1) / scale_x), crop_w)
            cx1 = max(cx1, min(cx0 + 1, crop_w))
            cy0 = math.floor(wy / scale_y)
            cy1 = min(math.ceil((wy + 1) / scale_y), crop_h)
            cy1 = max(cy1, min(cy0 + 1, crop_h))
            fx0 = sx0 + min(cx0, crop_w - 1)
            fx1 = sx0 + min(max(cx1, fx0 - sx0 + 1), crop_w)
            fy0 = sy0 + min(cy0, crop_h - 1)
            fy1 = sy0 + min(max(cy1, fy0 - sy0 + 1), crop_h)
            for fy in range(fy0, fy1):
                for fx in range(fx0, fx1):
                    if mask_full[fy, fx] == 0:
                        mask_full[fy, fx] = 255
                        full.append((fx, fy))
        if full:
            comps_full.append(full)
    if not comps_full:
        return HealLayer(rgb, np.zeros((height, width), dtype=np.uint8))

    jobs = _heal_inpaint_jobs(rgb, comps_full, width, height, face_heights)
    if not jobs:
        return HealLayer(rgb, np.zeros((height, width), dtype=np.uint8))
    predictions = runner.run_heal_inpaint([(job[0], job[1]) for job in jobs])
    healed = rgb.copy()
    for (image, _patch_mask, pixels, origin, win), pred in zip(jobs, predictions):
        patch = np.clip(pred.transpose(1, 2, 0) * np.float32(255.0), 0.0, 255.0).astype(np.uint8)
        if win != HEAL_PATCH:
            patch = _resize_rgb(patch, win, win)
        px0, py0 = origin
        for fx, fy in pixels:
            lx = min(max(fx - px0, 0), win - 1)
            ly = min(max(fy - py0, 0), win - 1)
            healed[fy, fx] = patch[ly, lx]
    return HealLayer(healed, mask_full)


def prepare_layers(
    runner: ModelRunner,
    rgb: np.ndarray,
    masks,
    settings,
    cache: RetouchCache,
    stale=None,
) -> bool:
    """Досчитывает недостающие слои в кэш; False — запрос устарел.

    Порядок этапов как в Arams: Clean Backdrop → Heal → Fabric → Mattifier →
    Dodge & Burn → Skin Tone. Каждый следующий слой считается от полного
    результата предыдущих активных этапов; при смене Scale/Automask или
    включении/выключении этапа зависимые слои сбрасываются и досчитываются.
    """
    def flag(name: str, default):
        return getattr(settings, name, default)

    clean_active = stage_active(settings, "clean_strength")
    fabric_active = stage_active(settings, "fabric_strength")
    heal_active = stage_active(settings, "heal_strength")
    clean_key = (str(flag("clean_scale", "large")), bool(flag("clean_automask", True)))
    fabric_key = str(flag("fabric_scale", "auto"))
    clean_mask_key = bool(flag("clean_mask_not_skin", False))
    fabric_mask_key = bool(flag("fabric_mask_not_skin", False))
    if cache.clean_key != clean_key:
        cache.clean_key = clean_key
        cache.clean = None
        if clean_active:
            cache.heal = None
            cache.fabric = None
            cache.mattifier = None
            cache.dodge = None
            cache.tone = None
    if cache.clean_mask_key != clean_mask_key:
        cache.clean_mask_key = clean_mask_key
        if clean_active:
            # Сам слой Clean не меняется, но базис для Heal/Fabric/кожи — да.
            cache.heal = None
            cache.fabric = None
            cache.mattifier = None
            cache.dodge = None
            cache.tone = None
    if cache.fabric_key != fabric_key:
        cache.fabric_key = fabric_key
        cache.fabric = None
        if fabric_active:
            cache.mattifier = None
            cache.dodge = None
            cache.tone = None
    if cache.fabric_mask_key != fabric_mask_key:
        cache.fabric_mask_key = fabric_mask_key
        if fabric_active:
            # Слой Fabric не меняется, меняется базис слоёв кожи после него.
            cache.mattifier = None
            cache.dodge = None
            cache.tone = None
    if cache.base_clean != clean_active:
        cache.base_clean = clean_active
        cache.heal = None
        cache.fabric = None
        cache.mattifier = None
        cache.dodge = None
        cache.tone = None
    if cache.base_heal != heal_active:
        cache.base_heal = heal_active
        cache.fabric = None
        cache.mattifier = None
        cache.dodge = None
        cache.tone = None
    if cache.base_fabric != fabric_active:
        cache.base_fabric = fabric_active
        cache.mattifier = None
        cache.dodge = None
        cache.tone = None
    if stale is not None and stale():
        return False
    skin = masks.skin if masks is not None else None
    protected = masks.protected if masks is not None and masks.protected is not None else skin
    clothes = masks.clothes if masks is not None else None
    clean_exclude = clean_mask_key
    fabric_exclude = fabric_mask_key
    if clean_active and cache.clean is None:
        cache.clean = clean_backdrop_layer(runner, rgb, clean_key[0], clean_key[1])
        if stale is not None and stale():
            return False
    if heal_active and cache.heal is None:
        if masks is None:
            raise ValueError("для этапа Heal нужны маски кадра")
        if clean_active and cache.clean is not None:
            cleaned = rgb.copy()
            blend_normal_layer(
                cleaned, cache.clean, 1.0,
                exclude_skin=clean_exclude, skin=protected,
            )
            heal_source = cleaned
        else:
            heal_source = rgb
        cache.heal = heal_layer(runner, heal_source, masks.skin, masks.faces)
        if stale is not None and stale():
            return False
    base_cache: dict[str, np.ndarray | bool] = {"ready": False, "image": rgb}

    def base_after_heal() -> np.ndarray:
        if base_cache["ready"]:
            return base_cache["image"]  # type: ignore[return-value]
        if heal_active and cache.heal is not None:
            image = cache.heal.image
        elif clean_active and cache.clean is not None:
            image = rgb.copy()
            blend_normal_layer(
                image, cache.clean, 1.0,
                exclude_skin=clean_exclude, skin=protected,
            )
        else:
            image = rgb
        base_cache["ready"] = True
        base_cache["image"] = image
        return image

    if fabric_active and cache.fabric is None:
        cache.fabric = fabric_layer(runner, base_after_heal(), fabric_key)
        if stale is not None and stale():
            return False
    skin_base_cache: dict[str, np.ndarray | bool] = {"ready": False, "image": rgb}

    def base_after_fabric() -> np.ndarray:
        if skin_base_cache["ready"]:
            return skin_base_cache["image"]  # type: ignore[return-value]
        source = base_after_heal()
        if fabric_active and cache.fabric is not None:
            image = source.copy()
            blend_normal_layer(
                image, cache.fabric, 1.0,
                exclude_skin=fabric_exclude, skin=protected,
                restrict=clothes,
            )
        else:
            image = source
        skin_base_cache["ready"] = True
        skin_base_cache["image"] = image
        return image

    # Слои кожи не зависят друг от друга по вычислению, но все видят один и тот
    # же базис после Clean/Heal/Fabric.
    faces = masks.faces if masks is not None else ()
    if stage_active(settings, "dodge_burn") and cache.dodge is None:
        cache.dodge = dodge_burn_layer(runner, base_after_fabric(), faces)
        if stale is not None and stale():
            return False
    if stage_active(settings, "matte_strength") and cache.mattifier is None:
        cache.mattifier = mattifier_layer(runner, base_after_fabric(), faces)
        if stale is not None and stale():
            return False
    if stage_active(settings, "tone_strength") and cache.tone is None:
        cache.tone = skin_tone_layer(runner, base_after_fabric(), faces)
        if stale is not None and stale():
            return False
    return True


__all__ = [
    "CLEAN_SCALE_TILES",
    "FABRIC_SCALE_MODES",
    "DodgeBurnLayer",
    "HealLayer",
    "MattifierLayer",
    "ModelRunner",
    "RetouchCache",
    "RgbaLayer",
    "SkinToneLayer",
    "apply_dodge_burn_mask",
    "apply_skin_tone_layer",
    "blend_heal",
    "blend_mattifier",
    "blend_normal_layer",
    "build_layer_alpha",
    "classify_gender",
    "clean_backdrop_layer",
    "clean_tile_scale",
    "dodge_burn_layer",
    "fabric_auto_mode",
    "fabric_layer",
    "fabric_tile_scale",
    "gender_input",
    "heal_layer",
    "mattifier_layer",
    "prepare_layers",
    "skin_tone_layer",
]
