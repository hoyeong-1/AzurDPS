#!/usr/bin/env python3
"""
Azur Promilia 3P DPS Simulator — Automated Combat Log Parser & Rankings Builder

Scans `logs/**/*.json` for raw combat-log exports, performs exact hit-by-hit
expected crit normalization using `hit_factors` + `damage_checks`, and emits:
  1) `rankings_db.json`          — lightweight leaderboard index (~1.5–2 KB / party)
  2) `rankings_detail/<id>.json` — full timeline/casts/energy detail (lazy-loaded on click)

Zero external dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

CL_EN_TO_KO = {
    "Ruby": "루비",
    "Cathbelle": "캐시벨",
    "Lan Xiangzi": "난향자",
    "Shalle": "샬레",
    "Abby": "아비",
    "Luruka": "루루카",
    "Nono": "노노",
    "Terara": "테라라",
    "Starborn": "성림자 (여)",
    "Katalua": "카타루",
    "Han Youyou": "한요요",
    "Minamoto Chiyo": "미나모토 치요",
    "Morwyn": "모르윈",
    "Symphoria": "심포리아",
    "Tushan Xiaoyu": "도산소옥",
    "Peipei": "페페",
    "Metsa": "멧사",
    "Mitty": "미티",
    "Maple": "메이플",
    "Pengpeng": "펭펭",
    "Lili": "릴리",
    "Paranta": "파란타",
    "Anise": "애니스",
}

CL_EL_MAP = {
    150: "fire",
    250: "thunder",
    350: "ice",
    450: "dark",
    550: "wood",
    650: "earth",
    750: "wind",
    850: "water",
    950: "light",
}

DEFAULT_BUILD = {
    "heroLv": 100,
    "sigilLvNum": 100,
    "kiboLv": 100,
    "gearEnh": 15,
    "gearGrade": "legend",
    "heroSkillLv": "lv11",
    "kiboSkillLv": "lv5",
    "kiboPot": "SSS",
    "kiboBuildMode": "genes",
    "critMode": "expected",
    "enemyLv": 110,
    "enemyDef": 1207.5,
    "enemyRes": 0,
    "enemyPoise": 20000,
}


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def short_hero_title(name: str) -> str:
    return re.sub(r"\s*\([^)]*\)", "", str(name or "")).strip()


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def cl_rows(doc: dict[str, Any], table_name: str) -> list[dict[str, Any]]:
    tbl = (doc.get("tables") or {}).get(table_name)
    if not isinstance(tbl, dict):
        return []
    cols = tbl.get("columns")
    rows = tbl.get("rows")
    if not isinstance(cols, list) or not isinstance(rows, list):
        return []
    return [dict(zip(cols, r)) for r in rows]


def cl_classify_cast(
    sid: int, raw_skill: Any, hero_ko: str, kibo_ko: str, is_kibo: bool
) -> tuple[str, str, str] | None:
    sname = short_hero_title(hero_ko)
    suf = sid % 100
    if is_kibo:
        if 50000000 <= sid < 50100000 and suf in (1, 2):
            return ("Q", f"{kibo_ko} · Q", "kibo_q")
        if 50000000 <= sid < 50100000 and suf == 4:
            return ("협동", f"{kibo_ko} · 협동", "kibo_combo")
        return None

    if sid < 10000000 or suf in (14, 16, 24, 46, 48, 61, 62) or sid == 10700112:
        return None
    if 1 <= suf <= 6:
        if hero_ko == "미나모토 치요" and suf == 3:
            return ("평3귀", f"{sname} · 평3(귀수)", "normal")
        return (f"평{suf}", f"{sname} · 평타 {suf}타", "normal")
    if suf == 10:
        if hero_ko == "테라라":
            return ("연강", f"{sname} · 연계 강공", "ca")
        if hero_ko == "심포리아":
            return ("강공", f"{sname} · 강공(개화)", "ca")
        return ("강공", f"{sname} · 강공", "ca")
    if suf == 12:
        return ("E", f"{sname} · E", "e")
    if suf == 13:
        return ("R", f"{sname} · R", "r")
    if suf == 15:
        return ("이공", f"{sname} · 이동연계", "normal")
    if suf == 21:
        return ("P", f"{sname} · P(등장)", "p")
    if suf == 22:
        return ("P퇴", f"{sname} · P(퇴장)", "p_exit")
    if suf == 25:
        return ("반격", f"{sname} · 극한반격", "counter")
    if suf == 26:
        return ("협동", f"{sname} · 스타링크 협동", "joint")
    if suf in (27, 49):
        return ("가드", f"{sname} · 완벽 가드", "guard")
    if suf == 41:
        if hero_ko == "샬레":
            return ("강2특", f"{sname} · 강화강공", "ca")
        if hero_ko == "심포리아":
            return ("강폭", f"{sname} · 강공(폭발)", "ca")
        if hero_ko == "루비":
            return ("강평", f"{sname} · 강화평타", "normal")
        return ("강공", f"{sname} · 강공", "ca")
    if suf == 42:
        if hero_ko == "도산소옥":
            return ("특강", f"{sname} · 특수강공", "ca")
        if hero_ko == "미티":
            return ("강3전", f"{sname} · 전기강공", "ca")
        if hero_ko == "심포리아":
            return ("E", f"{sname} · E(관통)", "e")
        return None
    if suf == 43:
        if hero_ko == "페페":
            return ("각강", f"{sname} · 각성강공", "ca")
        if hero_ko == "모르윈":
            return ("추가", f"{sname} · E/P추가타", "e")
        return ("강공", f"{sname} · 강공", "ca")
    if suf == 44:
        return ("강평", f"{sname} · 강화평타", "normal")
    return None


def cl_skill_label(
    sid: int, raw_skill: Any, hero_ko: str, kibo_ko: str, is_kibo: bool
) -> str:
    sname = short_hero_title(hero_ko)
    if is_kibo:
        suf = sid % 100
        if 50000000 <= sid < 50100000 and suf in (1, 2):
            return f"{kibo_ko} · Q"
        if 50000000 <= sid < 50100000 and suf == 4:
            return f"{kibo_ko} · 협동"
        if sid >= 5100000:
            return f"{kibo_ko} · 패시브"
        return f"{kibo_ko} · 일반"

    if 48000000 <= sid < 49000000:
        pref = sid // 100
        if pref == 480141:
            return f"{sname} · 목관"
        if pref == 480056:
            return f"{sname} · 루미"
        return f"{sname} · 소환물"

    classified = cl_classify_cast(sid, raw_skill, hero_ko, kibo_ko, False)
    if classified:
        return classified[1]
    clean_raw = re.sub(r"\s*\([^)]*\)", "", str(raw_skill or sid)).strip()
    return f"{sname} · {clean_raw}"


def make_safe_id(log_path: Path, heroes_ko: list[str], score: int) -> str:
    stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", log_path.stem).strip("_")[:48]
    digest = hashlib.sha1(f"{log_path.as_posix()}::{'|'.join(heroes_ko)}::{score}".encode("utf-8")).hexdigest()[:8]
    if stem:
        return f"log_{stem}_{digest}"
    return f"log_{digest}"


def build_signature(party_out: list[dict[str, Any]]) -> str:
    parts = []
    for p in party_out:
        parts.append(
            f"{p['id']}|c{p['constLv']}|{p['sigil']}r{p['sigilLv']}|{p['kibo']}|{p['set']}+{p['set2']}|{p['weapon']}|{p.get('chest')}-{p.get('greaves')}-{p.get('helm')}-{p.get('bracers')}"
        )
    return "||".join(parts)


def parse_combat_log(
    doc: dict[str, Any],
    log_path: Path,
    heroes_db: dict[str, Any],
    kibos_db: dict[str, Any],
    souls_db: dict[str, Any],
    genes_db: dict[str, Any],
    config_db: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    runs = cl_rows(doc, "runs")
    if not runs:
        raise ValueError("runs 테이블이 없습니다.")
    run = runs[0]
    clock_ms = float(run.get("clock_ms") or 0)
    max_s = round(float(run.get("active_s") or 120), 1)

    pb = sorted(cl_rows(doc, "party_builds"), key=lambda a: int(a.get("slot") or 0))
    if len(pb) != 3:
        raise ValueError(f"3인 파티가 아닙니다 (인원: {len(pb)}명).")

    gb = cl_rows(doc, "gear_builds")
    pets = cl_rows(doc, "pet_builds")

    soul_by_gid = {
        int(v["gameId"]): k
        for k, v in souls_db.items()
        if isinstance(v, dict) and v.get("gameId") is not None
    }
    kibo_by_gid = {
        int(v["gameId"]): k
        for k, v in kibos_db.items()
        if isinstance(v, dict) and v.get("gameId") is not None
    }
    sets_cfg = config_db.get("sets") or {}
    set_by_id = {
        int(v["id"]): k
        for k, v in sets_cfg.items()
        if isinstance(v, dict) and v.get("id") is not None
    }

    def map_gene(gid_raw: str) -> dict[str, Any] | None:
        if not gid_raw:
            return None
        try:
            n = int(gid_raw)
        except ValueError:
            return None
        if n <= 0:
            return None
        if n >= 536000:
            return {"key": str(n), "tierIdx": 0}
        for off in (0, 1, 2):
            bk = str(n - off)
            if bk in genes_db:
                return {"key": bk, "tierIdx": off}
        off = ((n - 533001) % 3) if n >= 533001 else ((n - 532038) % 3)
        return {"key": str(n - off), "tierIdx": max(0, off)}

    party_out: list[dict[str, Any]] = []
    for pr in pb:
        ko = CL_EN_TO_KO.get(str(pr.get("hero") or ""), str(pr.get("hero") or ""))
        hs = (heroes_db.get(ko) or {}).get("stats") or {}
        hg = {int(g["slot"]): g for g in gb if g.get("hero_id") == pr.get("hero_id") and g.get("slot") is not None}

        sc_map: dict[str, int] = {}
        for sl_idx in (2, 3, 4, 5):
            sr = hg.get(sl_idx, {}).get("set_id")
            sk = set_by_id.get(int(sr)) if sr else None
            if sk:
                sc_map[sk] = sc_map.get(sk, 0) + 1
        sc_sorted = sorted(sc_map.items(), key=lambda kv: kv[1], reverse=True)
        s1 = sc_sorted[0][0] if sc_sorted else "none"
        s2r = sc_sorted[1][0] if (len(sc_sorted) >= 2 and sc_sorted[1][1] >= 2) else s1

        petr = next((x for x in pets if x.get("hero_id") == pr.get("hero_id")), None)
        genes: list[dict[str, Any] | None] = []
        if petr:
            raw_tokens = str(petr.get("innates") or "").split(",") + str(petr.get("genes") or "").split(",")
            for tok in raw_tokens:
                g = map_gene(tok.strip())
                if g and len(genes) < 8:
                    genes.append(g)
        while len(genes) < 8:
            genes.append(None)

        weapon_id = hg.get(1, {}).get("gear_id")
        chest_id = hg.get(2, {}).get("gear_id")
        greaves_id = hg.get(3, {}).get("gear_id")
        helm_id = hg.get(4, {}).get("gear_id")
        bracers_id = hg.get(5, {}).get("gear_id")

        party_out.append(
            {
                "id": ko,
                "constLv": int(pr.get("grade") or 0),
                "sigil": soul_by_gid.get(int(pr.get("weapon_id") or 0), "none"),
                "sigilLv": int(pr.get("weapon_stars") or 1),
                "kibo": kibo_by_gid.get(int(pr.get("pet_id") or 0), "none"),
                "set": s1,
                "set2": "same" if s2r == s1 else s2r,
                "s1Mast": round(float(hs.get("mast") or 200) + float(hs.get("runeMast") or 0)),
                "pAtk": 0,
                "fAtk": 0,
                "pMast": 0,
                "fMast": 0,
                "cr": 0,
                "cd": 0,
                "ocr": 0,
                "elemDmg": 0,
                "genDmg": 0,
                "olDmg": 0,
                "pctPen": 0,
                "weapon": int(weapon_id) if weapon_id else "none",
                "chest": int(chest_id) if chest_id else None,
                "greaves": int(greaves_id) if greaves_id else None,
                "helm": int(helm_id) if helm_id else None,
                "bracers": int(bracers_id) if bracers_id else None,
                "subMode": "extra",
                "kiboGenes": genes,
            }
        )

    hid_to_slot = {pr.get("hero_id"): i for i, pr in enumerate(pb)}
    en_to_slot = {pr.get("hero"): i for i, pr in enumerate(pb)}

    actor_map: dict[str, tuple[int, bool]] = {}
    hero_uuid_to_slot: dict[str, int] = {}
    pet_uuid_to_slot: dict[str, int] = {}

    for a in cl_rows(doc, "actors"):
        ohid = a.get("owner_hero_id")
        if ohid in hid_to_slot:
            actor_map[str(a.get("actor_uuid") or "")] = (hid_to_slot[ohid], a.get("kind") == "pet")

    for pr in pets:
        ohid = pr.get("hero_id")
        if ohid in hid_to_slot:
            au = str(pr.get("actor_uuid") or "")
            actor_map[au] = (hid_to_slot[ohid], True)
            pet_uuid_to_slot[au] = hid_to_slot[ohid]

    field: list[list[Any]] = []
    for fi in cl_rows(doc, "field_intervals"):
        si = en_to_slot.get(fi.get("hero"))
        if si is not None:
            hero_uuid_to_slot[str(fi.get("hero_uuid") or "")] = si
            t0 = max(0.0, round(float(fi.get("start_s") or 0), 2))
            t1 = min(max_s, round(float(fi.get("end_s") if fi.get("end_s") is not None else max_s), 2))
            if t1 > t0 + 0.01:
                field.append([t0, t1, si])

    slot_dmg = [0, 0, 0]
    hero_dmg = [0, 0, 0]
    kibo_dmg = [0, 0, 0]
    field_time = [0.0, 0.0, 0.0]

    for od in cl_rows(doc, "owner_damage"):
        si = hid_to_slot.get(od.get("hero_id"))
        if si is not None:
            slot_dmg[si] = round(float(od.get("damage") or 0))
            hero_dmg[si] = round(
                float(od.get("direct_damage") or 0)
                + float(od.get("summon_damage") or 0)
                + float(od.get("other_damage") or 0)
            )
            kibo_dmg[si] = round(float(od.get("pet_damage") or 0))

    for ft in cl_rows(doc, "field_time"):
        si = hid_to_slot.get(ft.get("hero_id"))
        if si is not None:
            field_time[si] = round(float(ft.get("on_field_s") or 0), 1)

    breaks = [
        [
            round(max(0.0, float(bw.get("start_s") or 0)), 2),
            round(min(max_s, float(bw.get("end_s") if bw.get("end_s") is not None else max_s)), 2),
            round(float(bw.get("damage") or 0)),
            round(float(bw.get("hits") or 0)),
        ]
        for bw in cl_rows(doc, "break_windows")
    ]
    brk_dmg = sum(b[2] for b in breaks)

    dmg_win = [
        [
            round(float(dw.get("start_s") or 0), 1),
            round(float(dw.get("end_s") or 0), 1),
            round(float(dw.get("damage") or 0)),
            round(float(dw.get("broken_damage") or 0)),
        ]
        for dw in cl_rows(doc, "damage_windows")
    ]

    cons: list[list[Any]] = []
    cons_marks = 0
    for pc in cl_rows(doc, "pack_consumes"):
        cnt = int(pc.get("consume_count") or 0)
        cons_marks += cnt
        si = en_to_slot.get(pc.get("caster"))
        el = CL_EL_MAP.get(int(pc.get("consume_element_id") or 0))
        if si is not None and el:
            cons.append([round(max(0.0, float(pc.get("time_s") or 0)), 2), si, el, cnt or 1])

    # Hit factors map for exact hit-by-hit expected crit normalization
    hf_map = {hf.get("calc_id"): hf for hf in cl_rows(doc, "hit_factors")}

    def crit_ratio_and_exp_p(hf: dict[str, Any] | None) -> tuple[float, float | None]:
        if not hf:
            return (1.0, None)
        obs_crit = float(hf.get("crit_factor") or 1.0)
        thr = float(hf.get("crit_threshold") or 0.0)
        cd = float(hf.get("crit_damage") or 1.5)
        exp_p = clamp(thr / 10000.0, 0.0, 1.0)
        exp_crit = 1.0 + exp_p * max(0.0, cd - 1.0)
        ratio = (exp_crit / obs_crit) if obs_crit > 0 else 1.0
        return (ratio, exp_p)

    hero_poise = [0.0, 0.0, 0.0]
    kibo_poise = [0.0, 0.0, 0.0]
    sk_agg: dict[str, dict[str, Any]] = {}
    hits_exp_slot = [0.0, 0.0, 0.0]
    hits_exp_hero = [0.0, 0.0, 0.0]
    hits_exp_kibo = [0.0, 0.0, 0.0]
    hits_exp_direct = 0.0
    hits_exp_ol = 0.0
    hits_raw_ol = 0.0

    h_tbl = (doc.get("tables") or {}).get("hits")
    if isinstance(h_tbl, dict) and isinstance(h_tbl.get("columns"), list) and isinstance(h_tbl.get("rows"), list):
        cols = h_tbl["columns"]
        ci = lambda name: cols.index(name) if name in cols else -1
        i_cnt = ci("counted")
        i_au = ci("attacker_uuid")
        i_dmg = ci("damage")
        i_brk = ci("break")
        i_sid = ci("skill_id")
        i_sk = ci("skill")
        i_cr = ci("crit")
        i_cid = ci("calc_id")

        for r in h_tbl["rows"]:
            if i_cnt >= 0 and r[i_cnt] != 1:
                continue
            am = actor_map.get(str(r[i_au] or "")) if i_au >= 0 else None
            if not am:
                continue
            si, is_kibo = am
            dv = float(r[i_dmg] or 0) if i_dmg >= 0 else 0.0
            bv = float(r[i_brk] or 0) if i_brk >= 0 else 0.0
            if is_kibo:
                kibo_poise[si] += bv
            else:
                hero_poise[si] += bv

            if dv > 0:
                sid = int(r[i_sid] or 0) if i_sid >= 0 else 0
                raw_sk = r[i_sk] if i_sk >= 0 else ""
                lbl = cl_skill_label(sid, raw_sk, party_out[si]["id"], party_out[si]["kibo"], is_kibo)
                k = f"{si}|{1 if is_kibo else 0}|{lbl}"
                if k not in sk_agg:
                    sk_agg[k] = {
                        "label": lbl,
                        "si": si,
                        "isKibo": is_kibo,
                        "dmg": 0.0,
                        "directDmg": 0.0,
                        "olDmg": 0.0,
                        "expDmg": 0.0,
                        "expDirectDmg": 0.0,
                        "expOlDmg": 0.0,
                        "hits": 0,
                        "crits": 0,
                        "ck": 0,
                        "expPSum": 0.0,
                        "expPCnt": 0,
                    }
                rec = sk_agg[k]
                cid = r[i_cid] if i_cid >= 0 else None
                hf = hf_map.get(cid) if cid is not None else None
                is_ol = bool(hf and hf.get("formula_id") == 107205)
                ratio, exp_p = crit_ratio_and_exp_p(hf)
                adj = dv * ratio

                rec["dmg"] += dv
                rec["expDmg"] += adj
                if is_ol:
                    rec["olDmg"] += dv
                    rec["expOlDmg"] += adj
                    hits_raw_ol += dv
                    hits_exp_ol += adj
                else:
                    rec["directDmg"] += dv
                    rec["expDirectDmg"] += adj
                    hits_exp_direct += adj

                hits_exp_slot[si] += adj
                if is_kibo:
                    hits_exp_kibo[si] += adj
                else:
                    hits_exp_hero[si] += adj

                rec["hits"] += 1
                if i_cr >= 0 and r[i_cr] in (0, 1):
                    rec["ck"] += 1
                    if r[i_cr] == 1:
                        rec["crits"] += 1
                if exp_p is not None:
                    rec["expPSum"] += exp_p
                    rec["expPCnt"] += 1

    sorted_raw_sk = sorted(sk_agg.values(), key=lambda x: x["dmg"], reverse=True)[:15]
    top_skills = [
        {
            "label": x["label"],
            "si": x["si"],
            "isKibo": x["isKibo"],
            "dmg": round(x["dmg"]),
            "directDmg": round(x["directDmg"]),
            "olDmg": round(x["olDmg"]),
            "hits": x["hits"],
            "critRate": round((x["crits"] / x["ck"]) * 100, 1) if x["ck"] > 0 else None,
            "expCritRate": round((x["expPSum"] / x["expPCnt"]) * 100, 1) if x["expPCnt"] > 0 else None,
        }
        for x in sorted_raw_sk
    ]

    sorted_exp_sk = sorted(sk_agg.values(), key=lambda x: x["expDmg"], reverse=True)[:15]
    exp_top_skills = [
        {
            "label": x["label"],
            "si": x["si"],
            "isKibo": x["isKibo"],
            "dmg": round(x["expDmg"]),
            "directDmg": round(x["expDirectDmg"]),
            "olDmg": round(x["expOlDmg"]),
            "hits": x["hits"],
            "critRate": round((x["crits"] / x["ck"]) * 100, 1) if x["ck"] > 0 else None,
            "expCritRate": round((x["expPSum"] / x["expPCnt"]) * 100, 1) if x["expPCnt"] > 0 else None,
        }
        for x in sorted_exp_sk
    ]

    # Authoritative exact crit normalization from damage_checks + hit_factors
    dc_rows = cl_rows(doc, "damage_checks")
    dc_ol_raw = 0.0
    dc_exp_slot = [0.0, 0.0, 0.0]
    dc_exp_hero = [0.0, 0.0, 0.0]
    dc_exp_kibo = [0.0, 0.0, 0.0]
    dc_exp_direct = 0.0
    dc_exp_ol = 0.0

    for dc in dc_rows:
        srv = float(dc.get("server_damage") or 0)
        if srv <= 0:
            continue
        hf = hf_map.get(dc.get("calc_id"))
        is_ol = bool(hf and hf.get("formula_id") == 107205)
        if is_ol:
            dc_ol_raw += srv
        ratio, _ = crit_ratio_and_exp_p(hf)
        am = actor_map.get(str(dc.get("attacker_uuid") or ""))
        if am:
            si, is_kibo = am
            adj = srv * ratio
            dc_exp_slot[si] += adj
            if is_kibo:
                dc_exp_kibo[si] += adj
            else:
                dc_exp_hero[si] += adj
            if is_ol:
                dc_exp_ol += adj
            else:
                dc_exp_direct += adj

    total_dmg = round(float(run.get("score_damage") or run.get("hero_damage") or sum(slot_dmg)))
    score = round(float(run.get("score") or (total_dmg // 5000)))
    dps = round(float(run.get("dps") or (total_dmg / max(0.1, max_s))))

    raw_ol_dmg = round(dc_ol_raw if dc_rows else hits_raw_ol)
    raw_dir_dmg = max(0, total_dmg - raw_ol_dmg)

    use_dc_exp = sum(dc_exp_slot) > 0
    exp_slot_raw = dc_exp_slot if use_dc_exp else hits_exp_slot
    exp_hero_raw = dc_exp_hero if use_dc_exp else hits_exp_hero
    exp_kibo_raw = dc_exp_kibo if use_dc_exp else hits_exp_kibo
    exp_ol_val = round(dc_exp_ol if use_dc_exp else hits_exp_ol)
    exp_tot_exact = round(sum(exp_slot_raw)) or total_dmg
    exp_ol_val = min(exp_tot_exact, max(0, exp_ol_val))
    exp_dir_val = max(0, exp_tot_exact - exp_ol_val)
    exp_dps_exact = round(exp_tot_exact / max(0.1, max_s))
    exp_score_exact = exp_tot_exact // 5000
    crit_bias_pct = round(((total_dmg / max(1, exp_tot_exact)) - 1.0) * 100, 1)

    # Casts timeline
    raw_casts: list[list[Any]] = []
    sorted_casts = sorted(cl_rows(doc, "casts"), key=lambda a: float(a.get("time_s") or 0))
    for r in sorted_casts:
        if r.get("time_s") is None:
            continue
        t0 = float(r.get("time_s") or 0)
        if t0 < -0.5 or t0 > max_s:
            continue
        t0 = max(0.0, t0)
        end_v = float(r["end_s"]) if r.get("end_s") is not None else (t0 + 0.4)
        t1 = min(max_s, max(t0 + 0.05, end_v))
        uu = str(r.get("unit_uuid") or "")
        u = str(r.get("unit") or "")
        si = None
        is_kibo = u.startswith("pet:")
        if uu in actor_map:
            si, is_kibo = actor_map[uu]
        elif not is_kibo and u in en_to_slot:
            si = en_to_slot[u]
        if si is None:
            continue
        cl = cl_classify_cast(int(r.get("skill_id") or 0), r.get("skill"), party_out[si]["id"], party_out[si]["kibo"], is_kibo)
        if not cl:
            continue
        short_lbl, _, tag = cl
        hits_n = int(r.get("hits") or 0)
        cast_dmg = round(float(r.get("cast_damage") or 0))
        if hits_n == 0 and cast_dmg == 0 and tag not in ("r", "e", "p", "p_exit", "kibo_q", "joint") and (t1 - t0) < 0.25:
            continue
        raw_casts.append([round(t0, 2), round(t1, 2), si, 1 if is_kibo else 0, short_lbl, tag, hits_n, cast_dmg])

    merged_casts: list[list[Any]] = []
    for c in raw_casts:
        if merged_casts:
            p = merged_casts[-1]
            same = (p[2] == c[2]) and (p[3] == c[3])
            gap = c[0] - p[1]
            if same and p[5] == "normal" and c[5] == "normal" and gap < 0.45 and str(p[4]).startswith("평") and str(c[4]).startswith("평"):
                p[1] = max(p[1], c[1])
                p[6] += c[6]
                p[7] += c[7]
                p[4] = "평타"
                continue
            if same and p[5] == c[5] and p[5] in ("guard", "ca") and gap < 0.35 and (party_out[p[2]]["id"] in ("테라라", "페페") or p[5] == "guard"):
                p[1] = max(p[1], c[1])
                p[6] += c[6]
                p[7] += c[7]
                continue
        merged_casts.append(c)

    # Energy curves (sampled every 2 seconds)
    h_ev: list[list[tuple[float, float]]] = [[], [], []]
    k_ev: list[list[tuple[float, float]]] = [[], [], []]
    for er in cl_rows(doc, "energy_settlements"):
        if er.get("after") is None or er.get("time_ms") is None:
            continue
        ts = (float(er["time_ms"]) - clock_ms) / 1000.0
        if ts < -2.0 or ts > max_s + 0.5:
            continue
        val = clamp(float(er["after"]), 0.0, 100.0)
        uu = str(er.get("unit_uuid") or "")
        if uu in hero_uuid_to_slot:
            h_ev[hero_uuid_to_slot[uu]].append((ts, val))
        elif uu in pet_uuid_to_slot:
            k_ev[pet_uuid_to_slot[uu]].append((ts, val))
        elif er.get("owner_hero_id") in hid_to_slot:
            osi = hid_to_slot[er["owner_hero_id"]]
            if len(uu) <= 8:
                k_ev[osi].append((ts, val))
            elif len(uu) > 12:
                h_ev[osi].append((ts, val))

    def sample_en(arr: list[tuple[float, float]]) -> list[int]:
        arr.sort(key=lambda x: x[0])
        out: list[int] = []
        idx = 0
        cur = arr[0][1] if (arr and arr[0][0] <= 0.1) else 100.0
        t = 0.0
        while t <= max_s + 0.01:
            while idx < len(arr) and arr[idx][0] <= t + 0.01:
                cur = arr[idx][1]
                idx += 1
            out.append(round(cur))
            t += 2.0
        return out

    heroes_ko = [p["id"] for p in party_out]
    rk_id = make_safe_id(log_path, heroes_ko, score)
    rk_name = "·".join(short_hero_title(h) for h in heroes_ko)

    enemy_lv = int(run.get("level") or 110)
    base_build = dict(DEFAULT_BUILD)
    base_build["enemyLv"] = enemy_lv
    base_build["enemyDef"] = 1207.5 if enemy_lv >= 110 else 1150

    detail_rel = f"rankings_detail/{rk_id}.json"

    summary_entry = {
        "id": rk_id,
        "name": rk_name,
        "heroes": heroes_ko,
        "source": "github_log",
        "logFile": log_path.name,
        "buildSig": build_signature(party_out),
        "detailFile": detail_rel,
        "realScore": score,
        "realDmg": total_dmg,
        "realDps": dps,
        "logStats": {
            "score": score,
            "totalDmg": total_dmg,
            "dps": dps,
            "activeSec": max_s,
            "enemyLv": enemy_lv,
            "breakCount": len(breaks),
            "breakDmg": round(brk_dmg),
            "breakShare": round((brk_dmg / max(1, total_dmg)) * 100, 1),
            "slotDmg": slot_dmg,
            "heroDmg": hero_dmg,
            "kiboDmg": kibo_dmg,
            "heroPoise": [round(x) for x in hero_poise],
            "kiboPoise": [round(x) for x in kibo_poise],
            "directDmg": raw_dir_dmg,
            "olDmg": raw_ol_dmg,
            "consMarks": cons_marks,
            "best5sDmg": round(float(run.get("best5s_damage") or 0)),
            "apm": round(float(run.get("apm") or 0), 1),
            "swaps": int(run.get("swaps") or 0),
            "fieldTime": field_time,
            "topSkills": top_skills,
            "expTotalDmg": exp_tot_exact,
            "expDps": exp_dps_exact,
            "expScore": exp_score_exact,
            "expDirectDmg": exp_dir_val,
            "expOlDmg": exp_ol_val,
            "expSlotDmg": [round(x) for x in exp_slot_raw],
            "expHeroDmg": [round(x) for x in exp_hero_raw],
            "expKiboDmg": [round(x) for x in exp_kibo_raw],
            "expTopSkills": exp_top_skills,
            "critBiasPct": crit_bias_pct,
        },
        "data": {
            "party": party_out,
            "initMarks": {
                "wind": 0, "light": 0, "wood": 0, "fire": 0, "water": 0,
                "thunder": 0, "earth": 0, "ice": 0, "dark": 0,
            },
            "build": base_build,
        },
    }

    detail_payload = {
        "id": rk_id,
        "logTimeline": {
            "mode": "full",
            "dur": max_s,
            "best5sStart": round(float(run.get("best5s_start_s") or 0), 2),
            "field": field,
            "breaks": breaks,
            "dmgWin": dmg_win,
            "cons": cons,
            "casts": merged_casts,
            "enStep": 2,
            "ultEn": [sample_en(h_ev[0]), sample_en(h_ev[1]), sample_en(h_ev[2])],
            "kiboEn": [sample_en(k_ev[0]), sample_en(k_ev[1]), sample_en(k_ev[2])],
        },
    }

    return summary_entry, detail_payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Build rankings_db.json and rankings_detail/*.json from logs/")
    parser.add_argument("--logs-dir", type=Path, default=ROOT / "logs", help="Directory containing raw combat log JSONs")
    parser.add_argument("--out-index", type=Path, default=ROOT / "rankings_db.json", help="Output lightweight index JSON")
    parser.add_argument("--out-detail-dir", type=Path, default=ROOT / "rankings_detail", help="Output directory for detail timelines")
    parser.add_argument("--keep-all", action="store_true", help="Do not deduplicate identical builds")
    parser.add_argument("--prune-logs", action="store_true", help="Delete parsed raw log files after building")
    args = parser.parse_args()

    heroes_db = load_json(ROOT / "heroes_db.json", {})
    kibos_db = load_json(ROOT / "kibos_db.json", {})
    souls_db = load_json(ROOT / "souls_db.json", {})
    genes_db = load_json(ROOT / "kibo_genes_db.json", {})
    config_db = load_json(ROOT / "config_db.json", {})

    legacy_by_heroes: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in (config_db.get("rankings") or []):
        hs = entry.get("heroes") or []
        if len(hs) == 3 and entry.get("id"):
            legacy_by_heroes[(hs[0], hs[1], hs[2])] = entry

    log_files: list[Path] = []
    if args.logs_dir.exists():
        for p in sorted(args.logs_dir.rglob("*.json")):
            if any(part.startswith(".") or part.startswith("_") for part in p.relative_to(args.logs_dir).parts):
                continue
            log_files.append(p)

    parsed_pairs: list[tuple[dict[str, Any], dict[str, Any], Path]] = []
    errors = 0

    for lp in log_files:
        try:
            raw = load_json(lp)
            if not isinstance(raw, dict) or "tables" not in raw:
                print(f"[SKIP] {lp.name}: 전투 로그 형식(tables)이 아닙니다.")
                continue
            summary, detail = parse_combat_log(raw, lp, heroes_db, kibos_db, souls_db, genes_db, config_db)
            parsed_pairs.append((summary, detail, lp))
            print(
                f"[OK] {lp.name} -> {summary['name']} "
                f"(실측 {summary['realDps']:,} / 기댓값 {summary['logStats']['expDps']:,} DPS, "
                f"편차 {summary['logStats']['critBiasPct']:+.1f}%)"
            )
        except Exception as exc:
            errors += 1
            print(f"[WARN] {lp.name} 파싱 실패: {exc}", file=sys.stderr)

    # Deduplicate identical builds (keep highest expDps) unless --keep-all
    if not args.keep_all:
        best_by_sig: dict[str, tuple[dict[str, Any], dict[str, Any], Path]] = {}
        for item in parsed_pairs:
            sig = item[0]["buildSig"]
            prev = best_by_sig.get(sig)
            if prev is None or item[0]["logStats"]["expDps"] > prev[0]["logStats"]["expDps"]:
                best_by_sig[sig] = item
        final_pairs = list(best_by_sig.values())
    else:
        final_pairs = parsed_pairs

    # Sort descending by expected DPS (then raw score)
    final_pairs.sort(key=lambda x: (x[0]["logStats"]["expDps"], x[0]["realScore"]), reverse=True)

    # Link replacesId for the highest-DPS entry matching any legacy config_db.json 3-hero combo
    claimed_legacy: set[str] = set()
    for summary, _, _ in final_pairs:
        hkey = tuple(summary["heroes"])
        legacy = legacy_by_heroes.get(hkey)
        if legacy and legacy["id"] not in claimed_legacy:
            summary["replacesId"] = legacy["id"]
            claimed_legacy.add(legacy["id"])
        summary.pop("buildSig", None)

    # Write detail files & remove stale ones
    args.out_detail_dir.mkdir(parents=True, exist_ok=True)
    active_detail_names: set[str] = set()
    for summary, detail, _ in final_pairs:
        fname = f"{summary['id']}.json"
        active_detail_names.add(fname)
        out_p = args.out_detail_dir / fname
        with out_p.open("w", encoding="utf-8") as f:
            json.dump(detail, f, ensure_ascii=False, separators=(",", ":"))

    for stale in args.out_detail_dir.glob("*.json"):
        if stale.name not in active_detail_names:
            stale.unlink()
            print(f"[CLEAN] 오래된 상세 파일 삭제: {stale.name}")

    # Write lightweight rankings_db.json
    index_payload = {
        "version": 1,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(final_pairs),
        "rankings": [s for s, _, _ in final_pairs],
    }
    with args.out_index.open("w", encoding="utf-8") as f:
        json.dump(index_payload, f, ensure_ascii=False, separators=(",", ":"))

    if args.prune_logs:
        for _, _, lp in parsed_pairs:
            try:
                lp.unlink()
                print(f"[PRUNE] 원본 로그 삭제: {lp.name}")
            except OSError as exc:
                print(f"[WARN] 원본 로그 삭제 실패 ({lp.name}): {exc}", file=sys.stderr)

    print(
        f"\n완료: {len(final_pairs)}개 랭킹 생성 "
        f"({args.out_index.name}: {args.out_index.stat().st_size:,} B, 오류 {errors}건)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
