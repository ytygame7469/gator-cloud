# -*- coding: utf-8 -*-
"""行业名展示修复（东财 quote hybk 只回 4 个字导致截断，三轮复验 R9）。

问题：东财快照里的 `hybk`/行业字段在部分入口被截成 4 个字：
  「旅游及景」应为「旅游及景区」、「房地产服」应为「房地产服务」、
  「炼化及贸」应为「炼化及贸易」、「汽车零部」应为「汽车零部件」…
展示层直接显示半截词，读起来像数据坏了。

原则：
  · **只改展示**，不动内部匹配口径：`server._norm_hybk` / `_cats_of` 的前缀模糊匹配
    依赖原值，因此 8643 内部逻辑不改；本模块只在序列化给前端/接口时做全名展开。
  · 只映射「前 4 字与全名相同且唯一」的确定项；不确定的宁可不改，不猜。
"""
from __future__ import annotations

# 4 字截断 → 东财行业板块全名（仅收录确定且无歧义者）
HY_FULL = {
    "种植业与": "种植业与林业",
    "农产品加": "农产品加工",
    "非金属材": "非金属材料",
    "炼化及贸": "炼化及贸易",
    "金属新材": "金属新材料",
    "其他电源": "其他电源设备",
    "自动化设": "自动化设备",
    "汽车零部": "汽车零部件",
    "摩托车及": "摩托车及其他",
    "家电零部": "家电零部件",
    "调味发酵": "调味发酵品",
    "互联网电": "互联网电商",
    "房地产开": "房地产开发",
    "房地产服": "房地产服务",
    "旅游及景": "旅游及景区",
    "计算机设": "计算机设备",
    "光学光电": "光学光电子",
    "电子化学": "电子化学品",
}

_PREFIX = tuple(HY_FULL.keys())


def display(hy):
    """单值展示修复：截断名 → 全名；其它原样返回。"""
    if not isinstance(hy, str):
        return hy
    s = hy.strip()
    return HY_FULL.get(s, hy)


def is_truncated(hy):
    return isinstance(hy, str) and hy.strip() in HY_FULL


def fix_tree(obj):
    """递归把树里所有截断的行业名替换成全名（字典的键与值都处理）。

    仅当整个字符串恰好等于截断名时才替换，避免误伤股票名/备注长文本。
    """
    if isinstance(obj, str):
        return HY_FULL.get(obj.strip(), obj) if obj.strip() in HY_FULL else obj
    if isinstance(obj, list):
        return [fix_tree(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(fix_tree(x) for x in obj)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            nk = HY_FULL.get(k.strip(), k) if isinstance(k, str) and k.strip() in HY_FULL else k
            out[nk] = fix_tree(v)
        return out
    return obj


if __name__ == "__main__":
    for a, b in HY_FULL.items():
        assert display(a) == b and len(b) > 4 and b[:4] == a, (a, b)
    print("hy_names ok:", len(HY_FULL), "条")
