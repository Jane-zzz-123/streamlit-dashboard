# -*- coding: utf-8 -*-
"""
FBA库存与在途衔接看板
=================================================================
修改点：
1. 移除本地文件上传，仅使用github远程数据源
2. 基准日固定为运行当日，不可选择历史日期，侧边栏动态展示真实日期
3. 到货后库存固定reset重置模式：断货到货后库存=批次到货数量，缺口不结转
4. 侧边栏仅保留口径文字说明，全部交互控件删除；删除MSKU侧边筛选
5. 适配3000+MSKU每日快照场景
6. 修复断货预警清单：使用返回的events_df，和单选店铺筛选联动
7. 新增 LOCAL_DATA_PATH 本地/共享盘数据源开关，支持迁移到常开电脑内网共享
8. 在途判定口径分来源调整：海外仓>80天异常；FBA到货日=基准日先+7再按>60判定并备注
9. 日均口径改为直接取「近14天日均」（兼容「近14天修正日均」列）
"""
import math
from datetime import date, datetime
from io import BytesIO
import numpy as np
import pandas as pd
import requests
# Streamlit 为可选导入：纯函数测试环境即使没装 streamlit 也能 import 本模块。
try:
    import streamlit as st
except Exception:  # pragma: no cover
    st = None
# =====================================================================
# 一、常量与默认口径
# =====================================================================
#: GitHub raw 默认数据源
GITHUB_RAW_URL = (
    "https://raw.githubusercontent.com/Jane-zzz-123/streamlit-dashboard/main/kucundate.xlsx"
)
#: 本地 / 公司共享盘数据源（迁移到常开电脑后填写；留空字符串则回退 GitHub 远程源）
#: 示例：r"D:\库存看板\kucundate.xlsx" 或 r"\\服务器IP\共享名\kucundate.xlsx"
LOCAL_DATA_PATH = r""
#: 各 sheet 名（注意中文与连字符，严格与源文件一致）
SHEET_TARGET = "需要分析的MSKU"
SHEET_DAY = "补货建议-当日"
SHEET_FBA = "补货建议-FBA在途"
SHEET_OW = "补货建议-海外仓在途"
SHEET_SALE = "MSKU-销量数据"

#: 历史三档加权权重（已停用，保留仅为兼容旧调用）
DEFAULT_WEIGHTS = (0.2, 0.3, 0.5)
#: 日均口径：直接取近14天日均（兼容旧表的「近14天修正日均」列名）
DAILY_COL_CANDIDATES = ("近14天日均", "近14天修正日均")
DAILY_METRIC_LABEL = "近14天日均"
#: FBA 在途异常阈值：运输时长 > 该天数判异常（天）
DEFAULT_THRESHOLD_DAYS = 60
#: 海外仓在途异常阈值：运输时长 > 该天数判异常（天）
DEFAULT_OW_THRESHOLD_DAYS = 80
#: FBA 预计到货时间=基准日时的顺延天数
FBA_BASE_DATE_SHIFT_DAYS = 7
#: 库存口径选项
STOCK_MODE_FBA_OW = "FBA库存+海外仓可用"
STOCK_MODE_FBA_ONLY = "仅FBA库存"

# 固定仅使用reset模式，移除carry
ARRIVAL_MODE_RESET = "reset"
ARRIVAL_MODE_LABELS = {
    ARRIVAL_MODE_RESET: "重置为批次数量（断货期未满足需求不结转）",
}

# =====================================================================
# 二、数据加载（纯函数，不调用 Streamlit）
# =====================================================================
def load_workbook(source=None):
    """读取工作簿并返回各业务表的字典。
    参数
    ----
    source : None | str | 文件类对象
        - None：从默认 GitHub raw 下载；
        - str：本地文件路径；
    返回
    ----
    dict
        键为 SHEET_* 常量，值为对应 DataFrame。
    """
    if source is None:
        if LOCAL_DATA_PATH:
            source = LOCAL_DATA_PATH
        else:
            resp = requests.get(GITHUB_RAW_URL, timeout=30)
            resp.raise_for_status()
            source = BytesIO(resp.content)
    target = pd.read_excel(source, sheet_name=SHEET_TARGET)
    day = pd.read_excel(source, sheet_name=SHEET_DAY)
    fba = pd.read_excel(source, sheet_name=SHEET_FBA)
    ow = pd.read_excel(source, sheet_name=SHEET_OW)
    sale = pd.read_excel(source, sheet_name=SHEET_SALE)
    return {
        "target": target,
        "day": day,
        "fba": fba,
        "ow": ow,
        "sale": sale,
    }


def _to_dt(series):
    """安全转 datetime，无法解析记为 NaT。"""
    return pd.to_datetime(series, errors="coerce")


# =====================================================================
# 三、日均计算（纯函数）
# =====================================================================
def normalize_weights(w28, w14, w7):
    """[已停用，保留兼容] 原三档权重归一化。当前口径直接取近14天日均。"""
    raw = [float(w28), float(w14), float(w7)]
    total = sum(raw)
    if total <= 0:
        return (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0), False
    norm = [x / total for x in raw]
    normalized = abs(total - 1.0) > 1e-9
    return tuple(norm), normalized


def calc_daily_14(sale_row):
    """计算单 MSKU 的日均：直接取「近14天日均」（兼容「近14天修正日均」列）。

    参数
    ----
    sale_row : dict | pandas.Series | None
        销量表该行；None 表示无销量记录（缺失）。
    返回
    ----
    (float | None, bool)
        (日均, 是否标记「日均缺失/为0」)。日均缺失或为 0 / 非有限值时标记 True，
        调用方不得除零。
    """
    if sale_row is None:
        return None, True

    def _num(col):
        val = sale_row.get(col) if hasattr(sale_row, "get") else getattr(sale_row, col, np.nan)
        return pd.to_numeric(val, errors="coerce")

    for col in DAILY_COL_CANDIDATES:
        v = _num(col)
        if pd.isna(v):
            continue
        if not np.isfinite(v) or v <= 0:
            # 日均为 0 / 非有限值：标记缺失/为0，不参与除法。
            return 0.0, True
        return float(v), False
    return None, True


def calc_weighted_daily(sale_row, weights=None):
    """[已停用，保留兼容] 转调 calc_daily_14，忽略 weights 参数。"""
    return calc_daily_14(sale_row)


# =====================================================================
# 四、行级异常判定（纯函数）
# =====================================================================
def flag_inbound(df, source, base_date, threshold=DEFAULT_THRESHOLD_DAYS,
                 ow_threshold=DEFAULT_OW_THRESHOLD_DAYS,
                 arrival_col=None, ship_col=None, order_col=None):
    """对在途明细逐行做异常判定（按来源区分口径）。

    口径（行级判定，全部固定）：
      - 海外仓（补货建议-海外仓在途）：
          (预计到货时间 - 发货时间).days > 80 → 异常，否则正常；
          不再使用「预计到货日=基准日」作为异常条件。
      - FBA（补货建议-FBA在途）：
          ① 预计到货时间（预计可售时间）== 基准日：
             先对预计到货时间 +7 天（到货时间列同步顺延），再按 +7 后运输时长判定：
               +7 后运输时长 > 60 → 异常，备注「预计到货时间+7的运输时长>60」；
               +7 后运输时长 <= 60 → 正常，额外备注「预计到货时间+7的运输时长<=60」。
          ② 预计到货时间 != 基准日：
             运输时长 > 60 → 异常，否则正常。
      - 发货时间缺失(NaT)：无法计算运输时长；FBA 且到货日=基准日时无法验证 +7 时长，
        标记异常并注明；其余情况跳过时长条件，原因中注明。
      - 原因列可能带额外备注，正常/异常一律以「是否异常」布尔列为准。

    参数
    ----
    df : DataFrame
        在途明细（FBA 或 海外仓）。
    source : str
        "FBA" 或 "海外仓"，用于原因文案与来源标注。
    base_date : date | datetime | Timestamp
        基准日。
    threshold : int
        FBA 异常阈值天数（默认 60）。
    ow_threshold : int
        海外仓异常阈值天数（默认 80）。
    arrival_col, ship_col, order_col : str
        到货时间列 / 发货时间列 / 单号列名（不传时按 FBA / 海外仓默认值）。

    返回
    ----
    DataFrame
        追加列：来源、发货时间、原始到货时间、到货时间、运输时长(天)、
        +7后运输时长(天)、是否异常、异常原因。
    """
    arrival_col = arrival_col or ("预计可售时间" if source == "FBA" else "预计到货时间")
    ship_col = ship_col or "发货时间"
    order_col = order_col or ("货件单号" if source == "FBA" else "单据号")
    out = df.copy()
    out["发货时间"] = _to_dt(out[ship_col])
    out["原始到货时间"] = _to_dt(out[arrival_col])
    base = pd.Timestamp(base_date).normalize()
    reasons = []
    is_abnormal = []
    durations = []
    adj_durations = []
    arrival_dates = []
    for _, row in out.iterrows():
        ship_t = row["发货时间"]
        arr_t = row["原始到货时间"]
        row_reasons = []
        abnormal = False
        duration = np.nan
        adj_duration = np.nan
        new_arrival = arr_t
        arrive_is_base = (not pd.isna(arr_t)) and (arr_t.normalize() == base)

        if source == "FBA" and arrive_is_base:
            # 到货日=基准日：先 +7，顺延后的日期同步用于后续衔接模拟
            new_arrival = arr_t.normalize() + pd.Timedelta(days=FBA_BASE_DATE_SHIFT_DAYS)
            if pd.isna(ship_t):
                row_reasons.append("发货时间缺失，无法计算预计到货时间+7的运输时长")
                abnormal = True
            else:
                duration = (arr_t.normalize() - ship_t.normalize()).days
                adj_duration = (new_arrival - ship_t.normalize()).days
                if adj_duration > threshold:
                    abnormal = True
                    row_reasons.append(f"预计到货时间+7的运输时长{int(adj_duration)}天>{threshold}")
                else:
                    abnormal = False
                    row_reasons.append("正常")
                    row_reasons.append(f"预计到货时间+7的运输时长{int(adj_duration)}天<={threshold}")
        elif pd.isna(ship_t):
            row_reasons.append("发货时间缺失，仅按到货日判定")
        else:
            duration = (arr_t.normalize() - ship_t.normalize()).days if not pd.isna(arr_t) else np.nan
            eff_threshold = ow_threshold if source == "海外仓" else threshold
            if not pd.isna(duration) and duration > eff_threshold:
                abnormal = True
                row_reasons.append(f"运输时长{int(duration)}天>{eff_threshold}")
            else:
                row_reasons.append("正常")

        reasons.append("；".join(row_reasons) if row_reasons else "正常")
        is_abnormal.append(abnormal)
        durations.append(duration)
        adj_durations.append(adj_duration)
        arrival_dates.append(new_arrival)

    out["来源"] = source
    out["单号"] = out[order_col].astype(str)
    out["到货时间"] = arrival_dates
    out["运输时长(天)"] = durations
    out["+7后运输时长(天)"] = adj_durations
    out["是否异常"] = is_abnormal
    out["异常原因"] = reasons
    return out


# =====================================================================
# 五、批次聚合（纯函数）
# =====================================================================
def aggregate_batches(fba_flag, ow_flag, only_normal=True):
    """将 FBA 与海外仓在途合并为统一到货时间线，并按 MSKU+到货日聚合批次。
    口径：同日多货件合并数量、保留单号列表；按到货日升序。
    异常行默认不参与衔接（only_normal=True 时过滤）。
    返回
    ----
    DataFrame
        列：MSKU、到货日、数量、来源、单号列表。
    """
    frames = []
    for df in (fba_flag, ow_flag):
        if df is None or df.empty:
            continue
        work = df
        if only_normal:
            work = work[~work["是否异常"]]
        if work.empty:
            continue
        frames.append(pd.DataFrame({
            "MSKU": work["MSKU"].astype(str),
            "到货日": work["到货时间"].dt.normalize(),
            "数量": pd.to_numeric(work["数量"], errors="coerce").fillna(0),
            "来源": work["来源"],
            "单号": work["单号"],
        }))
    if not frames:
        return pd.DataFrame(columns=["MSKU", "到货日", "数量", "来源", "单号列表"])
    allx = pd.concat(frames, ignore_index=True)

    def _join_unique(series):
        return "、".join(sorted({str(x) for x in series if str(x) != "nan"}))

    def _join_source(series):
        return "+".join(sorted(set(series.astype(str))))

    agg = (
        allx.groupby(["MSKU", "到货日"], as_index=False)
        .agg(数量=("数量", "sum"), 来源=("来源", _join_source), 单号列表=("单号", _join_unique))
        .sort_values(["MSKU", "到货日"])
        .reset_index(drop=True)
    )
    return agg


def _batches_for_msku(batch_df, msku):
    """取出某 MSKU 的批次列表（按到货日升序），供模拟与最大日均计算使用。"""
    sub = batch_df[batch_df["MSKU"].astype(str) == str(msku)]
    batches = []
    for _, row in sub.iterrows():
        batches.append({
            "arrival": pd.Timestamp(row["到货日"]).normalize(),
            "qty": float(row["数量"]),
            "source": row["来源"],
            "orders": row["单号列表"],
        })
    return batches


# =====================================================================
# 六、衔接模拟（纯函数）
# =====================================================================
def format_event(order_no, depletion, base_date, shortage_days, daily):
    """按用户给定中文格式拼接一条断货事件。
    格式：
      第N次：产品预计断货时间：YYYY/M/D，距离目前断货天数为：X，缺货天数：Y天，建议补货数量：Z
    - 日期不补零；中文标点；
    - 距离目前断货天数 = (depletion - base_date).days；
    - 建议补货数量 = ceil(缺货天数 × 日均)（整数，同时保留浮点理论值见返回字典）。
    """
    base = pd.Timestamp(base_date).normalize()
    dep = pd.Timestamp(depletion).normalize()
    dist = int((dep - base).days)
    suggest = int(math.ceil(shortage_days * daily - 1e-9))
    dep_str = f"{dep.year}/{dep.month}/{dep.day}"
    return (
        f"第{order_no}次：产品预计断货时间：{dep_str}，"
        f"距离目前断货天数为：{dist}，缺货天数：{shortage_days}天，建议补货数量：{suggest}"
    )


def simulate_msku(stock0, daily, batches, base_date, arrival_mode=ARRIVAL_MODE_RESET):
    """单 MSKU 衔接模拟（逐日 trace 版本）。"""
    base = pd.Timestamp(base_date).normalize()

    if daily is None or (not np.isfinite(daily)) or daily <= 0:
        return {
            "events": [],
            "depletion_date": None,
            "status": "日均缺失/为0",
            "trace": [{"date": base, "stock": float(stock0)}],
            "final_stock": float(stock0),
            "normal_batch_qty_sum": 0,
            "final_depletion_with_batches": None
        }

    depletion_initial = base + pd.Timedelta(days=int(math.floor(stock0 / daily)))

    if not batches:
        return {
            "events": [],
            "depletion_date": depletion_initial,
            "status": "正常",
            "trace": [{"date": base, "stock": float(stock0)}],
            "final_stock": float(stock0),
            "normal_batch_qty_sum": 0,
            "final_depletion_with_batches": depletion_initial
        }

    stock = float(stock0)
    last_date = base
    events = []
    trace = []

    # 逐日推演：从基准日开始，到最后一批到货日结束；之后再补一段消耗
    end_date = max(b["arrival"] for b in batches) if batches else base

    # 1) 从基准日到最后一批到货日，逐日推演
    day = base
    while day <= end_date:
        # 先扣当天销量
        stock -= daily

        # 判断是否断货
        if stock < 0:
            stock = 0

        # 当天是否有到货
        arrival_qty = sum(b["qty"] for b in batches if b["arrival"] == day)
        if arrival_qty > 0:
            if stock == 0:
                # reset模式：断货后到货，库存重置为到货数量
                stock = float(arrival_qty)
            else:
                stock += arrival_qty

        trace.append({"date": day, "stock": stock})
        day += pd.Timedelta(days=1)

    # 2) 最后一批到货后，继续逐日消耗，直到库存为0或继续展示若干天
    post_days = 30  # 可调整后续展示天数
    for i in range(1, post_days + 1):
        day = end_date + pd.Timedelta(days=i)
        stock -= daily
        if stock < 0:
            stock = 0
        trace.append({"date": day, "stock": stock})

    # 3) 重新识别断货事件（按“库存由>0变为0”的时间点）
    for i in range(1, len(trace)):
        prev_stock = trace[i - 1]["stock"]
        curr_stock = trace[i]["stock"]
        dep_date = trace[i]["date"]

        if prev_stock > 0 and curr_stock == 0:
            # 找到最近下一批到货日
            next_arrivals = [b["arrival"] for b in batches if b["arrival"] >= dep_date]
            if next_arrivals:
                arrival_date = min(next_arrivals)
                shortage_days = int((arrival_date - dep_date).days)
                suggest = int(math.ceil(shortage_days * daily - 1e-9))

                events.append({
                    "order_no": len(events) + 1,
                    "depletion": dep_date,
                    "shortage_days": shortage_days,
                    "daily": daily,
                    "suggest_qty": suggest,
                    "suggest_qty_float": shortage_days * daily,
                    "text": format_event(len(events) + 1, dep_date, base, shortage_days, daily),
                })

    final_stock = trace[-1]["stock"] if trace else stock
    final_depletion_with_batches = None
    if final_stock > 0:
        final_depletion_with_batches = trace[-1]["date"]
    else:
        # 取第一次库存到0的日期
        zero_points = [t["date"] for t in trace if t["stock"] == 0]
        if zero_points:
            final_depletion_with_batches = zero_points[0]

    normal_batch_qty_sum = sum(b["qty"] for b in batches)
    status = "断货" if events else "正常"

    return {
        "events": events,
        "depletion_date": depletion_initial,
        "status": status,
        "trace": trace,
        "final_stock": final_stock,
        "normal_batch_qty_sum": normal_batch_qty_sum,
        "final_depletion_with_batches": final_depletion_with_batches
    }



def max_sustainable_daily(stock0, batches, base_date):
    """假设在途全部按时到货且不断货，计算「可以接上的最大日均」。
    口径（仅用正常批次；异常批次不参与）：
      对每个批次 i（到货日 a_i，间隔 d_i = (a_i - base).days > 0）：
        该批次前可用量 = stock0 + Σ_{j<i} 批次j数量；
        可承接日均上限_i = 可用量 / d_i；
      最大可承接日均 = min_i 上限_i；瓶颈批次取约束最紧的那一批。
      间隔 d_i = 0 的批次跳过；无有效批次时返回 (None, None)。
    返回
    ----
    (float | None, dict | None)
        (最大可承接日均, 瓶颈批次信息)。结果保证为有限非负数。
    """
    base = pd.Timestamp(base_date).normalize()
    best = None
    bottleneck = None
    cum = float(stock0)
    for batch in batches:
        arrival = batch["arrival"]
        d = (arrival - base).days
        if d <= 0:
            # 间隔为 0 的批次不参与约束计算。
            cum += batch["qty"]
            continue
        capacity = cum / d
        if best is None or capacity < best:
            best = capacity
            bottleneck = batch
        cum += batch["qty"]
    if best is None or not np.isfinite(best):
        return None, None
    return max(best, 0.0), bottleneck


# =====================================================================
# 七、结果组装（纯函数）
# =====================================================================
def build_results(workbook, base_date, threshold, stock_mode, weights=None):
    """组装 MSKU 结果明细、断货事件、正常批次、异常明细四张表。
    参数
    ----
    workbook : dict
        load_workbook 返回的字典。
    base_date : 基准日
    threshold : 异常阈值天数
    stock_mode : STOCK_MODE_* 库存口径
    weights : 归一化权重元组
    返回
    ----
    dict
        result_df / events_df / batches_df / abnormal_df / inbound_detail_df / meta
    """
    target = workbook["target"]
    day = workbook["day"]
    fba = workbook["fba"]
    ow = workbook["ow"]
    sale = workbook["sale"]
    target_mskus = [str(x) for x in target["MSKU"].tolist()]
    day_idx = day.set_index(day["MSKU"].astype(str))
    sale_idx = sale.set_index(sale["MSKU"].astype(str))
    # 行级异常判定（FBA 60天 / 海外仓 80天）
    fba_flag = flag_inbound(fba, "FBA", base_date, threshold=threshold)
    ow_flag = flag_inbound(ow, "海外仓", base_date, threshold=threshold,
                           ow_threshold=DEFAULT_OW_THRESHOLD_DAYS)
    # 批次聚合（仅正常行参与衔接）
    batch_df = aggregate_batches(fba_flag, ow_flag, only_normal=True)
    result_rows = []
    event_rows = []
    sim_by_msku = {}
    daily_by_msku = {}
    for msku in target_mskus:
        day_row = day_idx.loc[msku] if msku in day_idx.index else None
        sale_row = sale_idx.loc[msku] if msku in sale_idx.index else None
        fba_stock = float(pd.to_numeric(day_row.get("FBA库存"), errors="coerce")) if day_row is not None else 0.0
        sellable = float(pd.to_numeric(day_row.get("可售"), errors="coerce")) if day_row is not None else 0.0
        ow_avail = float(pd.to_numeric(day_row.get("海外仓可用"), errors="coerce")) if day_row is not None else 0.0
        shop = day_row.get("店铺") if day_row is not None else ""
        product = day_row.get("品名") if day_row is not None else ""
        # 库存口径：默认 FBA库存+海外仓可用；可选仅FBA库存。
        if stock_mode == STOCK_MODE_FBA_ONLY:
            stock0 = fba_stock
        else:
            stock0 = fba_stock + ow_avail
        daily, daily_missing = calc_daily_14(sale_row)
        # 该 MSKU 的正常 / 异常在途
        fba_sub = fba_flag[fba_flag["MSKU"].astype(str) == msku]
        ow_sub = ow_flag[ow_flag["MSKU"].astype(str) == msku]
        normal_sub = pd.concat(
            [fba_sub[~fba_sub["是否异常"]], ow_sub[~ow_sub["是否异常"]]],
            ignore_index=True,
        )
        abnormal_sub = pd.concat(
            [fba_sub[fba_sub["是否异常"]], ow_sub[ow_sub["是否异常"]]],
            ignore_index=True,
        )
        abnormal_qty_sum = pd.to_numeric(abnormal_sub["数量"], errors="coerce").fillna(0).sum()
        batches = _batches_for_msku(batch_df, msku)
        sim = simulate_msku(stock0, daily, batches, base_date, arrival_mode=ARRIVAL_MODE_RESET)
        sim_by_msku[msku] = sim
        daily_by_msku[msku] = None if daily_missing else daily
        max_daily, bottleneck = max_sustainable_daily(stock0, batches, base_date)
        if max_daily is None:
            max_daily_val = np.nan
        else:
            max_daily_val = round(max_daily, 2)
        depletion_date = sim["depletion_date"]
        # 现有库存构成说明（D2）：随库存口径动态变化。
        stock_composition = ("FBA库存+海外仓可用" if stock_mode == STOCK_MODE_FBA_OW
                              else "FBA库存")
        result_rows.append({
            "MSKU": msku,
            "店铺": shop,
            "品名": product,
            "FBA库存": fba_stock,
            "可售": sellable,
            "海外仓可用": ow_avail,
            "现有库存": stock0,
            "现有库存构成": stock_composition,
            "近14天日均": (0.0 if daily_missing else round(daily, 2)),
            "日均缺失/为0": daily_missing,
            "FBA+AWD库存预计用完时间": depletion_date,
            "正常批次数": len(batches),
            "异常批次数": len(abnormal_sub),
            "断货次数": len(sim["events"]),
            "最大可承接日均": max_daily_val,
            "状态": sim["status"],
            "正常批次在途数量": sim["normal_batch_qty_sum"],
            "异常批次在途数量": abnormal_qty_sum,
            "FBA+AWD+在途预计用完时间": sim["final_depletion_with_batches"],
        })
        for ev in sim["events"]:
            event_rows.append({
                "MSKU": msku,
                "店铺": shop,  # 新增这一行，用于筛选联动
                "第N次": ev["order_no"],
                "产品预计断货时间": ev["depletion"].normalize(),
                "距离目前断货天数为": int((ev["depletion"].normalize() - pd.Timestamp(base_date).normalize()).days),
                "缺货天数": ev["shortage_days"],
                "建议补货数量": ev["suggest_qty"],
                "建议补货数量(浮点理论值)": round(ev["suggest_qty_float"], 2),
                "事件文案": ev["text"],
            })
    result_df = pd.DataFrame(result_rows)
    events_df = pd.DataFrame(event_rows)
    # 正常批次明细表（展开到 MSKU+到货日）
    batches_df = batch_df.copy()
    # 异常明细（仅目标 MSKU）
    target_set = set(target_mskus)
    abnormal_df = pd.concat([fba_flag, ow_flag], ignore_index=True)
    abnormal_df = abnormal_df[abnormal_df["MSKU"].astype(str).isin(target_set)]
    abnormal_df = abnormal_df[abnormal_df["是否异常"]].reset_index(drop=True)
    # 完整在途明细（正常+异常，供下钻展示与导出）
    inbound_detail_df = pd.concat([fba_flag, ow_flag], ignore_index=True)
    inbound_detail_df = inbound_detail_df[inbound_detail_df["MSKU"].astype(str).isin(target_set)]
    inbound_detail_df["是否参与衔接"] = ~inbound_detail_df["是否异常"]
    inbound_detail_df = inbound_detail_df.reset_index(drop=True)
    return {
        "result_df": result_df,
        "events_df": events_df,
        "batches_df": batches_df,
        "abnormal_df": abnormal_df,
        "inbound_detail_df": inbound_detail_df,
        "fba_flag": fba_flag,
        "ow_flag": ow_flag,
        "sim_by_msku": sim_by_msku,
        "daily_by_msku": daily_by_msku,
        "meta": {
            "base_date_real": pd.Timestamp(base_date).normalize(),
            "threshold": threshold,
            "ow_threshold": DEFAULT_OW_THRESHOLD_DAYS,
            "fba_base_date_shift_days": FBA_BASE_DATE_SHIFT_DAYS,
            "stock_mode": stock_mode,
            "arrival_mode": ARRIVAL_MODE_RESET,
            "arrival_mode_label": ARRIVAL_MODE_LABELS[ARRIVAL_MODE_RESET],
            "daily_metric": DAILY_METRIC_LABEL,
        },
    }


# =====================================================================
# 八、UI 层（所有 Streamlit 调用集中在此，纯函数不依赖 st）
# =====================================================================
def _download_excel_bundle(results):
    """把结果各表写成多 sheet Excel，返回 BytesIO。"""
    import openpyxl  # noqa: F401
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        results["result_df"].to_excel(writer, sheet_name="MSKU结果", index=False)
        results["events_df"].to_excel(writer, sheet_name="断货事件", index=False)
        results["batches_df"].to_excel(writer, sheet_name="正常批次", index=False)
        results["abnormal_df"].to_excel(writer, sheet_name="异常明细", index=False)
        meta = results.get("meta", {})
        meta_rows = [
            ["基准日", pd.Timestamp(meta.get("base_date_real")).date() if meta.get("base_date_real") is not None else ""],
            ["FBA异常阈值天数", meta.get("threshold", "")],
            ["海外仓异常阈值天数", meta.get("ow_threshold", "")],
            ["FBA预计到货日=基准日顺延天数", meta.get("fba_base_date_shift_days", "")],
            ["库存口径", meta.get("stock_mode", "")],
            ["到货后库存口径", meta.get("arrival_mode_label", "")],
            ["到货后库存口径(代码)", meta.get("arrival_mode", "")],
            ["日均口径", meta.get("daily_metric", "")],
        ]
        pd.DataFrame(meta_rows, columns=["参数", "值"]).to_excel(
            writer, sheet_name="口径元信息", index=False)
    buf.seek(0)
    return buf


def _render_sidebar(base_date):
    """渲染侧边栏：**仅标题+静态口径文字，无任何交互控件**"""
    if st is None:
        raise RuntimeError("Streamlit 未安装，无法渲染 UI。")
    st.sidebar.header("⚙️ 看板参数与口径说明")
    st.sidebar.markdown(f"""
> **基准日：{base_date}（最新库存时间，不支持历史回放）**

**📊日均计算口径【固定】**
- 直接取销量表「近14天日均」（兼容「近14天修正日均」），不再做三档加权

**🚚在途货件判定口径【固定】**
1. 海外仓（补货建议-海外仓在途）：运输时长 > 80 天 → 标记异常
2. FBA（补货建议-FBA在途）：
   - 预计到货时间（预计可售时间）= 基准日：先 +7 天再算运输时长；+7 后 > 60 天 → 异常（备注「预计到货时间+7的运输时长>60」）；≤ 60 天 → 正常（额外备注「预计到货时间+7的运输时长<=60」）
   - 预计到货时间 ≠ 基准日：运输时长 > 60 天 → 异常
3. 异常货件**不参与库存衔接模拟**，不视作可接上库存

**📦到货后库存模拟规则【固定 reset重置模式】**
> 如果在本批到货前已经断货，货物抵达时库存直接设置为本批到货数量；
> 断货期间损失的需求缺口不向后结转，从此新库存重新向后推演消耗。

**📦库存计算口径【固定】**
> 初始可用库存 = FBA库存 + 海外仓可用库存
""")
    threshold = DEFAULT_THRESHOLD_DAYS
    stock_mode = STOCK_MODE_FBA_OW
    return {
        "threshold": int(threshold),
        "stock_mode": stock_mode,
    }


def _render_chart(trace, events):
    """用 plotly 画库存消耗与到货时间线。
    时序：先消耗下降，到货后向上跳升；断货红色标记+箭头标注
    """
    import plotly.graph_objects as go
    fig = go.Figure()
    dates = [t["date"] for t in trace]
    stocks = [t["stock"] for t in trace]

    # 库存阶梯线：vh = 先垂直变化，再水平延续（符合：先消耗，到货抬升）
    fig.add_trace(go.Scatter(
        x=dates,
        y=stocks,
        mode="lines+markers",
        name="库存",
        line=dict(shape="vh", color="#2E8B57"),
        hovertemplate="日期: %{x}<br>库存: %{y}<extra></extra>"
    ))

    # 断货事件：红色叉号 + 箭头注释
    for ev in events:
        dep_date = ev["depletion"]
        order_no = ev["order_no"]
        # 标记点
        fig.add_trace(go.Scatter(
            x=[dep_date],
            y=[0],
            mode="markers",
            marker=dict(color="#DC143C", size=12, symbol="x"),
            showlegend=False
        ))
        # 箭头文字标注
        fig.add_annotation(
            x=dep_date,
            y=0,
            text=f"第{order_no}次断货",
            showarrow=True,
            arrowhead=2,
            arrowcolor="#DC143C",
            font=dict(color="#DC143C"),
            yshift=10
        )

    fig.update_layout(
        title="库存消耗与到货时间线",
        xaxis_title="日期",
        yaxis_title="库存数量",
        height=380,
        margin=dict(l=20, r=20, t=40, b=20),
        showlegend=False,
        xaxis=dict(
            tickformat="%Y/%m/%d",
            ticklabelmode="period"
        )
    )
    st.plotly_chart(fig, use_container_width=True)



def main():
    """Streamlit UI 入口。"""
    if st is None:
        raise RuntimeError("Streamlit 未安装，无法启动看板。")
    st.set_page_config(
        page_title="FBA库存与在途衔接看板",
        page_icon="📦",
        layout="wide",
    )
    st.title("📦 FBA库存与在途衔接看板")
    st.caption("计算 FBA 库存 + 海外仓库存能否接上在途补货（FBA 在途 + 海外仓在途）｜基准日=运行当日")
    base_date = date.today()
    cfg = _render_sidebar(base_date)

    spinner = "正在加载本地库存数据…" if LOCAL_DATA_PATH else "正在加载 GitHub 数据…"
    cache_ttl = 30 if LOCAL_DATA_PATH else 3600

    @st.cache_data(ttl=cache_ttl, show_spinner=spinner)
    def _load_github():
        return load_workbook(None)

    if st.button("🔄 刷新数据（覆盖 Excel 后点此立即生效）"):
        st.cache_data.clear()
        st.rerun()

    try:
        workbook = _load_github()
    except Exception as exc:
        st.error(f"数据加载失败：{exc}")
        st.stop()
        return

    results = build_results(
        workbook,
        base_date=base_date,
        threshold=cfg["threshold"],
        stock_mode=cfg["stock_mode"],
    )
    result_df = results["result_df"]
    events_df = results["events_df"]
    inbound_detail = results["inbound_detail_df"]
    # ========== 店铺筛选器 ==========
    shop_list_raw = sorted(result_df["店铺"].dropna().unique().tolist())
    shop_options = ["全部"] + shop_list_raw
    selected_shop = st.selectbox("店铺筛选", options=shop_options, index=0)

    # 执行过滤
    if selected_shop == "全部":
        view_df = result_df.copy()
        filtered_events = events_df.copy()
    else:
        view_df = result_df[result_df["店铺"] == selected_shop].copy()
        filtered_events = events_df[events_df["店铺"] == selected_shop].copy()
    # =================================

    # ---------------- 1) 顶部汇总指标卡 ----------------
    st.subheader("📊 汇总指标")
    n_total = len(view_df)
    n_stockout = int((view_df["状态"] == "断货").sum())
    n_normal_msku = int((view_df["状态"] == "正常").sum())

    # 三列布局：分析MSKU数｜断货MSKU数｜正常MSKU数
    c1, c2, c3 = st.columns(3)
    c1.metric("分析 MSKU 数", n_total)
    c2.metric("断货 MSKU 数", n_stockout)
    c3.metric("正常 MSKU 数", n_normal_msku)
    st.markdown("---")
    # ========== 断货清单展示 ==========
    stockout_df = view_df[view_df["状态"] == "断货"].copy()

    if len(stockout_df) > 0:
        st.markdown("### ⚠️ 断货预警清单")
        for _, row in stockout_df.iterrows():
            msku = row["MSKU"]
            name = row["品名"]
            daily_avg = row.get("近14天日均", 0.0)
            st.error(f"【断货】{msku}｜{name}｜按照日均{daily_avg:.2f}")

            sub_events = filtered_events[filtered_events["MSKU"] == msku]
            if len(sub_events) > 0:
                for _, er in sub_events.iterrows():
                    dep_date_str = er["产品预计断货时间"].strftime("%Y/%m/%d")
                    line = (
                        f"- 第{er['第N次']}次：产品预计断货时间：{dep_date_str}，"
                        f"距离目前断货天数为：{er['距离目前断货天数为']}，"
                        f"缺货天数：{er['缺货天数']}天，"
                        f"建议补货数量：{er['建议补货数量']}"
                    )
                    st.write(line)
            else:
                st.write("- 暂无断货事件明细")
    else:
        st.success("✅ 当前筛选范围内没有断货 MSKU")

    st.markdown("---")
    # ---------------- 2) MSKU 结果明细表 ----------------
    meta = results["meta"]
    st.subheader("📋 MSKU 结果明细")
    st.caption(
        f"当前口径：库存=「{meta['stock_mode']}」；到货后库存=「{meta['arrival_mode_label']}」；"
        f"现有库存构成：{view_df['现有库存构成'].iloc[0] if len(view_df) else meta['stock_mode']}"
    )
    show_cols = [
        "MSKU", "店铺", "品名", "FBA库存", "可售", "海外仓可用",
        "现有库存", "近14天日均", "FBA+AWD库存预计用完时间",
        "正常批次数", "正常批次在途数量",
        "异常批次数", "异常批次在途数量",
        "FBA+AWD+在途预计用完时间",
        "断货次数", "最大可承接日均", "状态",
    ]
    st.dataframe(view_df[show_cols], use_container_width=True, height=360, hide_index=True)
    # ---------------- 导出按钮 ----------------
    st.subheader("📥 导出")
    excel_buf = _download_excel_bundle(results)
    st.download_button(
        f"导出 Excel，基准日:{base_date}",
        data=excel_buf,
        file_name=f"FBA库存在途衔接结果_{base_date}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    st.markdown("---")
    # ---------------- 3) 单 MSKU 下钻（页面主体selectbox，不属于侧边栏，保留） ----------------
    # ---------------- 3) 单 MSKU 下钻 ----------------
    st.subheader("🔍 单 MSKU 下钻")
    drill_df = view_df.copy()
    if not drill_df.empty:
        # 搜索框：MSKU / 品名模糊过滤
        search_keyword = st.text_input("🔎 搜索 MSKU / 品名", placeholder="输入MSKU编号或品名关键词过滤")
        if search_keyword.strip():
            kw = search_keyword.strip()
            drill_df = drill_df[
                drill_df["MSKU"].astype(str).str.contains(kw, case=False, na=False) |
                drill_df["品名"].astype(str).str.contains(kw, case=False, na=False)
                ].copy()

        if drill_df.empty:
            st.warning("未匹配到包含关键词的 MSKU。")
        else:
            # 下拉选项：MSKU｜品名
            option_map = {
                f"{row['MSKU']}｜{row['品名']}": row["MSKU"]
                for _, row in drill_df.iterrows()
            }
            option_labels = list(option_map.keys())
            selected_label = st.selectbox(
                "选择 MSKU",
                options=option_labels,
                index=0
            )
            drill_msku = option_map[selected_label]
            row = view_df[view_df["MSKU"] == drill_msku].iloc[0]

            # 展示当前选中
            st.markdown(f"**当前选中：{row['MSKU']}｜{row['品名']}**")
            d1, d2, d3, d4 = st.columns(4)
            d1.metric("现有库存", row["现有库存"], help=f"构成：{row.get('现有库存构成', '')}")
            d2.metric("近14天日均", row["近14天日均"])
            d3.metric("断货次数", row["断货次数"])
            d4.metric("状态", row["状态"])

            # 断货事件
            st.markdown("**断货事件**")
            ev_sub = filtered_events[filtered_events["MSKU"] == drill_msku]
            if ev_sub.empty:
                st.info("该 MSKU 无断货事件。")
            else:
                for _, ev in ev_sub.iterrows():
                    st.markdown(f"- {ev['事件文案']}")
                    st.caption(
                        f"  浮点理论补货量：{ev.get('建议补货数量(浮点理论值)', '')}"
                    )

            # 在途明细：正常在前按到货时间升序，异常放后面
            st.markdown("**在途明细**")
            detail_sub = inbound_detail[inbound_detail["MSKU"] == drill_msku].copy()
            detail_sub["到货时间"] = pd.to_datetime(detail_sub["到货时间"], errors="coerce")
            df_normal = detail_sub[~detail_sub["是否异常"]].sort_values("到货时间", ascending=True)
            df_abnormal = detail_sub[detail_sub["是否异常"]].sort_values("到货时间", ascending=True)
            detail_sub_sorted = pd.concat([df_normal, df_abnormal], ignore_index=True)

            detail_cols = [
                "来源", "单号", "数量", "发货时间", "原始到货时间", "到货时间",
                "运输时长(天)", "+7后运输时长(天)", "异常原因", "是否参与衔接",
            ]
            st.dataframe(detail_sub_sorted[detail_cols], use_container_width=True, height=260, hide_index=True)

            # 库存时间线（这里依赖你内部 sim trace 和 _render_chart 实现）
            sim = results["sim_by_msku"][drill_msku]
            _render_chart(sim["trace"], sim["events"])
    else:
        st.warning("当前筛选条件下无 MSKU。")
    st.success("✅ 看板加载完成。")


if __name__ == "__main__":
    main()
