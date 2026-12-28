## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Плёночные эффекты пакетной ретуши: свечение, ореол, блики и зерно.

Формулы перенесены из Fotokor (``effects/light.rs``,
``shaders/light_effects.wgsl`` и ``shaders/shader.wgsl``) и адаптированы к
8-битному RGB-кадру Контрольки. Световые эффекты считаются в линейном свете
по картам, построенным от всего кадра (короткая сторона 720 px), поэтому
радиусы свечения, ореола и бликов зависят от кадра, а не от размера превью
или кропа. Зерно — процедурный шум, привязанный к координатам кадра: оно
детерминировано, одинаково в кропе 100 % и в готовом файле, а в кадре
масштабируется от его короткой стороны, как в шейдере Fotokor.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np
from PIL import Image

# --- Световые эффекты (LightJob / light_effects.wgsl) ---------------------

BASE_SHORT_EDGE = 720.0
# Очень широкие панорамы не должны раздувать карту света: ограничиваем
# длинную сторону базы, жертвуя долей точности ради памяти и скорости.
BASE_MAX_SIDE = 2048

GLOW_KNEE = 0.3
FLARE_KNEE = 0.1
GLOW_WEIGHTS = (0.0, 0.08, 0.2, 0.3, 0.25, 0.12, 0.05)
HALATION_TIGHT = (0.55, 0.35, 0.10, 0.0, 0.0, 0.0, 0.0)
HALATION_WIDE = (0.30, 0.30, 0.20, 0.12, 0.08, 0.0, 0.0)
GLARE_WEIGHTS = (0.0, 0.1, 0.14, 0.14, 0.16, 0.2, 0.26)
SURROUND_LEVEL = 4
APERTURE_LEVELS = 4
COMPACT_LO = 1.2
COMPACT_HI = 4.0
FLARE_COMPRESS = 0.05
CLIP_BOOST = 4.0
GLARE_GAIN = 0.4
GHOST_GAIN = 0.35
HALO_RADIUS = 0.4
HALO_REACH = 0.6
HALO_GAIN = 0.22
GHOST_DISPERSION = 0.03
APERTURE_RADIUS = 5
APERTURE_BLADES = 7.0
APERTURE_ROTATION = 0.2

# (множитель положения, размер, оттенок, вклад) — порядок как в lt_flare.
FLARE_GHOSTS = (
    (-0.16, 9.0, (0.85, 1.0, 0.88), 0.9),
    (-0.34, 15.0, (1.0, 0.86, 0.7), 0.55),
    (-0.58, 24.0, (0.78, 0.86, 1.0), 0.35),
    (-0.9, 36.0, (0.88, 1.0, 0.8), 0.22),
    (-1.3, 52.0, (1.0, 0.82, 0.95), 0.15),
    (-2.0, 72.0, (0.82, 0.9, 1.0), 0.08),
    (0.24, 7.0, (1.0, 0.95, 0.85), 0.6),
    (0.5, 18.0, (0.86, 0.95, 1.0), 0.2),
)

LUMA = np.array((0.2126, 0.7152, 0.0722), dtype=np.float32)
_STRIP_ROWS = 384

# --- Зерно (film_grain / grain_hash из shader.wgsl) -----------------------

GRAIN_REFERENCE = 1080.0
GRAIN_NORM = np.float32(2.598)
_GRAIN_MASK = 0xFFFFFFFF
_GRAIN_STRIP_ROWS = 256


def _smoothstep(edge0: float, edge1: float, x):
    t = np.clip((x - edge0) / max(edge1 - edge0, 1e-6), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _luma(rgb: np.ndarray) -> np.ndarray:
    rgb = np.asarray(rgb, dtype=np.float32)
    out = rgb[..., 0] * np.float32(LUMA[0])
    out += rgb[..., 1] * np.float32(LUMA[1])
    out += rgb[..., 2] * np.float32(LUMA[2])
    return out


def _perceptual(level):
    level = np.maximum(level, 0.0)
    return np.where(
        level <= 1.0,
        np.power(level, 1.0 / 2.2),
        1.0 + np.power(np.maximum(level - 1.0, 0.0), 1.0 / 2.2),
    )


def _base_size(width: int, height: int) -> tuple[int, int]:
    short = max(1, min(width, height))
    long = max(width, height)
    scale = BASE_SHORT_EDGE / short
    if long * scale > BASE_MAX_SIDE:
        scale = BASE_MAX_SIDE / long
    return max(2, int(round(width * scale))), max(2, int(round(height * scale)))


def _sample_uv(image: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Билинейная выборка по uv в [0, 1] (за краями — крайний пиксель)."""
    h, w = image.shape[:2]
    x = np.clip(u * np.float32(w) - 0.5, 0.0, np.float32(w - 1))
    y = np.clip(v * np.float32(h) - 0.5, 0.0, np.float32(h - 1))
    x0 = np.floor(x).astype(np.int32)
    y0 = np.floor(y).astype(np.int32)
    x1 = np.minimum(x0 + 1, w - 1)
    y1 = np.minimum(y0 + 1, h - 1)
    fx = (x - x0).astype(np.float32)
    fy = (y - y0).astype(np.float32)
    i00 = y0.astype(np.intp) * w + x0
    i10 = y0.astype(np.intp) * w + x1
    i01 = y1.astype(np.intp) * w + x0
    i11 = y1.astype(np.intp) * w + x1
    if image.ndim == 2:
        flat = image.reshape(-1)
        a = flat.take(i00)
        b = flat.take(i10)
        c = flat.take(i01)
        d = flat.take(i11)
    else:
        channels = image.shape[2]
        flat = image.reshape(-1, channels)
        fx = fx[..., None]
        fy = fy[..., None]
        a = flat.take(i00, axis=0)
        b = flat.take(i10, axis=0)
        c = flat.take(i01, axis=0)
        d = flat.take(i11, axis=0)
    top = a + (b - a) * fx
    bottom = c + (d - c) * fx
    return (top + (bottom - top) * fy).astype(np.float32)


def _resize_channels(image: np.ndarray, width: int, height: int, resample: Image.Resampling) -> np.ndarray:
    """Быстрое изменение размера карты света силами Pillow (C-код)."""
    if image.ndim == 2:
        plane = np.ascontiguousarray(image, dtype=np.float32)
        resized = Image.fromarray(plane, "F").resize((max(1, width), max(1, height)), resample)
        return np.asarray(resized, dtype=np.float32)
    channels = [
        _resize_channels(image[..., channel], width, height, resample)
        for channel in range(image.shape[2])
    ]
    return np.stack(channels, axis=2).astype(np.float32)


def _lt_down(image: np.ndarray) -> np.ndarray:
    """Свёртка в половину размера: аналог 13-точечного фильтра lt_down."""
    h, w = image.shape[:2]
    return _resize_channels(image, max(1, (w + 1) // 2), max(1, (h + 1) // 2), Image.Resampling.BILINEAR)


def _tent_upsample(coarse: np.ndarray, dst_w: int, dst_h: int) -> np.ndarray:
    """Мягкое билинейное увеличение карты (аналог tent в lt_up)."""
    return _resize_channels(coarse, dst_w, dst_h, Image.Resampling.BILINEAR)


def _collapse(
    levels: list[np.ndarray],
    rgb_weights: list[float],
    alpha_weights: list[float],
) -> np.ndarray:
    count = len(levels)
    channels = levels[0].shape[2]
    if count == 1:
        weights = [rgb_weights[0]] * 3 + ([alpha_weights[0]] if channels == 4 else [])
        return (levels[0] * np.array(weights[:channels], dtype=np.float32)).astype(np.float32)
    tail_rgb = float(sum(rgb_weights[count - 1:]))
    tail_alpha = float(sum(alpha_weights[count - 1:]))
    acc: np.ndarray | None = None
    for k in range(count - 2, -1, -1):
        fine = levels[k]
        coarse = acc if acc is not None else levels[k + 1]
        cw0, cw1 = (1.0, 1.0) if acc is not None else (tail_rgb, tail_alpha)
        fw0, fw1 = rgb_weights[k], alpha_weights[k]
        h, w = fine.shape[:2]
        up = _tent_upsample(coarse, w, h)
        if channels == 3:
            fine_w = np.array((fw0, fw0, fw0), dtype=np.float32)
            coarse_w = np.array((cw0, cw0, cw0), dtype=np.float32)
        else:
            fine_w = np.array((fw0, fw0, fw0, fw1), dtype=np.float32)
            coarse_w = np.array((cw0, cw0, cw0, cw1), dtype=np.float32)
        acc = (fine * fine_w + up * coarse_w).astype(np.float32)
    assert acc is not None
    return acc


def _halation_profile(amount: float) -> list[float]:
    t = float(np.clip(amount, 0.0, 1.0))
    return [
        HALATION_TIGHT[i] + (HALATION_WIDE[i] - HALATION_TIGHT[i]) * t
        for i in range(len(HALATION_TIGHT))
    ]


def _bloom_map(source: np.ndarray, halation: float) -> np.ndarray:
    levels = [source]
    while len(levels) < len(GLOW_WEIGHTS):
        if min(levels[-1].shape[:2]) < 4:
            break
        levels.append(_lt_down(levels[-1]))
    return _collapse(levels, list(GLOW_WEIGHTS), _halation_profile(halation))


def _aperture_weight(x: float, y: float) -> float:
    radius = float(APERTURE_RADIUS)
    sector = 2.0 * math.pi / APERTURE_BLADES
    angle = math.atan2(y, x) + APERTURE_ROTATION
    local = angle - sector * math.floor(angle / sector) - sector * 0.5
    d = math.hypot(x, y) / radius * math.cos(local) / math.cos(sector * 0.5)
    coverage = min(max((1.0 - d) * radius + 0.5, 0.0), 1.0)
    return coverage * (0.65 + 0.35 * min(d, 1.0) ** 4)


def _aperture_kernel() -> tuple[list[tuple[int, int, float]], float]:
    taps: list[tuple[int, int, float]] = []
    total = 0.0
    for y in range(-APERTURE_RADIUS, APERTURE_RADIUS + 1):
        for x in range(-APERTURE_RADIUS, APERTURE_RADIUS + 1):
            weight = _aperture_weight(float(x), float(y))
            if weight > 0.0:
                taps.append((x, y, weight))
                total += weight
    return taps, total


def _apply_aperture(image: np.ndarray, taps: list[tuple[int, int, float]], total: float) -> np.ndarray:
    h, w = image.shape[:2]
    out = np.zeros_like(image, dtype=np.float32)
    for dx, dy, weight in taps:
        ys0 = max(0, -dy)
        ys1 = min(h, h - dy)
        xs0 = max(0, -dx)
        xs1 = min(w, w - dx)
        if ys1 <= ys0 or xs1 <= xs0:
            continue
        out[ys0:ys1, xs0:xs1] += image[ys0 + dy:ys1 + dy, xs0 + dx:xs1 + dx] * np.float32(weight)
    return (out / np.float32(total)).astype(np.float32)


def _frame_fade(u: np.ndarray, v: np.ndarray) -> np.ndarray:
    eu = np.minimum(u, 1.0 - u)
    ev = np.minimum(v, 1.0 - v)
    return (_smoothstep(-0.02, 0.04, eu) * _smoothstep(-0.02, 0.04, ev)).astype(np.float32)


def _mixed_aperture_planes(
    lod: float,
    apertures: list[list[np.ndarray]],
) -> list[np.ndarray]:
    """Смешивает два соседних уровня апертуры (как aperture(lod) в шейдере)."""
    value = float(np.clip(lod, 1.0, float(len(apertures))))
    low = int(math.floor(value))
    frac = float(value - low)
    lo = apertures[low - 1]
    hi = apertures[min(low + 1, len(apertures)) - 1]
    if frac <= 0.0:
        return lo
    return [(a + (b - a) * np.float32(frac)).astype(np.float32) for a, b in zip(lo, hi)]


def _affine_sample_plane(
    plane: np.ndarray,
    out_w: int,
    out_h: int,
    coeff_x: tuple[float, float],
    coeff_y: tuple[float, float],
) -> np.ndarray:
    """Билинейная выборка плоскости через Pillow: affine-преобразование в C."""
    image = Image.fromarray(np.ascontiguousarray(plane, dtype=np.float32), "F")
    warped = image.transform(
        (out_w, out_h),
        Image.Transform.AFFINE,
        (coeff_x[0], 0.0, coeff_x[1], 0.0, coeff_y[0], coeff_y[1]),
        resample=Image.Resampling.BILINEAR,
    )
    return np.asarray(warped, dtype=np.float32)


def _flare_map(source: np.ndarray, aspect: float) -> np.ndarray:
    levels = [source]
    while len(levels) < SURROUND_LEVEL + 1:
        if min(levels[-1].shape[:2]) < 4:
            break
        levels.append(_lt_down(levels[-1]))
    surround = levels[min(SURROUND_LEVEL, len(levels) - 1)]

    src_h, src_w = source.shape[:2]
    base_w = max(1, (src_w + 1) // 2)
    base_h = max(1, (src_h + 1) // 2)
    f = _resize_channels(levels[0], base_w, base_h, Image.Resampling.BILINEAR)
    s = _resize_channels(surround, base_w, base_h, Image.Resampling.BILINEAR)
    l = _luma(f)
    surround_luma = _luma(s)
    compact = _smoothstep(COMPACT_LO, COMPACT_HI, l / np.maximum(surround_luma, 1e-6))
    compressed = f / (1.0 + l * np.float32(FLARE_COMPRESS))[..., None]
    weight = np.float32(0.05) + np.float32(0.95) * compact * compact
    weighted = (compressed * weight[..., None]).astype(np.float32)

    points = [weighted]
    while len(points) < len(GLARE_WEIGHTS):
        if min(points[-1].shape[:2]) < 4:
            break
        points.append(_lt_down(points[-1]))
    glare = _collapse(points, list(GLARE_WEIGHTS), [0.0] * len(GLARE_WEIGHTS))

    taps, total = _aperture_kernel()
    aperture_levels = [
        _apply_aperture(points[min(level, len(points) - 1)], taps, total)
        for level in range(1, APERTURE_LEVELS + 1)
    ]
    # Уровни апертуры имеют разный размер (как t1..t4 в шейдере), а смешиваются
    # они уже в нормированных uv: приводим все к размеру самого крупного.
    common_h, common_w = aperture_levels[0].shape[:2]
    aperture_planes = [
        [
            np.ascontiguousarray(
                _resize_channels(level[..., channel], common_w, common_h, Image.Resampling.BILINEAR)
            )
            for channel in range(3)
        ]
        for level in aperture_levels
    ]

    rx, ry = np.meshgrid(
        (np.arange(base_w, dtype=np.float32) + 0.5) / np.float32(base_w) - np.float32(0.5),
        (np.arange(base_h, dtype=np.float32) + 0.5) / np.float32(base_h) - np.float32(0.5),
    )

    ghosts = np.zeros((base_h, base_w, 3), dtype=np.float32)
    for multiplier, size, tint, coefficient in FLARE_GHOSTS:
        lod = math.log2(max(size / (abs(multiplier) * float(APERTURE_RADIUS)), 1.0))
        mixed = _mixed_aperture_planes(lod, aperture_planes)
        for channel in range(3):
            scale = multiplier * (1.0 + GHOST_DISPERSION * (channel - 1))
            # u2 = 0.5 + ((x + 0.5) / base_w - 0.5) / scale; выборка плоскости
            # идёт через affine-преобразование Pillow (C-код, без gather в numpy).
            plane = mixed[channel]
            ph, pw = plane.shape[:2]
            a_x = pw / (base_w * scale)
            c_x = (0.5 - 0.5 / scale) * pw
            a_y = ph / (base_h * scale)
            c_y = (0.5 - 0.5 / scale) * ph
            # Вес считается по координатам, как в шейдере.
            u2 = np.float32(0.5) + rx / np.float32(scale)
            v2 = np.float32(0.5) + ry / np.float32(scale)
            off_axis = np.sqrt(((u2 - np.float32(0.5)) * np.float32(aspect)) ** 2 + (v2 - np.float32(0.5)) ** 2)
            fade = _frame_fade(u2, v2) * (1.0 - _smoothstep(0.2, 0.75, off_axis))
            sampled = _affine_sample_plane(plane, base_w, base_h, (a_x, c_x), (a_y, c_y))
            ghosts[..., channel] += sampled * fade * np.float32(tint[channel] * coefficient)

    ra_x = rx * np.float32(aspect)
    ra_y = ry
    distance = np.sqrt(ra_x * ra_x + ra_y * ra_y)
    safe = np.maximum(distance, 1e-5)
    toward_x = ra_x / safe
    toward_y = ra_y / safe
    halo_mixed = _mixed_aperture_planes(3.2, aperture_planes)
    halo = np.empty((base_h, base_w, 3), dtype=np.float32)
    for channel in range(3):
        radius = HALO_RADIUS * (1.0 + 0.025 * (channel - 1))
        s_x = -toward_x * (distance - np.float32(radius))
        s_y = -toward_y * (distance - np.float32(radius))
        u2 = np.float32(0.5) + s_x / np.float32(aspect)
        v2 = np.float32(0.5) + s_y
        ring = np.power(np.maximum(1.0 - np.sqrt(s_x * s_x + s_y * s_y) / np.float32(HALO_REACH), 0.0), 4.0)
        fade = ring * _frame_fade(u2, v2)
        sampled = _sample_uv(halo_mixed[channel], u2, v2)
        halo[..., channel] = sampled * fade
    halo *= np.array((0.85, 0.92, 1.0), dtype=np.float32)

    ghosts *= np.float32(GHOST_GAIN)
    halo *= np.float32(HALO_GAIN)
    out = glare * np.float32(GLARE_GAIN)
    out += ghosts
    out += halo
    return out.astype(np.float32)


@dataclass
class LightMaps:
    """Карты света всего кадра на уменьшенной базе (короткая сторона ~720 px)."""

    bloom: np.ndarray | None  # (h, w, 4): rgb свечения + альфа ореола
    flare: np.ndarray | None  # (h, w, 3): блики


def compute_light_maps(
    whole_rgb: np.ndarray,
    glow: float,
    halation: float,
    flares: float,
) -> LightMaps | None:
    """Строит карты света по целому кадру (RGB uint8, любой размер)."""
    glow = float(np.clip(glow, 0.0, 1.0))
    halation = float(np.clip(halation, 0.0, 1.0))
    flares = float(np.clip(flares, 0.0, 1.0))
    need_bloom = glow > 0.0 or halation > 0.0
    need_flare = flares > 0.0
    if not need_bloom and not need_flare:
        return None
    whole = np.asarray(whole_rgb)
    h, w = whole.shape[:2]
    base_w, base_h = _base_size(w, h)
    resample = Image.Resampling.BOX if base_w < w or base_h < h else Image.Resampling.BILINEAR
    small = np.asarray(
        Image.fromarray(whole, "RGB").resize((base_w, base_h), resample),
        dtype=np.uint8,
    )
    linear = small.astype(np.float32) * np.float32(1.0 / 255.0)
    linear *= linear
    luma = _luma(linear)
    clipped = _smoothstep(0.92, 1.0, linear.max(axis=2))
    perceptual = _perceptual(luma)

    glow_cutoff = 0.75 + (0.08 - 0.75) * glow
    halation_cutoff = 0.45 + 0.43 * (1.0 - halation)
    flare_cutoff = 0.94 + (0.72 - 0.94) * flares
    halation_range = max(1.5 - halation_cutoff, 0.1) * 0.6

    bloom = None
    if need_bloom:
        weight_glow = _smoothstep(glow_cutoff, glow_cutoff + GLOW_KNEE, perceptual)
        weight_halation = _smoothstep(halation_cutoff, halation_cutoff + halation_range, perceptual)
        source = np.empty((base_h, base_w, 4), dtype=np.float32)
        source[..., :3] = linear * weight_glow[..., None]
        source[..., 3] = luma * weight_halation
        bloom = _bloom_map(source, halation)

    flare = None
    if need_flare:
        weight_flare = _smoothstep(flare_cutoff, flare_cutoff + FLARE_KNEE, perceptual)
        source_f = linear * (weight_flare * (1.0 + CLIP_BOOST * clipped))[..., None]
        flare = _flare_map(source_f.astype(np.float32), base_w / float(base_h))

    return LightMaps(bloom=bloom, flare=flare)


class LightMapCache:
    """Одноуровневый кэш карт света для предпросмотра.

    При панорамировании 100 %-кропа карты переиспользуются: они зависят от
    целого кадра и трёх ползунков, но не от видимого прямоугольника.
    """

    def __init__(self) -> None:
        self._source: np.ndarray | None = None
        self._params: tuple[float, float, float] | None = None
        self._maps: LightMaps | None = None

    def maps(self, whole_rgb: np.ndarray, glow: float, halation: float, flares: float) -> LightMaps | None:
        params = (
            round(float(np.clip(glow, 0.0, 1.0)), 4),
            round(float(np.clip(halation, 0.0, 1.0)), 4),
            round(float(np.clip(flares, 0.0, 1.0)), 4),
        )
        if self._source is whole_rgb and self._params == params:
            return self._maps
        maps = compute_light_maps(whole_rgb, *params)
        self._source = whole_rgb
        self._params = params
        self._maps = maps
        return maps


def _resize_map_channel(channel: np.ndarray, width: int, height: int, box: tuple[float, float, float, float]) -> np.ndarray:
    if channel.shape[1] == width and channel.shape[0] == height and box == (0.0, 0.0, float(channel.shape[1]), float(channel.shape[0])):
        return channel
    image = Image.fromarray(np.ascontiguousarray(channel, dtype=np.float32), "F")
    resized = image.resize((width, height), Image.Resampling.BILINEAR, box=box)
    return np.asarray(resized, dtype=np.float32)


def _to_linear(rgb_u8: np.ndarray) -> np.ndarray:
    """Кадр uint8 → линейный float32.

    Для света важна линейность, а не точная кривая sRGB: квадрат/корень дают
    пару взаимно обратных преобразований без медленного `pow` на полном кадре
    (на 24 МП `pow` в numpy занимает секунды). Яркость после эффектов
    возвращается тем же корнем, поэтому кадр без изменений остаётся прежним.
    """
    values = rgb_u8.astype(np.float32)
    values *= np.float32(1.0 / 255.0)
    values *= values
    return values


def _to_srgb_u8(linear: np.ndarray) -> np.ndarray:
    """Линейный float32 → sRGB-подобный uint8 (обратный к `_to_linear`)."""
    np.maximum(linear, 0.0, out=linear)
    np.sqrt(linear, out=linear)
    linear *= np.float32(255.0)
    np.rint(linear, out=linear)
    np.clip(linear, 0.0, 255.0, out=linear)
    return linear.astype(np.uint8)


def _smoothstep_inplace(x: np.ndarray, edge0: float, edge1: float) -> np.ndarray:
    """smoothstep, переиспользующий x как рабочую память."""
    x -= np.float32(edge0)
    x *= np.float32(1.0 / max(edge1 - edge0, 1e-6))
    np.clip(x, 0.0, 1.0, out=x)
    square = x * x
    x *= np.float32(-2.0)
    x += np.float32(3.0)
    return square * x


def _apply_glow_inplace(linear: np.ndarray, bloom_rgb: np.ndarray, glow: float) -> None:
    luma = _luma(linear)
    t = luma * np.float32(1.0 / 0.2)
    np.clip(t, 0.0, 1.0, out=t)
    depth = t * t
    depth *= np.float32(3.0) - np.float32(2.0) * t
    depth *= np.float32(0.5)
    depth += np.float32(0.5)
    depth *= np.float32(glow * (0.35 + 0.85 * glow))
    # protection = 1 - smoothstep(1.0, 2.2, luma)
    t2 = luma - np.float32(1.0)
    t2 *= np.float32(1.0 / 1.2)
    np.clip(t2, 0.0, 1.0, out=t2)
    smooth = t2 * t2
    t2 *= np.float32(-2.0)
    t2 += np.float32(3.0)
    smooth *= t2
    scale = depth * (np.float32(1.0) - smooth)
    bloom_rgb[..., 0] *= np.float32(1.03)
    bloom_rgb[..., 2] *= np.float32(0.97)
    linear += bloom_rgb * scale[..., None]


def _apply_halation_inplace(linear: np.ndarray, energy: np.ndarray, amount: float) -> None:
    amount = float(np.clip(amount, 0.0, 1.0))
    energy = np.maximum(energy, 0.0)
    luma = _luma(linear)
    np.maximum(luma, 0.0, out=luma)
    p = np.sqrt(luma)
    np.clip(p, 0.0, 1.5, out=p)
    cut = 0.45 + 0.43 * (1.0 - amount)
    mask = _smoothstep_inplace(p.copy(), cut, cut + 0.12)
    gate = np.float32(1.0) - _smoothstep_inplace(p, 0.75, 1.0)
    factor = np.float32(amount * (0.8 + 1.2 * amount) * 2.6)
    strength = energy.copy()
    strength *= factor
    strength *= np.float32(1.0) - np.float32(0.7) * mask
    strength *= gate
    blend = _smoothstep_inplace(np.clip(energy, 0.0, 1.0), 0.0, 0.6)
    green_tint = np.float32(0.12) + np.float32(0.22) * blend
    blue_tint = np.float32(0.02) + np.float32(0.08) * blend
    mask10 = mask * np.float32(0.10)
    for channel, tint in ((0, np.float32(1.0)), (1, green_tint), (2, blue_tint)):
        plane = linear[..., channel]
        plane += (luma - plane) * mask10 + tint * strength


def apply_light_effects(
    rgb: np.ndarray,
    *,
    glow: float,
    halation: float,
    flares: float,
    light_source: np.ndarray | None = None,
    origin: tuple[int, int] = (0, 0),
    full_size: tuple[int, int] | None = None,
    cache: LightMapCache | None = None,
) -> np.ndarray:
    """Накладывает свечение, ореол и блики на RGB uint8.

    ``light_source`` — целый кадр (RGB uint8), по которому строятся карты
    света; если он не задан, кадром считается сам ``rgb``. ``origin`` и
    ``full_size`` описывают положение ``rgb`` внутри полного кадра (для
    100 %-кропа в предпросмотре).
    """
    glow = float(np.clip(glow, 0.0, 1.0))
    halation = float(np.clip(halation, 0.0, 1.0))
    flares = float(np.clip(flares, 0.0, 1.0))
    if glow <= 0.0 and halation <= 0.0 and flares <= 0.0:
        return rgb
    height, width = rgb.shape[:2]
    full_w, full_h = full_size if full_size is not None else (width, height)
    ox, oy = origin
    source = rgb if light_source is None else light_source
    if cache is not None:
        maps = cache.maps(source, glow, halation, flares)
    else:
        maps = compute_light_maps(source, glow, halation, flares)
    if maps is None:
        return rgb

    out = np.empty_like(rgb)
    for y0 in range(0, height, _STRIP_ROWS):
        rows = min(_STRIP_ROWS, height - y0)
        linear = _to_linear(rgb[y0:y0 + rows])

        def box_for(map_h: int, map_w: int) -> tuple[float, float, float, float]:
            left = ox / full_w * map_w
            right = (ox + width) / full_w * map_w
            top = (oy + y0) / full_h * map_h
            bottom = (oy + y0 + rows) / full_h * map_h
            return (left, top, right, bottom)

        if maps.bloom is not None and (glow > 0.0 or halation > 0.0):
            map_h, map_w = maps.bloom.shape[:2]
            box = box_for(map_h, map_w)
            if glow > 0.0:
                bloom_rgb = np.empty((rows, width, 3), dtype=np.float32)
                for channel in range(3):
                    bloom_rgb[..., channel] = _resize_map_channel(maps.bloom[..., channel], width, rows, box)
                _apply_glow_inplace(linear, bloom_rgb, glow)
            if halation > 0.0:
                energy = _resize_map_channel(maps.bloom[..., 3], width, rows, box)
                _apply_halation_inplace(linear, energy, halation)

        if maps.flare is not None and flares > 0.0:
            map_h, map_w = maps.flare.shape[:2]
            box = box_for(map_h, map_w)
            flare_rgb = np.empty((rows, width, 3), dtype=np.float32)
            for channel in range(3):
                flare_rgb[..., channel] = _resize_map_channel(maps.flare[..., channel], width, rows, box)
            luma = _luma(np.maximum(linear, 0.0))
            protection = np.float32(1.0) - _smoothstep_inplace(luma, 1.0, 2.2)
            protection *= np.float32(flares)
            linear += flare_rgb * protection[..., None]

        out[y0:y0 + rows] = _to_srgb_u8(linear)
    return out


# --- Зерно ----------------------------------------------------------------


def _hash_grid(ix0: int, iy0: int, nx: int, ny: int, seed: int) -> np.ndarray:
    """Детерминированная таблица случайных значений [-1, 1] по индексам ячеек."""
    xs = (np.arange(ix0, ix0 + nx, dtype=np.int64) & _GRAIN_MASK)[None, :].astype(np.uint32)
    ys = (np.arange(iy0, iy0 + ny, dtype=np.int64) & _GRAIN_MASK)[:, None].astype(np.uint32)
    with np.errstate(over="ignore"):
        h = xs * np.uint32(374761393) + ys * np.uint32(668265263)
        h = h + (np.uint32(seed & _GRAIN_MASK) * np.uint32(2246822519) + np.uint32(0x9E3779B9))
        h ^= h >> np.uint32(15)
        h *= np.uint32(2246822519)
        h ^= h >> np.uint32(13)
        h *= np.uint32(3266489917)
        h ^= h >> np.uint32(16)
    return (h.astype(np.float32) * np.float32(2.0 / 4294967295.0) - np.float32(1.0)).astype(np.float32)


def _grain_layer(
    origin: tuple[int, int],
    full_size: tuple[int, int],
    y0: int,
    rows: int,
    width: int,
    spacing: float,
    seed: int,
    *,
    normalize: bool,
) -> np.ndarray:
    ox, oy = origin
    fw, fh = full_size
    spacing = float(max(spacing, 1.0))
    ax = 1.0 / spacing
    q_min_x = (ox + 0.5 - fw / 2.0) / spacing
    q_max_x = (ox + width - 0.5 - fw / 2.0) / spacing
    q_min_y = (oy + y0 + 0.5 - fh / 2.0) / spacing
    q_max_y = (oy + y0 + rows - 0.5 - fh / 2.0) / spacing
    ix0 = int(math.floor(q_min_x)) - 1
    iy0 = int(math.floor(q_min_y)) - 1
    nx = int(math.floor(q_max_x)) - ix0 + 3
    ny = int(math.floor(q_max_y)) - iy0 + 3
    grid = _hash_grid(ix0, iy0, nx, ny, seed)
    cx = 0.5 + (ox - fw / 2.0) / spacing - ix0
    cy = 0.5 + (oy + y0 - fh / 2.0) / spacing - iy0
    image = Image.fromarray(grid, "F")
    warped = image.transform(
        (width, rows),
        Image.Transform.AFFINE,
        (ax, 0.0, cx, 0.0, ax, cy),
        resample=Image.Resampling.BILINEAR,
    )
    values = np.asarray(warped, dtype=np.float32)
    if normalize:
        values = values * GRAIN_NORM
    return values


def _grain_octave(
    origin: tuple[int, int],
    full_size: tuple[int, int],
    y0: int,
    rows: int,
    width: int,
    cell: float,
    roughness: float,
    seed: int,
) -> np.ndarray:
    def layer(scale: float, layer_seed: int, *, normalized: bool = True) -> np.ndarray:
        amplitude = min(scale, 1.0)
        values = _grain_layer(
            origin, full_size, y0, rows, width, max(scale, 1.0), layer_seed, normalize=normalized,
        )
        return values * np.float32(amplitude) if amplitude != 1.0 else values

    fine = layer(cell, seed * 3)
    coarse = layer(cell * 2.3, seed * 3 + 1)
    clumps = layer(cell * 4.0, seed * 3 + 2, normalized=False)
    layered = (fine + np.float32(0.7 * roughness) * coarse) * (
        1.0 + np.float32(0.9 * roughness) * clumps
    )
    r2 = roughness * roughness
    return (layered / np.float32(math.sqrt((1.0 + 0.49 * r2) * (1.0 + 0.149 * r2)))).astype(np.float32)


def _film_grain_rows(
    origin: tuple[int, int],
    full_size: tuple[int, int],
    y0: int,
    rows: int,
    width: int,
    grain_size: float,
    scale: float,
    roughness: float,
) -> np.ndarray:
    level = math.log2(grain_size)
    base = math.floor(level)
    t = level - base
    seed = int(base) + 64
    a = _grain_octave(origin, full_size, y0, rows, width, (2.0 ** base) * scale, roughness, seed)
    a *= np.float32(1.0 - t)
    b = _grain_octave(origin, full_size, y0, rows, width, (2.0 ** (base + 1)) * scale, roughness, seed + 1)
    b *= np.float32(t)
    denominator = float(math.sqrt((1.0 - t) ** 2 + t ** 2))
    return ((a + b) / np.float32(denominator)).astype(np.float32)


def grain_strength(amount: float) -> float:
    """Шкала Fotokor: ползунок 0..100 превращается в 0..0.4 перед шейдером."""
    return float(np.clip(amount, 0.0, 1.0)) * 100.0 / 250.0


def apply_grain(
    rgb: np.ndarray,
    *,
    amount: float,
    size: float,
    roughness: float,
    film: bool,
    origin: tuple[int, int] = (0, 0),
    full_size: tuple[int, int] | None = None,
) -> np.ndarray:
    """Накладывает плёночное или стандартное зерно на RGB uint8.

    ``amount``/``size``/``roughness`` — доли ползунков 0..1 (как в настройках
    пакетной ретуши). ``origin``/``full_size`` задают положение кадра внутри
    полного снимка для 100 %-кропа в предпросмотре.
    """
    amount = float(np.clip(amount, 0.0, 1.0))
    if amount <= 0.0:
        return rgb
    size = float(np.clip(size, 0.0, 1.0))
    roughness = float(np.clip(roughness, 0.0, 1.0))
    height, width = rgb.shape[:2]
    full_w, full_h = full_size if full_size is not None else (width, height)
    ref_short = max(1.0, float(min(full_w, full_h)))
    scale = max(0.1, ref_short / GRAIN_REFERENCE)
    grain_size = 0.243 * 2.0 ** (size * 100.0 / 60.0)
    strength = grain_strength(amount)
    out = np.empty_like(rgb)
    for y0 in range(0, height, _GRAIN_STRIP_ROWS):
        rows = min(_GRAIN_STRIP_ROWS, height - y0)
        noise = _film_grain_rows(origin, (full_w, full_h), y0, rows, width, grain_size, scale, roughness)
        base = rgb[y0:y0 + rows].astype(np.float32) * np.float32(1.0 / 255.0)
        luma = np.clip(_luma(base), 0.0005, 0.9995)
        if film:
            response = (
                _smoothstep(0.04, 0.22, luma)
                * np.power(luma, 0.6)
                * (1.0 - 0.25 * _smoothstep(0.92, 1.0, luma))
            )
            delta = noise * np.float32(strength) * response * np.float32(0.12)
        else:
            grained = luma / (luma + (1.0 - luma) * np.exp(-noise * np.float32(strength)))
            delta = grained - luma
        result = base + delta[..., None]
        out[y0:y0 + rows] = np.clip(np.rint(result * 255.0), 0.0, 255.0).astype(np.uint8)
    return out
