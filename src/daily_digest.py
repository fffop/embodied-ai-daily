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
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

# 默认使用用户当前时区（UTC-7）；可通过环境变量 TZ_OFFSET_HOURS 调整（例如北京时间设为 8）
DEFAULT_TZ_OFFSET = int(os.getenv("TZ_OFFSET_HOURS", "-7"))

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
    "policy",
)


def get_today_str() -> str:
    tz = timezone(timedelta(hours=DEFAULT_TZ_OFFSET))
    return datetime.now(tz).strftime("%Y-%m-%d")


def fetch_arxiv_papers(max_results: int = 25) -> list[dict[str, str]]:
    """从 arXiv 拉取最新 cs.RO（机器人）论文。"""
    url = "https://export.arxiv.org/api/query"
    params = {
        "search_query": "cat:cs.RO",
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
        print(f"[WARN] arXiv 抓取失败: {exc}", file=sys.stderr)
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
                "source": "arXiv cs.RO",
                "title": title,
                "authors": ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else ""),
                "date": published,
                "url": link,
                "summary": summary[:600],
            }
        )
    return papers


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


def fetch_github_repos(limit: int = 8) -> list[dict[str, str]]:
    """从 GitHub 检索近期活跃的具身智能/机器人开源仓库。"""
    since_date = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    query = (
        f'(embodied OR "vision-language-action" OR humanoid OR sim2real OR dexterous OR "world model") '
        f"robot pushed:>{since_date}"
    )
    url = "https://api.github.com/search/repositories"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "embodied-ai-daily/1.0",
    }
    gh_token = os.getenv("GITHUB_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    try:
        resp = requests.get(
            url,
            params={"q": query, "sort": "stars", "order": "desc", "per_page": limit},
            headers=headers,
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        print(f"[WARN] GitHub 仓库抓取失败: {exc}", file=sys.stderr)
        return []

    repos: list[dict[str, str]] = []
    for item in data.get("items", [])[:limit]:
        repos.append(
            {
                "source": "GitHub",
                "name": item.get("full_name", ""),
                "stars": str(item.get("stargazers_count", 0)),
                "updated": (item.get("pushed_at") or "")[:10],
                "url": item.get("html_url", ""),
                "description": (item.get("description") or "").strip()[:300],
            }
        )
    return repos


def fetch_industry_news(limit: int = 8) -> list[dict[str, str]]:
    """通过免费 RSS 抓取具身智能/人形机器人最新行业动态。"""
    url = "https://news.google.com/rss/search"
    params = {
        "q": '("embodied AI" OR "humanoid robot" OR "dexterous manipulation" OR "VLA robot") when:3d',
        "hl": "en-US",
        "gl": "US",
        "ceid": "US:en",
    }
    try:
        resp = requests.get(
            url,
            params=params,
            timeout=20,
            headers={"User-Agent": "embodied-ai-daily/1.0"},
        )
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
    except Exception as exc:
        print(f"[WARN] 行业新闻 RSS 抓取失败: {exc}", file=sys.stderr)
        return []

    news: list[dict[str, str]] = []
    for item in root.findall("./channel/item")[:limit]:
        title = " ".join((item.findtext("title") or "").split())
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        if not title or not link:
            continue
        news.append(
            {
                "source": "Industry News",
                "title": title,
                "date": pub_date[:16],
                "url": link,
            }
        )
    return news


def build_prompt(
    today: str,
    arxiv_papers: list[dict[str, str]],
    hf_papers: list[dict[str, str]],
    github_repos: list[dict[str, str]],
    industry_news: list[dict[str, str]],
    use_web_search: bool,
) -> str:
    context_payload = json.dumps(
        {
            "date": today,
            "arxiv_cs_ro": arxiv_papers[:20],
            "huggingface_daily_papers": hf_papers[:10],
            "github_active_repos": github_repos[:8],
            "industry_news": industry_news[:8],
        },
        ensure_ascii=False,
        indent=2,
    )

    search_instruction = (
        "你已开启 Google Search 联网搜索，请结合下方提供的实时数据，"
        "同时补充检索过去 24–48 小时内的具身智能行业动态、产品发布（如人形机器人、灵巧手、大厂进展）与最新论文。"
        if use_web_search
        else "请严格基于下方提供的最新抓取数据整理内容，不要编造未出现的论文、仓库或链接。"
    )

    return f"""你是一位资深具身智能（Embodied AI）研究与产业分析师。请为我生成今天的《具身智能每日推荐（{today}）》，全程使用简体中文。

{search_instruction}

【覆盖方向】
全面覆盖：VLA（视觉-语言-动作模型）、人形机器人、灵巧手与机器人操作（Manipulation）、世界模型（World Models）、Sim2Real、开源项目/基准测试，以及重要行业动态。

【输出格式要求（Markdown）】
1. 标题：`# 具身智能每日推荐（{today}）`
2. 第一板块：`## 今日最值得读（Top Pick）`
   - 必须从所有候选中**严格选出且仅选出 1 个**今天最值得读的论文、开源项目或行业重磅进展。
   - 包含：
     - **标题与来源**
     - **核心问题与技术亮点**（2–3 点，精炼深入）
     - **为什么今天最值得读**（点明突破性、行业意义或实操价值）
     - **直达链接**（必须为真实可点击链接）
3. 第二板块：`## 今日精选速览`
   - 精选 4–6 条覆盖不同方向的最新内容，按方向小标题或加粗标签分类。
   - 每条控制在 2–3 句话内：一句话核心要点 + 关键指标/亮点 + 原文链接。
4. 总体风格：信息密度高、克制客观、适合在手机端（飞书/钉钉/企业微信）快速阅读，总字数控制在 900–1500 字左右。

【实时抓取的候选素材】
```json
{context_payload}
```
"""


def generate_with_gemini(prompt: str) -> str:
    from google import genai
    from google.genai import types

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少环境变量 GEMINI_API_KEY")

    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    enable_search = os.getenv("GEMINI_ENABLE_SEARCH", "true").lower() in ("1", "true", "yes")

    client = genai.Client(api_key=api_key)
    config = (
        types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
        if enable_search
        else None
    )
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=config,
    )
    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("Gemini 返回内容为空")
    return text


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

    model = os.getenv("GITHUB_MODEL", "openai/gpt-4o-mini").strip()
    client = OpenAI(
        api_key=token,
        base_url="https://models.github.ai/inference",
    )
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
        raise RuntimeError("GitHub Models 返回内容为空")
    return text


def generate_fallback_digest(
    today: str,
    arxiv_papers: list[dict[str, str]],
    hf_papers: list[dict[str, str]],
    github_repos: list[dict[str, str]],
    industry_news: list[dict[str, str]],
) -> str:
    """无模型或临时限流时的兜底规则生成，保证每日推送不中断。"""
    top_item = (hf_papers[0] if hf_papers else None) or (arxiv_papers[0] if arxiv_papers else None)
    lines = [f"# 具身智能每日推荐（{today}）", "", "## 今日最值得读（Top Pick）"]
    if top_item:
        lines.append(f"### {top_item['title']}")
        lines.append(f"- **来源**：{top_item['source']}")
        if top_item.get("summary"):
            lines.append(f"- **摘要**：{top_item['summary'][:260]}...")
        lines.append(f"- **直达链接**：{top_item['url']}")
    else:
        lines.append("今日暂无新抓取到的论文条目。")

    lines.extend(["", "## 今日精选速览"])
    for p in arxiv_papers[:3]:
        if top_item and p["title"] == top_item["title"]:
            continue
        lines.append(f"- **[arXiv]** {p['title']} — {p['url']}")
    for r in github_repos[:2]:
        lines.append(f"- **[开源]** `{r['name']}` (★{r['stars']})：{r['description']} — {r['url']}")
    for n in industry_news[:2]:
        lines.append(f"- **[行业]** {n['title']} — {n['url']}")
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


def push_feishu(webhook_url: str, title: str, markdown_body: str, secret: str = "") -> None:
    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": "blue",
            },
            "elements": [
                {"tag": "markdown", "content": markdown_body},
            ],
        },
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
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "blue",
        },
        "elements": [
            {"tag": "markdown", "content": markdown_body},
        ],
    }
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


def send_to_webhook(today: str, markdown_body: str) -> None:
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
        push_feishu(webhook_url, title, markdown_body, secret=secret)
    elif webhook_type == "dingtalk":
        push_dingtalk(webhook_url, title, markdown_body, secret=secret)
    elif webhook_type == "wecom":
        push_wecom(webhook_url, markdown_body)
    print(f"[OK] 已成功推送到 {webhook_type} 机器人")


def run_self_test() -> None:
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

    arxiv_papers = fetch_arxiv_papers(max_results=25)
    hf_papers = fetch_hf_daily_papers(limit=12)
    github_repos = fetch_github_repos(limit=8)
    industry_news = fetch_industry_news(limit=8)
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
        elif os.getenv("GITHUB_TOKEN", "").strip():
            provider = "github"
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
    try:
        if provider == "gemini":
            digest = generate_with_gemini(prompt)
        elif provider == "openai":
            digest = generate_with_openai(prompt)
        elif provider == "github":
            digest = generate_with_github_models(prompt)
        elif provider == "fallback":
            digest = generate_fallback_digest(today, arxiv_papers, hf_papers, github_repos, industry_news)
        else:
            raise ValueError(f"不支持的 LLM_PROVIDER: {provider}（可选 github / gemini / openai / fallback）")
    except Exception as exc:
        print(f"[WARN] 模型生成失败 ({exc})，已自动切换规则兜底模式", file=sys.stderr)
        digest = generate_fallback_digest(today, arxiv_papers, hf_papers, github_repos, industry_news)

    if args.dry_run:
        with open("digest_preview.md", "w", encoding="utf-8") as f:
            f.write(digest)
        print("[OK] Dry-run 完成，已写入 digest_preview.md：\n")
        print(digest)
        return

    send_to_webhook(today, digest)


if __name__ == "__main__":
    main()
