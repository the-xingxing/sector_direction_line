# -*- coding: utf-8 -*-
r"""扇形方向线路判定 — QGIS Processing 算法（标准插件版）。

由 QGIS Python 插件通过 Processing Provider 注册；核心算法位于同包的
sector_direction_line.py，所有依赖均随插件分发，可独立安装使用。
"""

from qgis.core import (
    QgsProcessingAlgorithm, QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterNumber, QgsProcessingParameterFeatureSink,
    QgsProcessing, QgsProcessingException, QgsFeature, QgsFeatureSink,
    QgsGeometry, QgsField, QgsFields, QgsCsException,
)
from qgis.PyQt.QtCore import QMetaType, QVariant

_FIELD_TYPE_NAMES = {
    "str": ("QString", "String"),
    "int": ("Int", "Int"),
    "double": ("Double", "Double"),
}


def _enum_member(owner, enum_name, member_name):
    """优先取作用域枚举成员，兼容旧版 PyQt 的非作用域写法。"""
    enum_type = getattr(owner, enum_name, None)
    if enum_type is not None:
        value = getattr(enum_type, member_name, None)
        if value is not None:
            return value
    return getattr(owner, member_name)


_FIELD_NUMERIC = _enum_member(QgsProcessingParameterField, "DataType", "Numeric")
_NUMBER_DOUBLE = _enum_member(QgsProcessingParameterNumber, "Type", "Double")
_FAST_INSERT = _enum_member(QgsFeatureSink, "Flag", "FastInsert")


def _make_field(name, typ):
    """按 QGIS 版本选用 QgsField 接受的字段类型枚举。"""
    meta_name, variant_name = _FIELD_TYPE_NAMES[typ]
    candidates = []
    if hasattr(QMetaType, "Type"):
        candidates.append(getattr(QMetaType.Type, meta_name, None))
    if hasattr(QVariant, "Type"):
        candidates.append(getattr(QVariant.Type, variant_name, None))
    else:
        candidates.append(getattr(QVariant, variant_name, None))
    last_error = None
    for field_type in candidates:
        if field_type is None:
            continue
        try:
            return QgsField(name, field_type, typ)
        except TypeError as exc:
            last_error = exc
    raise QgsProcessingException("无法创建字段 %s：%s" % (name, last_error))


from . import sector_direction_line as core


class SectorDirectionLineAlgorithm(QgsProcessingAlgorithm):
    EXTRACT = "EXTRACT"
    LINE = "LINE"
    LONFIELD = "LONFIELD"
    LATFIELD = "LATFIELD"
    AZFIELD = "AZFIELD"
    OUT_CATS = "OUT_CATS"
    MAXDIST = "MAXDIST"
    PARALLEL = "PARALLEL"
    INBEAMTOL = "INBEAMTOL"
    OUTPUT = "OUTPUT"

    def initAlgorithm(self, config=None):
        def compact(param, cls, **extra):
            meta = {"class": core.__name__ + "." + cls}
            meta.update(extra)
            param.setMetadata({"widget_wrapper": meta})
            return param

        self.addParameter(compact(QgsProcessingParameterFeatureSource(
            self.EXTRACT, "选择数据", [QgsProcessing.TypeVector]),
            "CompactFeatureSourceWidgetWrapper"))
        # 三个字段：标签与数值字段下拉同一行紧凑显示，下拉随选择数据联动。
        # 设为可选以允许先留空，由 processAlgorithm 统一给出中文提示。
        for pid, label in ((self.LONFIELD, "经度字段"),
                           (self.LATFIELD, "纬度字段"),
                           (self.AZFIELD, "方向字段")):
            self.addParameter(compact(QgsProcessingParameterField(
                pid, label, parentLayerParameterName=self.EXTRACT,
                type=_FIELD_NUMERIC, optional=True),
                "CompactFieldWidgetWrapper"))
        self.addParameter(compact(QgsProcessingParameterFeatureSource(
            self.LINE, "线状图层", [QgsProcessing.TypeVectorLine]),
            "CompactFeatureSourceWidgetWrapper"))
        cats_param = core.OutputCatsParameter(
            self.OUT_CATS, "输出类别", "相交")
        cats_param.setMetadata({"widget_wrapper": {
            "class": core.__name__ + ".OutputCatsWidgetWrapper"}})
        self.addParameter(cats_param)
        # 三个阈值：只保留参数名，说明文字全部放在右侧算法说明区（shortHelpString）。
        self.addParameter(compact(QgsProcessingParameterNumber(
            self.MAXDIST, "最大距离", type=_NUMBER_DOUBLE,
            defaultValue=1000.0, minValue=0.0),
            "CompactNumberWidgetWrapper", decimals=2))
        self.addParameter(compact(QgsProcessingParameterNumber(
            self.PARALLEL, "平行阈值",
            type=_NUMBER_DOUBLE,
            defaultValue=5.0, minValue=0.0, maxValue=90.0),
            "CompactNumberWidgetWrapper", decimals=2))
        self.addParameter(compact(QgsProcessingParameterNumber(
            self.INBEAMTOL, "边界容差",
            type=_NUMBER_DOUBLE,
            defaultValue=0.7, minValue=0.0, maxValue=10.0),
            "CompactNumberWidgetWrapper", decimals=2))
        self.addParameter(QgsProcessingParameterFeatureSink(
            self.OUTPUT, "输出要素", QgsProcessing.TypeVector))

    def name(self):
        return "sector_direction_line"

    def displayName(self):
        return "扇形方向线路判定"

    def group(self):
        return "扇形分析"

    def groupId(self):
        return "sector_analysis"

    def shortHelpString(self):
        return """
<h3>功能说明</h3>
<p>根据「选择数据」中每个要素的经度、纬度、方向角，从该点沿方向角延伸射线，与「线状图层」比较，判定每条记录属于 <b>相交</b>、<b>平行</b> 或 <b>分叉</b>，并按勾选类别输出原字段加判定字段的新图层。扇形面几何仅作地图呈现，不参与计算。</p>
<h4>判定规则</h4>
<p>先按「要素点到线路的最短距离」筛选候选线段：最短距离 ≤ 最大距离（一般为垂直距离）的线段参与判定；再在这些候选线段中按方向角射线（含边界容差波瓣）判定（相交只统计候选线段，避免同名线路组中远处线段误判）：</p>
<ul>
<li><b>相交：</b>射线（含边界容差）与任一候选线段相交；有多条时取最近的相交线。</li>
<li><b>平行：</b>未相交，且候选线段中某条线路的走向与射线的夹角（0°=平行，90°=垂直）≤ 平行阈值。</li>
<li><b>分叉：</b>未相交、不平行，但存在候选线段。</li>
</ul>
<p>其余记录不输出：最大距离内无候选线段为「远距离(不取)」；线状图层无有效线段为「方向内无线」；经纬度或方向角缺失/非法为「数据无效」。</p>
<h4>使用方法</h4>
<ol>
<li><b>选择数据：</b>选择含扇形或站点的图层（点、面或纯表均可）。</li>
<li><b>经度字段、纬度字段、方向字段：</b>在各自的下拉中手动选择要素自带的三个数值字段（如 LONGITUDE、LATITUDE、Azimuth），不会自动替选。</li>
<li><b>线状图层：</b>选择用于比较的线路、道路等线图层。</li>
<li><b>输出类别：</b>横向勾选需要导出的类别，可多选，默认勾选「相交」；勾选哪个就只输出哪个类别。</li>
<li>按需修改最大距离、平行阈值、边界容差。</li>
<li><b>输出要素：</b>选择保存位置和格式（推荐 GPKG），然后点击「运行」。处理不会修改源图层。SHP 受 DBF 字段名 10 字节限制，附加字段名会被截断或重命名，建议使用 GPKG。</li>
</ol>
<h4>参数说明</h4>
<ul>
<li><b>经度字段 / 纬度字段：</b>必选。按十进制度的经纬度读取字段值（经度 −180～180，纬度 −90～90，WGS84 基准），与图层本身的坐标系无关；计算时先投影到首个有效点所在的 UTM 带（单位米）。</li>
<li><b>方向字段：</b>必选。单位为度，真北为 0°，顺时针增加，取模到 0～360°；计算时按站点位置做子午线收敛角修正，换算为目标投影中的网格方位角。</li>
<li><b>最大距离：</b>要素点到线路的最短距离阈值（一般为垂直距离），单位米，默认 1000 米，最小 0；先保留最短距离 ≤ 该值的候选线段，再按方向角射线判定相交、平行或分叉。</li>
<li><b>平行阈值：</b>射线与线路走向的最小夹角不超过该角度时判为平行，单位度，默认 5°，范围 0～90°。</li>
<li><b>边界容差：</b>在方向角两侧各展开的容差角度，单位度，默认 0.7°，范围 0～10°；用于计算极窄波瓣与线路的相交，不改变方向角本身。</li>
</ul>
<h4>输出说明</h4>
<p>仅输出勾选类别的要素，几何与原有属性全部保留，并追加判定字段：是否输出、是否朝向、判定结果、判定依据、最近点落在波瓣内、最近线、最近距离米、最近点方位、最近点方位差、方向角、波瓣范围、波瓣角宽、锥体命中线、锥体命中距离米、与线方向夹角、命中线路数、命中线路(≤阈值)、命中线路列表(全部)。其中「是否朝向」与「最近点落在波瓣内」均仅在判定为「相交」时为「是」；「最近线 / 最近距离米 / 最近点方位」表示全图层范围内离站点最近的线路点（按最短距离），不一定是波瓣命中的线路；「锥体命中距离米」为沿射线的交点距离，可能大于最大距离。</p>
<h4>提示</h4>
<p>线状图层的线路名会自动识别（线路名、线路名称、线名、name 等），没有线路名字段时全部线路按「线」处理。线状图层必须具有有效坐标系。输出类别默认只勾选「相交」，需要同时输出其他判定时请手动勾选「平行」「分叉」；未勾选的类别仍会参与判定但不会输出。本算法支持在模型器中使用，数值参数支持表达式、模型参数与上游输出引用。三个阈值和字段说明不再占用参数面板，全部集中在本说明区。</p>
"""

    def createInstance(self):
        return SectorDirectionLineAlgorithm()

    def processAlgorithm(self, parameters, context, feedback):
        extract_src = self.parameterAsSource(parameters, self.EXTRACT, context)
        line = self.parameterAsSource(parameters, self.LINE, context)
        if extract_src is None:
            raise QgsProcessingException("选择数据无效")
        if line is None:
            raise QgsProcessingException("线状图层无效")
        raw = self.parameterAsString(parameters, self.OUT_CATS, context)
        chosen = set(core.parse_cats(raw))
        unknown = chosen - set(core._CAT_ORDER)
        if unknown:
            raise QgsProcessingException("输出类别中有无法识别的值：%s" % "、".join(sorted(unknown)))
        cats = [c for c in core._CAT_ORDER if c in chosen]
        if not cats:
            raise QgsProcessingException("至少勾选一个输出类别（相交/平行/分叉）")
        lon_f = self.parameterAsString(parameters, self.LONFIELD, context)
        lat_f = self.parameterAsString(parameters, self.LATFIELD, context)
        az_f = self.parameterAsString(parameters, self.AZFIELD, context)
        if not (lon_f and lat_f and az_f):
            raise QgsProcessingException("请选择经度字段、纬度字段和方向字段")
        maxd = self.parameterAsDouble(parameters, self.MAXDIST, context)
        pd = self.parameterAsDouble(parameters, self.PARALLEL, context)
        tol = self.parameterAsDouble(parameters, self.INBEAMTOL, context)

        transform_context = context.transformContext()
        try:
            res = core.classify_fans(
                extract_src, line, max_dist=maxd, parallel_deg=pd, inbeam_tol=tol,
                cats=tuple(cats), lon_field=lon_f, lat_field=lat_f,
                az_field=az_f, transform_context=transform_context,
                feedback=feedback, selected_only=True)
        except (ValueError, QgsCsException) as exc:
            raise QgsProcessingException(str(exc)) from exc
        rows = res["rows"]
        by_fid = {r["fid"]: r for r in rows}

        src_fields = extract_src.fields()
        out_fields = QgsFields()
        existing = set()
        for fld in src_fields:
            out_fields.append(QgsField(fld))
            existing.add(fld.name().lower())
        renamed = []
        for nm, typ in core.ADDED_FIELDS:
            out_nm = nm
            suffix = 1
            while out_nm.lower() in existing:
                out_nm = "%s_%d" % (nm, suffix)
                suffix += 1
            if out_nm != nm:
                renamed.append("%s→%s" % (nm, out_nm))
            existing.add(out_nm.lower())
            out_fields.append(_make_field(out_nm, typ))
        if renamed:
            feedback.pushWarning(
                "源图层已存在同名判定字段，追加字段已重命名：%s" % "、".join(renamed))

        (sink, dest_id) = self.parameterAsSink(
            parameters, self.OUTPUT, context, out_fields,
            extract_src.wkbType(), extract_src.sourceCrs())
        if sink is None:
            raise QgsProcessingException("无法创建输出图层")
        if str(dest_id).lower().endswith(".shp"):
            feedback.pushWarning("SHP 字段名受 DBF 10 字节限制会被截断或重命名，建议改用 GPKG 格式。")

        base = len(src_fields)
        kept = 0
        for f in extract_src.getFeatures():
            r = by_fid.get(f.id())
            if r is None or r.get("selected") != "是":
                continue
            if feedback.isCanceled():
                raise QgsProcessingException("处理已取消")
            feat = QgsFeature(out_fields)
            feat.setGeometry(QgsGeometry(f.geometry()))
            for i in range(base):
                feat.setAttribute(i, f.attribute(i))
            for j, v in enumerate(core.export_values(r)):
                if v is not None:
                    feat.setAttribute(base + j, v)
            sink.addFeature(feat, _FAST_INSERT)
            kept += 1

        feedback.pushInfo("所选数据总数 %d，输出 %d（类别：%s）" % (
            res["meta"]["fan_count"], kept, "、".join(cats)))
        return {self.OUTPUT: dest_id}
