#!/usr/bin/env python3
"""
Azur Promilia 3P DPS Simulator — Automated Combat Log Syncer (https://azur.analytics.moe/)

Uses the verified combat-log endpoint:
  https://azur.analytics.moe/api/run-log?id=<run_id>   (e.g. run_1796282163045_563f49c3)

How it works:
  1. Discovers run IDs (`run_<digits>_<hex>`) from https://azur.analytics.moe/ API endpoints,
     HTML/SSR payloads, and first-party JS bundles (including 1-hop chunk imports).
  2. Also reads any explicit URLs or run IDs from `logs/urls.txt` or `--url`.
  3. Downloads each missing combat log via `/api/run-log?id=<run_id>` into `logs/`.
  4. Optionally runs `scripts/build_rankings.py` to refresh `rankings_db.json` & `rankings_detail/`.

Zero external dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE = "https://azur.analytics.moe"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

RUN_ID_RE = re.compile(r"\brun_\d{10,16}_[a-fA-F0-9]{6,16}\b")


def http_get(url: str, timeout: int = 25, accept: str = "*/*") -> tuple[bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": accept,
            "Accept-Encoding": "gzip, identity",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": DEFAULT_BASE + "/",
            "Origin": DEFAULT_BASE,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip" or data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except Exception:
                pass
        return data, resp.headers.get("Content-Type", "")


def http_get_json(url: str, timeout: int = 25) -> tuple[Any | None, int | None]:
    try:
        raw, _ = http_get(url, timeout=timeout, accept="application/json,text/plain,*/*")
        return json.loads(raw.decode("utf-8")), 200
    except urllib.error.HTTPError as e:
        return None, e.code
    except Exception:
        return None, None


def unwrap_combat_log(obj: Any) -> dict[str, Any] | None:
    """Validate and unwrap a combat log JSON even if nested under `data`/`log`/`combatLog`."""
    if not isinstance(obj, dict):
        return None
    tables = obj.get("tables")
    if isinstance(tables, dict) and "runs" in tables and ("party_builds" in tables or "hits" in tables):
        return obj
    for key in ("log", "combatLog", "combat_log", "data", "payload", "result", "run"):
        sub = obj.get(key)
        if isinstance(sub, dict):
            unwrapped = unwrap_combat_log(sub)
            if unwrapped is not None:
                return unwrapped
    return None


def safe_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:64] or "run"


def extract_run_id_from_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    for qk in ("id", "run_id", "runId", "log_id"):
        vals = qs.get(qk)
        if vals and vals[0].strip():
            return vals[0].strip()
    m = RUN_ID_RE.search(url)
    if m:
        return m.group(0)
    m2 = re.search(r"/(?:runs?|logs?|combat|run-log)/([a-zA-Z0-9_-]{6,64})", parsed.path)
    if m2:
        return m2.group(1)
    return None


def extract_ids_and_urls_from_text(text: str, base_url: str) -> tuple[set[str], set[str]]:
    direct_urls: set[str] = set()
    run_ids: set[str] = set()
    for m in RUN_ID_RE.finditer(text):
        run_ids.add(m.group(0))
    for m in re.finditer(r'["\']([^"\']*(?:/api/run-log\?id=|combat-log)[^"\']*)["\']', text, re.I):
        u = m.group(1).strip()
        if "${" not in u and "{" not in u:
            direct_urls.add(urllib.parse.urljoin(base_url + "/", u))
    return direct_urls, run_ids


def extract_ids_and_urls_from_obj(obj: Any, base_url: str) -> tuple[set[str], set[str]]:
    """Extract direct combat-log URLs and run IDs from dicts, lists, and table-formatted JSON."""
    direct_urls: set[str] = set()
    run_ids: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, str):
            sv = node.strip()
            for m in RUN_ID_RE.finditer(sv):
                run_ids.add(m.group(0))
            if "/api/run-log?id=" in sv or "combat-log" in sv:
                if "${" not in sv and "{" not in sv:
                    direct_urls.add(urllib.parse.urljoin(base_url + "/", sv))
            return
        if isinstance(node, dict):
            # Support SQLite/table style: {"columns": [...], "rows": [[...], ...]}
            cols = node.get("columns")
            rows = node.get("rows")
            if isinstance(cols, list) and isinstance(rows, list):
                id_idxs = [
                    i for i, c in enumerate(cols)
                    if str(c).lower() in ("id", "run_id", "runid", "log_id", "slug", "uuid")
                ]
                for r in rows:
                    if isinstance(r, list):
                        for i in id_idxs:
                            if i < len(r) and isinstance(r[i], str):
                                sv = r[i].strip()
                                if re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", sv):
                                    run_ids.add(sv)
                        for cell in r:
                            if isinstance(cell, str):
                                for m in RUN_ID_RE.finditer(cell):
                                    run_ids.add(m.group(0))
                return

            for k, v in node.items():
                lk = str(k).lower()
                if isinstance(v, str):
                    sv = v.strip()
                    for m in RUN_ID_RE.finditer(sv):
                        run_ids.add(m.group(0))
                    if "/api/run-log?id=" in sv or "combat-log" in sv or (
                        sv.endswith(".json") and any(w in lk for w in ("log", "url", "file", "path"))
                    ):
                        if "${" not in sv and "{" not in sv:
                            direct_urls.add(urllib.parse.urljoin(base_url + "/", sv))
                    elif lk in ("run_id", "runid", "log_id") and re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", sv):
                        run_ids.add(sv)
                    elif lk == "id" and sv.startswith("run_") and re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", sv):
                        run_ids.add(sv)
                else:
                    walk(v)
        elif isinstance(node, list):
            for it in node:
                walk(it)

    walk(obj)
    return direct_urls, run_ids


def discover_site_endpoints(base_url: str) -> tuple[set[str], set[str], list[str]]:
    """
    Inspect https://azur.analytics.moe/ pages, JS bundles, and JSON APIs to discover run IDs.
    """
    list_endpoints: set[str] = {
        f"{base_url}/api/runs",
        f"{base_url}/api/runs?limit=200",
        f"{base_url}/api/run-list",
        f"{base_url}/api/rankings",
        f"{base_url}/api/leaderboard",
        f"{base_url}/api/records",
        f"{base_url}/api/teams",
        f"{base_url}/api/parties",
        f"{base_url}/api/summary",
        f"{base_url}/api/stats",
        f"{base_url}/api/logs",
        f"{base_url}/api/combat-logs",
        f"{base_url}/api/analytics",
        f"{base_url}/data/runs.json",
        f"{base_url}/data/rankings.json",
        f"{base_url}/data/leaderboard.json",
        f"{base_url}/runs.json",
        f"{base_url}/rankings.json",
    }
    log_templates: list[str] = [
        f"{base_url}/api/run-log?id={{id}}",
        f"{base_url}/api/runs/{{id}}/combat-log",
        f"{base_url}/api/runs/{{id}}/log",
        f"{base_url}/api/runs/{{id}}",
    ]
    direct_urls: set[str] = set()
    run_ids: set[str] = set()

    pages_to_probe = [
        base_url,
        f"{base_url}/leaderboard",
        f"{base_url}/rankings",
        f"{base_url}/runs",
        f"{base_url}/teams",
    ]
    js_queue: list[str] = []
    js_seen: set[str] = set()
    host = urllib.parse.urlparse(base_url).netloc

    def enqueue_js(raw_ref: str, parent_url: str) -> None:
        full = urllib.parse.urljoin(parent_url, raw_ref)
        if urllib.parse.urlparse(full).netloc != host:
            return
        if full not in js_seen:
            js_seen.add(full)
            js_queue.append(full)

    for page in pages_to_probe:
        try:
            body, ctype = http_get(page, timeout=20, accept="text/html,*/*")
            if "text/html" not in ctype.lower() and b"<html" not in body[:600].lower():
                continue
            text = body.decode("utf-8", errors="ignore")
        except Exception:
            continue

        du, rids = extract_ids_and_urls_from_text(text, base_url)
        direct_urls.update(du)
        run_ids.update(rids)

        # Discover script & modulepreload bundles
        for m in re.finditer(r'<(?:script|link)[^>]+(?:src|href)=["\']([^"\']+\.(?:m?js)(?:\?[^"\']*)?)["\']', text, re.I):
            enqueue_js(m.group(1), page)

        # Discover Next.js __NEXT_DATA__ or inline JSON blobs
        m_nd = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
        if m_nd:
            try:
                nd = json.loads(m_nd.group(1))
                du2, rids2 = extract_ids_and_urls_from_obj(nd, base_url)
                direct_urls.update(du2)
                run_ids.update(rids2)
            except Exception:
                pass

    # Inspect up to 25 first-party JS bundles (including 1-hop dynamic chunk imports)
    discovered_api_paths: set[str] = set()
    idx = 0
    while idx < len(js_queue) and idx < 25:
        jsu = js_queue[idx]
        idx += 1
        try:
            raw_js, _ = http_get(jsu, timeout=20)
            js_txt = raw_js.decode("utf-8", errors="ignore")
        except Exception:
            continue

        # Follow dynamic Vite/Next chunk references inside main bundle
        for m in re.finditer(r'["\']((?:\./|/)?(?:assets|_next/static/chunks)/[a-zA-Z0-9_./-]+\.m?js)["\']', js_txt):
            enqueue_js(m.group(1), jsu)

        # Extract any `/api/...` paths mentioned in frontend bundles
        for m in re.finditer(r'["\'`](/api/[a-zA-Z0-9_./-]+(?:\?[a-zA-Z0-9_=&%-]*)?)["\'`]', js_txt):
            ep = m.group(1)
            discovered_api_paths.add(ep)
            low = ep.lower()
            if any(skip in low for skip in ("run-log", "upload", "auth", "login", "logout", "delete", "icon", "img")):
                continue
            list_endpoints.add(urllib.parse.urljoin(base_url + "/", ep))

        # Extract `/data/*.json` paths
        for m in re.finditer(r'["\'](/[a-zA-Z0-9_./-]+\.json)["\']', js_txt):
            jp = m.group(1)
            if not any(skip in jp.lower() for skip in ("manifest", "package", "tsconfig")):
                list_endpoints.add(urllib.parse.urljoin(base_url + "/", jp))

        # Extract template URLs like `/api/run-log?id=${...}`
        for m in re.finditer(r'`(/api/[a-zA-Z0-9_./?&=-]*\$\{[^}]+\}[a-zA-Z0-9_./?&=-]*)`', js_txt):
            tpl = re.sub(r'\$\{[^}]+\}', '{id}', m.group(1))
            if any(k in tpl.lower() for k in ("run-log", "run", "log", "combat")):
                full_tpl = urllib.parse.urljoin(base_url + "/", tpl)
                if full_tpl not in log_templates:
                    log_templates.append(full_tpl)

    if discovered_api_paths:
        print(f"[JS] 번들에서 발견된 API 경로 ({len(discovered_api_paths)}개): {', '.join(sorted(discovered_api_paths)[:20])}")

    # Query discovered list endpoints
    for ep in sorted(list_endpoints):
        data, status = http_get_json(ep, timeout=18)
        if data is None:
            continue
        if unwrap_combat_log(data) is not None:
            direct_urls.add(ep)
            continue
        du, rids = extract_ids_and_urls_from_obj(data, base_url)
        if du or rids:
            print(f"[API {status}] {ep} -> 직접 링크 {len(du)}개, 런 ID {len(rids)}개 발견")
        direct_urls.update(du)
        run_ids.update(rids)

    return direct_urls, run_ids, log_templates


def load_manual_urls(urls_file: Path, cli_urls: list[str]) -> list[str]:
    urls: list[str] = []
    if urls_file.exists():
        for line in urls_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    urls.extend(u.strip() for u in cli_urls if u.strip())
    return urls


def resolve_manual_entry(entry: str, base_url: str, log_templates: list[str]) -> tuple[list[str], str]:
    """Turn a full `/api/run-log?id=...` URL, page URL, or bare `run_...` ID into candidate URLs + unique slug."""
    if entry.startswith("http"):
        rid = extract_run_id_from_url(entry)
        if "/api/" in entry or entry.endswith(".json") or "combat-log" in entry or "run-log" in entry:
            slug = safe_slug(rid) if rid else safe_slug(hashlib.sha1(entry.encode("utf-8")).hexdigest()[:12])
            return [entry], slug
        if rid:
            return [t.format(id=urllib.parse.quote(rid, safe="")) for t in log_templates], safe_slug(rid)
        return [entry], safe_slug(hashlib.sha1(entry.encode("utf-8")).hexdigest()[:12])
    rid = entry.strip()
    return [t.format(id=urllib.parse.quote(rid, safe="")) for t in log_templates], safe_slug(rid)


def save_combat_log(doc: dict[str, Any], out_dir: Path, hint_slug: str) -> tuple[Path, bool]:
    runs = (doc.get("tables") or {}).get("runs") or {}
    cols = runs.get("columns") or []
    rows = runs.get("rows") or []
    run_map = dict(zip(cols, rows[0])) if (cols and rows) else {}

    # Always prefer explicit `run_<ts>_<hex>` slug so numeric SQLite IDs (`1`) never overwrite each other
    if RUN_ID_RE.fullmatch(hint_slug):
        uid = hint_slug
    else:
        raw_uid = str(run_map.get("run_id") or run_map.get("id") or "").strip()
        if RUN_ID_RE.fullmatch(raw_uid):
            uid = raw_uid
        elif hint_slug and hint_slug not in ("run", "run-log", "log"):
            uid = hint_slug
        else:
            clock_ms = str(run_map.get("clock_ms") or "")
            score = str(run_map.get("score") or "")
            digest = hashlib.sha1(f"{clock_ms}:{score}:{raw_uid}".encode("utf-8")).hexdigest()[:10]
            uid = f"run_{digest}"

    fname = f"{safe_slug(uid)}_combat-log.json"
    out_p = out_dir / fname
    if out_p.exists() and out_p.stat().st_size > 1000:
        return out_p, False
    out_dir.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return out_p, True


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync combat logs from https://azur.analytics.moe/ into logs/")
    parser.add_argument("--base-url", default=DEFAULT_BASE, help="Target analytics site base URL")
    parser.add_argument("--logs-dir", type=Path, default=ROOT / "logs", help="Destination directory for combat logs")
    parser.add_argument("--urls-file", type=Path, default=ROOT / "logs" / "urls.txt", help="Optional newline list of run/JSON URLs or run IDs")
    parser.add_argument("--url", action="append", default=[], help="Explicit combat-log URL or run ID (repeatable)")
    parser.add_argument("--limit", type=int, default=80, help="Max new logs to download per run")
    parser.add_argument("--delay", type=float, default=0.25, help="Delay between requests (seconds)")
    parser.add_argument("--no-build", action="store_true", help="Skip running scripts/build_rankings.py after sync")
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    args.logs_dir.mkdir(parents=True, exist_ok=True)

    print(f"전투 로그 수집 시작: {base_url}")
    direct_urls, run_ids, log_templates = discover_site_endpoints(base_url)

    manual_entries = load_manual_urls(args.urls_file, args.url)
    candidate_jobs: list[tuple[str, list[str]]] = []
    seen_slugs: set[str] = set()

    for ent in manual_entries:
        c_urls, slug = resolve_manual_entry(ent, base_url, log_templates)
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            candidate_jobs.append((slug, c_urls))

    for du in sorted(direct_urls):
        rid = extract_run_id_from_url(du)
        slug = safe_slug(rid) if rid else safe_slug(Path(urllib.parse.urlparse(du).path).stem.replace("_combat-log", ""))
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            candidate_jobs.append((slug, [du]))

    for rid in sorted(run_ids, reverse=True):
        slug = safe_slug(rid)
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            candidate_jobs.append((slug, [t.format(id=urllib.parse.quote(rid, safe="")) for t in log_templates]))

    print(f"발견된 후보 런/로그: {len(candidate_jobs)}건 (수동 {len(manual_entries)} · 자동 링크 {len(direct_urls)} · 런 ID {len(run_ids)})")

    downloaded = 0
    skipped = 0
    failed = 0
    working_template: str | None = f"{base_url}/api/run-log?id={{id}}"

    for slug, urls in candidate_jobs:
        if downloaded >= args.limit:
            break
        expected_path = args.logs_dir / f"{slug}_combat-log.json"
        if expected_path.exists() and expected_path.stat().st_size > 1000:
            skipped += 1
            continue

        ordered_urls = list(urls)
        if working_template and slug in run_ids:
            pref = working_template.format(id=urllib.parse.quote(slug, safe=""))
            ordered_urls = [pref] + [u for u in ordered_urls if u != pref]

        got_doc = None
        got_url = None
        last_status = None
        for u in ordered_urls:
            raw_obj, status = http_get_json(u, timeout=25)
            last_status = status
            doc = unwrap_combat_log(raw_obj)
            if doc is not None:
                got_doc = doc
                got_url = u
                for tpl in log_templates:
                    if tpl.format(id=urllib.parse.quote(slug, safe="")) == u:
                        working_template = tpl
                        break
                break

        if got_doc:
            out_p, is_new = save_combat_log(got_doc, args.logs_dir, slug)
            if is_new:
                downloaded += 1
                print(f"  [NEW] {out_p.name} ({out_p.stat().st_size:,} B) <- {got_url}")
            else:
                skipped += 1
        else:
            failed += 1
            print(f"  [MISS] {slug} (마지막 HTTP {last_status})")
        if args.delay > 0:
            time.sleep(args.delay)

    print(f"\n로그 수집 완료: 신규 {downloaded}건 / 기존 스킵 {skipped}건 / 미수집 {failed}건")

    if not args.no_build:
        builder = ROOT / "scripts" / "build_rankings.py"
        if builder.exists():
            print("\nbuild_rankings.py 실행 중...")
            subprocess.run([sys.executable, str(builder)], check=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
