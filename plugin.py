# -*- coding: utf-8 -*-
"""QGIS 插件生命周期：加载/卸载时注册/移除 Processing Provider。"""
from qgis.core import Qgis, QgsApplication, QgsMessageLog

from . import sector_direction_line as core
from .provider import SectorDirectionLineProvider


class SectorDirectionLinePlugin:
    """标准 QGIS Python 插件类。"""

    def __init__(self, iface):
        self.iface = iface
        self.provider = None

    def initProcessing(self):
        if self.provider is None:
            self.provider = SectorDirectionLineProvider()
            QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self):
        self.initProcessing()
        # 标准算法对话框中「选择数据 / 线状图层 / 输出要素」的横排布局。
        install = getattr(core, "install_compact_panel", None)
        if install is not None:
            try:
                install()
            except Exception as exc:
                QgsMessageLog.logMessage(
                    "紧凑面板安装失败，将使用 QGIS 原生对话框：%s" % exc,
                    "sector_direction_line", Qgis.MessageLevel.Warning)

    def unload(self):
        uninstall = getattr(core, "uninstall_compact_panel", None)
        if uninstall is not None:
            uninstall()
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None
