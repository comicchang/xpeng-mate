"""Endpoint registry.

Every path here was read out of recovered source on **both** platforms:

* Android ``com.xiaopeng.link`` (``IExtApiService``, ``IXpApiService``,
  ``IVehicleInfoService``) — Retrofit interfaces carrying ``URL_*`` constants
  and ``@GET``/``@POST`` annotations.
* iOS ``XPVehicleExt`` pod (``+TripsReport.swift``, ``+EnergyReport.swift``) —
  the same URLs, reached through the identical ``XPAPIRequest`` signing stack.

The two agree on the paths and disagree on nothing material, which is why the
registry can be treated as settled. Note the ``h5`` segment in the trip and
energy paths is a **server-side gateway prefix**, not a WebView indicator: the
Android SDK calls these URLs directly over Retrofit with no WebView involved.

Field casing is inconsistent by design and is preserved exactly:
``/biz/v5/widget/vehicle/state`` answers in ``snake_case`` while the trip and
energy endpoints answer in ``camelCase``.

胎压与保养是"两端都在源码里读到"这条规则的例外，需要单独说明：

* Android SDK **根本没有胎压的 HTTP 端点**——胎压只走 MQTT 推送（详见下面
  ``TIRE_DATA`` 的注释）。所以 ``maintenance-data`` / ``sp-vowner-mapp``
  这两条链路只存在于 iOS ``XPVehicleSDK``。
* 这些端点的**路径**证据确凿，**HTTP 动词不是**：该 SDK 把 URL 集中存成一张
  纯字符串常量表（``VehicleHttpRequestManager``，cstring 偏移 79223392-79225136），
  不带 GET/POST 标记，反编译和字符串层面都取不到动词。

因此这一族端点在注释里都显式标注了 ``[INFERENCE]``，首次真机调用拿到真实
响应后应据实修正方法名，不要当成已确认事实。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict

from .constants import PRODUCTION_BASE


@dataclass(frozen=True)
class Endpoint:
    """One callable route."""

    name: str
    method: str
    path: str
    #: ``"query"`` for ``@Query`` parameters, ``"body"`` for a JSON body.
    style: str = "query"
    summary: str = ""
    #: The verb is inferred, not recovered. Several paths appear in the
    #: binaries as bare strings with no surrounding call, so "read some data"
    #: is the only thing to go on. Those endpoints carry an ``[INFERENCE]``
    #: comment, which a reader of this file sees and a user running
    #: ``xpengmate endpoints`` does not -- so the flag lives here as well
    #: and :func:`describe` prints it. A method printed as ``GET`` with no
    #: marker reads as a recovered fact, which is the one thing this package
    #: refuses to print.
    method_inferred: bool = False
    #: Host family hint: ``"gateway"`` (default, ``apigw.dm.xiaopeng.com``) or
    #: ``"widget"`` (``/biz/*`` routes served by ``apps.xiaopeng.com`` when
    #: ``widget_base_url`` is configured on ``ApiClient``).
    host_family: str = "gateway"

    def url(self, base: str = PRODUCTION_BASE) -> str:
        return base.rstrip("/") + self.path


# --- vehicle registry -------------------------------------------------------

VEHICLES = Endpoint(
    "my_vehicles", "POST", "/biz/v5/vehicle/v2/myVehicles", style="body",
    summary="Account's vehicle list; supplies vin, vehicleTypeCode, totalMileage",
    host_family="widget",
)

VEHICLE_CAPABILITIES = Endpoint(
    "vehicle_capabilities", "POST", "/biz/v5/vehicle/remoteCapabilities",
    style="body", summary="Per-vehicle feature capability flags",
    host_family="widget",
)

# --- live snapshot ----------------------------------------------------------

# The home-screen widget's data source. Deliberately a compact scalar snapshot:
# this is the cheapest high-value poll available and it carries odometer, SoC
# and charge-port state, which is the entire real-time core of a telemetry
# system. Returns snake_case.
WIDGET_VEHICLE_STATE = Endpoint(
    "widget_vehicle_state", "POST", "/biz/v5/widget/vehicle/state",
    style="body",
    summary="Live snapshot: total_mileage, battery_soc, charge port, doors",
    host_family="widget",
)

# --- trips ------------------------------------------------------------------

TRIPS_LIST = Endpoint(
    "trips_list", "GET", "/flow/cv2/h5/adTripsReport/trips/list",
    summary="Trips in [startTs,endTs); paginated only by fetchSize — no cursor",
)

TRIP_DETAIL = Endpoint(
    "trip_detail", "GET", "/flow/cv2/h5/adTripsReport/trips/detail",
    summary="Per-trip detail including track points and per-mode mileage",
)

TRIP_SUMMARY = Endpoint(
    "trip_summary", "GET", "/flow/cv2/h5/adTripsReport/trips/summary",
    summary="Aggregate over a date range (string dates, not timestamps)",
)

DRIVE_OVERVIEW = Endpoint(
    "drive_overview", "GET", "/flow/cv2/h5/adTripsReport/driveOverview",
    summary="totalOdometer, totalAdMileage and ownershipStartTs per vehicle",
)

TRIPS_HIST_ENTRANCE = Endpoint(
    "trips_hist_entrance", "POST", "/flow/cv2/app/vehicle/ADTripsHist/entrance",
    style="body", summary="Home-card trip summary",
)

# --- energy -----------------------------------------------------------------

ENERGY_DAY_DETAIL = Endpoint(
    "energy_day_detail", "POST",
    "/flow/cv2/h5/energyReport/report/day/detail", style="body",
    summary="One day's energy report; body {vin, date}",
)

ENERGY_DRIVE_SECTION = Endpoint(
    "energy_drive_section", "POST",
    "/flow/cv2/h5/energyReport/report/day/driveSection/list", style="body",
    summary="Per-drive-section consumption for a day; body {vin, date}",
)

ENERGY_PREVIEW_LIST = Endpoint(
    "energy_preview_list", "POST",
    "/flow/cv2/h5/energyReport/report/day/preview/list", style="body",
    summary="Per-day preview rows (avgDrivePower, avg temperature)",
)

ENERGY_WEEK_SUMMARY = Endpoint(
    "energy_week_summary", "POST",
    "/flow/cv2/h5/energyReport/report/week/summary", style="body",
    summary="Weekly energy rollup",
)

ENERGY_VEHICLE_LIST = Endpoint(
    "energy_vehicle_list", "POST",
    "/flow/cv2/h5/energyReport/user/vehicle/list/all", style="body",
    summary="Vehicles with an energy report available",
)

ENERGY_VEHICLE_INFO = Endpoint(
    "energy_vehicle_info", "POST",
    "/flow/cv2/h5/energyReport/user/vehicle/info", style="body",
    summary="Energy-report coverage window for one vehicle",
)

# --- charging ---------------------------------------------------------------

# NOTE: "latest" is literal. There is no charging-history endpoint — the SDK
# exposes only the most recent record. A charging session that finishes before
# the collector first polls it is therefore unrecoverable. See collectors.py.
LATEST_CHARGING_RECORD = Endpoint(
    "latest_charging_record", "GET",
    "/vmp-charging/cv2/charging/chargingRecord/latest",
    summary="Most recent charging session incl. full soc/power/voltage curve",
)

# --- maintenance ------------------------------------------------------------

MAINTAIN_STATUS = Endpoint(
    "maintain_status", "GET", "/flow/cv2/app/getMaintainStatusInfo",
    summary="Service-bay entry/exit state (entryTime, exitFlag, exitTime)",
)

MAINTENANCE_PLAN = Endpoint(
    "maintenance_plan", "GET", "/ass/public/v1/maintenance/plan",
    summary="Maintenance plan for the vehicle",
)

MAINTENANCE_RECORDS = Endpoint(
    "maintenance_records", "GET", "/ass/public/v1/maintenance/records",
    summary="Maintenance history",
)

# 胎压：Android 上没有 HTTP 通道，iOS 上只有这一条路径。
#
# 先说清楚"胎压是怎么来的"，否则很容易误以为调个接口就有了：
#
# * **Android 侧没有胎压 HTTP 端点。** ``com.xiaopeng.link`` 全量搜索
#   ``Tire``/``Tpms``/``psi``/``Pressure`` 只命中 MQTT 接收链：
#   ``mqtt/protocol/receive/bean/vehicle/status/MqttTpmsInfo.java:11-41``
#   （JSON key ``tpms_pressure_fl/fr/rl/rr`` 及对应 ``*_warn``），
#   ``MqttInstantCarStatusInfo.java:80``（key ``tpms``），
#   由 ``MqttReceiveHandler.java:1234-1241`` 转成 ``vehicle/status/TpmsInfo``。
#   这不是"没反编译出来"，是这条数据在 Android 上只经 MQTT 推送。
#   可证实的常量只有两个：``TpmsInfo.PRESSURE_INVALID = 701``
#   （``TpmsInfo.java:16``，无效读数哨兵）与告警枚举
#   ``Warn{NO(0), LOW1(1), LOW2(2), HIGH(4), INVALID(7)}``
#   （``TpmsInfo.java:74-79``）。**单位（psi / kPa / bar）两端 SDK 都没声明。**
# * **iOS 侧 ``XPVehicleSDK.TireModel`` 是同一套字段的镜像**：
#   CodingKeys ``itpmsFl/Fr/Rl/Rr`` + ``itpms*_Ts`` + ``itpms*Valid`` +
#   ``tpwFl/Fr/Rl/Rr``，序列化名字就是上面那八个 MQTT key
#   （主二进制 ``__TEXT,__cstring`` 偏移 79193056-79193280），
#   另有 ``XPTpmsState`` 枚举 HighPressureWarning / LowPressureL1Warning /
#   LowPressureL2Warning（偏移 79192944-79193029）。
# * 车辆状态快照 ``CarStatusModel`` 的 CodingKeys 里有一个顶层 ``tire``
#   （偏移 79074640-79074718：door/odo/**tire**/ota/chargeData/acStatus/
#   sentry/protectMode/steeringWheel/ext）。
#
# ``TIRE_DATA`` 是整个 iOS 二进制里**唯一**带胎压字样的 URL 字面量，也是
# 唯一可能承载胎压的 HTTP 路径。证据：
#
# * 主二进制 ``XiaoPengQiChe``，``__TEXT,__cstring`` 文件偏移 **79076352**
#   （vmaddr ``0x104b69c00``）。
# * 全二进制唯一的代码引用在 ``0x1008d1948``
#   （``adrp x8, 0x104b69000`` + ``add x8, x8, #0x180``，即 +0xC00），
#   说明它是某个 Swift ``static let`` 常量的初始化值，而非死字符串。
# * 归属文件：该串落在源码路径串 ``.../Business/VehicleStatus/CarStatusManager.swift``
#   （偏移 79075008）与下一个源码路径串（偏移 79076608，
#   ``.../Bluetooth/CentralManager/CentralManager+Live.swift``）之间的那一段里，
#   同段还有 ``searchMaintainStatus()``(79075584) 与
#   ``/sp-vowner-mapp/p/api/rvc/v3/getVehicleStatus``(79075296)。
#
# [INFERENCE] **方法与参数未证实**：按"只读数据拉取"取 GET + ``vin`` query。
# 真实动词需一次真机调用确认；见模块 docstring。
TIRE_DATA = Endpoint(
    "tire_data", "GET", "/maintenance-data/n/data/tire",
    summary="胎压（本项目唯一胎压 HTTP 路径；响应字段名待真机确认）",
    method_inferred=True,
)

# 车辆状态快照，Mona 通道。``CarStatusManager`` 用它刷新 ``CarStatusModel``，
# 而该模型的顶层键里就有 ``tire``（偏移 79074652），是胎压的备用来源。
# 证据：主二进制 cstring 偏移 79075296，与 TIRE_DATA 同段同文件。
# [INFERENCE] GET + vin query 未证实。
MONA_VEHICLE_STATUS = Endpoint(
    "mona_vehicle_status", "GET",
    "/sp-vowner-mapp/p/api/rvc/v3/getVehicleStatus",
    summary="车辆状态快照（CarStatusModel，含顶层 tire 子对象）",
    method_inferred=True,
)

# 维修模式（Mona 通道），与上面 MAINTAIN_STATUS 同义但走的是另一条链路。
# 证据：主二进制 cstring 偏移 79076208，与 searchMaintainStatus() 同段。
# [INFERENCE] GET + vin query 未证实。
MONA_REPAIR_MODE = Endpoint(
    "mona_repair_mode", "GET", "/sp-vowner-mapp/p/api/mode/v1/maint",
    summary="维修模式状态（Mona 通道，与 getMaintainStatusInfo 同义不同链路）",
    method_inferred=True,
)

# 进厂/维修工单进度。**两端一致，动词与参数都已证实。**
# Android：``com.xiaopeng.common.car.carshow.service.IRepairModelServiceApi.java:17``
# （URL_REPAIR_MODEL）、``:25-26``（``@POST`` + ``@Body Map<String,String>``），
# 请求体在 ``RepairModelService.java:28-29`` 确认为 ``{"vin": vin}``；
# 响应 ``RepairInfo``（``RepairInfo.java:7-16``）含 saName/saTel/preGetDate/
# repairOrderUrl/aroundOrderUrl/isRepairSign/isAuth/showDetail 及
# ``process{isAssign,isAppend,isRepairing,isFinish}``。
# iOS 同路径字面量在主二进制 cstring 偏移 80865222。
REPAIR_MODE_INFO = Endpoint(
    "repair_mode_info", "POST",
    "/ass/public/v1/module/maintenance/v1/vehicle/checkMode/info", style="body",
    summary="进厂工单进度（RepairInfo：服务站、预计进厂时间、各环节状态）",
)

# 是否已授权"维修模式下远程启动"。
# Android：``IRepairModelServiceApi.java:16``（URL_REPAIR_CHECK_AUTH）、
# ``:22-23``（``@GET`` + ``@Query("vin")``），响应 ``ServerRes<Boolean>``。
REPAIR_START_AUTH = Endpoint(
    "repair_start_auth", "GET", "/flow/cv2/remote/keyless/maintain/checkAuth",
    summary="维修模式下远程启动是否已授权（布尔）",
)

# 同一 Retrofit 接口里还有 ``flow/cv2/remote/keyless/maintain/authorize``
# （``IRepairModelServiceApi.java:15``、``:19-20``，``@POST``）。它是**写操作**：
# 授权在维修模式下远程启动车辆。本采集器只读，故不注册该端点。

REGISTRY: Dict[str, Endpoint] = {
    ep.name: ep for ep in (
        VEHICLES, VEHICLE_CAPABILITIES,
        WIDGET_VEHICLE_STATE,
        TRIPS_LIST, TRIP_DETAIL, TRIP_SUMMARY, DRIVE_OVERVIEW,
        TRIPS_HIST_ENTRANCE,
        ENERGY_DAY_DETAIL, ENERGY_DRIVE_SECTION, ENERGY_PREVIEW_LIST,
        ENERGY_WEEK_SUMMARY, ENERGY_VEHICLE_LIST, ENERGY_VEHICLE_INFO,
        LATEST_CHARGING_RECORD,
        MAINTAIN_STATUS, MAINTENANCE_PLAN, MAINTENANCE_RECORDS,
        TIRE_DATA, MONA_VEHICLE_STATUS, MONA_REPAIR_MODE,
        REPAIR_MODE_INFO, REPAIR_START_AUTH,
    )
}


def get(name: str) -> Endpoint:
    try:
        return REGISTRY[name]
    except KeyError:
        raise KeyError(f"unknown endpoint {name!r}; known: "
                       f"{sorted(REGISTRY)}") from None


def describe() -> str:
    """Human-readable dump of the registry, as printed by the ``endpoints``
    subcommand."""
    lines = []
    for ep in sorted(REGISTRY.values(), key=lambda e: e.path):
        # An inferred verb is marked here rather than only in the source
        # comment: this string is what `xpengmate endpoints` prints, and a
        # bare "GET" reads as a recovered fact. The README already says which
        # ones are guesses; the tool should not contradict that by printing
        # them identically to the twenty whose verb *is* recovered.
        method = ep.method + "?" if ep.method_inferred else ep.method
        lines.append(f"{method:<6} {ep.path}")
        if ep.summary:
            lines.append(f"      -> {ep.summary}")
        if ep.method_inferred:
            lines.append("      -> [INFERENCE] 动词未证实：路径有二进制证据，"
                         "HTTP 方法是推断的（首次真机调用后修正）")
    return "\n".join(lines)