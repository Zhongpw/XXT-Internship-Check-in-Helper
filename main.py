"""
GUI 入口 — 由「打卡助手.exe」（build/gui.spec）构建目标引用。

本文件及 gui/ 包顶部会 import PyQt5，绝不能被 silent_main.py 导入，
以保证后台静默打卡 exe 不打包 Qt 依赖。

运行：
    python main.py
"""
import os
import sys

# 把项目根加入 sys.path，确保 core/ 与 gui/ 可被导入
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from gui.main_window import MainWindow


def main() -> int:
    # 必须在 QApplication 实例化前设置高 DPI 属性
    if hasattr(Qt, "AA_EnableHighDpiScaling"):
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    if hasattr(Qt, "AA_UseHighDpiPixmaps"):
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(sys.argv)
    app.setApplicationName("学习通实习打卡助手")
    app.setOrganizationName("ChaoXingshixidaka")

    window = MainWindow()
    window.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
