## Copyright (c) 2026 Игорь Заломский <igor@zalomskij.ru>
## SPDX-License-Identifier: GPL-3.0-or-later

"""Проверки глобальной очереди файловых операций и её клавиатурного входа."""

from __future__ import annotations

import os
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QWidget

from rawww.app import MainWindow, Workspace
from rawww.dialogs import QuickTransferDialog
from rawww.transfer_queue import (
    TransferEntry,
    TransferManager,
    TransferQueuePanel,
    TransferTask,
    format_transfer_eta,
    format_transfer_size,
)
from rawww.yandex_disk import YandexDiskItem


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


class TransferQueueTests(unittest.TestCase):
    """Проверяет выполнение, резервирование имён и управление панелью."""

    def setUp(self) -> None:
        _app()
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.settings = QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat)
        self.manager = TransferManager(self.settings)

    def tearDown(self) -> None:
        self.manager.shutdown()
        self.temp.cleanup()

    def test_conflict_checkbox_defaults_to_checked_and_remembers_changes(self) -> None:
        parent = QWidget()
        parent.settings = self.settings
        observed = []

        def choose() -> None:
            dialog = QApplication.activeModalWidget()
            observed.append(dialog.checkBox().isChecked())
            dialog.checkBox().setChecked(False)
            dialog.defaultButton().click()

        for _ in range(2):
            QTimer.singleShot(0, choose)
            result = Workspace._resolve_transfer_conflict(parent, Path("source.jpg"), Path("target.jpg"), False)
            self.assertEqual(result, ("rename", False))
        self.assertEqual(observed, [True, False])
        parent.close()

    def test_conflict_action_applies_only_to_current_batch(self) -> None:
        root = Path(self.temp.name)
        source_dir, destination = root / "source", root / "destination"
        source_dir.mkdir()
        destination.mkdir()
        sources = [source_dir / name for name in ("one.jpg", "two.jpg", "three.jpg")]
        for source in sources:
            source.touch()
            (destination / source.name).touch()
        self.settings.setValue("transfers/auto_rename_conflicts", False)
        for resolution in ("skip", "rename", "replace", "cancel"):
            for apply_to_all in (True, False):
                with self.subTest(resolution=resolution, apply_to_all=apply_to_all):
                    manager = Mock()
                    manager.target_reserved.return_value = False
                    host = SimpleNamespace(
                        settings=self.settings, transfer_manager=manager,
                        _resolve_transfer_conflict=Mock(return_value=(resolution, apply_to_all)),
                        _queued_renamed_transfer_target=Workspace._renamed_transfer_target,
                    )
                    for _ in range(2):
                        host._resolve_transfer_conflict.reset_mock()
                        Workspace._enqueue_transfer(host, sources, destination, Qt.DropAction.CopyAction)
                        expected = 1 if apply_to_all or resolution == "cancel" else 3
                        self.assertEqual(host._resolve_transfer_conflict.call_count, expected)
                    if resolution in ("skip", "cancel"):
                        manager.enqueue.assert_not_called()
                    else:
                        entries = manager.enqueue.call_args.args[0]
                        self.assertEqual(len(entries), 3)
                        self.assertTrue(all(entry.replace == (resolution == "replace") for entry in entries))

    def test_stale_external_progress_does_not_rewind_worker_counters(self) -> None:
        task = TransferTask([], Path(), False, external_runner=lambda task, manager: None)
        task.completed_files = 8
        task.total_files = 16
        task.transferred_bytes = 800
        task.total_bytes = 1600
        self.manager.active[task.identifier] = task
        self.manager._apply_progress(task.identifier, 1, 16, 100, 1600, "")
        self.assertEqual(task.completed_files, 8)
        self.assertEqual(task.transferred_bytes, 800)
        self.manager.active.clear()

    def test_copy_uses_atomic_target_and_reports_completion(self) -> None:
        root = Path(self.temp.name)
        source = root / "source.raw"
        destination = root / "destination"
        destination.mkdir()
        payload = b"raw-data" * 256_000
        source.write_bytes(payload)
        target = destination / source.name
        finished = []
        self.manager.taskFinished.connect(finished.append)

        task = TransferTask([TransferEntry(source, target)], destination, False)
        self.manager.active[task.identifier] = task
        self.manager._run_task(task)

        self.assertTrue(finished)
        self.assertEqual(target.read_bytes(), payload)
        self.assertTrue(source.exists())
        self.assertEqual(finished[0].completed_files, 1)
        self.assertEqual(finished[0].transferred_bytes, len(payload))
        self.assertEqual(list(destination.glob(".*.rawww-part-*")), [])

    def test_same_volume_move_keeps_system_rename_fast_path(self) -> None:
        root = Path(self.temp.name)
        source = root / "source.raw"
        source.write_bytes(b"raw-data")
        destination = root / "destination"
        destination.mkdir()
        target = destination / source.name
        finished = []
        self.manager.taskFinished.connect(finished.append)

        with patch("rawww.transfer_queue.TransferManager._copy_file") as copy_file:
            task = TransferTask([TransferEntry(source, target)], destination, True)
            self.manager.active[task.identifier] = task
            self.manager._run_task(task)
            self.assertTrue(finished)

        copy_file.assert_not_called()
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"raw-data")

    def test_external_transfer_uses_shared_byte_progress(self) -> None:
        finished = []
        self.manager.taskFinished.connect(finished.append)

        def runner(task: TransferTask, manager: TransferManager) -> None:
            manager.set_external_total(task, 2, 30)
            manager.advance_external(task, byte_count=10, file_completed=True, name="one.raw")
            manager.advance_external(task, byte_count=20, file_completed=True, name="two.raw")

        task = TransferTask([], Path(), False, title_override="Cloud", external_runner=runner)
        self.manager.active[task.identifier] = task
        self.manager._run_task(task)

        self.assertTrue(finished)
        self.assertEqual(finished[0].completed_files, 2)
        self.assertEqual(finished[0].transferred_bytes, 30)
        self.assertEqual(finished[0].title, "Cloud")

    def test_external_transfer_keeps_affected_local_directory(self) -> None:
        destination = Path(self.temp.name) / "destination"
        with patch.object(self.manager, "_pump"):
            identifier = self.manager.enqueue_external(
                "Cloud",
                lambda _task, _manager: None,
                affected_directories={destination},
            )

        self.assertIsNotNone(identifier)
        task = self.manager._tasks[str(identifier)]
        self.assertEqual(task.affected_directories, {destination})

    def test_cloud_download_copy_does_not_refresh_source_cloud(self) -> None:
        emitted = Mock()
        workspace = SimpleNamespace(
            cloud_account_id="account",
            transfer_manager=self.manager,
            bridge=SimpleNamespace(cloudOperationFinished=SimpleNamespace(emit=emitted)),
            closing=False,
        )
        transfer = Mock()
        destination = Path(self.temp.name) / "destination"
        with patch.object(self.manager, "enqueue_external") as enqueue:
            Workspace._enqueue_cloud_transfer(
                workspace,
                "Cloud copy",
                transfer,
                refresh_cloud=False,
                affected_directories={destination},
            )

        runner = enqueue.call_args.args[1]
        task = TransferTask([], Path(), False)
        runner(task, self.manager)

        transfer.assert_called_once_with(task, self.manager)
        emitted.assert_not_called()
        self.assertEqual(
            enqueue.call_args.kwargs["affected_directories"], {destination}
        )

    def test_ctrl_c_serializes_yandex_selection(self) -> None:
        key = Path(self.temp.name) / "cloud-photo.jpg"
        remote = YandexDiskItem(
            path="disk:/cloud-photo.jpg",
            name="cloud-photo.jpg",
            is_dir=False,
            size=42,
            modified="",
            preview_url="https://preview.invalid/photo",
            mime_type="image/jpeg",
            resource_id="id:42",
            revision=1,
        )
        workspace = SimpleNamespace(
            cloud_account_id="account",
            cloud_items_by_key={key: remote},
            _file_panel_paths=lambda: [key],
        )

        Workspace._copy_file_selection(workspace, cut=False)

        mime = _app().clipboard().mimeData()
        payload = json.loads(bytes(mime.data("application/x-rawww-yandex-items")))
        self.assertEqual(payload["account"], "account")
        self.assertEqual(payload["items"][0]["path"], remote.path)
        self.assertFalse(payload["cut"])

    def test_cloud_location_keeps_account_and_root_path(self) -> None:
        root = Workspace._cloud_location_value("account-id", "disk:/")
        nested = Workspace._cloud_location_value("account-id", "disk:/shoot/day-1")

        self.assertEqual(Workspace._parse_cloud_location(root), ("account-id", "disk:/"))
        self.assertEqual(
            Workspace._parse_cloud_location(nested),
            ("account-id", "disk:/shoot/day-1"),
        )

    def test_sizes_and_short_eta_are_human_readable(self) -> None:
        self.assertEqual(format_transfer_size(5 * 1024**2), "5.0 МБ")
        self.assertEqual(format_transfer_size(3 * 1024**3), "3.0 ГБ")
        self.assertEqual(format_transfer_eta(0.25), "< 1 с")

    def test_panel_accepts_progress_larger_than_signed_32_bit(self) -> None:
        destination = Path(self.temp.name)
        task = TransferTask([], destination, False)
        task.status = "running"
        task.completed_files = 3
        task.total_files = 5
        task.transferred_bytes = 3 * 1024**3
        task.total_bytes = 5 * 1024**3
        task.started_at = task.transfer_started_at = 1.0
        self.manager.active[task.identifier] = task
        panel = TransferQueuePanel(self.manager)

        self.manager._report(task, "large.raw")
        _app().processEvents()
        panel.refresh()

        self.assertEqual(panel.progress.format(), "3 из 5 файлов")
        self.assertIn("3.0 ГБ из 5.0 ГБ", panel.detail.text())
        self.assertIn(" · ~ ", panel.detail.text())
        self.assertNotIn("ETA", panel.detail.text())
        self.manager.active.clear()
        panel.deleteLater()

    def test_pending_task_can_be_removed_before_start(self) -> None:
        root = Path(self.temp.name)
        source = root / "source.raw"
        source.write_bytes(b"data")
        destination = root / "destination"
        destination.mkdir()

        with patch.object(self.manager, "_pump"):
            first = self.manager.enqueue(
                [TransferEntry(source, destination / "first.raw")], destination, move=False
            )
            second = self.manager.enqueue(
                [TransferEntry(source, destination / "second.raw")], destination, move=False
            )
        self.assertTrue(self.manager.target_reserved(destination / "second.raw"))

        self.manager.cancel(second)

        self.assertEqual([task.identifier for task in self.manager.pending], [first])
        self.assertFalse(self.manager.target_reserved(destination / "second.raw"))

    def test_progress_aggregates_active_tasks_by_bytes(self) -> None:
        destination = Path(self.temp.name)
        first = TransferTask([], destination, False)
        first.transferred_bytes = 3
        first.total_bytes = 10
        second = TransferTask([], destination, False)
        second.transferred_bytes = 12
        second.total_bytes = 20
        self.manager.active = {first.identifier: first, second.identifier: second}

        self.assertEqual(self.manager.progress(), (15, 30))

    def test_progress_uses_files_when_active_tasks_have_no_bytes(self) -> None:
        destination = Path(self.temp.name)
        task = TransferTask([], destination, False)
        task.completed_files = 2
        task.total_files = 3
        self.manager.active[task.identifier] = task

        self.assertEqual(self.manager.progress(), (2, 3))

    def test_main_window_refreshes_taskbar_when_queue_changes(self) -> None:
        workspace = SimpleNamespace(_set_taskbar_progress=Mock())
        window = SimpleNamespace(
            _closing=False,
            workspace_stack=SimpleNamespace(currentWidget=lambda: workspace),
        )

        with patch("rawww.app.Workspace", SimpleNamespace):
            MainWindow._refresh_transfer_taskbar_progress(window)

        workspace._set_taskbar_progress.assert_called_once_with(0, 0)

    def test_workspace_taskbar_prefers_active_transfer_progress(self) -> None:
        taskbar = Mock()
        dock = Mock()
        workspace = SimpleNamespace(
            transfer_manager=SimpleNamespace(progress=lambda: (7, 9)),
            _taskbar_progress=taskbar,
            _dock_progress=dock,
            window=lambda: SimpleNamespace(winId=lambda: 42),
        )

        Workspace._set_taskbar_progress(workspace, 2, 3)

        taskbar.set_progress.assert_called_once_with(42, 7, 9, False)
        dock.set_progress.assert_called_once_with(7, 9)

    def test_parallel_card_tasks_share_slots_when_regular_queue_is_serial(self) -> None:
        root = Path(self.temp.name)
        destination = root / "destination"
        destination.mkdir()
        first_source = root / "first.raw"
        second_source = root / "second.raw"
        first_source.write_bytes(b"first")
        second_source.write_bytes(b"second")

        with patch.object(self.manager._executor, "submit"):
            first = self.manager.enqueue(
                [TransferEntry(first_source, destination / first_source.name)],
                destination,
                move=False,
                parallel=True,
            )
            second = self.manager.enqueue(
                [TransferEntry(second_source, destination / second_source.name)],
                destination,
                move=False,
                parallel=True,
            )

        self.assertEqual(set(self.manager.active), {first, second})

    def test_panel_is_visible_only_while_manager_has_work(self) -> None:
        root = Path(self.temp.name)
        source = root / "source.raw"
        source.write_bytes(b"data")
        destination = root / "destination"
        destination.mkdir()
        panel = TransferQueuePanel(self.manager)
        self.assertFalse(panel.isVisible())

        with patch.object(self.manager, "_pump"):
            identifier = self.manager.enqueue(
                [TransferEntry(source, destination / source.name)], destination, move=False
            )
        panel.refresh()
        self.assertFalse(panel.isHidden())

        self.manager.cancel(identifier)
        panel.refresh()
        self.assertTrue(panel.isHidden())
        panel.deleteLater()

    def test_enter_confirms_selected_quick_destination(self) -> None:
        destination = Path(self.temp.name)
        accepted = []
        dialog = QuickTransferDialog(
            "скопировать",
            [destination],
            QKeySequence("Shift+C"),
            lambda path, remember: accepted.append((path, remember)),
        )

        QTimer.singleShot(25, lambda: QTest.keyClick(dialog, Qt.Key.Key_Return))
        QTimer.singleShot(500, dialog.reject)
        dialog.exec()

        self.assertEqual(accepted, [(destination, True)])
        dialog.deleteLater()

    def test_escape_rejects_quick_transfer_without_submitting(self) -> None:
        destination = Path(self.temp.name)
        accepted = []
        dialog = QuickTransferDialog(
            "переместить",
            [destination],
            QKeySequence("Shift+M"),
            lambda path, remember: accepted.append((path, remember)),
        )

        QTimer.singleShot(25, lambda: QTest.keyClick(dialog, Qt.Key.Key_Escape))
        QTimer.singleShot(500, dialog.reject)
        result = dialog.exec()

        self.assertEqual(result, QDialog.DialogCode.Rejected)
        self.assertEqual(accepted, [])
        dialog.deleteLater()

    def test_window_close_can_be_rejected_while_transfer_is_active(self) -> None:
        window = SimpleNamespace(
            _closing=False,
            transfer_manager=SimpleNamespace(active={"running": object()}, pending=[]),
            _unfinished_operations_question=lambda _utilities: "?",
        )
        event = SimpleNamespace(ignore=lambda: setattr(event, "ignored", True))
        event.ignored = False

        with patch(
            "rawww.app.QMessageBox.question",
            return_value=QMessageBox.StandardButton.No,
        ):
            MainWindow.closeEvent(window, event)

        self.assertTrue(event.ignored)
        self.assertFalse(window._closing)


if __name__ == "__main__":
    unittest.main()
