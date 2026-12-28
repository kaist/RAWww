## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Отдельное окно пакетной ретуши и его лёгкий координатор воркера."""

from __future__ import annotations

import base64
import json
import re
import sys
from time import monotonic
from pathlib import Path

from PySide6.QtCore import QPoint, QProcess, QRect, QRectF, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QComboBox, QDialog, QFileDialog, QFrame,
    QGraphicsPixmapItem, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QScrollArea, QSizePolicy, QSlider, QStackedWidget,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import lut_library
from .batch_jobs import CallbackJobControl, UtilityJob, utility_progress_hub
from .i18n import gettext as _
from .theme import _fomantic_icon
from .widgets import (
    BatchProgressBar, ScopeButtons, SettingsCheckBox, ask_stop_running_operation,
    format_remaining_time,
)

_FIELD_HEIGHT = 30
# Задержка дребезга предпросмотра: ползунок успевает доехать, а воркер не
# считает кадры, которые всё равно устареют.
_PREVIEW_DELAY = 350
# Роли элементов дерева LUT: ключ выбора для настроек и тип строки.
_LUT_ROLE_KEY = int(Qt.ItemDataRole.UserRole)
_LUT_ROLE_KIND = _LUT_ROLE_KEY + 1


def _native_failure_detail(process: QProcess) -> str:
    """Сохраняет код аварии и имя сбойного узла, когда воркер не успел послать событие."""
    stderr = bytes(process.readAllStandardError()).decode("utf-8", errors="replace")
    node = re.search(r"running (Dml\w+) node", stderr)
    code = process.exitCode() & 0xffffffff
    if node:
        return f"DirectML {node.group(1)}, 0x{code:08X}"
    if code:
        return f"0x{code:08X}"
    return ""


class GenderTabs(QWidget):
    """Сегментированные вкладки «Все лица / Мужчины / Женщины».

    Кнопки делят ширину панели поровну и не раздувают прокручиваемую область
    длинными подписями: в отличие от QTabWidget, у которого размер вкладок
    считается по тексту и иконке, здесь ширина всегда подстраивается под панель.
    """

    currentChanged = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("batchRetouchGenderTabs")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self._bar = QWidget(self)
        self._bar.setObjectName("batchRetouchGenderTabBar")
        bar_layout = QHBoxLayout(self._bar)
        bar_layout.setContentsMargins(0, 0, 0, 0)
        bar_layout.setSpacing(4)
        self._stack = QStackedWidget(self)
        self._stack.setObjectName("batchRetouchGenderStack")
        layout.addWidget(self._bar)
        layout.addWidget(self._stack)
        self._bar_layout = bar_layout
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: list[QPushButton] = []
        self._icon_names: list[str] = []
        self._labels: list[str] = []
        self._current = -1

    def addTab(self, page: QWidget, icon_name: str, label: str) -> int:
        index = len(self._buttons)
        button = QPushButton(label, self._bar)
        button.setObjectName("batchRetouchGenderTab")
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.setIconSize(QSize(15, 15))
        button.setFixedHeight(30)
        button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        button.clicked.connect(lambda _checked=False, i=index: self.setCurrentIndex(i))
        self._bar_layout.addWidget(button, 1)
        self._group.addButton(button, index)
        self._stack.addWidget(page)
        self._buttons.append(button)
        self._icon_names.append(icon_name)
        self._labels.append(label)
        self._refresh_icons()
        if self._current < 0:
            self.setCurrentIndex(0)
        return index

    def count(self) -> int:
        return len(self._buttons)

    def tabText(self, index: int) -> str:
        return self._labels[index]

    def currentIndex(self) -> int:
        return self._current

    def setCurrentIndex(self, index: int) -> None:
        if not self._buttons:
            return
        index = max(0, min(index, len(self._buttons) - 1))
        changed = index != self._current
        self._current = index
        for position, button in enumerate(self._buttons):
            button.setChecked(position == index)
        self._stack.setCurrentIndex(index)
        self._refresh_icons()
        if changed:
            self.currentChanged.emit(index)

    def tabBar(self) -> QWidget:
        """Совместимый доступ к полосе вкладок для скрытия без разделения."""
        return self._bar

    def _refresh_icons(self) -> None:
        for index, (button, name) in enumerate(zip(self._buttons, self._icon_names)):
            color = "#ffffff" if index == self._current else "#aab4c0"
            button.setIcon(_fomantic_icon(name, 15, color))


class RetouchComboBox(QComboBox):
    """Выпадающий список панели ретуши с собственной стрелкой.

    Fusion с таблицей стилей не рисует стандартный треугольник у QComboBox,
    поэтому рисуем аккуратный шеврон сами — иначе список выглядит как поле ввода.
    """

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(170, 180, 192, 235), 1.6))
        center_x = self.width() - 12
        center_y = self.height() // 2
        painter.drawLine(center_x - 4, center_y - 2, center_x, center_y + 2)
        painter.drawLine(center_x, center_y + 2, center_x + 4, center_y - 2)
        painter.end()


class RetouchPreviewView(QGraphicsView):
    """Показывает превью вписанным или пиксель-в-пиксель со шторкой «до/после».

    Обработанный кадр лежит в сцене одним элементом, а оригинал того же размера
    дорисовывается поверх его левой части. Так шторка не меняет ни масштаб, ни
    положение сцены: двигается только линия раздела.
    """

    visibleRegionChanged = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self._item = QGraphicsPixmapItem()
        self._scene.addItem(self._item)
        self.setScene(self._scene)
        self.setBackgroundBrush(Qt.GlobalColor.black)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self._fit_mode = True
        self._loading = False
        self._spinner_angle = 0
        self._before = QPixmap()
        self._wipe = .5
        self._dragging_wipe = False
        self._spinner = QTimer(self)
        self._spinner.setInterval(50)
        self._spinner.timeout.connect(self._advance_spinner)

    def has_preview(self) -> bool:
        return not self._item.pixmap().isNull()

    def show_frame(self, after: QPixmap, before: QPixmap, origin: tuple[int, int], full_size: tuple[int, int]) -> None:
        """Меняет содержимое, сохраняя масштаб и центр обзора при 100 %."""
        previous = self._scene.sceneRect()
        bars = (self.horizontalScrollBar().value(), self.verticalScrollBar().value())
        self._before = before
        self._item.setPixmap(after)
        if self._fit_mode:
            # Вписанный режим показывает уменьшенную копию кадра целиком, и её
            # пиксели — это и есть система координат сцены.
            self._item.setOffset(0, 0)
            self._scene.setSceneRect(self._item.boundingRect())
            self.fit()
        else:
            # При 100 % сцена — весь снимок, а обработан только видимый кусок:
            # он ложится на своё настоящее место, поэтому кадр не прыгает.
            self._item.setOffset(*origin)
            self._scene.setSceneRect(0, 0, *full_size)
            if self._scene.sceneRect() == previous:
                # Тот же снимок: возвращаем прокрутку ровно как была, иначе
                # округление центра уводит вид на пиксель при каждом ответе.
                self.horizontalScrollBar().setValue(bars[0])
                self.verticalScrollBar().setValue(bars[1])
        self.viewport().update()

    def set_full_canvas(self, size: tuple[int, int]) -> None:
        self._scene.setSceneRect(0, 0, *size)
        self.centerOn(size[0] / 2, size[1] / 2)

    def set_wipe(self, share: float) -> None:
        """Ставит шторку в долях ширины окна: 0 — только результат, 1 — оригинал."""
        self._wipe = min(1.0, max(0.0, share))
        self.viewport().update()

    def wipe(self) -> float:
        return self._wipe

    def _wipe_x(self) -> int:
        return round(self.viewport().width() * self._wipe)

    def visible_scene_rect(self) -> QRectF:
        return self.mapToScene(self.viewport().rect()).boundingRect()

    def set_loading(self, loading: bool) -> None:
        self._loading = loading
        if loading:
            self._spinner.start()
        else:
            self._spinner.stop()
        self.viewport().update()

    def _advance_spinner(self) -> None:
        self._spinner_angle = (self._spinner_angle + 24) % 360
        self.viewport().update()

    def set_fit_mode(self, enabled: bool) -> None:
        self._fit_mode = enabled
        if enabled:
            self.fit()
        else:
            self.resetTransform()
            self.centerOn(self._item)

    def fit(self) -> None:
        if self.has_preview():
            self.fitInView(self._item, Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._fit_mode:
            self.fit()
        else:
            self.visibleRegionChanged.emit()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        # Шторка живёт на самом фото, поэтому берёт нажатие раньше панорамы:
        # иначе вместо линии потянется сам кадр.
        if self._wipe_grabbed(event.position().x()):
            self._dragging_wipe = True
            self.setCursor(Qt.CursorShape.SplitHCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragging_wipe:
            self.set_wipe(event.position().x() / max(1, self.viewport().width()))
            event.accept()
            return
        if self._wipe_grabbed(event.position().x()):
            self.viewport().setCursor(Qt.CursorShape.SplitHCursor)
        else:
            self.viewport().unsetCursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._dragging_wipe:
            self._dragging_wipe = False
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)
        if not self._fit_mode:
            self.visibleRegionChanged.emit()

    def _wipe_grabbed(self, x: float) -> bool:
        return not self._before.isNull() and self.has_preview() and abs(x - self._wipe_x()) <= 10

    def drawForeground(self, painter: QPainter, rect) -> None:  # noqa: N802
        super().drawForeground(painter, rect)
        self._draw_wipe(painter)
        if not self._loading:
            return
        painter.save()
        painter.resetTransform()
        center = self.viewport().rect().center()
        spinner = QRect(center.x() - 18, center.y() - 18, 36, 36)
        pen = QPen(QColor(235, 235, 235), 3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(pen)
        painter.drawArc(spinner, self._spinner_angle * 16, 250 * 16)
        painter.restore()

    def _draw_wipe(self, painter: QPainter) -> None:
        """Рисует оригинал левее линии и саму линию с ручкой.

        Линия привязана к окну, а не к сцене: её место не едет при зуме и
        панораме, а сам оригинал всё равно ложится пиксель в пиксель на
        обработанный кадр.
        """
        if self._before.isNull() or not self.has_preview():
            return
        split = self._wipe_x()
        height = self.viewport().height()
        if split > 0:
            bounds = self._item.sceneBoundingRect()
            painter.save()
            painter.resetTransform()
            painter.setClipRect(QRect(0, 0, split, height), Qt.ClipOperation.IntersectClip)
            painter.setTransform(self.viewportTransform())
            painter.drawPixmap(bounds, self._before, QRectF(self._before.rect()))
            painter.restore()
        painter.save()
        painter.resetTransform()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(255, 255, 255, 210), 1))
        painter.drawLine(split, 0, split, height)
        painter.setBrush(QColor(20, 20, 20, 190))
        painter.drawEllipse(QRectF(split - 11, height / 2 - 11, 22, 22))
        # Две встречные стрелки читаются как «тяни в любую сторону», а одна
        # полоска на кружке была похожа на кнопку свёртывания.
        painter.setPen(QPen(QColor(255, 255, 255, 230), 2))
        middle = round(height / 2)
        for side in (-1, 1):
            tip = split + side * 7
            painter.drawLine(tip, middle, tip - side * 4, middle)
            painter.drawLine(tip, middle, tip - side * 3, middle - 3)
            painter.drawLine(tip, middle, tip - side * 3, middle + 3)
        painter.restore()


class BatchRetouchDialog(QDialog):
    """Отдельное окно ретуши; UI не импортирует и не хранит ONNX-модели.

    Предпросмотр обслуживает один дочерний процесс, живущий вместе с окном: он
    держит распакованный кадр и маски кожи, поэтому движение ползунка стоит
    только цветовых этапов. Процесс завершается при закрытии окна и на время
    пакета, освобождая ONNX-сессии и их нативную память.
    """

    def __init__(self, paths: list[Path], current: Path, settings: QSettings, selected: list[Path] | None = None, parent=None) -> None:
        super().__init__(parent)
        self._paths = paths
        # По выделению работает только пакет: листать и смотреть предпросмотр
        # полезно по всему списку, даже когда обработать надо пару кадров.
        chosen = set(selected or ())
        self._selected = [path for path in paths if path in chosen]
        self._index = paths.index(current) if current in paths else 0
        self._settings = settings
        self._preview_process: QProcess | None = None
        self._batch_process: QProcess | None = None
        self._streams = {"preview": b"", "batch": b""}
        self._pending_previews = 0
        self._batch_running = False
        # Колбэки QProcess приходят и после удаления виджетов окна, поэтому
        # закрытие сначала помечается флагом, а потом гасит процессы.
        self._closed = False
        self._batch_entry: UtilityJob | None = None
        self._batch_control: CallbackJobControl | None = None
        self._batch_paused_at: float | None = None
        self._batch_paused_total = 0.0
        # Итог пакета берётся из события воркера, а не из кода выхода процесса.
        self._batch_result: tuple[int, int, int] | None = None
        self._batch_errors: list[str] = []
        self._sliders: list[QSlider] = []
        # Вкладки «Мужчины»/«Женщины»: изменённый ползунок становится
        # переопределением этапа, нетронутый наследует «Все лица».
        self._gender_sliders: dict[str, dict[str, QSlider]] = {}
        self._gender_labels: dict[str, dict[str, QLabel]] = {}
        self._gender_overridden: dict[str, dict[str, bool]] = {}
        self._before_preview = QPixmap()
        self._after_preview = QPixmap()
        self._batch_started_at = 0.0
        self._source_size: tuple[int, int] | None = None
        self._loaded_region = QRectF()
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(_PREVIEW_DELAY)
        self._preview_timer.timeout.connect(self._start_preview)
        self._region_timer = QTimer(self)
        self._region_timer.setSingleShot(True)
        self._region_timer.setInterval(180)
        self._region_timer.timeout.connect(self._queue_preview)

        self.setObjectName("batchRetouchDialog")
        self.setWindowTitle(_("Пакетная ретушь"))
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowMaximizeButtonHint | Qt.WindowType.WindowCloseButtonHint)
        self.resize(1500, 940)
        self._build_ui()
        self._update_navigation()
        QTimer.singleShot(0, self._queue_preview)

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(16)
        root.addWidget(self._build_panel())
        root.addWidget(self._build_preview(), 1)

    def _build_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("batchRetouchPanel")
        panel.setFixedWidth(330)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        title = QLabel(_("Пакетная ретушь"))
        title.setObjectName("batchRenameTitle")
        layout.addWidget(title)

        # Блоки настроек живут в прокрутке: их становится больше, а папка
        # результата и кнопка запуска обязаны оставаться видны на любом экране.
        stages = QWidget()
        stages.setObjectName("batchRetouchStages")
        inner = QVBoxLayout(stages)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(10)
        scroll = QScrollArea()
        scroll.setObjectName("batchRetouchScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(stages)
        layout.addWidget(scroll, 1)

        # Панель разбита на блоки: кожа → одежда → очистка фона → цвет →
        # эффекты → LUT → зерно. Вычислительный порядок слоёв остаётся как в
        # Arams (Clean Backdrop → Heal → Fabric), но визуально очистка фона
        # стоит ниже одежды по решению владельца.
        skin = self._group(inner, _("РЕТУШЬ КОЖИ"))
        self.split_gender = SettingsCheckBox(_("Разделять по полу"))
        self.split_gender.setObjectName("batchResizeOption")
        self.split_gender.setChecked(self._settings.value("retouch/split_gender", False, bool))
        skin.addWidget(self.split_gender)
        self.gender_tabs = GenderTabs()
        all_page, all_layout = self._gender_page()
        self.tone = self._slider(all_layout, _("Выравнивание тона"), "retouch/tone_strength", 50)
        self.matte = self._slider(all_layout, _("Матирование"), "retouch/matte_strength", 0)
        self.dodge = self._slider(all_layout, _("Dodge & Burn"), "retouch/dodge_burn", 0)
        # Отдельный выключатель «Дефектов кожи» (Heal) не нужен:
        # ноль на ползунке и есть выключенный этап, воркер тогда его не запускает.
        self.heal_strength = self._slider(all_layout, _("Дефекты кожи"), "retouch/heal_strength", 100)
        self.gender_tabs.addTab(all_page, "users", _("Все лица"))
        self._build_gender_tabs((
            ("tone_strength", _("Выравнивание тона"), self.tone),
            ("matte_strength", _("Матирование"), self.matte),
            ("dodge_burn", _("Dodge & Burn"), self.dodge),
            ("heal_strength", _("Дефекты кожи"), self.heal_strength),
        ))
        skin.addWidget(self.gender_tabs)
        self.split_gender.toggled.connect(self._split_gender_toggled)
        self._set_split_gender_visible(self.split_gender.isChecked())

        fabric = self._group(inner, _("Разгладить одежду"))
        self.fabric_strength = self._slider(fabric, _("Сила"), "retouch/fabric_strength", 0)

        clean = self._group(inner, _("ОЧИСТКА ФОНА"))
        self.clean_strength = self._slider(clean, _("Сила"), "retouch/clean_strength", 0)
        self.clean_scale = self._combo(
            clean, _("Размер загрязнений"), "retouch/clean_scale", "large",
            (
                ("large", _("Крупные загрязнения")),
                ("medium", _("Средние загрязнения")),
                ("small", _("Мелкие загрязнения")),
            ),
        )

        colour = self._group(inner, _("ЦВЕТ"))
        self.brightness = self._slider(colour, _("Яркость"), "retouch/brightness", 0, minimum=-100)
        self.contrast = self._slider(colour, _("Контраст"), "retouch/contrast", 0, minimum=-100)
        self.saturation = self._slider(colour, _("Насыщенность"), "retouch/saturation", 0, minimum=-100)

        light = self._group(inner, _("ЭФФЕКТЫ"))
        self.glow = self._slider(light, _("Свечение"), "retouch/glow", 0)
        self.halation = self._slider(light, _("Ореол"), "retouch/halation", 0)
        self.flares = self._slider(light, _("Блики"), "retouch/flares", 0)

        table = self._group(inner, "LUT")
        self._build_lut_selector(table)
        self.lut_strength = self._slider(table, _("Сила"), "retouch/lut_strength", 100)
        self.lut_strength.setEnabled(self._lut_choice() != "")

        grain = self._group(inner, _("ЗЕРНО"))
        self.grain_amount = self._slider(grain, _("Количество"), "retouch/grain_amount", 0)
        self.grain_size = self._slider(grain, _("Размер"), "retouch/grain_size", 25)
        self.grain_roughness = self._slider(grain, _("Шероховатость"), "retouch/grain_roughness", 50)
        self.grain_film = SettingsCheckBox(_("Плёнка"))
        self.grain_film.setObjectName("batchResizeOption")
        self.grain_film.setChecked(self._settings.value("retouch/grain_film", False, bool))
        self.grain_film.toggled.connect(lambda checked: self._settings.setValue("retouch/grain_film", checked))
        self.grain_film.toggled.connect(self._queue_exact_preview)
        grain.addWidget(self.grain_film)
        inner.addStretch(1)

        destination = QLabel(_("СОХРАНИТЬ В ПАПКУ"))
        destination.setObjectName("batchRetouchSectionLabel")
        layout.addWidget(destination)
        # Нижний блок (папка, статус, прогресс, кнопки) собирается в отдельный
        # компактный столбец: поле папки и кнопки стоят почти вплотную, без
        # пустого места под скрытым статусом.
        footer = QVBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(5)
        output_row = QHBoxLayout()
        output_row.setSpacing(8)
        self.output = QLineEdit(str(self._paths[0].parent / "retouched"))
        self.output.setObjectName("batchRetouchOutput")
        self.output.setReadOnly(True)
        self.output.setCursorPosition(0)
        # Поле и кнопка стоят в одну линию, а разные рамки и отступы стиля
        # легко дают разную высоту — задаём её явно для обоих.
        self.output.setFixedHeight(_FIELD_HEIGHT)
        output_row.addWidget(self.output, 1)
        browse = QToolButton()
        browse.setObjectName("batchRetouchBrowse")
        browse.setFixedSize(_FIELD_HEIGHT + 8, _FIELD_HEIGHT)
        browse.setIcon(_fomantic_icon("folder", 16))
        browse.setToolTip(_("Выбрать папку"))
        browse.clicked.connect(self._choose_output)
        output_row.addWidget(browse)
        footer.addLayout(output_row)

        self.status = QLabel()
        self.status.setObjectName("batchResizeStatus")
        self.status.setWordWrap(True)
        self.status.hide()
        footer.addWidget(self.status)
        self.progress = BatchProgressBar()
        self.progress.pauseToggled.connect(self._set_batch_paused)
        self.progress.stopRequested.connect(self._ask_stop_batch)
        footer.addWidget(self.progress)
        self.batch = ScopeButtons(_("Обработать"), len(self._paths), len(self._selected), "batchResize", icon="magic", vertical=True)
        self.batch.startRequested.connect(self._start_batch)
        footer.addWidget(self.batch)
        close = QPushButton(_("Закрыть").upper())
        close.setObjectName("batchResizeSecondaryButton")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        layout.addLayout(footer)
        return panel

    def _set_status(self, text: str, *, tooltip: str | None = None) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))
        if tooltip is not None:
            self.status.setToolTip(tooltip)

    def _build_preview(self) -> QWidget:
        area = QWidget()
        layout = QVBoxLayout(area)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.preview = RetouchPreviewView()
        self.preview.visibleRegionChanged.connect(self._schedule_visible_region)
        layout.addWidget(self.preview, 1)

        # Навигация и масштаб живут поверх снимка: подпись с номером кадра не
        # нужна, а кнопки снаружи только отбирали высоту у самого фото.
        # Родитель — сам QGraphicsView, а не viewport: при 100 % QGraphicsView
        # прокручивает содержимое viewport и уводит дочерние виджеты viewport
        # за край окна вместе с ним, поэтому плашка исчезала.
        overlay = QFrame(self.preview)
        overlay.setObjectName("batchRetouchOverlay")
        self._preview_overlay = overlay
        overlay_row = QHBoxLayout(overlay)
        overlay_row.setContentsMargins(6, 6, 6, 6)
        overlay_row.setSpacing(6)
        self.previous = self._overlay_button("chevron-left", _("Предыдущая"))
        self.previous.clicked.connect(lambda: self._move(-1))
        self.next = self._overlay_button("chevron-right", _("Следующая"))
        self.next.clicked.connect(lambda: self._move(1))
        # Одна кнопка-переключатель: во вписанном виде показывает зум-плюс
        # (открыть 100 %), в 100 % — зум-минус (вернуть вписанный вид).
        self.zoom_button = self._overlay_button("zoom", _("Пиксель в пиксель"))
        self.zoom_button.clicked.connect(lambda: self._set_preview_mode(not self._fit))
        for button in (self.previous, self.next, self.zoom_button):
            overlay_row.addWidget(button)
        overlay.adjustSize()
        overlay.move(self.preview.viewport().pos() + QPoint(12, 12))
        overlay.raise_()
        self._fit = True
        self.preview.setToolTip(_("Шторка сравнения: слева оригинал, справа результат"))
        return area

    @staticmethod
    def _overlay_button(icon: str, hint: str) -> QToolButton:
        button = QToolButton()
        button.setObjectName("batchRetouchOverlayButton")
        button.setIcon(_fomantic_icon(icon, 20))
        button.setIconSize(QSize(20, 20))
        button.setFixedSize(28, 28)
        button.setToolTip(hint)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    def _group(self, layout: QVBoxLayout, title: str) -> QVBoxLayout:
        """Добавляет блок настроек и отдаёт его внутреннюю раскладку."""
        group = QFrame()
        group.setObjectName("batchRetouchGroup")
        inner = QVBoxLayout(group)
        inner.setContentsMargins(12, 10, 12, 12)
        inner.setSpacing(8)
        caption = QLabel(title)
        caption.setObjectName("batchRetouchSectionLabel")
        inner.addWidget(caption)
        layout.addWidget(group)
        return inner

    @staticmethod
    def _gender_page() -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        page.setObjectName("batchRetouchGenderPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        return page, layout

    def _build_gender_tabs(self, stages) -> None:
        """Создаёт вкладки «Мужчины»/«Женщины» и наследование от «Все лица».

        В ``QSettings`` пишутся только реально изменённые ползунки пола. Пока
        ключа нет, вкладка показывает и повторяет значение «Все лица»; первое
        движение по ползунку закрепляет собственное значение за этим полом.
        """
        for gender, title in (("male", _("Мужчины")), ("female", _("Женщины"))):
            page, layout = self._gender_page()
            self.gender_tabs.addTab(page, gender, title)
            self._gender_sliders[gender] = {}
            self._gender_labels[gender] = {}
            self._gender_overridden[gender] = {}
            for stage, label, base_slider in stages:
                setting_key = f"retouch/gender/{gender}/{stage}"
                slider, value_label = self._slider_row(layout, label)
                raw = self._settings.value(setting_key, None)
                overridden = raw is not None
                try:
                    initial = int(raw) if overridden else base_slider.value()
                except (TypeError, ValueError):
                    initial = base_slider.value()
                    overridden = False
                slider.blockSignals(True)
                slider.setValue(initial)
                slider.blockSignals(False)
                value_label.setText(f"{initial} %")
                self._gender_sliders[gender][stage] = slider
                self._gender_labels[gender][stage] = value_label
                self._gender_overridden[gender][stage] = overridden
                slider.valueChanged.connect(
                    lambda number, g=gender, s=stage, k=setting_key:
                    self._gender_slider_changed(g, s, k, number)
                )
        for stage, _label, base_slider in stages:
            base_slider.valueChanged.connect(
                lambda number, s=stage: self._base_skin_changed(s, number)
            )

    def _gender_slider_changed(self, gender: str, stage: str, key: str, value: int) -> None:
        self._gender_overridden[gender][stage] = True
        self._settings.setValue(key, value)

    def _base_skin_changed(self, stage: str, value: int) -> None:
        for gender in ("male", "female"):
            if self._gender_overridden[gender][stage]:
                continue
            slider = self._gender_sliders[gender][stage]
            if slider.value() == value:
                continue
            slider.blockSignals(True)
            slider.setValue(value)
            slider.blockSignals(False)
            self._gender_labels[gender][stage].setText(f"{value} %")

    def _set_split_gender_visible(self, visible: bool) -> None:
        self.gender_tabs.tabBar().setVisible(visible)
        if not visible:
            self.gender_tabs.setCurrentIndex(0)

    def _split_gender_toggled(self, checked: bool) -> None:
        self._settings.setValue("retouch/split_gender", checked)
        self._set_split_gender_visible(checked)
        self._queue_exact_preview()

    def _slider_row(self, layout: QVBoxLayout, label: str, minimum: int = 0) -> tuple[QSlider, QLabel]:
        row = QHBoxLayout()
        row.setSpacing(6)
        caption = QLabel(label)
        caption.setObjectName("batchRetouchSliderLabel")
        row.addWidget(caption, 1)
        value = QLabel()
        value.setObjectName("batchRetouchSliderValue")
        value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(value)
        layout.addLayout(row)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName("batchRetouchSlider")
        slider.setRange(minimum, 100)
        sign = "+" if minimum < 0 else ""
        slider.valueChanged.connect(lambda number, text=value: text.setText(f"{number:{sign}} %"))
        slider.valueChanged.connect(lambda _number: self._queue_preview())
        slider.sliderReleased.connect(self._queue_exact_preview)
        layout.addWidget(slider)
        self._sliders.append(slider)
        return slider, value

    def _slider(self, layout: QVBoxLayout, label: str, key: str, default: int, minimum: int = 0) -> QSlider:
        slider, _value = self._slider_row(layout, label, minimum)
        slider.valueChanged.connect(lambda number, name=key: self._settings.setValue(name, number))
        slider.setValue(self._settings.value(key, default, int))
        return slider

    def _combo(
        self,
        layout: QVBoxLayout,
        label: str | None,
        key: str,
        default: str,
        items,
    ) -> QComboBox:
        combo = RetouchComboBox()
        combo.setObjectName("batchRetouchCombo")
        # Длинные варианты не должны распирать узкую панель: ширина списка
        # ограничена минимальным числом символов, а сам он занимает всю строку.
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        combo.setMinimumWidth(0)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(6)
        for value, text in items:
            combo.addItem(text, value)
        stored = self._settings.value(key, default, str)
        index = combo.findData(stored)
        combo.setCurrentIndex(index if index >= 0 else 0)
        if label is not None:
            caption = QLabel(label)
            caption.setObjectName("batchRetouchSliderLabel")
            layout.addWidget(caption)
        layout.addWidget(combo)
        combo.currentIndexChanged.connect(
            lambda _index, name=key, widget=combo: self._combo_changed(name, widget)
        )
        return combo

    def _combo_changed(self, key: str, combo: QComboBox) -> None:
        self._settings.setValue(key, combo.currentData())
        self._queue_exact_preview()

    def _options(self) -> dict:
        values = {
            "clean_strength": self.clean_strength.value() / 100,
            "clean_scale": self.clean_scale.currentData(),
            # Automask и MaskNotSkin всегда включены; у Fabric масштаб всегда Auto.
            "clean_automask": True,
            "clean_mask_not_skin": True,
            "fabric_strength": self.fabric_strength.value() / 100,
            "fabric_scale": "auto",
            "fabric_mask_not_skin": True,
            "tone_strength": self.tone.value() / 100,
            "matte_strength": self.matte.value() / 100,
            "dodge_burn": self.dodge.value() / 100,
            "heal_strength": self.heal_strength.value() / 100,
            "brightness": self.brightness.value() / 100,
            "contrast": self.contrast.value() / 100,
            "saturation": self.saturation.value() / 100,
            "glow": self.glow.value() / 100,
            "halation": self.halation.value() / 100,
            "flares": self.flares.value() / 100,
            "grain_amount": self.grain_amount.value() / 100,
            "grain_size": self.grain_size.value() / 100,
            "grain_roughness": self.grain_roughness.value() / 100,
            "grain_film": self.grain_film.isChecked(),
            "lut_path": self._lut_path(),
            "lut_strength": self.lut_strength.value() / 100,
        }
        split_gender = self.split_gender.isChecked()
        values["split_gender"] = split_gender
        if split_gender:
            for gender in ("male", "female"):
                overrides = {
                    stage: self._gender_sliders[gender][stage].value() / 100
                    for stage in ("tone_strength", "matte_strength", "dodge_burn", "heal_strength")
                    if self._gender_overridden[gender][stage]
                }
                values[f"{gender}_overrides"] = overrides
        return values

    def _set_preview_mode(self, fit: bool) -> None:
        self._fit = fit
        self.zoom_button.setIcon(_fomantic_icon("zoom" if fit else "zoom-out", 20))
        self.zoom_button.setToolTip(_("Пиксель в пиксель") if fit else _("Вписать в окно"))
        self.preview.set_fit_mode(fit)
        if not fit and self._source_size is not None:
            self.preview.set_full_canvas(self._source_size)
        self._loaded_region = QRectF()
        self._queue_preview()

    def _schedule_visible_region(self) -> None:
        if not self._fit and not self._batch_running:
            visible = self.preview.visible_scene_rect()
            if self._loaded_region.isNull() or not self._loaded_region.contains(visible):
                self._region_timer.start()

    def _move(self, delta: int) -> None:
        self._index = max(0, min(len(self._paths) - 1, self._index + delta))
        self._update_navigation()
        self._queue_preview()

    def _update_navigation(self) -> None:
        self.previous.setEnabled(self._index > 0)
        self.next.setEnabled(self._index < len(self._paths) - 1)

    @staticmethod
    def _lut_folder_item(title: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem([title])
        item.setIcon(0, _fomantic_icon("folder", 14))
        item.setData(0, _LUT_ROLE_KIND, "folder")
        # Папка только раскрывается/сворачивается: выбор таблицы она не меняет.
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        return item

    def _build_lut_selector(self, layout: QVBoxLayout) -> None:
        """Дерево LUT как в Fotokor: папки встроенных и пользовательских таблиц."""
        self.lut_tree = QTreeWidget()
        self.lut_tree.setObjectName("batchRetouchLutTree")
        self.lut_tree.setColumnCount(1)
        self.lut_tree.setHeaderHidden(True)
        self.lut_tree.setRootIsDecorated(True)
        self.lut_tree.setIndentation(14)
        self.lut_tree.setUniformRowHeights(True)
        self.lut_tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.lut_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.lut_tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.lut_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.lut_tree.setFixedHeight(210)
        # Дерево не должно распирать панель по ширине длинными названиями плёнок.
        self.lut_tree.setMinimumWidth(0)
        self.lut_tree.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._lut_syncing = False
        self._lut_items: dict[str, QTreeWidgetItem] = {}

        none_item = QTreeWidgetItem([_("Без LUT")])
        none_item.setIcon(0, _fomantic_icon("ban", 14))
        none_item.setData(0, _LUT_ROLE_KEY, "")
        none_item.setData(0, _LUT_ROLE_KIND, "lut")
        self.lut_tree.addTopLevelItem(none_item)
        self._lut_items[""] = none_item

        builtin_root = self._lut_folder_item(_("Встроенные луты"))
        self.lut_tree.addTopLevelItem(builtin_root)
        entries = lut_library.builtin_luts()
        for category in lut_library.CATEGORY_ORDER:
            folder = self._lut_folder_item(lut_library.category_label(category))
            builtin_root.addChild(folder)
            for cat, name, _path in entries:
                if cat != category:
                    continue
                key = lut_library.builtin_choice(category, name)
                leaf = QTreeWidgetItem([name])
                leaf.setIcon(0, _fomantic_icon("images", 14))
                leaf.setToolTip(0, name)
                leaf.setData(0, _LUT_ROLE_KEY, key)
                leaf.setData(0, _LUT_ROLE_KIND, "lut")
                folder.addChild(leaf)
                self._lut_items[key] = leaf

        choice = self._settings.value("retouch/lut_choice", "", str)
        if not self._settings.contains("retouch/lut_choice"):
            # Старые настройки хранили только флажок и путь к своему файлу.
            legacy = self._settings.value("retouch/lut_path", "", str)
            if legacy and self._settings.value("retouch/lut_enabled", False, bool):
                choice = lut_library.custom_choice(legacy)
            else:
                choice = ""
        self._custom_lut_path = ""
        if choice.startswith("custom:"):
            self._custom_lut_path = choice[len("custom:"):]

        self._custom_folder = self._lut_folder_item(_("Пользовательские луты"))
        self.lut_tree.addTopLevelItem(self._custom_folder)
        browse = QTreeWidgetItem([_("Выбрать файл .cube…")])
        browse.setIcon(0, _fomantic_icon("file", 14))
        browse.setData(0, _LUT_ROLE_KEY, "browse")
        browse.setData(0, _LUT_ROLE_KIND, "browse")
        self._custom_folder.addChild(browse)
        if self._custom_lut_path:
            self._add_custom_lut_item(self._custom_lut_path)
        self.lut_tree.expandAll()

        selected = self._lut_items.get(choice)
        if selected is None:
            choice = ""
        if self._settings.value("retouch/lut_choice", "", str) != choice:
            self._settings.setValue("retouch/lut_choice", choice)
        self._current_lut_choice = choice
        self._set_lut_current_item(choice)
        self.lut_tree.currentItemChanged.connect(self._lut_current_changed)
        self.lut_tree.itemClicked.connect(self._lut_item_clicked)
        layout.addWidget(self.lut_tree)

    def _add_custom_lut_item(self, path: str) -> QTreeWidgetItem:
        key = lut_library.custom_choice(path)
        existing = self._lut_items.get(key)
        if existing is not None:
            return existing
        leaf = QTreeWidgetItem([Path(path).name])
        leaf.setIcon(0, _fomantic_icon("file", 14))
        leaf.setToolTip(0, path)
        leaf.setData(0, _LUT_ROLE_KEY, key)
        leaf.setData(0, _LUT_ROLE_KIND, "lut")
        browse_index = 0
        for index in range(self._custom_folder.childCount()):
            if self._custom_folder.child(index).data(0, _LUT_ROLE_KIND) == "browse":
                browse_index = index
                break
        self._custom_folder.insertChild(browse_index, leaf)
        self._lut_items[key] = leaf
        return leaf

    def _set_lut_current_item(self, choice: str, *, scroll: bool = True) -> None:
        item = self._lut_items.get(choice) or self._lut_items[""]
        self._lut_syncing = True
        try:
            self.lut_tree.setCurrentItem(item)
            if scroll:
                self.lut_tree.scrollToItem(item)
        finally:
            self._lut_syncing = False

    def _apply_lut_choice(self, choice: str) -> None:
        self._current_lut_choice = choice
        self._settings.setValue("retouch/lut_choice", choice)
        self._settings.setValue("retouch/lut_enabled", choice != "")
        self.lut_strength.setEnabled(choice != "")
        self._queue_exact_preview()

    def _lut_current_changed(self, current: QTreeWidgetItem | None, _previous) -> None:
        if self._lut_syncing or current is None:
            return
        kind = current.data(0, _LUT_ROLE_KIND)
        if kind == "folder":
            return
        if kind == "browse":
            self._choose_custom_lut()
            return
        key = current.data(0, _LUT_ROLE_KEY)
        self._apply_lut_choice(key if isinstance(key, str) else "")

    def _lut_item_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        if item.data(0, _LUT_ROLE_KIND) == "folder":
            item.setExpanded(not item.isExpanded())
            self._set_lut_current_item(self._current_lut_choice, scroll=False)

    def _choose_custom_lut(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self,
            _("Выбрать таблицу .cube"),
            str(Path(self._custom_lut_path).parent) if self._custom_lut_path else "",
            _("Таблицы LUT (*.cube)"),
        )
        if not path:
            self._set_lut_current_item(self._current_lut_choice, scroll=False)
            return
        self._custom_lut_path = path
        self._settings.setValue("retouch/lut_path", path)
        self._add_custom_lut_item(path)
        self._custom_folder.setExpanded(True)
        choice = lut_library.custom_choice(path)
        self._set_lut_current_item(choice)
        self._apply_lut_choice(choice)

    def _lut_choice(self) -> str:
        return getattr(self, "_current_lut_choice", "")

    def _lut_path(self) -> str:
        return lut_library.resolve_choice(self._lut_choice())

    def _choose_output(self) -> None:
        path = QFileDialog.getExistingDirectory(self, _("Папка результата"), self.output.text())
        if path:
            self.output.setText(path)
            self.output.setCursorPosition(0)

    def _queue_preview(self) -> None:
        if not self._closed and not self._batch_running:
            self._preview_timer.start(_PREVIEW_DELAY)

    def _queue_exact_preview(self) -> None:
        # Отпущенный ползунок и выбор файла — законченное действие: ждать
        # задержку дребезга нечего. Интервал задаётся явно, иначе короткий
        # запуск остался бы интервалом таймера и для следующих запросов.
        if not self._closed and not self._batch_running:
            self._preview_timer.start(1)

    def _start_preview(self) -> None:
        if self._closed or self._batch_running:
            return
        if any(slider.isSliderDown() for slider in self._sliders):
            # Пока палец на ползунке, воркеру ничего не отдаём: расчёт
            # всё равно устареет к следующему движению, а отпускание
            # само запросит точный вариант.
            return
        region = None
        if not self._fit and self._source_size is not None:
            visible = self.preview.visible_scene_rect()
            margin = 96
            width, height = self._source_size
            if width > 0 and height > 0:
                x = min(max(0, round(visible.left()) - margin), width - 1)
                y = min(max(0, round(visible.top()) - margin), height - 1)
                right = max(x + 1, min(width, round(visible.right()) + margin))
                bottom = max(y + 1, min(height, round(visible.bottom()) + margin))
                region = (x, y, right - x, bottom - y)
        max_side = None if region is not None else max(1080, max(self.preview.viewport().width(), self.preview.viewport().height()) * 2)
        self._set_status("")
        self.preview.set_loading(True)
        task = {"source": str(self._paths[self._index]), "max_side": max_side}
        if region is not None:
            task["region"] = region
        self._pending_previews += 1
        self._send(self._ensure_preview_process(), {"settings": self._options(), "tasks": [task], "preview": True})

    def _ensure_preview_process(self) -> QProcess:
        """Держит один процесс предпросмотра: он кэширует кадр и маски кожи."""
        if self._preview_process is not None:
            return self._preview_process
        process = self._start_worker(preview=True)
        self._preview_process = process
        return process

    def _start_batch(self, selected_only: bool = False) -> None:
        output_text = self.output.text().strip()
        if not output_text:
            self._set_status(_("Укажите папку результата."))
            return
        sources = self._selected if selected_only else self._paths
        if not sources:
            return
        output = Path(output_text).expanduser()
        self._batch_running = True
        self._batch_started_at = monotonic()
        self._batch_paused_at = None
        self._batch_paused_total = 0.0
        self._batch_result = None
        self._batch_errors = []
        self.batch.setEnabled(False)
        self.progress.start(len(sources), _("Подготовка…"))
        self._set_status(_("Запущена пакетная ретушь…"))
        # Если предпросмотр уже загрузил модели, пакет переиспользует его
        # процесс: воркер отпустит кэш кадра и маски, но не будет заново
        # импортировать ONNX Runtime и создавать сессии моделей. Новый процесс
        # запускается только когда живого предпросмотра нет.
        reused = self._take_preview_worker()
        if reused is not None:
            self._batch_process = reused
        else:
            self._stop_preview_process()
            self._batch_process = self._start_worker(preview=False)
        self.preview.set_loading(False)
        self._batch_control = CallbackJobControl(
            lambda: self._command("pause"),
            lambda: self._command("resume"),
            lambda: self._command("stop"),
        )
        hub = utility_progress_hub()
        self._batch_entry = hub.register(_("Пакетная ретушь"), self._batch_control)
        hub.update(self._batch_entry, 0, len(sources))
        # Канал записи остаётся открытым: по нему воркер получает паузу и
        # остановку, а завершается он всё равно сам после последнего кадра.
        self._send(self._batch_process, {"settings": self._options(), "tasks": self._batch_tasks(output, sources), "preview": False})

    def _batch_tasks(self, output: Path, sources: list[Path]) -> list[dict]:
        """Подбирает новые JPEG-имена, не затирая RAW+JPEG-пары и старый экспорт."""
        used: set[str] = set()
        tasks = []
        for source in sources:
            candidate = output / f"{source.stem}.jpg"
            if candidate.name.casefold() in used or candidate.exists():
                candidate = output / f"{source.stem}_{source.suffix.lstrip('.').lower()}.jpg"
            number = 2
            while candidate.name.casefold() in used or candidate.exists():
                candidate = output / f"{source.stem}_{source.suffix.lstrip('.').lower()}_{number}.jpg"
                number += 1
            used.add(candidate.name.casefold())
            tasks.append({"source": str(source), "target": str(candidate), "max_side": None})
        return tasks

    def _take_preview_worker(self) -> QProcess | None:
        """Передаёт живой процесс предпросмотра пакету без перезапуска.

        Подписки процесса предпросмотра определяют режим в момент сигнала по
        `_batch_process is process`, поэтому после передачи их события
        разбираются уже как пакетные. Буферы stdout и счётчик ответов
        предпросмотра очищаются, чтобы не смешать их с протоколом пакета.
        """
        process = self._preview_process
        if process is None or process.state() == QProcess.ProcessState.NotRunning:
            return None
        self._preview_process = None
        self._pending_previews = 0
        self._streams["preview"] = b""
        self._streams["batch"] = b""
        # Свойство переживает сброс _batch_process в _finished, поэтому поздние
        # события stdout уже завершившегося пакетного процесса не примутся за
        # события предпросмотра.
        process.setProperty("retouchBatch", True)
        return process

    def _start_worker(self, *, preview: bool) -> QProcess:
        process = QProcess(self)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        # Один и тот же процесс может стать пакетным (см. _take_preview_worker),
        # поэтому режим определяется по свойству в момент сигнала.
        process.setProperty("retouchBatch", not preview)
        process.readyReadStandardOutput.connect(
            lambda p=process: self._read_events(p, not bool(p.property("retouchBatch")))
        )
        process.finished.connect(
            lambda _code, _status, p=process: self._finished(p, not bool(p.property("retouchBatch")))
        )
        process.errorOccurred.connect(lambda _error, p=process: self._worker_start_error(p))
        if getattr(sys, "frozen", False):
            process.start(sys.executable, ["--retouch-worker", "--stdin"])
        else:
            process.start(sys.executable, ["-m", "rawww.retouch_worker", "--stdin"])
        return process

    @staticmethod
    def _send(process: QProcess, job: dict, *, last: bool = False) -> None:
        """Передаёт задачу строкой JSON: воркер читает поток задач по одной."""
        process.write(json.dumps(job, ensure_ascii=False).encode("utf-8") + b"\n")
        if last:
            process.closeWriteChannel()

    @staticmethod
    def _detach(process: QProcess) -> None:
        """Снимает подписки перед завершением процесса.

        Сигнал «процесс завершён» приходит и после того, как Qt удалил виджеты
        окна, а обработчик тогда падает на уже мёртвом ``QLabel``.
        """
        for signal in (process.readyReadStandardOutput, process.finished, process.errorOccurred):
            try:
                signal.disconnect()
            except RuntimeError:
                pass

    def _stop_preview_process(self) -> None:
        process, self._preview_process = self._preview_process, None
        self._pending_previews = 0
        self._streams["preview"] = b""
        if process is not None:
            self._detach(process)
            process.closeWriteChannel()
            if not process.waitForFinished(1500):
                process.kill()
                process.waitForFinished(1000)

    def _worker_start_error(self, process: QProcess) -> None:
        if self._closed:
            return
        if process is self._preview_process:
            self._preview_process = None
            self._pending_previews = 0
            self.preview.set_loading(False)
        if process is self._preview_process or process is self._batch_process:
            self._set_status(_("Не удалось запустить воркер ретуши."))

    def _read_events(self, process: QProcess, preview: bool) -> None:
        if self._closed:
            return
        # Кадр предпросмотра — это сотни килобайт base64, и труба отдаёт его
        # кусками: собираем буфер и разбираем только целые строки.
        key = "preview" if preview else "batch"
        buffer = self._streams[key] + bytes(process.readAllStandardOutput())
        lines = buffer.split(b"\n")
        self._streams[key] = lines.pop()
        for raw in lines:
            try:
                event = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            kind = event.get("event")
            if kind == "progress" and not preview:
                self._show_progress(event)
            elif kind == "stopped" and not preview:
                self._set_status(_("Пакетная ретушь остановлена."))
            elif kind == "completed" and not preview:
                self._batch_result = (
                    int(event.get("done", 0)),
                    int(event.get("total", 0)),
                    int(event.get("failed", 0)),
                )
            elif kind == "error":
                message = str(event.get("message", ""))
                if not preview:
                    self._batch_errors.append(message)
                self._set_status(_("Ошибка ретуши: {error}").format(error=message))
            elif kind == "preview" and preview:
                self._show_preview(event)
            elif kind == "finished" and preview:
                self._pending_previews = max(0, self._pending_previews - 1)
                if not self._pending_previews:
                    self._preview_done()

    def _command(self, command: str) -> None:
        """Отправляет воркеру команду управления пакетом без новых задач."""
        process = self._batch_process
        if process is not None and process.state() != QProcess.ProcessState.NotRunning:
            process.write(json.dumps({"command": command}).encode("utf-8") + b"\n")

    def _set_batch_paused(self, paused: bool) -> None:
        control = self._batch_control
        if control is None:
            return
        control.pause() if paused else control.resume()
        # Пауза не должна участвовать в оценке времени: иначе после перерыва
        # на обед оставшееся время выглядит катастрофическим.
        if paused:
            self._batch_paused_at = monotonic()
        elif self._batch_paused_at is not None:
            self._batch_paused_total += monotonic() - self._batch_paused_at
            self._batch_paused_at = None
        self._set_status(_("Пауза.") if paused else _("Пакетная ретушь продолжается…"))
        utility_progress_hub().notify_changed()

    def _ask_stop_batch(self) -> bool:
        """Спрашивает подтверждение и просит воркер закончить на границе кадра."""
        if not self._batch_running:
            return True
        if not ask_stop_running_operation(
            self,
            _("Пакетная ретушь"),
            _("Ретушь ещё выполняется. Остановить её?"),
        ):
            return False
        if self._batch_control is not None:
            self._batch_control.stop()
        self.progress.set_stopping()
        self._set_status(_("Останавливаю после текущего кадра…"))
        utility_progress_hub().notify_changed()
        return True

    def _show_progress(self, event: dict) -> None:
        done, total = int(event["done"]), int(event["total"])
        if self._batch_entry is not None:
            utility_progress_hub().update(self._batch_entry, done, total)
        if not done:
            # По нулю кадров оценивать нечего: честнее сказать о подготовке.
            self.progress.set_progress(0, total, _("Подготовка…"))
            return
        elapsed = max(0.001, monotonic() - self._batch_started_at - self._batch_paused_total)
        suffix = (
            format_remaining_time(elapsed / done * (total - done))
            if done < total
            else _("готово")
        )
        self.progress.set_progress(
            done, total,
            _("Ретушь: {done}/{total}").format(done=done, total=total) + f" · {suffix}",
        )

    def _show_preview(self, event: dict) -> None:
        pixmap = QPixmap()
        try:
            pixmap.loadFromData(base64.b64decode(event["jpeg"]), "JPG")
        except (KeyError, ValueError):
            return
        if pixmap.isNull():
            return
        self._after_preview = pixmap
        if "before" in event:
            # Оригинал воркер присылает один раз на кадр, дальше он не меняется.
            before = QPixmap()
            try:
                before.loadFromData(base64.b64decode(event["before"]), "JPG")
            except ValueError:
                before = QPixmap()
            if not before.isNull():
                self._before_preview = before
        try:
            origin = tuple(int(value) for value in event["origin"])
            full_size = tuple(int(value) for value in event["full_size"])
        except (KeyError, TypeError, ValueError):
            origin, full_size = (0, 0), (pixmap.width(), pixmap.height())
        self._source_size = full_size
        self.preview.show_frame(self._after_preview, self._before_preview, origin, full_size)
        if not self._fit:
            self._loaded_region = QRectF(origin[0], origin[1], pixmap.width(), pixmap.height())
        if event.get("exact") and not self._preview_timer.isActive():
            # Точный кадр пришёл и новых запросов нет: считать ответы дальше
            # незачем, иначе рассинхрон счётчика оставляет спиннер над готовым
            # предпросмотром.
            self._preview_done()

    def _preview_done(self) -> None:
        self._pending_previews = 0
        self.preview.set_loading(False)
        # Успешный предпросмотр не пишет статус: лишняя надпись над кнопками
        # только отнимает место, а ошибку показать нужно.
        if self.preview.has_preview():
            self._set_status("")
        else:
            self._set_status(_("Не удалось подготовить предпросмотр."))

    def _finished(self, process: QProcess, preview: bool) -> None:
        if self._closed:
            return
        if preview:
            if process is self._preview_process:
                self._preview_process = None
                self._pending_previews = 0
                self.preview.set_loading(False)
            return
        if process is not self._batch_process:
            return
        self._batch_process = None
        self._batch_running = False
        stopped = self._batch_control is not None and self._batch_control.stopped
        self._release_batch_entry()
        self.batch.setEnabled(True)
        self.progress.finish()
        if stopped:
            self._set_status(_("Пакетная ретушь остановлена."))
            return
        # Код выхода процесса — плохой судья: нативные библиотеки иногда падают
        # на выгрузке моделей, когда все кадры уже записаны. Поэтому итог берётся
        # из события воркера: ошибкой называется только неполучившийся кадр.
        result = self._batch_result
        good = result is not None and not result[2] and result[0] >= result[1]
        if self._batch_errors:
            self.status.setText(_("Ошибка ретуши: {error}").format(error=self._batch_errors[0]))
            self.status.setToolTip("\n".join(self._batch_errors))
            self.status.setVisible(True)
        else:
            detail = _native_failure_detail(process) if not good else ""
            self.status.setText(
                _("Пакетная ретушь завершена.") if good else
                _("Ошибка ретуши: {error}").format(error=detail) if detail else
                _("Пакетная ретушь завершилась с ошибкой.")
            )
            self.status.setToolTip("")
            self.status.setVisible(True)

    def _release_batch_entry(self) -> None:
        entry, self._batch_entry = self._batch_entry, None
        self._batch_control = None
        if entry is not None:
            utility_progress_hub().finish(entry)

    def _shutdown_workers(self) -> None:
        """Гасит воркеры до удаления виджетов окна.

        Окно закрывают и крестиком, и «Закрыть», и Escape, а Qt удаляет виджеты
        сразу за выходом из ``exec()``. Пока процессы живы, их сигналы приходят
        в уже мёртвые кнопки, поэтому владелец помечается закрытым первым.
        """
        if self._closed:
            return
        self._closed = True
        self._batch_running = False
        self._stop_preview_process()
        if self._batch_process is not None:
            self._detach(self._batch_process)
            # Остановка уже отправлена, осталось дать воркеру дописать кадр
            # в работе; только молчаливый процесс снимается жёстко.
            self._batch_process.closeWriteChannel()
            if not self._batch_process.waitForFinished(15000):
                self._batch_process.kill()
                self._batch_process.waitForFinished(1000)
            self._batch_process = None
        self._release_batch_entry()

    def reject(self) -> None:
        """Закрывает окно только после согласия остановить незаконченный пакет."""
        if self._batch_running and not self._ask_stop_batch():
            return
        self._shutdown_workers()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._batch_running and not self._ask_stop_batch():
            event.ignore()
            return
        self._shutdown_workers()
        super().closeEvent(event)
