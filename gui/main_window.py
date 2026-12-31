"""
学习通实习打卡助手 — PyQt5 主窗口。

功能：
  · 账号 / 密码 / schoolid / planId / 地址 / 经纬度 / 高德 Key 等配置编辑与保存
  · 必填项与经纬度格式本地校验（密码写入日志前统一脱敏）
  · 后台 QThread 执行只读连接诊断、在线选择实习计划、手动打卡、上传图片与高德选址
  · 查看今日日志与 logs/last_error.txt（静默模式失败记录）

线程安全约定：
  · 所有 Qt 控件读取都在界面主线程完成（collect_* 方法）
  · WorkerThread 的 job 只接收普通 Python 参数，调用 gui/logic.py 中的纯业务函数
"""
from __future__ import annotations

import os
from typing import Any, Callable

from PyQt5.QtCore import Qt, QThread, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core import config as config_module
from core import logging as logging_module
from core import paths
from core.clockin import ClockinPlan, ClockinResult
from core.diagnostics import run_diagnostics
from gui import logic


class WorkerThread(QThread):
    """在后台执行一个不依赖界面部件的任务，通过信号回传日志和结果。"""

    log = pyqtSignal(str)
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, job: Callable[[Callable[[str], None]], Any], parent=None):
        super().__init__(parent)
        self._job = job

    def run(self) -> None:
        try:
            result = self._job(self.log.emit)
        except Exception as exc:  # 后台任务异常统一转成界面错误提示，不静默吞掉
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.succeeded.emit(result)


class PlanPickerDialog(QDialog):
    """从在线拉取的实习计划中选择一个 planId。"""

    def __init__(self, plans: list[ClockinPlan], parent=None):
        super().__init__(parent)
        self.setWindowTitle("选择实习计划")
        self.resize(640, 380)
        self.selected_plan_id = ""
        self._plans = plans

        layout = QVBoxLayout(self)
        self.list_widget = QListWidget(self)
        for index, plan in enumerate(plans):
            text = (
                f"{plan.name or '(未命名计划)'}  |  {plan.plan_status} / {plan.sx_status}"
                f"  |  planId={plan.plan_id}"
            )
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, index)
            self.list_widget.addItem(item)
        self.list_widget.setCurrentRow(0)
        self.list_widget.itemDoubleClicked.connect(lambda _item: self._accept_selection())
        layout.addWidget(self.list_widget)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=self)
        buttons.accepted.connect(self._accept_selection)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept_selection(self) -> None:
        item = self.list_widget.currentItem()
        if item is not None:
            self.selected_plan_id = self._plans[item.data(Qt.UserRole)].plan_id
        self.accept()


class MainWindow(QMainWindow):
    """学习通实习打卡配置与手动操作主窗口。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("学习通实习打卡助手")
        self.resize(820, 700)
        self.setMinimumSize(680, 560)

        self._config, self._config_error = config_module.load_config_ex()
        self._worker: WorkerThread | None = None
        self._action_buttons: list[QPushButton] = []
        self._current_job_label = ""

        # 供界面刷新与自动化测试读取的最近一次结果
        self.last_clockin_result: ClockinResult | None = None
        self.last_diagnostics_report = None
        self.last_plans: list[ClockinPlan] = []
        self.last_search_candidates = []

        self._build_ui()
        self.apply_config_to_form(self._config)
        self.refresh_logs()
        if self._config_error:
            self.status_label.setText("配置加载异常")
            self._log_both(f"配置加载异常：{self._config_error}", level="ERROR")
            QMessageBox.warning(self, "配置加载异常", self._config_error)
        else:
            self._append_ui_log(f"已读取配置：{paths.CONFIG_PATH}")

    # ------------------------------------------------------------------ #
    # UI 构建
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        central = QWidget(self)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 12, 12, 10)

        action_row = QHBoxLayout()
        self.status_label = QLabel("就绪", self)
        self.status_label.setStyleSheet("font-weight: bold; color: #2b6cb0; padding-right: 8px;")
        action_row.addWidget(self.status_label)
        action_row.addStretch(1)

        self.save_btn = QPushButton("保存配置", self)
        self.save_btn.clicked.connect(lambda: self.save_form())
        self.test_btn = QPushButton("测试连接", self)
        self.test_btn.clicked.connect(self.test_connection)
        self.in_btn = QPushButton("上班打卡", self)
        self.in_btn.clicked.connect(lambda: self.clockin("0"))
        self.out_btn = QPushButton("下班打卡", self)
        self.out_btn.clicked.connect(lambda: self.clockin("1"))
        for btn in (self.save_btn, self.test_btn, self.in_btn, self.out_btn):
            action_row.addWidget(btn)
        self._action_buttons = [self.test_btn, self.in_btn, self.out_btn]

        self.in_btn.setStyleSheet("background-color: #2f855a; color: white; font-weight: bold; padding: 5px 12px;")
        self.out_btn.setStyleSheet("background-color: #2b6cb0; color: white; font-weight: bold; padding: 5px 12px;")
        root.addLayout(action_row)

        self.tabs = QTabWidget(self)
        self.tabs.addTab(self._build_account_tab(), "账号与打卡参数")
        self.tabs.addTab(self._build_location_tab(), "打卡地点与高德选址")
        self.tabs.addTab(self._build_log_tab(), "运行日志与错误")
        root.addWidget(self.tabs, 1)

        self.setCentralWidget(central)
        self.statusBar().showMessage(f"配置文件：{paths.CONFIG_PATH}")

    def _build_account_tab(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        layout = QVBoxLayout(container)

        account_box = QGroupBox("登录信息", container)
        form = QFormLayout(account_box)
        self.username_edit = QLineEdit(account_box)
        self.username_edit.setPlaceholderText("手机号或学号")
        form.addRow("账号（必填）", self.username_edit)

        pwd_row = QHBoxLayout()
        self.password_edit = QLineEdit(account_box)
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("登录密码")
        pwd_row.addWidget(self.password_edit)
        self.show_pwd_check = QCheckBox("显示密码", account_box)
        self.show_pwd_check.toggled.connect(
            lambda checked: self.password_edit.setEchoMode(
                QLineEdit.Normal if checked else QLineEdit.Password
            )
        )
        pwd_row.addWidget(self.show_pwd_check)
        form.addRow("密码（必填）", pwd_row)

        self.schoolid_edit = QLineEdit(account_box)
        self.schoolid_edit.setPlaceholderText("学号登录时填写学校 ID；手机号登录可留空")
        form.addRow("学校 ID (schoolid)", self.schoolid_edit)

        plan_row = QHBoxLayout()
        self.plan_id_edit = QLineEdit(account_box)
        self.plan_id_edit.setPlaceholderText("留空则自动选择唯一“进行中”的计划")
        plan_row.addWidget(self.plan_id_edit)
        self.pick_plan_btn = QPushButton("在线选择计划…", account_box)
        self.pick_plan_btn.clicked.connect(self.pick_plan)
        plan_row.addWidget(self.pick_plan_btn)
        form.addRow("目标计划 planId", plan_row)
        layout.addWidget(account_box)

        param_box = QGroupBox("打卡参数", container)
        pform = QFormLayout(param_box)
        self.clockin_default_combo = QComboBox(param_box)
        self.clockin_default_combo.addItem("上班打卡 (type=0)", "0")
        self.clockin_default_combo.addItem("下班打卡 (type=1)", "1")
        pform.addRow("默认打卡类型", self.clockin_default_combo)

        self.remark_edit = QLineEdit(param_box)
        self.remark_edit.setPlaceholderText("可选：特殊情况说明")
        pform.addRow("备注 remark", self.remark_edit)

        pic_row = QHBoxLayout()
        self.picture_edit = QLineEdit(param_box)
        self.picture_edit.setPlaceholderText("图片 objectid，多个用英文逗号分隔（也可点右侧上传）")
        pic_row.addWidget(self.picture_edit)
        self.upload_btn = QPushButton("上传图片…", param_box)
        self.upload_btn.clicked.connect(self.upload_picture)
        pic_row.addWidget(self.upload_btn)
        pform.addRow("打卡图片 pictureAry", pic_row)
        layout.addWidget(param_box)

        bark_box = QGroupBox("Bark 推送（可选）", container)
        bform = QFormLayout(bark_box)
        self.bark_url_edit = QLineEdit(bark_box)
        self.bark_url_edit.setPlaceholderText("例如：https://api.day.app/你的DeviceKey；留空则不推送")
        bform.addRow("Bark 推送链接 bark_url", self.bark_url_edit)
        bark_tip = QLabel("填写 Bark App 中复制的推送链接后，打卡成功或异常时会推送到 iPhone；留空不影响打卡（支持自建子路径，保存时自动去掉 ? 参数与末尾 /title/body 后缀）", bark_box)
        bark_tip.setWordWrap(True)
        bform.addRow(bark_tip)
        layout.addWidget(bark_box)
        layout.addStretch(1)

        scroll.setWidget(container)
        outer.addWidget(scroll)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        reload_btn = QPushButton("放弃未保存修改并重新加载", page)
        reload_btn.clicked.connect(self.reload_config)
        save_btn = QPushButton("保存配置", page)
        save_btn.clicked.connect(lambda: self.save_form())
        btn_row.addWidget(reload_btn)
        btn_row.addWidget(save_btn)
        outer.addLayout(btn_row)
        return page

    def _build_location_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        loc_box = QGroupBox("打卡位置（学习通通常使用 GCJ-02 经纬度）", page)
        form = QFormLayout(loc_box)
        self.address_edit = QLineEdit(loc_box)
        self.address_edit.setPlaceholderText("例如：河南省郑州市金水区…")
        form.addRow("详细地址 address（必填）", self.address_edit)

        self.location_edit = QLineEdit(loc_box)
        self.location_edit.setPlaceholderText("经度,纬度，例如：113.733731,34.777027")
        form.addRow("经纬度 location（必填）", self.location_edit)

        self.amap_key_edit = QLineEdit(loc_box)
        self.amap_key_edit.setPlaceholderText("可选：高德 Web 服务 API Key；留空则只能手动填写地址坐标")
        form.addRow("高德 Key amap_key", self.amap_key_edit)
        layout.addWidget(loc_box)

        poi_box = QGroupBox("高德 POI 搜索（双击结果或点击“使用选中地点”填入上方）", page)
        pv = QVBoxLayout(poi_box)
        search_row = QHBoxLayout()
        self.poi_keyword_edit = QLineEdit(poi_box)
        self.poi_keyword_edit.setPlaceholderText("地点关键词，如：某某大厦")
        self.poi_city_edit = QLineEdit(poi_box)
        self.poi_city_edit.setPlaceholderText("城市（可选），如：郑州")
        self.poi_city_edit.setMaximumWidth(170)
        self.poi_search_btn = QPushButton("搜索地点", poi_box)
        self.poi_search_btn.clicked.connect(self.search_places)
        search_row.addWidget(self.poi_keyword_edit, 2)
        search_row.addWidget(self.poi_city_edit, 1)
        search_row.addWidget(self.poi_search_btn)
        pv.addLayout(search_row)

        self.poi_list = QListWidget(poi_box)
        self.poi_list.itemDoubleClicked.connect(lambda _item: self.apply_selected_place())
        pv.addWidget(self.poi_list)
        poi_btn_row = QHBoxLayout()
        poi_btn_row.addStretch(1)
        use_btn = QPushButton("使用选中地点", poi_box)
        use_btn.clicked.connect(self.apply_selected_place)
        poi_btn_row.addWidget(use_btn)
        pv.addLayout(poi_btn_row)
        layout.addWidget(poi_box, 1)
        return page

    def _build_log_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        err_box = QGroupBox("静默打卡最近错误（logs/last_error.txt）", page)
        ev = QVBoxLayout(err_box)
        self.last_error_view = QPlainTextEdit(err_box)
        self.last_error_view.setReadOnly(True)
        self.last_error_view.setMaximumHeight(110)
        ev.addWidget(self.last_error_view)
        err_btns = QHBoxLayout()
        err_btns.addStretch(1)
        refresh_err_btn = QPushButton("刷新", err_box)
        refresh_err_btn.clicked.connect(self.refresh_logs)
        clear_err_btn = QPushButton("清除该错误记录", err_box)
        clear_err_btn.clicked.connect(self.clear_last_error)
        open_dir_btn = QPushButton("打开日志目录", err_box)
        open_dir_btn.clicked.connect(self.open_log_dir)
        for b in (refresh_err_btn, clear_err_btn, open_dir_btn):
            err_btns.addWidget(b)
        ev.addLayout(err_btns)
        layout.addWidget(err_box)

        log_box = QGroupBox("本次运行日志（文件日志自动保留 30 天）", page)
        lv = QVBoxLayout(log_box)
        self.log_view = QPlainTextEdit(log_box)
        self.log_view.setReadOnly(True)
        lv.addWidget(self.log_view)
        log_btns = QHBoxLayout()
        log_btns.addStretch(1)
        today_btn = QPushButton("载入今日日志文件", log_box)
        today_btn.clicked.connect(self.load_today_log_file)
        clear_view_btn = QPushButton("清空界面显示", log_box)
        clear_view_btn.clicked.connect(self.log_view.clear)
        log_btns.addWidget(today_btn)
        log_btns.addWidget(clear_view_btn)
        lv.addLayout(log_btns)
        layout.addWidget(log_box, 1)
        return page

    # ------------------------------------------------------------------ #
    # 配置读取、校验与保存（主线程）
    # ------------------------------------------------------------------ #
    def _set_combo_data(self, combo: QComboBox, value: str) -> None:
        idx = combo.findData(str(value))
        combo.setCurrentIndex(idx if idx >= 0 else 0)

    def apply_config_to_form(self, cfg: dict[str, Any]) -> None:
        self.username_edit.setText(str(cfg.get("username", "") or ""))
        self.password_edit.setText(str(cfg.get("password", "") or ""))
        self.schoolid_edit.setText(str(cfg.get("schoolid", "") or ""))
        self.plan_id_edit.setText(str(cfg.get("planId", "") or ""))
        self._set_combo_data(self.clockin_default_combo, str(cfg.get("clockin_type_default", "0") or "0"))
        self.remark_edit.setText(str(cfg.get("remark", "") or ""))
        pictures = logic.parse_picture_ids(cfg.get("pictureAry") or [])
        self.picture_edit.setText(",".join(pictures))
        self.address_edit.setText(str(cfg.get("address", "") or ""))
        self.location_edit.setText(str(cfg.get("location", "") or ""))
        self.amap_key_edit.setText(str(cfg.get("amap_key", "") or ""))
        self.bark_url_edit.setText(str(cfg.get("bark_url", "") or ""))

    def reload_config(self) -> dict[str, Any]:
        self._config, self._config_error = config_module.load_config_ex()
        self.apply_config_to_form(self._config)
        self.refresh_logs()
        if self._config_error:
            self.status_label.setText("配置加载异常")
            self._log_both(f"配置加载异常：{self._config_error}", level="ERROR")
            QMessageBox.warning(self, "配置加载异常", self._config_error)
        else:
            self._append_ui_log(f"已重新读取配置：{paths.CONFIG_PATH}")
        return dict(self._config)

    @staticmethod
    def parse_picture_ids(text: str) -> list[str]:
        return logic.parse_picture_ids(text)

    def form_values(self) -> dict[str, Any]:
        """在主线程读取全部表单控件值。"""
        return {
            "username": self.username_edit.text(),
            "password": self.password_edit.text(),
            "schoolid": self.schoolid_edit.text(),
            "planId": self.plan_id_edit.text(),
            "clockin_type_default": str(self.clockin_default_combo.currentData() or "0"),
            "remark": self.remark_edit.text(),
            "pictureAry": self.picture_edit.text(),
            "address": self.address_edit.text(),
            "location": self.location_edit.text(),
            "amap_key": self.amap_key_edit.text(),
            "bark_url": self.bark_url_edit.text(),
        }

    def collect_config(self) -> dict[str, Any]:
        """在主线程从控件收集配置并校验；不合法时抛出 ValueError。"""
        return logic.build_form_config(self._config, self.form_values())

    def save_form(self, show_dialog: bool = True) -> tuple[bool, str]:
        try:
            cfg = self.collect_config()
        except ValueError as exc:
            msg = str(exc)
            if show_dialog:
                QMessageBox.warning(self, "配置有误", msg)
            return False, msg

        ok, err = config_module.save_config(cfg)
        # 本机 DPAPI 被系统拒绝（错误 87）且当前仍是默认 dpapi 方案：显式询问是否切换 keyfile，
        # 用户点「是」才重试保存；点「否」保持失败并保留表单输入。绝不静默降级为明文。
        if (not ok and show_dialog and logic.is_dpapi_87_error(err)
                and str(cfg.get("secret_store") or "dpapi") != "keyfile"
                and QMessageBox.question(self, logic.DPAPI_87_SWITCH_TITLE, logic.DPAPI_87_SWITCH_TEXT,
                                         QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes):
            cfg = logic.with_keyfile_store(cfg)
            ok, err = config_module.save_config(cfg)
            if ok:
                self._log_both(f"已按用户确认切换为 keyfile 方案保存配置（{paths.CONFIG_PATH}）")
        if not ok:
            if show_dialog:
                QMessageBox.critical(self, "保存失败", err)
            return False, err

        # 地址与经纬度属于个人位置信息，不写入日志；只记录本次变更了哪些字段
        # 保存成功后把规范化后的 Bark 链接回填到输入框（例如粘贴完整链接自动提取为 .../<DeviceKey>）
        self.bark_url_edit.setText(str(cfg.get("bark_url") or ""))
        changed = sorted(k for k in cfg if cfg.get(k) != self._config.get(k))
        self._config = cfg
        self.status_label.setText("配置已保存")
        self.statusBar().showMessage(f"配置已保存到 {paths.CONFIG_PATH}", 8000)
        self._log_both(f"配置已保存（变更字段：{', '.join(changed) if changed else '无'}，planId={cfg['planId'] or '自动'}）")
        if show_dialog:
            QMessageBox.information(self, "保存成功", f"配置已保存到：\n{paths.CONFIG_PATH}")
        return True, ""

    # ------------------------------------------------------------------ #
    # 后台任务调度（主线程管理生命周期）
    # ------------------------------------------------------------------ #
    @property
    def is_busy(self) -> bool:
        return self._worker is not None

    def _start_job(
        self,
        label: str,
        job: Callable[[Callable[[str], None]], Any],
        on_success: Callable[[Any], None],
    ) -> bool:
        if self._worker is not None:
            QMessageBox.information(self, "请稍候", f"正在执行：{self._current_job_label}，请等待完成。")
            return False
        self._current_job_label = label
        self.status_label.setText(label + "…")
        self._append_ui_log(f"—— 开始：{label} ——")
        for btn in self._action_buttons:
            btn.setEnabled(False)

        thread = WorkerThread(job, self)
        thread.log.connect(self._on_worker_log)
        thread.succeeded.connect(on_success)
        thread.failed.connect(self._on_job_failed)
        thread.finished.connect(self._on_thread_finished)
        self._worker = thread
        thread.start()
        return True

    def _on_thread_finished(self) -> None:
        thread = self._worker
        self._worker = None
        for btn in self._action_buttons:
            btn.setEnabled(True)
        if thread is not None:
            thread.deleteLater()

    def _on_job_failed(self, message: str) -> None:
        message = self._redact_password(message)
        self.status_label.setText("操作失败")
        self._log_both(f"操作异常：{message}", level="ERROR")
        self._show_message(QMessageBox.Critical, "操作失败", message)

    def _redact_password(self, text: str) -> str:
        return logic.redact_secret(text, self.password_edit.text())

    def _log_both(self, message: str, level: str = "INFO") -> None:
        message = self._redact_password(message)
        line = logging_module.log_message(message, level)
        self._append_ui_log(line)

    def _on_worker_log(self, message: str) -> None:
        self._log_both(message)

    def _append_ui_log(self, message: str) -> None:
        self.log_view.appendPlainText(message)

    # ------------------------------------------------------------------ #
    # 测试连接
    # ------------------------------------------------------------------ #
    def test_connection(self) -> bool:
        # 主线程取值；测试连接只依赖账号密码，不强制要求地址已填
        username = self.username_edit.text().strip()
        password = self.password_edit.text()
        schoolid = self.schoolid_edit.text().strip()
        if not username or not password:
            QMessageBox.warning(self, "无法测试连接", "请先填写账号和密码。")
            return False

        return self._start_job(
            "测试连接",
            lambda _log: run_diagnostics(username, password, schoolid),
            self._on_diagnostics_done,
        )

    def _on_diagnostics_done(self, report) -> None:
        self.last_diagnostics_report = report
        for result in (report.login, report.plans, report.clockin_config, report.today_record, report.user_org):
            if result is not None:
                level = "WARNING" if getattr(result, "warning", False) else "INFO"
                self._log_both(f"[诊断] {result.name}: {'通过' if result.ok else '未通过'} - {result.message}", level)
        summary = self._redact_password(self.last_diagnostics_summary(report))
        self.status_label.setText("连接诊断完成" if (report.login and report.login.ok) else "登录未通过")
        self.refresh_logs()
        icon = QMessageBox.Information if (report.login and report.login.ok) else QMessageBox.Warning
        self._show_message(icon, "连接诊断结果", summary)

    @staticmethod
    def last_diagnostics_summary(report) -> str:
        results = [report.login, report.plans, report.clockin_config, report.today_record, report.user_org]
        lines = [f"[{'通过' if r.ok else '未通过'}] {r.name}: {r.message}" for r in results if r is not None]
        return "\n".join(lines) or "未获得诊断结果"

    # ------------------------------------------------------------------ #
    # 在线选择计划
    # ------------------------------------------------------------------ #
    def pick_plan(self) -> bool:
        username = self.username_edit.text().strip()
        password = self.password_edit.text()
        schoolid = self.schoolid_edit.text().strip()
        if not username or not password:
            QMessageBox.warning(self, "无法获取计划", "请先填写账号和密码。")
            return False
        return self._start_job(
            "获取实习计划",
            lambda log: logic.run_fetch_plans_job(username, password, schoolid, log),
            self._on_plans_loaded,
        )

    def _on_plans_loaded(self, plans: list[ClockinPlan]) -> None:
        self.last_plans = list(plans)
        self.status_label.setText(f"找到 {len(plans)} 个计划")
        self._log_both(f"获取到 {len(plans)} 个实习计划")
        dlg = PlanPickerDialog(plans, self)
        if dlg.exec_() == QDialog.Accepted and dlg.selected_plan_id:
            self.plan_id_edit.setText(dlg.selected_plan_id)
            self.status_label.setText("已选择计划（未保存）")

    # ------------------------------------------------------------------ #
    # 手动打卡
    # ------------------------------------------------------------------ #
    def clockin(self, clockin_type: str, confirmed: bool = False) -> bool:
        if clockin_type not in ("0", "1"):
            raise ValueError("clockin_type 只能是 '0' 或 '1'")
        try:
            cfg = self.collect_config()
        except ValueError as exc:
            QMessageBox.warning(self, "配置有误", f"{exc}\n\n修正后再点击打卡。")
            return False

        label = "上班打卡" if clockin_type == "0" else "下班打卡"
        if not confirmed:
            answer = QMessageBox.question(
                self,
                f"确认提交{label}",
                "本次会向学习通真实提交打卡，请核对：\n\n"
                f"类型：{label}\n地址：{cfg['address']}\n经纬度：{cfg['location']}\n"
                f"计划 planId：{cfg.get('planId') or '自动选择唯一进行中的计划'}\n\n是否继续？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return False

        ok, err = self.save_form(show_dialog=False)
        if not ok:
            QMessageBox.critical(self, "保存配置失败", err)
            return False

        return self._start_job(
            label,
            lambda log: logic.run_clockin_job(cfg, clockin_type, log),
            self._on_clockin_done,
        )

    def _on_clockin_done(self, result: ClockinResult) -> None:
        self.last_clockin_result = result
        self.refresh_logs()
        if result.already_done:
            self.status_label.setText("今日已打卡")
            self._log_both(f"今日已打卡（跳过提交）：{result.message}")
            self._show_message(QMessageBox.Information, "今日已打卡", result.message)
            return
        if result.success:
            self.status_label.setText("打卡成功")
            self._log_both(f"打卡成功（{result.api_version}）：{result.message}")
            self._show_message(QMessageBox.Information, "打卡成功", result.message)
        elif result.unconfirmed:
            self.status_label.setText("结果待人工核对")
            # 提交响应摘要已由 core/clockin.py 写入日志，此处不再把可能含位置 / cxid 的原文落盘
            self._log_both(f"结果无法确认：{self._redact_password(result.message)}", "ERROR")
            self._show_message(
                QMessageBox.Warning,
                "无法确认打卡结果",
                self._redact_password(result.message) + "\n\n请勿立即重复提交，请先手动核对学习通打卡记录。",
            )
        else:
            self.status_label.setText("打卡失败")
            self._log_both(f"打卡失败：{self._redact_password(result.message)}", "ERROR")
            self._show_message(QMessageBox.Critical, "打卡失败", self._redact_password(result.message))

    # ------------------------------------------------------------------ #
    # 高德选址与图片上传
    # ------------------------------------------------------------------ #
    def search_places(self) -> bool:
        keyword = self.poi_keyword_edit.text().strip()
        city = self.poi_city_edit.text().strip()
        key = self.amap_key_edit.text().strip()
        if not key:
            QMessageBox.warning(self, "缺少高德 Key", "请先填写高德 Web 服务 API Key（amap_key），或手动输入地址与经纬度。")
            return False
        if not keyword:
            QMessageBox.warning(self, "缺少关键词", "请输入要搜索的地点关键词。")
            return False

        return self._start_job(
            "搜索地点",
            lambda _log: logic.run_place_search_job(keyword, key, city),
            self._on_places_found,
        )

    def _on_places_found(self, candidates: list) -> None:
        self.last_search_candidates = list(candidates)
        self.poi_list.clear()
        for index, cand in enumerate(candidates):
            item = QListWidgetItem(f"{cand.to_display()}  ({cand.lng:.6f},{cand.lat:.6f})")
            item.setData(Qt.UserRole, index)
            self.poi_list.addItem(item)
        if candidates:
            self.poi_list.setCurrentRow(0)
            self.status_label.setText(f"找到 {len(candidates)} 个地点")
        else:
            self.status_label.setText("未找到地点")
            self._append_ui_log("未找到匹配的地点：请检查关键词、高德 Key 是否开通 Web 服务权限。")

    def apply_selected_place(self) -> bool:
        item = self.poi_list.currentItem()
        if item is None or not self.last_search_candidates:
            QMessageBox.information(self, "未选择地点", "请先搜索并选中一个地点。")
            return False
        cand = self.last_search_candidates[item.data(Qt.UserRole)]
        address = cand.name if (not cand.address or cand.name in cand.address) else f"{cand.address}{cand.name}"
        self.address_edit.setText(address)
        self.location_edit.setText(f"{cand.lng:.6f},{cand.lat:.6f}")
        self.status_label.setText("已填入地点（未保存）")
        self._append_ui_log(f"已填入地点：{address} ({self.location_edit.text()})，点击“保存配置”后生效。")
        return True

    def upload_picture(self) -> bool:
        username = self.username_edit.text().strip()
        password = self.password_edit.text()
        schoolid = self.schoolid_edit.text().strip()
        if not username or not password:
            QMessageBox.warning(self, "无法上传", "请先填写账号和密码。")
            return False
        filepath, _ = QFileDialog.getOpenFileName(
            self, "选择打卡照片", "", "图片文件 (*.jpg *.jpeg *.png *.gif *.webp *.bmp)"
        )
        if not filepath:
            return False

        return self._start_job(
            "上传图片",
            lambda log: logic.run_upload_picture_job(username, password, schoolid, filepath, log),
            self._on_picture_uploaded,
        )

    def _on_picture_uploaded(self, objectid: str) -> None:
        existing = self.parse_picture_ids(self.picture_edit.text())
        if objectid not in existing:
            existing.append(objectid)
        self.picture_edit.setText(",".join(existing))
        self.status_label.setText("图片已上传（待保存配置）")
        self._log_both(f"图片上传成功，objectid={objectid}（已加入 pictureAry，点击“保存配置”生效）")
        self._show_message(QMessageBox.Information, "上传成功", f"图片 ID：{objectid}\n\n已填入 pictureAry，请点击“保存配置”写入配置。")

    # ------------------------------------------------------------------ #
    # 日志与提示辅助
    # ------------------------------------------------------------------ #
    @staticmethod
    def _last_error_path() -> str:
        return os.path.join(paths.LOG_DIR, "last_error.txt")

    def refresh_logs(self) -> None:
        err_path = self._last_error_path()
        try:
            with open(err_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
            self.last_error_view.setPlainText(content or "（文件为空）")
        except FileNotFoundError:
            self.last_error_view.setPlainText("（暂无静默打卡错误记录）")
        except OSError as exc:
            self.last_error_view.setPlainText(f"读取失败：{exc}")

    def load_today_log_file(self) -> bool:
        import time
        log_path = os.path.join(paths.LOG_DIR, f"checkin_{time.strftime('%Y-%m-%d')}.log")
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            self._append_ui_log(f"今日日志文件尚不存在：{log_path}")
            return False
        except OSError as exc:
            self._append_ui_log(f"读取日志失败：{exc}")
            return False
        if text.strip():
            self.log_view.appendPlainText(text.rstrip())
        return True

    def clear_last_error(self) -> None:
        try:
            os.remove(self._last_error_path())
        except FileNotFoundError:
            pass
        except OSError as exc:
            QMessageBox.warning(self, "清除失败", str(exc))
            return
        self.refresh_logs()

    def open_log_dir(self) -> None:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(paths.LOG_DIR))

    def _show_message(self, icon: QMessageBox.Icon, title: str, text: str) -> None:
        box = QMessageBox(self)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setText(text)
        box.setStandardButtons(QMessageBox.Ok)
        box.exec_()

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, "任务执行中", "后台网络任务尚未结束，请等待任务完成后再关闭窗口。")
            event.ignore()
            return
        event.accept()
