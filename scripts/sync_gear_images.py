#!/usr/bin/env python3
"""
Azur Promilia 3P DPS Simulator — Missing Weapon & Accessory Icon Syncer

Reads every gear ID from `config_db.json` (`weapons` + `sets.*.pieces.*`) and
ensures each item has its own unique image at `azur_images/gear/<id>.webp`.

Sources tried in order:
  1. `azur_analytics_dump.json` (if present in repo root) -> https://azur.analytics.moe/icons/...
  2. `https://azur.vibeattic.com/equip/<id>` (parses equip icon URL from HTML / Next.js payload)
  3. Direct CDN / static path probes on azur.vibeattic.com & azur.analytics.moe

Uses Pillow (if installed) to convert PNG/JPG to WebP cleanly; otherwise saves native WebP directly.
"""

from __future__ import annotations

import argparse
import html as html_lib
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

try:
    from PIL import Image  # type: ignore
    HAS_PIL = True
except Exception:
    HAS_PIL = False


def http_get(url: str, timeout: int = 20) -> tuple[bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json,image/webp,image/*,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


def collect_gear_items(config_db: dict[str, Any]) -> dict[str, dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for w in config_db.get("weapons") or []:
        if w and w.get("id") is not None:
            items[str(w["id"])] = {**w, "_kind": "weapon"}
    for sk, s in (config_db.get("sets") or {}).items():
        if not isinstance(s, dict):
            continue
        pieces = s.get("pieces") or {}
        for pk, arr in pieces.items():
            if not isinstance(arr, list):
                continue
            for it in arr:
                if it and it.get("id") is not None:
                    items[str(it["id"])] = {**it, "_kind": pk, "_set": sk}
    return items


def build_dump_icon_map(dump_path: Path) -> dict[str, str]:
    """Recursively scan azur_analytics_dump.json (if present) for id -> icon path mappings."""
    out: dict[str, str] = {}
    if not dump_path.exists():
        return out
    try:
        data = json.loads(dump_path.read_text(encoding="utf-8"))
    except Exception:
        return out

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            nid = node.get("id") or node.get("gear_id") or node.get("item_id") or node.get("equip_id")
            ico = node.get("icon") or node.get("icon_url") or node.get("image") or node.get("img")
            if nid is not None and isinstance(ico, str) and ico.strip():
                key = str(nid)
                if key not in out:
                    ic = ico.strip()
                    if ic.startswith("http"):
                        out[key] = ic
                    elif ic.startswith("/"):
                        out[key] = f"https://azur.analytics.moe{ic}"
                    else:
                        out[key] = f"https://azur.analytics.moe/icons/{ic}"
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return out


def extract_vibeattic_icon_urls(page_html: str, gear_id: str) -> list[str]:
    """Extract candidate equip icon URLs from azur.vibeattic.com/equip/<id> HTML & RSC payloads."""
    raw = page_html.replace("\\u002F", "/").replace("\\/", "/")
    urls: list[str] = []
    seen: set[str] = set()

    def add_url(u: str) -> None:
        u = html_lib.unescape(u).strip().strip('"').strip("'")
        if not u or u.startswith("data:"):
            return
        # Unwrap Next.js /_next/image?url=...
        if "/_next/image" in u and "url=" in u:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            inner = qs.get("url", [""])[0]
            if inner:
                u = urllib.parse.unquote(inner)
        if u.startswith("//"):
            u = "https:" + u
        elif u.startswith("/"):
            u = "https://azur.vibeattic.com" + u
        if not u.startswith("http"):
            return
        if not re.search(r"\.(?:webp|png|jpg|jpeg)(?:\?|$)", u, re.I):
            return
        low = u.lower()
        if any(bad in low for bad in ("favicon", "logo", "discord", "avatar", "banner", "og-")):
            return
        if u not in seen:
            seen.add(u)
            urls.append(u)

    # 1. Exact ID match inside image URLs (highest confidence)
    for m in re.finditer(
        r'(?:https?:)?//[^\s"\'<>\\]+' + re.escape(gear_id) + r'[^\s"\'<>\\]*\.(?:webp|png|jpg|jpeg)(?:\?[^\s"\'<>\\]*)?',
        raw,
        re.I,
    ):
        add_url(m.group(0))
    for m in re.finditer(
        r'/[a-zA-Z0-9_./-]*' + re.escape(gear_id) + r'[a-zA-Z0-9_.-]*\.(?:webp|png|jpg|jpeg)(?:\?[^\s"\'<>\\]*)?',
        raw,
        re.I,
    ):
        add_url(m.group(0))

    # 2. Equip / gear / icon paths referenced in JSON/RSC/HTML
    for m in re.finditer(
        r'(?:https?://[^\s"\'<>\\]+|/[a-zA-Z0-9_./-]+)(?:equip|gear|weapon|item|tex_icon)[^\s"\'<>\\]*\.(?:webp|png|jpg|jpeg)(?:\?[^\s"\'<>\\]*)?',
        raw,
        re.I,
    ):
        add_url(m.group(0))

    # 3. <img src="..."> tags on the page
    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', raw, re.I):
        add_url(m.group(1))

    # 4. og:image meta tag
    for m in re.finditer(r'property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', raw, re.I):
        add_url(m.group(1))

    # Prioritize URLs containing the exact gear_id or icon/equip keywords
    def score_url(u: str) -> tuple[int, int]:
        lu = u.lower()
        s = 0
        if gear_id in lu:
            s += 100
        if any(k in lu for k in ("equip", "gear", "weapon", "item", "tex_icon")):
            s += 30
        if lu.endswith(".webp"):
            s += 5
        return (-s, len(u))

    urls.sort(key=score_url)
    return urls


def save_as_webp(img_bytes: bytes, out_path: Path) -> bool:
    if len(img_bytes) < 256:
        return False
    # Check if already valid WebP (RIFF....WEBP)
    is_webp = img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP"
    if is_webp and not HAS_PIL:
        out_path.write_bytes(img_bytes)
        return True
    if HAS_PIL:
        try:
            with Image.open(io.BytesIO(img_bytes)) as im:
                if im.width < 16 or im.height < 16:
                    return False
                if im.mode not in ("RGBA", "RGB"):
                    im = im.convert("RGBA")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                im.save(out_path, format="WEBP", quality=92, method=4)
                return True
        except Exception:
            if is_webp:
                out_path.write_bytes(img_bytes)
                return True
            return False
    return False


def fetch_one_gear(gear_id: str, item: dict[str, Any], dump_map: dict[str, str], out_path: Path) -> str | None:
    candidates: list[str] = []

    if item.get("icon"):
        ic = str(item["icon"])
        candidates.append(
            ic if ic.startswith("http") else (f"https://azur.analytics.moe{ic}" if ic.startswith("/") else f"https://azur.analytics.moe/icons/{ic}")
        )
    if gear_id in dump_map:
        candidates.append(dump_map[gear_id])

    # Scrape azur.vibeattic.com/equip/<id> (primary unique image source for weapons & accessories)
    try:
        body, _ = http_get(f"https://azur.vibeattic.com/equip/{gear_id}", timeout=20)
        page_text = body.decode("utf-8", errors="ignore")
        candidates.extend(extract_vibeattic_icon_urls(page_text, gear_id))
    except Exception:
        pass

    # Fallback direct URL guesses
    candidates.extend([
        f"https://azur.vibeattic.com/images/equip/{gear_id}.webp",
        f"https://azur.vibeattic.com/images/gear/{gear_id}.webp",
        f"https://azur.analytics.moe/icons/equip/tex_icon_equip_{gear_id}.png",
        f"https://azur.analytics.moe/icons/item/tex_icon_equip_{gear_id}.png",
    ])

    tried: set[str] = set()
    for url in candidates:
        if not url or url in tried:
            continue
        tried.add(url)
        try:
            data, ctype = http_get(url, timeout=20)
            if "text/html" in ctype.lower():
                continue
            if save_as_webp(data, out_path):
                return url
        except Exception:
            continue
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync missing weapon & accessory WebP icons into azur_images/gear/")
    parser.add_argument("--config", type=Path, default=ROOT / "config_db.json")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "azur_images" / "gear")
    parser.add_argument("--force", action="store_true", help="Re-download even if file already exists")
    parser.add_argument("--delay", type=float, default=0.25, help="Delay between requests (seconds)")
    args = parser.parse_args()

    if not args.config.exists():
        print(f"[SKIP] {args.config} 파일이 없습니다.")
        return 0

    config_db = json.loads(args.config.read_text(encoding="utf-8"))
    items = collect_gear_items(config_db)
    dump_map = build_dump_icon_map(ROOT / "azur_analytics_dump.json")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    missing = [
        (gid, it)
        for gid, it in sorted(items.items())
        if args.force or not (args.out_dir / f"{gid}.webp").exists() or (args.out_dir / f"{gid}.webp").stat().st_size < 256
    ]

    print(f"총 장비/무기 ID: {len(items)}종 | 누락(다운로드 대상): {len(missing)}종 | Pillow: {HAS_PIL}")
    if not missing:
        print("누락된 무기/장신구 이미지가 없습니다.")
        return 0

    ok, fail = 0, 0
    for idx, (gid, it) in enumerate(missing, 1):
        name = it.get("nameKo") or it.get("name") or gid
        out_p = args.out_dir / f"{gid}.webp"
        src = fetch_one_gear(gid, it, dump_map, out_p)
        if src:
            ok += 1
            print(f"  [{idx}/{len(missing)}] OK   {gid} ({name}) <- {src}")
        else:
            fail += 1
            print(f"  [{idx}/{len(missing)}] MISS {gid} ({name})")
        if args.delay > 0:
            time.sleep(args.delay)

    print(f"\n장비/무기 이미지 동기화 완료: 성공 {ok}건 / 미발견 {fail}건")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
