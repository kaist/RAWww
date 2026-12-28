## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Плёночные эффекты пакетной ретуши: свечение, ореол, блики, зерно и LUT."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget

from rawww import film_effects, gpu_effects, lut_library
from rawww.retouch_dialog import BatchRetouchDialog
from rawww.retouch_pipeline import (
    FinishContext,
    RetouchSettings,
    SkinRetoucher,
    adjust_colour,
    apply_lut,
    load_cube_lut,
)
from rawww.retouch_worker import _Frame, _Preview
from rawww.runtime_paths import data_path


def _scene(width: int = 160, height: int = 120, seed: int = 11) -> np.ndarray:
    rng = np.random.default_rng(seed)
    image = rng.integers(25, 90, (height, width, 3), dtype=np.uint8)
    image[height // 4:height // 4 + 10, width // 3:width // 3 + 12] = 252
    return image


class LutLibraryTests(unittest.TestCase):
    """Встроенная библиотека LUT перенесена из Fotokor целиком."""

    def test_builtin_categories_and_files(self) -> None:
        items = lut_library.builtin_luts()
        self.assertEqual(len(items), 54)
        counts = {
            category: sum(1 for cat, _name, _path in items if cat == category)
            for category in lut_library.CATEGORY_ORDER
        }
        self.assertEqual(counts, {"negative": 32, "slide": 8, "bw": 8, "movie": 6})
        for category, name, path in items:
            self.assertTrue(path.is_file(), path)
            self.assertEqual(path.parent.name, category)
            self.assertEqual(path.stem, name)

    def test_every_builtin_lut_parses_as_3d_table(self) -> None:
        for _category, _name, path in lut_library.builtin_luts():
            lut = load_cube_lut(path)
            self.assertEqual(lut.size, 17, path.name)
            self.assertEqual(len(lut.table), 17 ** 3 * 3)

    def test_choice_roundtrip_and_traversal_rejected(self) -> None:
        category, name, path = lut_library.builtin_luts()[0]
        choice = lut_library.builtin_choice(category, name)
        self.assertEqual(lut_library.resolve_builtin(choice), path.resolve())
        self.assertEqual(lut_library.resolve_choice(choice), str(path.resolve()))
        self.assertEqual(lut_library.resolve_choice(""), "")
        self.assertIsNone(lut_library.resolve_builtin("builtin:negative/../secret.cube"))
        self.assertIsNone(lut_library.resolve_builtin("builtin:unknown/x.cube"))
        with tempfile.TemporaryDirectory() as directory:
            custom = Path(directory) / "my.cube"
            custom.write_text("LUT_3D_SIZE 2\n", encoding="utf-8")
            choice = lut_library.custom_choice(str(custom))
            self.assertEqual(lut_library.resolve_choice(choice), str(custom))


class LightEffectsTests(unittest.TestCase):
    """Световые эффекты: нули ничего не меняют, кроп совпадает с целым кадром."""

    def setUp(self) -> None:
        self.scene = _scene()

    def test_zero_amounts_return_same_frame(self) -> None:
        out = film_effects.apply_light_effects(self.scene, glow=0.0, halation=0.0, flares=0.0)
        self.assertIs(out, self.scene)

    def test_each_effect_changes_frame_deterministically(self) -> None:
        for name in ("glow", "halation", "flares"):
            kwargs = {"glow": 0.0, "halation": 0.0, "flares": 0.0, name: 1.0}
            first = film_effects.apply_light_effects(self.scene, **kwargs)
            second = film_effects.apply_light_effects(self.scene, **kwargs)
            self.assertTrue(np.array_equal(first, second), name)
            self.assertFalse(np.array_equal(first, self.scene), name)
            self.assertEqual(first.dtype, np.uint8)
            self.assertEqual(first.shape, self.scene.shape)

    def test_stronger_slider_adds_more_light(self) -> None:
        weak = film_effects.apply_light_effects(self.scene, glow=0.3, halation=0.0, flares=0.0)
        strong = film_effects.apply_light_effects(self.scene, glow=1.0, halation=0.0, flares=0.0)
        delta_weak = float(np.abs(weak.astype(np.int16) - self.scene).mean())
        delta_strong = float(np.abs(strong.astype(np.int16) - self.scene).mean())
        self.assertGreater(delta_strong, delta_weak)

    def test_crop_matches_same_region_of_full_frame(self) -> None:
        whole = _scene(240, 180)
        full = film_effects.apply_light_effects(whole, glow=0.8, halation=0.6, flares=0.7)
        crop = whole[60:140, 90:190]
        region = film_effects.apply_light_effects(
            crop, glow=0.8, halation=0.6, flares=0.7,
            light_source=whole, origin=(90, 60), full_size=(240, 180),
        )
        self.assertTrue(np.array_equal(region, full[60:140, 90:190]))

    def test_map_cache_reuses_maps_for_same_source_and_settings(self) -> None:
        cache = film_effects.LightMapCache()
        first = cache.maps(self.scene, 0.5, 0.2, 0.3)
        second = cache.maps(self.scene, 0.5, 0.2, 0.3)
        changed = cache.maps(self.scene, 0.6, 0.2, 0.3)
        self.assertIs(first, second)
        self.assertIsNot(first, changed)


class GrainTests(unittest.TestCase):
    """Зерно: шкала как в Fotokor, плёночный и стандартный режимы."""

    def setUp(self) -> None:
        self.scene = _scene()

    def test_zero_amount_is_noop(self) -> None:
        out = film_effects.apply_grain(
            self.scene, amount=0.0, size=0.25, roughness=0.5, film=False,
        )
        self.assertIs(out, self.scene)

    def test_crop_matches_same_region_of_full_frame(self) -> None:
        whole = _scene(240, 180)
        for film in (False, True):
            full = film_effects.apply_grain(
                whole, amount=0.8, size=0.35, roughness=0.6, film=film,
            )
            crop = film_effects.apply_grain(
                whole[50:140, 80:200], amount=0.8, size=0.35, roughness=0.6, film=film,
                origin=(80, 50), full_size=(240, 180),
            )
            self.assertTrue(np.array_equal(crop, full[50:140, 80:200]), film)

    def test_film_and_standard_grain_differ(self) -> None:
        # Зерно масштабируется от короткой стороны кадра: проверяем на кропе
        # 100 % из полноразмерного кадра 3000×2000, где зерно в полную силу.
        args = dict(amount=0.8, size=0.25, roughness=0.5, origin=(500, 400), full_size=(3000, 2000))
        standard = film_effects.apply_grain(self.scene, film=False, **args)
        film = film_effects.apply_grain(self.scene, film=True, **args)
        self.assertFalse(np.array_equal(standard, film))
        self.assertGreater(float(np.abs(standard.astype(np.int16) - self.scene).mean()), 3.0)
        self.assertGreater(float(np.abs(film.astype(np.int16) - self.scene).mean()), 0.5)

    def test_film_grain_prefers_highlights_and_standard_keeps_shadows_clean(self) -> None:
        args = dict(amount=1.0, size=0.25, roughness=0.5, origin=(500, 400), full_size=(3000, 2000))
        shadows = np.full((96, 128, 3), 8, np.uint8)
        midtones = np.full((96, 128, 3), 128, np.uint8)
        highlights = np.full((96, 128, 3), 225, np.uint8)
        delta = lambda src, out: float(np.abs(out.astype(np.int16) - src).mean())
        film_shadows = film_effects.apply_grain(shadows, film=True, **args)
        film_highlights = film_effects.apply_grain(highlights, film=True, **args)
        std_shadows = film_effects.apply_grain(shadows, film=False, **args)
        std_midtones = film_effects.apply_grain(midtones, film=False, **args)
        # Плёночное зерно растёт с яркостью и держится в светах; стандартное
        # сильнее всего на средних тонах и слабеет в глубоких тенях.
        self.assertGreater(delta(highlights, film_highlights), delta(shadows, film_shadows))
        self.assertGreater(delta(midtones, std_midtones), delta(shadows, std_shadows))
        self.assertLess(delta(shadows, std_shadows), 3.0)

    def test_size_and_roughness_change_pattern(self) -> None:
        args = dict(amount=0.7, roughness=0.5, origin=(500, 400), full_size=(3000, 2000))
        base = film_effects.apply_grain(self.scene, size=0.25, film=False, **args)
        bigger = film_effects.apply_grain(self.scene, size=0.8, film=False, **args)
        rougher = film_effects.apply_grain(
            self.scene, size=0.25, roughness=1.0, film=False,
            amount=0.7, origin=(500, 400), full_size=(3000, 2000),
        )
        self.assertFalse(np.array_equal(base, bigger))
        self.assertFalse(np.array_equal(base, rougher))


class FinishPipelineTests(unittest.TestCase):
    """Порядок обработки: цвет → световые эффекты → LUT → зерно."""

    def setUp(self) -> None:
        self.retoucher = SkinRetoucher(data_path("models") / "retouch")
        self.scene = _scene()
        category, name, _path = next(
            item for item in lut_library.builtin_luts() if item[0] == "negative"
        )
        self.lut = lut_library.resolve_choice(lut_library.builtin_choice(category, name))

    def test_no_effects_keep_old_behaviour(self) -> None:
        settings = RetouchSettings(
            brightness=0.2, contrast=-0.1, saturation=0.3,
            lut_path=self.lut, lut_strength=0.5,
        )
        with mock.patch.dict(os.environ, {gpu_effects.DISABLE_ENV: "1"}):
            result = self.retoucher.finish(self.scene, settings)
        expected = adjust_colour(self.scene, 0.2, -0.1, 0.3)
        expected = apply_lut(expected, load_cube_lut(self.lut), 0.5)
        self.assertTrue(np.array_equal(result, expected))

    def test_effects_order_colour_light_lut_grain(self) -> None:
        settings = RetouchSettings(
            brightness=0.1, contrast=0.1, saturation=0.05,
            glow=0.5, halation=0.4, flares=0.3,
            lut_path=self.lut, lut_strength=0.8,
            grain_amount=0.6, grain_size=0.3, grain_roughness=0.5, grain_film=True,
        )
        with mock.patch.dict(os.environ, {gpu_effects.DISABLE_ENV: "1"}):
            result = self.retoucher.finish(self.scene, settings)
        expected = adjust_colour(self.scene, 0.1, 0.1, 0.05)
        # Без контекста (пакетный кадр целиком) карты света строятся по
        # кадру после правки цвета — как и в finish().
        expected = film_effects.apply_light_effects(
            expected, glow=0.5, halation=0.4, flares=0.3,
        )
        expected = apply_lut(expected, load_cube_lut(self.lut), 0.8)
        expected = film_effects.apply_grain(
            expected, amount=0.6, size=0.3, roughness=0.5, film=True,
        )
        self.assertTrue(np.array_equal(result, expected))

    def test_grain_only_crop_uses_context(self) -> None:
        whole = _scene(240, 180)
        settings = RetouchSettings(grain_amount=0.8, grain_size=0.3, grain_roughness=0.5)
        crop = whole[50:140, 80:200]
        context = FinishContext(origin=(80, 50), full_size=(240, 180))
        with mock.patch.dict(os.environ, {gpu_effects.DISABLE_ENV: "1"}):
            result = self.retoucher.finish(crop, settings, context=context)
        expected = film_effects.apply_grain(
            crop, amount=0.8, size=0.3, roughness=0.5, film=False,
            origin=(80, 50), full_size=(240, 180),
        )
        self.assertTrue(np.array_equal(result, expected))


@unittest.skipUnless(gpu_effects.available(), "нет аппаратного GPU для wgpu")
class GpuEffectsTests(unittest.TestCase):
    """GPU-проход на wgpu: точность проходов, LUT, зерно и fallback."""

    def setUp(self) -> None:
        self.scene = _scene(240, 160)
        self.retoucher = SkinRetoucher(data_path("models") / "retouch")
        category, name, _path = next(
            item for item in lut_library.builtin_luts() if item[0] == "negative"
        )
        self.lut_path = lut_library.resolve_choice(lut_library.builtin_choice(category, name))

    def test_try_finish_returns_none_when_nothing_enabled(self) -> None:
        self.assertIsNone(gpu_effects.try_finish(self.scene))
        with mock.patch.dict(os.environ, {gpu_effects.DISABLE_ENV: "1"}):
            self.assertIsNone(gpu_effects.try_finish(self.scene, glow=0.5))

    def test_light_crop_matches_full_region(self) -> None:
        full = gpu_effects.try_finish(self.scene, glow=0.8, halation=0.6, flares=0.7)
        self.assertIsNotNone(full)
        crop = self.scene[40:120, 70:170]
        part = gpu_effects.try_finish(
            crop, glow=0.8, halation=0.6, flares=0.7,
            light_source=self.scene, origin=(70, 40), full_size=(240, 160),
        )
        self.assertTrue(np.array_equal(part, full[40:120, 70:170]))

    def test_exact_grain_crop_matches_full_region(self) -> None:
        full = gpu_effects.try_finish(
            self.scene, grain_amount=0.7, grain_size=0.3, grain_roughness=0.6,
            grain_film=True, origin=(500, 400), full_size=(3000, 2000),
        )
        crop = self.scene[50:130, 80:190]
        part = gpu_effects.try_finish(
            crop, grain_amount=0.7, grain_size=0.3, grain_roughness=0.6,
            grain_film=True, origin=(580, 450), full_size=(3000, 2000),
        )
        self.assertTrue(np.array_equal(part, full[50:130, 80:190]))

    def test_lut_tetrahedral_close_to_pillow(self) -> None:
        lut = load_cube_lut(self.lut_path)
        gpu = gpu_effects.try_finish(self.scene, lut=lut, lut_strength=0.8)
        self.assertIsNotNone(gpu)
        pil = apply_lut(self.scene, lut, 0.8)
        diff = np.abs(gpu.astype(np.int16) - pil.astype(np.int16))
        self.assertLessEqual(float(diff.mean()), 0.5)
        self.assertLessEqual(int(diff.max()), 5)

    def test_full_gpu_pipeline_close_to_numpy_fallback(self) -> None:
        settings = RetouchSettings(
            brightness=0.05, contrast=0.05, saturation=0.03,
            glow=0.5, halation=0.4, flares=0.3,
            lut_path=self.lut_path, lut_strength=0.7,
            grain_amount=0.5, grain_size=0.25, grain_roughness=0.5, grain_film=True,
        )
        with mock.patch.dict(os.environ, {gpu_effects.DISABLE_ENV: "1"}):
            fallback = self.retoucher.finish(self.scene, settings)
        result = self.retoucher.finish(self.scene, settings)
        self.assertEqual(result.shape, self.scene.shape)
        self.assertEqual(result.dtype, np.uint8)
        diff = np.abs(result.astype(np.int16) - fallback.astype(np.int16))
        self.assertLess(float(diff.mean()), 12.0)

    def test_fallback_when_gpu_unavailable(self) -> None:
        settings = RetouchSettings(glow=0.5, grain_amount=0.5, grain_film=True)
        with mock.patch.dict(os.environ, {gpu_effects.DISABLE_ENV: "1"}):
            expected = self.retoucher.finish(self.scene, settings)
        with mock.patch.object(gpu_effects, "_get_runner", return_value=None):
            got = self.retoucher.finish(self.scene, settings)
        self.assertTrue(np.array_equal(got, expected))

    def test_repeat_is_deterministic(self) -> None:
        kwargs = dict(glow=0.5, halation=0.3, flares=0.4, grain_amount=0.5, grain_film=False)
        first = gpu_effects.try_finish(self.scene, **kwargs)
        second = gpu_effects.try_finish(self.scene, **kwargs)
        self.assertTrue(np.array_equal(first, second))


class _FinishCapture:
    """Заглушка ретушёра: запоминает аргументы finish для проверки контекста."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def finish(self, rgb: np.ndarray, settings: RetouchSettings, **kwargs) -> np.ndarray:
        self.calls.append(kwargs)
        return rgb


class PreviewFinishContextTests(unittest.TestCase):
    """100 %-кроп получает карты света целого кадра и кэш для прокрутки."""

    def setUp(self) -> None:
        self.retoucher = _FinishCapture()
        self.preview = _Preview(self.retoucher)  # type: ignore[arg-type]
        self.whole = _scene(240, 180)
        self.source = Path("photo.jpg")
        self.crop = self.whole[50:140, 80:200]
        self.frame = _Frame(
            ("photo.jpg", None, (80, 50, 120, 90)),
            self.crop, (80, 50), (240, 180),
        )
        self.preview._whole = ("photo.jpg", self.whole, None, (240, 180))

    def test_region_light_effects_use_whole_frame_context(self) -> None:
        settings = RetouchSettings(glow=0.5, halation=0.2, flares=0.0)
        self.preview._finish(self.source, self.frame, (80, 50, 120, 90), self.crop, settings)
        call = self.retoucher.calls[0]
        self.assertIs(call["light_cache"], self.preview._light_cache)
        context = call["context"]
        self.assertEqual(context.origin, (80, 50))
        self.assertEqual(context.full_size, (240, 180))
        self.assertIs(context.whole, self.whole)

    def test_fit_preview_light_uses_processed_frame_as_whole(self) -> None:
        settings = RetouchSettings(flares=0.4, brightness=0.1)
        self.preview._finish(self.source, self.frame, None, self.crop, settings)
        call = self.retoucher.calls[0]
        context = call["context"]
        self.assertEqual(context.origin, (0, 0))
        self.assertIsNone(context.full_size)
        # Карты строятся по самому обработанному кадру, как в пакете.
        self.assertIsNone(context.whole)
        self.assertIs(call["light_cache"], self.preview._light_cache)

    def test_grain_only_region_passes_context_without_light_source(self) -> None:
        settings = RetouchSettings(grain_amount=0.5)
        self.preview._finish(self.source, self.frame, (80, 50, 120, 90), self.crop, settings)
        call = self.retoucher.calls[0]
        self.assertNotIn("light_cache", call)
        context = call["context"]
        self.assertEqual(context.origin, (80, 50))
        self.assertEqual(context.full_size, (240, 180))
        self.assertIsNone(context.whole)

    def test_without_effects_finish_is_called_plain(self) -> None:
        settings = RetouchSettings(brightness=0.2)
        self.preview._finish(self.source, self.frame, (80, 50, 120, 90), self.crop, settings)
        self.assertEqual(self.retoucher.calls[0], {})


class BatchDialogLutEffectsTests(unittest.TestCase):
    """Панель «Пакетной ретуши»: выбор LUT из библиотеки и блоки эффектов."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.photo = Path(self.directory.name) / "photo.jpg"
        self.photo.write_bytes(b"placeholder")
        self.settings = QSettings(
            str(Path(self.directory.name) / "settings.ini"), QSettings.Format.IniFormat,
        )
        self.dialogs: list[BatchRetouchDialog] = []

    def tearDown(self) -> None:
        for dialog in self.dialogs:
            dialog._closed = True
            dialog.close()
        self.directory.cleanup()

    def _dialog(self) -> BatchRetouchDialog:
        dialog = BatchRetouchDialog([self.photo], self.photo, self.settings)
        self.dialogs.append(dialog)
        return dialog

    @staticmethod
    def _browse_item(dialog: BatchRetouchDialog):
        for index in range(dialog._custom_folder.childCount()):
            item = dialog._custom_folder.child(index)
            if item.data(0, Qt.ItemDataRole.UserRole) == "browse":
                return item
        raise AssertionError("нет пункта выбора своего файла")

    def test_defaults_and_tree_layout(self) -> None:
        dialog = self._dialog()
        options = dialog._options()
        self.assertEqual(options["lut_path"], "")
        self.assertEqual(dialog._lut_choice(), "")
        self.assertFalse(dialog.lut_strength.isEnabled())
        # «Без LUT», «Встроенные луты» (4 папки, 54 таблицы) и «Пользовательские луты».
        self.assertEqual(dialog.lut_tree.topLevelItemCount(), 3)
        self.assertEqual(dialog.lut_tree.topLevelItem(0).text(0), "Без LUT")
        builtin_root = dialog.lut_tree.topLevelItem(1)
        self.assertEqual(builtin_root.text(0), "Встроенные луты")
        self.assertEqual(builtin_root.childCount(), 4)
        self.assertFalse(bool(builtin_root.flags() & Qt.ItemFlag.ItemIsSelectable))
        self.assertEqual(
            sum(folder.childCount() for folder in (builtin_root.child(i) for i in range(4))), 54,
        )
        custom_root = dialog.lut_tree.topLevelItem(2)
        self.assertEqual(custom_root.text(0), "Пользовательские луты")
        self.assertEqual(len(dialog._lut_items), 55)
        self.assertTrue(dialog.lut_tree.currentItem() is dialog._lut_items[""])
        for name, expected in (
            ("glow", 0.0), ("halation", 0.0), ("flares", 0.0),
            ("grain_amount", 0.0), ("grain_size", 0.25), ("grain_roughness", 0.5),
            ("grain_film", False),
        ):
            self.assertEqual(options[name], expected, name)

    def test_builtin_lut_selected_by_key_resolves_to_file(self) -> None:
        dialog = self._dialog()
        category, name, path = next(
            item for item in lut_library.builtin_luts() if item[0] == "slide"
        )
        key = lut_library.builtin_choice(category, name)
        dialog.lut_tree.setCurrentItem(dialog._lut_items[key])
        options = dialog._options()
        self.assertEqual(options["lut_path"], str(path.resolve()))
        self.assertTrue(dialog.lut_strength.isEnabled())
        self.assertEqual(self.settings.value("retouch/lut_choice", "", str), key)

    def test_selecting_none_disables_strength(self) -> None:
        dialog = self._dialog()
        key = lut_library.builtin_choice(*lut_library.builtin_luts()[0][:2])
        dialog.lut_tree.setCurrentItem(dialog._lut_items[key])
        self.assertTrue(dialog.lut_strength.isEnabled())
        dialog.lut_tree.setCurrentItem(dialog._lut_items[""])
        self.assertEqual(dialog._options()["lut_path"], "")
        self.assertFalse(dialog.lut_strength.isEnabled())
        self.assertEqual(self.settings.value("retouch/lut_choice", "", str), "")

    def test_custom_file_choice_and_cancel_restores_selection(self) -> None:
        dialog = self._dialog()
        key = lut_library.builtin_choice(*lut_library.builtin_luts()[0][:2])
        dialog.lut_tree.setCurrentItem(dialog._lut_items[key])
        custom = Path(self.directory.name) / "mine.cube"
        custom.write_text("LUT_3D_SIZE 2\n", encoding="utf-8")
        browse = self._browse_item(dialog)
        with mock.patch(
            "rawww.retouch_dialog.QFileDialog.getOpenFileName", return_value=("", ""),
        ):
            dialog.lut_tree.setCurrentItem(browse)
        self.assertEqual(dialog._lut_choice(), key)
        self.assertEqual(dialog._options()["lut_path"], lut_library.resolve_choice(key))
        self.assertIs(dialog.lut_tree.currentItem(), dialog._lut_items[key])

        with mock.patch(
            "rawww.retouch_dialog.QFileDialog.getOpenFileName",
            return_value=(str(custom), ""),
        ):
            dialog.lut_tree.setCurrentItem(browse)
        custom_key = lut_library.custom_choice(str(custom))
        self.assertEqual(dialog._lut_choice(), custom_key)
        self.assertEqual(dialog._options()["lut_path"], str(custom))
        self.assertIn(custom_key, dialog._lut_items)
        self.assertIs(dialog.lut_tree.currentItem(), dialog._lut_items[custom_key])
        self.assertEqual(self.settings.value("retouch/lut_path", "", str), str(custom))

        reopened = self._dialog()
        self.assertEqual(reopened._lut_choice(), custom_key)
        self.assertEqual(reopened._options()["lut_path"], str(custom))

    def test_effects_persist_in_settings_and_options(self) -> None:
        dialog = self._dialog()
        dialog.glow.setValue(35)
        dialog.halation.setValue(45)
        dialog.flares.setValue(55)
        dialog.grain_amount.setValue(65)
        dialog.grain_size.setValue(70)
        dialog.grain_roughness.setValue(80)
        dialog.grain_film.setChecked(True)
        key = lut_library.builtin_choice(*lut_library.builtin_luts()[0][:2])
        dialog.lut_tree.setCurrentItem(dialog._lut_items[key])
        options = dialog._options()
        self.assertEqual(options["glow"], 0.35)
        self.assertEqual(options["halation"], 0.45)
        self.assertEqual(options["flares"], 0.55)
        self.assertEqual(options["grain_amount"], 0.65)
        self.assertEqual(options["grain_size"], 0.70)
        self.assertEqual(options["grain_roughness"], 0.80)
        self.assertTrue(options["grain_film"])
        dialog._closed = True
        dialog.close()

        reopened = self._dialog()
        self.assertEqual(reopened.glow.value(), 35)
        self.assertEqual(reopened.halation.value(), 45)
        self.assertEqual(reopened.flares.value(), 55)
        self.assertEqual(reopened.grain_amount.value(), 65)
        self.assertEqual(reopened.grain_size.value(), 70)
        self.assertEqual(reopened.grain_roughness.value(), 80)
        self.assertTrue(reopened.grain_film.isChecked())
        self.assertEqual(reopened._options()["lut_path"], options["lut_path"])
        self.assertEqual(reopened._lut_choice(), key)

    def test_legacy_custom_lut_settings_migrate(self) -> None:
        custom = Path(self.directory.name) / "custom.cube"
        custom.write_text("LUT_3D_SIZE 2\n0 0 0\n", encoding="utf-8")
        self.settings.setValue("retouch/lut_enabled", True)
        self.settings.setValue("retouch/lut_path", str(custom))
        self.settings.sync()
        dialog = self._dialog()
        key = lut_library.custom_choice(str(custom))
        self.assertEqual(dialog._options()["lut_path"], str(custom))
        self.assertEqual(dialog._lut_choice(), key)
        self.assertIn(key, dialog._lut_items)
        self.assertTrue(dialog.lut_strength.isEnabled())
        self.assertEqual(self.settings.value("retouch/lut_choice", "", str), key)

    def test_disabled_legacy_lut_stays_off(self) -> None:
        self.settings.setValue("retouch/lut_enabled", False)
        self.settings.setValue("retouch/lut_path", "C:/photos/old.cube")
        self.settings.sync()
        dialog = self._dialog()
        self.assertEqual(dialog._options()["lut_path"], "")
        self.assertFalse(dialog.lut_strength.isEnabled())

    def test_panel_content_fits_width(self) -> None:
        dialog = self._dialog()
        dialog.resize(1500, 940)
        dialog.show()
        QApplication.processEvents()
        scroll = dialog.findChild(QScrollArea, "batchRetouchScroll")
        stages = dialog.findChild(QWidget, "batchRetouchStages")
        self.assertIsNotNone(scroll)
        self.assertIsNotNone(stages)
        # Дерево LUT и длинные подписи не должны распирать прокручиваемую
        # панель шире окна: иначе правый край ползунков обрезается.
        self.assertLessEqual(stages.minimumSizeHint().width(), 300)
        self.assertGreaterEqual(scroll.viewport().width(), stages.width())
        self.assertEqual(
            dialog.lut_tree.horizontalScrollBarPolicy(), Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )
        self.assertLessEqual(dialog.lut_tree.minimumSizeHint().width(), 200)


if __name__ == "__main__":
    unittest.main()
