# -*- coding: utf-8 -*-
"""
根据所选数据的经度、纬度、方向字段，与线状图层判定 相交 / 平行 / 分叉。

思路：
1. 每个要素以经度、纬度（投影后）为起点，按方向字段生成射线；方向字段两侧按
   「边界容差」展开成极窄波瓣；要素自身的面几何（扇形仅为呈现效果）不参与计算。
2. 先按要素点到线状图层的最短距离 ≤ 最大距离筛选候选线段；候选线段与射线（含边界容差）相交 -> 相交（取最近的相交线）。
3. 未相交，且候选线段中某条线路的走向与射线夹角 ≤ 平行阈值 -> 平行。
4. 未相交、不平行，但存在候选线段 -> 分叉（射线与线路背离）。
5. 最大距离内无候选线段 -> 远距离(不取)；线图层无有效线段 -> 方向内无线；坐标/方向字段缺失或非法 -> 数据无效。

本模块只提供 QGIS 处理插件的判定逻辑与结果字段，由算法写入 Processing 输出图层。
"""
from __future__ import annotations

import collections
import math

import numpy as np


# --------------------------------------------------------------------------- #
# 输出类别：相交 / 平行 / 分叉（横排复选框参数与控件）
# --------------------------------------------------------------------------- #
_CAT_ORDER = ("相交", "平行", "分叉")


def parse_cats(value):
    """把输出类别参数值解析为元组；支持字符串（逗号/顿号/分号/空格分隔）或列表。"""
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        s = str(value).strip()
        for sep in ("，", "、", "；", ";", " "):
            s = s.replace(sep, ",")
        items = s.split(",")
    out = []
    for it in items:
        it = str(it).strip()
        if it and it not in out:
            out.append(it)
    return tuple(out)


try:
    from qgis.core import QgsProcessingParameterString

    class OutputCatsParameter(QgsProcessingParameterString):
        """自定义参数：值为逗号分隔的类别串，由横向复选框控件读写。"""

        def __init__(self, name="", description="输出类别", defaultValue="相交"):
            super().__init__(name, description, defaultValue=defaultValue)

        def type(self):
            return "output_cats"

        def checkValueIsAcceptable(self, value, context=None):
            # 允许空值/任意文本通过参数校验，由算法给出明确的中文类别错误提示
            return True

        def clone(self):
            copy = OutputCatsParameter(self.name(), self.description(),
                                       self.defaultValue() or "相交")
            copy.setMetadata(dict(self.metadata()))
            try:
                copy.setFlags(self.flags())
                copy.setHelp(self.help())
            except Exception:
                pass
            return copy
except ImportError:  # 纯脚本环境不影响核心算法
    OutputCatsParameter = None


try:
    from processing.gui.wrappers import (
        WidgetWrapper,
        FeatureSourceWidgetWrapper,
        DIALOG_STANDARD,
        DIALOG_BATCH,
        DIALOG_MODELER,
    )
    from qgis.core import (
        QgsProcessingParameterDefinition,
        QgsProcessingParameterField,
        QgsProcessingOutputString,
        QgsFieldProxyModel,
        QgsProcessingUtils,
        QgsProcessingFeatureSourceDefinition,
        QgsVectorLayer,
        Qgis,
    )
    from qgis.gui import QgsFieldComboBox, QgsDoubleSpinBox
    from qgis.PyQt.QtWidgets import (
        QWidget, QHBoxLayout, QCheckBox, QLineEdit, QLabel, QComboBox,
    )

    # 紧凑面板：所有自绘参数都用「标签 + 控件」同一行的横向布局。
    # 用于对齐左侧标签的参考文字（面板中最长的参数名）。
    _LABEL_REF = "最大距离"
    _SECTOR_ALGORITHM_ID = "sector_direction_line:sector_direction_line"

    def _compact_label(text):
        label = QLabel(text)
        width = max(int(label.fontMetrics().horizontalAdvance(_LABEL_REF)) + 12, 84)
        label.setMinimumWidth(width)
        return label

    def _compact_row(description, control):
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        label = _compact_label(description)
        label.setBuddy(control)
        lay.addWidget(label)
        lay.addWidget(control, 1)
        return box

    def _placeholder_label():
        # QGIS 旧式 wrapper 约定 label=None 时控件自身须支持 setText；
        # 这里返回一个隐藏的零尺寸占位标签，真正的标签已画在紧凑行内部。
        label = QLabel()
        label.setFixedSize(0, 0)
        label.setVisible(False)
        return label

    class CompactFeatureSourceWidgetWrapper(FeatureSourceWidgetWrapper):
        """图层源参数：标签在左、QGIS 原生图层选择控件在右，同一行显示。"""

        def createWidget(self, *args, **kwargs):
            inner = super().createWidget(*args, **kwargs)
            if self.dialogType == DIALOG_BATCH:
                # 批处理父类的 value()/setValue() 直接依赖 self.widget 为内部面板，
                # 不能再包一层紧凑行，否则取值时会崩溃；批处理表格列头已带参数名。
                return inner
            if self.dialogType == DIALOG_STANDARD:
                # 标准面板不需要「Selected features only」选项：默认取消并隐藏。
                # 保留复选框对象，避免 QGIS 内部仍持有其指针时失效。
                for checkbox in inner.findChildren(QCheckBox):
                    checkbox.setChecked(False)
                    checkbox.hide()
            return _compact_row(self.parameterDefinition().description(), inner)

        def createLabel(self):
            if self.dialogType == DIALOG_BATCH:
                return None
            # 面板只保留紧凑行；隐藏占位标签避免标签另占一层。
            return _placeholder_label()

    class OutputCatsWidgetWrapper(WidgetWrapper):
        """输出类别：标签 + 相交 / 平行 / 分叉三个复选框，同一行横向排列。"""

        def createWidget(self):
            self._checks = {}
            self._edit = None
            if self.dialogType == DIALOG_BATCH:
                # 批处理表格列头已带参数名，直接返回输入框避免重复标签。
                self._edit = QLineEdit()
                self._edit.textChanged.connect(
                    lambda *_a: self.widgetValueHasChanged.emit(self))
                return self._edit
            box = QWidget()
            lay = QHBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(8)
            lay.addWidget(_compact_label(self.parameterDefinition().description()))
            if self.dialogType != DIALOG_STANDARD:
                # 模型器：用可编辑文本框输入逗号分隔的类别。
                self._edit = QLineEdit()
                self._edit.textChanged.connect(
                    lambda *_a: self.widgetValueHasChanged.emit(self))
                lay.addWidget(self._edit, 1)
                return box
            inner = QWidget()
            row = QHBoxLayout(inner)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(18)
            for cat in _CAT_ORDER:
                cb = QCheckBox(cat)
                cb.setChecked(cat == "相交")
                cb.toggled.connect(
                    lambda *_a: self.widgetValueHasChanged.emit(self))
                row.addWidget(cb)
                self._checks[cat] = cb
            row.addStretch(1)
            lay.addWidget(inner, 1)
            return box

        def setValue(self, value):
            if self._edit is not None:
                self._edit.setText(",".join(parse_cats(value)))
                return
            if value is None:
                return
            cats = set(parse_cats(value))
            for cat, cb in self._checks.items():
                cb.blockSignals(True)
                cb.setChecked(cat in cats)
                cb.blockSignals(False)

        def value(self):
            if self._edit is not None:
                return ",".join(parse_cats(self._edit.text()))
            return ",".join(cat for cat in _CAT_ORDER if self._checks[cat].isChecked())

        def createLabel(self):
            if self.dialogType == DIALOG_BATCH:
                return None
            # 真正的标签在紧凑行内部，返回隐藏占位避免再占一行。
            return _placeholder_label()

    class CompactNumberWidgetWrapper(WidgetWrapper):
        """数值参数：标签在左，带上下调节箭头的数值框在右，同一行显示。"""

        def createWidget(self, decimals=2, step=1.0):
            param = self.parameterDefinition()
            self._spin = None
            self._edit = None
            self._modeler_panel = None
            if self.dialogType == DIALOG_MODELER:
                # 模型器：复用 QGIS 原生输入面板，支持表达式、模型参数与上游输出引用。
                from processing.gui.NumberInputPanel import ModelerNumberInputPanel
                panel = ModelerNumberInputPanel(param, self.dialog)
                panel.hasChanged.connect(
                    lambda *_a: self.widgetValueHasChanged.emit(self))
                self._modeler_panel = panel
                return _compact_row(param.description(), panel)
            if self.dialogType not in (DIALOG_STANDARD, DIALOG_BATCH):
                edit = QLineEdit()
                edit.textChanged.connect(
                    lambda *_a: self.widgetValueHasChanged.emit(self))
                self._edit = edit
                return _compact_row(param.description(), edit)
            spin = QgsDoubleSpinBox()
            spin.setDecimals(int(decimals))
            try:
                if param.maximum() is not None:
                    spin.setMaximum(float(param.maximum()))
                else:
                    spin.setMaximum(1e12)
                if param.minimum() is not None:
                    spin.setMinimum(float(param.minimum()))
                else:
                    spin.setMinimum(-1e12)
            except (AttributeError, TypeError, ValueError):
                spin.setMaximum(1e12)
                spin.setMinimum(0.0)
            spin.setSingleStep(float(step))
            if param.defaultValue() is not None:
                spin.setValue(float(param.defaultValue()))
            spin.valueChanged.connect(
                lambda *_a: self.widgetValueHasChanged.emit(self))
            self._spin = spin
            if self.dialogType == DIALOG_BATCH:
                # 批处理表格列头已带参数名，直接返回数值框。
                return spin
            return _compact_row(param.description(), spin)

        def setValue(self, value):
            if value is None:
                return
            if self._modeler_panel is not None:
                try:
                    self._modeler_panel.setValue(value)
                except Exception:
                    self._modeler_panel.setValue(str(value))
            elif self._spin is not None:
                try:
                    self._spin.setValue(float(value))
                except (TypeError, ValueError):
                    pass
            elif self._edit is not None:
                self._edit.setText(str(value))

        def value(self):
            if self._modeler_panel is not None:
                return self._modeler_panel.getValue()
            if self._spin is not None:
                return float(self._spin.value())
            if self._edit is not None:
                text = self._edit.text().strip()
                try:
                    return float(text)
                except ValueError:
                    return text
            return None

        def createLabel(self):
            if self.dialogType == DIALOG_BATCH:
                return None
            return _placeholder_label()

    class CompactFieldWidgetWrapper(WidgetWrapper):
        """字段参数：标签在左、数值型字段下拉在右，同一行显示；随选择数据联动刷新。"""

        def __init__(self, param, dialog, row=0, col=0, **kwargs):
            super().__init__(param, dialog, row, col, **kwargs)
            from processing.tools import dataobjects
            self.context = dataobjects.createContext()

        def createWidget(self):
            self._layer = None
            self._combo = None
            param = self.parameterDefinition()
            if self.dialogType in (DIALOG_STANDARD, DIALOG_BATCH):
                combo = QgsFieldComboBox()
                # 始终允许空值，避免自动替选第一个数值字段；由用户显式选择。
                if hasattr(combo, "setAllowEmptyFieldName"):
                    combo.setAllowEmptyFieldName(True)
                dt = param.dataType()
                if dt == QgsProcessingParameterField.DataType.Numeric:
                    combo.setFilters(QgsFieldProxyModel.Filter.Numeric)
                elif dt == QgsProcessingParameterField.DataType.String:
                    combo.setFilters(QgsFieldProxyModel.Filter.String)
                elif dt == QgsProcessingParameterField.DataType.DateTime:
                    combo.setFilters(QgsFieldProxyModel.Filter.Date
                                     | QgsFieldProxyModel.Filter.Time)
                combo.fieldChanged.connect(
                    lambda *_a: self.widgetValueHasChanged.emit(self))
            else:
                # 模型器允许引用上游输出与表达式，使用带选项的可编辑下拉框。
                combo = QComboBox()
                combo.setEditable(True)
                fields = self.dialog.getAvailableValuesOfType(
                    [QgsProcessingParameterField, QgsProcessingParameterString],
                    [QgsProcessingOutputString])
                for f in fields:
                    combo.addItem(self.dialog.resolveValueDescription(f), f)
                combo.setCurrentIndex(-1)
                combo.currentTextChanged.connect(
                    lambda *_a: self.widgetValueHasChanged.emit(self))
            self._combo = combo
            if self.dialogType == DIALOG_BATCH:
                # 批处理表格列头已带参数名，直接返回字段下拉。
                return combo
            return _compact_row(param.description(), combo)

        def createLabel(self):
            if self.dialogType == DIALOG_BATCH:
                return None
            return _placeholder_label()

        def postInitialize(self, wrappers):
            parent_name = self.parameterDefinition().parentLayerParameterName()
            for wrapper in wrappers:
                if wrapper.parameterDefinition().name() == parent_name:
                    if wrapper is self:
                        break
                    if self.dialogType in (DIALOG_STANDARD, DIALOG_BATCH):
                        self._setLayerFromValue(wrapper.parameterValue())
                        wrapper.widgetValueHasChanged.connect(self._onParentChanged)
                    break

        def _onParentChanged(self, wrapper):
            self._setLayerFromValue(wrapper.parameterValue())

        def _setLayerFromValue(self, layer):
            if isinstance(layer, QgsProcessingFeatureSourceDefinition):
                src = layer.source
                if hasattr(src, "valueAsString"):
                    layer, _ok = src.valueAsString(self.context.expressionContext())
                else:
                    layer = src
            if isinstance(layer, str):
                if not layer:
                    layer = None
                else:
                    layer = QgsProcessingUtils.mapLayerFromString(layer, self.context)
                    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
                        try:
                            self.dialog.messageBar().clearWidgets()
                            self.dialog.messageBar().pushMessage(
                                "", "无法加载所选图层，字段列表无法更新",
                                level=Qgis.MessageLevel.Warning, duration=5)
                        except Exception:
                            pass
                        return
            self._layer = layer
            self.refreshItems()

        def refreshItems(self):
            if self._combo is None:
                return
            self._combo.setLayer(self._layer)
            # 清空当前选择，不自动替选；仅在参数显式设置了默认值时才回填。
            self._combo.setCurrentIndex(-1)
            if self.parameterDefinition().defaultValue() is not None:
                self.setValue(self.parameterDefinition().defaultValue())

        def setValue(self, value):
            if value is None:
                return
            if self.dialogType in (DIALOG_STANDARD, DIALOG_BATCH):
                self._combo.setField(str(value))
            else:
                self.setComboValue(value, combobox=self._combo)

        def value(self):
            if self._combo is None:
                return None
            optional = bool(
                self.parameterDefinition().flags()
                & QgsProcessingParameterDefinition.Flag.FlagOptional)
            if self.dialogType in (DIALOG_STANDARD, DIALOG_BATCH):
                f = self._combo.currentField()
                if not f:
                    return None if optional else ""
                return f
            text = self._combo.currentText().strip()
            if not text:
                return None if optional else ""
            idx = self._combo.findText(text)
            if idx >= 0:
                data = self._combo.itemData(idx)
                if data is not None:
                    return data
            return text

    # ------------------------------------------------------------------ #
    # QGIS 标准算法对话框把「输出要素」作为 destination 单独创建原生控件，
    # 不读取参数 metadata 里的 widget_wrapper。这里仅在打开本算法对话框时，
    # 把该输出控件的标签和选择框重排为同一行；其他算法、批处理与
    # qgis_process 均不受影响。卸载插件时恢复原始方法。
    # ------------------------------------------------------------------ #
    _PANEL_PATCH_WRAPPER = None
    _PANEL_PATCH_BASE = None

    def _compact_source_layer_rows(panel):
        """将已由 QGIS 创建的输出原生控件移入「标签 + 控件」横排。"""
        algorithm = panel.algorithm()
        if algorithm is None or algorithm.id() != _SECTOR_ALGORITHM_ID:
            return
        wrapper = panel.wrappers.get("OUTPUT")
        if wrapper is None:
            return
        label = wrapper.wrappedLabel()
        widget = wrapper.wrappedWidget()
        if label is None or widget is None:
            return
        # 真实参数布局在滚动区的内容页上；panel.layout() 只是外层滚动区。
        page = label.parentWidget()
        layout = page.layout() if page is not None else None
        if (page is None or layout is None
                or widget.parentWidget() is not page
                or page.objectName() == "sectorDirectionLineOutputRow"):
            return
        # 只在仍由本面板的原纵向布局管理时重排，避免重复调用破坏布局。
        index = layout.indexOf(label)
        if index < 0 or layout.indexOf(widget) < 0:
            return
        layout.removeWidget(label)
        layout.removeWidget(widget)
        row = QWidget()
        row.setObjectName("sectorDirectionLineOutputRow")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(8)
        # 复用原生标签对象，保留 QGIS 对标签的启用/禁用管理。
        ref_width = max(int(label.fontMetrics().horizontalAdvance(_LABEL_REF)) + 12, 84)
        label.setMinimumWidth(ref_width)
        label.setBuddy(widget)
        row_layout.addWidget(label)
        row_layout.addWidget(widget, 1)
        layout.insertWidget(index, row)

    def install_compact_panel():
        """为标准算法对话框安装输出行重排；重复调用安全。"""
        global _PANEL_PATCH_WRAPPER, _PANEL_PATCH_BASE
        if _PANEL_PATCH_WRAPPER is not None:
            return
        from processing.gui.ParametersPanel import ParametersPanel

        current = ParametersPanel.initWidgets
        # 兼容重载时上一模块实例遗留的包装方法：直接取其真实原始方法。
        base = getattr(current, "_sector_direction_line_original", current)

        def initWidgets(self):
            base(self)
            # 兼容性保护：该补丁对所有 Processing 对话框生效，
            # 任何内部 API 差异都不能让其它算法对话框打不开。
            try:
                _compact_source_layer_rows(self)
            except Exception:
                pass

        initWidgets._sector_direction_line_original = base
        ParametersPanel.initWidgets = initWidgets
        _PANEL_PATCH_WRAPPER = initWidgets
        _PANEL_PATCH_BASE = base

    def uninstall_compact_panel():
        """卸载插件时撤销自己安装的方法，不影响其他插件后续改动。"""
        global _PANEL_PATCH_WRAPPER, _PANEL_PATCH_BASE
        if _PANEL_PATCH_WRAPPER is None:
            return
        try:
            from processing.gui.ParametersPanel import ParametersPanel

            if ParametersPanel.initWidgets is _PANEL_PATCH_WRAPPER:
                ParametersPanel.initWidgets = _PANEL_PATCH_BASE
        except Exception:
            pass
        finally:
            _PANEL_PATCH_WRAPPER = None
            _PANEL_PATCH_BASE = None

except ImportError:  # 无 Processing GUI（如 qgis_process 命令行）时无需控件
    pass


# --------------------------------------------------------------------------- #
# QGIS 导入（延迟导入，便于单元测试只测纯函数）
# --------------------------------------------------------------------------- #
def _qgis_api():
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsDistanceArea,
        QgsPointXY,
        QgsProject,
    )
    return dict(
        CRS=QgsCoordinateReferenceSystem,
        CT=QgsCoordinateTransform,
        Pt=QgsPointXY,
        Proj=QgsProject,
        DA=QgsDistanceArea,
    )


# --------------------------------------------------------------------------- #
# 字段解析：显式字段优先；调用方未提供时按字段名自动识别
# --------------------------------------------------------------------------- #
_LON_HINTS = ("longitude", "经度", "lon", "lng", "long", "x", "jd")
_LAT_HINTS = ("latitude", "纬度", "lat", "y", "wd")
_AZ_HINTS = ("azimuth", "方位角", "方向角", "bearing", "指向角",
             "天线方位角", "波瓣方位角", "az", "direction", "dir", "angle")
_LINE_HINTS = ("线路名", "线路名称", "线路线名", "路线名", "线名", "线路",
               "linename", "line_name", "name", "名称")
_LINE_NAME_EXCLUDE = ("长度", "编号", "代码", "等级", "宽度", "类型",
                      "id", "code", "length", "len", "type", "width", "num")


def _norm_field(name):
    s = str(name).strip().lower()
    for ch in " _-()（）[]【】°":
        s = s.replace(ch, "")
    return s


def _pick_field(field_names, hints):
    """按候选名（先精确后包含，按 hints 顺序）匹配字段名；无匹配返回空串。"""
    normed = [(fn, _norm_field(fn)) for fn in field_names]
    for hint in hints:
        h = _norm_field(hint)
        for fn, nm in normed:
            if nm == h:
                return fn
        if len(h) >= 2:
            for fn, nm in normed:
                if h in nm:
                    return fn
    return ""


def _detect_line_name_field(field_names):
    """识别线状图层的线路名字段；排除长度/编号/代码等明显非名称字段。"""
    normed = [(fn, _norm_field(fn)) for fn in field_names]
    for hint in _LINE_HINTS:
        h = _norm_field(hint)
        for fn, nm in normed:
            if nm == h:
                return fn
    for hint in _LINE_HINTS:
        h = _norm_field(hint)
        if len(h) < 2:
            continue
        for fn, nm in normed:
            if h not in nm:
                continue
            if any(ex in nm for ex in _LINE_NAME_EXCLUDE):
                continue
            return fn
    return ""


def _detect_fields(layer, lon_field="", lat_field="", az_field=""):
    """定位所选数据的经度/纬度/方向字段。

    显式传入的字段优先并校验存在；未传入的字段按字段名自动匹配兜底。
    缺失或冲突时报错并列出可用字段。
    """
    names = [fld.name() for fld in layer.fields()]
    explicit = {"经度": lon_field or "", "纬度": lat_field or "", "方向": az_field or ""}
    wrong = [label + "=" + f for label, f in explicit.items() if f and f not in names]
    if wrong:
        raise ValueError("指定的字段在所选数据中不存在：%s；可用字段：%s"
                         % ("、".join(wrong), "、".join(names)))
    lon_f = explicit["经度"] or _pick_field(names, _LON_HINTS)
    lat_f = explicit["纬度"] or _pick_field(names, _LAT_HINTS)
    az_f = explicit["方向"] or _pick_field(names, _AZ_HINTS)
    missing = [label for label, f in (("经度", lon_f), ("纬度", lat_f), ("方向", az_f)) if not f]
    if missing:
        raise ValueError("所选数据缺少字段：%s；可用字段：%s"
                         % ("、".join(missing), "、".join(names)))
    if len({lon_f, lat_f, az_f}) < 3:
        raise ValueError("经度/纬度/方向字段识别冲突：%s / %s / %s（可用字段：%s）"
                         % (lon_f, lat_f, az_f, "、".join(names)))
    return lon_f, lat_f, az_f


# --------------------------------------------------------------------------- #
# 纯几何（numpy 向量化）
# --------------------------------------------------------------------------- #
def _layer_crs(layer):
    """兼容 QgsVectorLayer 与 QgsProcessingFeatureSource 的 CRS 获取。"""
    fn = getattr(layer, "crs", None)
    if callable(fn):
        return fn()
    return layer.sourceCrs()


def auto_utm_epsg(lon, lat):
    """由经纬度自动给出 UTM 带号 EPSG（180° 归并到 60 带，避免误入 UPS）。"""
    lon = float(lon)
    if lon >= 180.0:
        lon = 179.999999
    elif lon < -180.0:
        lon = -180.0
    zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    zone = min(max(zone, 1), 60)
    return (32600 if lat >= 0 else 32700) + zone


def _line_geometry_type(QgsWkbTypes):
    """兼容 QGIS 3.30 前后不同的线几何类型枚举名。"""
    geometry_type = QgsWkbTypes.GeometryType
    line_type = getattr(geometry_type, "Line", None)
    if line_type is not None:
        return line_type
    return getattr(geometry_type, "LineGeometry")


def _line_parts_of_geometry(g, QgsWkbTypes):
    """递归展开各种线几何（含多部件、曲线、GeometryCollection）为折线列表。"""
    if g is None or g.isNull() or g.isEmpty():
        return []
    wkb = g.wkbType()
    flat = QgsWkbTypes.flatType(wkb)
    if (QgsWkbTypes.isMultiType(wkb)
            or flat == QgsWkbTypes.Type.GeometryCollection):
        parts = []
        for sub in g.asGeometryCollection():
            parts.extend(_line_parts_of_geometry(sub, QgsWkbTypes))
        return parts
    if QgsWkbTypes.geometryType(flat) == _line_geometry_type(QgsWkbTypes):
        pl = g.asPolyline()
        return [pl] if pl else []
    return []


def _segments_of_layer(layer, tr, line_name_field, feedback=None):
    """读取线图层，按线路名分组为 numpy 线段数组。"""
    from qgis.core import QgsGeometry, QgsWkbTypes, QgsCsException
    if not tr.isValid():
        raise ValueError("线状图层的坐标系转换无效，无法读取线状图层")
    field_names = [fld.name() for fld in layer.fields()]
    use_name = bool(line_name_field) and line_name_field in field_names
    groups = collections.defaultdict(list)
    skipped = 0
    for idx, f in enumerate(layer.getFeatures()):
        if feedback is not None and (idx & 127) == 0 and feedback.isCanceled():
            raise ValueError("处理已取消")
        g = QgsGeometry(f.geometry())
        if g is None or g.isNull() or g.isEmpty():
            skipped += 1
            continue
        try:
            err = g.transform(tr)
        except QgsCsException:
            skipped += 1
            continue
        if err != 0 or g.isNull() or g.isEmpty():
            skipped += 1
            continue
        nm = str(f[line_name_field]) if use_name and f[line_name_field] not in (None, "") else "线"
        parts = _line_parts_of_geometry(g, QgsWkbTypes)
        added = 0
        for part in parts:
            if part is None or len(part) < 2:
                continue
            for i in range(len(part) - 1):
                x1, y1 = part[i].x(), part[i].y()
                x2, y2 = part[i + 1].x(), part[i + 1].y()
                if (not all(math.isfinite(v) for v in (x1, y1, x2, y2))
                        or (x1 == x2 and y1 == y2)):
                    continue
                groups[nm].append((x1, y1, x2, y2))
                added += 1
        if added == 0:
            skipped += 1
    if skipped and feedback is not None:
        feedback.pushWarning("线状图层有 %d 个要素几何为空、不是有效线或坐标转换失败，已跳过" % skipped)
    out = {}
    for nm, segs in groups.items():
        S = np.asarray(segs, dtype=np.float64)
        ax, ay, bx, by = S[:, 0], S[:, 1], S[:, 2], S[:, 3]
        ex, ey = bx - ax, by - ay
        out[nm] = dict(ax=ax, ay=ay, ex=ex, ey=ey, e2=ex * ex + ey * ey)
    return out


def _clip_cone(G, px, py, lo_deg, hi_deg):
    """把线段裁剪进以站点为顶点、角度 [lo,hi] 的圆锥（绝对方位角）。
    返回 (d, qx, qy, ex, ey)，d=最近距离（不在锥内为 inf）。"""
    lo = math.radians(lo_deg)
    hi = math.radians(hi_deg)
    clo, slo = math.cos(lo), math.sin(lo)
    chi, shi = math.cos(hi), math.sin(hi)
    ux = G["ax"] - px
    uy = G["ay"] - py
    EX, EY, E2 = G["ex"], G["ey"], G["e2"]
    s0 = np.zeros(len(EX))
    s1 = np.ones(len(EX))
    # 圆锥 = 两个半平面的交：位于 lo 边界顺时针侧、且位于 hi 边界逆时针侧
    for ca, ce in ((ux * clo - uy * slo, EX * clo - EY * slo),
                   (uy * shi - ux * chi, EY * shi - EX * chi)):
        pos = ce > 1e-12
        neg = ce < -1e-12
        s0 = np.where(pos, np.maximum(s0, -ca / np.where(pos, ce, 1.0)), s0)
        s1 = np.where(neg, np.minimum(s1, -ca / np.where(neg, ce, -1.0)), s1)
        bad = (np.abs(ce) <= 1e-12) & (ca < 0)
        s0 = np.where(bad, 2.0, s0)
        s1 = np.where(bad, -2.0, s1)
    ok = s0 <= s1 + 1e-12
    sstar = -(ux * EX + uy * EY) / np.where(E2 > 1e-12, E2, 1.0)
    sc = np.clip(sstar, s0, s1)
    qx = ux + sc * EX
    qy = uy + sc * EY
    d = np.hypot(qx, qy)
    d = np.where(ok, d, np.inf)
    return d, qx, qy, EX, EY


# --------------------------------------------------------------------------- #
# 空间网格索引（大数据加速）
# --------------------------------------------------------------------------- #
def _build_grid(ax, ay, ex, ey, e2, cell_size, x0, y0):
    """把线段建成网格索引：每格存线段索引（跨格线段重复登记）。"""
    ax = np.asarray(ax, dtype=np.float64)
    ay = np.asarray(ay, dtype=np.float64)
    ex = np.asarray(ex, dtype=np.float64)
    ey = np.asarray(ey, dtype=np.float64)
    bx = ax + ex
    by = ay + ey
    ix0 = np.floor((np.minimum(ax, bx) - x0) / cell_size).astype(np.int64)
    ix1 = np.floor((np.maximum(ax, bx) - x0) / cell_size).astype(np.int64)
    iy0 = np.floor((np.minimum(ay, by) - y0) / cell_size).astype(np.int64)
    iy1 = np.floor((np.maximum(ay, by) - y0) / cell_size).astype(np.int64)
    nx = (ix1 - ix0 + 1)
    ny = (iy1 - iy0 + 1)
    counts = nx * ny
    n = len(ax)
    total = int(counts.sum())
    seg_id = np.repeat(np.arange(n), counts)
    starts = np.cumsum(counts) - counts
    off = np.arange(total) - np.repeat(starts, counts)
    nxr = np.repeat(nx, counts)
    cx = np.repeat(ix0, counts) + (off % nxr)
    cy = np.repeat(iy0, counts) + (off // nxr)
    order = np.lexsort((cx, cy))
    cx = cx[order]
    cy = cy[order]
    seg_id = seg_id[order]
    newgrp = np.ones(len(cx), dtype=bool)
    if len(cx) > 1:
        newgrp[1:] = (cx[1:] != cx[:-1]) | (cy[1:] != cy[:-1])
    grp_start = np.nonzero(newgrp)[0]
    cell_ix = cx[grp_start].astype(np.int64)
    cell_iy = cy[grp_start].astype(np.int64)
    ptr = np.append(grp_start, len(cx)).astype(np.int64)
    xmin = x0 + cell_ix * cell_size
    ymin = y0 + cell_iy * cell_size
    pairs = list(zip(cell_ix.tolist(), cell_iy.tolist()))
    return dict(
        ax=ax, ay=ay, ex=ex, ey=ey, e2=np.asarray(e2, dtype=np.float64),
        cell_size=float(cell_size),
        x0=float(x0), y0=float(y0),
        xmin=xmin, xmax=xmin + cell_size, ymin=ymin, ymax=ymin + cell_size,
        ptr=ptr, segs=seg_id.astype(np.int64),
        cell_ix=cell_ix, cell_iy=cell_iy,
        cell_map={k: i for i, k in enumerate(pairs)},
    )


def _cells_in_index_box(grid, ix0, ix1, iy0, iy1):
    """返回行列号落在 [ix0,ix1]×[iy0,iy1] 内的网格格子编号。"""
    ix0, ix1, iy0, iy1 = int(ix0), int(ix1), int(iy0), int(iy1)
    if ix0 > ix1 or iy0 > iy1:
        return np.empty(0, dtype=np.int64)
    area = (ix1 - ix0 + 1) * (iy1 - iy0 + 1)
    ncell = len(grid["cell_map"])
    if area <= 4096 or area * 4 < ncell:
        cmap = grid["cell_map"]
        found = []
        for iy in range(iy0, iy1 + 1):
            for ix in range(ix0, ix1 + 1):
                idx = cmap.get((ix, iy))
                if idx is not None:
                    found.append(idx)
        return np.asarray(found, dtype=np.int64)
    ixs = grid["cell_ix"]
    iys = grid["cell_iy"]
    mask = (ixs >= ix0) & (ixs <= ix1) & (iys >= iy0) & (iys <= iy1)
    return np.nonzero(mask)[0]


def _cell_dist(grid, px, py, cells=None):
    """站点到每个（或指定）格子外接矩形的最近距离。"""
    if cells is None:
        xmin, xmax = grid["xmin"], grid["xmax"]
        ymin, ymax = grid["ymin"], grid["ymax"]
    else:
        cells = np.asarray(cells, dtype=np.int64)
        xmin, xmax = grid["xmin"][cells], grid["xmax"][cells]
        ymin, ymax = grid["ymin"][cells], grid["ymax"][cells]
    dx = np.maximum(np.maximum(xmin - px, 0.0), px - xmax)
    dy = np.maximum(np.maximum(ymin - py, 0.0), py - ymax)
    return np.hypot(dx, dy)


def _gather_segments(grid, cells):
    """向量化收集若干格子内的线段编号（不逐格 Python 循环）。"""
    ptr = grid["ptr"]
    segs = grid["segs"]
    cells = np.asarray(cells, dtype=np.int64)
    if len(cells) == 0:
        return np.empty(0, dtype=np.int64)
    if len(cells) == 1:
        c = int(cells[0])
        return segs[ptr[c]:ptr[c + 1]]
    starts = ptr[cells]
    counts = ptr[cells + 1] - starts
    total = int(counts.sum())
    if total == 0:
        return np.empty(0, dtype=np.int64)
    off = np.cumsum(counts) - counts
    idx = np.repeat(starts, counts) + (np.arange(total, dtype=np.int64) - np.repeat(off, counts))
    return segs[idx]


def _nearest_idx_global(grid, px, py):
    """全局格子排序的最近点检索（环搜索超出范围时的回退实现）。"""
    dcell = _cell_dist(grid, px, py)
    order = np.argsort(dcell, kind="stable")
    ds = dcell[order]
    n = len(ds)
    i = 0
    best = float("inf")
    best_seg = -1
    best_qx = best_qy = 0.0
    C = grid["cell_size"]
    while i < n and best > ds[i]:
        limit = max(ds[i] * 2.0, C)
        j = int(np.searchsorted(ds, limit, side="right"))
        if j <= i:
            j = i + 1
        ids = _gather_segments(grid, order[i:j])
        if len(ids):
            ax = grid["ax"][ids]
            ay = grid["ay"][ids]
            ex = grid["ex"][ids]
            ey = grid["ey"][ids]
            e2 = grid["e2"][ids]
            ux = ax - px
            uy = ay - py
            s = np.clip(-(ux * ex + uy * ey) / np.where(e2 > 1e-12, e2, 1.0), 0.0, 1.0)
            qx = ux + s * ex
            qy = uy + s * ey
            d = np.hypot(qx, qy)
            k = int(np.argmin(d))
            if d[k] < best:
                best = float(d[k])
                best_seg = int(ids[k])
                best_qx = float(qx[k])
                best_qy = float(qy[k])
        i = j
    return best, best_seg, best_qx, best_qy


def _nearest_idx(grid, px, py):
    """站点到网格内全部线段的最近点（按环由近及远探查格子，可提前剪枝）。
    返回 (distance, seg_index, qx, qy)，qx/qy 是相对站点的向量；无线段时返回 inf。"""
    C = grid["cell_size"]
    cx = int(math.floor((px - grid["x0"]) / C))
    cy = int(math.floor((py - grid["y0"]) / C))
    cmap = grid["cell_map"]
    best = float("inf")
    best_seg = -1
    best_qx = best_qy = 0.0
    max_rings = 32
    for r in range(max_rings + 1):
        if r == 0:
            keys = [(cx, cy)]
        else:
            keys = []
            for ix in range(cx - r, cx + r + 1):
                keys.append((ix, cy - r))
                keys.append((ix, cy + r))
            for iy in range(cy - r + 1, cy + r):
                keys.append((cx - r, iy))
                keys.append((cx + r, iy))
        cells = [cmap[k] for k in keys if k in cmap]
        if cells:
            ids = _gather_segments(grid, np.asarray(cells, dtype=np.int64))
            if len(ids):
                ax = grid["ax"][ids]
                ay = grid["ay"][ids]
                ex = grid["ex"][ids]
                ey = grid["ey"][ids]
                e2 = grid["e2"][ids]
                ux = ax - px
                uy = ay - py
                s = np.clip(-(ux * ex + uy * ey) / np.where(e2 > 1e-12, e2, 1.0), 0.0, 1.0)
                qx = ux + s * ex
                qy = uy + s * ey
                d = np.hypot(qx, qy)
                k = int(np.argmin(d))
                if d[k] < best:
                    best = float(d[k])
                    best_seg = int(ids[k])
                    best_qx = float(qx[k])
                    best_qy = float(qy[k])
        # 第 r+1 环的格子到站点距离必然大于 r*C；best 不大于 r*C 时不可能再变近
        if math.isfinite(best) and best <= r * C:
            return best, best_seg, best_qx, best_qy
    return _nearest_idx_global(grid, px, py)


def _wedge_cells(grid, px, py, lo_deg, hi_deg):
    """与以站点为顶点、角度 [lo,hi] 的无限圆锥相交的格子编号（保守判定，SAT 分离轴）。
    lo_deg/hi_deg 为绝对方位角，单位度。"""
    lo = math.radians(lo_deg)
    hi = math.radians(hi_deg)
    sin_lo, cos_lo = math.sin(lo), math.cos(lo)
    sin_hi, cos_hi = math.sin(hi), math.cos(hi)
    C = float(grid["cell_size"])
    xmin_g = float(grid["xmin"].min())
    xmax_g = float(grid["xmax"].max())
    ymin_g = float(grid["ymin"].min())
    ymax_g = float(grid["ymax"].max())
    max_d = max(math.hypot(cx - px, cy - py)
                for cx in (xmin_g, xmax_g) for cy in (ymin_g, ymax_g))
    half = abs(hi - lo) * 0.5
    cos_half = max(math.cos(min(half, math.pi * 0.5 - 1e-6)), 1e-6)
    R = max_d / cos_half + 2.0 * C
    tx = (px, px + R * sin_lo, px + R * sin_hi)
    ty = (py, py + R * cos_lo, py + R * cos_hi)
    ix0 = int(math.floor((min(tx) - grid["x0"]) / C)) - 1
    ix1 = int(math.floor((max(tx) - grid["x0"]) / C)) + 1
    iy0 = int(math.floor((min(ty) - grid["y0"]) / C)) - 1
    iy1 = int(math.floor((max(ty) - grid["y0"]) / C)) + 1
    cells = _cells_in_index_box(grid, ix0, ix1, iy0, iy1)
    if len(cells) == 0:
        return cells
    cx0 = grid["xmin"][cells]
    cx1 = grid["xmax"][cells]
    cy0 = grid["ymin"][cells]
    cy1 = grid["ymax"][cells]
    mask = np.ones(len(cells), dtype=bool)
    # 轴 1：x 轴
    mask &= (cx1 >= min(tx)) & (cx0 <= max(tx))
    # 轴 2：y 轴
    mask &= (cy1 >= min(ty)) & (cy0 <= max(ty))
    # 三条边法向
    for ax, ay, bx, by in ((tx[0], ty[0], tx[1], ty[1]),
                           (tx[0], ty[0], tx[2], ty[2]),
                           (tx[1], ty[1], tx[2], ty[2])):
        nx_, ny_ = -(by - ay), (bx - ax)
        t0 = nx_ * tx[0] + ny_ * ty[0]
        t1 = nx_ * tx[1] + ny_ * ty[1]
        t2 = nx_ * tx[2] + ny_ * ty[2]
        tmin, tmax = min(t0, t1, t2), max(t0, t1, t2)
        px0 = nx_ * np.where(nx_ > 0, cx0, cx1) + ny_ * np.where(ny_ > 0, cy0, cy1)
        px1 = nx_ * np.where(nx_ > 0, cx1, cx0) + ny_ * np.where(ny_ > 0, cy1, cy0)
        cmin = np.minimum(px0, px1)
        cmax = np.maximum(px0, px1)
        mask &= (cmax >= tmin - 1e-9) & (cmin <= tmax + 1e-9)
    return cells[mask]


def _estimate_grid_cells(ax, ay, ex, ey, cell_size, x0, y0):

    bx = ax + ex
    by = ay + ey
    ix0 = np.floor((np.minimum(ax, bx) - x0) / cell_size)
    ix1 = np.floor((np.maximum(ax, bx) - x0) / cell_size)
    iy0 = np.floor((np.minimum(ay, by) - y0) / cell_size)
    iy1 = np.floor((np.maximum(ay, by) - y0) / cell_size)
    return int(((ix1 - ix0 + 1) * (iy1 - iy0 + 1)).sum())


_MAX_GRID_CELLS = 1000000


def _merge_grids(grids, names, cell_size, feedback=None):
    """把每条线路的网格合并成一张全局网格；线段带上线路编号。
    若线段过长或范围过大导致格子数超限，会自动放大网格尺寸以控制内存。"""
    axs, ays, exs, eys, e2s, lids = [], [], [], [], [], []
    for li, nm in enumerate(names):
        G = grids[nm]
        axs.append(G["ax"]); ays.append(G["ay"]); exs.append(G["ex"]); eys.append(G["ey"])
        e2s.append(G["e2"]); lids.append(np.full(len(G["ax"]), li, dtype=np.int64))
    ax = np.concatenate(axs); ay = np.concatenate(ays)
    ex = np.concatenate(exs); ey = np.concatenate(eys)
    e2 = np.concatenate(e2s); lid = np.concatenate(lids)
    base_cell = float(cell_size)
    cell = base_cell
    for _ in range(6):
        x0 = float(ax.min()) - cell
        y0 = float(ay.min()) - cell
        total = _estimate_grid_cells(ax, ay, ex, ey, cell, x0, y0)
        if total <= _MAX_GRID_CELLS:
            break
        cell *= max(2.0, math.sqrt(total / float(_MAX_GRID_CELLS)) * 1.1)
    if cell != base_cell and feedback is not None:
        feedback.pushWarning(
            "线状图层范围或线段过长，网格尺寸已由 %.0f 米调整为 %.0f 米以控制内存"
            % (base_cell, cell))
    x0 = float(ax.min()) - cell
    y0 = float(ay.min()) - cell
    grid = _build_grid(ax, ay, ex, ey, e2, cell, x0, y0)
    grid["lid"] = lid
    grid["names"] = list(names)
    return grid


def _nearest_combined(grid, px, py):
    """全体线段的最近点（一次网格检索）。返回 (dist, line_name, bearing, seg)。"""
    d, seg, qx, qy = _nearest_idx(grid, px, py)
    if seg < 0 or not math.isfinite(d):
        return float("inf"), None, None, -1
    nm = grid["names"][int(grid["lid"][seg])]
    return d, nm, math.degrees(math.atan2(qx, qy)) % 360.0, int(seg)


def _collect_cone_hits(grid, ids, d, qx, qy, mask):
    """从命中掩码中按线路归并，取每条线路最近的波瓣命中。"""
    if not mask.any():
        return {}
    D = d[mask]; IDS = ids[mask]; QX = qx[mask]; QY = qy[mask]
    LID = grid["lid"][IDS]
    # 按（线路编号, 距离）排序，每条线路的第一条即最近命中
    order2 = np.lexsort((D, LID))
    LID2 = LID[order2]
    first = np.ones(len(order2), dtype=bool)
    first[1:] = LID2[1:] != LID2[:-1]
    out = {}
    for k in np.nonzero(first)[0]:
        li = int(LID2[k]); kk = int(order2[k])
        out[grid["names"][li]] = (float(D[kk]), int(IDS[kk]), float(QX[kk]), float(QY[kk]))
    return out


def _cone_combined(grid, px, py, lo_deg, hi_deg, cand_ids=None):
    """一次检索覆盖全部线路的圆锥裁剪；返回 (全部命中, 仅候选线段命中)。
    cand_ids 为点到线最短距离 ≤ 最大距离的候选线段编号；只对这些线段统计相交命中，
    避免同名线组中远处线段被误判为相交。"""
    cells = _wedge_cells(grid, px, py, lo_deg, hi_deg)
    if len(cells) == 0:
        return {}, {}
    ids = _gather_segments(grid, cells)
    if len(ids) == 0:
        return {}, {}
    G = dict(ax=grid["ax"][ids], ay=grid["ay"][ids], ex=grid["ex"][ids],
             ey=grid["ey"][ids], e2=grid["e2"][ids])
    d, qx, qy, _ex, _ey = _clip_cone(G, px, py, lo_deg, hi_deg)
    fin = np.isfinite(d)
    if not fin.any():
        return {}, {}
    out_all = _collect_cone_hits(grid, ids, d, qx, qy, fin)
    if cand_ids is None:
        return out_all, {}
    cfin = fin & np.isin(ids, cand_ids)
    out_cand = _collect_cone_hits(grid, ids, d, qx, qy, cfin)
    return out_all, out_cand


def _near_candidates(grid, px, py, max_dist):
    """返回 (near_per, cand_ids)：
    near_per 为点到线最短距离 ≤ max_dist 的每条线路最近点 {线路名: (dist, seg)}；
    cand_ids 为这些候选线路中距站点最短距离 ≤ max_dist 的线段编号。"""
    if max_dist < 0:
        return {}, np.empty(0, dtype=np.int64)
    C = float(grid["cell_size"])
    ix0 = int(math.floor((px - max_dist - grid["x0"]) / C)) - 1
    ix1 = int(math.floor((px + max_dist - grid["x0"]) / C)) + 1
    iy0 = int(math.floor((py - max_dist - grid["y0"]) / C)) - 1
    iy1 = int(math.floor((py + max_dist - grid["y0"]) / C)) + 1
    cells = _cells_in_index_box(grid, ix0, ix1, iy0, iy1)
    if len(cells) == 0:
        return {}, np.empty(0, dtype=np.int64)
    cells = cells[_cell_dist(grid, px, py, cells) <= max_dist]
    if len(cells) == 0:
        return {}, np.empty(0, dtype=np.int64)
    ids = np.unique(_gather_segments(grid, cells))
    if len(ids) == 0:
        return {}, np.empty(0, dtype=np.int64)
    ax = grid["ax"][ids]; ay = grid["ay"][ids]
    ex = grid["ex"][ids]; ey = grid["ey"][ids]; e2 = grid["e2"][ids]
    ux = ax - px; uy = ay - py
    s = np.clip(-(ux * ex + uy * ey) / np.where(e2 > 1e-12, e2, 1.0), 0.0, 1.0)
    qx = ux + s * ex
    qy = uy + s * ey
    d = np.hypot(qx, qy)
    keep = d <= max_dist
    if not keep.any():
        return {}, np.empty(0, dtype=np.int64)
    cand_ids = ids[keep]
    cand_d = d[keep]
    cand_lid = grid["lid"][cand_ids]
    out = {}
    for li in np.unique(cand_lid):
        m = cand_lid == li
        dm = cand_d[m]
        k = int(np.argmin(dm))
        out[grid["names"][int(li)]] = (float(dm[k]), int(cand_ids[m][k]))
    return out, cand_ids


def _ray_line_angle(grid, seg, az):
    """射线方向与线段走向的夹角（0=平行，90=垂直），单位度。"""
    ex = float(grid["ex"][seg]); ey = float(grid["ey"][seg])
    segaz = math.degrees(math.atan2(ex, ey)) % 180.0
    d = (segaz - az) % 180.0
    return min(d, 180.0 - d)


# --------------------------------------------------------------------------- #
# 主计算
# --------------------------------------------------------------------------- #


def _empty_row(fid):
    return {
        "fid": fid,
        "selected": "否", "toward": "否",
        "judge": "", "why": "", "inbeam": "否",
        "nline": "", "ndist": None, "nbear": None, "diff": None,
        "az": None, "lo": None, "hi": None, "w": None,
        "best_line": "", "t": None, "da": None,
        "hit_n": 0, "hit_lines_T": "", "hit_lines_all": "",
    }


def _check_cancel(feedback):
    if feedback is not None and feedback.isCanceled():
        raise ValueError("处理已取消")


def classify_fans(
    fan_layer,
    line_layer,
    max_dist=1000.0,
    parallel_deg=5.0,
    inbeam_tol=0.7,
    cats=("相交", "平行", "分叉"),
    lon_field="",
    lat_field="",
    az_field="",
    target_crs="",
    transform_context=None,
    feedback=None,
    selected_only=False,
):
    """核心计算。返回 {"rows": [...], "meta": {...}}。

    fan_layer：所选数据（任意几何或纯表；未显式传入字段时按字段名自动识别）。
    line_layer：线状图层（自动识别线路名字段，无则全部按"线"处理）。
    cats：要输出到 GPKG 的判定类别（相交/平行/分叉）。
    selected_only=True 时 rows 只保留命中输出类别的记录，以降低内存占用。
    """
    api = _qgis_api()
    CRS, CT, Proj, Pt, DA = (api["CRS"], api["CT"], api["Proj"],
                             api["Pt"], api["DA"])
    ctx = transform_context if transform_context is not None else Proj.instance()
    lon_f, lat_f, az_f = _detect_fields(fan_layer, lon_field, lat_field, az_field)
    line_name_field = _detect_line_name_field(
        [fld.name() for fld in line_layer.fields()]) or ""
    cats = tuple(cats)
    tol = max(float(inbeam_tol), 0.0)
    cone_tol = max(tol, 1e-6)

    # 经纬度字段固定按 WGS84 十进制度读取，与图层自身坐标系无关。
    geo = CRS("EPSG:4326")

    # 首个有效经纬度决定自动 UTM 带
    lon0 = lat0 = None
    for idx, f in enumerate(fan_layer.getFeatures()):
        if (idx & 255) == 0:
            _check_cancel(feedback)
        try:
            lx, ly = float(f[lon_f]), float(f[lat_f])
        except Exception:
            continue
        if (math.isfinite(lx) and math.isfinite(ly)
                and -180.0 <= lx <= 180.0 and -90.0 <= ly <= 90.0):
            lon0, lat0 = lx, ly
            break
    if lon0 is None:
        # 空图层或全部经纬度非法：输出空结果，不再直接报错
        if feedback is not None:
            feedback.pushWarning("所选数据为空或没有有效的经纬度值，输出为空")
        rows = []
        counts = {"fan_count": 0, "selected": 0}
        for f in fan_layer.getFeatures():
            _check_cancel(feedback)
            row = _empty_row(f.id())
            row["judge"] = "数据无效"
            row["why"] = "经纬度缺失或非法"
            is_selected = row["judge"] in cats
            row["selected"] = "是" if is_selected else "否"
            counts["fan_count"] += 1
            if is_selected:
                counts["selected"] += 1
            if not selected_only or is_selected:
                rows.append(row)
        meta = dict(
            fan_count=counts["fan_count"], toward=0, inbeam=0,
            intersect=0, parallel=0, fork=0, selected=counts["selected"],
            max_dist=max_dist, parallel_deg=parallel_deg, inbeam_tol=inbeam_tol,
            target_crs=target_crs or "", line_groups=0,
        )
        return {"rows": rows, "meta": meta}

    if target_crs:
        dst = CRS(target_crs)
    else:
        dst = CRS("EPSG:%d" % auto_utm_epsg(lon0, lat0))
    tr_pt = CT(geo, dst, ctx)
    line_crs = _layer_crs(line_layer)
    if not line_crs.isValid():
        raise ValueError("线状图层的坐标系（CRS）无效或未设置，请先为线状图层指定坐标系")
    line_tr = CT(line_crs, dst, ctx)
    if not line_tr.isValid():
        raise ValueError("无法建立线状图层到目标坐标系的坐标转换")

    groups = _segments_of_layer(line_layer, line_tr, line_name_field, feedback)
    grid = None
    if groups:
        names = list(groups.keys())
        grid = _merge_grids(groups, names, 1000.0, feedback)
        if feedback is not None:
            feedback.pushInfo("线路分组 %d，线段 %d，网格 %d 格" % (
                len(groups), sum(len(g["ax"]) for g in groups.values()), len(grid["ptr"]) - 1))
    elif feedback is not None:
        feedback.pushInfo("线状图层没有有效线段")

    # 测地投影计算器：把真北方位角换算成目标投影中的网格方向（子午线收敛角修正）
    darea = None
    try:
        darea = DA()
        darea.setEllipsoid("WGS84")
        tctx = ctx.transformContext() if hasattr(ctx, "transformContext") else ctx
        darea.setSourceCrs(geo, tctx)
    except Exception:
        darea = None

    rows = []
    counts = {"fan_count": 0, "toward": 0, "inbeam": 0,
              "intersect": 0, "parallel": 0, "fork": 0, "selected": 0}
    total = fan_layer.featureCount() or 0
    done = 0
    for f in fan_layer.getFeatures():
        _check_cancel(feedback)
        done += 1
        if feedback is not None and done % 200 == 0:
            feedback.setProgress(int(100.0 * done / max(total, 1)))
        row = _empty_row(f.id())
        try:
            lx, ly = float(f[lon_f]), float(f[lat_f])
        except Exception:
            lx = ly = None
        try:
            az_val = float(f[az_f])
        except Exception:
            az_val = None
        coord_ok = (lx is not None and ly is not None
                    and math.isfinite(lx) and math.isfinite(ly)
                    and -180.0 <= lx <= 180.0 and -90.0 <= ly <= 90.0)
        az_ok = az_val is not None and math.isfinite(az_val)
        if not coord_ok:
            row["judge"] = "数据无效"
            row["why"] = "经纬度缺失或非法"
        elif not az_ok:
            row["judge"] = "数据无效"
            row["why"] = "方向角缺失或非法"
        else:
            az = az_val % 360.0
            px = py = None
            try:
                pt = tr_pt.transform(Pt(lx, ly))
                px, py = pt.x(), pt.y()
                if not (math.isfinite(px) and math.isfinite(py)):
                    px = py = None
            except Exception:
                px = py = None
            if px is None:
                row["judge"] = "数据无效"
                row["why"] = "坐标转换失败"
            else:
                # 方向字段为真北方位角，先求射线在目标投影中的网格方位角
                gaz = az
                conv = 0.0
                if darea is not None:
                    try:
                        dest = darea.computeSpheroidProject(Pt(lx, ly), 1000.0, math.radians(az))
                        pgrid = tr_pt.transform(dest)
                        dxg = pgrid.x() - px
                        dyg = pgrid.y() - py
                        if (math.isfinite(dxg) and math.isfinite(dyg)
                                and (dxg != 0.0 or dyg != 0.0)):
                            gaz = math.degrees(math.atan2(dxg, dyg)) % 360.0
                            conv = ((az - gaz + 180.0) % 360.0) - 180.0
                    except Exception:
                        gaz = az
                        conv = 0.0
                lo = az - tol
                hi = az + tol
                ndist = None; nline = None; nbear = None; diff = None
                inbeam = False
                hit_lines_T = []; hit_lines_all = []
                best_line = ""; t = None; da = None
                if grid is None:
                    judge = "方向内无线"
                    why = "线状图层无有效线段"
                else:
                    ndist, nline, nbear_grid, nseg = _nearest_combined(grid, px, py)
                    if nbear_grid is not None:
                        nbear = (nbear_grid + conv) % 360.0
                        diff = ((nbear - az + 180.0) % 360.0) - 180.0
                    # 最大距离按“要素点到线路的最短距离”筛选候选线路/线段，
                    # 再在这些候选线段中按方向角射线/波瓣判定相交、平行或分叉。
                    near_per, cand_ids = _near_candidates(grid, px, py, max_dist)
                    per, per_T = _cone_combined(
                        grid, px, py, gaz - cone_tol, gaz + cone_tol, cand_ids)
                    hit_lines_all = [nm for nm, v in sorted(per.items(), key=lambda kv: kv[1][0])]
                    hit_lines_T = [nm for nm, v in sorted(per_T.items(), key=lambda kv: kv[1][0])]
                    # 波瓣内是否有候选线段命中，与判定为「相交」保持一致
                    inbeam = bool(hit_lines_T)
                    par_lines = []
                    for nm, (d_near, seg_near) in near_per.items():
                        ang_near = _ray_line_angle(grid, seg_near, gaz)
                        if ang_near <= parallel_deg:
                            par_lines.append((nm, ang_near, d_near))
                    par_lines.sort(key=lambda x: x[2])
                    if hit_lines_T:
                        judge = "相交"
                        cnm = hit_lines_T[0]
                        ct, cseg, _cqx, _cqy = per_T[cnm]
                        best_line = cnm; t = float(ct)
                        da = _ray_line_angle(grid, cseg, gaz)
                        why = "方向角射线与线路 %s 相交（射线距离 %.1f 米，最短距离 %.1f 米）" % (
                            cnm, t, near_per[cnm][0])
                    elif par_lines:
                        judge = "平行"
                        pnm, pang, pd_near = par_lines[0]
                        best_line = pnm; t = None; da = pang
                        why = "射线与线路 %s 走向夹角 %.1f° ≤ 平行阈值 %.1f°（最短距离 %.1f 米）" % (
                            pnm, pang, parallel_deg, pd_near)
                    elif near_per:
                        judge = "分叉"
                        nnm, (nd_near, nseg2) = min(near_per.items(), key=lambda kv: kv[1][0])
                        best_line = nnm; t = None
                        da = _ray_line_angle(grid, nseg2, gaz)
                        why = "最大距离内射线未与线路相交且不平行（与 %s 背离，最短距离 %.1f 米）" % (
                            nnm, nd_near)
                    else:
                        judge = "远距离(不取)"
                        why = "最大距离内无线路"
                        if nline and nseg >= 0:
                            da = _ray_line_angle(grid, nseg, gaz)
                row.update(
                    judge=judge, why=why, inbeam="是" if inbeam else "否",
                    nline=nline or "",
                    ndist=round(ndist, 1) if ndist is not None and math.isfinite(ndist) else None,
                    nbear=round(nbear, 1) if nbear is not None else None,
                    diff=round(diff, 1) if diff is not None else None,
                    az=round(az, 2),
                    lo=round(lo % 360.0, 2), hi=round(hi % 360.0, 2),
                    w=round(hi - lo, 1),
                    best_line=best_line, t=round(t, 1) if t is not None else None,
                    da=round(da, 1) if da is not None else None,
                    hit_n=len(hit_lines_T),
                    hit_lines_T="、".join(hit_lines_T),
                    hit_lines_all="、".join(hit_lines_all),
                )
        is_selected = row["judge"] in cats
        row["selected"] = "是" if is_selected else "否"
        row["toward"] = "是" if row["judge"] == "相交" else "否"
        counts["fan_count"] += 1
        if row["toward"] == "是":
            counts["toward"] += 1
        if row["inbeam"] == "是":
            counts["inbeam"] += 1
        if row["judge"] == "相交":
            counts["intersect"] += 1
        elif row["judge"] == "平行":
            counts["parallel"] += 1
        elif row["judge"] == "分叉":
            counts["fork"] += 1
        if is_selected:
            counts["selected"] += 1
        if not selected_only or is_selected:
            rows.append(row)
    meta = dict(
        fan_count=counts["fan_count"],
        toward=counts["toward"],
        inbeam=counts["inbeam"],
        intersect=counts["intersect"],
        parallel=counts["parallel"],
        fork=counts["fork"],
        selected=counts["selected"],
        max_dist=max_dist,
        parallel_deg=parallel_deg,
        inbeam_tol=inbeam_tol,
        target_crs=dst.authid() if hasattr(dst, "authid") else str(dst),
        line_groups=len(groups),
    )
    return {"rows": rows, "meta": meta}


# --------------------------------------------------------------------------- #
# 输出字段与取值
# --------------------------------------------------------------------------- #
ROW_EXPORT = [
    ("是否输出", "str", "selected"),
    ("是否朝向", "str", "toward"),
    ("判定结果", "str", "judge"),
    ("判定依据", "str", "why"),
    ("最近点落在波瓣内", "str", "inbeam"),
    ("最近线", "str", "nline"),
    ("最近距离米", "double", "ndist"),
    ("最近点方位", "double", "nbear"),
    ("最近点方位差", "double", "diff"),
    ("方向角", "double", "az"),
    ("波瓣范围", "str", "range"),
    ("波瓣角宽", "double", "w"),
    ("锥体命中线", "str", "best_line"),
    ("锥体命中距离米", "double", "t"),
    ("与线方向夹角", "double", "da"),
    ("命中线路数", "int", "hit_n"),
    ("命中线路(≤阈值)", "str", "hit_lines_T"),
    ("命中线路列表(全部)", "str", "hit_lines_all"),
]
ADDED_FIELDS = [(name, typ) for name, typ, _key in ROW_EXPORT]


def export_values(r):
    """按 ROW_EXPORT 顺序取一行结果的值（None 保留，写入图层时跳过）。"""
    out = []
    for _name, _typ, key in ROW_EXPORT:
        if key == "range":
            if r.get("lo") is None:
                out.append("")
            else:
                out.append("%s~%s" % (r["lo"], r["hi"]))
        else:
            out.append(r.get(key))
    return out
