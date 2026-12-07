#!/usr/bin/env python3
"""
Azur Promilia — 46종 전체 전투로그 전수조사 스크립트 (Python 3.10+ 표준 라이브러리 전용)

실행 방법:
    python audit_46logs.py --logs-dir logs

출력 파일:
    1) audit_46logs_summary.json  — 업로드용 압축 요약 JSON (~150~300 KB)
    2) audit_46logs_report.md     — 확인용 마크다운 요약표
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ID_TO_KO = {
    101003: "한요요", 101007: "펭펭", 101008: "페페", 101010: "도산소옥",
    101014: "난향자", 102001: "릴리", 103002: "루비", 104001: "미나모토 치요",
    107001: "심포리아", 107002: "멧사", 107003: "아비", 108001: "테라라",
    108002: "루루카", 108003: "미티", 108005: "카타루", 109001: "모르윈",
    109002: "샬레", 111001: "파란타", 112001: "캐시벨", 112002: "애니스",
    199001: "성림자 (여)", 199002: "성림자 (남)", 199003: "노노", 199008: "메이플",
}

DEF_SCALING_HEROES = {108005}  # 카타루 (방어력 계수 병행 추출)


def rd(doc: dict[str, Any], name: str) -> list[dict[str, Any]]:
    t = (doc.get("tables") or {}).get(name)
    if not isinstance(t, dict) or not t.get("columns") or not t.get("rows"):
        return []
    cols = t["columns"]
    return [dict(zip(cols, r)) for r in t["rows"]]


def audit_logs(log_paths: list[Path]) -> dict[str, Any]:
    heroes: dict[int, dict[str, Any]] = {}

    def ensure_hero(hid: int, en: str) -> dict[str, Any]:
        if hid not in heroes:
            heroes[hid] = {
                "hero_id": hid,
                "en": en,
                "ko": ID_TO_KO.get(hid, en),
                "logs": set(),
                "grades": set(),
                "break_values": set(),
                "skills": defaultdict(lambda: {
                    "skill_name": "",
                    "casts": [],
                    "overlimit_rel_ts": [],
                }),
                "buffs": defaultdict(lambda: {
                    "where": set(),
                    "pids": set(),
                    "deltas": set(),
                    "recipients": set(),
                    "applied_sids": set(),
                    "trigger_sids": set(),
                    "durs": set(),
                    "inm": "",
                    "grades": set(),
                    "hf_fields": set(),
                    "count": 0,
                }),
                "break_combos": Counter(),
                "passive_markers": Counter(),
                "buff_configs_seen": {},
            }
        return heroes[hid]

    parsed_files: list[dict[str, Any]] = []
    skipped_files: list[dict[str, Any]] = []

    for idx, lp in enumerate(log_paths, 1):
        try:
            with lp.open("r", encoding="utf-8") as f:
                doc = json.load(f)
        except Exception as e:
            skipped_files.append({"file": lp.name, "reason": str(e)})
            continue

        if not isinstance(doc, dict) or "tables" not in doc or "hits" not in doc["tables"]:
            skipped_files.append({"file": lp.name, "reason": "not a combat log"})
            continue

        runs = rd(doc, "runs")
        run = runs[0] if runs else {}
        pbs = rd(doc, "party_builds")
        bstats = rd(doc, "build_stats")
        bdefs = {str(d["config_id"]): d for d in rd(doc, "buff_definitions")}

        hmap: dict[str, tuple[int, str, int]] = {}
        for pb in pbs:
            en = pb.get("hero") or ""
            hid = int(pb.get("hero_id") or 0)
            gr = int(pb.get("grade") or 0)
            if not hid:
                continue
            bs_rows = [r for r in bstats if r.get("hero_id") == hid and r.get("actor_kind") == "hero"]
            auuid = str(bs_rows[0]["actor_uuid"]) if bs_rows else ""
            bs = {r["property"]: r["raw_value"] for r in bs_rows}
            hmap[en] = (hid, auuid, gr)
            he = ensure_hero(hid, en)
            he["logs"].add(lp.name)
            he["grades"].add(gr)
            if bs.get("break_value") is not None:
                he["break_values"].add(round(float(bs["break_value"]) / 10000.0, 4))

        parsed_files.append({
            "file": lp.name,
            "party": run.get("party"),
            "dps": run.get("dps"),
            "score": run.get("score"),
            "team_break": run.get("team_break"),
        })

        # 타격 시점 ATK(pid=1), DEF(pid=3)
        stat_map: dict[tuple[str, str, int], float] = {}
        for r in rd(doc, "property_reads"):
            pid = r.get("property_id")
            if pid in (1, 3) and r.get("calc_id") is not None and r.get("owner_uuid"):
                stat_map[(str(r["owner_uuid"]), str(r["calc_id"]), int(pid))] = float(r["observed"])

        hfs = {str(r["calc_id"]): r for r in rd(doc, "hit_factors") if r.get("calc_id") is not None}

        be_map: dict[str, dict[str, Any]] = {}
        for r in rd(doc, "break_events"):
            pts = float(r.get("points") or 0)
            if pts <= 0:
                continue
            cid = r.get("calc_id")
            if cid is not None:
                be_map[str(cid)] = r
            att = r.get("attacker")
            if att in hmap:
                hid = hmap[att][0]
                key = (
                    round(float(r.get("break_ability") or 0), 4),
                    round(float(r.get("skill_modifier") or 0), 4),
                    round(float(r.get("type_modifier") or 0), 4),
                )
                heroes[hid]["break_combos"][f"ba={key[0]}|sm={key[1]}|tm={key[2]}"] += 1

        # 시전 시작/종료 시점 매핑
        casts_by_bi: dict[str, dict[str, Any]] = {}
        casts_by_u_sid: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        for c in rd(doc, "casts"):
            if c.get("battle_index") is not None:
                casts_by_bi[str(c["battle_index"])] = c
            u = c.get("unit")
            if u in hmap and c.get("time_s") is not None and c.get("skill_id") is not None:
                casts_by_u_sid[(u, int(c["skill_id"]))].append(c)
        for k in casts_by_u_sid:
            casts_by_u_sid[k].sort(key=lambda x: float(x["time_s"]))

        # 스킬별 타격 수집
        by_h_sid: dict[tuple[str, int, str], list[dict[str, Any]]] = defaultdict(list)
        ol_by_h_sid: dict[tuple[str, int], list[float]] = defaultdict(list)

        for r in rd(doc, "hits"):
            att = r.get("attacker")
            if att not in hmap or r.get("counted") != 1:
                continue
            sid = r.get("skill_id")
            if sid is None:
                continue
            sid = int(sid)
            sname = str(r.get("skill") or sid)
            hid, auuid, gr = hmap[att]
            ec = r.get("element_config_id")
            cid = str(r.get("client_calc_id") or "")
            hf = hfs.get(cid)
            t_hit = float(r.get("time_s") or 0)

            bi = str(r.get("cast_battle_index") or "")
            c_row = casts_by_bi.get(bi)
            if not c_row:
                for c in casts_by_u_sid.get((att, sid), []):
                    dt = t_hit - float(c["time_s"])
                    if -0.05 <= dt <= 6.5:
                        c_row = c

            cast_t = float(c_row["time_s"]) if (c_row and c_row.get("time_s") is not None) else None
            cast_end = float(c_row["end_s"]) if (c_row and c_row.get("end_s") is not None) else None

            is_ol = (ec is not None and int(ec) < 10000) or (hf and hf.get("formula_id") == 107205)
            if is_ol:
                if cast_t is not None:
                    ol_by_h_sid[(att, sid)].append(round(t_hit - cast_t, 3))
                continue

            atk = stat_map.get((auuid, cid, 1), 0.0)
            defv = stat_map.get((auuid, cid, 3), 0.0)
            bd = float(hf["base_damage"]) if (hf and hf.get("base_damage") is not None) else 0.0
            mult_atk = (bd / atk * 100.0) if atk > 0 else 0.0
            mult_def = (bd / defv * 100.0) if (defv > 0 and hid in DEF_SCALING_HEROES) else 0.0

            be = be_map.get(cid)
            p_coeff = None
            if be:
                denom = (
                    float(be.get("break_ability") or 0)
                    * float(be.get("skill_modifier") or 0)
                    * float(be.get("type_modifier") or 0)
                    * float(be.get("damage_modifier") or 1)
                    * float(be.get("level_pressure") or 1)
                )
                if denom > 0:
                    p_coeff = float(be["points"]) / denom * 100.0

            by_h_sid[(att, sid, sname)].append({
                "t": t_hit,
                "cast_t": cast_t,
                "cast_end": cast_end,
                "ec": int(ec) if ec is not None else None,
                "m": round(mult_atk, 2),
                "md": round(mult_def, 2) if hid in DEF_SCALING_HEROES else None,
                "p": round(p_coeff, 3) if p_coeff is not None else None,
                "broken": int(r.get("during_break") or 0),
                "grade": gr,
            })

        for (att, sid, sname), evs in by_h_sid.items():
            hid = hmap[att][0]
            sk = heroes[hid]["skills"][sid]
            sk["skill_name"] = sname
            evs.sort(key=lambda x: x["t"])
            groups: list[list[dict[str, Any]]] = []
            for e in evs:
                if not groups:
                    groups.append([e])
                    continue
                prev = groups[-1][-1]
                if e["cast_t"] is not None and prev["cast_t"] is not None:
                    same = abs(e["cast_t"] - prev["cast_t"]) < 0.05
                else:
                    same = (e["t"] - prev["t"]) < 1.6
                if same:
                    groups[-1].append(e)
                else:
                    groups.append([e])
            for g in groups:
                c0 = g[0]["cast_t"]
                ce = g[0]["cast_end"]
                base_t = c0 if c0 is not None else g[0]["t"]
                dur = round(ce - c0, 3) if (c0 is not None and ce is not None) else None
                sk["casts"].append({
                    "grade": g[0]["grade"],
                    "dur": dur,
                    "has_ct": c0 is not None,
                    "unbrk": all(x["broken"] == 0 and x["p"] is not None for x in g),
                    "hits": [
                        {
                            "rt": round(x["t"] - base_t, 3),
                            "ec": x["ec"],
                            "m": x["m"],
                            "md": x["md"],
                            "p": x["p"],
                        }
                        for x in g
                    ],
                })

        for (att, sid), rts in ol_by_h_sid.items():
            heroes[hmap[att][0]]["skills"][sid]["overlimit_rel_ts"].extend(rts)

        # 버프/디버프 수집 (내성감소 element_in vs 받피증 general_in 판별 포함)
        for src, tbl in [("ATT", "attacker_stat_sources"), ("TGT", "target_stat_sources")]:
            for r in rd(doc, tbl):
                if not r.get("selected"):
                    continue
                ec = str(r.get("element_config_id") or "")
                d = r.get("realized_delta")
                if not ec or d is None or abs(float(d)) < 1e-4:
                    continue
                for en, (hid, auuid, gr) in hmap.items():
                    if ec.startswith(str(hid)):
                        b = heroes[hid]["buffs"][ec]
                        b["where"].add(src)
                        b["pids"].add(int(r["property_id"]))
                        b["deltas"].add(round(float(d), 4))
                        b["grades"].add(gr)
                        b["count"] += 1
                        if src == "TGT":
                            b["recipients"].add("enemy")
                        else:
                            ou = str(r.get("owner_uuid") or "")
                            b["recipients"].add("self" if ou == auuid else "ally")
                        cid = str(r.get("calc_id") or "")
                        hf = hfs.get(cid)
                        if hf:
                            if hf.get("skill_id") is not None:
                                b["applied_sids"].add(int(hf["skill_id"]))
                            if src == "TGT":
                                if float(hf.get("element_in") or 0) != 0:
                                    b["hf_fields"].add("element_in")
                                if float(hf.get("general_in") or 0) != 0:
                                    b["hf_fields"].add("general_in")
                        bd_info = bdefs.get(ec, {})
                        if bd_info.get("internal_names"):
                            b["inm"] = bd_info["internal_names"]
                        if bd_info.get("skill_ids"):
                            b["trigger_sids"].add(str(bd_info["skill_ids"]))
                        if bd_info.get("total_time_values"):
                            b["durs"].add(str(bd_info["total_time_values"]))

        # 미발동 버그 확인용 마커/버프 설정 수집
        for ei in rd(doc, "effect_instances"):
            cid = str(ei.get("config_id") or "")
            for en, (hid, _, _) in hmap.items():
                if cid.startswith(str(hid)):
                    heroes[hid]["passive_markers"][f"{cid}:{ei.get('name') or ''}"] += 1

        for bc in rd(doc, "buff_configs"):
            ec = str(bc.get("element_config_id") or "")
            for en, (hid, _, _) in hmap.items():
                if ec.startswith(str(hid)) and ec not in heroes[hid]["buff_configs_seen"]:
                    heroes[hid]["buff_configs_seen"][ec] = {
                        "kind": bc.get("element_kind"),
                        "attr": bc.get("attribute_id"),
                        "time": bc.get("time"),
                    }

        print(f"[{idx:2d}/{len(log_paths)}] {lp.name} -> {run.get('party')} (DPS {run.get('dps')})")

    out_heroes: dict[str, Any] = {}
    for hid in sorted(heroes.keys()):
        he = heroes[hid]
        out_skills: dict[str, Any] = {}
        for sid, sk in sorted(he["skills"].items()):
            casts = sk["casts"]
            if not casts:
                continue
            hit_counts = Counter(len(c["hits"]) for c in casts)
            max_h = max(hit_counts.keys())
            modal_h = hit_counts.most_common(1)[0][0]

            def summarize_casts(subset: list[dict[str, Any]]) -> dict[str, Any]:
                n_h = len(subset[0]["hits"])
                with_ct = [c for c in subset if c["has_ct"]]
                durs = [c["dur"] for c in with_ct if c["dur"] is not None]

                sig_groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
                for c in subset:
                    sig = tuple((h["ec"], h["m"]) for h in c["hits"])
                    sig_groups[sig].append(c)

                variants = []
                for sig, vc in sorted(sig_groups.items(), key=lambda kv: -len(kv[1]))[:5]:
                    v_unbrk = [c for c in vc if c["unbrk"]]
                    v_ct = [c for c in vc if c["has_ct"]] or vc
                    per_hit = []
                    for i in range(n_h):
                        rts = [c["hits"][i]["rt"] for c in v_ct]
                        ps = [c["hits"][i]["p"] for c in v_unbrk if c["hits"][i]["p"] is not None]
                        h0 = vc[0]["hits"][i]
                        row = [
                            round(statistics.median(rts), 3),
                            h0["ec"],
                            h0["m"],
                            round(statistics.median(ps), 3) if ps else None,
                        ]
                        if h0["md"] is not None:
                            row.append(h0["md"])
                        per_hit.append(row)
                    tot_m = round(sum(x[2] for x in per_hit), 2)
                    tot_p = round(sum(x[3] for x in per_hit if x[3] is not None), 2) if v_unbrk else None
                    v_durs = [c["dur"] for c in vc if c["dur"] is not None]
                    v_obj: dict[str, Any] = {
                        "count": len(vc),
                        "unbrk": len(v_unbrk),
                        "grades": sorted(set(c["grade"] for c in vc)),
                        "dur_med": round(statistics.median(v_durs), 3) if v_durs else None,
                        "sum_m": tot_m,
                        "sum_p": tot_p,
                        "hits": per_hit,  # [rel_t, ecfg, mult_atk, poise(, mult_def)]
                    }
                    if hid in DEF_SCALING_HEROES:
                        v_obj["sum_md"] = round(sum(x[4] for x in per_hit if len(x) > 4), 2)
                    variants.append(v_obj)

                return {
                    "n_hits": n_h,
                    "n_casts": len(subset),
                    "dur_med": round(statistics.median(durs), 3) if durs else None,
                    "variants": variants,
                }

            sk_entry: dict[str, Any] = {
                "name": sk["skill_name"],
                "casts": len(casts),
                "hit_dist": dict(hit_counts),
                "max_prof": summarize_casts([c for c in casts if len(c["hits"]) == max_h]),
            }
            if modal_h != max_h:
                sk_entry["modal_prof"] = summarize_casts([c for c in casts if len(c["hits"]) == modal_h])
            if sk["overlimit_rel_ts"]:
                rts = sorted(sk["overlimit_rel_ts"])
                sk_entry["ol_t"] = {
                    "n": len(rts),
                    "min": rts[0],
                    "med": round(statistics.median(rts), 3),
                    "max": rts[-1],
                }
            out_skills[str(sid)] = sk_entry

        out_buffs = {}
        for ec, b in sorted(he["buffs"].items()):
            out_buffs[ec] = {
                "where": sorted(b["where"]),
                "pids": sorted(b["pids"]),
                "deltas": sorted(b["deltas"])[:12],
                "to": sorted(b["recipients"]),
                "applied_sids": sorted(b["applied_sids"])[:15],
                "trig_sids": sorted(b["trigger_sids"]),
                "durs": sorted(b["durs"]),
                "grades": sorted(b["grades"]),
                "hf": sorted(b["hf_fields"]),
                "n": b["count"],
                "inm": b["inm"],
            }

        out_heroes[str(hid)] = {
            "id": hid,
            "en": he["en"],
            "ko": he["ko"],
            "logs": len(he["logs"]),
            "grades": sorted(he["grades"]),
            "bv": sorted(he["break_values"]),
            "break_combos": dict(he["break_combos"]),
            "skills": out_skills,
            "buffs": out_buffs,
            "markers": dict(he["passive_markers"].most_common(12)),
            "buff_cfgs": he["buff_configs_seen"],
        }

    return {
        "logs_parsed": len(parsed_files),
        "logs_skipped": len(skipped_files),
        "heroes_count": len(out_heroes),
        "parsed_files": parsed_files,
        "skipped_files": skipped_files,
        "heroes": out_heroes,
    }


def write_markdown(summary: dict[str, Any], out_md: Path) -> None:
    lines = [
        f"# 전투로그 전수조사 ({summary['logs_parsed']}건 / {summary['heroes_count']}명)",
        "",
    ]
    for hid, he in summary["heroes"].items():
        lines.append(f"## [{hid}] {he['ko']} ({he['en']}) — 로그 {he['logs']}건 · 돌파 C{he['grades']}")
        lines.append(f"- `break_value`: `{he['bv']}` | `break_combos`: `{he['break_combos']}`")
        lines.append("")
        lines.append("| skill_id | 스킬명 | 시전 | 타수분포 | 대표배율 | 대표파괴 | 모션(s) | 타격시점(s) |")
        lines.append("| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :--- |")
        for sid, sk in he["skills"].items():
            v = sk["max_prof"]["variants"][0]
            ts = [round(h[0], 2) for h in v["hits"]]
            ts_str = str(ts) if len(ts) <= 10 else str(ts[:5] + ["..."] + ts[-3:])
            lines.append(
                f"| `{sid}` | {sk['name']} | {sk['casts']} | `{sk['hit_dist']}` "
                f"| {v['sum_m']}% | {v['sum_p']}% | {v['dur_med']} | `{ts_str}` |"
            )
        if he["buffs"]:
            lines.append("")
            lines.append("**버프/디버프:**")
            for ec, b in he["buffs"].items():
                lines.append(
                    f"- `{ec}` {b['where']} pid=`{b['pids']}` vals=`{b['deltas']}` "
                    f"to=`{b['to']}` hf=`{b['hf']}` dur=`{b['durs']}` | {b['inm']}"
                )
        lines.append("")
    out_md.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--logs-dir", type=Path, default=Path("logs"), help="전투로그 JSON 폴더 경로")
    parser.add_argument("--out-json", type=Path, default=Path("audit_46logs_summary.json"))
    parser.add_argument("--out-md", type=Path, default=Path("audit_46logs_report.md"))
    args = parser.parse_args()

    if not args.logs_dir.exists():
        print(f"[ERROR] 폴더를 찾을 수 없습니다: {args.logs_dir.resolve()}")
        return 1

    log_paths = sorted(args.logs_dir.rglob("*.json"))
    print(f"스캔 대상 JSON: {len(log_paths)}개 ({args.logs_dir.resolve()})")
    summary = audit_logs(log_paths)

    args.out_json.write_text(json.dumps(summary, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    write_markdown(summary, args.out_md)
    print(f"\n완료! 파싱 {summary['logs_parsed']}건 / 캐릭터 {summary['heroes_count']}명")
    print(f"  -> 업로드용 JSON: {args.out_json.resolve()} ({args.out_json.stat().st_size:,} bytes)")
    print(f"  -> 확인용 리포트: {args.out_md.resolve()} ({args.out_md.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
