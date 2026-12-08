"""Read-only multi-dimensional analytics for LLM translation error patterns and rule gaps.

Counts reflect collected/reviewed samples in this local database only — never
population error rates or model quality rankings.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict

from .schema import ORIGINS, normalized
from .taxonomy import MITIGATION_LAYERS, TAXONOMY, recommended_layers

_TAXONOMY_BY_CODE = {item["code"]: item for item in TAXONOMY}


def build_analytics_matrix(store, filters: dict | None = None) -> dict:
    """Compute Model x Dimension matrix, hotspots, rule engineering gaps, and layer coverage."""
    filters = filters or {}
    only_reviewed = str(filters.get("scope") or "").strip().lower() == "reviewed"
    pair_filter = str(filters.get("pair") or "").strip().lower()
    domain_filter = str(filters.get("domain") or "").strip().lower()
    origin_filter = str(filters.get("origin") or "").strip().lower()

    with store.connect() as conn:
        conn.execute("BEGIN")
        # 1. Case origin breakdown (grounded web/manual cases, excluding production).
        case_rows = conn.execute(
            "SELECT json_extract(body,'$.translation_origin','$.status','$.source_lang','$.target_lang','$.content_type','$.instance_kind') "
            "FROM records WHERE kind='case'"
        ).fetchall()

        # 2. Knowledge items (compact projection).
        item_fields = ("status", "entry_type", "pair", "domain", "taxonomy_code", "dimension", "label", "model_reported", "source_case_id")
        proj = ",".join("'$." + f + "'" for f in item_fields)
        item_rows = conn.execute(
            "SELECT json_extract(body," + proj + ") FROM records WHERE kind='knowledge_item'"
        ).fetchall()

        # 3. Knowledge rules (compact projection).
        rule_rows = conn.execute(
            "SELECT json_extract(body,'$.id','$.status','$.scope.pair','$.scope.domain','$.taxonomy_code',"
            "'$.prompt_guidance','$.detector','$.mitigation_layers','$.stale') "
            "FROM records WHERE kind='knowledge_rule'"
        ).fetchall()

    # Map case_id -> origin so origin filter can also scope case-synced knowledge items if requested.
    case_origins: dict[str, str] = {}
    origin_counts = {k: {"origin": k, "label": v, "total": 0, "verified": 0} for k, v in ORIGINS.items()}
    for row in case_rows:
        origin, status, src_lang, tgt_lang, ctype, ikind = json.loads(row[0])
        if ikind == "production":
            continue
        pair = f"{str(src_lang or 'unknown').lower()}>{str(tgt_lang or 'unknown').lower()}"
        if pair_filter and pair != pair_filter:
            continue
        if domain_filter and domain_filter not in str(ctype or "").lower():
            continue
        key = origin if origin in origin_counts else "unknown"
        origin_counts[key]["total"] += 1
        if status == "verified":
            origin_counts[key]["verified"] += 1

    if origin_filter:
        with store.connect() as conn:
            for cid, orig in conn.execute(
                "SELECT id, json_extract(body,'$.translation_origin') FROM records WHERE kind='case'"
            ):
                case_origins[cid] = str(orig or "unknown").lower()

    # Index rules by (pair.lower(), domain.lower(), taxonomy_code)
    rule_index: dict[tuple[str, str, str], dict] = {}
    rules_total = rules_active = rules_with_prompt = rules_with_detector = rules_engineered = 0
    for row in rule_rows:
        rid, rstatus, rpair, rdomain, rcode, pguid, det, mlayers, stale = json.loads(row[0])
        if stale or rstatus == "retired":
            continue
        if pair_filter and str(rpair or "").lower() != pair_filter:
            continue
        if domain_filter and domain_filter not in str(rdomain or "").lower():
            continue
        rules_total += 1
        if rstatus == "active":
            rules_active += 1
        has_prompt = bool(str(pguid or "").strip())
        has_det = bool(det)
        if has_prompt:
            rules_with_prompt += 1
        if has_det:
            rules_with_detector += 1
        if has_prompt or has_det:
            rules_engineered += 1
        rule_index[(str(rpair or "").lower(), str(rdomain or "").lower(), str(rcode or ""))] = {
            "id": rid,
            "status": rstatus,
            "has_prompt_guidance": has_prompt,
            "has_detector": has_det,
            "mitigation_layers": mlayers if isinstance(mlayers, list) and mlayers else recommended_layers(rcode),
        }

    items_total = 0
    items_reviewed = 0
    dim_total: Counter = Counter()
    dim_reviewed: Counter = Counter()
    model_total: Counter = Counter()
    model_reviewed: Counter = Counter()
    model_dims: dict[str, Counter] = defaultdict(Counter)
    model_subtypes: dict[str, Counter] = defaultdict(Counter)
    hotspot_groups: dict[tuple[str, str, str], dict] = {}
    layer_counts: Counter = Counter()

    for row in item_rows:
        status, etype, pair, domain, code, dim, label, model_rep, src_case_id = json.loads(row[0])
        if status == "deprecated" or etype in ("source_note", "statistical"):
            continue
        if only_reviewed and status != "reviewed":
            continue
        pair_s = str(pair or "unknown>unknown")
        domain_s = str(domain or "")
        if pair_filter and pair_s.lower() != pair_filter:
            continue
        if domain_filter and domain_filter not in domain_s.lower():
            continue
        if origin_filter:
            if src_case_id:
                if case_origins.get(src_case_id, "unknown") != origin_filter:
                    continue
            elif origin_filter == "ai":
                # Keep observed/reported items with a declared model when filtering for AI
                if etype != "observed" and not normalized(model_rep or ""):
                    continue
            else:
                continue

        items_total += 1
        is_rev = status == "reviewed"
        if is_rev:
            items_reviewed += 1

        code_s = str(code or "")
        dim_s = str(dim or (_TAXONOMY_BY_CODE.get(code_s, {}).get("dimension", "未映射")))
        label_s = str(label or (_TAXONOMY_BY_CODE.get(code_s, {}).get("label", code_s or "未映射")))
        dim_total[dim_s] += 1
        if is_rev:
            dim_reviewed[dim_s] += 1

        model_s = normalized(model_rep or "")
        if model_s:
            model_total[model_s] += 1
            if is_rev:
                model_reviewed[model_s] += 1
            model_dims[model_s][dim_s] += 1
            if code_s:
                model_subtypes[model_s][code_s] += 1

        rinfo = rule_index.get((pair_s.lower(), domain_s.lower(), code_s))
        layers = rinfo["mitigation_layers"] if rinfo else recommended_layers(code_s)
        for layer in layers:
            if layer in MITIGATION_LAYERS:
                layer_counts[layer] += 1

        if code_s:
            hkey = (pair_s, domain_s, code_s)
            entry = hotspot_groups.get(hkey)
            if entry is None:
                entry = {
                    "pair": pair_s,
                    "domain": domain_s,
                    "taxonomy_code": code_s,
                    "dimension": dim_s,
                    "label": label_s,
                    "total": 0,
                    "reviewed": 0,
                    "rule_id": rinfo["id"] if rinfo else "",
                    "rule_status": rinfo["status"] if rinfo else "none",
                    "has_prompt_guidance": rinfo["has_prompt_guidance"] if rinfo else False,
                    "has_detector": rinfo["has_detector"] if rinfo else False,
                    "mitigation_layers": layers,
                }
                hotspot_groups[hkey] = entry
            entry["total"] += 1
            if is_rev:
                entry["reviewed"] += 1

    model_matrix = []
    for model_name, count in model_total.most_common(15):
        top_subs = [
            {
                "code": sub_code,
                "label": _TAXONOMY_BY_CODE.get(sub_code, {}).get("label", sub_code),
                "count": sub_cnt,
            }
            for sub_code, sub_cnt in model_subtypes[model_name].most_common(4)
        ]
        model_matrix.append({
            "model": model_name,
            "total": count,
            "reviewed": model_reviewed[model_name],
            "by_dimension": dict(model_dims[model_name]),
            "top_subtypes": top_subs,
        })

    dimension_breakdown = [
        {"dimension": dim, "total": cnt, "reviewed": dim_reviewed[dim]}
        for dim, cnt in dim_total.most_common()
    ]
    hotspots = sorted(
        hotspot_groups.values(),
        key=lambda row: (-row["total"], -row["reviewed"], row["pair"], row["taxonomy_code"]),
    )[:25]
    gap_hotspots = [row for row in hotspots if row["rule_status"] != "active" or (not row["has_prompt_guidance"] and not row["has_detector"])]

    layer_distribution = [
        {"layer": key, "label": label, "count": layer_counts[key]}
        for key, label in MITIGATION_LAYERS.items()
    ]

    return {
        "filters": {"scope": "reviewed" if only_reviewed else "all", "pair": pair_filter, "domain": domain_filter, "origin": origin_filter},
        "summary": {
            "items_total": items_total,
            "items_reviewed": items_reviewed,
            "rules_total": rules_total,
            "rules_active": rules_active,
            "rules_with_prompt": rules_with_prompt,
            "rules_with_detector": rules_with_detector,
            "rules_engineered": rules_engineered,
            "distinct_models": len(model_total),
        },
        "origin_breakdown": list(origin_counts.values()),
        "dimension_breakdown": dimension_breakdown,
        "model_matrix": model_matrix,
        "hotspots": hotspots,
        "rule_gaps": gap_hotspots[:15],
        "layer_distribution": layer_distribution,
        "mitigation_layers": MITIGATION_LAYERS,
        "honesty": "统计仅反映当前已收录/已复核样本数量，不代表任何模型的真实错误率或全网总体分布。",
    }
