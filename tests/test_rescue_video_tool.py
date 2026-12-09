from __future__ import annotations

from contextlib import redirect_stderr
from io import StringIO
import json
import os
import sys
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = PROJECT_ROOT / "WinPython_公務電腦使用包"

class RescueVideoPackageTests(unittest.TestCase):
    @staticmethod
    def _classifier_module():
        source_dir = PACKAGE_ROOT / "rescue_video"
        if str(source_dir) not in sys.path:
            sys.path.insert(0, str(source_dir))
        import classify_rescue_video

        return classify_rescue_video

    @staticmethod
    def _service_module():
        if str(PACKAGE_ROOT) not in sys.path:
            sys.path.insert(0, str(PACKAGE_ROOT))
        from app_core import rescue_video_service

        return rescue_video_service

    @staticmethod
    def _ts_packet(pid: int, pts: int) -> bytes:
        pts_bytes = bytes(
            (
                0x21 | (((pts >> 30) & 0x07) << 1),
                (pts >> 22) & 0xFF,
                0x01 | (((pts >> 15) & 0x7F) << 1),
                (pts >> 7) & 0xFF,
                0x01 | ((pts & 0x7F) << 1),
            )
        )
        payload = b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + pts_bytes
        packet = bytearray(188)
        packet[0] = 0x47
        packet[1] = 0x40 | ((pid >> 8) & 0x1F)
        packet[2] = pid & 0xFF
        packet[3] = 0x10
        packet[4 : 4 + len(payload)] = payload
        packet[4 + len(payload) :] = b"\xff" * (188 - 4 - len(payload))
        return bytes(packet)

    def test_package_contains_rescue_video_core_and_qml_boundary(self) -> None:
        for relative_path in (
            "rescue_video/classify_rescue_video.py",
            "rescue_video/rescue_video_core.py",
            "legacy_tk/rescue_video_gui.py",
            "app_core/rescue_video_service.py",
            "qt_app/controllers/rescue_video_controller.py",
            "qt_app/workers/rescue_video_worker.py",
            "qt_app/models/rescue_video_result_model.py",
        ):
            self.assertTrue((PACKAGE_ROOT / relative_path).is_file(), relative_path)
        self.assertFalse((PACKAGE_ROOT / "rescue_video/救護影片分類GUI.py").exists())

    def test_rescue_video_uses_nonmodal_qml_window_contract(self) -> None:
        source = (
            PACKAGE_ROOT / "qt_app" / "qml" / "dialogs" / "RescueVideoWindow.qml"
        ).read_text(encoding="utf-8")
        panel = source.split('id: rescueVideoWindow', 1)[1].split(
            'id: rescueVideoDeleteConfirmation', 1
        )[0]

        self.assertIn("Window {", source.split('id: rescueVideoWindow', 1)[0])
        self.assertIn("modality: Qt.NonModal", panel)
        self.assertIn("width: Design.rescueWindowWidth", panel)
        self.assertNotIn("ToolSidePanel {", panel)
        self.assertNotIn("CTkToplevel", panel)

    def test_rescue_video_qml_combines_date_vehicle_check_and_preview_flow(self) -> None:
        source = (
            PACKAGE_ROOT / "qt_app" / "qml" / "dialogs" / "RescueVideoWindow.qml"
        ).read_text(encoding="utf-8")

        self.assertLess(source.index('FormFieldTitle { text: "日期" }'), source.index('FormFieldTitle { text: "車號" }'))
        self.assertIn("refreshVehicleOptions(", source)
        self.assertIn('text: "預覽"', source)
        self.assertIn("controller.canPreview", source)
        self.assertIn('objectName: "rescueVideoReadCardButton"', source)
        self.assertIn('objectName: "rescueVideoChooseCardButton"', source)
        self.assertIn("controller.checkAndPreview(", source)
        self.assertNotIn('objectName: "rescueVideoFlowGuideTitle"', source)
        self.assertNotIn('objectName: "rescueVideoFlowGuideCard"', source)
        self.assertIn(': "請先選車號並預覽。"', source)
        self.assertNotIn('text: "刪除模式只會刪除複製及驗證成功的記憶卡檔案；失敗檔案會保留。"', source)
        self.assertNotIn('objectName: "rescueVideoPreviewButton"', source)
        self.assertIn('text: "矯正影片時間"', source)
        self.assertIn('text: rescueVideoResultRow.transferPercent + "%"', source)
        self.assertNotIn('text: rescueVideoResultRow.transferText', source)
        self.assertIn("component ResultColumnResizeHandle", source)
        self.assertIn('objectName: "rescueVideoResultResize_" + leftColumn', source)
        self.assertIn("resizeResultColumns(", source)
        self.assertIn(
            "color: parent.containsMouse || parent.pressed ? Design.blue : Design.border",
            source,
        )
        self.assertIn('column === "case" ? 80', source)
        self.assertIn('column === "status" ? 90', source)
        self.assertIn("columnWidthOverride: rescueVideoWindow.resultColumnWidth", source)
        self.assertIn("status: 160", source)
        self.assertIn('column === "status" ? 90', source)
        self.assertIn('modelData.level === "pending"', source)
        self.assertIn("onClosing: function(closeEvent)", source)
        self.assertIn("controller.resetForNextSession()", source)

        controller_source = (PACKAGE_ROOT / "qt_app" / "controllers" / "rescue_video_controller.py").read_text(encoding="utf-8")
        self.assertIn("插入單張記憶卡", controller_source)
        self.assertIn("errorText", controller_source)
        self.assertNotIn("請先完成預覽分類", controller_source)
        self.assertIn('objectName: "rescueVideoCopyOnlyButton"', source)
        self.assertIn('onClicked: rescueVideoWindow.controller.openSourceFolder()', source)
        self.assertIn('onClicked: rescueVideoWindow.controller.openDestinationFolder()', source)
        self.assertIn('text: "備份"', source)
        self.assertIn('text: "備份後清理記憶卡"', source)
        self.assertIn('id: rescueVideoCopyConfirmation', source)
        self.assertNotIn("CheckBox", source)
        self.assertIn('objectName: "rescueVideoResultEmptyText"', source)
        self.assertIn(
            "visible: rescueVideoResultList.count === 0 && !rescueVideoWindow.controller.isRunning",
            source,
        )
        self.assertIn('objectName: "rescueVideoCloseButton"', source)

    def test_window_keeps_minimize_and_maximize_available_during_copy(self) -> None:
        source = (
            PACKAGE_ROOT / "qt_app" / "qml" / "dialogs" / "RescueVideoWindow.qml"
        ).read_text(encoding="utf-8")
        minimize_start = source.index('objectName: "rescueVideoTitleMinimizeButton"')
        maximize_start = source.index('objectName: "rescueVideoTitleMaximizeButton"')
        close_start = source.index('objectName: "rescueVideoTitleCloseButton"')

        self.assertIn("enabled: true", source[minimize_start:maximize_start])
        self.assertIn("enabled: true", source[maximize_start:close_start])
        self.assertIn(
            "enabled: !rescueVideoWindow.interactionsLocked",
            source[close_start:],
        )

    def test_rescue_video_and_civilpower_share_the_right_tool_card(self) -> None:
        source = (
            PACKAGE_ROOT / "qt_app" / "qml" / "pages" / "DutyQuickToolsPanel.qml"
        ).read_text(encoding="utf-8")
        daily_tools = source.split('text: "每日作業"', 1)[1].split(
            'text: "每月作業"', 1
        )[0]

        self.assertLess(daily_tools.index('text: "勤務表登打"'), daily_tools.index('text: "車輛保養清點"'))
        self.assertNotIn('text: "救護行車紀錄器"', daily_tools)
        other_tools = source.split('objectName: "otherToolsCard"', 1)[1]
        self.assertLess(
            other_tools.index('text: "救護行車紀錄器"'),
            other_tools.index('text: "民力系統"'),
        )
        self.assertIn('tone: "review"', other_tools)
        self.assertIn("dutyQuickToolsPanel.rescueVideoWindow.open()", other_tools)

    def test_update_backup_keeps_rescue_video_sources(self) -> None:
        source = (PACKAGE_ROOT / "update_package.ps1").read_text(encoding="utf-8-sig")

        self.assertIn('"rescue_video\\救護影片分類GUI.py"', source)
        self.assertIn('"rescue_video\\classify_rescue_video.py"', source)
        self.assertIn('"rescue_video\\rescue_video_core.py"', source)
        self.assertIn("function Move-LegacyTkFallbacks", source)
        self.assertIn('"app_core"', source)
        self.assertIn('"qt_app"', source)

    def test_ts_duration_uses_embedded_pts_instead_of_a_fixed_segment_length(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp_dir:
            video = Path(temp_dir) / "V0000001.TS"
            filler = bytearray(188)
            filler[0] = 0x47
            filler[3] = 0x10
            video.write_bytes(
                b"".join(self._ts_packet(256, seconds * 90_000) for seconds in (0, 1, 2, 3))
                + bytes(filler) * 12_000
                + b"".join(
                    self._ts_packet(256, seconds * 90_000) for seconds in (297, 298, 299, 300)
                )
            )

            duration = classifier.read_ts_duration(video)

        self.assertEqual(duration.total_seconds(), 300)

    def test_ts_duration_rejects_a_file_without_pts(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp_dir:
            video = Path(temp_dir) / "V0000001.TS"
            video.write_bytes(b"\x47" * (188 * 4))

            with self.assertRaises(ValueError):
                classifier.read_ts_duration(video)

    def test_card_duration_uses_the_largest_file_as_its_single_representative(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp_dir:
            partial = Path(temp_dir) / "V0000001.TS"
            complete = Path(temp_dir) / "V0000002.TS"
            partial.write_bytes(b"a")
            complete.write_bytes(b"b" * 2)
            with mock.patch.object(
                classifier,
                "read_ts_duration",
                return_value=timedelta(minutes=5),
            ) as duration_reader:
                sample, duration = classifier.read_card_duration([partial, complete])

        self.assertEqual(sample, complete)
        self.assertEqual(duration, timedelta(minutes=5))
        duration_reader.assert_called_once_with(complete)

    def test_video_after_return_selects_the_following_case(self) -> None:
        classifier = self._classifier_module()
        previous = classifier.CaseFolder(
            Path("08120753-92"),
            "08120753-92",
            "92",
            datetime(2026, 8, 12, 7, 53),
            work_start=datetime(2026, 8, 12, 7, 53),
            return_time=datetime(2026, 8, 12, 9, 39, 44),
        )
        following = classifier.CaseFolder(
            Path("08120942-92"),
            "08120942-92",
            "92",
            datetime(2026, 8, 12, 9, 42),
            work_start=datetime(2026, 8, 12, 9, 42),
        )

        selected = classifier.choose_case(
            datetime(2026, 8, 12, 9, 44, 47),
            datetime(2026, 8, 12, 9, 49, 47),
            [previous, following],
            timedelta(minutes=30),
            timedelta(minutes=120),
            timedelta(minutes=15),
        )

        self.assertIs(selected, following)

    def test_work_log_classification_defaults_to_no_post_return_grace(self) -> None:
        classifier = self._classifier_module()
        with mock.patch.object(sys, "argv", ["classify_rescue_video.py"]):
            self.assertEqual(classifier.parse_args().return_grace_minutes, 0)

        with mock.patch.object(
            sys,
            "argv",
            ["classify_rescue_video.py", "--return-grace-minutes", "1"],
        ), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            classifier.parse_args()

    def test_copy_reports_byte_progress_for_the_current_video(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "V0000001.TS"
            destination = Path(temp_dir) / "destination" / source.name
            source.write_bytes(b"0123456789")
            updates: list[tuple[int, int]] = []
            with mock.patch.object(classifier, "COPY_CHUNK_BYTES", 4):
                classifier.copy_preserving_time(
                    source,
                    destination,
                    progress_callback=lambda copied, total: updates.append((copied, total)),
                )
            self.assertEqual(destination.read_bytes(), b"0123456789")

        self.assertEqual(updates, [(4, 10), (8, 10), (10, 10)])

    def test_case_count_selects_case_transfer_lanes(self) -> None:
        classifier = self._classifier_module()
        for case_count, lanes_per_case in ((1, 6), (2, 4), (3, 2)):
            with self.subTest(case_count=case_count):
                cases = [
                    classifier.CaseFolder(
                        path=Path(f"case-{case_index}"),
                        name=f"case-{case_index}",
                        vehicle="92",
                        start=datetime(2026, 8, 15, 8, case_index),
                    )
                    for case_index in range(case_count)
                ]
                results = [
                    classifier.Result(
                        source=Path(f"video-{case_index}-{video_index}.TS"),
                        source_time=case.start,
                        adjusted_time=case.start,
                        case=case,
                        destination=case.path / "車" / f"video-{video_index}.TS",
                        status="預計複製",
                    )
                    for case_index, case in enumerate(cases)
                    for video_index in range(lanes_per_case)
                ]
                expected_active = case_count * lanes_per_case
                barrier = threading.Barrier(expected_active)
                lock = threading.Lock()
                active_total = 0
                maximum_total = 0
                active_by_case: dict[Path, int] = {}
                maximum_by_case: dict[Path, int] = {}

                def tracked_transfer(result, _args, _callback):
                    nonlocal active_total, maximum_total
                    case_path = result.case.path
                    with lock:
                        active_total += 1
                        maximum_total = max(maximum_total, active_total)
                        active_by_case[case_path] = active_by_case.get(case_path, 0) + 1
                        maximum_by_case[case_path] = max(
                            maximum_by_case.get(case_path, 0), active_by_case[case_path]
                        )
                    try:
                        try:
                            barrier.wait(timeout=2)
                        except threading.BrokenBarrierError:
                            pass
                        return result
                    finally:
                        with lock:
                            active_total -= 1
                            active_by_case[case_path] -= 1

                with mock.patch.object(classifier, "_transfer_result", side_effect=tracked_transfer):
                    completed = classifier._transfer_results(
                        results,
                        SimpleNamespace(apply=True),
                        None,
                        None,
                    )

                self.assertEqual(completed, results)
                self.assertEqual(maximum_total, expected_active)
                self.assertEqual(list(maximum_by_case.values()), [lanes_per_case] * case_count)

    def test_work_log_classification_assigns_two_transfer_lanes_to_each_case_folder(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_root = root / "DCIM" / "100CAREC"
            source_root.mkdir(parents=True)
            destination_root = root / "cases"
            case_count = 20
            first_case_time = datetime(2026, 8, 15, 8, 0)
            first_case = destination_root / "2026" / "8月" / f"{first_case_time:%m%d%H%M}-92" / "車"
            first_case.mkdir(parents=True)
            sources: list[tuple[Path, Path]] = []

            for source_number in (1, 2):
                source = source_root / f"V{source_number:07d}.TS"
                source.write_bytes(f"first case video {source_number}".encode())
                first_case_timestamp = first_case_time.timestamp()
                os.utime(source, (first_case_timestamp, first_case_timestamp))
                sources.append((source, first_case))

            for case_index in range(1, case_count):
                case_time = first_case_time + timedelta(minutes=case_index)
                case_folder = destination_root / "2026" / "8月" / f"{case_time:%m%d%H%M}-92" / "車"
                case_folder.mkdir(parents=True)
                source = source_root / f"V{case_index + 2:07d}.TS"
                source.write_bytes(f"case {case_index} video".encode())
                case_timestamp = case_time.timestamp()
                os.utime(source, (case_timestamp, case_timestamp))
                sources.append((source, case_folder))

            args = SimpleNamespace(
                date="2026-08-15",
                destination=destination_root,
                vehicle="92",
                source=source_root,
                extension=".TS",
                before_minutes=0,
                after_minutes=0,
                work_log_root=root / "work_logs",
                case_folder_tolerance_minutes=10,
                work_before_minutes=0,
                apply=True,
                repair_mismatch=False,
                delete_source=True,
                report=root / "report.csv",
            )

            active_transfers = 0
            maximum_active_transfers = 0
            transfer_lock = threading.Lock()
            transfer_barrier = threading.Barrier(case_count)
            active_by_case: dict[Path, int] = {}
            maximum_by_case: dict[Path, int] = {}
            barrier_cases: set[Path] = set()
            original_copy = classifier.copy_preserving_time

            def tracked_copy(source, destination, progress_callback=None):
                nonlocal active_transfers, maximum_active_transfers
                case_folder = destination.parent.parent
                with transfer_lock:
                    first_transfer_for_case = case_folder not in barrier_cases
                    barrier_cases.add(case_folder)
                    active_transfers += 1
                    maximum_active_transfers = max(maximum_active_transfers, active_transfers)
                    active_by_case[case_folder] = active_by_case.get(case_folder, 0) + 1
                    maximum_by_case[case_folder] = max(
                        maximum_by_case.get(case_folder, 0), active_by_case[case_folder]
                    )
                try:
                    if first_transfer_for_case:
                        transfer_barrier.wait(timeout=2)
                    return original_copy(source, destination, progress_callback)
                finally:
                    with transfer_lock:
                        active_transfers -= 1
                        active_by_case[case_folder] -= 1

            with (
                mock.patch.object(
                    classifier,
                    "read_card_duration",
                    return_value=(sources[0][0], timedelta(seconds=0)),
                ),
                mock.patch.object(classifier, "discover_case_work", return_value=[]),
                mock.patch.object(classifier, "copy_preserving_time", side_effect=tracked_copy),
            ):
                results = classifier.classify_with_work_logs(
                    args,
                )
            destination_exists = [
                (case_folder / source.name).is_file() for source, case_folder in sources
            ]
            source_exists = [source.exists() for source, _case_folder in sources]

        self.assertEqual([result.status for result in results], ["已複製並刪除來源"] * len(sources))
        self.assertGreaterEqual(maximum_active_transfers, case_count)
        self.assertEqual(maximum_by_case[first_case.parent], 2)
        self.assertTrue(all(destination_exists))
        self.assertFalse(any(source_exists))

    def test_copy_only_rerun_skips_verified_existing_videos_and_copies_new_case(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_root = root / "DCIM" / "100CAREC"
            source_root.mkdir(parents=True)
            destination_root = root / "cases"
            first_case = destination_root / "2026" / "8月" / "08150900-92" / "車"
            second_case = destination_root / "2026" / "8月" / "08151000-92" / "車"
            third_case = destination_root / "2026" / "8月" / "08151100-92" / "車"
            first_case.mkdir(parents=True)
            second_case.mkdir(parents=True)

            sources = (
                (source_root / "V0000001.TS", b"first video", datetime(2026, 8, 15, 9, 0)),
                (source_root / "V0000002.TS", b"second video", datetime(2026, 8, 15, 10, 0)),
            )
            for source, content, modified_at in sources:
                source.write_bytes(content)
                timestamp = modified_at.timestamp()
                os.utime(source, (timestamp, timestamp))

            args = SimpleNamespace(
                date="2026-08-15",
                destination=destination_root,
                vehicle="92",
                source=source_root,
                extension=".TS",
                before_minutes=0,
                after_minutes=0,
                work_log_root=root / "work_logs",
                case_folder_tolerance_minutes=10,
                work_before_minutes=0,
                apply=True,
                repair_mismatch=False,
                delete_source=False,
                report=root / "report.csv",
            )

            with (
                mock.patch.object(
                    classifier,
                    "read_card_duration",
                    return_value=(sources[0][0], timedelta(seconds=0)),
                ),
                mock.patch.object(classifier, "discover_case_work", return_value=[]),
            ):
                first_results = classifier.classify_with_work_logs(args)
                first_destination_mtimes = {
                    source.name: (destination / source.name).stat().st_mtime_ns
                    for source, destination in (
                        (sources[0][0], first_case),
                        (sources[1][0], second_case),
                    )
                }

                third_source = source_root / "V0000003.TS"
                third_source.write_bytes(b"third video")
                third_timestamp = datetime(2026, 8, 15, 11, 0).timestamp()
                os.utime(third_source, (third_timestamp, third_timestamp))
                third_case.mkdir(parents=True)

                second_results = classifier.classify_with_work_logs(args)

            self.assertEqual([result.status for result in first_results], ["已複製", "已複製"])
            self.assertEqual(
                [result.status for result in second_results],
                ["已完成", "已完成", "已複製"],
            )
            self.assertEqual(
                (first_case / sources[0][0].name).stat().st_mtime_ns,
                first_destination_mtimes[sources[0][0].name],
            )
            self.assertEqual(
                (second_case / sources[1][0].name).stat().st_mtime_ns,
                first_destination_mtimes[sources[1][0].name],
            )
            self.assertEqual((third_case / third_source.name).read_bytes(), b"third video")
            self.assertTrue(sources[0][0].exists())
            self.assertTrue(sources[1][0].exists())
            self.assertTrue(third_source.exists())

    def test_rescue_video_initial_state_explains_single_card_first_step_and_local_error(self) -> None:
        if str(PACKAGE_ROOT) not in sys.path:
            sys.path.insert(0, str(PACKAGE_ROOT))
        from app_core.rescue_video_service import RescueVideoCheckCard, RescueVideoDefaults
        from qt_app.controllers.rescue_video_controller import RescueVideoController

        controller = RescueVideoController(object())
        controller._defaults_loaded(
            0,
            RescueVideoDefaults(
                "",
                "destination",
                "2026-08-15",
                (),
                "",
                check_cards=(
                    RescueVideoCheckCard("source", "記憶卡來源", "來源尚未檢查", "error"),
                    RescueVideoCheckCard("vehicle_date", "車號與日期", "車號尚未檢查", "error"),
                ),
                is_ready=False,
            ),
        )

        self.assertEqual(controller.statusText, "請補齊資料")
        self.assertIn("來源尚未檢查", controller.summaryText)
        self.assertFalse(controller.canPreview)
        self.assertEqual(controller.checkCards[0]["level"], "error")
        self.assertEqual(controller.completed_preflight_details()["rescue_video_state"], "needs_input")

        controller._set_error("請插入單張記憶卡後再檢查。")
        self.assertEqual(controller.errorText, "請插入單張記憶卡後再檢查。")

    def test_completed_rescue_video_run_exposes_backend_summary(self) -> None:
        if str(PACKAGE_ROOT) not in sys.path:
            sys.path.insert(0, str(PACKAGE_ROOT))
        from app_core.rescue_video_service import RescueVideoRunResult
        from qt_app.controllers.rescue_video_controller import RescueVideoController

        controller = RescueVideoController(object())
        controller._target_date = "2026-08-24"
        controller._selected_vehicle = "92"
        controller._request_id = 1
        controller._worker_modes[1] = "copy"
        controller._run_started_at[1] = 100.0
        result = RescueVideoRunResult(
            summary_text="複製完成",
            warning_text="",
            report_path="report.csv",
            rows=(
                {
                    "sourcePath": r"C:\\private\\V0000001.TS",
                    "timeText": "08/24 08:01:00",
                    "caseText": "08240801-92",
                    "statusText": "已複製",
                    "noteText": "案件工作=2026-08-24 08:00；返隊=2026-08-24 08:20:00",
                },
                {
                    "sourcePath": r"C:\\private\\V0000002.TS",
                    "timeText": "08/24 08:05:00",
                    "caseText": "08240801-92",
                    "statusText": "已複製",
                },
                {
                    "sourcePath": r"C:\\private\\V0000003.TS",
                    "timeText": "08/24 09:30:00",
                    "caseText": "08240930-92",
                    "statusText": "已複製",
                },
                {
                    "sourcePath": r"C:\\private\\V0000004.TS",
                    "timeText": "08/24 10:00:00",
                    "caseText": "待確認",
                    "statusText": "待確認",
                    "noteText": "沒有符合工作／返隊時間的案件",
                },
                {
                    "sourcePath": r"C:\\private\\V0000005.TS",
                    "timeText": "08/24 10:05:00",
                    "caseText": "待確認",
                    "statusText": "目的地不一致",
                },
            ),
        )

        with mock.patch("qt_app.controllers.rescue_video_controller.time.monotonic", return_value=165.4):
            controller._run_succeeded(1, result)

        self.assertEqual(
            controller.completed_run_details(),
            {
                "target_date": "2026-08-24",
                "vehicle": "92",
                "mode": "copy",
                "case_count": 2,
                "total_count": 5,
                "usage_seconds": 65,
                "ready_count": 3,
                "pending_count": 1,
                "failed_count": 1,
                "rescue_video_state": "partial",
                "classification_rows": [
                    {
                        "video_time": "08/24 08:01:00",
                        "source_file": "V0000001.TS",
                        "case": "08240801-92",
                        "status": "已複製",
                        "reason": "",
                    },
                    {
                        "video_time": "08/24 08:05:00",
                        "source_file": "V0000002.TS",
                        "case": "08240801-92",
                        "status": "已複製",
                        "reason": "",
                    },
                    {
                        "video_time": "08/24 09:30:00",
                        "source_file": "V0000003.TS",
                        "case": "08240930-92",
                        "status": "已複製",
                        "reason": "",
                    },
                    {
                        "video_time": "08/24 10:00:00",
                        "source_file": "V0000004.TS",
                        "case": "待確認",
                        "status": "待確認",
                        "reason": "no_matching_work_or_return_time",
                    },
                    {
                        "video_time": "08/24 10:05:00",
                        "source_file": "V0000005.TS",
                        "case": "待確認",
                        "status": "目的地不一致",
                        "reason": "destination_mismatch",
                    },
                ],
            },
        )

    def test_cross_day_video_interval_matches_both_dates(self) -> None:
        classifier = self._classifier_module()
        video_start = datetime(2026, 8, 8, 23, 57)
        video_end = datetime(2026, 8, 9, 0, 3)

        self.assertTrue(classifier.video_overlaps_selected_date(video_start, video_end, date(2026, 8, 8)))
        self.assertTrue(classifier.video_overlaps_selected_date(video_start, video_end, date(2026, 8, 9)))
        self.assertFalse(classifier.video_overlaps_selected_date(video_start, video_end, date(2026, 8, 10)))

    def test_vehicle_lookup_keeps_only_work_log_confirmed_previous_day_cross_day_case(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir)
            (destination / "2026" / "8月" / "08082350-93").mkdir(parents=True)
            (destination / "2026" / "8月" / "08082340-94").mkdir(parents=True)
            (destination / "2026" / "8月" / "08082330-95").mkdir(parents=True)
            (destination / "2026" / "8月" / "08090030-92").mkdir(parents=True)
            work_log_root = destination / "comparison"
            work_log_root.mkdir()
            (work_log_root / "comparison_output_1150808.json").write_text(
                json.dumps(
                    {
                        "visible_work_rows": [
                            [
                                "1150808\n23:50",
                                "",
                                "",
                                "",
                                "救護",
                                "2026/8/9 00:10:00",
                                "119案件 93:",
                            ],
                            [
                                "1150808\n23:40",
                                "",
                                "",
                                "",
                                "救護",
                                "2026/8/8 23:59:00",
                                "119案件 94:",
                            ],
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            vehicles = classifier.discover_vehicles(
                destination,
                date(2026, 8, 9),
                work_log_root=work_log_root,
            )

        self.assertEqual(vehicles, ["92", "93"])

    def test_result_table_displays_only_corrected_video_start_time(self) -> None:
        service = self._service_module()
        result = SimpleNamespace(
            source=Path("V0000001.TS"),
            adjusted_time=datetime(2026, 8, 9, 0, 3),
            video_start=datetime(2026, 8, 8, 23, 57),
            case=None,
            destination=None,
            status="預計複製",
            note="",
        )

        row = service.RescueVideoService._result_row(
            SimpleNamespace(status_tag=lambda _status: "normal"),
            result,
        )

        self.assertEqual(row["timeText"], "08/08 23:57:00")

    def test_transfer_status_moves_to_the_status_column(self) -> None:
        from qt_app.models.rescue_video_result_model import RescueVideoResultModel

        model = RescueVideoResultModel()
        model.replace_rows(
            (
                {
                    "sourcePath": "X:/DCIM/V0000001.TS",
                    "statusText": "預計複製",
                    "transferPercent": 0,
                    "transferText": "尚未傳輸",
                },
            )
        )
        index = model.index(0, 0)

        model.prepare_transfer()
        self.assertEqual(model.data(index, model.StatusTextRole), "等待傳輸")
        self.assertEqual(model.data(index, model.TransferPercentRole), 0)

        model.update_transfer("X:/DCIM/V0000001.TS", 51, 100, "傳輸中")
        self.assertEqual(model.data(index, model.StatusTextRole), "傳輸中")
        self.assertEqual(model.data(index, model.TransferPercentRole), 51)

    def test_changed_source_reloads_metadata_and_invalidates_preview(self) -> None:
        if str(PACKAGE_ROOT) not in sys.path:
            sys.path.insert(0, str(PACKAGE_ROOT))
        from qt_app.controllers.rescue_video_controller import RescueVideoController

        controller = RescueVideoController(object())
        controller._check_cards = [
            {"key": "source", "title": "記憶卡來源", "detail": "來源可用", "level": "ok"},
            {"key": "vehicle_date", "title": "車號與日期", "detail": "案件可用", "level": "ok"},
        ]

        controller._has_preview = True
        controller._source_identity = "old-card"
        with mock.patch.object(controller, "_start_worker") as start:
            controller.updateInputs("F:/DCIM/100CAREC", "2026-08-08", "93")

        start.assert_called_once_with("defaults", defaults_source="F:/DCIM/100CAREC")
        self.assertFalse(controller.hasPreview)
        self.assertFalse(controller.canPreview)
        self.assertEqual(controller.selectedVehicle, "")
        self.assertEqual(controller._source_identity, "")

    def test_closing_rescue_video_clears_prior_session(self) -> None:
        if str(PACKAGE_ROOT) not in sys.path:
            sys.path.insert(0, str(PACKAGE_ROOT))
        from qt_app.controllers.rescue_video_controller import RescueVideoController

        controller = RescueVideoController(object())
        controller._source_path = "F:/DCIM/100CAREC"
        controller._target_date = "2026-08-08"
        controller._selected_vehicle = "93"
        controller._check_cards = [
            {"key": "source", "title": "記憶卡來源", "detail": "可用", "level": "ok"},
        ]
        controller._is_ready = True
        controller._has_preview = True
        controller._result_model.replace_rows(
            ({"sourcePath": "F:/DCIM/100CAREC/V0000001.TS", "statusText": "已完成"},)
        )

        controller.resetForNextSession()

        self.assertEqual(controller.sourcePath, "")
        self.assertEqual(controller.targetDate, "")
        self.assertEqual(controller.selectedVehicle, "")
        self.assertEqual(controller.checkCards, [])
        self.assertFalse(controller.hasPreview)
        self.assertEqual(controller.statusText, "尚未開始")
        self.assertEqual(controller.resultModel.rowCount(), 0)

    def test_unreadable_sample_returns_a_specific_preflight_error(self) -> None:
        service_module = self._service_module()
        core = service_module.load_rescue_video_core(PACKAGE_ROOT)
        with mock.patch.object(Path, "is_dir", return_value=True), mock.patch.object(
            core.os, "access", return_value=True
        ), mock.patch.object(core.classifier, "discover_vehicles", return_value=["95"]), mock.patch.object(
            core.classifier, "discover_sources", return_value=[Path("damaged.TS")]
        ), mock.patch.object(core.classifier, "read_card_duration", side_effect=ValueError("damaged.TS cannot be read")):
            state = core.evaluate_preflight({"source": "card", "date": "2026-10-26", "vehicle": "95"})
        self.assertFalse(state.ready)
        self.assertEqual(state.checks["videos"].level, "error")
        self.assertIn("damaged.TS", state.checks["videos"].detail)

    def test_missing_media_system_exit_reports_failure_and_finishes_once(self) -> None:
        service_module = self._service_module()
        from qt_app.workers.rescue_video_worker import RescueVideoWorker

        service = SimpleNamespace(execute=mock.Mock(side_effect=SystemExit("記憶卡已移除")))
        request = service_module.RescueVideoRequest("card", "destination", "2026-10-26", "95", "0", False, "preview")
        worker = RescueVideoWorker(1, service, "execute", request)
        failed = []
        finished = []
        worker.failed.connect(lambda request_id, message: failed.append((request_id, message)))
        worker.finished.connect(lambda request_id: finished.append(request_id))
        worker.run()
        self.assertEqual(finished, [1])
        self.assertEqual(len(failed), 1)
        self.assertIn("記憶卡已移除", failed[0][1])

    def test_metadata_load_accepts_card_root_and_does_not_probe_video_duration(self) -> None:
        service_module = self._service_module()
        core = service_module.load_rescue_video_core(PACKAGE_ROOT)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "DCIM" / "100CAREC"
            source.mkdir(parents=True)
            (source / "video.TS").write_bytes(b"metadata only")
            service = service_module.RescueVideoService(PACKAGE_ROOT, module_loader=lambda _: core)
            with mock.patch.object(core, "DEFAULT_DESTINATION", root), mock.patch.object(
                core, "DEFAULT_WORK_LOG_ROOT", root
            ), mock.patch.object(core, "DEFAULT_RUNTIME_OUTPUT_ROOT", root), mock.patch.object(
                core.classifier, "discover_vehicles", return_value=["92", "95"]
            ), mock.patch.object(core.classifier, "read_card_duration", side_effect=AssertionError("metadata must not read video")), mock.patch.object(
                core, "evaluate_preflight", wraps=core.evaluate_preflight
            ) as checks:
                defaults = service.load_defaults("2026-10-26", source_path=str(root), vehicle="95", inspect_videos=False)
            self.assertEqual(Path(defaults.source_path), source)
            self.assertTrue(defaults.source_identity)
            self.assertTrue(defaults.is_ready)
            self.assertEqual(checks.call_count, 1)

    def test_without_z_drive_the_nas_folder_is_used_for_preflight(self) -> None:
        service_module = self._service_module()
        core = service_module.load_rescue_video_core(PACKAGE_ROOT)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            card = root / "DCIM" / "100CAREC"
            card.mkdir(parents=True)
            (card / "video.TS").write_bytes(b"metadata only")
            destination = root / "NAS 共用"
            (destination / "2026" / "10月" / "10260900-95").mkdir(parents=True)
            service = service_module.RescueVideoService(PACKAGE_ROOT, module_loader=lambda _: core)
            with mock.patch.object(core, "DEFAULT_DESTINATION", root / "absent Z"), mock.patch.object(
                core, "NAS_DESTINATIONS", (root / "unreachable NAS", destination)
            ), mock.patch.object(core, "DEFAULT_WORK_LOG_ROOT", root), mock.patch.object(
                core, "DEFAULT_RUNTIME_OUTPUT_ROOT", root
            ):
                defaults = service.load_defaults("2026-10-26", source_path=str(card), vehicle="95")
                self.assertEqual(defaults.destination_path, str(destination))
                self.assertEqual(defaults.vehicle_options, ("95",))
                self.assertTrue(defaults.is_ready)
                request = service_module.RescueVideoRequest(
                    str(card), defaults.destination_path, "2026-10-26", "95", "0", False, "copy"
                )
                _, _, values = service.validate(request)
                self.assertEqual(core.build_args(values, "copy").destination, destination)

                with mock.patch.object(core, "NAS_DESTINATIONS", (root / "unreachable NAS",)):
                    offline = service.load_defaults("2026-10-26", source_path=str(card), vehicle="95")
                self.assertFalse(offline.is_ready)
                self.assertEqual(offline.vehicle_options, ())
                self.assertEqual(offline.check_cards[1].code, "destination_unavailable")

    def test_explorer_buttons_open_card_and_nas_as_local_folder_urls(self) -> None:
        self._service_module()
        from qt_app.controllers.rescue_video_controller import RescueVideoController

        card = r"E:\DCIM\100CAREC"
        nas = r"\\sinponas\nas\救護硬碟\救護密錄器及行車紀錄器"
        controller = RescueVideoController(SimpleNamespace())
        controller._source_path = card
        controller._destination_path = nas
        with mock.patch("qt_app.controllers.rescue_video_controller.QDesktopServices") as desktop:
            desktop.openUrl.return_value = True
            controller.openSourceFolder()
            controller.openDestinationFolder()
            urls = [call.args[0] for call in desktop.openUrl.call_args_list]
            self.assertEqual(len(urls), 2)
            self.assertTrue(all(url.isLocalFile() for url in urls))
            self.assertEqual(Path(urls[0].toLocalFile()), Path(card))
            self.assertEqual(Path(urls[1].toLocalFile()), Path(nas))
            desktop.openUrl.return_value = False
            controller.openDestinationFolder()
            self.assertIn("無法開啟", controller.errorText)

    def test_vehicle_requires_an_explicit_choice_and_same_card_remembers_it(self) -> None:
        service_module = self._service_module()
        core = service_module.load_rescue_video_core(PACKAGE_ROOT)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "DCIM" / "100CAREC"
            source.mkdir(parents=True)
            video = source / "video.TS"
            video.write_bytes(b"metadata only")
            timestamp = datetime(2026, 10, 26, 23, 50).timestamp()
            os.utime(video, (timestamp, timestamp))
            service = service_module.RescueVideoService(PACKAGE_ROOT, module_loader=lambda _: core)
            with mock.patch.object(core, "DEFAULT_DESTINATION", root), mock.patch.object(
                core, "DEFAULT_WORK_LOG_ROOT", root
            ), mock.patch.object(core, "DEFAULT_RUNTIME_OUTPUT_ROOT", root), mock.patch.object(
                core.classifier, "discover_vehicles", return_value=["92", "95"]
            ), mock.patch.object(core, "card_identity", return_value="card-A"):
                defaults = service.load_defaults(source_path=str(source), inspect_videos=False)
                self.assertEqual(defaults.target_date, "2026-10-26")
                self.assertEqual(defaults.selected_vehicle, "")
                self.assertFalse(defaults.is_ready)
                service.remember_selection("card-A", "2026-10-26", "95")
                reopened = service.load_defaults(source_path=str(source), inspect_videos=False)
                self.assertEqual((reopened.target_date, reopened.selected_vehicle), ("2026-10-26", "95"))
            with mock.patch.object(core, "card_identity", return_value="card-B"), mock.patch.object(
                core.classifier, "discover_vehicles", return_value=["92", "95"]
            ):
                changed = service.load_defaults(source_path=str(source), inspect_videos=False)
                self.assertEqual(changed.selected_vehicle, "")

    def test_source_check_distinguishes_missing_multiple_invalid_empty_and_unreadable_cards(self) -> None:
        service_module = self._service_module()
        core = service_module.load_rescue_video_core(PACKAGE_ROOT)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "DCIM" / "100CAREC"
            source.mkdir(parents=True)
            service = service_module.RescueVideoService(PACKAGE_ROOT, module_loader=lambda _: core)
            with mock.patch.object(core, "DEFAULT_DESTINATION", root), mock.patch.object(
                core, "DEFAULT_WORK_LOG_ROOT", root
            ), mock.patch.object(core, "DEFAULT_RUNTIME_OUTPUT_ROOT", root):
                for error, expected in ((FileNotFoundError("missing"), "source_missing"),
                                        (FileExistsError("multiple"), "source_multiple")):
                    with self.subTest(expected=expected), mock.patch.object(core.classifier, "resolve_source", side_effect=error):
                        defaults = service.load_defaults()
                        self.assertEqual(defaults.check_cards[0].code, expected)
                        self.assertFalse(defaults.is_ready)
                invalid = service.load_defaults(source_path=str(root / "wrong"))
                self.assertEqual(invalid.check_cards[0].code, "source_invalid")
                for accepted in (root, root / "DCIM", source):
                    empty = service.load_defaults(source_path=str(accepted))
                    self.assertEqual(empty.check_cards[-1].code, "videos_missing")
                    self.assertFalse(empty.is_ready)
                with mock.patch.object(core.classifier, "discover_sources", side_effect=OSError("損壞的目錄")):
                    damaged = service.load_defaults(source_path=str(root))
                self.assertEqual(damaged.check_cards[0].code, "source_unreadable")
                self.assertIn("損壞的目錄", damaged.check_cards[0].detail)

    def test_changed_card_cannot_execute_an_old_preview(self) -> None:
        service_module = self._service_module()
        core = service_module.load_rescue_video_core(PACKAGE_ROOT)
        service = service_module.RescueVideoService(PACKAGE_ROOT, module_loader=lambda _: core)
        request = service_module.RescueVideoRequest("card", "destination", "2026-10-26", "95", "0", False,
            "copy", source_identity="old-card")
        with mock.patch.object(core, "card_identity", return_value="new-card"):
            with self.assertRaisesRegex(service_module.RescueVideoValidationError, "記憶卡.*變更"):
                service.validate(request)

    def test_vehicle_lookup_does_not_scan_unrelated_years_or_months(self) -> None:
        classifier = self._classifier_module()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for relative in ("2025/10月/10260800-92", "2026/09月/09260800-93", "2026/10月/10260800-95"):
                (root / relative).mkdir(parents=True)
            original = Path.iterdir
            def list_directory(path):
                self.assertNotIn(path, {root / "2025", root / "2026" / "09月"})
                return original(path)
            with mock.patch.object(Path, "iterdir", list_directory):
                self.assertEqual(classifier.discover_vehicles(root, date(2026, 10, 26)), ["95"])

    def test_input_readiness_is_separate_from_a_verified_preview(self) -> None:
        service_module = self._service_module()
        from qt_app.controllers.rescue_video_controller import RescueVideoController
        service = SimpleNamespace(remember_selection=mock.Mock())
        controller = RescueVideoController(service)
        cards = tuple(service_module.RescueVideoCheckCard(key, key, "請選車號" if key == "vehicle_date" else "可用",
            "error" if key == "vehicle_date" else "ok", "vehicle_required" if key == "vehicle_date" else "")
            for key in ("source", "destination", "work_log", "vehicle_date", "report", "videos"))
        controller._defaults_loaded(0, service_module.RescueVideoDefaults("card", "destination", "2026-10-26",
            ("92", "95"), "", is_ready=False, check_cards=cards, source_identity="card-A"))
        self.assertFalse(controller.canPreview)
        self.assertEqual(controller.completed_preflight_details()["rescue_video_state"], "needs_input")
        controller.updateInputs("card", "2026-10-26", "95")
        self.assertTrue(controller.canPreview)
        self.assertFalse(controller.isReady)
        self.assertFalse(controller.hasPreview)
        service.remember_selection.assert_called_with("card-A", "2026-10-26", "95")

    def test_controller_freezes_card_identity_in_the_copy_request(self) -> None:
        self._service_module()
        from qt_app.controllers.rescue_video_controller import RescueVideoController
        service = SimpleNamespace(validate=lambda request: (request, [], {}))
        controller = RescueVideoController(service)
        controller._source_identity = "card-A"
        request = controller._request("card", "destination", "2026-10-26", "95", "0", False, "copy")
        self.assertEqual(request.source_identity, "card-A")

    def test_windows_notification_is_limited_to_completed_rescue_video_copy(self) -> None:
        source = (PACKAGE_ROOT / "qt_app" / "controllers" / "app_controller.py").read_text(
            encoding="utf-8"
        )

        self.assertIn('lastCompletedMode in {"copy", "delete"}', source)
        self.assertIn('mode=mode,\n                notify=False,', source)


if __name__ == "__main__":
    unittest.main()
