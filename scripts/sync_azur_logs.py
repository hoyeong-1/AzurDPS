#!/usr/bin/env python3
"""
Azur Promilia 3P DPS Simulator — Automated Combat Log Syncer (https://azur.analytics.moe/)

Automatically discovers and downloads combat-log JSON files from https://azur.analytics.moe/
(as well as any explicit URLs listed in `logs/urls.txt` or passed via `--url`),
saves validated combat logs into `logs/`, and runs `scripts/build_rankings.py`.

Zero external dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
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


def http_get(url: str, timeout: int = 25, accept: str = "*/*") -> tuple[bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": accept,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": DEFAULT_BASE + "/",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


def http_get_json(url: str, timeout: int = 25) -> Any | None:
    try:
        raw, _ = http_get(url, timeout=timeout, accept="application/json,text/plain,*/*")
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def is_valid_combat_log(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    tables = obj.get("tables")
    if not isinstance(tables, dict):
        return False
    return "runs" in tables and ("party_builds" in tables or "hits" in tables)


def safe_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:64] or "run"


def extract_ids_and_urls_from_obj(obj: Any, base_url: str) -> tuple[set[str], set[str]]:
    """Extract direct combat-log JSON URLs and run IDs from arbitrary JSON responses."""
    direct_urls: set[str] = set()
    run_ids: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                lk = str(k).lower()
                if isinstance(v, str):
                    sv = v.strip()
                    if "combat-log" in sv or (sv.endswith(".json") and ("log" in lk or "url" in lk or "file" in lk or "path" in lk)):
                        direct_urls.add(urllib.parse.urljoin(base_url + "/", sv))
                    elif lk in ("id", "run_id", "runid", "log_id", "slug", "uuid") and re.fullmatch(r"[a-zA-Z0-9_-]{6,64}", sv):
                        run_ids.add(sv)
                else:
                    walk(v)
        elif isinstance(node, list):
            for it in node:
                walk(it)

    walk(obj)
    return direct_urls, run_ids


def discover_site_endpoints(base_url: str) -> tuple[set[str], set[str], set[str]]:
    """
    Fetch site pages & JS bundles to discover:
      - list_endpoints: API/JSON endpoints listing runs/rankings
      - log_templates: URL templates containing {id} for downloading a run's combat log
      - direct_urls / run_ids already embedded in HTML/SSR JSON
    """
    list_endpoints: set[str] = {
        f"{base_url}/api/runs",
        f"{base_url}/api/rankings",
        f"{base_url}/api/leaderboard",
        f"{base_url}/api/logs",
        f"{base_url}/api/combat-logs",
        f"{base_url}/data/runs.json",
        f"{base_url}/data/rankings.json",
        f"{base_url}/data/leaderboard.json",
        f"{base_url}/runs.json",
        f"{base_url}/rankings.json",
    }
    log_templates: set[str] = {
        f"{base_url}/api/runs/{{id}}/combat-log",
        f"{base_url}/api/runs/{{id}}/log",
        f"{base_url}/api/runs/{{id}}/download",
        f"{base_url}/api/runs/{{id}}",
        f"{base_url}/api/logs/{{id}}",
        f"{base_url}/api/combat-logs/{{id}}",
        f"{base_url}/logs/{{id}}_combat-log.json",
        f"{base_url}/logs/{{id}}.json",
        f"{base_url}/data/logs/{{id}}_combat-log.json",
        f"{base_url}/data/logs/{{id}}.json",
    }
    direct_urls: set[str] = set()
    run_ids: set[str] = set()

    pages_to_probe = [base_url, f"{base_url}/leaderboard", f"{base_url}/rankings", f"{base_url}/runs"]
    js_urls: set[str] = set()

    for page in pages_to_probe:
        try:
            body, ctype = http_get(page, timeout=20, accept="text/html,*/*")
            if "text/html" not in ctype.lower() and b"<html" not in body[:500].lower():
                continue
            text = body.decode("utf-8", errors="ignore")
        except Exception:
            continue

        # Discover script bundles
        for m in re.finditer(r'<script[^>]+src=["\']([^"\']+\.js(?:\?[^"\']*)?)["\']', text, re.I):
            js_urls.add(urllib.parse.urljoin(base_url + "/", m.group(1)))

        # Discover Next.js __NEXT_DATA__ or inline JSON blobs
        m_nd = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
        if m_nd:
            try:
                nd = json.loads(m_nd.group(1))
                du, rids = extract_ids_and_urls_from_obj(nd, base_url)
                direct_urls.update(du)
                run_ids.update(rids)
            except Exception:
                pass

        # Discover run links in HTML: /runs/<id>, /log/<id>, *_combat-log.json
        for m in re.finditer(r'["\']([^"\']*combat-log[^"\']*\.json(?:\?[^"\']*)?)["\']', text, re.I):
            direct_urls.add(urllib.parse.urljoin(base_url + "/", m.group(1)))
        for m in re.finditer(r'href=["\']/(?:runs?|logs?|combat)/([a-zA-Z0-9_-]{6,64})["\']', text, re.I):
            run_ids.add(m.group(1))

    # Inspect up to 12 first-party JS bundles for API endpoints
    first_party_js = [u for u in sorted(js_urls) if base_url.split("//", 1)[-1].split("/")[0] in u][:12]
    for jsu in first_party_js:
        try:
            raw_js, _ = http_get(jsu, timeout=20)
            js_txt = raw_js.decode("utf-8", errors="ignore")
        except Exception:
            continue
        for m in re.finditer(r'["\'](/api/[a-zA-Z0-9_./-]+)["\']', js_txt):
            ep = m.group(1)
            if any(k in ep.lower() for k in ("run", "log", "rank", "leader", "combat", "parse")):
                list_endpoints.add(urllib.parse.urljoin(base_url + "/", ep))
        for m in re.finditer(r'["\'](/data/[a-zA-Z0-9_./-]+\.json)["\']', js_txt):
            list_endpoints.add(urllib.parse.urljoin(base_url + "/", m.group(1)))
        for m in re.finditer(r'`(/api/[a-zA-Z0-9_./-]*\$\{[^}]+\}[a-zA-Z0-9_./-]*)`', js_txt):
            tpl = re.sub(r'\$\{[^}]+\}', '{id}', m.group(1))
            if any(k in tpl.lower() for k in ("run", "log", "combat")):
                log_templates.add(urllib.parse.urljoin(base_url + "/", tpl))

    # Query discovered list endpoints
    for ep in sorted(list_endpoints):
        data = http_get_json(ep, timeout=18)
        if data is None:
            continue
        if is_valid_combat_log(data):
            direct_urls.add(ep)
            continue
        du, rids = extract_ids_and_urls_from_obj(data, base_url)
        if du or rids:
            print(f"[API] {ep} -> 직접 링크 {len(du)}개, 런 ID {len(rids)}개 발견")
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


def resolve_manual_entry(entry: str, base_url: str, log_templates: set[str]) -> tuple[list[str], str]:
    """Turn either a full JSON URL, a run page URL, or a bare run ID into candidate JSON URLs."""
    if entry.startswith("http"):
        if entry.endswith(".json") or "combat-log" in entry or "/api/" in entry:
            slug = safe_slug(Path(urllib.parse.urlparse(entry).path).stem)
            return [entry], slug
        m = re.search(r"/(?:runs?|logs?|combat)/([a-zA-Z0-9_-]{6,64})", entry)
        if m:
            rid = m.group(1)
            return [t.format(id=rid) for t in sorted(log_templates)], safe_slug(rid)
        return [entry], safe_slug(hashlib.sha1(entry.encode("utf-8")).hexdigest()[:10])
    rid = entry.strip()
    return [t.format(id=rid) for t in sorted(log_templates)], safe_slug(rid)


def save_combat_log(doc: dict[str, Any], out_dir: Path, hint_slug: str) -> tuple[Path, bool]:
    runs = (doc.get("tables") or {}).get("runs") or {}
    cols = runs.get("columns") or []
    rows = runs.get("rows") or []
    run_map = dict(zip(cols, rows[0])) if (cols and rows) else {}
    run_uid = str(run_map.get("run_id") or run_map.get("id") or hint_slug)
    fname = f"{safe_slug(run_uid)}_combat-log.json"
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
    parser.add_argument("--urls-file", type=Path, default=ROOT / "logs" / "urls.txt", help="Optional newline list of run/JSON URLs")
    parser.add_argument("--url", action="append", default=[], help="Explicit combat-log or run URL (repeatable)")
    parser.add_argument("--limit", type=int, default=60, help="Max new logs to download per run")
    parser.add_argument("--delay", type=float, default=0.35, help="Delay between requests (seconds)")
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
        slug = safe_slug(Path(urllib.parse.urlparse(du).path).stem.replace("_combat-log", ""))
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            candidate_jobs.append((slug, [du]))

    for rid in sorted(run_ids):
        slug = safe_slug(rid)
        if slug not in seen_slugs:
            seen_slugs.add(slug)
            candidate_jobs.append((slug, [t.format(id=rid) for t in sorted(log_templates)]))

    print(f"발견된 후보 런/로그: {len(candidate_jobs)}건 (수동 {len(manual_entries)} · 자동 링크 {len(direct_urls)} · 런 ID {len(run_ids)})")

    downloaded = 0
    skipped = 0
    failed = 0
    working_template: str | None = None

    for slug, urls in candidate_jobs:
        if downloaded >= args.limit:
            break
        expected_path = args.logs_dir / f"{slug}_combat-log.json"
        if expected_path.exists() and expected_path.stat().st_size > 1000:
            skipped += 1
            continue

        ordered_urls = list(urls)
        if working_template and slug in run_ids:
            pref = working_template.format(id=slug)
            ordered_urls = [pref] + [u for u in ordered_urls if u != pref]

        got_doc = None
        got_url = None
        for u in ordered_urls:
            doc = http_get_json(u, timeout=25)
            if is_valid_combat_log(doc):
                got_doc = doc
                got_url = u
                for tpl in log_templates:
                    if tpl.format(id=slug) == u:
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
