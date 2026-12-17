#!/usr/bin/env python3
"""
Embodied AI Daily Digest — Cloud Runner & Webhook Pusher
支持纯云端（GitHub Actions）定时抓取具身智能最新论文、开源项目与行业动态，
使用 Gemini（带联网搜索）或 OpenAI 兼容模型生成中文日报（含唯一 Top Pick），
并自动推送到飞书 / 钉钉 / 企业微信机器人。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import requests

# 默认使用北京时间（UTC+8）；可通过环境变量 TZ_OFFSET_HOURS 调整
DEFAULT_TZ_OFFSET = int(os.getenv("TZ_OFFSET_HOURS", "8"))

EMBODIED_KEYWORDS = (
    "robot",
    "embodied",
    "vla",
    "vision-language-action",
    "manipulation",
    "humanoid",
    "dexterous",
    "sim2real",
    "sim-to-real",
    "world model",
    "world action",
    "locomotion",
    "mujoco",
    "isaac",
    "teleop",
    "grasp",
    "tactile",
    "visuotactile",
    "visuo-tactile",
    "vision-based tactile",
    "gelsight",
    "e-skin",
    "electronic skin",
    "policy",
)


def get_today_str() -> str:
    tz = timezone(timedelta(hours=DEFAULT_TZ_OFFSET))
    return datetime.now(tz).strftime("%Y-%m-%d")


def _query_arxiv(search_query: str, max_results: int, source_label: str) -> list[dict[str, str]]:
    url = "https://export.arxiv.org/api/query"
    params = {
        "search_query": search_query,
        "start": 0,
        "max_results": max_results,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    try:
        resp = requests.get(
            url,
            params=params,
            timeout=25,
            headers={"User-Agent": "embodied-ai-daily/1.0"},
        )
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
    except Exception as exc:
        print(f"[WARN] arXiv ({source_label}) 抓取失败: {exc}", file=sys.stderr)
        return []

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    papers: list[dict[str, str]] = []
    for entry in root.findall("atom:entry", ns):
        title = " ".join((entry.findtext("atom:title", "", ns) or "").split())
        summary = " ".join((entry.findtext("atom:summary", "", ns) or "").split())
        link = (entry.findtext("atom:id", "", ns) or "").strip()
        published = (entry.findtext("atom:published", "", ns) or "")[:10]
        authors = [
            a.findtext("atom:name", "", ns).strip()
            for a in entry.findall("atom:author", ns)
            if a.findtext("atom:name", "", ns)
        ]
        if not title or not link:
            continue
        papers.append(
            {
                "source": source_label,
                "title": title,
                "authors": ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else ""),
                "date": published,
                "url": link,
                "summary": summary[:600],
            }
        )
    return papers


def fetch_arxiv_papers(max_results: int = 35) -> list[dict[str, str]]:
    """从 arXiv 拉取最新 cs.RO 论文 + 专项视触觉（visuotactile / tactile sensing）论文并去重。"""
    tactile_query = (
        'all:"visuotactile" OR all:"visuo-tactile" OR all:"vision-based tactile" '
        'OR all:"tactile sensing" OR all:"GelSight"'
    )
    tactile_papers = _query_arxiv(tactile_query, max_results=8, source_label="arXiv 视触觉专项")
    ro_papers = _query_arxiv("cat:cs.RO", max_results=max_results, source_label="arXiv cs.RO")

    seen: set[str] = set()
    merged: list[dict[str, str]] = []
    for p in [*tactile_papers, *ro_papers]:
        key = p["url"].split("v")[0]
        if key in seen:
            continue
        seen.add(key)
        merged.append(p)
    return merged


def fetch_hf_daily_papers(limit: int = 12) -> list[dict[str, str]]:
    """从 Hugging Face Daily Papers 筛选具身智能相关论文。"""
    url = "https://huggingface.co/api/daily_papers"
    try:
        resp = requests.get(
            url,
            timeout=20,
            headers={"User-Agent": "embodied-ai-daily/1.0"},
        )
        resp.raise_for_status()
        items = resp.json()
    except Exception as exc:
        print(f"[WARN] Hugging Face Daily Papers 抓取失败: {exc}", file=sys.stderr)
        return []

    results: list[dict[str, str]] = []
    for item in items:
        paper = item.get("paper") or {}
        title = (paper.get("title") or item.get("title") or "").strip()
        summary = (paper.get("summary") or item.get("summary") or "").strip()
        paper_id = paper.get("id") or ""
        blob = f"{title} {summary}".lower()
        if not any(kw in blob for kw in EMBODIED_KEYWORDS):
            continue
        results.append(
            {
                "source": "Hugging Face Daily Papers",
                "title": title,
                "upvotes": str(paper.get("upvotes", "")),
                "url": f"https://huggingface.co/papers/{paper_id}" if paper_id else "",
                "summary": " ".join(summary.split())[:500],
            }
        )
        if len(results) >= limit:
            break
    return results


EXCLUDED_GITHUB_REPOS = {
    "commaai/openpilot",
    "AtsushiSakai/PythonRobotics",
}


def fetch_github_repos(limit: int = 8) -> list[dict[str, str]]:
    """从 GitHub 检索近期活跃的具身智能/机器人开源仓库（仅排除极少数无关老库）。"""
    since_pushed = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    # GitHub 搜索每条查询最多允许 5 个布尔运算符。
    queries = [
        f'({terms}) robot pushed:>{since_pushed}'
        for terms in ('embodied OR "vision-language-action" OR humanoid OR sim2real',
                      'dexterous OR visuotactile OR tactile OR gelsight')
    ]
    url = "https://api.github.com/search/repositories"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "embodied-ai-daily/1.0",
    }
    gh_token = os.getenv("GITHUB_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    items = {}
    for query in queries:
        try:
            resp = requests.get(
                url,
                params={"q": query, "sort": "updated", "order": "desc", "per_page": limit + 5},
                headers=headers,
                timeout=20,
            )
            resp.raise_for_status()
            for item in resp.json().get("items", []):
                items[item["full_name"]] = item
        except Exception as exc:
            print(f"[WARN] GitHub 仓库抓取失败: {exc}", file=sys.stderr)

    repos: list[dict[str, str]] = []
    for item in sorted(items.values(), key=lambda r: r.get("updated_at") or "", reverse=True):
        full_name = item.get("full_name", "")
        if not full_name or full_name in EXCLUDED_GITHUB_REPOS:
            continue
        repos.append(
            {
                "source": "GitHub",
                "name": full_name,
                "stars": str(item.get("stargazers_count", 0)),
                "updated": (item.get("pushed_at") or "")[:10],
                "url": item.get("html_url", ""),
                "description": (item.get("description") or "").strip()[:200],
            }
        )
        if len(repos) >= limit:
            break
    return repos


PI_MODEL = re.compile(r"(?<![a-zA-Z])(?:π|pi)[ _-]?\d+(?:\.\d+)?", re.I)


def fetch_pi_news() -> dict[str, str] | None:
    """单独检索 PI，优先选择过去 24 小时内明确提到模型版本的报道。"""
    now = datetime.now(timezone.utc)
    candidates = []
    try:
        resp = requests.get(
            "https://news.google.com/rss/search",
            params={"q": '"Physical Intelligence" robot when:1d',
                    "hl": "en-US", "gl": "US", "ceid": "US:en"},
            timeout=15,
        )
        resp.raise_for_status()
        for item in ET.fromstring(resp.content).findall("./channel/item"):
            title = " ".join((item.findtext("title") or "").split())
            link = (item.findtext("link") or "").strip()
            if not link.startswith("https://") or "Physical Intelligence" not in title:
                continue
            try:
                published = parsedate_to_datetime(item.findtext("pubDate") or "")
                if not timedelta(0) <= now - published <= timedelta(days=1):
                    continue
            except (ValueError, TypeError, OverflowError):
                continue
            rank = (bool(PI_MODEL.search(title)), published)
            candidates.append((rank, {"source": "Physical Intelligence", "title": title, "url": link}))
    except (requests.RequestException, ET.ParseError) as exc:
        print(f"[WARN] PI 专项检索失败: {exc}", file=sys.stderr)
    return max(candidates, key=lambda pair: pair[0])[1] if candidates else None


def ensure_pi_news(digest: str, news: dict[str, str] | None) -> str:
    if not news or news["url"] in digest:
        return digest
    model = PI_MODEL.search(news["title"])
    if model:
        def normalize(name: str) -> str:
            return re.sub(r"[ _-]", "", name.lower().replace("π", "pi"))

        if any(normalize(m.group()) == normalize(model.group()) for m in PI_MODEL.finditer(digest)):
            return digest
    elif "physical intelligence" in digest.lower():
        return digest
    line = f"- **【PI 动态】** {news['title']} · [阅读报道]({news['url']})"
    for heading in ("🌍 **国内外行业与大厂动态", "📌 **今日精选速览"):
        start = digest.find(heading)
        if start >= 0:
            end = digest.find("\n", start)
            if end >= 0:
                return digest[:end] + "\n" + line + digest[end:]
    return digest + "\n\n---\n\n" + line


def fetch_industry_news(limit: int = 12) -> list[dict[str, str]]:
    """通过免费 RSS 同时抓取英文 + 中文具身智能/人形机器人最新行业动态。"""
    queries = [
        {
            "q": '("embodied AI" OR "humanoid robot" OR "dexterous manipulation" OR "visuotactile" OR "tactile sensor" OR "VLA robot") when:3d',
            "hl": "en-US",
            "gl": "US",
            "ceid": "US:en",
            "tag": "海外行业",
        },
        {
            "q": '("具身智能" OR "人形机器人" OR "灵巧手" OR "视触觉" OR "触觉传感器" OR "电子皮肤") when:3d',
            "hl": "zh-CN",
            "gl": "CN",
            "ceid": "CN:zh-Hans",
            "tag": "国内行业",
        },
    ]
    news: list[dict[str, str]] = []
    per_source = max(4, limit // 2)
    for cfg in queries:
        try:
            resp = requests.get(
                "https://news.google.com/rss/search",
                params={"q": cfg["q"], "hl": cfg["hl"], "gl": cfg["gl"], "ceid": cfg["ceid"]},
                timeout=20,
                headers={"User-Agent": "embodied-ai-daily/1.0"},
            )
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            for item in root.findall("./channel/item")[:per_source]:
                title = " ".join((item.findtext("title") or "").split())
                link = (item.findtext("link") or "").strip()
                pub_date = (item.findtext("pubDate") or "").strip()
                if not title or not link:
                    continue
                news.append(
                    {
                        "source": cfg["tag"],
                        "title": title,
                        "date": pub_date[:16],
                        "url": link,
                    }
                )
        except Exception as exc:
            print(f"[WARN] 行业新闻 RSS ({cfg['tag']}) 抓取失败: {exc}", file=sys.stderr)
    return news[:limit]


def build_prompt(
    today: str,
    arxiv_papers: list[dict[str, str]],
    hf_papers: list[dict[str, str]],
    github_repos: list[dict[str, str]],
    industry_news: list[dict[str, str]],
    use_web_search: bool,
) -> str:
    slim_arxiv = [
        {"title": p["title"], "authors": p["authors"], "url": p["url"], "summary": p["summary"][:380]}
        for p in arxiv_papers[:22]
    ]
    slim_hf = [
        {"title": p["title"], "upvotes": p.get("upvotes", ""), "url": p["url"], "summary": p["summary"][:380]}
        for p in hf_papers[:12]
    ]
    slim_gh = [
        {"name": r["name"], "stars": r["stars"], "url": r["url"], "desc": r["description"][:200]}
        for r in github_repos[:10]
    ]
    slim_news = [
        {"source": n["source"], "title": n["title"], "url": n["url"]}
        for n in industry_news[:12]
    ]

    context_payload = json.dumps(
        {
            "date": today,
            "arxiv_cs_ro": slim_arxiv,
            "huggingface_daily_papers": slim_hf,
            "github_active_repos": slim_gh,
            "industry_news": slim_news,
        },
        ensure_ascii=False,
    )

    search_instruction = (
        "你已开启 Google Search 联网搜索，请结合下方实时素材，同时补充过去 24–48 小时的具身智能重磅行业动态、新论文与开源发布。"
        if use_web_search
        else "请充分挖掘下方提供的多源素材撰写高密度中文专业日报，不得编造链接。"
    )

    return f"""你是资深具身智能（Embodied AI）研究与产业首席分析师。请生成今天的《具身智能每日推荐（{today}）》，全程使用简体中文，内容要**丰富、硬核、有洞察力**（总字数约 1800–2600 字，像一份高质量的每日研究内参）。

{search_instruction}
若候选中有来源为 Physical Intelligence 的报道，请务必收录，保留具体模型版本和原链接，同一事件只写一次。

【飞书卡片排版硬性要求】
1. **绝对不要使用 `#`、`##`、`###` 标题语法**（飞书卡片不渲染 `#`），全部用 **加粗标题 + Emoji**。
2. **绝对不要直接裸露粘贴 `http://` 或 `https://` 长链接**，所有链接必须写成 Markdown 短链接，例如 `[论文原文](URL)`、`[GitHub](URL)`、`[阅读报道](URL)`。
3. 严格按以下五大板块输出，板块之间用单独一行 `---` 分隔：

🏆 **今日最值得读（Top Pick）**
（从全部候选中严格选出且仅选出 1 个今天最重磅的论文/项目，做深度精读）
**<英文原名>**（中文译名）
- **背景与痛点**：点明它直击当前具身智能的什么核心瓶颈
- **核心方法**：2–3 句讲透架构设计、训练范式或算法创新
- **关键结果**：给出具体实验数据、效率提升或实机/仿真表现
- **为什么今天最值得读**：点明对后续研究或工程落地的启发价值
- **直达**：[查看原文](真实URL)

---

📄 **前沿论文速览（4–6 篇）**
（尽量覆盖 **视触觉/触觉感知（用户重点关注）**、VLA、世界模型、人形机器人控制、灵巧手/操作、Sim2Real 等不同方向；若当天素材中有高质量视触觉/触觉操作论文请务必优先收录；每篇 2–3 句干货解读，讲清方法 + 亮点/指标）：
- **【方向】中文概括标题（英文简称）**：核心方法与亮点解读。[arXiv / HF](真实URL)

---

💻 **开源项目与工具（2–4 个）**
（挑选具身智能/机器人开发者真正用得上的开源框架、算法或代码库，标明星标数、核心用途与亮点）：
- **`仓库名` (★星标)**：功能与技术亮点简评。[GitHub](真实URL)

---

🌍 **国内外行业与大厂动态（3–4 条）**
（兼顾海外与国内具身智能动态：人形机器人进展、灵巧手、大厂发布、融资或供应链新闻，每条说清事件 + 影响）：
- **【海外/国内】事件标题**：核心进展与行业解读。[阅读报道](真实URL)

---

💡 **今日一句话趋势**
用 1–2 句精炼总结今天论文与行业动态折射出的共性技术/产业信号。

【候选素材】
{context_payload}
"""


import re


def discover_gemini_models(api_key: str) -> list[str]:
    """直接调用 Gemini REST ListModels 获取当前 Key 真实支持 generateContent 的全部文本模型（含 gemma-3 兜底），不截断。"""
    excluded = (
        "embedding",
        "imagen",
        "veo",
        "tts",
        "audio",
        "live",
        "computer-use",
        "aqa",
        "robotics",
        "image",
        "vision",
        "deep-research",
        "customtools",
        "bisheng",
        "learnlm",
    )
    found: list[str] = []
    try:
        resp = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": api_key, "pageSize": 100},
            timeout=20,
        )
        resp.raise_for_status()
        for m in resp.json().get("models", []):
            methods = m.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = (m.get("name") or "").removeprefix("models/")
            lower = name.lower()
            if "gemini" not in lower and "gemma-3" not in lower:
                continue
            if any(bad in lower for bad in excluded):
                continue
            found.append(name)
    except Exception as exc:
        print(f"[WARN] 动态获取 Gemini 模型列表失败: {exc}", file=sys.stderr)
        return []

    def ver_key(model_name: str) -> tuple[float, int, str]:
        lower = model_name.lower()
        match = re.search(r"(?:gemini|gemma)-(\d+(?:\.\d+)?)", lower)
        ver = float(match.group(1)) if match else 0.0
        is_stable = 0 if ("exp" in lower or "preview" in lower) else 1
        return (ver, is_stable, model_name)

    flash_models = sorted(
        [m for m in found if "gemini" in m.lower() and "flash" in m.lower() and "lite" not in m.lower()],
        key=ver_key,
        reverse=True,
    )
    pro_models = sorted(
        [m for m in found if "gemini" in m.lower() and "flash" not in m.lower() and "lite" not in m.lower()],
        key=ver_key,
        reverse=True,
    )
    lite_models = sorted(
        [m for m in found if "gemini" in m.lower() and "lite" in m.lower()],
        key=ver_key,
        reverse=True,
    )
    gemma_models = sorted(
        [m for m in found if "gemma-3" in m.lower() and ("27b" in m.lower() or "12b" in m.lower())],
        key=ver_key,
        reverse=True,
    )

    # 全部纳入候选不截断：最新 Flash -> 最新 Pro -> 全部 Lite -> Gemma-3-27b/12b（免费层配额极高）
    ordered = list(dict.fromkeys([*flash_models, *pro_models[:3], *lite_models, *gemma_models]))
    print(f"[INFO] 发现支持 generateContent 的文本模型共 {len(found)} 个，完整尝试队列 ({len(ordered)}): {ordered}")
    return ordered


def generate_with_gemini(prompt: str) -> tuple[str, str]:
    from google import genai
    from google.genai import types

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("未检测到 GEMINI_API_KEY")

    preferred = os.getenv("GEMINI_MODEL", "").strip()
    enable_search = os.getenv("GEMINI_ENABLE_SEARCH", "true").lower() in ("1", "true", "yes")

    discovered = discover_gemini_models(api_key)
    models = list(dict.fromkeys(m for m in [preferred, *discovered] if m))
    if not models:
        raise RuntimeError("当前 GEMINI_API_KEY 未查询到任何支持 generateContent 的模型")

    client = genai.Client(api_key=api_key)
    plan: list[tuple[str, bool]] = []
    # 先试第 1 个 Flash 联网版，随后直接不带联网遍历全部免费可用模型，避免 Grounding 独立配额限制
    if enable_search and models and "gemini" in models[0].lower():
        plan.append((models[0], True))
    for m in models:
        plan.append((m, False))

    errors: list[str] = []
    for model, use_search in plan:
        try:
            print(f"[INFO] 尝试模型: {model} (search={use_search})")
            config = (
                types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
                if use_search
                else None
            )
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=config,
            )
            text = (response.text or "").strip()
            if text:
                tag = f"{model}+search" if use_search else model
                print(f"[OK] 生成成功 ({tag})")
                return text, tag
        except Exception as exc:
            short_err = str(exc).splitlines()[0][:80]
            print(f"[WARN] 模型 ({model}, search={use_search}) 调用失败: {exc}", file=sys.stderr)
            errors.append(f"{model}:{short_err}")
            time.sleep(0.5)

    raise RuntimeError(f"共尝试{len(plan)}次均失败，最后:{errors[-1] if errors else 'unknown'}")


def generate_with_openai(prompt: str) -> str:
    from openai import OpenAI

    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少环境变量 OPENAI_API_KEY")

    base_url = os.getenv("OPENAI_BASE_URL", "").strip() or None
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()

    client = OpenAI(api_key=api_key, base_url=base_url)
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": "你是资深具身智能研究员，擅长用简洁高密度的简体中文撰写每日技术与行业简报。"},
            {"role": "user", "content": prompt},
        ],
        temperature=0.4,
    )
    text = (resp.choices[0].message.content or "").strip()
    if not text:
        raise RuntimeError("OpenAI 兼容接口返回内容为空")
    return text


def generate_with_github_models(prompt: str) -> str:
    """使用 GitHub Actions 自动注入的 GITHUB_TOKEN 免费调用 GitHub Models（无需申请 API Key）。"""
    from openai import OpenAI

    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("缺少 GITHUB_TOKEN（在 GitHub Actions 中会自动注入）")

    preferred = os.getenv("GITHUB_MODEL", "").strip()
    candidates = [
        m
        for m in [
            preferred,
            "openai/gpt-4.1-mini",
            "openai/gpt-4o-mini",
            "openai/gpt-4.1-nano",
            "deepseek/DeepSeek-V3-0324",
        ]
        if m
    ]
    # 去重保序
    candidates = list(dict.fromkeys(candidates))

    client = OpenAI(
        api_key=token,
        base_url="https://models.github.ai/inference",
    )
    last_err: Exception | None = None
    for model in candidates:
        try:
            print(f"[INFO] 尝试 GitHub Models: {model}")
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "system",
                        "content": "你是资深具身智能研究员，擅长用简洁高密度的简体中文撰写适合飞书卡片阅读的每日技术与行业简报。",
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0.4,
                max_tokens=1600,
            )
            text = (resp.choices[0].message.content or "").strip()
            if text:
                print(f"[OK] GitHub Models 生成成功 ({model})")
                return text
        except Exception as exc:
            print(f"[WARN] GitHub Models ({model}) 调用失败: {exc}", file=sys.stderr)
            last_err = exc

    raise RuntimeError(f"GitHub Models 所有候选模型均调用失败: {last_err}")


def generate_fallback_digest(
    today: str,
    arxiv_papers: list[dict[str, str]],
    hf_papers: list[dict[str, str]],
    github_repos: list[dict[str, str]],
    industry_news: list[dict[str, str]],
) -> str:
    """无模型或临时限流时的兜底规则生成，同样采用精致卡片排版（无 # 号、无裸链接）。"""
    top_item = (hf_papers[0] if hf_papers else None) or (arxiv_papers[0] if arxiv_papers else None)
    lines = ["🏆 **今日最值得读（Top Pick）**"]
    if top_item:
        lines.append(f"**{top_item['title']}**")
        lines.append(f"- **来源**：{top_item['source']}")
        if top_item.get("summary"):
            lines.append(f"- **摘要**：{top_item['summary'][:220]}...")
        lines.append(f"- **直达**：[查看原文]({top_item['url']})")
    else:
        lines.append("今日暂无新抓取到的论文条目。")

    lines.extend(["", "---", "", "📌 **今日精选速览**"])
    for p in arxiv_papers[:3]:
        if top_item and p["title"] == top_item["title"]:
            continue
        lines.append(f"- **【论文】** {p['title']} · [arXiv]({p['url']})")
    for r in github_repos[:2]:
        desc = r["description"][:90] + ("..." if len(r["description"]) > 90 else "")
        lines.append(f"- **【开源】** `{r['name']}` (★{r['stars']})：{desc} · [GitHub]({r['url']})")
    for n in industry_news[:2]:
        lines.append(f"- **【行业】** {n['title']} · [阅读报道]({n['url']})")
    return "\n".join(lines)


def detect_webhook_type(webhook_url: str, explicit_type: str = "") -> str:
    if explicit_type:
        t = explicit_type.strip().lower()
        if t in ("feishu", "lark"):
            return "feishu"
        if t in ("dingtalk", "ding"):
            return "dingtalk"
        if t in ("wecom", "wechat", "qywx"):
            return "wecom"
        raise ValueError(f"不支持的 WEBHOOK_TYPE: {explicit_type}")

    lower = webhook_url.lower()
    if "open.feishu.cn" in lower or "open.larksuite.com" in lower:
        return "feishu"
    if "oapi.dingtalk.com" in lower:
        return "dingtalk"
    if "qyapi.weixin.qq.com" in lower:
        return "wecom"
    raise ValueError("无法根据 WEBHOOK_URL 自动识别平台，请设置环境变量 WEBHOOK_TYPE 为 feishu / dingtalk / wecom")


def sign_feishu(timestamp: str, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def sign_dingtalk(timestamp_ms: str, secret: str) -> str:
    string_to_sign = f"{timestamp_ms}\n{secret}"
    hmac_code = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    return urllib.parse.quote_plus(base64.b64encode(hmac_code).decode("utf-8"))


def split_utf8_chunks(text: str, max_bytes: int = 3800) -> list[str]:
    """按段落安全切分 Markdown，确保每段不超过企业微信 4096 字节限制。"""
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_size = 0

    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if current_size + line_bytes > max_bytes and current_lines:
            chunks.append("".join(current_lines).strip())
            current_lines = [line]
            current_size = line_bytes
        else:
            current_lines.append(line)
            current_size += line_bytes

    if current_lines:
        chunks.append("".join(current_lines).strip())
    return chunks


def build_feishu_card(title: str, markdown_body: str, footer_note: str = "") -> dict[str, Any]:
    """将 Markdown 清洗并拆分为带分割线与页脚的高颜值飞书互动卡片。"""
    cleaned_lines: list[str] = []
    for raw_line in markdown_body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("#"):
            # 飞书卡片 markdown 不支持 # 标题，转换为加粗
            heading = stripped.lstrip("#").strip()
            if heading:
                cleaned_lines.append(f"**{heading}**")
        else:
            cleaned_lines.append(raw_line)
    cleaned_body = "\n".join(cleaned_lines).strip()

    # 按 --- 分割为多个独立卡片区块，并用飞书原生 hr 分割线隔开
    sections = [s.strip() for s in cleaned_body.split("\n---\n") if s.strip()]
    elements: list[dict[str, Any]] = []
    for idx, section in enumerate(sections):
        if idx > 0:
            elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": section})

    note_text = "🤖 Embodied AI Daily · VLA / 视触觉 / 人形机器人 / 灵巧手 / 世界模型 / Sim2Real"
    if footer_note:
        note_text = f"{note_text} · {footer_note}"

    elements.append({"tag": "hr"})
    elements.append(
        {
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": note_text}],
        }
    )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"🤖 {title}"},
            "template": "indigo",
        },
        "elements": elements,
    }


def push_feishu(
    webhook_url: str, title: str, markdown_body: str, secret: str = "", footer_note: str = ""
) -> None:
    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": build_feishu_card(title, markdown_body, footer_note=footer_note),
    }
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = sign_feishu(ts, secret)

    resp = requests.post(webhook_url, json=payload, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code", 0) != 0 and data.get("StatusCode", 0) != 0:
        raise RuntimeError(f"飞书推送失败: {data}")


def infer_feishu_receive_id_type(receive_id: str, explicit_type: str = "") -> str:
    if explicit_type:
        return explicit_type.strip()
    rid = receive_id.strip()
    if rid.startswith("ou_"):
        return "open_id"
    if rid.startswith("oc_"):
        return "chat_id"
    if "@" in rid:
        return "email"
    return "user_id"


def push_feishu_app_dm(
    app_id: str,
    app_secret: str,
    receive_id: str,
    title: str,
    markdown_body: str,
    receive_id_type: str = "",
    footer_note: str = "",
) -> None:
    """使用飞书自建应用机器人直接私聊（或指定 chat_id）发送卡片消息。"""
    token_resp = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=20,
    )
    token_resp.raise_for_status()
    token_data = token_resp.json()
    if token_data.get("code", 0) != 0 or not token_data.get("tenant_access_token"):
        raise RuntimeError(f"获取飞书 tenant_access_token 失败: {token_data}")

    access_token = token_data["tenant_access_token"]
    id_type = infer_feishu_receive_id_type(receive_id, receive_id_type)
    card = build_feishu_card(title, markdown_body, footer_note=footer_note)
    msg_resp = requests.post(
        f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={id_type}",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        json={
            "receive_id": receive_id,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        },
        timeout=20,
    )
    msg_resp.raise_for_status()
    msg_data = msg_resp.json()
    if msg_data.get("code", 0) != 0:
        raise RuntimeError(f"飞书应用机器人私聊推送失败: {msg_data}")


def push_dingtalk(webhook_url: str, title: str, markdown_body: str, secret: str = "") -> None:
    target_url = webhook_url
    if secret:
        ts_ms = str(round(time.time() * 1000))
        sign = sign_dingtalk(ts_ms, secret)
        sep = "&" if "?" in target_url else "?"
        target_url = f"{target_url}{sep}timestamp={ts_ms}&sign={sign}"

    payload = {
        "msgtype": "markdown",
        "markdown": {
            "title": title,
            "text": markdown_body,
        },
    }
    resp = requests.post(target_url, json=payload, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if data.get("errcode", 0) != 0:
        raise RuntimeError(f"钉钉推送失败: {data}")


def push_wecom(webhook_url: str, markdown_body: str) -> None:
    chunks = split_utf8_chunks(markdown_body, max_bytes=3800)
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        content = f"{chunk}\n\n> ({idx}/{total})" if total > 1 else chunk
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": content},
        }
        resp = requests.post(webhook_url, json=payload, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"企业微信推送失败 (第 {idx}/{total} 段): {data}")


def send_to_webhook(today: str, markdown_body: str, footer_note: str = "") -> None:
    title = f"具身智能每日推荐（{today}）"

    # 方式一（优先）：飞书自建应用机器人直发私聊（无需建群）
    feishu_app_id = os.getenv("FEISHU_APP_ID", "").strip()
    feishu_app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    feishu_receive_id = os.getenv("FEISHU_RECEIVE_ID", "").strip()
    if feishu_app_id and feishu_app_secret and feishu_receive_id:
        push_feishu_app_dm(
            app_id=feishu_app_id,
            app_secret=feishu_app_secret,
            receive_id=feishu_receive_id,
            title=title,
            markdown_body=markdown_body,
            receive_id_type=os.getenv("FEISHU_RECEIVE_ID_TYPE", ""),
            footer_note=footer_note,
        )
        print("[OK] 已通过飞书应用机器人直接推送卡片消息")
        return

    # 方式二：飞书 / 钉钉 / 企业微信群机器人 Webhook
    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    if not webhook_url:
        raise RuntimeError("请配置飞书应用推送（FEISHU_APP_ID + FEISHU_APP_SECRET + FEISHU_RECEIVE_ID）或群机器人 WEBHOOK_URL")

    webhook_type = detect_webhook_type(webhook_url, os.getenv("WEBHOOK_TYPE", ""))
    secret = os.getenv("WEBHOOK_SECRET", "").strip()

    if webhook_type == "feishu":
        push_feishu(webhook_url, title, markdown_body, secret=secret, footer_note=footer_note)
    elif webhook_type == "dingtalk":
        push_dingtalk(webhook_url, title, markdown_body, secret=secret)
    elif webhook_type == "wecom":
        push_wecom(webhook_url, markdown_body)
    print(f"[OK] 已成功推送到 {webhook_type} 机器人")


def run_self_test() -> None:
    pi = {"source": "Physical Intelligence", "title": "Physical Intelligence releases π1",
          "url": "https://www.pi.website/blog/pi1"}
    sample_digest = "🌍 **国内外行业与大厂动态**\n- 上一代 π0.7"
    assert ensure_pi_news(sample_digest, None) == sample_digest
    assert ensure_pi_news("今日发布 Pi1", pi) == "今日发布 Pi1"
    enriched = ensure_pi_news(sample_digest, pi)
    assert pi["url"] in enriched and ensure_pi_news(enriched, pi) == enriched
    fallback = generate_fallback_digest("2026-12-17", [], [], [], [pi])
    assert ensure_pi_news(fallback, pi) == fallback
    assert detect_webhook_type("https://open.feishu.cn/open-apis/bot/v2/hook/abc") == "feishu"
    assert detect_webhook_type("https://oapi.dingtalk.com/robot/send?access_token=abc") == "dingtalk"
    assert detect_webhook_type("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc") == "wecom"
    assert infer_feishu_receive_id_type("ou_123456") == "open_id"
    assert infer_feishu_receive_id_type("oc_123456") == "chat_id"
    assert infer_feishu_receive_id_type("user@example.com") == "email"
    assert len(sign_feishu("1700000000", "test-secret")) > 20
    assert len(sign_dingtalk("1700000000000", "test-secret")) > 20
    sample = ("这是一段用于测试企业微信分段发送的具身智能日报内容。\n" * 120).strip()
    chunks = split_utf8_chunks(sample, max_bytes=3800)
    assert len(chunks) >= 2
    assert all(len(c.encode("utf-8")) <= 3800 for c in chunks)
    print("[PASS] 自检通过：飞书应用私聊、Webhook 平台识别、飞书/钉钉加签、企业微信长文本分段均正常。")


def main() -> None:
    parser = argparse.ArgumentParser(description="具身智能每日推荐云端推送脚本")
    parser.add_argument("--dry-run", action="store_true", help="仅生成并预览，不发送 Webhook")
    parser.add_argument("--self-test", action="store_true", help="运行离线单元测试")
    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return

    today = get_today_str()
    print(f"[INFO] 开始生成 {today} 具身智能每日推荐...")

    arxiv_papers = fetch_arxiv_papers(max_results=35)
    hf_papers = fetch_hf_daily_papers(limit=15)
    github_repos = fetch_github_repos(limit=12)
    industry_news = fetch_industry_news(limit=12)
    pi_news = fetch_pi_news()
    if pi_news:
        print(f"[INFO] PI 专项候选: {pi_news['title']}")
        industry_news.insert(0, pi_news)
    print(
        f"[INFO] 抓取完成: arXiv={len(arxiv_papers)}, HF={len(hf_papers)}, "
        f"GitHub={len(github_repos)}, News={len(industry_news)}"
    )

    provider = os.getenv("LLM_PROVIDER", "").strip().lower()
    if not provider:
        if os.getenv("GEMINI_API_KEY", "").strip():
            provider = "gemini"
        elif os.getenv("OPENAI_API_KEY", "").strip():
            provider = "openai"
        else:
            provider = "fallback"

    use_web_search = provider == "gemini" and os.getenv("GEMINI_ENABLE_SEARCH", "true").lower() in (
        "1",
        "true",
        "yes",
    )
    prompt = build_prompt(
        today, arxiv_papers, hf_papers, github_repos, industry_news, use_web_search=use_web_search
    )

    print(f"[INFO] 使用生成引擎: {provider}")
    footer_note = ""
    try:
        if provider == "gemini":
            digest, model_tag = generate_with_gemini(prompt)
            footer_note = f"Powered by {model_tag}"
        elif provider == "openai":
            digest = generate_with_openai(prompt)
            footer_note = f"Powered by {os.getenv('OPENAI_MODEL', 'openai')}"
        elif provider == "github":
            digest = generate_with_github_models(prompt)
            footer_note = "Powered by GitHub Models"
        elif provider == "fallback":
            digest = generate_fallback_digest(today, arxiv_papers, hf_papers, github_repos, industry_news)
            footer_note = "未配置 GEMINI_API_KEY（纯抓取模式）"
        else:
            raise ValueError(f"不支持的 LLM_PROVIDER: {provider}（可选 gemini / openai / fallback）")
    except Exception as exc:
        print(f"[WARN] 模型生成失败 ({exc})，已自动切换规则兜底模式", file=sys.stderr)
        digest = generate_fallback_digest(today, arxiv_papers, hf_papers, github_repos, industry_news)
        footer_note = f"模型回退：{str(exc)[:60]}"

    digest = ensure_pi_news(digest, pi_news)
    if args.dry_run:
        with open("digest_preview.md", "w", encoding="utf-8") as f:
            f.write(digest)
        print("[OK] Dry-run 完成，已写入 digest_preview.md：\n")
        print(digest)
        return

    send_to_webhook(today, digest, footer_note=footer_note)


if __name__ == "__main__":
    main()
