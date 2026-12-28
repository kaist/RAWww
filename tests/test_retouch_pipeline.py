## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Проверки пайплайна ретуши кожи: слои моделей и чистая математика.

Тяжёлый инференс здесь не запускается: тесты проверяют формулы смешивания,
порядок этапов, маски лица и работу с LUT на маленьких синтетических кадрах.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import numpy as np

from rawww import retouch_pipeline
from rawww.retouch_core_math import (
    StrengthField,
    blend_heal,
    components,
    inverse_soft_light,
    skin_region,
    stage_active,
    stage_strengths,
    work_size,
)
from rawww.retouch_models import (
    DodgeBurnLayer,
    HealLayer,
    MattifierLayer,
    ModelRunner,
    RetouchCache,
    SkinToneLayer,
    apply_dodge_burn_mask,
    apply_skin_tone_layer,
    blend_mattifier,
    classify_gender,
    gender_input,
)
from rawww.retouch_pipeline import (
    RetouchSettings,
    SkinMasks,
    adjust_colour,
    apply_lut,
    build_gender_masks,
    load_cube_lut,
)


class AdjustColourTest(unittest.TestCase):
    """Яркость, контраст и насыщенность после ретуши кожи."""

    def setUp(self) -> None:
        rng = np.random.default_rng(7)
        self.rgb = rng.integers(40, 210, (32, 32, 3), dtype=np.uint8)

    def test_zero_keeps_frame(self) -> None:
        self.assertTrue(np.array_equal(adjust_colour(self.rgb, 0.0, 0.0, 0.0), self.rgb))

    def test_brightness_moves_mean(self) -> None:
        brighter = adjust_colour(self.rgb, .3, 0.0, 0.0).astype(np.float32)
        darker = adjust_colour(self.rgb, -.3, 0.0, 0.0).astype(np.float32)
        self.assertGreater(brighter.mean(), self.rgb.mean() + 10)
        self.assertLess(darker.mean(), self.rgb.mean() - 10)

    def test_saturation_zero_gives_grey(self) -> None:
        grey = adjust_colour(self.rgb, 0.0, 0.0, -1.0)
        self.assertLess(float(np.abs(grey[..., 0].astype(np.float32) - grey[..., 1]).max()), 2)

    def test_contrast_stretches_spread(self) -> None:
        harder = adjust_colour(self.rgb, 0.0, .5, 0.0).astype(np.float32)
        self.assertGreater(harder.std(), self.rgb.astype(np.float32).std())


def _write_cube(path, size: int = 2, invert: bool = True) -> None:
    lines = [f"LUT_3D_SIZE {size}"]
    for blue in range(size):
        for green in range(size):
            for red in range(size):
                values = [component / (size - 1) for component in (red, green, blue)]
                if invert:
                    values = [1.0 - value for value in values]
                lines.append(" ".join(f"{value:.6f}" for value in values))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class CubeLutTest(unittest.TestCase):
    """Чтение .cube и наложение таблицы последним этапом."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "invert.cube"
        _write_cube(self.path)
        self.lut = load_cube_lut(self.path)
        rng = np.random.default_rng(3)
        self.rgb = rng.integers(0, 256, (16, 16, 3), dtype=np.uint8)

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_reads_size_and_table(self) -> None:
        self.assertEqual(self.lut.size, 2)
        self.assertEqual(len(self.lut.table), 2 ** 3 * 3)

    def test_rejects_one_dimensional_table(self) -> None:
        path = Path(self.directory.name) / "curve.cube"
        path.write_text("LUT_1D_SIZE 4\n0 0 0\n1 1 1\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_cube_lut(path)

    def test_full_strength_inverts_frame(self) -> None:
        result = apply_lut(self.rgb, self.lut, 1.0).astype(np.float32)
        self.assertLess(float(np.abs(result - (255 - self.rgb.astype(np.float32))).max()), 3)

    def test_zero_strength_keeps_frame(self) -> None:
        self.assertTrue(np.array_equal(apply_lut(self.rgb, self.lut, 0.0), self.rgb))

    def test_half_strength_lands_between(self) -> None:
        result = apply_lut(self.rgb, self.lut, .5).astype(np.float32)
        expected = (self.rgb.astype(np.float32) + (255 - self.rgb.astype(np.float32))) / 2
        self.assertLess(float(np.abs(result - expected).max()), 3)


class FacialMaskTest(unittest.TestCase):
    """Мягкий край маски не имеет права наползать на губы, глаза и брови."""

    def test_guarded_classes_stay_outside_the_mask(self) -> None:
        size = 512
        labels = np.ones((size, size), dtype=np.int64)
        labels[300:340, 200:312] = 12
        labels[180:210, 150:230] = 4
        logits = np.zeros((19, size, size), dtype=np.float32)
        np.put_along_axis(logits, labels[None], 10.0, axis=0)

        retoucher = object.__new__(retouch_pipeline.SkinRetoucher)
        retoucher._face_parser = mock.Mock(run=mock.Mock(return_value=[logits[None]]))
        retoucher._face_parser_input = "input"
        rgb = np.full((size, size, 3), 190, dtype=np.uint8)
        with mock.patch(
            "rawww.face_analysis._detect",
            return_value=(np.array([[0.0, 0.0, size, size]]), None, None),
        ):
            skin, _coverage, _area, _scale, _faces = retoucher._facial_masks(rgb, (size, size))

        weights = skin.astype(np.float32) / 255
        self.assertGreater(weights[labels == 1].mean(), .8)
        for label in (12, 4):
            values = weights[labels == label]
            self.assertLess(values.max(), .25)
            self.assertLess(values.mean(), .05)

    def test_face_outside_frame_is_ignored(self) -> None:
        retoucher = object.__new__(retouch_pipeline.SkinRetoucher)
        retoucher._face_parser = mock.Mock()
        rgb = np.zeros((100, 120, 3), dtype=np.uint8)
        boxes = np.array([[200.0, 20.0, 240.0, 70.0], [-80.0, 20.0, -40.0, 70.0]])
        with mock.patch("rawww.face_analysis._detect", return_value=(boxes, None, None)):
            skin, coverage, _area, scale, faces = retoucher._facial_masks(rgb, (100, 100))
        self.assertEqual(int(skin.max()), 0)
        self.assertEqual(int(coverage.max()), 0)
        self.assertEqual(scale, 0.0)
        self.assertEqual(faces, ())
        retoucher._face_parser.run.assert_not_called()


class MaskCropTest(unittest.TestCase):
    def test_crop_masks_shift_faces_into_crop(self) -> None:
        masks = SkinMasks(
            np.full((100, 100), 255, dtype=np.uint8), None, 40.0,
            ((30.0, 40.0, 70.0, 90.0),),
        )
        cropped = retouch_pipeline.crop_masks(masks, (20.0, 20.0, 70.0, 70.0), (100, 100))
        self.assertEqual(cropped.faces, ((20.0, 40.0, 100.0, 140.0),))

    def test_crop_masks_keeps_gender_masks_and_genders(self) -> None:
        male = np.zeros((100, 100), dtype=np.uint8)
        female = np.zeros((100, 100), dtype=np.uint8)
        male[20:40, 20:40] = 255
        female[60:80, 60:80] = 255
        masks = SkinMasks(
            np.full((100, 100), 255, dtype=np.uint8), None, 40.0,
            ((30.0, 40.0, 70.0, 90.0),), male, female, ("male",),
        )
        cropped = retouch_pipeline.crop_masks(masks, (20.0, 20.0, 70.0, 70.0), (100, 100))
        self.assertEqual(cropped.face_genders, ("male",))
        self.assertIsNotNone(cropped.male_mask)
        self.assertIsNotNone(cropped.female_mask)
        self.assertEqual(int(cropped.male_mask[10, 10]), 255)
        self.assertEqual(int(cropped.male_mask[50, 50]), 0)
        self.assertEqual(int(cropped.female_mask[50, 50]), 0)
        self.assertEqual(int(cropped.female_mask[90, 90]), 255)


class GenderStrengthTest(unittest.TestCase):
    """Раздельная ретушь по полу: наследование, формула и маски Arams."""

    def test_missing_gender_override_inherits_all_faces(self) -> None:
        settings = RetouchSettings(
            tone_strength=.4, split_gender=True,
            male_overrides={"tone_strength": .8},
        )
        self.assertEqual(stage_strengths(settings, "tone_strength"), (.4, .8, .4))
        self.assertEqual(stage_strengths(settings, "heal_strength"), (1.0, 1.0, 1.0))
        disabled = RetouchSettings(
            tone_strength=.4, split_gender=False,
            male_overrides={"tone_strength": .8},
        )
        self.assertEqual(stage_strengths(disabled, "tone_strength"), (.4, .4, .4))

    def test_stage_is_active_when_only_gender_override_is_set(self) -> None:
        settings = RetouchSettings(
            tone_strength=0, matte_strength=0, dodge_burn=0, heal_strength=0,
            split_gender=True, female_overrides={"heal_strength": 1.0},
        )
        self.assertTrue(stage_active(settings, "heal_strength"))
        self.assertFalse(stage_active(settings, "tone_strength"))

    def test_strength_field_follows_arams_gender_weights(self) -> None:
        male = np.array([[255, 0, 255, 102, 0]], dtype=np.uint8)
        female = np.array([[0, 255, 255, 102, 0]], dtype=np.uint8)
        field = StrengthField(.4, .8, .2, male, female)
        weights = field.rows(0, 1)
        np.testing.assert_allclose(weights, [[.8, .2, .5, .48, .4]], atol=1e-5)
        np.testing.assert_allclose(
            StrengthField(.5, .5, .5, male, female).rows(0, 1), .5,
        )

    def test_heal_and_other_layers_accept_gender_strength(self) -> None:
        male = np.array([[255, 0]], dtype=np.uint8)
        female = np.array([[0, 255]], dtype=np.uint8)
        field = StrengthField(0.0, 1.0, .5, male, female)
        healed = np.full((1, 2, 3), 200, dtype=np.uint8)
        target = np.full((1, 2, 3), 100, dtype=np.uint8)
        mask = np.full((1, 2), 255, dtype=np.uint8)
        blend_heal(target, healed, mask, field)
        self.assertEqual(target[0, 0].tolist(), [200, 200, 200])
        self.assertEqual(target[0, 1].tolist(), [150, 150, 150])

        matte_target = np.full((1, 2, 3), 200, dtype=np.uint8)
        matte_layer = MattifierLayer(
            np.full((1, 2, 3), 150, dtype=np.uint8),
            np.full((1, 2), 255, dtype=np.uint8),
        )
        blend_mattifier(matte_target, matte_layer, field)
        self.assertEqual(matte_target[0, 0].tolist(), [150, 150, 150])
        self.assertEqual(matte_target[0, 1].tolist(), [175, 175, 175])

        dodge_target = np.full((1, 2, 3), 128, dtype=np.uint8)
        dodge_field = StrengthField(0.0, 0.0, 1.0, male, female)
        apply_dodge_burn_mask(
            dodge_target, DodgeBurnLayer(1, 1, np.full((1, 1), .5, dtype=np.float32)),
            dodge_field, np.ones((1, 2), dtype=np.uint8) * 255,
        )
        self.assertEqual(dodge_target[0, 0].tolist(), [128, 128, 128])
        self.assertGreater(int(dodge_target[0, 1, 0]), 128)

        tone_target = np.full((1, 2, 3), 64, dtype=np.uint8)
        tone_layer = SkinToneLayer(1, 1, np.full((1, 1, 3), .5, dtype=np.float32))
        apply_skin_tone_layer(tone_target, tone_layer, field, np.ones((1, 2), dtype=np.uint8) * 255)
        self.assertGreater(int(tone_target[0, 0, 0]), int(tone_target[0, 1, 0]))
        self.assertGreater(int(tone_target[0, 1, 0]), 64)

    def test_gender_masks_match_arams_radial_geometry(self) -> None:
        male, female = build_gender_masks((200, 200), [
            ((50.0, 50.0, 100.0, 100.0), "male"),
            ((120.0, 120.0, 160.0, 160.0), "female"),
            ((10.0, 10.0, 40.0, 40.0), "unknown"),
        ])
        self.assertEqual(int(male[75, 75]), 255)
        self.assertEqual(int(male[75, 110]), 113)
        self.assertEqual(int(male[75, 115]), 0)
        self.assertEqual(int(female[140, 140]), 255)
        self.assertEqual(int(male[25, 25]), 0)
        self.assertEqual(int(female[25, 25]), 0)
        self.assertEqual(int(male[140, 140]), 0)

    def test_gender_input_keeps_rgb_0_255_and_pads_black(self) -> None:
        rgb = np.full((100, 100, 3), 200, dtype=np.uint8)
        tensor = gender_input(rgb, (40.0, 40.0, 60.0, 60.0))
        self.assertEqual(tensor.shape, (96, 96, 3))
        self.assertEqual(tensor.dtype, np.float32)
        self.assertGreater(float(tensor.mean()), 150.0)
        self.assertLessEqual(float(tensor.max()), 200.0)
        padded = gender_input(rgb, (0.0, 0.0, 40.0, 40.0))
        self.assertEqual(float(padded[0, 0, 0]), 0.0)

    def test_classify_gender_uses_second_logit_and_falls_back(self) -> None:
        class _Runner:
            def __init__(self, scores=None, error=False):
                self.scores = scores
                self.error = error
                self.calls: list[tuple[str, np.ndarray]] = []

            def run_image(self, key, tensor):
                self.calls.append((key, tensor))
                if self.error:
                    raise RuntimeError("model failed")
                return [np.asarray(self.scores, dtype=np.float32).reshape(1, 3)]

        rgb = np.full((48, 48, 3), 180, dtype=np.uint8)
        male = _Runner([0.2, 0.9, 0.3])
        self.assertEqual(classify_gender(male, rgb, (12.0, 12.0, 36.0, 36.0)), "male")
        key, tensor = male.calls[0]
        self.assertEqual(key, "gender")
        self.assertEqual(tensor.shape, (1, 96, 96, 3))
        self.assertEqual(tensor.dtype, np.float32)
        self.assertGreater(float(tensor.max()), 100.0)
        female = _Runner([0.9, 0.2, 0.3])
        self.assertEqual(classify_gender(female, rgb, (12.0, 12.0, 36.0, 36.0)), "female")
        self.assertEqual(classify_gender(_Runner(error=True), rgb, (12.0, 12.0, 36.0, 36.0)), "unknown")
        self.assertEqual(classify_gender(_Runner([0.9, 0.2, 0.3]), rgb, (12.0, 12.0, 12.0, 12.0)), "unknown")


class LayerMathTest(unittest.TestCase):
    """Формулы новых слоёв: soft-light, Darken и бинарная маска Heal."""

    def test_inverse_soft_light_roundtrips_reachable_targets(self) -> None:
        for base_value in (0.05, 0.2, 0.5, 0.8, 0.95):
            low = base_value * base_value
            high = np.sqrt(base_value)
            for frac in (0.1, 0.5, 0.9):
                target_value = low + (high - low) * frac
                layer = inverse_soft_light(
                    np.array([base_value], dtype=np.float32),
                    np.array([target_value], dtype=np.float32),
                )
                blend = layer * 2.0 - 1.0
                b = np.float32(base_value)
                out = np.where(blend < 0, b + b * (1 - b) * blend, b + (np.sqrt(b) - b) * blend)
                self.assertLess(float(abs(np.clip(out, 0, 1)[0] - target_value)), 2e-3)

    def test_skin_tone_layer_roundtrips_to_target(self) -> None:
        base = np.array([64.0, 128.0, 200.0], dtype=np.float32) / 255.0
        target = np.array([80.0, 120.0, 180.0], dtype=np.float32) / 255.0
        offsets = inverse_soft_light(base, target) * 2.0 - 1.0
        layer = SkinToneLayer(1, 1, offsets.reshape(1, 1, 3).astype(np.float32))
        image = np.array([[[64, 128, 200]]], dtype=np.uint8)
        apply_skin_tone_layer(image, layer, 1.0)
        self.assertEqual(image[0, 0].tolist(), [80, 120, 180])

    def test_skin_tone_layer_preserves_local_texture(self) -> None:
        image = np.array([[[80, 80, 80], [160, 160, 160]]], dtype=np.uint8)
        layer_value = float(inverse_soft_light(120.0 / 255.0, 135.0 / 255.0) * 2.0 - 1.0)
        layer = SkinToneLayer(1, 1, np.full((1, 1, 3), layer_value, dtype=np.float32))
        apply_skin_tone_layer(image, layer, 1.0)
        self.assertGreater(int(image[0, 0, 0]), 80)
        self.assertGreater(int(image[0, 1, 0]), 160)
        self.assertGreaterEqual(int(image[0, 1, 0]) - int(image[0, 0, 0]), 70)

    def test_skin_tone_zero_strength_keeps_frame(self) -> None:
        image = np.full((4, 4, 3), 120, dtype=np.uint8)
        before = image.copy()
        layer = SkinToneLayer(1, 1, np.ones((1, 1, 3), dtype=np.float32))
        apply_skin_tone_layer(image, layer, 0.0)
        self.assertTrue(np.array_equal(image, before))

    def test_skin_tone_mask_protects_lips_and_background(self) -> None:
        image = np.full((2, 3, 3), 120, dtype=np.uint8)
        before = image.copy()
        layer = SkinToneLayer(1, 1, np.ones((1, 1, 3), dtype=np.float32) * 0.5)
        mask = np.array([[255, 0, 0], [255, 128, 0]], dtype=np.uint8)
        apply_skin_tone_layer(image, layer, 1.0, mask)
        self.assertTrue(np.array_equal(image[0, 1], before[0, 1]))
        self.assertTrue(np.array_equal(image[0, 2], before[0, 2]))
        self.assertTrue(np.array_equal(image[1, 2], before[1, 2]))
        self.assertFalse(np.array_equal(image[0, 0], before[0, 0]))
        self.assertFalse(np.array_equal(image[1, 1], before[1, 1]))
        self.assertGreater(
            int(np.abs(image[0, 0].astype(int) - before[0, 0].astype(int)).max()),
            int(np.abs(image[1, 1].astype(int) - before[1, 1].astype(int)).max()),
        )

    def test_dodge_burn_uses_original_soft_light_formula(self) -> None:
        image = np.full((2, 2, 3), 128, dtype=np.uint8)
        mask = np.full((1, 1), .5, dtype=np.float32)
        layer = DodgeBurnLayer(1, 1, mask)
        apply_dodge_burn_mask(image, layer, 1.0)
        base = 128.0 / 255.0
        expected = base + (float(np.sqrt(base)) - base) * 1.0
        self.assertEqual(int(image[0, 0, 0]), int(np.floor(expected * 255.0)))
        # Always-on «только кожа»: нулевая маска кожи защищает пиксели.
        protected = np.full((1, 2, 3), 128, dtype=np.uint8)
        apply_dodge_burn_mask(
            protected, DodgeBurnLayer(1, 1, np.full((1, 1), .5, dtype=np.float32)),
            1.0, np.array([[0, 255]], dtype=np.uint8),
        )
        self.assertEqual(protected[0, 0].tolist(), [128, 128, 128])
        self.assertEqual(
            int(protected[0, 1, 0]),
            int(np.floor(expected * 255.0)),
        )

    def test_mattifier_darkens_only_where_layer_darker(self) -> None:
        image = np.full((1, 3, 3), 200, dtype=np.uint8)
        layer_rgb = np.array([[[150, 200, 250], [180, 190, 200], [250, 200, 150]]], dtype=np.uint8)
        alpha = np.array([[128, 0, 255]], dtype=np.uint8)
        layer = MattifierLayer(layer_rgb, alpha)
        blend_mattifier(image, layer, 1.0)
        # Смешивание Darken с альфой 128/255: 200 + (150 - 200) * 0.502 = 174.9,
        # приведение к uint8 в Android-версии усекает дробную часть.
        self.assertEqual(int(image[0, 0, 0]), 174)
        self.assertEqual(int(image[0, 1, 0]), 200)
        self.assertEqual(int(image[0, 2, 0]), 200)
        self.assertEqual(int(image[0, 2, 2]), 150)

    def test_heal_blend_uses_binary_mask_and_strength(self) -> None:
        target = np.array([[[100, 100, 100], [100, 100, 100]]], dtype=np.uint8)
        healed = np.full_like(target, 200)
        mask = np.array([[255, 0]], dtype=np.uint8)
        blend_heal(target, healed, mask, 0.5)
        self.assertEqual(target[0, 0].tolist(), [150, 150, 150])
        self.assertEqual(target[0, 1].tolist(), [100, 100, 100])

    def test_components_are_eight_connected(self) -> None:
        mask = np.zeros((5, 5), dtype=bool)
        mask[1, 1] = mask[2, 2] = True
        mask[4, 4] = True
        found = components(mask)
        self.assertEqual(len(found), 2)
        self.assertEqual(len(found[0].pixels), 2)

    def test_work_size_and_skin_region(self) -> None:
        self.assertEqual(work_size(6000, 4000, 1.0, 2_400_000), (1897, 1265))
        mask = np.zeros((100, 200), dtype=np.uint8)
        mask[20:40, 50:100] = 255
        box = skin_region(mask, 200, 100, 5)
        self.assertIsNotNone(box)
        x0, y0, x1, y1 = box
        self.assertLessEqual(x0, 50)
        self.assertLessEqual(y0, 20)
        self.assertGreaterEqual(x1, 100)
        self.assertGreaterEqual(y1, 40)


class PipelineOrderTest(unittest.TestCase):
    """Порядок слоёв Arams: Heal → Mattifier → Dodge Burn → Skin Tone."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "invert.cube"
        _write_cube(self.path)
        self.retoucher = retouch_pipeline.SkinRetoucher.__new__(retouch_pipeline.SkinRetoucher)
        self.retoucher._lut_cache = None
        self.retoucher._lut_lock = threading.Lock()
        self.retoucher._runner = object()
        self.rgb = np.full((8, 8, 3), 100, dtype=np.uint8)

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_skin_stages_run_in_agreed_order(self) -> None:
        calls: list[str] = []
        image = np.full((32, 32, 3), 120, dtype=np.uint8)
        masks = SkinMasks(np.full((32, 32), 255, dtype=np.uint8), None, 90.0)
        cache = RetouchCache(
            heal=HealLayer(image, np.ones((32, 32), dtype=np.uint8) * 255),
            tone=SkinToneLayer(1, 1, np.zeros((1, 1, 3), dtype=np.float32)),
            mattifier=MattifierLayer(image, np.ones((32, 32), dtype=np.uint8) * 255),
            dodge=DodgeBurnLayer(1, 1, np.zeros((1, 1), dtype=np.float32)),
        )
        settings = RetouchSettings(
            tone_strength=.5, matte_strength=.5, dodge_burn=.5, heal_strength=.5,
        )
        with mock.patch.object(retouch_pipeline, "prepare_layers", return_value=True), \
             mock.patch.object(retouch_pipeline, "blend_heal", side_effect=lambda *a: calls.append("heal")), \
             mock.patch.object(retouch_pipeline, "blend_mattifier", side_effect=lambda *a: calls.append("matte")), \
             mock.patch.object(retouch_pipeline, "apply_dodge_burn_mask", side_effect=lambda *a: calls.append("dodge")), \
             mock.patch.object(retouch_pipeline, "apply_skin_tone_layer", side_effect=lambda *a: calls.append("tone")):
            self.retoucher.retouch_skin(image, settings, masks, cache=cache)

        self.assertEqual(calls, ["heal", "matte", "dodge", "tone"])

    def test_zero_strengths_keep_frame(self) -> None:
        masks = SkinMasks(np.full((32, 32), 255, dtype=np.uint8), None, 90.0)
        settings = RetouchSettings(tone_strength=0, matte_strength=0, dodge_burn=0, heal_strength=0)
        result = self.retoucher.retouch_skin(self.rgb, settings, masks)
        self.assertTrue(np.array_equal(result, self.rgb))

    def test_cached_layers_do_not_need_model_runner(self) -> None:
        image = np.full((32, 32, 3), 120, dtype=np.uint8)
        masks = SkinMasks(np.full((32, 32), 255, dtype=np.uint8), None, 90.0)
        cache = RetouchCache(
            heal=HealLayer(image, np.ones((32, 32), dtype=np.uint8) * 255),
            base_heal=True,
            tone=SkinToneLayer(1, 1, np.zeros((1, 1, 3), dtype=np.float32)),
        )
        settings = RetouchSettings(tone_strength=.5, matte_strength=0, dodge_burn=0, heal_strength=.5)
        with mock.patch.object(retouch_pipeline, "prepare_layers", return_value=True) as prepare:
            first = self.retoucher.retouch_skin(image, settings, masks, cache=cache)
            settings2 = RetouchSettings(tone_strength=.9, matte_strength=0, dodge_burn=0, heal_strength=.2)
            second = self.retoucher.retouch_skin(image, settings2, masks, cache=cache)
        self.assertTrue(np.array_equal(first, second))
        self.assertEqual(prepare.call_count, 2)

    def test_lut_lands_after_colour(self) -> None:
        # Проверяем именно numpy-порядок: GPU-проход LUT проверяется отдельно
        # и намеренно отличается интерполяцией (тетраэдральная против Pillow).
        settings = RetouchSettings(
            brightness=.5,
            lut_path=str(self.path),
            lut_strength=1.0,
        )
        with mock.patch.dict(os.environ, {"RAWEWW_DISABLE_GPU_EFFECTS": "1"}):
            result = self.retoucher.finish(self.rgb, settings)
        brightened = adjust_colour(self.rgb, .5, 0.0, 0.0)
        expected = apply_lut(brightened, load_cube_lut(self.path), 1.0)
        self.assertTrue(np.array_equal(result, expected))

    def test_table_is_parsed_once(self) -> None:
        with mock.patch.object(retouch_pipeline, "load_cube_lut", wraps=load_cube_lut) as parse:
            for _ in range(3):
                self.retoucher.lut(str(self.path))
        self.assertEqual(parse.call_count, 1)

    def test_edited_table_is_reread(self) -> None:
        first = self.retoucher.lut(str(self.path))
        _write_cube(self.path, size=3)
        os.utime(self.path, (0, 0))
        second = self.retoucher.lut(str(self.path))
        self.assertIsNot(first, second)
        self.assertEqual(second.size, 3)


class ModelFilesTest(unittest.TestCase):
    """Новые модели лежат в поставке и сессии создаются лениво."""

    def test_models_present_and_sessions_lazy(self) -> None:
        from rawww.runtime_paths import data_path

        models = data_path("models") / "retouch"
        runner = ModelRunner(models)
        self.assertEqual(runner.missing(), [])
        retoucher = retouch_pipeline.SkinRetoucher(models)
        self.assertEqual(retoucher._runner._sessions, {})
        self.assertEqual(retoucher._runner._inpaint_sessions, None)
        gender_path = models / "retouch_gender.ort"
        self.assertEqual(gender_path.read_bytes()[4:8], b"ORTM")
        outputs = runner.run_image("gender", np.zeros((1, 96, 96, 3), dtype=np.float32))
        self.assertEqual(np.asarray(outputs[0]).shape, (1, 3))


if __name__ == "__main__":
    unittest.main()
