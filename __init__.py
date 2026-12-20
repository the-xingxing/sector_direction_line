# -*- coding: utf-8 -*-
"""扇形朝向线状图层判定 — QGIS 插件入口。"""


def classFactory(iface):
    """QGIS 加载/重载插件时调用，返回插件实例。"""
    from .plugin import SectorTowardLinePlugin

    return SectorTowardLinePlugin(iface)
