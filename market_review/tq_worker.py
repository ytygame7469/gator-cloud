# -*- coding: utf-8 -*-
"""TQ 数据工作进程：必须用 TQ_PYTHON（tq313 venv）运行。
从 stdin 读 JSON 命令，向 stdout 写 JSON 结果。由 feeds_tq.py 以子进程方式调用。
命令：
  index_kline  {"codes":["999999.SH",...], "count":60}   指数日K（含今日盘中）
  sector_kline {"count":2}                                全部880板块指数日K（含今日盘中）
  stock_kline  {"codes":["600519.SH",...], "count":10}    个股/板块日K
"""
import sys, os, json

sys.path.insert(0, os.environ.get("TQ_PLUGIN_DIR", r"D:\new_tdx_hd_test\PYPlugins\user"))

import pandas as pd  # noqa: E402  (tqcenter 依赖)
from tqcenter import tq  # noqa: E402


def _df_to_rows(df) -> dict:
    """get_market_data 返回 {field: DataFrame(index=date, columns=code)} → 转纯dict"""
    out = {}
    for field, frame in (df or {}).items():
        if frame is None:
            continue
        out[field] = {str(col): {str(idx): (None if pd.isna(v) else float(v))
                                 for idx, v in frame[col].items()}
                      for col in frame.columns}
    return out


def main():
    req = json.loads(sys.stdin.read() or "{}")
    tq.initialize(__file__)
    cmd = req.get("cmd")
    result = {"ok": False, "error": None}

    if cmd == "index_kline":
        rows = _df_to_rows(tq.get_market_data(
            stock_list=req["codes"], count=req.get("count", 60),
            period="1d", dividend_type="none"))
        result.update(ok=True, data=rows)

    elif cmd == "sector_kline":
        codes = tq.get_sector_list() or []
        names = {}
        for c in codes:  # 587个板块约4s
            try:
                names[c] = (tq.get_stock_info(c) or {}).get("Name", "")
            except Exception:
                names[c] = ""
        result["codes"] = codes
        result["names"] = names
        if codes:
            rows = _df_to_rows(tq.get_market_data(
                stock_list=codes, count=req.get("count", 2),
                period="1d", dividend_type="none"))
            result.update(ok=True, data=rows)
        else:
            result.update(ok=True, data={})

    elif cmd == "stock_kline":
        rows = _df_to_rows(tq.get_market_data(
            stock_list=req["codes"], count=req.get("count", 10),
            period="1d", dividend_type=req.get("dividend", "front")))
        result.update(ok=True, data=rows)
    else:
        result["error"] = f"unknown cmd: {cmd}"

    sys.stdout.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
