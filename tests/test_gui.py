"""
PyQt5 主窗口离线测试：使用 offscreen 平台 + 临时配置目录 + mock 网络。
不读取真实 config/config.json，不发起任何真实网络请求。

注意：请在 Windows 本机普通终端（PowerShell / CMD，非 WorkBuddy 沙箱子进程）中运行。
WorkBuddy 宿主进程会注入 tsbx.dll，与本机 PyQt5 的 QApplication 初始化冲突导致崩溃。
运行方式（需安装 PyQt5 的 Python，显式开启控件测试开关）：
    set RUN_QT_WIDGET_TESTS=1
    set QT_QPA_PLATFORM=offscreen
    python -m unittest tests.test_gui -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from PyQt5.QtCore import QEventLoop
    from PyQt5.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox
    PYQT_AVAILABLE = True
except ImportError:
    PYQT_AVAILABLE = False


if PYQT_AVAILABLE:
    from core import config as config_module
    from core import lock as lock_module
    from core import logging as logging_module
    from core import paths
    from core.amap import PlaceCandidate
    from core.clockin import ClockinPlan, ClockinResult
    from core.diagnostics import CheckResult, DiagnosticsReport
    from gui import logic
    import gui.main_window as gui_mod

try:
    from tests import fake_dpapi
except ImportError:  # 以 tests/ 为顶层目录发现时
    import fake_dpapi


WIDGET_TESTS_ENABLED = PYQT_AVAILABLE and os.environ.get("RUN_QT_WIDGET_TESTS") == "1"


@unittest.skipUnless(
    WIDGET_TESTS_ENABLED,
    "控件测试默认关闭：请在本机普通终端设置 RUN_QT_WIDGET_TESTS=1 后运行",
)
class MainWindowOfflineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["test-gui"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.config_path = os.path.join(root, "config", "config.json")
        log_dir = os.path.join(root, "logs")
        os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)

        for patcher in (
            mock.patch.object(config_module, "CONFIG_PATH", self.config_path),
            mock.patch.object(paths, "LOG_DIR", log_dir),
            mock.patch.object(logging_module, "LOG_DIR", log_dir),
            mock.patch.object(lock_module, "CHECKIN_LOCK_PATH", os.path.join(log_dir, "checkin.lock")),
            fake_dpapi.patch_fake_dpapi(),  # 单测不依赖当前进程能否真正调用 DPAPI
            mock.patch.object(QMessageBox, "information", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "warning", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "critical", return_value=QMessageBox.Ok),
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        self.window = gui_mod.MainWindow()
        self.window._show_message = mock.Mock()
        self.addCleanup(self.window.close)

    def _fill_valid_form(self, password: str = "p&=+#pwd"):
        self.window.username_edit.setText("13800000000")
        self.window.password_edit.setText(password)
        self.window.address_edit.setText("河南省郑州市测试路 1 号")
        self.window.location_edit.setText("113.1，34.2")  # 兼容中文逗号

    def _wait_idle(self, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while self.window.is_busy and time.monotonic() < deadline:
            self.app.processEvents(QEventLoop.AllEvents, 50)
            time.sleep(0.005)
        self.app.processEvents(QEventLoop.AllEvents, 50)
        self.assertFalse(self.window.is_busy, "后台线程超时未结束")

    def _read_saved_config(self) -> dict:
        with open(self.config_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _read_all_log_text(self) -> str:
        chunks = []
        for name in os.listdir(paths.LOG_DIR):
            if name.endswith(".log"):
                with open(os.path.join(paths.LOG_DIR, name), "r", encoding="utf-8") as f:
                    chunks.append(f.read())
        return "\n".join(chunks)

    def test_save_log_records_changed_fields_not_address_or_location(self):
        self._fill_valid_form()
        self.assertTrue(self.window.save_form(show_dialog=False)[0])
        self.window.address_edit.setText("河南省郑州市测试路 2 号")
        self.assertTrue(self.window.save_form(show_dialog=False)[0])
        all_log = self._read_all_log_text() + self.window.log_view.toPlainText()
        self.assertIn("配置已保存", all_log)
        self.assertIn("address", all_log)
        self.assertNotIn("测试路", all_log, "详细地址不得写入日志")
        self.assertNotIn("113.100000,34.200000", all_log, "经纬度不得写入日志")
        self.assertNotIn("113.1", all_log)

    def _run_dpapi_87_save(self, answer):
        """模拟默认 dpapi 方案保存时被系统拒绝（错误 87），用户在弹窗中选择 answer。"""
        real_save = config_module.save_config
        calls = []

        def save(cfg):
            calls.append(cfg.get("secret_store"))
            if cfg.get("secret_store") == "keyfile":
                return real_save(cfg)
            return False, "加密 password 失败：CryptProtectData 失败（Win32 错误码 87：系统拒绝），配置未保存"

        self._fill_valid_form(password="Form&87")
        self.window.address_edit.setText("河南省郑州市测试路 3 号")
        with mock.patch.object(config_module, "save_config", side_effect=save), \
                mock.patch.object(QMessageBox, "question", return_value=answer) as question, \
                mock.patch.object(QMessageBox, "critical") as critical:
            ok, err = self.window.save_form(show_dialog=True)
        return ok, err, calls, question, critical

    def test_dpapi_87_offers_explicit_keyfile_switch_and_keeps_form_on_no(self):
        # 选择「是」：以 keyfile 方案保存成功，密码为密文，表单内容不丢
        ok, err, calls, question, critical = self._run_dpapi_87_save(QMessageBox.Yes)
        self.assertTrue(ok, err)
        self.assertEqual(calls, ["dpapi", "keyfile"], "先按默认方案尝试一次，用户确认后才切换")
        question.assert_called_once()
        self.assertIn("keyfile", question.call_args.args[2])
        critical.assert_not_called()
        saved = self._read_saved_config()
        self.assertEqual(saved["secret_store"], "keyfile")
        self.assertTrue(saved["password"].startswith("keyfile:"))
        self.assertNotIn("Form&87", json.dumps(saved, ensure_ascii=False))
        self.assertEqual(self.window.address_edit.text(), "河南省郑州市测试路 3 号")
        self.assertEqual(self.window.password_edit.text(), "Form&87")
        self.assertEqual(self.window._config["secret_store"], "keyfile")

    def test_dpapi_87_declining_switch_saves_nothing_and_keeps_form(self):
        self.assertFalse(os.path.exists(self.config_path))
        ok, err, calls, question, critical = self._run_dpapi_87_save(QMessageBox.No)
        self.assertFalse(ok)
        self.assertIn("错误码 87", err)
        self.assertEqual(calls, ["dpapi"], "用户拒绝后不得再以 keyfile 保存")
        critical.assert_called_once()
        self.assertFalse(os.path.exists(self.config_path), "拒绝切换时不得写出任何配置文件")
        self.assertEqual(self.window.address_edit.text(), "河南省郑州市测试路 3 号", "表单输入必须保留")
        self.assertEqual(self.window.password_edit.text(), "Form&87")

    def test_dpapi_87_without_dialog_does_not_switch_store(self):
        # 打卡前自动保存（show_dialog=False）不能弹窗，也不能切换方案：直接返回错误
        self._fill_valid_form()
        err87 = "加密 password 失败：CryptProtectData 失败（Win32 错误码 87），配置未保存"
        with mock.patch.object(config_module, "save_config", return_value=(False, err87)) as save, \
                mock.patch.object(QMessageBox, "question") as question:
            ok, err = self.window.save_form(show_dialog=False)
        self.assertFalse(ok)
        self.assertEqual(save.call_count, 1)
        question.assert_not_called()
        self.assertNotEqual(save.call_args.args[0].get("secret_store"), "keyfile")

    def test_other_save_errors_do_not_offer_switch(self):
        self._fill_valid_form()
        other = "加密 password 失败：CryptProtectData 失败（Win32 错误码 13：系统拒绝加密），配置未保存"
        with mock.patch.object(config_module, "save_config", return_value=(False, other)), \
                mock.patch.object(QMessageBox, "question") as question, \
                mock.patch.object(QMessageBox, "critical"):
            ok, err = self.window.save_form(show_dialog=True)
        self.assertFalse(ok)
        question.assert_not_called()
        self.assertFalse(logic.is_dpapi_87_error(other))
        self.assertTrue(logic.is_dpapi_87_error("...（Win32 错误码 87：...）"))
        self.assertEqual(logic.with_keyfile_store({"a": 1}), {"a": 1, "secret_store": "keyfile"})

    # ------------------------------------------------------------------ #

    def test_config_save_reload_and_preserve_extra_keys(self):
        # 初始无配置时保存应被本地校验拦截，且不生成配置文件
        ok, msg = self.window.save_form(show_dialog=False)
        self.assertFalse(ok)
        self.assertIn("必填", msg)
        self.assertFalse(os.path.exists(self.config_path))

        special_pwd = "p&=+#pwd"
        self._fill_valid_form(password=special_pwd)
        self.window.schoolid_edit.setText("1234")
        self.window.plan_id_edit.setText("plan-99")
        self.window.remark_edit.setText("外勤实习")
        self.window.picture_edit.setText("obj1，obj2,obj1")
        ok, _ = self.window.save_form(show_dialog=False)
        self.assertTrue(ok)

        saved = self._read_saved_config()
        self.assertTrue(saved["password"].startswith("dpapi:"), "密码必须以 DPAPI 密文落盘，不得明文")
        self.assertEqual(config_module.load_config_ex()[0]["password"], special_pwd)  # 读取时解密还原
        self.assertEqual(saved["location"], "113.100000,34.200000")
        self.assertEqual(saved["pictureAry"], ["obj1", "obj2", "obj1"])
        self.assertEqual(saved["planId"], "plan-99")

        # 未知扩展字段在重新编辑保存后仍被保留
        saved["custom_future_field"] = {"k": 1}
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(saved, f, ensure_ascii=False)
        self.window.reload_config()
        self.window.remark_edit.setText("修改备注")
        self.assertTrue(self.window.save_form(show_dialog=False)[0])
        self.assertEqual(self._read_saved_config()["custom_future_field"], {"k": 1})
        self.assertEqual(self._read_saved_config()["remark"], "修改备注")

    def test_invalid_location_and_out_of_range_rejected(self):
        self._fill_valid_form()
        for bad in ("abc", "113.1", "190,30", "113,95"):
            self.window.location_edit.setText(bad)
            ok, _ = self.window.save_form(show_dialog=False)
            self.assertFalse(ok, f"不应接受经纬度 {bad}")
            self.assertFalse(os.path.exists(self.config_path))

    def test_diagnostics_worker_runs_in_background_and_redacts_password(self):
        secret = "SecretPwd#2026"
        self.window.username_edit.setText("13800000000")
        self.window.password_edit.setText(secret)
        # 故意不填地址和经纬度：测试连接只依赖账号密码，不应被完整配置校验挡住
        fake_report = DiagnosticsReport(
            login=CheckResult(
                "login", False,
                f"请求失败：https://passport2.chaoxing.com/api/login?name=13800000000&pwd={secret}",
            ),
            plans=CheckResult("plans", False, "登录未成功，跳过"),
        )
        with mock.patch.object(gui_mod, "run_diagnostics", return_value=fake_report) as m:
            self.assertTrue(self.window.test_connection())
            self._wait_idle()
        m.assert_called_once_with("13800000000", secret, "")
        self.assertIs(self.window.last_diagnostics_report, fake_report)
        self.assertEqual(self.window.status_label.text(), "登录未通过")
        self.assertTrue(all(b.isEnabled() for b in self.window._action_buttons))

        all_log_text = self._read_all_log_text() + self.window.log_view.toPlainText()
        self.assertNotIn(secret, all_log_text, "日志中不应出现明文密码")
        self.assertIn("***", all_log_text)

    def test_manual_clockin_passes_auth_session_and_type_and_saves_config(self):
        self._fill_valid_form(password="pw123")
        auth_session = object()
        fake_auth = SimpleNamespace(ok=True, session=auth_session, error_msg="")
        fake_result = ClockinResult(True, "[新版]下班打卡成功", api_version="new")

        with mock.patch.object(gui_mod.logic, "default_login", return_value=fake_auth) as m_login, \
             mock.patch.object(gui_mod.logic, "default_clockin_main", return_value=fake_result) as m_clockin:
            self.assertTrue(self.window.clockin("1", confirmed=False))
            self._wait_idle()

        m_login.assert_called_once_with("13800000000", "pw123", "")
        args, _ = m_clockin.call_args
        self.assertIs(args[0], auth_session, "必须使用 login 返回的已认证 session")
        self.assertEqual(args[1], "1")
        self.assertTrue(self.window.last_clockin_result.success)
        self.assertEqual(self.window.status_label.text(), "打卡成功")
        self.assertTrue(self._read_saved_config()["password"].startswith("dpapi:"))
        self.assertEqual(config_module.load_config_ex()[0]["password"], "pw123")
        self.assertEqual(self._show_message_title(), "打卡成功")

        # 用户取消确认时不发起任务、不调用打卡
        QMessageBox.question.return_value = QMessageBox.No  # type: ignore[attr-defined]
        with mock.patch.object(gui_mod.logic, "default_clockin_main") as m_clockin2:
            self.assertFalse(self.window.clockin("0", confirmed=False))
            self._wait_idle()
            m_clockin2.assert_not_called()

    def _show_message_title(self) -> str:
        call = self.window._show_message.call_args
        return call.args[1]

    def test_clockin_unconfirmed_is_not_shown_as_success(self):
        self._fill_valid_form()
        result = ClockinResult(
            False, "已提交上班打卡，但无法确认结果，请手动核对",
            detail="<html>unknown</html>", unconfirmed=True,
        )
        fake_auth = SimpleNamespace(ok=True, session=object(), error_msg="")
        with mock.patch.object(gui_mod.logic, "default_login", return_value=fake_auth), \
             mock.patch.object(gui_mod.logic, "default_clockin_main", return_value=result):
            self.assertTrue(self.window.clockin("0", confirmed=True))
            self._wait_idle()

        self.assertFalse(self.window.last_clockin_result.success)
        self.assertTrue(self.window.last_clockin_result.unconfirmed)
        self.assertEqual(self.window.status_label.text(), "结果待人工核对")
        self.assertEqual(self._show_message_title(), "无法确认打卡结果")

    def test_clockin_failure_logs_do_not_dump_raw_detail(self):
        self._fill_valid_form()
        secret_detail = '{"address":"绝密地址999","cxid":"1234567890","geolocation":"113.1,34.2"}'
        for unconfirmed in (False, True):
            r = ClockinResult(False, "[新版]打卡失败", detail=secret_detail, unconfirmed=unconfirmed)
            self.window._on_clockin_done(r)
        all_log = self._read_all_log_text() + self.window.log_view.toPlainText()
        self.assertNotIn("绝密地址999", all_log)
        self.assertNotIn("1234567890", all_log)
        self.assertNotIn("原始返回", all_log)

    def test_corrupt_config_shows_warning_on_reload_and_init(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("{broken json")
        QMessageBox.warning.reset_mock()  # type: ignore[attr-defined]
        self.window.reload_config()
        QMessageBox.warning.assert_called_once()  # type: ignore[attr-defined]
        self.assertEqual(self.window.status_label.text(), "配置加载异常")
        self.assertIn("JSON", QMessageBox.warning.call_args.args[2])  # type: ignore[attr-defined]

        QMessageBox.warning.reset_mock()  # type: ignore[attr-defined]
        win2 = gui_mod.MainWindow()
        self.addCleanup(win2.close)
        QMessageBox.warning.assert_called_once()  # type: ignore[attr-defined]
        self.assertEqual(win2.status_label.text(), "配置加载异常")

    def test_online_pick_plan_and_save(self):
        self.window.username_edit.setText("u1")
        self.window.password_edit.setText("pw")
        plans = [
            ClockinPlan("P1", "U1", "F1", "计划A", "进行中", "实习中", "", "", ""),
            ClockinPlan("P2", "U2", "F2", "计划B", "进行中", "实习中", "", "", ""),
        ]
        fake_auth = SimpleNamespace(ok=True, session=object(), error_msg="")

        fake_dlg = mock.Mock()
        fake_dlg.exec_.return_value = QDialog.Accepted
        fake_dlg.selected_plan_id = "P2"
        with mock.patch.object(gui_mod.logic, "default_login", return_value=fake_auth), \
             mock.patch.object(gui_mod.logic, "default_fetch_plans", return_value=plans), \
             mock.patch.object(gui_mod, "PlanPickerDialog", return_value=fake_dlg):
            self.assertTrue(self.window.pick_plan())
            self._wait_idle()

        self.assertEqual(self.window.plan_id_edit.text(), "P2")
        self._fill_valid_form()
        self.assertTrue(self.window.save_form(show_dialog=False)[0])
        self.assertEqual(self._read_saved_config()["planId"], "P2")

    def test_amap_search_and_apply_candidate(self):
        cand = PlaceCandidate("千玺广场", "金水区商务内环路15号", 113.733731, 34.777027)
        self.window.amap_key_edit.setText("fake-key")
        self.window.poi_keyword_edit.setText("千玺广场")
        with mock.patch.object(gui_mod.logic, "amap_search_location", return_value=[cand]) as m_search:
            self.assertTrue(self.window.search_places())
            self._wait_idle()
        m_search.assert_called_once_with("千玺广场", "fake-key", city="")

        self.assertTrue(self.window.apply_selected_place())
        self.assertEqual(self.window.address_edit.text(), "金水区商务内环路15号千玺广场")
        self.assertEqual(self.window.location_edit.text(), "113.733731,34.777027")

    def test_picture_upload_and_last_error_management(self):
        self._fill_valid_form(password="pw")
        self.window.username_edit.setText("u")
        img_path = os.path.join(self.tmp.name, "a.png")
        with open(img_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfakepng")

        resp = mock.Mock()
        resp.url = gui_mod.logic.IMAGE_UPLOAD_URL
        resp.json.return_value = {"result": 0, "data": {"objectid": "OBJ123"}}
        fake_session = mock.Mock()
        fake_session.post.return_value = resp
        fake_auth = SimpleNamespace(ok=True, session=fake_session, error_msg="")

        with mock.patch.object(gui_mod.logic, "default_login", return_value=fake_auth), \
             mock.patch.object(QFileDialog, "getOpenFileName", return_value=(img_path, "")):
            self.assertTrue(self.window.upload_picture())
            self._wait_idle()

        self.assertEqual(self.window.picture_edit.text(), "OBJ123")
        self.assertTrue(self.window.save_form(show_dialog=False)[0])
        self.assertEqual(self._read_saved_config()["pictureAry"], ["OBJ123"])

        # last_error 读取与清除
        err_file = os.path.join(paths.LOG_DIR, "last_error.txt")
        with open(err_file, "w", encoding="utf-8") as f:
            f.write("模拟静默打卡失败原因")
        self.window.refresh_logs()
        self.assertIn("模拟静默打卡失败原因", self.window.last_error_view.toPlainText())
        self.window.clear_last_error()
        self.assertFalse(os.path.exists(err_file))
        self.assertIn("暂无", self.window.last_error_view.toPlainText())

    def test_clockin_already_done_dialog_shows_clockin_time(self):
        from core.clockin import ClockinResult as CR
        r = CR(True, "今日上班已打卡，打卡时间：2026-12-27 00:06:09", api_version="new", already_done=True)
        self.window._on_clockin_done(r)
        self.assertEqual(self.window.status_label.text(), "今日已打卡")
        args, _ = self.window._show_message.call_args
        self.assertEqual(args[1], "今日已打卡")
        self.assertIn("00:06:09", args[2])

    def test_window_close_blocked_only_while_worker_running(self):
        fake_event = mock.Mock()
        fake_thread = mock.Mock()
        fake_thread.isRunning.return_value = True
        self.window._worker = fake_thread
        self.window.closeEvent(fake_event)
        fake_event.ignore.assert_called_once()
        fake_event.accept.assert_not_called()

        self.window._worker = None
        self.window.closeEvent(fake_event)
        fake_event.accept.assert_called_once()


if __name__ == "__main__":
    unittest.main()
