## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Изолированный ONNX-пайплайн пакетной ретуши.

Этот модуль импортируется только дочерним процессом. Так сессии ONNX и их
нативная память никогда не попадают в процесс интерфейса Контрольки.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
import os
import threading
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from .film_effects import LightMapCache, apply_grain, apply_light_effects
from .retouch_core_math import (
    StrengthField,
    blend_heal,
    stage_active,
    stage_strengths,
)
from .retouch_models import (
    ModelRunner,
    RetouchCache,
    apply_dodge_burn_mask,
    apply_skin_tone_layer,
    blend_mattifier,
    blend_normal_layer,
    classify_gender,
    prepare_layers,
)


@dataclass(frozen=True)
class RetouchSettings:
    """Параметры этапов ретуши, передаваемые воркеру как простые данные."""

    tone_strength: float = 0.50
    matte_strength: float = 0.0
    dodge_burn: float = 0.0
    # Сила этапа «Дефекты кожи» (Heal): 0 — этап не запускается.
    heal_strength: float = 1.0
    # Clean Backdrop (очистка фона): сила Alpha1, масштаб загрязнений,
    # Automask и MaskNotSkin. Нулевая сила выключает этап и модель не грузится.
    # MaskNotSkin включён по умолчанию: кожа и волосы защищены от эффекта.
    clean_strength: float = 0.0
    clean_scale: str = "large"
    clean_automask: bool = True
    clean_mask_not_skin: bool = True
    # Fabric (разглаживание одежды): сила Alpha1, всегда автоматический
    # масштаб и MaskNotSkin. Эффект по умолчанию ограничен маской одежды,
    # чтобы не затрагивать фон; дополнительные переключатели не нужны.
    fabric_strength: float = 0.0
    fabric_scale: str = "auto"
    fabric_mask_not_skin: bool = True
    # Тон и цвет кадра идут после ретуши кожи: -1..1, где 0 — без изменений.
    brightness: float = 0.0
    contrast: float = 0.0
    saturation: float = 0.0
    lut_path: str = ""
    lut_strength: float = 1.0
    # Световые эффекты (0..1): свечение, ореол и блики до таблицы, зерно после.
    glow: float = 0.0
    halation: float = 0.0
    flares: float = 0.0
    grain_amount: float = 0.0
    grain_size: float = 0.25
    grain_roughness: float = 0.5
    grain_film: bool = False
    # Раздельная ретушь по полу: поля силы выше — вкладка «Все лица».
    # В overrides попадают только переопределённые этапы мужчин или женщин;
    # отсутствующий этап наследует «Все лица».
    split_gender: bool = False
    male_overrides: dict[str, float] | None = None
    female_overrides: dict[str, float] | None = None


@dataclass(frozen=True)
class SkinMasks:
    """Маски кадра: кожа, лица и радиальные маски пола.

    Считается один раз на кадр и переиспользуется при движении ползунков:
    ползунки меняют только прозрачность готовых слоёв, но не то, где кожа.

    `faces` — рамки найденных лиц в координатах кадра: по их высоте модели
    этапов выбирают рабочий масштаб кадра. `male_mask`/`female_mask` — мягкие
    радиальные маски вокруг лиц 0..255 (R/G канал маски Arams); вне них и у
    лиц с неопределённым полом действует «Все лица».
    """

    skin: np.ndarray
    face_area: np.ndarray | None
    face_scale: float
    faces: tuple[tuple[float, float, float, float], ...] = ()
    male_mask: np.ndarray | None = None
    female_mask: np.ndarray | None = None
    face_genders: tuple[str, ...] = ()
    # Пол и маски пола считаются лениво, только когда включено разделение:
    # при выключенном чекбоксе модель пола не запускается вообще.
    gender_ready: bool = False
    # clothes — мягкая маска одежды (класс 4 сегментатора): Fabric работает
    # только в ней, чтобы не затрагивать фон. protected — объединение кожи,
    # волос и деталей лица для MaskNotSkin; обе маски 0..255 в размере кадра.
    clothes: np.ndarray | None = None
    protected: np.ndarray | None = None


@dataclass(frozen=True)
class FinishContext:
    """Положение обрабатываемого фрагмента внутри полного кадра.

    Нужен только для 100 %-кропа в предпросмотре: карты света и зерно
    обязаны считаться от целого кадра, иначе эффекты «дышат» при прокрутке.
    `whole` — уменьшенный целый кадр (RGB uint8) для построения карт света.
    """

    origin: tuple[int, int] = (0, 0)
    full_size: tuple[int, int] | None = None
    whole: np.ndarray | None = None


@dataclass(frozen=True)
class CubeLut:
    """Таблица .cube: значения в порядке файла и границы входного диапазона.

    Хранится плоским списком именно потому, что в таком виде её принимает
    `ImageFilter.Color3DLUT`: порядок обхода у Pillow и у формата .cube один и
    тот же — быстрее всего меняется красный канал.
    """

    size: int
    table: list[float]
    domain_min: tuple[float, float, float]
    domain_max: tuple[float, float, float]


def load_cube_lut(path: str | Path) -> CubeLut:
    """Читает 3D-таблицу .cube (Adobe Cube LUT Specification 1.0).

    Одномерные таблицы не поддерживаются: в них нет смысла для творческих
    пресетов, а ошибку лучше показать пользователю сразу, чем молча испортить
    цвет всей партии.
    """
    size = 0
    domain_min = (0.0, 0.0, 0.0)
    domain_max = (1.0, 1.0, 1.0)
    table: list[float] = []
    with Path(path).open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            head, _, rest = line.partition(" ")
            key = head.upper()
            if key == "LUT_3D_SIZE":
                size = int(rest)
            elif key == "DOMAIN_MIN":
                domain_min = tuple(float(value) for value in rest.split())
            elif key == "DOMAIN_MAX":
                domain_max = tuple(float(value) for value in rest.split())
            elif key == "LUT_1D_SIZE":
                raise ValueError("одномерные таблицы .cube не поддерживаются")
            elif key in {"TITLE", "LUT_3D_INPUT_RANGE"}:
                continue
            else:
                table.extend(float(value) for value in line.split())
    if size < 2 or len(table) != size ** 3 * 3:
        raise ValueError("файл .cube неполный или без LUT_3D_SIZE")
    return CubeLut(size, table, domain_min, domain_max)


def apply_lut(rgb: np.ndarray, lut: CubeLut, strength: float) -> np.ndarray:
    """Накладывает 3D-таблицу с заданной силой поверх готового кадра.

    Интерполяцию считает Pillow в нативном коде, а сила — обычное смешивание с
    исходным кадром: так ползунок работает предсказуемо на любой таблице.
    """
    strength = float(np.clip(strength, 0, 1))
    if strength <= 0.0:
        return rgb
    source = rgb
    if lut.domain_min != (0.0, 0.0, 0.0) or lut.domain_max != (1.0, 1.0, 1.0):
        # Нестандартный домен: сжимаем вход в 0..1 таблицы, иначе Pillow
        # обрежет края и картинка поедет по контрасту.
        low = np.array(lut.domain_min, dtype=np.float32) * 255
        high = np.array(lut.domain_max, dtype=np.float32) * 255
        span = np.maximum(high - low, np.float32(1e-3))
        source = np.clip((rgb.astype(np.float32) - low) / span * 255, 0, 255).astype(np.uint8)
    filtered = np.asarray(
        Image.fromarray(source, "RGB").filter(ImageFilter.Color3DLUT(lut.size, lut.table)),
        dtype=np.uint8,
    )
    if strength >= 1.0:
        return filtered
    result = np.empty(rgb.shape, dtype=np.uint8)
    for y in range(0, rgb.shape[0], 512):
        base = rgb[y:y + 512].astype(np.float32)
        result[y:y + 512] = np.clip(base + (filtered[y:y + 512].astype(np.float32) - base) * strength, 0, 255).astype(np.uint8)
    return result


def adjust_colour(rgb: np.ndarray, brightness: float, contrast: float, saturation: float) -> np.ndarray:
    """Правит яркость, контраст и насыщенность средствами Pillow.

    Значения задаются как -1..1 вокруг нуля: ноль на ползунке обязан оставлять
    кадр неизменным, поэтому в множитель Pillow уходит `1 + значение`.
    """
    amounts = (
        (ImageEnhance.Brightness, float(np.clip(brightness, -1, 1))),
        (ImageEnhance.Contrast, float(np.clip(contrast, -1, 1))),
        (ImageEnhance.Color, float(np.clip(saturation, -1, 1))),
    )
    if not any(amount for _, amount in amounts):
        return rgb
    image = Image.fromarray(rgb, "RGB")
    for enhancer, amount in amounts:
        if amount:
            image = enhancer(image).enhance(1.0 + amount)
    return np.asarray(image, dtype=np.uint8)


MASK_SIDE = 1600

# Классы парсинга лица, которых ретушь не касается: брови (2, 3), глаза и очки
# (4, 5, 6), серьги (9), рот с губами и зубами (11, 12, 13), ожерелье (15),
# одежда (16), волосы и головной убор (17, 18).
_GUARD_LABELS = (2, 3, 4, 5, 6, 9, 11, 12, 13, 15, 16, 17, 18)
# Для защиты от Fabric/Clean волосы и детали лица защищаются отдельно, а
# одежда (16) сюда не входит: её как раз и нужно разглаживать.
_FACE_PROTECT_LABELS = (2, 3, 4, 5, 6, 9, 11, 12, 13, 15, 17, 18)


def _guard_dilation(softness: float) -> int:
    """Нечётный размер окна расширения запретной зоны под радиус размытия кожи."""
    return max(3, int(round(softness)) * 2 + 1)


def _resize_map(values: np.ndarray, size: tuple[int, int], resample: Image.Resampling) -> np.ndarray:
    return np.asarray(Image.fromarray(values.astype(np.float32), "F").resize(size, resample), dtype=np.float32)


def crop_masks(masks: SkinMasks, box: tuple[float, float, float, float], target: tuple[int, int]) -> SkinMasks:
    """Переносит маски целого кадра на кроп предпросмотра.

    При 100 % обрабатывается только видимый кусок, и считать по нему маски
    нельзя: когда лицо не влезает в кроп целиком, детектор его не находит,
    парсинг не запускается и в маске остаются губы с глазами. Поэтому маски
    считаются по кадру целиком, а сюда приходит прямоугольник `box` в их
    координатах и размер `target` кропа, к которому маски применят.
    """
    left, top, right, bottom = box
    width = max(1e-3, right - left)
    height = max(1e-3, bottom - top)
    skin = np.asarray(
        Image.fromarray(masks.skin, "L").resize(target, Image.Resampling.BILINEAR, box=box),
        dtype=np.uint8,
    )
    face_area = None
    if masks.face_area is not None:
        face_area = np.asarray(
            Image.fromarray(masks.face_area, "F").resize(target, Image.Resampling.BILINEAR, box=box),
            dtype=np.float32,
        )
    # Размер лица задаёт радиусы фильтров, поэтому он пересчитывается в пиксели
    # кропа: на увеличенном куске то же лицо занимает больше пикселей.
    scale_x, scale_y = target[0] / width, target[1] / height
    faces = tuple(
        (
            (face[0] - left) * scale_x,
            (face[1] - top) * scale_y,
            (face[2] - left) * scale_x,
            (face[3] - top) * scale_y,
        )
        for face in masks.faces
    )

    def crop_map(values: np.ndarray | None) -> np.ndarray | None:
        if values is None:
            return None
        return np.asarray(
            Image.fromarray(values, "L").resize(target, Image.Resampling.BILINEAR, box=box),
            dtype=np.uint8,
        )

    return SkinMasks(
        skin,
        face_area,
        masks.face_scale * target[0] / width,
        faces,
        crop_map(masks.male_mask),
        crop_map(masks.female_mask),
        masks.face_genders,
        masks.gender_ready,
        crop_map(masks.clothes),
        crop_map(masks.protected),
    )


def build_gender_masks(
    size: tuple[int, int],
    faces: list[tuple[tuple[float, float, float, float], str]] | tuple[tuple[tuple[float, float, float, float], str], ...],
) -> tuple[np.ndarray, np.ndarray]:
    """Строит радиальные маски мужчин и женщин как ``iAt`` в Arams.

    Для каждой рамки в координатах холста берётся центр, радиус
    ``0.6 * max(ширина, высота)`` и внешняя граница ``1.3 * радиус``: до
    радиуса вес 1, дальше линейно спадает до нуля. Канал R — мужчины, G —
    женщины; лица с неопределённым полом не пишутся ни в один канал, поэтому
    для них, как и вне масок, действует сила «Все лица». Пересекающиеся
    маски одного канала объединяются максимумом, как в оригинальном шейдере.
    """
    width, height = max(1, int(size[0])), max(1, int(size[1]))
    male = np.zeros((height, width), dtype=np.uint8)
    female = np.zeros((height, width), dtype=np.uint8)
    for box, gender in faces:
        if gender not in ("male", "female"):
            continue
        left, top, right, bottom = (float(value) for value in box[:4])
        if not all(math.isfinite(value) for value in (left, top, right, bottom)):
            continue
        if right <= left or bottom <= top:
            continue
        # Округление/усечение как Math.round/Math.trunc в рендерере Arams.
        x0 = math.floor(left + 0.5)
        y0 = math.floor(top + 0.5)
        x1 = math.floor(right + 0.5)
        y1 = math.floor(bottom + 0.5)
        cx = math.trunc((x0 + x1) / 2)
        cy = math.trunc((y0 + y1) / 2)
        radius = max(abs(x1 - x0), abs(y1 - y0)) * 0.6
        inner = math.trunc(radius)
        outer = math.trunc(radius * 1.3)
        if outer <= 0:
            continue
        x_start = max(0, math.floor(cx - outer))
        x_end = min(width - 1, math.ceil(cx + outer))
        y_start = max(0, math.floor(cy - outer))
        y_end = min(height - 1, math.ceil(cy + outer))
        if x_start > x_end or y_start > y_end:
            continue
        yy, xx = np.ogrid[y_start:y_end + 1, x_start:x_end + 1]
        distance = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
        if outer == inner:
            weight = np.where(distance <= outer, 1.0, 0.0)
        else:
            weight = np.where(
                distance <= inner,
                1.0,
                np.where(
                    distance > outer,
                    0.0,
                    np.maximum(0.0, (outer - distance) / (outer - inner)),
                ),
            )
        value = np.floor(weight * 255.0 + 0.5).astype(np.uint8)
        target = male if gender == "male" else female
        region = target[y_start:y_end + 1, x_start:x_end + 1]
        np.maximum(region, value, out=region)
    return male, female


class SkinRetoucher:
    """Владеет ONNX-сессиями только до завершения процесса-воркера."""

    def __init__(self, models_dir: Path, threads: int | None = None) -> None:
        import onnxruntime as ort
        from .onnx_sessions import ModelSession

        segmenter = models_dir / "selfie_multiclass_256x256.onnx"
        face_parser = models_dir / "face_parsing_resnet18.onnx"
        self._runner = ModelRunner(models_dir, threads=threads)
        missing = [path.name for path in (segmenter, face_parser) if not path.is_file()]
        missing.extend(self._runner.missing())
        if missing:
            raise RuntimeError("Не найдены ONNX-модели: " + ", ".join(missing))
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._options = options
        self._segmenter = ModelSession(segmenter, options)
        self._face_parser = ModelSession(face_parser, options)
        self._segmenter_input = self._segmenter.get_inputs()[0].name
        self._face_parser_input = self._face_parser.get_inputs()[0].name
        cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 4
        # Пул остаётся только для параллельного разбора нескольких лиц:
        # тяжёлые модели этапов уже сами используют потоки ONNX Runtime.
        self._workers = max(1, cpus)
        self._tile_pool: ThreadPoolExecutor | None = None
        self._tile_lock = threading.Lock()
        self._lut_lock = threading.Lock()
        self._lut_cache: tuple[tuple[str, int], CubeLut] | None = None

    def skin_masks(self, rgb: np.ndarray, *, include_gender: bool = False) -> SkinMasks:
        """Считает маски кожи отдельно от обработки.

        Маски зависят только от кадра, поэтому предпросмотр считает их один раз и
        передаёт в `process` при каждом движении ползунка: сегментация и
        разбор лица стоят больше, чем весь цветовой этап на кадре превью.
        Пол и радиальные маски пола считаются только при `include_gender=True`;
        иначе их можно получить позже через `ensure_gender_masks` без повторного
        разбора кожи и лица.
        """
        return SkinMasks(*self._skin_masks(rgb, include_gender=include_gender))

    def ensure_gender_masks(self, rgb: np.ndarray, masks: SkinMasks) -> SkinMasks:
        """Досчитывает маски пола к уже готовым маскам кадра.

        Сегментация кожи, детектор и парсер лица повторно не запускаются:
        используются уже найденные рамки `masks.faces`. Вызывается только при
        включённом разделении по полу.
        """
        if masks.gender_ready:
            return masks
        canvas = self._canvas(rgb.shape[1], rgb.shape[0])
        male_mask, female_mask, face_genders = self._gender_masks(rgb, masks.faces, canvas)
        return SkinMasks(
            masks.skin,
            masks.face_area,
            masks.face_scale,
            masks.faces,
            male_mask,
            female_mask,
            face_genders,
            True,
            masks.clothes,
            masks.protected,
        )

    def _skin_masks(
        self, rgb: np.ndarray, *, include_gender: bool = False
    ) -> tuple[
        np.ndarray,
        np.ndarray | None,
        float,
        tuple[tuple[float, float, float, float], ...],
        np.ndarray | None,
        np.ndarray | None,
        tuple[str, ...],
        bool,
        np.ndarray,
        np.ndarray,
    ]:
        height, width = rgb.shape[:2]
        resized = np.asarray(Image.fromarray(rgb).resize((256, 256), Image.Resampling.BILINEAR), dtype=np.float32) / 255
        logits = self._segmenter.run(None, {self._segmenter_input: resized[None]})[0][0]
        classes = np.argmax(logits, axis=-1)
        # selfie_multiclass_256x256: 0 фон, 1 волосы, 2/3 кожа тела/лица,
        # 4 одежда, 5 аксессуары. Кожа и волосы защищаются от Clean/Fabric,
        # а Fabric ограничивается только областью одежды, чтобы не трогать фон.
        selected = np.where((classes == 2) | (classes == 3), 255, 0).astype(np.uint8)
        binary = Image.fromarray(selected).filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
        hair_selected = np.where(classes == 1, 255, 0).astype(np.uint8)
        clothes_selected = np.where(classes == 4, 255, 0).astype(np.uint8)
        # Вся арифметика масок идёт на рабочем холсте: сама маска родом из
        # сеток 256 и 512 пикселей, так что размывать и склеивать её на полном
        # кадре в десятки мегапикселей значит платить за точность, которой там нет.
        canvas = self._canvas(width, height)
        softness = max(1.4, min(canvas) * .0028)
        binary = binary.resize(canvas, Image.Resampling.NEAREST)
        skin_image = binary.filter(ImageFilter.GaussianBlur(softness))
        hair_image = (
            Image.fromarray(hair_selected, "L")
            .resize(canvas, Image.Resampling.NEAREST)
            .filter(ImageFilter.MaxFilter(3))
            .filter(ImageFilter.GaussianBlur(softness))
        )
        clothes_binary = Image.fromarray(clothes_selected, "L").filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
        clothes_image = (
            clothes_binary.resize(canvas, Image.Resampling.NEAREST).filter(ImageFilter.GaussianBlur(softness))
        )
        face_skin, face_coverage, face_area, face_scale, faces, face_protect = self._facial_masks(rgb, canvas)
        if face_skin is not None and face_coverage is not None:
            # Сегментатор человека не различает детали лица. Внутри рамки лица его
            # ответ заменяется семантической маской, иначе губы и белки глаз иногда
            # попадают в ретушь даже при идеальных лендмарках.
            coverage = face_coverage.astype(np.float32) / 255.0
            merged = np.asarray(skin_image, dtype=np.float32) * (1.0 - coverage) + face_skin.astype(np.float32)
            skin_image = Image.fromarray(np.clip(merged, 0, 255).astype(np.uint8), "L")
        protected_canvas = np.maximum(
            np.asarray(skin_image, dtype=np.uint8),
            np.asarray(hair_image, dtype=np.uint8),
        )
        if face_protect is not None:
            protected_canvas = np.maximum(protected_canvas, np.asarray(face_protect, dtype=np.uint8))
        skin = np.asarray(skin_image.resize((width, height), Image.Resampling.BILINEAR), dtype=np.uint8)
        protected = np.asarray(
            Image.fromarray(protected_canvas, "L").resize((width, height), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        clothes = np.asarray(
            clothes_image.resize((width, height), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        if face_area is not None:
            face_area = _resize_map(face_area, (width, height), Image.Resampling.BILINEAR)
        if include_gender:
            male_mask, female_mask, face_genders = self._gender_masks(rgb, faces, canvas)
        else:
            male_mask, female_mask, face_genders = None, None, ()
        if face_scale <= 0:
            # Без найденного лица (кроп 100 %, спина, руки) остаётся оценка по кадру.
            face_scale = min(height, width) * .38
        return (
            skin,
            face_area,
            face_scale,
            faces,
            male_mask,
            female_mask,
            face_genders,
            include_gender,
            clothes,
            protected,
        )

    def _gender_masks(
        self,
        rgb: np.ndarray,
        faces: tuple[tuple[float, float, float, float], ...],
        canvas: tuple[int, int],
    ) -> tuple[np.ndarray | None, np.ndarray | None, tuple[str, ...]]:
        """Определяет пол лиц и строит радиальные маски в размере холста."""
        if not faces:
            return None, None, ()
        genders: list[str] = []
        for box in faces:
            runner = getattr(self, "_runner", None)
            if runner is None:
                genders.append("unknown")
                continue
            # Ошибка модели пола не должна отменять ретушь: лицо останется
            # неопределённым и получит настройки «Все лица».
            genders.append(classify_gender(runner, rgb, box))
        face_genders = tuple(genders)
        if not any(gender in ("male", "female") for gender in genders):
            return None, None, face_genders
        height, width = rgb.shape[:2]
        cw, ch = canvas
        sx, sy = cw / float(width), ch / float(height)
        scaled = [
            (
                (box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy),
                gender,
            )
            for box, gender in zip(faces, genders)
        ]
        male_canvas, female_canvas = build_gender_masks(canvas, scaled)
        male_mask = np.asarray(
            Image.fromarray(male_canvas, "L").resize((width, height), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        female_mask = np.asarray(
            Image.fromarray(female_canvas, "L").resize((width, height), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        return male_mask, female_mask, face_genders

    @staticmethod
    def _canvas(width: int, height: int) -> tuple[int, int]:
        """Размер рабочего холста масок: длинная сторона не больше MASK_SIDE."""
        share = min(1.0, MASK_SIDE / max(width, height))
        return max(64, round(width * share)), max(64, round(height * share))

    def mask(self, rgb: np.ndarray) -> np.ndarray:
        """Возвращает маску кожи для внешних проверок без деталей лица."""
        return self._skin_masks(rgb)[0]

    def _facial_masks(
        self, rgb: np.ndarray, canvas: tuple[int, int]
    ) -> tuple[
        np.ndarray | None,
        np.ndarray | None,
        np.ndarray | None,
        float,
        tuple[tuple[float, float, float, float], ...],
        np.ndarray | None,
    ]:
        """Уточняет кожу лица по классам и сообщает характерный размер лица.

        Лендмарки/детектор используются только для быстрого поиска и кадрирования
        лиц. Принадлежность пикселя коже определяет отдельная модель парсинга:
        геометрические контуры не способны надёжно исключить помаду, глаза и волосы.
        Размер лица нужен выравниванию тона: радиусы фильтров задаются в долях
        лица, иначе на портрете и ростовом кадре сглаживаются разные детали.

        Разбор лица идёт по кропу оригинала, а маски собираются на холсте
        `canvas`: ответ парсинга всё равно приходит сеткой 512 пикселей.
        Возвращает также защитную маску волос и деталей лица для Clean/Fabric.
        """
        try:
            from .face_analysis import _detect

            boxes, _landmarks, _scores = _detect(Image.fromarray(rgb), threshold=.55)
        except Exception:
            return None, None, None, 0.0, (), None
        if not len(boxes):
            return None, None, None, 0.0, (), None
        width, height = rgb.shape[1], rgb.shape[0]
        share = min(canvas[0] / width, canvas[1] / height)
        parsed_skin = Image.new("L", canvas, 0)
        parsed_guard = Image.new("L", canvas, 0)
        parsed_protect = Image.new("L", canvas, 0)
        coverage = Image.new("L", canvas, 0)
        skin_draw = ImageDraw.Draw(parsed_skin)
        guard_draw = ImageDraw.Draw(parsed_guard)
        protect_draw = ImageDraw.Draw(parsed_protect)
        coverage_draw = ImageDraw.Draw(coverage)
        image = Image.fromarray(rgb, "RGB")
        widths: list[float] = []
        faces: list[tuple[float, float, float, float]] = []
        jobs: list[tuple[tuple[float, float, float, float], tuple[int, int, int, int], np.ndarray]] = []
        for box in boxes:
            left, top, right, bottom = (float(value) for value in box[:4])
            face_width, face_height = right - left, bottom - top
            if face_width < 18 or face_height < 18:
                continue
            x0 = max(0, math.floor(left - face_width * .20))
            y0 = max(0, math.floor(top - face_height * .24))
            x1 = min(width, math.ceil(right + face_width * .20))
            y1 = min(height, math.ceil(bottom + face_height * .18))
            if x0 >= x1 or y0 >= y1:
                # Детектор видит и заполненные поля вокруг снимка; такая рамка
                # не пересекает кадр и не может стать кропом для парсинга.
                continue
            crop = image.crop((x0, y0, x1, y1)).resize((512, 512), Image.Resampling.BILINEAR)
            values = np.asarray(crop, dtype=np.float32) / 255.0
            values = (values - np.array((.485, .456, .406), dtype=np.float32)) / np.array((.229, .224, .225), dtype=np.float32)
            jobs.append(((left, top, right, bottom), (x0, y0, x1, y1), values))

        def parse(values: np.ndarray) -> np.ndarray:
            return self._face_parser.run(None, {self._face_parser_input: values.transpose(2, 0, 1)[None]})[0][0]

        # Лица независимы, а сессия парсинга потокобезопасна: групповой
        # портрет разбирается через общий пул плиток, а склейка масок ниже
        # остаётся последовательной: PIL-холсты общие для всех лиц.
        if len(jobs) > 1 and not getattr(self._face_parser, "gpu", False):
            parsed = list(self._tiles().map(parse, [job[2] for job in jobs]))
        else:
            parsed = [parse(job[2]) for job in jobs]
        for (face_box, crop_box, _values), logits in zip(jobs, parsed):
            left, top, right, bottom = face_box
            face_width = right - left
            x0, y0, x1, y1 = crop_box
            labels = np.argmax(logits, axis=0).astype(np.uint8)
            # 1 — кожа, 7 и 8 — уши, 10 — нос, 14 — шея. Нос и уши модель
            # выделяет отдельными классами, и без них краснота носа оставалась
            # нетронутой — ровно там, где она заметнее всего. Класс 15 — это
            # ожерелье, а не шея. Губы, глаза, брови, волосы, зубы и одежда
            # по-прежнему исключаются до смешивания результата.
            crop_skin = np.where(np.isin(labels, (1, 7, 8, 10, 14)), 255, 0).astype(np.uint8)
            # Запретные классы держим отдельной маской, иначе мягкий край кожи
            # наползает на них при размытии.
            crop_guard = np.where(np.isin(labels, _GUARD_LABELS), 255, 0).astype(np.uint8)
            crop_protect = np.where(np.isin(labels, _FACE_PROTECT_LABELS), 255, 0).astype(np.uint8)
            place = (round(x0 * share), round(y0 * share))
            box_size = (max(1, round(x1 * share) - place[0]), max(1, round(y1 * share) - place[1]))
            restored = Image.fromarray(crop_skin).resize(box_size, Image.Resampling.NEAREST)
            skin_draw.bitmap(place, restored, fill=255)
            guard_draw.bitmap(place, Image.fromarray(crop_guard).resize(box_size, Image.Resampling.NEAREST), fill=255)
            protect_draw.bitmap(
                place,
                Image.fromarray(crop_protect).resize(box_size, Image.Resampling.NEAREST),
                fill=255,
            )
            coverage_draw.rectangle((place[0], place[1], place[0] + box_size[0], place[1] + box_size[1]), fill=255)
            widths.append(face_width)
            faces.append(face_box)
        # Мягкий край маски не даёт заметного контура на стыке лица и тела.
        softness = max(2.0, min(canvas) * .004)
        # Размытие расползается на соседние пиксели, и вокруг губ, глаз и бровей
        # кожа со всех сторон: без вычитания запретной зоны на ресницах и кромке
        # губ оставалось до 0.75 веса. Запретная маска размывается тем же
        # радиусом и заведомо перекрывает наплыв.
        guarded = np.asarray(parsed_skin.filter(ImageFilter.GaussianBlur(softness)), dtype=np.float32)
        guard = np.asarray(
            parsed_guard.filter(ImageFilter.MaxFilter(_guard_dilation(softness))).filter(ImageFilter.GaussianBlur(softness)),
            dtype=np.float32,
        )
        skin = np.clip(guarded * (1.0 - guard / 255.0), 0, 255).astype(np.uint8)
        protect = np.asarray(
            parsed_protect.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(softness)),
            dtype=np.uint8,
        )
        return (
            skin,
            np.asarray(coverage.filter(ImageFilter.GaussianBlur(softness)), dtype=np.uint8),
            skin.astype(np.float32) / 255.0,
            float(np.median(widths)) if widths else 0.0,
            tuple(faces),
            protect,
        )


    def _tiles(self) -> ThreadPoolExecutor:
        """Единственный на процесс пул разбора лиц (используется для групповых кадров)."""
        with self._tile_lock:
            if self._tile_pool is None:
                self._tile_pool = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="retouch-tile")
            return self._tile_pool

    def lut(self, path: str) -> CubeLut | None:
        """Даёт разобранную таблицу .cube, держа её в кэше по пути и времени правки."""
        if not path:
            return None
        try:
            key = (path, Path(path).stat().st_mtime_ns)
        except OSError:
            return None
        with self._lut_lock:
            if self._lut_cache is not None and self._lut_cache[0] == key:
                return self._lut_cache[1]
            lut = load_cube_lut(path)
            self._lut_cache = (key, lut)
            return lut

    def finish(
        self,
        rgb: np.ndarray,
        settings: RetouchSettings,
        *,
        context: FinishContext | None = None,
        light_cache: LightMapCache | None = None,
    ) -> np.ndarray:
        """Доводит кадр после ретуши кожи.

        Порядок как в Fotokor: тон и цвет → свечение/ореол/блики → таблица
        LUT → зерно. В предпросмотре 100 %-кропа ``context`` передаёт
        координаты фрагмента в полном кадре и уменьшенный целый кадр для карт
        света, а ``light_cache`` переиспользует их при прокрутке.
        """
        result = adjust_colour(rgb, settings.brightness, settings.contrast, settings.saturation)
        origin = context.origin if context is not None else (0, 0)
        full_size = context.full_size if context is not None else None
        whole = context.whole if context is not None else None
        glow = float(np.clip(getattr(settings, "glow", 0.0), 0.0, 1.0))
        halation = float(np.clip(getattr(settings, "halation", 0.0), 0.0, 1.0))
        flares = float(np.clip(getattr(settings, "flares", 0.0), 0.0, 1.0))
        lut = self.lut(settings.lut_path)
        lut_strength = float(np.clip(getattr(settings, "lut_strength", 1.0), 0.0, 1.0))
        grain_amount = float(np.clip(getattr(settings, "grain_amount", 0.0), 0.0, 1.0))
        grain_size = float(np.clip(getattr(settings, "grain_size", 0.25), 0.0, 1.0))
        grain_roughness = float(np.clip(getattr(settings, "grain_roughness", 0.5), 0.0, 1.0))
        grain_film = bool(getattr(settings, "grain_film", False))
        has_light = glow > 0.0 or halation > 0.0 or flares > 0.0
        has_lut = lut is not None and lut_strength > 0.0
        has_grain = grain_amount > 0.0
        if has_light or has_lut or has_grain:
            from . import gpu_effects

            finished = gpu_effects.try_finish(
                result,
                light_source=whole,
                origin=origin,
                full_size=full_size,
                glow=glow,
                halation=halation,
                flares=flares,
                lut=lut if has_lut else None,
                lut_strength=lut_strength,
                grain_amount=grain_amount,
                grain_size=grain_size,
                grain_roughness=grain_roughness,
                grain_film=grain_film,
            )
            if finished is not None:
                return finished
        if has_light:
            result = apply_light_effects(
                result,
                glow=glow,
                halation=halation,
                flares=flares,
                light_source=whole,
                origin=origin,
                full_size=full_size,
                cache=light_cache,
            )
        if has_lut:
            result = apply_lut(result, lut, lut_strength)
        if has_grain:
            result = apply_grain(
                result,
                amount=grain_amount,
                size=grain_size,
                roughness=grain_roughness,
                film=grain_film,
                origin=origin,
                full_size=full_size,
            )
        return result

    def process(self, rgb: np.ndarray, settings: RetouchSettings, masks: SkinMasks | None = None) -> np.ndarray:
        result = self.retouch_skin(rgb, settings, masks, cache=RetouchCache())
        if result is None:
            raise RuntimeError("Ретушь кожи была отменена")
        return self.finish(result, settings)

    def retouch_skin(
        self,
        rgb: np.ndarray,
        settings: RetouchSettings,
        masks: SkinMasks | None = None,
        *,
        cache: RetouchCache | None = None,
        stale=None,
    ) -> np.ndarray | None:
        """Выполняет этапы в порядке Arams: Clean → Heal → Fabric → Mattifier → D&B → Skin Tone.

        `cache` переживает смену ползунков в предпросмотре: готовые слои не
        пересчитываются, пока не изменился кадр, базис предыдущих этапов или
        параметры масштаба Clean/Fabric. Возвращает `None`, если вызов прерван
        устаревшим запросом (`stale()`).
        """
        stage_names = (
            "clean_strength", "heal_strength", "fabric_strength",
            "tone_strength", "matte_strength", "dodge_burn",
        )
        if not any(stage_active(settings, stage) for stage in stage_names):
            return rgb.copy()
        clean_active = stage_active(settings, "clean_strength")
        fabric_active = stage_active(settings, "fabric_strength")
        skin_stage_active = any(
            stage_active(settings, stage)
            for stage in ("tone_strength", "matte_strength", "dodge_burn", "heal_strength")
        )
        need_skin_mask = (
            skin_stage_active
            or (clean_active and bool(getattr(settings, "clean_mask_not_skin", True)))
            or fabric_active
        )
        split_gender = bool(getattr(settings, "split_gender", False))
        ready: SkinMasks | None = None
        if masks is not None or need_skin_mask:
            ready = masks if masks is not None else self.skin_masks(rgb, include_gender=split_gender)
            if split_gender and not ready.gender_ready:
                ready = self.ensure_gender_masks(rgb, ready)
            if skin_stage_active and not (clean_active or fabric_active):
                if np.count_nonzero(ready.skin) < 300:
                    return rgb.copy()
        active_cache = cache if cache is not None else RetouchCache()
        if not prepare_layers(self._runner, rgb, ready, settings, active_cache, stale=stale):
            return None
        result = rgb.copy()
        if stale is not None and stale():
            return None

        male_mask = ready.male_mask if ready is not None else None
        female_mask = ready.female_mask if ready is not None else None
        skin = ready.skin if ready is not None else None
        protected = ready.protected if ready is not None and ready.protected is not None else skin
        clothes = ready.clothes if ready is not None else None

        def field(stage: str) -> StrengthField:
            base, male, female = stage_strengths(settings, stage)
            return StrengthField(base, male, female, male_mask, female_mask)

        clean = field("clean_strength")
        if clean.maximum > 0.0 and active_cache.clean is not None:
            blend_normal_layer(
                result, active_cache.clean, clean,
                exclude_skin=bool(getattr(settings, "clean_mask_not_skin", True)),
                skin=protected,
            )
            if stale is not None and stale():
                return None
        heal = field("heal_strength")
        if heal.maximum > 0.0 and active_cache.heal is not None:
            blend_heal(result, active_cache.heal.image, active_cache.heal.mask, heal)
            if stale is not None and stale():
                return None
        fabric = field("fabric_strength")
        if fabric.maximum > 0.0 and active_cache.fabric is not None:
            blend_normal_layer(
                result, active_cache.fabric, fabric,
                exclude_skin=bool(getattr(settings, "fabric_mask_not_skin", True)),
                skin=protected,
                restrict=clothes,
            )
            if stale is not None and stale():
                return None
        matte = field("matte_strength")
        if matte.maximum > 0.0 and active_cache.mattifier is not None:
            blend_mattifier(result, active_cache.mattifier, matte)
            if stale is not None and stale():
                return None
        dodge = field("dodge_burn")
        if dodge.maximum > 0.0 and active_cache.dodge is not None:
            if skin is None:
                raise RuntimeError("для Dodge & Burn нужна маска кожи")
            apply_dodge_burn_mask(result, active_cache.dodge, dodge, skin)
            if stale is not None and stale():
                return None
        tone = field("tone_strength")
        if tone.maximum > 0.0 and active_cache.tone is not None:
            if skin is None:
                raise RuntimeError("для Skin Tone нужна маска кожи")
            apply_skin_tone_layer(result, active_cache.tone, tone, skin)
        return result
