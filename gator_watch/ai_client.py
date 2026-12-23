# -*- coding: utf-8 -*-
"""Agnes AI 客户端：OpenAI 兼容接口。
模型：agnes-3.0-flash（输入256K/输出64K，思考强度超高）
配置从工作区根目录 watch_config.json 读取。"""
import json
import os
import time
from pathlib import Path

import requests

_CONFIG_PATH = Path(__file__).resolve().parents[1] / "watch_config.json"


def load_config() -> dict:
    if _CONFIG_PATH.exists():
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


class AgnesClient:
    def __init__(self, cfg: dict):
        ai = cfg.get("ai", {})
        self.base = ai.get("base_url", "https://api.agnes-ai.cn/v1")
        self.key = ai.get("api_key", "")
        self.model = ai.get("model", "agnes-3.0-flash")
        self.max_tokens = ai.get("max_tokens", 2048)
        self.timeout = ai.get("timeout", 120)
        self.system_prompt = ai.get("system_prompt", (
            "你是通达信AI投研助手，精通「鳄鱼派」（B站UP主，像鳄鱼一样思考）的三层过滤复盘方法论："
            "环境层（涨停数/涨跌比/成交额/指数共振）→ 板块层（头等马/黑马/主线聚焦）→ 个股层（5日线战法）。"
            "回答使用专业金融术语，简体中文，控制篇幅，结论先行，"
            "所有内容仅供研究参考，不构成投资建议，结尾必须附风险提示。"))
        self.history: list = []          # 多轮记忆（盘中会话）
        self.max_history = ai.get("max_history", 12)
        # 绕系统代理（本机代理会拦外网 API）
        self._sess = requests.Session()
        self._sess.trust_env = False

    def chat(self, user_msg: str, use_history: bool = True, temperature: float = None) -> str:
        msgs = [{"role": "system", "content": self.system_prompt}]
        if use_history:
            msgs += self.history
        msgs.append({"role": "user", "content": user_msg})
        payload = {"model": self.model, "messages": msgs,
                   "max_tokens": self.max_tokens}
        if temperature is not None:
            payload["temperature"] = temperature
        last_err = None
        for attempt in range(2):   # 失败重试一次
            try:
                r = self._sess.post(
                    f"{self.base}/chat/completions",
                    headers={"Authorization": f"Bearer {self.key}",
                             "Content-Type": "application/json"},
                    json=payload,
                    timeout=self.timeout)
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"]
                if use_history:
                    self.history.append({"role": "user", "content": user_msg})
                    self.history.append({"role": "assistant", "content": content})
                    self.history = self.history[-self.max_history:]
                return content
            except (requests.RequestException, KeyError) as e:
                last_err = e
                time.sleep(2)
        return f"[AI接口异常] {last_err}"

    @staticmethod
    def save_ai_report(text: str, out_dir: str = "ai_reports"):
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, f"盘中解读_{time.strftime('%Y%m%d_%H%M')}.md")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p
