# -*- coding: utf-8 -*-
"""存档：archive/<日期>/report.md + data.json。幂等：重复运行覆盖同日产物。"""
import json
import os


def save_report(report, out_dir: str = "archive") -> str:
    day_dir = os.path.join(out_dir, report.date)
    os.makedirs(day_dir, exist_ok=True)
    md_path = os.path.join(day_dir, "report.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(report.markdown)
    data_path = os.path.join(day_dir, "data.json")
    payload = {
        "date": report.date,
        "generated_at": report.generated_at,
        "version": report.version,
        "snapshot": report.snapshot.to_dict(),
        "metrics": report.metrics.to_dict(),
    }
    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
    return md_path


def list_archive(out_dir: str = "archive") -> list:
    if not os.path.isdir(out_dir):
        return []
    return sorted(d for d in os.listdir(out_dir)
                  if os.path.isdir(os.path.join(out_dir, d)))


def load_data(date_str: str, out_dir: str = "archive"):
    p = os.path.join(out_dir, date_str, "data.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)
