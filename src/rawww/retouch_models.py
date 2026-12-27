## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Модельные этапы ретуши кожи Retouch4me и их слоевое смешивание.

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
    "heal_det": "retouch_heal_det.ort",
    "heal_inpaint": "retouch_heal_inpaint.ort",
    "skin_tone": "retouch_skintone.ort",
    "mattifier": "retouch_mattifier.ort",
    "dodge_burn": "retouch_dodgeburn.ort",
    "gender": "retouch_gender.ort",
}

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
class RetouchCache:
    """Кэш слоёв для одного кадра; переживает движение ползунков в превью.

    При смене базиса (включении/выключении Heal) модельные слои сбрасываются:
    они считаются от полного healed-кадра, а без Heal — от исходника. Сам
    healed-кадр остаётся в кэше и переиспользуется при возврате Heal.
    """

    heal: HealLayer | None = None
    base_heal: bool | None = None
    tone: SkinToneLayer | None = None
    mattifier: MattifierLayer | None = None
    dodge: DodgeBurnLayer | None = None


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
    """Ленивые CPU-сессии Retouch4me-моделей для одного процесса-воркера.

    Сессии создаются по требованию и остаются в памяти: на десктопе их веса
    занимают десятки мегабайт, а перезагрузка .ort на каждый кадр дала бы
    заметную постоянную задержку. Арена и memory pattern отключены, чтобы
    память активаций возвращалась системе после каждого этапа.
    """

    def __init__(self, models_dir: Path, threads: int | None = None) -> None:
        self.models_dir = Path(models_dir)
        cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 4
        self.threads = max(1, min(4, int(threads if threads is not None else cpus)))
        self._lock = threading.Lock()
        self._sessions: dict[str, object] = {}
        self._inputs: dict[str, list[str]] = {}
        self._inpaint_sessions: list[object] | None = None
        self._inpaint_inputs: list[str] | None = None

    def path(self, key: str) -> Path:
        return self.models_dir / MODEL_FILES[key]

    def missing(self, keys: tuple[str, ...] = ("segmenter", "face_parser", "heal_det", "heal_inpaint", "skin_tone", "mattifier", "dodge_burn", "gender")) -> list[str]:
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
                    options = _session_options(ort, self.threads)
                    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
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
    """Порт Retouch4me Heal: детектор 120 и inpaint 133 по маске дефектов."""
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
    """Досчитывает недостающие слои в кэш; False — запрос устарел."""
    # Этап включается, если сила больше нуля хотя бы у одной группы лиц:
    # при раздельной ретуши «Все лица» могут стоять на нуле, а мужчины или
    # женщины — быть активны.
    heal_active = stage_active(settings, "heal_strength")
    if cache.base_heal != heal_active:
        cache.base_heal = heal_active
        cache.tone = None
        cache.mattifier = None
        cache.dodge = None
    if stale is not None and stale():
        return False
    if heal_active and cache.heal is None:
        cache.heal = heal_layer(runner, rgb, masks.skin, masks.faces)
        if stale is not None and stale():
            return False
    base = cache.heal.image if heal_active and cache.heal is not None else rgb
    # Как в Arams: Heal → Mattifier → Dodge Burn → Skin Tone. Считаем слои
    # независимо от healed-кадра, поэтому порядок вычисления не важен.
    if stage_active(settings, "dodge_burn") and cache.dodge is None:
        cache.dodge = dodge_burn_layer(runner, base, masks.faces)
        if stale is not None and stale():
            return False
    if stage_active(settings, "matte_strength") and cache.mattifier is None:
        cache.mattifier = mattifier_layer(runner, base, masks.faces)
        if stale is not None and stale():
            return False
    if stage_active(settings, "tone_strength") and cache.tone is None:
        cache.tone = skin_tone_layer(runner, base, masks.faces)
        if stale is not None and stale():
            return False
    return True


__all__ = [
    "DodgeBurnLayer",
    "HealLayer",
    "MattifierLayer",
    "ModelRunner",
    "RetouchCache",
    "SkinToneLayer",
    "apply_dodge_burn_mask",
    "apply_skin_tone_layer",
    "blend_heal",
    "blend_mattifier",
    "classify_gender",
    "dodge_burn_layer",
    "gender_input",
    "heal_layer",
    "mattifier_layer",
    "prepare_layers",
    "skin_tone_layer",
]
