# -*- coding: utf-8 -*-
"""
FBA库存与在途衔接看板
=================================================================
用途：计算 FBA 库存 + 海外仓库存能否接上在途补货（FBA 在途 + 海外仓在途）。

结构说明（便于测试）：
- 模块内只放「纯函数」，所有 Streamlit 调用都集中在 main() 内；
- `if __name__ == "__main__": main()` 守卫：
  * `streamlit run fba_stock_coverage.py` 正常启动 UI；
  * 普通 `import fba_stock_coverage` 不会触发任何 Streamlit 调用，测试脚本可直接 import 纯函数断言。

依赖（与仓库 requirements.txt 一致，不引入额外重依赖）：
  streamlit==1.40.1 / pandas / numpy / plotly / openpyxl / requests

默认数据源（公开 GitHub raw，可读、无需密钥）：
  https://raw.githubusercontent.com/Jane-zzz-123/streamlit-dashboard/main/kucundate.xlsx
侧边栏提供本地上传 xlsx 兜底，上传后优先使用上传文件。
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
# 一、常量与默认口径（用户原文未细化处按下列默认实现，均可在侧边栏调整）
# =====================================================================

#: GitHub raw 默认数据源
GITHUB_RAW_URL = (
    "https://raw.githubusercontent.com/Jane-zzz-123/streamlit-dashboard/main/kucundate.xlsx"
)

#: 各 sheet 名（注意中文与连字符，严格与源文件一致）
SHEET_TARGET = "需要分析的MSKU"
SHEET_DAY = "补货建议-当日"
SHEET_FBA = "补货建议-FBA在途"
SHEET_OW = "补货建议-海外仓在途"
SHEET_SALE = "MSKU-销量数据"
#: 「核对」sheet 仅人工核对，不参与计算。

#: 默认三档加权权重（近28天 / 近14天 / 近7天）。默认口径，可在侧边栏调整。
DEFAULT_WEIGHTS = (0.2, 0.3, 0.5)
#: 默认异常阈值：运输时长 > 该天数判异常（天）。默认口径，可在侧边栏调整。
DEFAULT_THRESHOLD_DAYS = 60

#: 库存口径选项
STOCK_MODE_FBA_OW = "FBA库存+海外仓可用"
STOCK_MODE_FBA_ONLY = "仅FBA库存"

#: 到货后库存口径选项（D1）
#: reset：断货后到货，库存重置为该批数量（断货期未满足需求不向后结转）——权威默认口径；
#: carry：缺口结转，到货后库存 = 本批数量 + 到货前库存 - 期间需求（可为负，旧口径）。
ARRIVAL_MODE_RESET = "reset"
ARRIVAL_MODE_CARRY = "carry"
ARRIVAL_MODE_LABELS = {
    ARRIVAL_MODE_RESET: "重置为批次数量（默认，推荐：断货期未满足需求不结转）",
    ARRIVAL_MODE_CARRY: "缺口结转（负库存：旧口径，缺口由本批补足）",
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
        - 文件类对象（BytesIO / streamlit 上传文件）：直接读取。

    返回
    ----
    dict
        键为 SHEET_* 常量，值为对应 DataFrame。
    """
    if source is None:
        resp = requests.get(GITHUB_RAW_URL, timeout=30)
        resp.raise_for_status()
        source = BytesIO(resp.content)

    # pd.read_excel 同时支持本地路径字符串与文件类对象。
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
# 三、权重与加权日均（纯函数）
# =====================================================================

def normalize_weights(w28, w14, w7):
    """对三档权重做归一化。

    默认口径：用户输入权重和不为 1 时，按 w_i / sum 归一化后使用。
    所有权重之和 <= 0 时，等权 1/3 兜底。

    返回
    ----
    (tuple[float, float, float], bool)
        归一化后的权重；是否发生过归一化（原始权重和 != 1）。
    """
    raw = [float(w28), float(w14), float(w7)]
    total = sum(raw)
    if total <= 0:
        return (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0), False
    norm = [x / total for x in raw]
    normalized = abs(total - 1.0) > 1e-9
    return tuple(norm), normalized


def calc_weighted_daily(sale_row, weights):
    """计算单 MSKU 的加权日均。

    口径：加权日均 = w28*近28天修正日均 + w14*近14天修正日均 + w7*近7天修正日均。

    参数
    ----
    sale_row : dict | pandas.Series | None
        销量表该行；None 表示无销量记录（缺失）。
    weights : tuple
        归一化后的三档权重。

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

    v28 = _num("近28天修正日均")
    v14 = _num("近14天修正日均")
    v7 = _num("近7天修正日均")

    if any(pd.isna(v) for v in (v28, v14, v7)):
        return None, True

    daily = weights[0] * v28 + weights[1] * v14 + weights[2] * v7
    if daily is None or not np.isfinite(daily) or daily <= 0:
        # 日均为 0 / 非有限值：标记缺失/为0，不参与除法。
        return 0.0, True

    return float(daily), False


# =====================================================================
# 四、行级异常判定（纯函数）
# =====================================================================

def flag_inbound(df, source, base_date, threshold=DEFAULT_THRESHOLD_DAYS,
                 arrival_col=None, ship_col=None, order_col=None):
    """对在途明细逐行做异常判定。

    口径（行级判定，默认口径，阈值可在侧边栏调整）：
      - FBA 行：(预计可售时间 - 发货时间).days > 阈值，或 预计可售时间.date()==基准日 → 异常；
      - 海外仓行：(预计到货时间 - 发货时间).days > 阈值，或 预计到货时间.date()==基准日 → 异常；
      - 发货时间缺失(NaT)：跳过时长条件，仅按「到货日期==基准日」判定，并在原因中注明；
      - 一行可能有多个原因，用分号连接；否则原因记为「正常」。

    参数
    ----
    df : DataFrame
        在途明细（FBA 或 海外仓）。
    source : str
        "FBA" 或 "海外仓"，用于原因文案与来源标注。
    base_date : date | datetime | Timestamp
        基准日。
    threshold : int
        异常阈值天数。
    arrival_col, ship_col, order_col : str
        到货时间列 / 发货时间列 / 单号列名（不传时按 FBA / 海外仓默认值）。

    返回
    ----
    DataFrame
        追加列：来源、发货时间、到货时间、运输时长(天)、是否异常、异常原因。
    """
    arrival_col = arrival_col or ("预计可售时间" if source == "FBA" else "预计到货时间")
    ship_col = ship_col or "发货时间"
    order_col = order_col or ("货件单号" if source == "FBA" else "单据号")

    out = df.copy()
    out["发货时间"] = _to_dt(out[ship_col])
    out["到货时间"] = _to_dt(out[arrival_col])
    base = pd.Timestamp(base_date).normalize()

    reasons = []
    is_abnormal = []
    durations = []

    for _, row in out.iterrows():
        ship_t = row["发货时间"]
        arr_t = row["到货时间"]
        row_reasons = []

        if pd.isna(ship_t):
            # 发货时间缺失：跳过时长条件，仅按到货日判定。
            duration = np.nan
            long_flag = False
            row_reasons.append("发货时间缺失，仅按到货日判定")
        else:
            duration = (arr_t.normalize() - ship_t.normalize()).days if not pd.isna(arr_t) else np.nan
            long_flag = (not pd.isna(duration)) and duration > threshold
            if long_flag:
                row_reasons.append(f"运输时长{int(duration)}天>{threshold}")

        arrive_flag = (not pd.isna(arr_t)) and (arr_t.normalize() == base)
        if arrive_flag:
            label = "预计可售日=基准日" if source == "FBA" else "预计到货日=基准日"
            row_reasons.append(label)

        abnormal = bool(long_flag or arrive_flag)
        reasons.append("；".join(row_reasons) if row_reasons else "正常")
        is_abnormal.append(abnormal)
        durations.append(duration)

    out["来源"] = source
    out["单号"] = out[order_col].astype(str)
    out["运输时长(天)"] = durations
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
    """单 MSKU 衔接模拟。

    参数
    ----
    stock0 : float
        初始现有库存（按侧边栏库存口径计算后的结果）。
    daily : float | None
        加权日均；None / <=0 视为日均缺失/为0。
    batches : list[dict]
        正常批次列表（已按到货日升序），元素含 arrival / qty / source / orders。
    base_date : 基准日
    arrival_mode : str
        到货后库存口径（D1）：``ARRIVAL_MODE_RESET``（默认）断货后到货库存重置为该批数量；
        ``ARRIVAL_MODE_CARRY`` 缺口结转，库存 = 本批数量 + 到货前库存 - 期间需求（可为负）。

    返回
    ----
    dict
        events：事件字典列表（含格式化文案）；
        depletion_date：不补货情况下的库存耗尽日（base + floor(stock0/daily)）；
        status：正常 / 断货 / 日均缺失/为0 / 无正常在途；
        trace：库存时间线（date, stock），用于绘图；
        final_stock：最后一批到货后的库存。
    """
    base = pd.Timestamp(base_date).normalize()

    # 日均缺失 / 为 0：不产生到货缺口型断货事件，单独标记风险，不伪造缺货天数。
    if daily is None or (not np.isfinite(daily)) or daily <= 0:
        return {
            "events": [],
            "depletion_date": None,
            "status": "日均缺失/为0",
            "trace": [{"date": base, "stock": float(stock0)}],
            "final_stock": float(stock0),
        }

    # 不补货情况下的初始耗尽日：base + floor(stock0/daily)。
    depletion_initial = base + pd.Timedelta(days=int(math.floor(stock0 / daily)))

    # 无正常在途：不产生到货缺口型事件，单独标记风险。
    if not batches:
        return {
            "events": [],
            "depletion_date": depletion_initial,
            "status": "无正常在途",
            "trace": [{"date": base, "stock": float(stock0)}],
            "final_stock": float(stock0),
        }

    stock = float(stock0)
    last_date = base
    events = []
    trace = [{"date": base, "stock": stock}]

    for batch in batches:
        arrival = batch["arrival"]
        qty = batch["qty"]
        elapsed = (arrival - last_date).days
        demand = daily * elapsed

        if stock < demand:
            # 本批到货前发生断货。
            depletion = last_date + pd.Timedelta(days=int(math.floor(stock / daily)))
            shortage_days = int((arrival - depletion).days)
            if shortage_days > 0:
                suggest = int(math.ceil(shortage_days * daily - 1e-9))
                events.append({
                    "order_no": len(events) + 1,
                    "depletion": depletion,
                    "shortage_days": shortage_days,
                    "daily": daily,
                    "suggest_qty": suggest,
                    "suggest_qty_float": shortage_days * daily,
                    "batch": batch,
                    "text": format_event(len(events) + 1, depletion, base, shortage_days, daily),
                })
            # 到货后库存口径（D1）：
            # - reset（默认）：重置为该批数量，断货期未满足需求不向后结转；
            # - carry（旧口径）：缺口结转，stock = 本批数量 + 到货前库存 - 期间需求（可能为负）。
            if arrival_mode == ARRIVAL_MODE_CARRY:
                stock = qty + stock - demand
            else:
                stock = float(qty)
        else:
            stock -= demand
            stock += qty

        last_date = arrival
        trace.append({"date": arrival, "stock": stock})

    status = "断货" if events else "正常"
    return {
        "events": events,
        "depletion_date": depletion_initial,
        "status": status,
        "trace": trace,
        "final_stock": stock,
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

def build_results(workbook, base_date, threshold, stock_mode, weights,
                  arrival_mode=ARRIVAL_MODE_RESET):
    """组装 MSKU 结果明细、断货事件、正常批次、异常明细四张表。

    参数
    ----
    workbook : dict
        load_workbook 返回的字典。
    base_date : 基准日
    threshold : 异常阈值天数
    stock_mode : STOCK_MODE_* 库存口径
    weights : 归一化权重元组
    arrival_mode : ARRIVAL_MODE_* 到货后库存口径（D1）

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

    # 行级异常判定
    fba_flag = flag_inbound(fba, "FBA", base_date, threshold=threshold)
    ow_flag = flag_inbound(ow, "海外仓", base_date, threshold=threshold)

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

        daily, daily_missing = calc_weighted_daily(sale_row, weights)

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

        batches = _batches_for_msku(batch_df, msku)
        sim = simulate_msku(stock0, daily, batches, base_date, arrival_mode=arrival_mode)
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
            "加权日均": (0.0 if daily_missing else round(daily, 2)),
            "日均缺失/为0": daily_missing,
            "预计用完时间": depletion_date,
            "正常批次数": len(batches),
            "异常批次数": len(abnormal_sub),
            "断货次数": len(sim["events"]),
            "最大可承接日均": max_daily_val,
            "状态": sim["status"],
        })

        for ev in sim["events"]:
            event_rows.append({
                "MSKU": msku,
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
            "base_date": pd.Timestamp(base_date).normalize(),
            "threshold": threshold,
            "stock_mode": stock_mode,
            "arrival_mode": arrival_mode,
            "arrival_mode_label": ARRIVAL_MODE_LABELS[arrival_mode],
            "weights": weights,
        },
    }


# =====================================================================
# 八、UI 层（所有 Streamlit 调用集中在此，纯函数不依赖 st）
# =====================================================================

def _download_excel_bundle(results):
    """把结果各表写成多 sheet Excel，返回 BytesIO。"""
    import openpyxl  # noqa: F401  (requirements 内依赖)
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        results["result_df"].to_excel(writer, sheet_name="MSKU结果", index=False)
        results["events_df"].to_excel(writer, sheet_name="断货事件", index=False)
        results["batches_df"].to_excel(writer, sheet_name="正常批次", index=False)
        results["abnormal_df"].to_excel(writer, sheet_name="异常明细", index=False)
        # 口径元信息（D1/D2）：记录本次计算采用的基准日、库存口径、到货后库存口径、权重。
        meta = results.get("meta", {})
        meta_rows = [
            ["基准日", pd.Timestamp(meta.get("base_date")).date() if meta.get("base_date") is not None else ""],
            ["异常阈值天数", meta.get("threshold", "")],
            ["库存口径", meta.get("stock_mode", "")],
            ["到货后库存口径", meta.get("arrival_mode_label", "")],
            ["到货后库存口径(代码)", meta.get("arrival_mode", "")],
            ["加权权重(28/14/7)", "/".join(f"{w:.3f}" for w in meta.get("weights", ()))],
        ]
        pd.DataFrame(meta_rows, columns=["参数", "值"]).to_excel(
            writer, sheet_name="口径元信息", index=False)
    buf.seek(0)
    return buf


def _render_sidebar():
    """渲染侧边栏参数，返回配置字典。"""
    if st is None:
        raise RuntimeError("Streamlit 未安装，无法渲染 UI。")

    st.sidebar.header("⚙️ 看板参数")

    # 基准日：默认今天，可回放历史快照（如 2026-12-10）。
    base_date = st.sidebar.date_input("基准日", value=date.today())

    st.sidebar.subheader("日均权重（归一化）")
    w28 = st.sidebar.number_input("近28天权重", min_value=0.0, max_value=10.0, value=DEFAULT_WEIGHTS[0], step=0.05)
    w14 = st.sidebar.number_input("近14天权重", min_value=0.0, max_value=10.0, value=DEFAULT_WEIGHTS[1], step=0.05)
    w7 = st.sidebar.number_input("近7天权重", min_value=0.0, max_value=10.0, value=DEFAULT_WEIGHTS[2], step=0.05)
    weights, normalized = normalize_weights(w28, w14, w7)
    if normalized:
        st.sidebar.caption(f"原始权重和≠1，已归一化为：{weights[0]:.2f} / {weights[1]:.2f} / {weights[2]:.2f}")

    threshold = st.sidebar.number_input("异常阈值（运输时长，天）", min_value=0, max_value=365, value=DEFAULT_THRESHOLD_DAYS, step=1)

    stock_mode = st.sidebar.radio(
        "库存口径",
        [STOCK_MODE_FBA_OW, STOCK_MODE_FBA_ONLY],
        help="默认口径：FBA库存+海外仓可用；可选仅FBA库存。",
    )

    # 到货后库存口径（D1）：默认 reset 重置；carry 为旧缺口结转口径。
    arrival_label = st.sidebar.radio(
        "到货后库存口径",
        list(ARRIVAL_MODE_LABELS.values()),
        help="重置（默认）：断货后到货，库存按该批数量重置，断货期未满足需求不结转，断货事件更少；"
             "缺口结转（旧口径）：到货后库存=本批数量+到货前库存-期间需求，可为负，缺口向后结转，断货事件更多。",
    )
    arrival_mode = next(k for k, v in ARRIVAL_MODE_LABELS.items() if v == arrival_label)

    return {
        "base_date": base_date,
        "weights": weights,
        "threshold": int(threshold),
        "stock_mode": stock_mode,
        "arrival_mode": arrival_mode,
    }


def _render_chart(trace, events):
    """用 plotly 画库存消耗与到货时间线。"""
    import plotly.graph_objects as go

    fig = go.Figure()
    dates = [t["date"] for t in trace]
    stocks = [t["stock"] for t in trace]

    # 库存阶梯线
    fig.add_trace(go.Scatter(
        x=dates, y=stocks, mode="lines+markers", name="库存",
        line=dict(shape="hv", color="#2E8B57"),
    ))

    # 断货点标注
    for ev in events:
        fig.add_trace(go.Scatter(
            x=[ev["depletion"]], y=[0], mode="markers+text",
            name=f"第{ev['order_no']}次断货",
            marker=dict(color="#DC143C", size=12, symbol="x"),
            text=[f"第{ev['order_no']}次断货"], textposition="top center",
        ))

    fig.update_layout(
        title="库存消耗与到货时间线",
        xaxis_title="日期", yaxis_title="库存数量",
        height=380, margin=dict(l=20, r=20, t=40, b=20),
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
    st.caption("计算 FBA 库存 + 海外仓库存能否接上在途补货（FBA 在途 + 海外仓在途）")

    cfg = _render_sidebar()

    # 数据加载：上传文件优先，否则读 GitHub raw。
    uploaded = st.sidebar.file_uploader("上传本地 xlsx 兜底（可选）", type=["xlsx"])

    @st.cache_data(ttl=3600, show_spinner="正在加载数据…")
    def _load_uploaded(uploaded_bytes):
        return load_workbook(BytesIO(uploaded_bytes))

    @st.cache_data(ttl=3600, show_spinner="正在加载 GitHub 数据…")
    def _load_github():
        return load_workbook(None)

    try:
        if uploaded is not None:
            workbook = _load_uploaded(uploaded.getvalue())
        else:
            workbook = _load_github()
    except Exception as exc:  # 加载失败给出可读提示，不白屏。
        st.error(f"数据加载失败：{exc}")
        st.stop()
        return

    results = build_results(
        workbook,
        base_date=cfg["base_date"],
        threshold=cfg["threshold"],
        stock_mode=cfg["stock_mode"],
        weights=cfg["weights"],
        arrival_mode=cfg["arrival_mode"],
    )

    result_df = results["result_df"]
    events_df = results["events_df"]
    inbound_detail = results["inbound_detail_df"]

    # ---------------- 侧边栏：MSKU 搜索 / 多选 ----------------
    all_mskus = result_df["MSKU"].tolist()
    keyword = st.sidebar.text_input("MSKU 关键词过滤", "")
    if keyword:
        filtered = [m for m in all_mskus if keyword in str(m)]
    else:
        filtered = all_mskus

    selected_mskus = st.sidebar.multiselect(
        "选择 MSKU（默认全选）",
        options=filtered,
        default=filtered,
    )

    view_df = result_df[result_df["MSKU"].isin(selected_mskus)].copy()

    # ---------------- 1) 顶部汇总指标卡 ----------------
    st.subheader("📊 汇总指标")
    n_total = len(view_df)
    n_stockout = int((view_df["状态"] == "断货").sum())
    n_abnormal_rows = int(results["abnormal_df"].shape[0])
    n_normal_batches = int(results["batches_df"].shape[0])

    max_daily_series = pd.to_numeric(view_df["最大可承接日均"], errors="coerce").dropna()
    max_daily_median = float(max_daily_series.median()) if not max_daily_series.empty else float("nan")
    max_daily_max = float(max_daily_series.max()) if not max_daily_series.empty else float("nan")

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("分析 MSKU 数", n_total)
    c2.metric("发生断货 MSKU 数", n_stockout)
    c3.metric("异常在途行数", n_abnormal_rows)
    c4.metric("正常在途批次数", n_normal_batches)
    c5.metric("最大可承接日均（中位 / 最大）", f"{max_daily_median:.2f} / {max_daily_max:.2f}")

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
        "现有库存", "加权日均", "预计用完时间",
        "正常批次数", "异常批次数", "断货次数", "最大可承接日均", "状态",
    ]
    st.dataframe(view_df[show_cols], use_container_width=True, height=360, hide_index=True)

    # ---------------- 导出按钮 ----------------
    st.subheader("📥 导出")
    excel_buf = _download_excel_bundle(results)
    st.download_button(
        "导出 Excel（MSKU结果 / 断货事件 / 正常批次 / 异常明细 / 口径元信息）",
        data=excel_buf,
        file_name="FBA库存在途衔接结果.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    st.markdown("---")

    # ---------------- 3) 单 MSKU 下钻 ----------------
    st.subheader("🔍 单 MSKU 下钻")
    drill_options = view_df["MSKU"].tolist()
    if drill_options:
        drill_msku = st.selectbox("选择 MSKU", drill_options)
        row = view_df[view_df["MSKU"] == drill_msku].iloc[0]

        d1, d2, d3, d4 = st.columns(4)
        d1.metric("现有库存", row["现有库存"], help=f"构成：{row['现有库存构成']}")
        d2.metric("加权日均", row["加权日均"])
        d3.metric("断货次数", row["断货次数"])
        d4.metric("状态", row["状态"])

        # 断货事件逐条展示
        st.markdown("**断货事件**")
        ev_sub = events_df[events_df["MSKU"] == drill_msku]
        if ev_sub.empty:
            st.info("该 MSKU 无断货事件。")
        else:
            for _, ev in ev_sub.iterrows():
                st.markdown(f"- {ev['事件文案']}")
                # D3：展示未舍入的浮点理论补货量（用全精度加权日均计算，避免按展示值反推差 1）。
                st.caption(
                    f"  浮点理论补货量：{ev['建议补货数量(浮点理论值)']}"
                )

        # 该 MSKU 在途明细（正常+异常）
        st.markdown("**在途明细**")
        detail_sub = inbound_detail[inbound_detail["MSKU"] == drill_msku].copy()
        detail_cols = [
            "来源", "单号", "数量", "发货时间", "到货时间",
            "运输时长(天)", "异常原因", "是否参与衔接",
        ]
        st.dataframe(detail_sub[detail_cols], use_container_width=True, height=260, hide_index=True)

        # plotly 时间线（复用主模拟结果，避免按展示日均复算产生漂移）
        sim = results["sim_by_msku"][drill_msku]
        _render_chart(sim["trace"], sim["events"])
    else:
        st.warning("当前筛选条件下无 MSKU。")

    st.success("✅ 看板加载完成。")


if __name__ == "__main__":
    main()
