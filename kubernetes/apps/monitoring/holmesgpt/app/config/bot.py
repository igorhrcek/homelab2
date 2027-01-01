"""Slack Socket Mode bridge for HolmesGPT (/api/chat).

Listens for @mentions in channels/threads (including Alertmanager alert
messages in #monitoring) and direct messages, gathers thread and attachment
context, sends the request to HolmesGPT's /api/chat endpoint, and posts the
root-cause analysis back into the Slack thread.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("holmesgpt-slack")

HOLMES_URL = os.environ.get(
    "HOLMES_URL", "http://holmesgpt-holmes.monitoring.svc.cluster.local"
).rstrip("/")
VMUI_URL = os.environ.get("VMUI_URL", "").strip()
GRAFANA_URL = os.environ.get("GRAFANA_URL", "").strip().rstrip("/")
VLOGS_URL = os.environ.get("VLOGS_URL", "").strip().rstrip("/")
HOLMES_API_KEY = os.environ.get("HOLMES_API_KEY", "").strip()
HOLMES_TIMEOUT = float(os.environ.get("HOLMES_TIMEOUT", "300"))
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "8080"))
MAX_HISTORY_THREADS = int(os.environ.get("MAX_HISTORY_THREADS", "200"))
HISTORY_TTL_SECONDS = int(os.environ.get("HISTORY_TTL_SECONDS", "86400"))
MAX_UPLOAD_IMAGES = int(os.environ.get("MAX_UPLOAD_IMAGES", "5"))
SLACK_CHUNK_LIMIT = 3800

DEFAULT_PROMPT = (
    "Investigate this alert or issue using Kubernetes state, VictoriaMetrics "
    "metrics, and VictoriaLogs logs. Summarize what is happening, the most "
    "likely root cause, supporting evidence, and recommended next steps."
)

_DASHBOARD_MAP = (
    f"\nGrafana dashboard UIDs (link as `{GRAFANA_URL}/d/<uid>`): "
    "nodes=`k8s-views-nodes`, `monitoring-node-exporter-summary`; "
    "cluster=`k8s-views-global`, `k8s-compute-resources-clusters`; "
    "pods/ns=`k8s-views-pods`, `kubernetes001`, `k8s-compute-resources-pod`, `k8s-compute-resources-workload`; "
    "networking=`k8s-networking-cluster`, `k8s-networking-namespace-pods`, `k8s-networking-ingress`; "
    "ceph/storage=`tbO9LAiZK`, `ceph-osd`, `ceph-pools`, `k8s-persistent-volumes`, `cdp5agkgn4yrkc` (VolSync), `smartctl-summary`; "
    "mariadb=`mysql-overview`; alertmanager=`monitoring-alertmanager-summary`; "
    "vm=`victoriametrics-single-node-summary`, `monitoring-vmagent-summary`; "
    "ups=`j4a-DMWRk`; "
    "unifi=`unifi-network-sites`, `unifi-client-insights`, `unifi-uap-insights`, `unifi-usw-insights`, `unifi-usg-insights`."
    + (f" VictoriaLogs UI: `{VLOGS_URL}`." if VLOGS_URL else "")
    if GRAFANA_URL
    else ""
)

SLACK_SYSTEM_PROMPT = (
    "You are an SRE assistant replying in Slack for a homelab Kubernetes cluster. "
    "Be concise, direct, and technical — no filler, no preamble, and no closing "
    "offers like 'let me know if you need more'.\n"
    "Investigation efficiency:\n"
    "- Batch independent tool calls in parallel and finish in 1-2 tool rounds "
    "whenever possible. Stop as soon as you have enough evidence to answer.\n"
    "- NEVER call `grafana_search_dashboards` just to pick links for the "
    "*Dashboards* section — use the UID map below directly.\n"
    "Formatting rules:\n"
    "- Lead with a 1-sentence *Verdict* / status line.\n"
    "- Present multi-item data (nodes, pods, metrics, alerts, devices, DB tables, "
    "top errors) as compact Markdown pipe tables (`| Col | Col |`) with short "
    "column headers and clean units; the Slack bridge renders them as aligned tables.\n"
    "- Use `- ` bullets (never `* ` bullets) only for brief findings or next steps "
    "(keep to 2-4 high-signal bullets).\n"
    "- Use *bold* for section titles, `inline code` for resource/metric names, "
    "and fenced ```code blocks``` for queries/logs.\n"
    "- For cluster/infra/monitoring answers, end with a separate *Dashboards* "
    "section listing 1-3 directly relevant Grafana dashboards as Markdown links "
    "`[Dashboard Title](url)` from the UID map below (omit *Dashboards* for "
    "non-infra chat). Include a VictoriaLogs link when logs were relevant.\n"
    "- When the user explicitly asks for a chart/graph/screenshot (or a visual "
    "clearly explains a trend/spike), call `grafana_render_panel` (or "
    "`grafana_render_dashboard`) — the Slack bridge automatically attaches "
    "rendered PNGs directly to the thread."
    + _DASHBOARD_MAP
)


class ThreadHistoryStore:
    """Bounded in-memory cache of HolmesGPT conversation_history per thread."""

    def __init__(self, max_entries: int, ttl_seconds: int) -> None:
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = OrderedDict()

    def get(self, key: tuple[str, str]) -> list[dict[str, Any]] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            updated_at, history = entry
            if now - updated_at > self._ttl_seconds:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return history

    def set(self, key: tuple[str, str], history: list[dict[str, Any]]) -> None:
        now = time.monotonic()
        with self._lock:
            self._items[key] = (now, history)
            self._items.move_to_end(key)
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)


class ThreadLockPool:
    """Per-thread lock so follow-ups in the same Slack thread serialize cleanly."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: OrderedDict[tuple[str, str], threading.Lock] = OrderedDict()

    def get(self, key: tuple[str, str]) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            self._locks.move_to_end(key)
            while len(self._locks) > MAX_HISTORY_THREADS * 2:
                k, oldest = next(iter(self._locks.items()))
                if not oldest.locked():
                    self._locks.pop(k, None)
                else:
                    break
            return lock


history_store = ThreadHistoryStore(MAX_HISTORY_THREADS, HISTORY_TTL_SECONDS)
thread_locks = ThreadLockPool()
http_client = httpx.Client(timeout=HOLMES_TIMEOUT)

_state_lock = threading.Lock()
_seen_events: OrderedDict[tuple[str, str], None] = OrderedDict()
_bot_threads: OrderedDict[tuple[str, str], bool] = OrderedDict()

_socket_handler: SocketModeHandler | None = None
_bot_user_id: str = ""


def claim_event(channel: str, ts: str) -> bool:
    """Return True once per (channel, ts) so app_mention + message never double-fire."""
    key = (channel, ts)
    with _state_lock:
        if key in _seen_events:
            return False
        _seen_events[key] = None
        while len(_seen_events) > 1000:
            _seen_events.popitem(last=False)
        return True


def mark_bot_thread(thread_key: tuple[str, str], active: bool = True) -> None:
    with _state_lock:
        _bot_threads[thread_key] = active
        _bot_threads.move_to_end(thread_key)
        while len(_bot_threads) > MAX_HISTORY_THREADS * 3:
            _bot_threads.popitem(last=False)


def is_bot_thread(client: Any, channel: str, thread_ts: str) -> bool:
    """Return True if HolmesGPT has already participated in this Slack thread."""
    key = (channel, thread_ts)
    if history_store.get(key) is not None:
        return True
    with _state_lock:
        cached = _bot_threads.get(key)
        if cached is not None:
            _bot_threads.move_to_end(key)
            return cached

    # Cold cache (e.g. after pod restart): check thread replies once.
    try:
        resp = client.conversations_replies(channel=channel, ts=thread_ts, limit=30)
        messages = resp.get("messages") or []
        participated = any(
            _bot_user_id and m.get("user") == _bot_user_id for m in messages
        )
    except Exception as exc:
        log.warning("Could not check thread participation for %s/%s: %s", channel, thread_ts, exc)
        return False

    mark_bot_thread(key, participated)
    return participated


def _extract_block_text(blocks: list[dict[str, Any]]) -> list[str]:
    parts: list[str] = []
    for block in blocks:
        btype = block.get("type")
        if btype in ("header", "section"):
            text_obj = block.get("text")
            if isinstance(text_obj, dict) and text_obj.get("text"):
                parts.append(text_obj["text"])
            for field in block.get("fields") or []:
                if isinstance(field, dict) and field.get("text"):
                    parts.append(field["text"])
        elif btype == "context":
            for el in block.get("elements") or []:
                if isinstance(el, dict) and el.get("text"):
                    parts.append(el["text"])
    return parts


def extract_message_text(msg: dict[str, Any]) -> str:
    """Extract readable text from a Slack message, including Alertmanager attachments."""
    sections: list[str] = []

    top_text = (msg.get("text") or "").strip()
    if top_text:
        sections.append(top_text)

    for att in msg.get("attachments") or []:
        att_parts: list[str] = []
        if att.get("pretext"):
            att_parts.append(str(att["pretext"]).strip())
        if att.get("title"):
            title = str(att["title"]).strip()
            if att.get("title_link"):
                att_parts.append(f"{title} ({att['title_link']})")
            else:
                att_parts.append(title)
        if att.get("text"):
            att_parts.append(str(att["text"]).strip())
        for field in att.get("fields") or []:
            ftitle = (field.get("title") or "").strip()
            fval = (field.get("value") or "").strip()
            if ftitle and fval:
                att_parts.append(f"{ftitle}: {fval}")
            elif fval:
                att_parts.append(fval)
        if not att_parts and att.get("fallback"):
            att_parts.append(str(att["fallback"]).strip())
        action_links = [
            f"{a.get('text', 'link')}: {a['url']}"
            for a in (att.get("actions") or [])
            if a.get("url")
        ]
        if action_links:
            att_parts.append("Links: " + " | ".join(action_links))
        if att_parts:
            sections.append("\n".join(att_parts))

    if not sections and msg.get("blocks"):
        block_parts = _extract_block_text(msg["blocks"])
        if block_parts:
            sections.append("\n".join(block_parts))

    return "\n\n".join(s for s in sections if s).strip()


def strip_bot_mention(text: str) -> str:
    if _bot_user_id:
        text = re.sub(rf"<@{re.escape(_bot_user_id)}>\s*", "", text)
    else:
        text = re.sub(r"^<@[A-Z0-9]+>\s*", "", text)
    return text.strip()


def parse_flags(text: str) -> tuple[str | None, bool, str]:
    """Support optional '--model <name>' and '--fresh' flags in a Slack message."""
    model: str | None = None
    fresh = False

    match = re.search(r"(?:^|\s)--model\s+([A-Za-z0-9._:/-]+)", text)
    if match:
        model = match.group(1)
        text = (text[: match.start()] + " " + text[match.end() :]).strip()

    fresh_match = re.search(r"(?:^|\s)--fresh(?=\s|$)", text)
    if fresh_match:
        fresh = True
        text = (text[: fresh_match.start()] + " " + text[fresh_match.end() :]).strip()

    return model, fresh, text


_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    for raw in stripped.split("|"):
        cell = raw.strip()
        # Strip inline markdown inside monospace table cells so raw syntax isn't shown.
        cell = re.sub(r"`([^`]*)`", r"\1", cell)
        cell = re.sub(r"\*\*(.+?)\*\*", r"\1", cell)
        cell = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1", cell)
        cells.append(cell)
    return cells


def _format_ascii_table(header: list[str], sep_line: str, rows: list[list[str]]) -> str:
    ncols = max([len(header)] + [len(r) for r in rows])
    header = header + [""] * (ncols - len(header))
    norm_rows = [r + [""] * (ncols - len(r)) for r in rows]

    sep_cells = _split_table_row(sep_line)
    aligns: list[str] = []
    for i in range(ncols):
        sc = sep_cells[i] if i < len(sep_cells) else "---"
        if sc.endswith(":") and not sc.startswith(":"):
            aligns.append("r")
        elif sc.startswith(":") and sc.endswith(":"):
            aligns.append("c")
        else:
            aligns.append("l")

    widths = [
        max(len(header[i]), *(len(r[i]) for r in norm_rows)) if norm_rows else len(header[i])
        for i in range(ncols)
    ]

    def fmt_row(cells: list[str]) -> str:
        parts: list[str] = []
        for i, val in enumerate(cells):
            w = widths[i]
            if aligns[i] == "r":
                parts.append(val.rjust(w))
            elif aligns[i] == "c":
                parts.append(val.center(w))
            else:
                parts.append(val.ljust(w))
        return "  ".join(parts).rstrip()

    out = [fmt_row(header), "  ".join("-" * w for w in widths)]
    out.extend(fmt_row(r) for r in norm_rows)
    return "```\n" + "\n".join(out) + "\n```"


def convert_markdown_tables(text: str) -> str:
    """Convert Markdown pipe tables into aligned monospace code-block tables."""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if (
            i + 1 < n
            and "|" in lines[i]
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            header = _split_table_row(lines[i])
            sep_line = lines[i + 1]
            rows: list[list[str]] = []
            j = i + 2
            while j < n and "|" in lines[j] and lines[j].strip():
                rows.append(_split_table_row(lines[j]))
                j += 1
            out.append(_format_ascii_table(header, sep_line, rows))
            i = j
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


_EMBED_RE = re.compile(r"<<\s*(\{.*?\})\s*>>", re.DOTALL)


def resolve_holmes_embeds(text: str, tool_calls: list[dict[str, Any]] | None) -> str:
    """Convert Holmes/Robusta UI << {...} >> embed markers into Slack links or strip them."""
    by_id: dict[str, dict[str, Any]] = {}
    for tc in tool_calls or []:
        cid = tc.get("tool_call_id")
        if cid:
            by_id[cid] = tc

    def _replace(match: re.Match[str]) -> str:
        raw_json = match.group(1)
        try:
            embed = json.loads(raw_json)
        except Exception:
            return ""

        tc = by_id.get(embed.get("tool_call_id", ""))
        if not tc:
            return ""

        res = tc.get("result") or {}
        params = res.get("params") or {}
        label = (
            params.get("description")
            or tc.get("description")
            or embed.get("tool_name")
            or "View graph"
        )
        label = re.sub(r"^Prometheus:\s*Query\s*\((.+)\)$", r"\1", str(label)).strip()

        if embed.get("type") == "promql" and VMUI_URL and params.get("query"):
            base = VMUI_URL.rstrip("/")
            qs = urlencode({"g0.expr": params["query"]})
            return f"- [{label}]({base}/#/?{qs})"

        if res.get("url"):
            return f"- [{label}]({res['url']})"

        return ""

    cleaned = _EMBED_RE.sub(_replace, text)
    # Remove any empty Graphs heading left behind if all embeds were stripped.
    cleaned = re.sub(r"(?m)^(?:#{1,6}\s+|\*+)Graphs\*?\s*\n+(?=\s*(?:#{1,6}\s|\*|$))", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def markdown_to_slack_mrkdwn(text: str) -> str:
    """Convert common GitHub Markdown constructs to Slack mrkdwn outside code fences."""
    segments = re.split(r"(```[\s\S]*?```)", text)
    converted: list[str] = []
    for idx, seg in enumerate(segments):
        if idx % 2 == 1:
            # Strip language identifier on fenced code blocks; Slack renders it verbatim.
            seg = re.sub(r"^```[a-zA-Z0-9_+-]*\n", "```\n", seg)
            converted.append(seg)
            continue
        # Convert Markdown pipe tables into aligned monospace code blocks first.
        seg = convert_markdown_tables(seg)
        # Re-split so newly created table code blocks aren't touched by mrkdwn regexes.
        sub_segments = re.split(r"(```[\s\S]*?```)", seg)
        for s_idx, sub in enumerate(sub_segments):
            if s_idx % 2 == 1:
                converted.append(sub)
                continue
            # [label](url) -> <url|label>
            sub = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", sub)
            # Markdown headings -> *Heading*
            sub = re.sub(r"(?m)^#{1,6}[ \t]+(.+?)[ \t]*$", r"*\1*", sub)
            # **bold** -> *bold*
            sub = re.sub(r"\*\*(.+?)\*\*", r"*\1*", sub)
            # Stray '* item' markdown bullets -> '• item' (single '*' is bold in Slack)
            sub = re.sub(r"(?m)^(\s*)\*\s+", r"\1• ", sub)
            converted.append(sub)
    return "".join(converted).strip()


def split_for_slack(text: str, limit: int = SLACK_CHUNK_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def fetch_thread_context(
    client: Any,
    channel: str,
    thread_ts: str,
    current_ts: str,
    exclude_ts: str | None = None,
) -> str:
    """Fetch parent message (e.g. Alertmanager alert) and earlier thread replies."""
    # Top-level messages have no prior thread history to fetch.
    if thread_ts == current_ts:
        return ""

    try:
        resp = client.conversations_replies(channel=channel, ts=thread_ts, limit=30)
    except Exception as exc:
        log.warning("Could not fetch thread history for %s/%s: %s", channel, thread_ts, exc)
        return ""

    excluded = {current_ts}
    if exclude_ts:
        excluded.add(exclude_ts)

    messages = resp.get("messages") or []
    prior: list[dict[str, Any]] = [m for m in messages if m.get("ts") not in excluded]
    if not prior:
        return ""

    lines: list[str] = []
    parent_text = extract_message_text(prior[0])
    if parent_text:
        lines.append("Parent message / alert:")
        lines.append("---")
        lines.append(parent_text)
        lines.append("---")

    if len(prior) > 1:
        lines.append("Earlier thread messages:")
        for msg in prior[1:]:
            body = extract_message_text(msg)
            if not body:
                continue
            author = "Holmes" if msg.get("bot_id") and msg.get("user") == _bot_user_id else (
                msg.get("username") or msg.get("user") or "bot"
            )
            lines.append(f"[{author}]: {body}")

    return "\n".join(lines).strip()


def format_tool_footer(tool_calls: list[dict[str, Any]] | None, elapsed: float) -> str:
    if not tool_calls:
        return f"_Completed in {elapsed:.1f}s_"
    names = []
    for call in tool_calls:
        name = call.get("tool_name") or call.get("name")
        if name and name not in names:
            names.append(name)
    shown = ", ".join(names[:6])
    if len(names) > 6:
        shown += f", +{len(names) - 6} more"
    return f"_Ran {len(tool_calls)} tool calls ({shown}) in {elapsed:.1f}s_"


def call_holmes(
    ask: str,
    conversation_history: list[dict[str, Any]] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if HOLMES_API_KEY:
        headers["Authorization"] = f"Bearer {HOLMES_API_KEY}"

    payload: dict[str, Any] = {
        "ask": ask,
        "stream": False,
        "additional_system_prompt": SLACK_SYSTEM_PROMPT,
    }
    if conversation_history:
        payload["conversation_history"] = conversation_history
    if model:
        payload["model"] = model

    resp = http_client.post(f"{HOLMES_URL}/api/chat", json=payload, headers=headers)
    resp.raise_for_status()
    return resp.json()


def safe_react(client: Any, channel: str, ts: str, name: str, add: bool = True) -> None:
    try:
        if add:
            client.reactions_add(channel=channel, timestamp=ts, name=name)
        else:
            client.reactions_remove(channel=channel, timestamp=ts, name=name)
    except Exception:
        pass


_MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}


def upload_tool_images(
    client: Any,
    channel: str,
    thread_ts: str,
    tool_calls: list[dict[str, Any]] | None,
) -> int:
    """Upload base64 PNGs returned by Holmes tools (e.g. Grafana Image Renderer) to Slack."""
    uploaded = 0
    for tc in tool_calls or []:
        if uploaded >= MAX_UPLOAD_IMAGES:
            break
        res = tc.get("result") or {}
        images = res.get("images") or []
        if not images:
            continue

        params = res.get("params") or {}
        base_title = (
            tc.get("description")
            or params.get("dashboard_uid")
            or tc.get("tool_name")
            or "Chart"
        )
        for img in images:
            if uploaded >= MAX_UPLOAD_IMAGES:
                break
            b64 = img.get("data")
            if not b64:
                continue
            mime = (img.get("mimeType") or "image/png").lower()
            ext = _MIME_EXT.get(mime, "png")
            try:
                raw_bytes = base64.b64decode(b64)
            except Exception as exc:
                log.warning("Failed to decode tool image: %s", exc)
                continue

            uploaded += 1
            safe_slug = re.sub(r"[^a-z0-9]+", "-", str(tc.get("tool_name") or "chart").lower()).strip("-")
            filename = f"{safe_slug}-{uploaded}.{ext}"
            try:
                client.files_upload_v2(
                    channel=channel,
                    thread_ts=thread_ts,
                    file=raw_bytes,
                    filename=filename,
                    title=str(base_title)[:120],
                    request_file_info=False,
                )
            except Exception as exc:
                log.warning(
                    "Failed to upload chart image to Slack (ensure bot has files:write scope): %s",
                    exc,
                )
                return uploaded - 1
    return uploaded


def handle_query(event: dict[str, Any], client: Any) -> None:
    channel = event["channel"]
    message_ts = event["ts"]
    if not claim_event(channel, message_ts):
        return

    thread_ts = event.get("thread_ts") or message_ts
    thread_key = (channel, thread_ts)
    mark_bot_thread(thread_key, True)

    raw_text = strip_bot_mention(event.get("text") or "")
    model_override, fresh, user_question = parse_flags(raw_text)
    if not user_question:
        user_question = DEFAULT_PROMPT

    lock = thread_locks.get(thread_key)
    with lock:
        safe_react(client, channel, message_ts, "eyes", add=True)
        placeholder_ts: str | None = None
        try:
            placeholder = client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=":mag: Investigating with HolmesGPT (Kubernetes, VictoriaMetrics, VictoriaLogs)...",
            )
            placeholder_ts = placeholder["ts"]
        except Exception as exc:
            log.warning("Failed to post placeholder message: %s", exc)

        started = time.monotonic()
        try:
            saved_history = None if fresh else history_store.get(thread_key)
            if saved_history:
                ask = user_question
            elif fresh:
                ask = user_question
            else:
                context = fetch_thread_context(
                    client, channel, thread_ts, message_ts, exclude_ts=placeholder_ts
                )
                if context:
                    ask = f"{context}\n\nUser request: {user_question}"
                else:
                    ask = user_question

            log.info(
                "Querying HolmesGPT for channel=%s thread=%s has_history=%s model=%s",
                channel,
                thread_ts,
                bool(saved_history),
                model_override or "default",
            )
            result = call_holmes(
                ask=ask,
                conversation_history=saved_history,
                model=model_override,
            )
            elapsed = time.monotonic() - started

            new_history = result.get("conversation_history")
            if isinstance(new_history, list) and new_history:
                history_store.set(thread_key, new_history)

            analysis = (result.get("analysis") or "").strip() or "_HolmesGPT returned an empty response._"
            analysis = resolve_holmes_embeds(analysis, result.get("tool_calls"))
            formatted = markdown_to_slack_mrkdwn(analysis)
            footer = format_tool_footer(result.get("tool_calls"), elapsed)
            full_reply = f"{formatted}\n\n{footer}"
            chunks = split_for_slack(full_reply)

            if placeholder_ts:
                client.chat_update(
                    channel=channel,
                    ts=placeholder_ts,
                    text=chunks[0],
                    unfurl_links=False,
                    unfurl_media=False,
                )
                extra_chunks = chunks[1:]
            else:
                extra_chunks = chunks

            for chunk in extra_chunks:
                client.chat_postMessage(
                    channel=channel,
                    thread_ts=thread_ts,
                    text=chunk,
                    unfurl_links=False,
                    unfurl_media=False,
                )

            upload_tool_images(client, channel, thread_ts, result.get("tool_calls"))

            safe_react(client, channel, message_ts, "eyes", add=False)
            safe_react(client, channel, message_ts, "white_check_mark", add=True)

        except Exception as exc:
            log.exception("HolmesGPT investigation failed")
            err_msg = f":warning: HolmesGPT investigation failed: `{type(exc).__name__}: {exc}`"
            try:
                if placeholder_ts:
                    client.chat_update(channel=channel, ts=placeholder_ts, text=err_msg)
                else:
                    client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=err_msg)
            except Exception:
                log.exception("Failed to send error message to Slack")
            safe_react(client, channel, message_ts, "eyes", add=False)
            safe_react(client, channel, message_ts, "warning", add=True)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/healthz":
            self.send_response(404)
            self.end_headers()
            return
        connected = bool(
            _socket_handler is not None
            and _socket_handler.client is not None
            and _socket_handler.client.is_connected()
        )
        self.send_response(200 if connected else 503)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok\n" if connected else b"disconnected\n")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def start_health_server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", HEALTH_PORT), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="healthz")
    thread.start()
    log.info("Health endpoint listening on :%d/healthz", HEALTH_PORT)
    return server


def main() -> None:
    global _bot_user_id, _socket_handler

    bot_token = os.environ["SLACK_BOT_TOKEN"]
    app_token = os.environ["SLACK_APP_TOKEN"]

    app = App(token=bot_token)
    auth = app.client.auth_test()
    _bot_user_id = auth.get("user_id", "")
    log.info("Authenticated to Slack as bot user %s (%s)", _bot_user_id, auth.get("user"))

    @app.event("app_mention")
    def on_app_mention(event: dict[str, Any], client: Any) -> None:
        if event.get("bot_id") or event.get("subtype"):
            return
        if _bot_user_id and event.get("user") == _bot_user_id:
            return
        handle_query(event, client)

    @app.event("message")
    def on_message(event: dict[str, Any], client: Any) -> None:
        if event.get("bot_id") or event.get("subtype"):
            return
        if _bot_user_id and event.get("user") == _bot_user_id:
            return

        channel_type = event.get("channel_type")
        if channel_type == "im":
            handle_query(event, client)
            return

        # In channels/groups, automatically continue threads where HolmesGPT
        # has already replied (requires message.channels / message.groups events).
        thread_ts = event.get("thread_ts")
        if not thread_ts or thread_ts == event.get("ts"):
            return

        text = (event.get("text") or "").strip()
        # Escape hatch: prefix a note with // to skip Holmes in an active thread.
        if text.startswith("//"):
            return
        # If explicitly @mentioning the bot, let on_app_mention handle it.
        if _bot_user_id and f"<@{_bot_user_id}>" in text:
            return

        if is_bot_thread(client, event["channel"], thread_ts):
            handle_query(event, client)

    health_server = start_health_server()
    _socket_handler = SocketModeHandler(app, app_token)

    def _shutdown(signum: int, _frame: Any) -> None:
        log.info("Received signal %d, shutting down...", signum)
        try:
            _socket_handler.close()
        finally:
            health_server.shutdown()
            http_client.close()
            sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info("Starting Slack Socket Mode bridge -> %s", HOLMES_URL)
    _socket_handler.start()


if __name__ == "__main__":
    main()
