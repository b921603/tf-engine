#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ntfy.py — Canonical standalone ntfy.sh JSON publisher for the podcast fleet.

Security & protocol invariants:
  1. NEVER reuses any authenticated requests.Session, eliminating all
     cross-domain Cookie leakage to ntfy.sh.
  2. Implements the verified ntfy JSON publish 3-contract:
       - POST to server root URL (e.g. https://ntfy.sh/) with pure topic in JSON
       - priority is strictly int (1..5), never str
       - title & message sent in UTF-8 JSON body (arbitrary Unicode / emoji safe)
  3. Supports optional click URL and dual-lane (control vs progress) routing.
  4. Never raises; logs non-200 HTTP responses and transport errors cleanly.
"""
from __future__ import annotations

import os
from urllib.parse import urlsplit

import requests

DEFAULT_ROOT = "https://ntfy.sh/"


def split_ntfy_url(raw: str) -> tuple[str, str]:
    """Split NTFY_URL (full URL or bare topic) into (root_url, topic).

    Returns ("", "") when empty or missing a topic segment (e.g. "https://ntfy.sh/").
    """
    s = (raw or "").strip()
    if not s:
        return "", ""
    if "://" in s:
        parts = urlsplit(s)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return "", ""
        path_clean = (parts.path or "").strip("/")
        if not path_clean:
            return "", ""
        if "/" in path_clean:
            prefix, topic = path_clean.rsplit("/", 1)
            root = f"{parts.scheme.lower()}://{parts.netloc}/{prefix}/"
        else:
            topic = path_clean
            root = f"{parts.scheme.lower()}://{parts.netloc}/"
        return root, topic
    topic = s.strip("/")
    if not topic or "/" in topic:
        return "", ""
    return DEFAULT_ROOT, topic


def _normalize_prio(prio) -> int:
    if isinstance(prio, bool):
        return 3
    try:
        p = int(prio)
    except (TypeError, ValueError):
        return 3
    return max(1, min(5, p))


def _normalize_tags(tags) -> list[str]:
    if not tags:
        return []
    if isinstance(tags, str):
        items = [t.strip() for t in tags.split(",")]
    else:
        items = [str(t).strip() for t in tags]
    return [t for t in items if t]


def resolve_lane_url(progress: bool = False, url=None) -> str:
    """Resolve destination URL/topic across control and progress env lanes."""
    if url is not None:
        return str(url).strip()
    if progress:
        for k in ("NTFY_PROGRESS_URL", "NTFY_PROGRESS_TOPIC"):
            v = os.environ.get(k, "").strip()
            if v:
                return v
    for k in ("NTFY_URL", "NTFY_TOPIC"):
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return ""


def send(title, body, prio=3, tags=None, url=None, log=None, timeout=30,
         click=None, progress: bool = False) -> bool:
    """Publish a notification via standalone requests.post (never shares Session)."""
    raw = resolve_lane_url(progress=progress, url=url)
    if not raw:
        return False
    root, topic = split_ntfy_url(raw)
    if not root or not topic:
        if log:
            log("ntfy err: invalid NTFY_URL (missing topic)")
        return False
    payload = {
        "topic": topic,
        "title": "" if title is None else str(title),
        "message": "" if body is None else str(body),
        "priority": _normalize_prio(prio),
    }
    norm_tags = _normalize_tags(tags)
    if norm_tags:
        payload["tags"] = norm_tags
    click_s = str(click).strip() if click else ""
    if click_s:
        payload["click"] = click_s
    try:
        r = requests.post(root, json=payload, timeout=timeout)
        if r is not None and getattr(r, "status_code", 200) != 200:
            if log:
                log(f"ntfy HTTP {r.status_code}: {(getattr(r, 'text', '') or '')[:80]}")
            return False
        return True
    except Exception as ex:
        if log:
            log(f"ntfy err: {str(ex)[:80]}")
        return False
