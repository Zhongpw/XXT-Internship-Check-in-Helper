"""
WorkerThread（真实 QThread + Qt 信号槽）离线测试。
只使用 QCoreApplication（不创建图形平台插件），可在安装了 PyQt5 的环境离线运行。

运行：
    python -m unittest tests.test_worker_thread -v
"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from PyQt5.QtCore import QCoreApplication, Qt, QTimer
    from gui.main_window import WorkerThread
    from gui import logic
    PYQT_AVAILABLE = True
except ImportError:
    PYQT_AVAILABLE = False


@unittest.skipUnless(PYQT_AVAILABLE, "未安装 PyQt5，跳过 QThread 测试")
class WorkerThreadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication(["worker-test"])

    def _run_worker(self, job, timeout_ms=5000):
        logs, results, errors = [], [], []
        thread = WorkerThread(job)
        thread.log.connect(logs.append, Qt.QueuedConnection)
        thread.succeeded.connect(results.append, Qt.QueuedConnection)
        thread.failed.connect(errors.append, Qt.QueuedConnection)

        loop_done = []
        thread.finished.connect(lambda: loop_done.append(True), Qt.QueuedConnection)
        thread.finished.connect(self.app.quit, Qt.QueuedConnection)
        thread.start()
        QTimer.singleShot(timeout_ms, self.app.quit)
        self.app.exec_()
        thread.wait(3000)
        # 清理 queued 信号事件
        self.app.processEvents()
        self.assertTrue(loop_done, "WorkerThread 未正常结束")
        return logs, results, errors

    def test_worker_returns_result_and_streams_logs(self):
        logs, results, errors = self._run_worker(lambda log: (log("第一行"), log("第二行"), {"ok": 1})[-1])
        self.assertEqual(logs, ["第一行", "第二行"])
        self.assertEqual(results, [{"ok": 1}])
        self.assertEqual(errors, [])

    def test_worker_captures_exception_into_failed_signal(self):
        def bad_job(_log):
            raise RuntimeError("模拟后台网络异常")

        logs, results, errors = self._run_worker(bad_job)
        self.assertEqual(logs, [])
        self.assertEqual(results, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("RuntimeError", errors[0])
        self.assertIn("模拟后台网络异常", errors[0])

    def test_worker_integrates_with_clockin_job(self):
        sess = object()
        auth = SimpleNamespace(ok=True, session=sess, error_msg="")
        expected = logic.ClockinResult(True, "[新版]上班打卡成功", api_version="new")

        def fake_clockin(s, ctype, cfg, on_log):
            on_log("已进入打卡核心")
            return expected

        with mock.patch.object(logic, "default_login", return_value=auth), \
             mock.patch.object(logic, "default_clockin_main", side_effect=fake_clockin) as m_clockin:
            cfg = {"username": "u", "password": "pw"}
            logs, results, errors = self._run_worker(
                lambda log: logic.run_clockin_job(cfg, "0", log)
            )

        self.assertEqual(errors, [])
        self.assertEqual(results, [expected])
        self.assertIn("已进入打卡核心", logs)
        self.assertIs(m_clockin.call_args.args[0], sess)


if __name__ == "__main__":
    unittest.main()
