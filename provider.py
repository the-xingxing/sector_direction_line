# -*- coding: utf-8 -*-
"""QGIS Processing Provider：向处理工具箱注册扇形判定算法。"""
import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .sector_algorithm import SectorDirectionLineAlgorithm


class SectorDirectionLineProvider(QgsProcessingProvider):
    """Provider id: sector_direction_line."""

    def id(self):
        return "sector_direction_line"

    def name(self):
        return "扇形方向线路判定"

    def longName(self):
        return "扇形方向线路判定"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))

    def loadAlgorithms(self):
        self.addAlgorithm(SectorDirectionLineAlgorithm())
