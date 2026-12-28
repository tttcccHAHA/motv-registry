#!/usr/bin/env python3
"""Zero-dependency GitHub Actions updater for a MoTv-compatible registry.json.

Searches GitHub for freshly updated public media catalog / playlist repos
(plus optional seedUrls in config.json), unwraps dead GitHub proxy prefixes,
skips unsafe `.jar` (type: 3) spiders, verifies sample streams in parallel,
and writes a clean MoTv registry.json + scan_report.md.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Android TV) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

IGNORED_FILE_NAMES = {
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "jsconfig.json",
    "composer.json",
    "manifest.json",
    "renovate.json",
    "eslint.json",
    "vercel.json",
    "license.txt",
    "requirements.txt",
    "robots.txt",
    "cname.txt",
    "changelog.txt",
    "readme.txt",
}

IGNORED_PATH_PARTS = (
    "node_modules/",
    ".github/",
    ".vscode/",
    ".git/",
    "__pycache__/",
    "dist/",
    "build/",
)

MEDIA_EXTENSIONS = (".json", ".m3u8", ".m3u", ".txt")
PREFERRED_KEYWORDS = (
    "registry",
    "playlist",
    "iptv",
    "channels",
    "streams",
    "live",
    "movies",
    "catalog",
    "vod",
    "index",
    "public",
    "sources",
    "tv",
)

_WRAPPED_FULL_RE = re.compile(
    r"^https?://[^/]+/(https?://(?:raw\.githubusercontent\.com|github\.com|gitlab\.com|codeberg\.org)/.+)$",
    re.IGNORECASE,
)
_WRAPPED_BARE_RE = re.compile(
    r"^https?://[^/]+/((?:raw\.githubusercontent\.com|github\.com|gitlab\.com|codeberg\.org)/.+)$",
    re.IGNORECASE,
)
_GH_BLOB_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$",
    re.IGNORECASE,
)
_GL_BLOB_RE = re.compile(
    r"^https?://gitlab\.com/(.+)/-/blob/([^/]+)/(.+)$",
    re.IGNORECASE,
)
_CB_BLOB_RE = re.compile(
    r"^https?://codeberg\.org/([^/]+)/([^/]+)/src/branch/([^/]+)/(.+)$",
    re.IGNORECASE,
)
_TXT_STREAM_RE = re.compile(r'^[^,\r\n"{}\[\]]{1,60},https?://', re.MULTILINE)
_TEXT_URL_RE = re.compile(
    r'https?://[^\s"<>\\`\x27\)\]\}\u3000-\u303F\uFF00-\uFFEF]+',
    re.IGNORECASE,
)
_BLOCKED_TEXT_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".css",
    ".js",
    ".pdf",
    ".zip",
    ".rar",
    ".7z",
    ".apk",
    ".jar",
    ".exe",
    ".dmg",
    ".html",
    ".htm",
)
_BLOCKED_TEXT_HOSTS = (
    "github.com",
    "w3.org",
    "schema.org",
    "fonts.googleapis.com",
    "youtube.com",
    "youtu.be",
    "twitter.com",
    "x.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
)
_MEDIA_URL_HINTS = (
    ".json",
    ".m3u8",
    ".m3u",
    ".txt",
    "raw.githubusercontent.com",
    "/-/raw/",
    "/raw/",
)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_repo_raw_url(url: str) -> str:
    """Unwrap dead proxy prefixes and convert GitHub/GitLab/Codeberg blob URLs to raw URLs."""
    current = url.strip()
    m_full = _WRAPPED_FULL_RE.match(current)
    if m_full:
        current = m_full.group(1)
    else:
        m_bare = _WRAPPED_BARE_RE.match(current)
        if m_bare:
            current = "https://" + m_bare.group(1)

    m_gh = _GH_BLOB_RE.match(current)
    if m_gh:
        return f"https://raw.githubusercontent.com/{m_gh.group(1)}/{m_gh.group(2)}/{m_gh.group(3)}/{m_gh.group(4)}"

    m_gl = _GL_BLOB_RE.match(current)
    if m_gl:
        return f"https://gitlab.com/{m_gl.group(1)}/-/raw/{m_gl.group(2)}/{m_gl.group(3)}"

    m_cb = _CB_BLOB_RE.match(current)
    if m_cb:
        return f"https://codeberg.org/{m_cb.group(1)}/{m_cb.group(2)}/raw/branch/{m_cb.group(3)}/{m_cb.group(4)}"

    return current


def strip_json_comments(raw: str) -> str:
    """String-aware stripper for UTF-8 BOM, // line comments, /* */ block comments, and trailing commas."""
    s = raw[1:] if raw.startswith("\ufeff") else raw
    out: list[str] = []
    in_string = False
    escaped = False
    i = 0
    n = len(s)

    while i < n:
        ch = s[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n and s[i + 1] == "/":
            i += 2
            while i < n and s[i] != "\n":
                i += 1
            continue

        if ch == "/" and i + 1 < n and s[i + 1] == "*":
            i += 2
            while i + 1 < n and not (s[i] == "*" and s[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            continue

        out.append(ch)
        i += 1

    stripped = "".join(out)
    cleaned: list[str] = []
    in_string = False
    escaped = False
    m = len(stripped)
    for j in range(m):
        ch = stripped[j]
        if in_string:
            cleaned.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            cleaned.append(ch)
            continue
        if ch == ",":
            k = j + 1
            while k < m and stripped[k] in " \t\n\r":
                k += 1
            if k < m and stripped[k] in "}]":
                continue
        cleaned.append(ch)

    return "".join(cleaned).strip()


def _http_request(
    url: str,
    *,
    method: str = "GET",
    timeout: float = 6.0,
    headers: dict[str, str] | None = None,
    max_bytes: int = 2_000_000,
) -> tuple[int, str, int]:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, method=method, headers=req_headers)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body_bytes = b"" if method == "HEAD" else resp.read(max_bytes)
            latency_ms = int((time.monotonic() - t0) * 1000)
            return status, body_bytes.decode("utf-8", errors="replace"), latency_ms
    except urllib.error.HTTPError as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        return e.code, "", latency_ms


def _github_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def extract_urls_from_text(text: str) -> list[str]:
    """Extract media-relevant http(s) URLs from markdown/issue thread text."""
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in _TEXT_URL_RE.findall(text):
        url = raw.rstrip(".,;:!?").strip()
        if len(url) < 12:
            continue
        url = normalize_repo_raw_url(url)
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc.lower()
        path_lower = parsed.path.lower()
        if not host:
            continue
        if any(host == b or host.endswith("." + b) for b in _BLOCKED_TEXT_HOSTS):
            continue
        if path_lower.endswith(_BLOCKED_TEXT_EXTS):
            continue
        url_lower = url.lower()
        if not any(hint in url_lower for hint in _MEDIA_URL_HINTS):
            continue
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def github_search_issue_urls(
    query: str,
    since_iso: str,
    max_issues: int,
    token: str | None,
    timeout: float = 10.0,
) -> tuple[list[str], bool]:
    """Search public GitHub issues/discussions updated after since_iso and extract media URLs."""
    full_q = f"{query} is:issue updated:>{since_iso}" if "updated:" not in query else query
    params = urllib.parse.urlencode(
        {
            "q": full_q,
            "sort": "updated",
            "order": "desc",
            "per_page": str(min(max(max_issues, 1), 30)),
        }
    )
    url = f"https://api.github.com/search/issues?{params}"
    try:
        status, body, _ = _http_request(url, timeout=timeout, headers=_github_headers(token))
    except Exception:
        return [], False
    if status == 403:
        return [], True
    if status != 200 or not body:
        return [], False
    try:
        items = json.loads(body).get("items", [])
    except json.JSONDecodeError:
        return [], False

    urls: list[str] = []
    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        issue_body = str(item.get("body") or "")
        for u in extract_urls_from_text(issue_body):
            if u not in seen:
                seen.add(u)
                urls.append(u)
    return urls, False


def gitlab_search_projects(
    query: str,
    since_iso: str,
    max_projects: int,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Search public GitLab projects recently active on or after since_iso."""
    params = urllib.parse.urlencode(
        {
            "search": query,
            "order_by": "last_activity_at",
            "sort": "desc",
            "per_page": str(min(max(max_projects, 1), 20)),
            "visibility": "public",
        }
    )
    url = f"https://gitlab.com/api/v4/projects?{params}"
    try:
        status, body, _ = _http_request(url, timeout=timeout)
    except Exception:
        return []
    if status != 200 or not body:
        return []
    try:
        projects = json.loads(body)
    except json.JSONDecodeError:
        return []
    if not isinstance(projects, list):
        return []
    out: list[dict[str, Any]] = []
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        last_act = str(proj.get("last_activity_at") or "")[:10]
        if last_act and last_act < since_iso:
            continue
        out.append(proj)
    return out[:max_projects]


def gitlab_list_project_files(
    project_id: int,
    path_with_namespace: str,
    branch: str,
    max_files: int,
    timeout: float = 10.0,
) -> list[str]:
    """List likely media catalog/playlist raw URLs in a public GitLab repository."""
    url = f"https://gitlab.com/api/v4/projects/{project_id}/repository/tree?recursive=true&per_page=100"
    try:
        status, body, _ = _http_request(url, timeout=timeout)
    except Exception:
        return []
    if status != 200 or not body:
        return []
    try:
        entries = json.loads(body)
    except json.JSONDecodeError:
        return []
    if not isinstance(entries, list):
        return []

    candidates: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        path = str(entry.get("path", ""))
        lower = path.lower()
        if not lower.endswith(MEDIA_EXTENSIONS):
            continue
        if any(part in lower for part in IGNORED_PATH_PARTS):
            continue
        base = lower.rsplit("/", 1)[-1]
        if base in IGNORED_FILE_NAMES or base.startswith("readme"):
            continue
        candidates.append(path)

    candidates.sort(key=_score_repo_path, reverse=True)
    raw_urls: list[str] = []
    for path in candidates[:max_files]:
        encoded_path = urllib.parse.quote(path, safe="/")
        encoded_branch = urllib.parse.quote(branch, safe="/")
        raw_urls.append(f"https://gitlab.com/{path_with_namespace}/-/raw/{encoded_branch}/{encoded_path}")
    return raw_urls


def _source_bucket(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    parts = [p for p in parsed.path.split("/") if p]
    if host == "raw.githubusercontent.com" and len(parts) >= 2:
        return f"gh:{parts[0].lower()}/{parts[1].lower()}"
    if host == "gitlab.com" and "-" in parts:
        idx = parts.index("-")
        return f"gl:{'/'.join(parts[:idx]).lower()}"
    return f"host:{host}"


def apply_diversity_cap(
    entries: list[dict[str, Any]],
    max_per_repo: int,
    max_total: int,
) -> list[dict[str, Any]]:
    """Sort fastest-first while capping how many sources come from any single repo/host."""
    ordered = sorted(entries, key=lambda e: e["latencyMs"])
    counts: dict[str, int] = {}
    selected: list[dict[str, Any]] = []
    cap = max(1, max_per_repo)
    for entry in ordered:
        bucket = _source_bucket(str(entry.get("url", "")))
        used = counts.get(bucket, 0)
        if used >= cap:
            continue
        counts[bucket] = used + 1
        selected.append(entry)
        if len(selected) >= max_total:
            break
    return selected


def github_search_repos(
    query: str,
    since_iso: str,
    max_repos: int,
    token: str | None,
    timeout: float = 10.0,
) -> tuple[list[dict[str, Any]], bool]:
    """Search GitHub public repositories updated after since_iso. Returns (items, rate_limited)."""
    full_q = f"{query} pushed:>{since_iso}" if "pushed:" not in query else query
    params = urllib.parse.urlencode(
        {
            "q": full_q,
            "sort": "updated",
            "order": "desc",
            "per_page": str(min(max(max_repos, 1), 50)),
        }
    )
    url = f"https://api.github.com/search/repositories?{params}"
    try:
        status, body, _ = _http_request(url, timeout=timeout, headers=_github_headers(token))
    except Exception:
        return [], False

    if status == 403:
        return [], True
    if status != 200 or not body:
        return [], False
    try:
        data = json.loads(body)
        items = data.get("items", [])
        return items[:max_repos] if isinstance(items, list) else [], False
    except json.JSONDecodeError:
        return [], False


def _score_repo_path(path: str) -> int:
    lower = path.lower()
    score = 0
    if lower.endswith(".m3u") or lower.endswith(".m3u8"):
        score += 30
    elif lower.endswith("registry.json"):
        score += 40
    elif lower.endswith(".json"):
        score += 20
    elif lower.endswith(".txt"):
        score += 10
    for kw in PREFERRED_KEYWORDS:
        if kw in lower:
            score += 6
    # Prefer shallow root-level or top-folder files
    score -= lower.count("/") * 3
    return score


def list_repo_candidate_files(
    full_name: str,
    branch: str,
    max_files: int,
    token: str | None,
    timeout: float = 10.0,
) -> list[str]:
    """Inspect a repo's git tree to return raw URLs of likely media catalog/playlist files."""
    encoded_branch = urllib.parse.quote(branch, safe="")
    url = f"https://api.github.com/repos/{full_name}/git/trees/{encoded_branch}?recursive=1"
    try:
        status, body, _ = _http_request(url, timeout=timeout, headers=_github_headers(token))
    except Exception:
        return []
    if status != 200 or not body:
        return []

    try:
        tree = json.loads(body).get("tree", [])
    except json.JSONDecodeError:
        return []

    candidates: list[str] = []
    for entry in tree:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        path = str(entry.get("path", ""))
        lower = path.lower()
        if not lower.endswith(MEDIA_EXTENSIONS):
            continue
        if any(part in lower for part in IGNORED_PATH_PARTS):
            continue
        base = lower.rsplit("/", 1)[-1]
        if base in IGNORED_FILE_NAMES or base.startswith("readme"):
            continue
        candidates.append(path)

    candidates.sort(key=_score_repo_path, reverse=True)
    raw_urls = []
    for path in candidates[:max_files]:
        encoded_path = urllib.parse.quote(path, safe="/")
        raw_urls.append(f"https://raw.githubusercontent.com/{full_name}/{branch}/{encoded_path}")
    return raw_urls


def probe_sample_streams(stream_urls: list[str], timeout: float) -> tuple[bool, int]:
    """Probe up to 3 sample stream URLs; return (ok, best_latency_ms)."""
    unique: list[str] = []
    for u in stream_urls:
        if u and u.startswith(("http://", "https://")) and u not in unique:
            unique.append(u)
            if len(unique) >= 3:
                break
    if not unique:
        return False, 0

    best_latency: int | None = None
    for url in unique:
        try:
            status, _, latency = _http_request(url, method="HEAD", timeout=min(timeout, 3.5))
            if 200 <= status < 400:
                best_latency = latency if best_latency is None else min(best_latency, latency)
                return True, best_latency
            if status in (400, 403, 405):
                g_status, _, g_latency = _http_request(
                    url,
                    method="GET",
                    timeout=min(timeout, 3.5),
                    headers={"Range": "bytes=0-1"},
                    max_bytes=16,
                )
                if 200 <= g_status < 400:
                    best_latency = g_latency if best_latency is None else min(best_latency, g_latency)
                    return True, best_latency
        except Exception:
            continue
    return False, 0


def _friendly_name(url: str, fallback: str) -> str:
    parsed = urllib.parse.urlparse(url)
    last = [p for p in parsed.path.split("/") if p]
    if last:
        return f"{parsed.netloc}/{last[-1]}"
    return parsed.netloc or fallback


def _stable_id(prefix: str, url: str) -> str:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{digest}"


def _extract_vod_streams(vod_list: list[Any]) -> tuple[int, list[str]]:
    item_count = 0
    sample_streams: list[str] = []
    for raw in vod_list:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("vod_name", "")).strip()
        play_url = str(raw.get("vod_play_url", "")).strip()
        if not title or not play_url:
            continue
        found_any = False
        for group in play_url.split("$$$"):
            for entry in group.split("#"):
                entry = entry.strip()
                if not entry:
                    continue
                url = entry.split("$", 1)[1].strip() if "$" in entry else entry
                if url.startswith(("http://", "https://")):
                    found_any = True
                    if len(sample_streams) < 5:
                        sample_streams.append(url)
        if found_any:
            item_count += 1
    return item_count, sample_streams


def _extract_motv_items_streams(items: list[Any]) -> tuple[int, list[str]]:
    item_count = 0
    sample_streams: list[str] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        streams = raw.get("streams")
        if not isinstance(streams, list):
            continue
        found_any = False
        for st in streams:
            if isinstance(st, dict):
                su = str(st.get("url", "")).strip()
                if su.startswith(("http://", "https://")):
                    found_any = True
                    if len(sample_streams) < 5:
                        sample_streams.append(su)
        if found_any:
            item_count += 1
    return item_count, sample_streams


def _extract_playlist_streams(body: str) -> tuple[int, list[str]]:
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    item_count = 0
    sample_streams: list[str] = []

    if "#EXTINF:" in body:
        pending = False
        for ln in lines:
            if ln.startswith("#EXTINF:"):
                pending = True
            elif ln.startswith("#"):
                continue
            elif pending and ln.startswith(("http://", "https://")):
                item_count += 1
                if len(sample_streams) < 5:
                    sample_streams.append(ln)
                pending = False
        return item_count, sample_streams

    for ln in lines:
        if ln.startswith(("#", "//")) or ln.endswith(",#genre#"):
            continue
        if "," not in ln:
            continue
        _, url = ln.split(",", 1)
        url = url.strip()
        if url.startswith(("http://", "https://")):
            item_count += 1
            if len(sample_streams) < 5:
                sample_streams.append(url)
    return item_count, sample_streams


def _resolve_relative_url(base_url: str, raw: str) -> str:
    t = raw.strip()
    if not t:
        return ""
    if t.startswith(("http://", "https://")):
        return normalize_repo_raw_url(t)
    if t.startswith(("csp_", "clan://")) or ".jar" in t.lower():
        return ""
    resolved = urllib.parse.urljoin(base_url, t)
    if resolved.startswith(("http://", "https://")):
        return normalize_repo_raw_url(resolved)
    return ""


def _append_ac_detail(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    query["ac"] = ["detail"]
    new_query = urllib.parse.urlencode(query, doseq=True)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def verify_candidate_url(
    url: str,
    timeout: float = 6.0,
    depth: int = 0,
    preferred_name: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Validate a candidate source/repo URL. Returns (verified_source_entries, reason)."""
    clean_url = normalize_repo_raw_url(url)
    if clean_url.lower().endswith(".jar"):
        return [], "Skipped .jar bytecode file"

    try:
        status, body, fetch_latency = _http_request(clean_url, timeout=timeout)
    except Exception as e:
        return [], f"Network error: {e}"

    if status != 200:
        return [], f"HTTP {status}"

    body = body.strip()
    if not body:
        return [], "Empty response"

    head_lower = body[:250].lower()
    if "<!doctype html" in head_lower or head_lower.startswith("<html"):
        return [], "HTML webpage (not JSON/M3U/TXT)"

    # 1. JSON FIRST (including .txt renamed from JSON with optional comments)
    cleaned = strip_json_comments(body)
    if cleaned.startswith("{") or cleaned.startswith("["):
        try:
            decoded = json.loads(cleaned)
        except json.JSONDecodeError:
            return [], "Malformed JSON"

        if not isinstance(decoded, dict):
            return [], "Unsupported JSON root type"

        # 1a. MoTv registry.json / Multi-Repo / Single-Repo config
        has_repo_keys = any(
            k in decoded for k in ("sources", "storeHouse", "urls", "sites", "lives")
        )
        if has_repo_keys:
            if depth > 1:
                return [], "Repo nesting depth limit reached"

            child_urls: list[tuple[str, str | None]] = []
            # MoTv `sources`
            for src in decoded.get("sources") or []:
                if isinstance(src, dict):
                    su = _resolve_relative_url(clean_url, str(src.get("url", "")))
                    if su:
                        child_urls.append((su, str(src.get("name", "")).strip() or None))

            # Multi-Repo `storeHouse` / `urls` (capped at 4 sub-repos)
            sub_repos: list[tuple[str, str | None]] = []
            for entry in decoded.get("storeHouse") or []:
                if isinstance(entry, dict):
                    su = _resolve_relative_url(clean_url, str(entry.get("sourceUrl", "")))
                    if su:
                        sub_repos.append((su, str(entry.get("sourceName", "")).strip() or None))
            for entry in decoded.get("urls") or []:
                if isinstance(entry, dict):
                    su = _resolve_relative_url(clean_url, str(entry.get("url", "")))
                    if su:
                        sub_repos.append((su, str(entry.get("name", "")).strip() or None))
            child_urls.extend(sub_repos[:4])

            # Single-Repo `sites` (skip type == 3 and .jar spiders for security)
            sites = decoded.get("sites") or []
            lives = decoded.get("lives") or []
            skipped_jar = 0
            single_added = 0
            for site in sites:
                if single_added >= 6:
                    break
                if not isinstance(site, dict):
                    continue
                site_type = site.get("type")
                raw_api = str(site.get("api", "")).strip()
                jar = str(site.get("jar", "")).strip()
                if site_type == 3 or jar or ".jar" in raw_api.lower():
                    skipped_jar += 1
                    continue
                if site_type not in (None, 0, 1, 4):
                    continue
                api = _resolve_relative_url(clean_url, raw_api)
                if api:
                    child_urls.append((api, str(site.get("name", "")).strip() or None))
                    single_added += 1

            # Single-Repo `lives`
            for live in lives:
                if single_added >= 6:
                    break
                if not isinstance(live, dict):
                    continue
                live_type = live.get("type")
                base_name = str(live.get("name", "")).strip() or None
                urls_to_add: list[str] = []
                direct = _resolve_relative_url(clean_url, str(live.get("url", "")))
                if direct:
                    urls_to_add.append(direct)
                for ch in live.get("channels") or []:
                    if isinstance(ch, dict):
                        for cu in ch.get("urls") or []:
                            resolved = _resolve_relative_url(clean_url, str(cu))
                            if resolved:
                                urls_to_add.append(resolved)
                for lu in urls_to_add:
                    if single_added >= 6:
                        break
                    ll = lu.lower()
                    if ll.endswith((".m3u", ".m3u8", ".txt")) or live_type in (None, 0):
                        child_urls.append((lu, base_name))
                        single_added += 1

            if not child_urls and skipped_jar > 0:
                return [], "Only .jar spiders (skipped for security)"

            verified: list[dict[str, Any]] = []
            for cu, cname in child_urls:
                if cu == clean_url:
                    continue
                sub_verified, _ = verify_candidate_url(
                    cu, timeout=timeout, depth=depth + 1, preferred_name=cname
                )
                verified.extend(sub_verified)
            if verified:
                return verified, f"Working ({len(verified)} source(s) from repo)"
            return [], "No working streams found in repo"

        # 1b. Direct MoTv `items` JSON catalog
        if isinstance(decoded.get("items"), list):
            count, samples = _extract_motv_items_streams(decoded["items"])
            if count == 0:
                return [], "Catalog returned zero playable items"
            ok, stream_latency = probe_sample_streams(samples, timeout=timeout)
            if not ok:
                return [], "Sample stream probe failed"
            name = preferred_name or str(decoded.get("name", "")).strip() or _friendly_name(clean_url, "JSON Catalog")
            return [
                {
                    "id": _stable_id("json", clean_url),
                    "name": name,
                    "type": "json_catalog",
                    "url": clean_url,
                    "latencyMs": stream_latency or fetch_latency,
                    "itemCount": count,
                }
            ], f"Working ({count} items, {stream_latency or fetch_latency}ms)"

        # 1c. Direct VOD/CMS `list` JSON catalog (auto-retry with ?ac=detail if needed)
        if isinstance(decoded.get("list"), list):
            count, samples = _extract_vod_streams(decoded["list"])
            if count == 0 and decoded["list"] and "ac=detail" not in clean_url.lower():
                try:
                    d_url = _append_ac_detail(clean_url)
                    d_status, d_body, d_latency = _http_request(d_url, timeout=timeout)
                    if d_status == 200 and d_body:
                        d_decoded = json.loads(strip_json_comments(d_body))
                        if isinstance(d_decoded, dict) and isinstance(d_decoded.get("list"), list):
                            count, samples = _extract_vod_streams(d_decoded["list"])
                            fetch_latency = d_latency
                except Exception:
                    pass
            if count == 0:
                return [], "VOD catalog returned zero playable items"
            ok, stream_latency = probe_sample_streams(samples, timeout=timeout)
            if not ok:
                return [], "Sample stream probe failed"
            name = preferred_name or str(decoded.get("name", "")).strip() or _friendly_name(clean_url, "VOD Catalog")
            return [
                {
                    "id": _stable_id("vod", clean_url),
                    "name": name,
                    "type": "json_catalog",
                    "url": clean_url,
                    "latencyMs": stream_latency or fetch_latency,
                    "itemCount": count,
                }
            ], f"Working ({count} VOD items, {stream_latency or fetch_latency}ms)"

        return [], "Unrecognized JSON schema"

    # 2. Plain-text M3U / M3U8 / #genre# live playlist
    if (
        "#EXTM3U" in body
        or "#EXTINF:" in body
        or ",#genre#" in body
        or _TXT_STREAM_RE.search(body)
    ):
        count, samples = _extract_playlist_streams(body)
        if count == 0:
            return [], "Playlist contained zero entries"
        ok, stream_latency = probe_sample_streams(samples, timeout=timeout)
        if not ok:
            return [], "Sample stream probe failed"
        name = preferred_name or _friendly_name(clean_url, "Live Playlist")
        return [
            {
                "id": _stable_id("m3u", clean_url),
                "name": name,
                "type": "m3u_playlist",
                "url": clean_url,
                "latencyMs": stream_latency or fetch_latency,
                "itemCount": count,
            }
        ], f"Working ({count} channels, {stream_latency or fetch_latency}ms)"

    return [], "Unrecognized format"


def _load_previous_versions(output_path: Path) -> dict[str, tuple[str, int]]:
    if not output_path.exists():
        return {}
    try:
        data = json.loads(output_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, tuple[str, int]] = {}
    for src in data.get("sources") or []:
        if isinstance(src, dict) and src.get("id"):
            out[str(src["id"])] = (str(src.get("url", "")), int(src.get("version", 1)))
    return out


def _render_report(
    now_iso: str,
    total_candidates: int,
    working_entries: list[dict[str, Any]],
    logs: list[tuple[str, bool, str]],
    rate_limited: bool,
    source_counts: dict[str, int] | None = None,
) -> str:
    lines = [
        "# MoTv Registry Scan Report",
        "",
        f"- **Updated:** `{now_iso}`",
        f"- **Candidates Checked:** {total_candidates}",
        f"- **Working Sources Published:** {len(working_entries)}",
        f"- **Discarded:** {sum(1 for _, ok, _ in logs if not ok)}",
    ]
    if source_counts:
        breakdown = ", ".join(f"{k}: {v}" for k, v in source_counts.items())
        lines.append(f"- **Discovery Breakdown:** {breakdown}")
    if rate_limited:
        lines.append("- **Warning:** GitHub Search API returned HTTP 403 (rate-limited).")
    lines.extend(["", "## Working Sources", ""])
    if working_entries:
        lines.append("| Name | Type | Latency | Items | URL |")
        lines.append("| --- | --- | --- | --- | --- |")
        for s in working_entries:
            lines.append(
                f"| {s['name']} | `{s['type']}` | {s['latencyMs']}ms | {s['itemCount']} | {s['url']} |"
            )
    else:
        lines.append("_No working sources verified in this run._")

    discarded = [(u, r) for u, ok, r in logs if not ok][:50]
    if discarded:
        lines.extend(["", "## Sample Discarded Candidates (up to 50)", "", "| Reason | URL |", "| --- | --- |"])
        for u, r in discarded:
            lines.append(f"| {r} | {u} |")
    return "\n".join(lines) + "\n"


def run_update(
    config_path: Path,
    output_path: Path,
    report_path: Path,
    *,
    dry_run: bool = False,
    token: str | None = None,
) -> dict[str, Any]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    now_iso = utc_now_iso()
    max_age_days = int(config.get("maxAgeDays", 30))
    max_repos = int(config.get("maxReposPerQuery", 15))
    max_files = int(config.get("maxFilesPerRepo", 5))
    max_per_repo = int(config.get("maxSourcesPerRepo", 3))
    max_total = int(config.get("maxTotalSources", 40))
    timeout = float(config.get("timeoutSeconds", 6))
    since_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max_age_days)).strftime("%Y-%m-%d")

    candidate_urls: list[str] = []
    seen_urls: set[str] = set()
    discovery_counts = {
        "Seeds": 0,
        "GitHub repos": 0,
        "GitHub threads": 0,
        "GitLab projects": 0,
    }

    def add_candidate(u: str, bucket: str) -> None:
        cu = normalize_repo_raw_url(u)
        if cu.startswith(("http://", "https://")) and cu not in seen_urls:
            seen_urls.add(cu)
            candidate_urls.append(cu)
            discovery_counts[bucket] = discovery_counts.get(bucket, 0) + 1

    for seed in config.get("seedUrls") or []:
        if isinstance(seed, str) and seed.strip():
            add_candidate(seed, "Seeds")

    rate_limited = False
    seen_repos: set[str] = set()
    queries = [str(q).strip() for q in (config.get("searchQueries") or []) if str(q).strip()]
    for query in queries:
        if rate_limited:
            break
        repos, limited = github_search_repos(query, since_iso, max_repos, token)
        if limited:
            rate_limited = True
        for repo in repos:
            full_name = str(repo.get("full_name", "")).strip()
            branch = str(repo.get("default_branch", "")).strip() or "main"
            if not full_name or full_name in seen_repos:
                continue
            seen_repos.add(full_name)
            for file_url in list_repo_candidate_files(full_name, branch, max_files, token):
                add_candidate(file_url, "GitHub repos")

    issue_queries = [
        str(q).strip() for q in (config.get("githubIssueQueries") or []) if str(q).strip()
    ]
    for iq in issue_queries:
        if rate_limited:
            break
        found_urls, limited = github_search_issue_urls(iq, since_iso, max_repos, token)
        if limited:
            rate_limited = True
        for found_url in found_urls:
            add_candidate(found_url, "GitHub threads")

    seen_gl_projects: set[int] = set()
    gl_queries = [
        str(q).strip() for q in (config.get("gitlabSearchQueries") or []) if str(q).strip()
    ]
    for gq in gl_queries:
        projects = gitlab_search_projects(gq, since_iso, max_repos)
        for proj in projects:
            pid = proj.get("id")
            ns = str(proj.get("path_with_namespace", "")).strip()
            branch = str(proj.get("default_branch", "")).strip() or "main"
            if not isinstance(pid, int) or not ns or pid in seen_gl_projects:
                continue
            seen_gl_projects.add(pid)
            for file_url in gitlab_list_project_files(pid, ns, branch, max_files):
                add_candidate(file_url, "GitLab projects")

    logs: list[tuple[str, bool, str]] = []
    verified_by_url: dict[str, dict[str, Any]] = {}

    if candidate_urls:
        workers = min(12, len(candidate_urls))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(verify_candidate_url, url, timeout): url
                for url in candidate_urls
            }
            for fut in concurrent.futures.as_completed(future_map):
                url = future_map[fut]
                try:
                    entries, reason = fut.result()
                except Exception as e:
                    logs.append((url, False, f"Error: {e}"))
                    continue
                if entries:
                    logs.append((url, True, reason))
                    for entry in entries:
                        prev = verified_by_url.get(entry["url"])
                        if prev is None or entry["latencyMs"] < prev["latencyMs"]:
                            verified_by_url[entry["url"]] = entry
                else:
                    logs.append((url, False, reason))

    previous = _load_previous_versions(output_path)
    sorted_entries = apply_diversity_cap(
        list(verified_by_url.values()),
        max_per_repo=max_per_repo,
        max_total=max_total,
    )

    sources_out: list[dict[str, Any]] = []
    for entry in sorted_entries:
        sid = entry["id"]
        prev_info = previous.get(sid)
        if prev_info and prev_info[0] != entry["url"]:
            version = prev_info[1] + 1
        elif prev_info:
            version = prev_info[1]
        else:
            version = 1
        sources_out.append(
            {
                "id": sid,
                "name": entry["name"],
                "type": entry["type"],
                "version": version,
                "updatedAt": now_iso,
                "url": entry["url"],
            }
        )

    registry = {
        "registryId": config.get("registryId", "motv-auto-registry"),
        "name": config.get("registryName", "MoTv Auto-Updated Registry"),
        "updatedAt": now_iso,
        "mirrors": [],
        "linkedRegistries": [],
        "sources": sources_out,
    }

    report = _render_report(
        now_iso,
        len(candidate_urls),
        sorted_entries,
        logs,
        rate_limited,
        source_counts=discovery_counts,
    )
    if not dry_run:
        output_path.write_text(json.dumps(registry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        report_path.write_text(report, encoding="utf-8")
    return registry


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-update a MoTv-compatible registry.json")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--output", default="registry.json", help="Output registry.json path")
    parser.add_argument("--report", default="scan_report.md", help="Output scan_report.md path")
    parser.add_argument("--dry-run", action="store_true", help="Do not write output files")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or None
    registry = run_update(
        Path(args.config),
        Path(args.output),
        Path(args.report),
        dry_run=args.dry_run,
        token=token,
    )
    print(f"Verified {len(registry['sources'])} working source(s).")
    if args.dry_run:
        print(json.dumps(registry, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
