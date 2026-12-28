## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Проверяет предпросмотр ретуши: стабильность сцены, шторку и кэш воркера."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QProcess, QRectF, QSettings
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication

from rawww.retouch_dialog import BatchRetouchDialog, RetouchPreviewView
from rawww.retouch_pipeline import RetouchSettings, SkinMasks
from rawww.retouch_worker import _Preview


class _Capture:
    """Подменяет stdout: воркер пишет протокол в ``sys.stdout.buffer`` байтами."""

    def __init__(self) -> None:
        self.buffer = io.BytesIO()

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.buffer.getvalue().splitlines() if line.strip()]


def _pixmap(width: int, height: int, colour: str) -> QPixmap:
    pixmap = QPixmap(width, height)
    pixmap.fill(QColor(colour))
    return pixmap


class PreviewViewTests(unittest.TestCase):
    """Смена содержимого и шторка не должны сдвигать кадр под курсором."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._views: list[RetouchPreviewView] = []

    def tearDown(self) -> None:
        # Виджет, собранный сборщиком мусора раньше своей C++-части, роняет
        # следующие тесты набора: закрываем и отпускаем вручную.
        for view in self._views:
            view.close()
            view.setScene(None)
        self._views.clear()

    def _view(self) -> RetouchPreviewView:
        view = RetouchPreviewView()
        view.resize(400, 300)
        self._views.append(view)
        return view

    def test_region_result_keeps_scene_position(self) -> None:
        view = self._view()
        view.show_frame(_pixmap(600, 400, "#404040"), QPixmap(), (0, 0), (6000, 4000))
        view.set_fit_mode(False)
        view.set_full_canvas((6000, 4000))
        view.centerOn(4200, 2600)
        before = view.visible_scene_rect()

        # Пришёл обработанный фрагмент вокруг видимой области: это ровно то
        # событие, на котором раньше кадр прыгал в левый верхний угол.
        view.show_frame(_pixmap(800, 600, "#606060"), _pixmap(800, 600, "#202020"), (3800, 2300), (6000, 4000))

        self.assertEqual(view.visible_scene_rect(), before)
        self.assertEqual(view.sceneRect().width(), 6000)

    def test_wipe_keeps_zoom_and_centre(self) -> None:
        view = self._view()
        view.show_frame(_pixmap(600, 400, "#404040"), _pixmap(600, 400, "#101010"), (0, 0), (6000, 4000))
        view.set_fit_mode(False)
        view.centerOn(300, 200)
        scale = view.transform().m11()
        visible = view.visible_scene_rect()

        view.set_wipe(0.35)

        self.assertEqual(view.transform().m11(), scale)
        self.assertEqual(view.visible_scene_rect(), visible)

    def test_wipe_shows_original_left_of_divider(self) -> None:
        view = self._view()
        view.show_frame(_pixmap(400, 300, "#ffffff"), _pixmap(400, 300, "#000000"), (0, 0), (400, 300))
        view.set_fit_mode(False)
        view.set_wipe(0.5)

        shot = view.viewport().grab().toImage()
        centre_y = shot.height() // 2
        left = QColor(shot.pixel(shot.width() // 4, centre_y))
        right = QColor(shot.pixel(shot.width() * 3 // 4, centre_y))

        self.assertLess(left.red(), 60, "слева обязан быть оригинал")
        self.assertGreater(right.red(), 200, "справа обязан быть результат")


class _StubRetoucher:
    """Заменяет ONNX-пайплайн: считает, сколько раз что вызывали."""

    def __init__(self) -> None:
        self.mask_calls = 0
        self.process_calls = 0
        self.finish_calls = 0
        self.ensure_gender_calls = 0
        self.include_gender_flags: list[bool] = []

    def skin_masks(self, rgb: np.ndarray, *, include_gender: bool = False) -> SkinMasks:
        self.mask_calls += 1
        self.include_gender_flags.append(include_gender)
        return SkinMasks(
            np.full(rgb.shape[:2], 255, dtype=np.uint8), None, 100.0,
            gender_ready=include_gender,
        )

    def ensure_gender_masks(self, rgb: np.ndarray, masks: SkinMasks) -> SkinMasks:
        self.ensure_gender_calls += 1
        zeros = np.zeros(rgb.shape[:2], dtype=np.uint8)
        return SkinMasks(
            masks.skin, masks.face_area, masks.face_scale, masks.faces,
            zeros, zeros, (), True,
        )

    def retouch_skin(
        self,
        rgb: np.ndarray,
        settings: RetouchSettings,
        masks: SkinMasks | None = None,
        *,
        cache=None,
        stale=None,
    ) -> np.ndarray | None:
        self.process_calls += 1
        assert masks is not None, "предпросмотр обязан переиспользовать маски"
        assert cache is not None
        if stale is not None and stale():
            return None
        return rgb

    def finish(self, rgb: np.ndarray, settings: RetouchSettings, **_kwargs) -> np.ndarray:
        # Цвет, эффекты и зерно обязаны ложиться после ретуши кожи, а не до неё.
        self.finish_calls += 1
        return rgb


class RegionMaskTests(unittest.TestCase):
    """При 100 % маски берутся у целого снимка, а не считаются по кропу."""

    def setUp(self) -> None:
        from rawww.retouch_worker import _Frame, _Preview

        self.retoucher = _StubRetoucher()
        self.preview = _Preview(self.retoucher)
        # Кроп 400×300 из снимка 4000×3000, левый верхний угол (1200, 900).
        self.frame = _Frame(("photo.jpg", None, (1200, 900, 400, 300)), np.zeros((300, 400, 3), np.uint8), (1200, 900), (4000, 3000))

    def test_region_masks_come_from_the_whole_photo(self) -> None:
        whole = np.zeros((1200, 1600, 3), np.uint8)
        with mock.patch("rawww.retouch_worker._read", return_value=(whole, (0, 0), (4000, 3000))) as read:
            masks = self.preview._masks(Path("photo.jpg"), self.frame, (1200, 900, 400, 300))
            again = self.preview._masks(Path("photo.jpg"), self.frame, (1200, 900, 400, 300))

        self.assertEqual(masks.skin.shape, (300, 400))
        self.assertEqual(again.skin.shape, (300, 400))
        # Целый снимок читается и сегментируется один раз на фото: прокрутка при
        # 100 % не платит за сегментацию повторно.
        self.assertEqual(read.call_count, 1)
        self.assertEqual(self.retoucher.mask_calls, 1)
        # Кроп увеличивает лицо в 2.5 раза относительно кадра масок 1600 px.
        self.assertAlmostEqual(masks.face_scale, 100.0 * 400 / 160, places=3)

    def test_requested_region_outside_photo_is_clamped(self) -> None:
        """Запрос по старой сцене при смене фото не должен ломать Pillow.crop."""
        from rawww.retouch_worker import _read

        with tempfile.TemporaryDirectory() as directory:
            photo = Path(directory) / "photo.jpg"
            Image.new("RGB", (100, 80), "white").save(photo)
            pixels, origin, full_size = _read(photo, None, (200, 150, 20, 20))
        self.assertEqual(pixels.shape, (1, 1, 3))
        self.assertEqual(origin, (99, 79))
        self.assertEqual(full_size, (100, 80))


class GenderSplitDialogTests(unittest.TestCase):
    """Чекбокс «Разделять по полу», вкладки и наследование «Все лица»."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_tabs_inherit_override_and_persist(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            photo = Path(directory) / "photo.jpg"
            photo.write_bytes(b"placeholder")
            settings = QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            dialog = BatchRetouchDialog([photo], photo, settings)
            try:
                self.assertFalse(dialog.split_gender.isChecked())
                self.assertTrue(dialog.gender_tabs.tabBar().isHidden())
                self.assertEqual(
                    [dialog.gender_tabs.tabText(index) for index in range(dialog.gender_tabs.count())],
                    ["Все лица", "Мужчины", "Женщины"],
                )
                self.assertFalse(dialog._options()["split_gender"])

                dialog.split_gender.setChecked(True)
                self.assertFalse(dialog.gender_tabs.tabBar().isHidden())
                options = dialog._options()
                self.assertTrue(options["split_gender"])
                self.assertEqual(options["male_overrides"], {})
                self.assertEqual(options["female_overrides"], {})

                dialog.tone.setValue(30)
                self.assertEqual(dialog._gender_sliders["male"]["tone_strength"].value(), 30)
                self.assertEqual(dialog._gender_sliders["female"]["tone_strength"].value(), 30)

                dialog._gender_sliders["male"]["tone_strength"].setValue(70)
                options = dialog._options()
                self.assertAlmostEqual(options["tone_strength"], .3)
                self.assertEqual(options["male_overrides"], {"tone_strength": .7})
                self.assertEqual(options["female_overrides"], {})

                # «Все лица» меняет только не переопределённый женский ползунок,
                # а закреплённое мужское значение остаётся прежним.
                dialog.tone.setValue(40)
                self.assertEqual(dialog._gender_sliders["male"]["tone_strength"].value(), 70)
                self.assertEqual(dialog._gender_sliders["female"]["tone_strength"].value(), 40)
                self.assertEqual(dialog._gender_labels["male"]["tone_strength"].text(), "70 %")
                self.assertEqual(dialog._gender_labels["female"]["tone_strength"].text(), "40 %")
            finally:
                dialog._closed = True
                dialog.close()

            reopened = BatchRetouchDialog([photo], photo, settings)
            try:
                self.assertTrue(reopened.split_gender.isChecked())
                self.assertFalse(reopened.gender_tabs.tabBar().isHidden())
                self.assertEqual(reopened.tone.value(), 40)
                self.assertEqual(reopened._gender_sliders["male"]["tone_strength"].value(), 70)
                self.assertEqual(reopened._gender_sliders["female"]["tone_strength"].value(), 40)
                options = reopened._options()
                self.assertEqual(options["male_overrides"], {"tone_strength": .7})
                self.assertEqual(options["female_overrides"], {})
            finally:
                reopened._closed = True
                reopened.close()


class CleanFabricDialogTests(unittest.TestCase):
    """Параметры Clean Backdrop и Fabric: значения по умолчанию и сохранение."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_options_defaults_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            photo = Path(directory) / "photo.jpg"
            photo.write_bytes(b"placeholder")
            settings = QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            dialog = BatchRetouchDialog([photo], photo, settings)
            try:
                dialog.show()
                self.app.processEvents()
                # Выбор размера загрязнений обязан быть видимым на панели.
                self.assertTrue(dialog.clean_scale.isVisible())
                self.assertGreater(dialog.clean_scale.width(), 80)
                options = dialog._options()
                self.assertEqual(options["clean_strength"], 0.0)
                self.assertEqual(options["clean_scale"], "large")
                self.assertTrue(options["clean_automask"])
                self.assertTrue(options["clean_mask_not_skin"])
                self.assertEqual(options["fabric_strength"], 0.0)
                self.assertEqual(options["fabric_scale"], "auto")
                self.assertTrue(options["fabric_mask_not_skin"])
                # Автомаска, MaskNotSkin и выбор масштаба Fabric убраны из UI.
                for attribute in (
                    "clean_automask", "clean_mask_not_skin",
                    "fabric_scale", "fabric_mask_not_skin",
                ):
                    self.assertFalse(hasattr(dialog, attribute), attribute)

                dialog.clean_strength.setValue(60)
                dialog.clean_scale.setCurrentIndex(dialog.clean_scale.findData("small"))
                dialog.fabric_strength.setValue(35)
                options = dialog._options()
                self.assertAlmostEqual(options["clean_strength"], .6)
                self.assertEqual(options["clean_scale"], "small")
                self.assertTrue(options["clean_automask"])
                self.assertTrue(options["clean_mask_not_skin"])
                self.assertAlmostEqual(options["fabric_strength"], .35)
                self.assertEqual(options["fabric_scale"], "auto")
                self.assertTrue(options["fabric_mask_not_skin"])
            finally:
                dialog._preview_timer.stop()
                dialog._closed = True
                dialog.close()

            reopened = BatchRetouchDialog([photo], photo, settings)
            try:
                options = reopened._options()
                self.assertAlmostEqual(options["clean_strength"], .6)
                self.assertEqual(options["clean_scale"], "small")
                self.assertTrue(options["clean_automask"])
                self.assertTrue(options["clean_mask_not_skin"])
                self.assertAlmostEqual(options["fabric_strength"], .35)
                self.assertEqual(options["fabric_scale"], "auto")
                self.assertTrue(options["fabric_mask_not_skin"])
            finally:
                reopened._preview_timer.stop()
                reopened._closed = True
                reopened.close()


class BatchWorkerReuseTests(unittest.TestCase):
    """Пакет переиспользует живой процесс предпросмотра вместо перезапуска."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_batch_takes_live_preview_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            photo = Path(directory) / "photo.jpg"
            photo.write_bytes(b"placeholder")
            settings = QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            dialog = BatchRetouchDialog([photo], photo, settings)
            fake = mock.Mock()
            fake.state.return_value = QProcess.ProcessState.Running
            dialog._preview_process = fake
            dialog._pending_previews = 2
            dialog._streams["preview"] = b"partial-preview"
            try:
                with mock.patch.object(dialog, "_start_worker") as start_worker, \
                     mock.patch.object(dialog, "_stop_preview_process") as stop_preview, \
                     mock.patch.object(dialog, "_send") as send, \
                     mock.patch("rawww.retouch_dialog.utility_progress_hub", return_value=mock.Mock()), \
                     mock.patch.object(dialog.preview, "set_loading"):
                    dialog._start_batch()
                self.assertIs(dialog._batch_process, fake)
                self.assertIsNone(dialog._preview_process)
                self.assertEqual(dialog._pending_previews, 0)
                self.assertEqual(dialog._streams["preview"], b"")
                start_worker.assert_not_called()
                stop_preview.assert_not_called()
                self.assertIs(send.call_args.args[0], fake)
                job = send.call_args.args[1]
                self.assertFalse(job["preview"])
                self.assertEqual(len(job["tasks"]), 1)
            finally:
                dialog._batch_running = False
                dialog._closed = True
                dialog.close()


class PreviewZoomButtonTests(unittest.TestCase):
    """Кнопка масштаба одна и переключает вид, не пропадая в 100 %."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_zoom_button_toggles_and_stays_visible(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            photo = Path(directory) / "photo.jpg"
            photo.write_bytes(b"placeholder")
            settings = QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            dialog = BatchRetouchDialog([photo], photo, settings)
            try:
                self.assertFalse(dialog.zoom_button.isHidden())
                fit_tooltip = dialog.zoom_button.toolTip()
                self.assertTrue(fit_tooltip)
                dialog._set_preview_mode(False)
                self.assertFalse(dialog._fit)
                self.assertFalse(dialog.zoom_button.isHidden())
                self.assertNotEqual(dialog.zoom_button.toolTip(), fit_tooltip)
                # При 100 % плашка остаётся внутри QGraphicsView и не уезжает
                # вместе с прокручиваемым viewport за край окна.
                self.assertIs(dialog._preview_overlay.parentWidget(), dialog.preview)
                self.assertGreaterEqual(dialog._preview_overlay.geometry().left(), 0)
                self.assertGreaterEqual(dialog._preview_overlay.geometry().top(), 0)
                dialog._set_preview_mode(True)
                self.assertTrue(dialog._fit)
                self.assertEqual(dialog.zoom_button.toolTip(), fit_tooltip)
                self.assertFalse(dialog.zoom_button.isHidden())
            finally:
                dialog._preview_timer.stop()
                dialog._closed = True
                dialog.close()


class PreviewRegionBoundsTests(unittest.TestCase):
    """Прямоугольник запроса предпросмотра всегда лежит внутри размера фото."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_visible_area_outside_canvas_requests_last_pixel(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            photo = Path(directory) / "photo.jpg"
            settings = QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            dialog = BatchRetouchDialog([photo], photo, settings)
            try:
                dialog._fit = False
                dialog._source_size = (100, 80)
                with mock.patch.object(dialog.preview, "visible_scene_rect", return_value=QRectF(200, 250, 20, 20)), \
                     mock.patch.object(dialog, "_ensure_preview_process", return_value=object()), \
                     mock.patch.object(dialog, "_send") as send:
                    dialog._start_preview()
                task = send.call_args.args[1]["tasks"][0]
                self.assertEqual(task["region"], (99, 79, 1, 1))
            finally:
                dialog.close()


class PreviewWorkerTests(unittest.TestCase):
    """Один процесс предпросмотра держит кадр и маски между задачами."""

    def setUp(self) -> None:
        self.image = np.full((64, 48, 3), 180, dtype=np.uint8)
        self.retoucher = _StubRetoucher()
        self.preview = _Preview(self.retoucher)
        self.preview._frame = None

    def _run(self, settings: RetouchSettings) -> list[dict]:
        capture = _Capture()
        with redirect_stdout(capture):
            self.preview.run({"source": "photo.jpg"}, settings, stale=lambda: False)
        return capture.events()

    def _prepare_frame(self) -> None:
        from rawww.retouch_worker import _Frame

        self.preview._frame = _Frame(("photo.jpg", None, None), self.image, (0, 0), (48, 64))

    def test_masks_are_computed_once_for_the_frame(self) -> None:
        self._prepare_frame()
        self._run(RetouchSettings(tone_strength=0.0, heal_strength=0.0))
        self._run(RetouchSettings(tone_strength=0.9, heal_strength=0.0))

        self.assertEqual(self.retoucher.mask_calls, 1)
        self.assertEqual(self.retoucher.process_calls, 2)

    def test_gender_is_computed_only_when_split_is_enabled(self) -> None:
        self._prepare_frame()
        self._run(RetouchSettings(tone_strength=0.0, heal_strength=0.0))
        self.assertEqual(self.retoucher.include_gender_flags, [False])
        self.assertEqual(self.retoucher.ensure_gender_calls, 0)
        self.assertFalse(self.preview._frame.masks.gender_ready)

        self._run(RetouchSettings(
            tone_strength=0.0, heal_strength=0.0, split_gender=True,
        ))
        self.assertEqual(self.retoucher.ensure_gender_calls, 1)
        self.assertTrue(self.preview._frame.masks.gender_ready)

        self._run(RetouchSettings(
            tone_strength=0.0, heal_strength=0.0, split_gender=True,
        ))
        self.assertEqual(self.retoucher.ensure_gender_calls, 1)
        self.assertEqual(self.retoucher.mask_calls, 1)

    def test_original_is_sent_once_per_frame(self) -> None:
        self._prepare_frame()
        first = self._run(RetouchSettings(tone_strength=0.0, heal_strength=0.0))
        second = self._run(RetouchSettings(tone_strength=0.0, heal_strength=0.0))

        self.assertIn("before", first[0])
        self.assertNotIn("before", second[0])

    def test_exact_result_is_sent_after_skin_stages(self) -> None:
        self._prepare_frame()
        events = self._run(RetouchSettings(heal_strength=0.5, tone_strength=0.5))

        self.assertEqual([event["exact"] for event in events], [True])
        self.assertEqual(self.retoucher.process_calls, 1)
        self.assertEqual(self.retoucher.finish_calls, 1)

    def test_stale_request_skips_result(self) -> None:
        """Ползунок уехал дальше: дорогой этап для устаревшей задачи не считается."""
        self._prepare_frame()
        checks = iter((False, True, True))
        capture = _Capture()
        with redirect_stdout(capture):
            self.preview.run(
                {"source": "photo.jpg"},
                RetouchSettings(heal_strength=0.5, tone_strength=0.5),
                stale=lambda: next(checks),
            )

        self.assertEqual(capture.events(), [])
        self.assertEqual(self.retoucher.finish_calls, 0)


class WorkerStreamTests(unittest.TestCase):
    """Задача, пришедшая вместе с концом потока, обязана быть выполнена."""

    def test_batch_reuses_preview_retoucher_in_same_process(self) -> None:
        """Пакет после предпросмотра не создаёт новый SkinRetoucher."""
        from rawww import retouch_worker

        incoming: queue.Queue = queue.Queue()
        preview_job = {
            "settings": {"tone_strength": 0.0, "heal_strength": 0.0},
            "tasks": [{"source": "p.jpg"}],
            "preview": True,
        }
        batch_job = {
            "settings": {"tone_strength": 0.0, "heal_strength": 0.0},
            "tasks": [{"source": "a.jpg", "target": "b.jpg", "max_side": None}],
            "preview": False,
        }
        incoming.put(preview_job)

        created: list[object] = []
        batches: list[tuple[object, list[dict]]] = []

        class _PreviewStub:
            def run(self, task, settings, stale) -> None:
                incoming.put(batch_job)

        def make_retoucher(path):
            retoucher = object()
            created.append(retoucher)
            return retoucher

        capture = _Capture()
        with mock.patch.object(retouch_worker, "_jobs", side_effect=lambda _control: incoming), \
             mock.patch.object(retouch_worker, "SkinRetoucher", side_effect=make_retoucher), \
             mock.patch.object(retouch_worker, "_Preview", side_effect=lambda _r: _PreviewStub()), \
             mock.patch.object(retouch_worker, "_batch", side_effect=lambda r, tasks, s, control: batches.append((r, tasks))), \
             redirect_stdout(capture):
            code = retouch_worker.main(["--stdin"])

        self.assertEqual(code, 0)
        self.assertEqual(len(created), 1)
        self.assertEqual(batches, [(created[0], batch_job["tasks"])])
        events = [event.get("event") for event in capture.events()]
        self.assertGreaterEqual(events.count("finished"), 2)

    def test_skipped_preview_is_still_reported(self) -> None:
        """За схлопнутую задачу нужен ответ: по ним интерфейс гасит спиннер."""
        from rawww import retouch_worker

        jobs = [
            {"settings": {"tone_strength": share}, "tasks": [{"source": "photo.jpg"}], "preview": True}
            for share in (.1, .2, .3)
        ]
        incoming: queue.Queue = queue.Queue()
        for job in jobs:
            incoming.put(job)
        incoming.put(None)
        served: list[dict] = []
        capture = _Capture()

        class _Stub:
            def run(self, task: dict, settings: RetouchSettings, stale) -> None:
                served.append(task)

        with mock.patch.object(retouch_worker, "_jobs", side_effect=lambda _control: incoming), \
             mock.patch.object(retouch_worker, "SkinRetoucher", return_value=object()), \
             mock.patch.object(retouch_worker, "_Preview", return_value=_Stub()), \
             redirect_stdout(capture):
            retouch_worker.main(["--stdin"])

        # Посчитана только последняя задача, но ответов ровно столько, сколько
        # задач отправил интерфейс.
        self.assertEqual(len(served), 1)
        self.assertEqual([event.get("event") for event in capture.events()].count("finished"), len(jobs))

    def test_batch_survives_immediately_closed_channel(self) -> None:
        from rawww import retouch_worker

        job = {
            "settings": {"tone_strength": 0.0, "heal_strength": 0.0},
            "tasks": [{"source": "a.jpg", "target": "b.jpg", "max_side": None}],
            "preview": False,
        }
        done: list[list[dict]] = []
        capture = _Capture()
        # Интерфейс пишет строку и сразу закрывает канал, поэтому задача и
        # признак конца потока лежат в очереди одновременно.
        with mock.patch.object(retouch_worker, "_jobs", side_effect=lambda _control: _filled_queue(job)), \
             mock.patch.object(retouch_worker, "SkinRetoucher", return_value=object()), \
             mock.patch.object(
                 retouch_worker, "_batch",
                 side_effect=lambda _r, tasks, _s, _control: done.append(tasks),
             ), \
             redirect_stdout(capture):
            code = retouch_worker.main(["--stdin"])

        self.assertEqual(code, 0)
        self.assertEqual(done, [job["tasks"]])
        self.assertIn("finished", [event.get("event") for event in capture.events()])


class BatchControlTests(unittest.TestCase):
    """Команды управления пакетом идут мимо очереди задач."""

    def test_stop_ends_batch_on_frame_boundary(self) -> None:
        """Остановленный пакет не берёт следующий кадр и сообщает об этом."""
        from rawww import retouch_worker

        control = retouch_worker._BatchControl()
        control.apply("stop")
        capture = _Capture()
        with redirect_stdout(capture):
            retouch_worker._batch(object(), [{"source": "a.jpg", "target": "b.jpg"}], RetouchSettings(), control)

        events = [event for event in capture.events() if event.get("event") != "completed"]
        self.assertEqual([event.get("event") for event in events], ["stopped"])
        self.assertEqual(events[0]["done"], 0)

    def test_pause_holds_batch_until_resume(self) -> None:
        from rawww import retouch_worker

        control = retouch_worker._BatchControl()
        control.apply("pause")
        released: list[bool] = []

        def resume() -> None:
            released.append(True)
            control.apply("resume")

        threading.Timer(0.05, resume).start()
        self.assertTrue(control.wait_while_paused())
        self.assertEqual(released, [True])

    def test_reader_applies_commands_without_queueing_them(self) -> None:
        """Команда должна дойти до управления, пока пакет ещё считает кадры."""
        from rawww import retouch_worker

        job = {"settings": {}, "tasks": [], "preview": False}
        stream = io.BytesIO(
            json.dumps(job).encode("utf-8") + b"\n"
            + json.dumps({"command": "stop"}).encode("utf-8") + b"\n"
        )
        control = retouch_worker._BatchControl()
        with mock.patch.object(retouch_worker.sys, "stdin", mock.Mock(buffer=stream)):
            incoming = retouch_worker._jobs(control)
            self.assertEqual(incoming.get(timeout=2), job)
            self.assertIsNone(incoming.get(timeout=2))
        self.assertFalse(control.wait_while_paused())


class BatchPipelineTests(unittest.TestCase):
    """Кадры пакета считаются одновременно, но отчёт остаётся связным."""

    def test_frame_workers_grow_with_cores(self) -> None:
        from rawww import retouch_worker

        self.assertEqual(retouch_worker._frame_workers(2, memory_gb=32), 1)
        self.assertEqual(retouch_worker._frame_workers(8, memory_gb=32), 2)
        self.assertEqual(retouch_worker._frame_workers(16, memory_gb=32), 4)
        self.assertEqual(retouch_worker._frame_workers(32, memory_gb=64), 6)

    def test_frame_workers_use_two_frames_on_gpu(self) -> None:
        """DirectML перекрывает CPU-этапы двух кадров с учётом памяти."""
        from rawww import retouch_worker

        self.assertEqual(retouch_worker._frame_workers(16, memory_gb=32, gpu=True), 2)
        self.assertEqual(retouch_worker._frame_workers(16, neural=False, memory_gb=32, gpu=True), 2)
        self.assertEqual(retouch_worker._frame_workers(16, memory_gb=2, gpu=True), 1)

    def test_frame_workers_fill_cores_without_neural(self) -> None:
        """Без нейроретуши никакой этап сам по ядрам не растёт — растёт кадрами."""
        from rawww import retouch_worker

        self.assertEqual(retouch_worker._frame_workers(2, neural=False, memory_gb=32), 2)
        self.assertEqual(retouch_worker._frame_workers(8, neural=False, memory_gb=32), 6)
        self.assertEqual(retouch_worker._frame_workers(32, neural=False, memory_gb=64), 6)

    def test_frame_workers_respect_memory(self) -> None:
        """Потолок ставит память: кадры в работе держат по гигабайту на крупном RAW."""
        from rawww import retouch_worker

        self.assertEqual(retouch_worker._frame_workers(16, neural=False, memory_gb=8), 4)
        self.assertEqual(retouch_worker._frame_workers(16, neural=False, memory_gb=2), 1)
        # Крупные кадры пакета стоят дороже: та же память даёт меньше окно.
        self.assertEqual(retouch_worker._frame_workers(16, neural=False, memory_gb=8, megapixels=61), 1)
        self.assertEqual(retouch_worker._frame_workers(16, neural=True, memory_gb=8, megapixels=45), 2)
        self.assertGreaterEqual(retouch_worker._memory_gb(), 0.5)

    def test_batch_asks_for_more_frames_when_models_are_off(self) -> None:
        """Без активных этапов модели не нужны, и окно кадров можно расширить."""
        from rawww import retouch_worker

        asked: list[bool] = []
        with mock.patch.object(
            retouch_worker,
            "_frame_workers",
            lambda cpus=None, neural=True, **kwargs: asked.append(neural) or 1,
        ):
            retouch_worker._batch(
                object(), [],
                RetouchSettings(
                    tone_strength=0, matte_strength=0, dodge_burn=0, heal_strength=0,
                    clean_strength=0, fabric_strength=0,
                ),
            )
            retouch_worker._batch(object(), [], RetouchSettings(heal_strength=.5))
            retouch_worker._batch(object(), [], RetouchSettings(clean_strength=.5))
            retouch_worker._batch(object(), [], RetouchSettings(fabric_strength=.5))
        self.assertEqual(asked, [False, True, True, True])

    def test_batch_treats_gender_only_override_as_neural(self) -> None:
        """Нулевые «Все лица» с ненулевым полом — модели этапов нужны."""
        from rawww import retouch_worker

        asked: list[bool] = []
        settings = RetouchSettings(
            tone_strength=0, matte_strength=0, dodge_burn=0, heal_strength=0,
            split_gender=True, male_overrides={"tone_strength": .5},
        )
        with mock.patch.object(
            retouch_worker,
            "_frame_workers",
            lambda cpus=None, neural=True, **kwargs: asked.append(neural) or 1,
        ):
            retouch_worker._batch(object(), [], settings)
        self.assertEqual(asked, [True])

    def test_batch_detects_active_directml_session(self) -> None:
        """Лимит кадров зависит от реально запущенной GPU-сессии."""
        from rawww import retouch_worker

        selected: list[bool] = []
        retoucher = SimpleNamespace(_segmenter=SimpleNamespace(gpu=True))
        with mock.patch.object(
            retouch_worker,
            "_frame_workers",
            lambda **kwargs: selected.append(kwargs["gpu"]) or 1,
        ):
            retouch_worker._batch(retoucher, [], RetouchSettings())
        self.assertEqual(selected, [True])

    def test_frames_overlap_and_progress_counts_every_frame(self) -> None:
        """Пока один кадр ждёт, второй обязан идти: иначе ядра простаивают."""
        from rawww import retouch_worker

        inside = threading.Semaphore(0)
        release = threading.Event()
        peak = 0
        current = 0
        guard = threading.Lock()

        class _Slow:
            def process(self, rgb, settings, masks=None):
                nonlocal peak, current
                with guard:
                    current += 1
                    peak = max(peak, current)
                inside.release()
                release.wait(5)
                with guard:
                    current -= 1
                return rgb

        tasks = [{"source": f"{index}.jpg", "target": f"{index}_out.jpg"} for index in range(4)]
        capture = _Capture()
        with mock.patch.object(retouch_worker, "_frame_workers", lambda cpus=None, neural=True, **kwargs: 2), \
                mock.patch.object(retouch_worker, "_read", lambda path, max_side: (b"", (0, 0), (1, 1))), \
                mock.patch.object(retouch_worker, "_write", lambda path, rgb, source=None: None):
            worker = threading.Thread(
                target=lambda: retouch_worker._batch(_Slow(), tasks, RetouchSettings()),
                daemon=True,
            )
            with redirect_stdout(capture):
                worker.start()
                self.assertTrue(inside.acquire(timeout=5))
                self.assertTrue(inside.acquire(timeout=5), "второй кадр должен считаться параллельно")
                release.set()
                worker.join(30)

        self.assertFalse(worker.is_alive())
        self.assertEqual(peak, 2)
        events = [event for event in capture.events() if event["event"] == "progress"]
        self.assertEqual([event["done"] for event in events], [1, 2, 3, 4])

    def test_memory_error_narrows_window_and_retries_frame(self) -> None:
        """Нехватка памяти тихо схлопывает лишний поток, а кадр досчитывается позже."""
        from rawww import retouch_worker

        current = 0
        guard = threading.Lock()
        attempts: list[str] = []
        neighbours: dict[str, int] = {}

        class _Tight:
            def process(self, rgb, settings, masks=None):
                nonlocal current
                with guard:
                    attempts.append(rgb)
                    current += 1
                    neighbours[rgb] = max(neighbours.get(rgb, 0), current)
                try:
                    if rgb == "0.jpg" and attempts.count(rgb) == 1:
                        raise MemoryError("нет памяти")
                    time.sleep(.02)
                    return rgb
                finally:
                    with guard:
                        current -= 1

        tasks = [{"source": f"{index}.jpg", "target": f"{index}_out.jpg"} for index in range(8)]
        capture = _Capture()
        with mock.patch.object(retouch_worker, "_frame_workers", lambda cpus=None, neural=True, **kwargs: 3), \
                mock.patch.object(retouch_worker, "_read", lambda path, max_side: (path.name, (0, 0), (1, 1))), \
                mock.patch.object(retouch_worker, "_write", lambda path, rgb, source=None: None):
            with redirect_stdout(capture):
                retouch_worker._batch(_Tight(), tasks, RetouchSettings())

        events = [event for event in capture.events() if event["event"] != "completed"]
        self.assertEqual({event["event"] for event in events}, {"progress"})
        self.assertEqual([event["done"] for event in events], list(range(1, 9)))
        # Отложенный кадр досчитан вторым заходом, и он же ушёл последним.
        self.assertEqual(events[-1]["source"], "0.jpg")
        self.assertEqual(attempts.count("0.jpg"), 2)
        # Кадры, поданные уже после нехватки памяти, соседей в памяти не имели.
        for name in ("5.jpg", "6.jpg", "7.jpg"):
            self.assertEqual(neighbours[name], 1, name)

    def test_frame_that_never_fits_is_reported_once(self) -> None:
        """Кадр, не влезающий даже в одиночку, объявляется, но пакет не рвётся."""
        from rawww import retouch_worker

        class _Huge:
            def process(self, rgb, settings, masks=None):
                if rgb == "1.jpg":
                    raise MemoryError("нет памяти")
                return rgb

        tasks = [{"source": f"{index}.jpg", "target": f"{index}_out.jpg"} for index in range(3)]
        capture = _Capture()
        with mock.patch.object(retouch_worker, "_frame_workers", lambda cpus=None, neural=True, **kwargs: 2), \
                mock.patch.object(retouch_worker, "_read", lambda path, max_side: (path.name, (0, 0), (1, 1))), \
                mock.patch.object(retouch_worker, "_write", lambda path, rgb, source=None: None):
            with redirect_stdout(capture):
                retouch_worker._batch(_Huge(), tasks, RetouchSettings())

        events = capture.events()
        errors = [event for event in events if event["event"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("1.jpg", errors[0]["message"])
        self.assertEqual([event["done"] for event in events if event["event"] == "progress"], [1, 2])

    def test_stop_counts_only_finished_frames(self) -> None:
        """Остановка на границе подачи: кадры в работе дописываются и считаются."""
        from rawww import retouch_worker

        control = retouch_worker._BatchControl()

        class _Stopper:
            def process(self, rgb, settings, masks=None):
                control.apply("stop")
                return rgb

        tasks = [{"source": f"{index}.jpg", "target": f"{index}_out.jpg"} for index in range(6)]
        capture = _Capture()
        with mock.patch.object(retouch_worker, "_frame_workers", lambda cpus=None, neural=True, **kwargs: 1), \
                mock.patch.object(retouch_worker, "_read", lambda path, max_side: (b"", (0, 0), (1, 1))), \
                mock.patch.object(retouch_worker, "_write", lambda path, rgb, source=None: None):
            with redirect_stdout(capture):
                retouch_worker._batch(_Stopper(), tasks, RetouchSettings(), control)

        events = [event for event in capture.events() if event["event"] != "completed"]
        stopped = events[-1]
        self.assertEqual(stopped["event"], "stopped")
        self.assertEqual(stopped["total"], 6)
        self.assertLess(stopped["done"], 6)
        self.assertEqual(stopped["done"], sum(event["event"] == "progress" for event in events))

    def test_tile_pool_is_shared_between_frames(self) -> None:
        """Пул плиток один на процесс: иначе потоков инференса станет кратно больше."""
        from rawww.retouch_pipeline import SkinRetoucher

        holder = SimpleNamespace(_tile_pool=None, _tile_lock=threading.Lock(), _workers=2)
        first = SkinRetoucher._tiles(holder)
        try:
            self.assertIs(first, SkinRetoucher._tiles(holder))
            self.assertEqual(first._max_workers, 2)
        finally:
            first.shutdown(wait=True)


class WriteMetadataTests(unittest.TestCase):
    """`_write` переносит EXIF и ICC исходника в результат пакетной ретуши."""

    def _source_jpeg(self, directory: str, *, orientation: int | None = None, icc: bytes | None = None) -> Path:
        from PIL import Image

        path = Path(directory) / "src.jpg"
        image = Image.new("RGB", (16, 12), (180, 140, 120))
        exif = image.getexif()
        exif[271] = "TestMake"
        exif[272] = "TestModel"
        if orientation is not None:
            exif[274] = orientation
        params: dict = {"format": "JPEG", "exif": exif.tobytes()}
        if icc is not None:
            params["icc_profile"] = icc
        image.save(path, **params)
        return path

    def test_exif_is_preserved_and_orientation_is_normalised(self) -> None:
        from rawww import retouch_worker

        with tempfile.TemporaryDirectory() as directory:
            source = self._source_jpeg(directory, orientation=6)
            target = Path(directory) / "out.jpg"
            retouch_worker._write(target, np.zeros((12, 16, 3), np.uint8), source)
            with Image.open(target) as result:
                exif = result.getexif()
        self.assertEqual(exif.get(272), "TestModel")
        # Пиксели уже повёрнуты, поэтому тег ориентации обязан быть снят.
        self.assertEqual(exif.get(274, 1), 1)

    def test_srgb_profile_is_embedded_when_source_is_colour_managed(self) -> None:
        from PIL import ImageCms

        from rawww import retouch_worker

        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        with tempfile.TemporaryDirectory() as directory:
            source = self._source_jpeg(directory, icc=profile)
            target = Path(directory) / "out.jpg"
            retouch_worker._write(target, np.zeros((12, 16, 3), np.uint8), source)
            with Image.open(target) as result:
                embedded = result.info.get("icc_profile")
        self.assertTrue(embedded)
        description = ImageCms.getProfileName(ImageCms.ImageCmsProfile(io.BytesIO(embedded)))
        self.assertIn("srgb", description.lower())

    def test_no_profile_when_source_has_none(self) -> None:
        from rawww import retouch_worker

        with tempfile.TemporaryDirectory() as directory:
            source = self._source_jpeg(directory)
            target = Path(directory) / "out.jpg"
            retouch_worker._write(target, np.zeros((12, 16, 3), np.uint8), source)
            with Image.open(target) as result:
                self.assertIsNone(result.info.get("icc_profile"))


class ClosedDialogCallbackTests(unittest.TestCase):
    """Поздние сигналы процесса не должны трогать удалённые виджеты окна."""

    def test_closed_dialog_ignores_process_callbacks(self) -> None:
        # Виджетов в заглушке нет намеренно: любое обращение к ним провалит тест
        # так же, как падало бы на уже удалённом C++-объекте.
        closed = SimpleNamespace(_closed=True, _streams={"batch": b""})
        process = SimpleNamespace()

        BatchRetouchDialog._finished(closed, process, False)
        BatchRetouchDialog._worker_start_error(closed, process)
        BatchRetouchDialog._read_events(closed, process, False)

    def test_batch_finish_preserves_frame_error(self) -> None:
        """Итог пакета не должен скрывать имя провалившегося кадра и причину."""
        process = object()
        dialog = SimpleNamespace(
            _closed=False,
            _batch_process=process,
            _batch_running=True,
            _batch_control=None,
            _batch_result=(1, 2, 1),
            _batch_errors=["IMG_1234.jpg: coordinate right is less than left"],
            _release_batch_entry=lambda: None,
            batch=mock.Mock(),
            progress=mock.Mock(),
            status=mock.Mock(),
        )
        BatchRetouchDialog._finished(dialog, process, False)
        message = dialog.status.setText.call_args.args[0]
        self.assertIn("IMG_1234.jpg", message)
        self.assertIn("coordinate right is less than left", message)

    def test_batch_finish_reports_native_directml_crash(self) -> None:
        """При нативной аварии без JSON-события остаются код и узел DirectML."""
        process = SimpleNamespace(
            exitCode=lambda: -1073741819,
            readAllStandardError=lambda: b"while running DmlFusedNode_0_0 node",
        )
        dialog = SimpleNamespace(
            _closed=False,
            _batch_process=process,
            _batch_running=True,
            _batch_control=None,
            _batch_result=None,
            _batch_errors=[],
            _release_batch_entry=lambda: None,
            batch=mock.Mock(),
            progress=mock.Mock(),
            status=mock.Mock(),
        )
        BatchRetouchDialog._finished(dialog, process, False)
        message = dialog.status.setText.call_args.args[0]
        self.assertIn("DirectML DmlFusedNode_0_0", message)
        self.assertIn("0xC0000005", message)

    def test_detach_removes_every_subscription(self) -> None:
        self.app = QApplication.instance() or QApplication([])
        process = QProcess()
        calls: list[str] = []
        process.readyReadStandardOutput.connect(lambda: calls.append("read"))
        process.finished.connect(lambda _code, _status: calls.append("finished"))
        process.errorOccurred.connect(lambda _error: calls.append("error"))

        BatchRetouchDialog._detach(process)
        process.readyReadStandardOutput.emit()
        process.finished.emit(0, QProcess.ExitStatus.NormalExit)
        process.errorOccurred.emit(QProcess.ProcessError.FailedToStart)

        self.assertEqual(calls, [])


def _filled_queue(job: dict) -> queue.Queue:
    incoming: queue.Queue = queue.Queue()
    incoming.put(job)
    incoming.put(None)
    return incoming


if __name__ == "__main__":
    unittest.main()
