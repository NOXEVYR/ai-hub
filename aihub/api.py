# -*- coding: utf-8 -*-
"""HTTP API 路由。所有 /api/* 由 dispatch() 处理。"""
import json
import collections
import copy
import functools
import hashlib
import mimetypes
import os
import re
import shutil
import sqlite3
import time
import urllib.parse
import uuid

from . import config as cfgmod
from . import scan as asset_scan
from . import jobs, organization, organizer
from . import updater as upd
from . import management
from . import classification
from . import images as image_store, meta, recycle, media
from . import workspace as workspace_manager
from . import projects as project_manager, tool_adapters
from .db import jload

_started = time.time()


# ---------- 工具 ----------

def _json_bytes(obj, status=200):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return status, {"Content-Type": "application/json; charset=utf-8",
                    "Cache-Control": "no-store"}, body


def _err(msg, status=400):
    return _json_bytes({"error": msg}, status)


def _q(params, key, default=None):
    v = params.get(key, default)
    return v[0] if isinstance(v, list) else v


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def human_size(n):
    if n is None:
        return "-"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or u == "TB":
            return f"{n:.1f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} TB"


def _now():
    return time.time()


def value_fields(row: dict) -> dict:
    """使用价值评分与标签（公式透明可解释）。"""
    img = row.get("img_count") or 0
    days = min(row.get("days_used") or 0, 30) / 30.0
    lu = row.get("last_used")
    recency = max(0.0, 1.0 - (_now() - lu) / (180 * 86400)) if lu else 0.0
    rating = (row.get("rating") or 0) / 10.0
    score = 100 * (0.45 * min(img, 120) / 120 + 0.25 * recency + 0.15 * days + 0.15 * rating)
    age_days = (_now() - (row.get("mtime") or 0)) / 86400
    if img >= 50:
        tag = "高频核心"
    elif img >= 10:
        tag = "常用"
    elif img >= 1:
        tag = "低频"
    elif age_days > 14:
        tag = "暂无引用"
    else:
        tag = "新入库"
    return {"value_score": round(score, 1), "value_tag": tag,
            "age_days": round(age_days, 1) if row.get("mtime") else None}


def _row_json(row: dict) -> dict:
    d = dict(row)
    d["alt_paths"] = jload(d.get("alt_paths"), [])
    d["header_meta"] = jload(d.get("header_meta"), {})
    d["training_base"] = d.get("training_base") or d["header_meta"].get("ss_sd_model_name")
    d["lrank"] = d.get("lrank") or d["header_meta"].get("ss_network_dim")
    d["lalpha"] = d.get("lalpha") or d["header_meta"].get("ss_network_alpha")
    d.update(value_fields(d))
    d["size_h"] = human_size(d.get("size"))
    if d.get("last_used"):
        d["last_used_h"] = time.strftime("%Y-%m-%d", time.localtime(d["last_used"]))
    return d


def _whitelisted(path: str) -> bool:
    try:
        real = os.path.realpath(path)
    except Exception:
        return False
    real_l = real.lower().rstrip("\\")
    for root in _allowed_roots():
        r_l = os.path.realpath(root).lower().rstrip("\\")
        if real_l == r_l or real_l.startswith(r_l + os.sep):
            return True
    return False


def _allowed_roots():
    roots = [os.path.realpath(r) for r in (APP_CFG.get("scan_roots") or [])]
    roots += [os.path.realpath(r) for r in (APP_CFG.get("output_roots") or [])]
    ai_root = APP_CFG.get("ai_root")
    if ai_root:
        roots.append(os.path.realpath(ai_root))
    return roots


APP_DB = None
APP_CFG = {}


# ---------- 路由 ----------

def _source_scope(cfg, kind='scan', column='path'):
    return asset_scan.source_scope(cfg, kind, column)


def _workspace_request_error(cfg, body):
    expected = body.get('_workspace_root') if isinstance(body, dict) else None
    if isinstance(body, dict) and '_workspace_root' in body and (not isinstance(expected, str) or
            cfgmod._key(expected) != cfgmod._key(cfg.get('ai_root') or '')):
        return _err('工作环境已切换，请刷新页面后重新操作。', 409)
    return None


def _model_mutation(handler):
    @functools.wraps(handler)
    def locked(db, cfg, params, body):
        # Workspace/source saves use this lock as well: scope validation and
        # mutation are one operation, including single-model network checks.
        with organization.LOCK:
            return handler(db, cfg, params, body)
    return locked


def _scoped_model(db, cfg, mid):
    scope, args = _source_scope(cfg)
    return db.one('SELECT * FROM models WHERE rowid_pk=? AND ' + scope, [mid] + args)


def _current_usage(db, cfg, rows):
    if cfg.get('workspace_managed') is not True:
        return rows
    scope, args = _source_scope(cfg, 'output', 'i.path')
    usage = {r['model_path']: dict(r) for r in db.query(
        'SELECT r.model_path,COUNT(DISTINCT i.path) img_count,'
        'COUNT(DISTINCT CAST(i.mtime/86400 AS INTEGER)) days_used,'
        'MAX(i.mtime) last_used,MIN(i.mtime) first_used '
        'FROM img_refs r JOIN images i ON i.path=r.image_path WHERE ' + scope +
        ' GROUP BY r.model_path', args)}
    return [{**row, **{field: usage.get(row['path'], {}).get(field, 0 if field in ('img_count', 'days_used') else None)
                      for field in ('img_count', 'days_used', 'last_used', 'first_used')}} for row in rows]


def _scoped_models(db, cfg):
    scope, args = _source_scope(cfg)
    return _current_usage(db, cfg, db.query('SELECT * FROM models WHERE ' + scope, args))


def overview(db, cfg, params, body):
    parts = []
    roots = cfg.get("scan_roots") or []
    for r in roots:
        row = db.one("SELECT * FROM dirs WHERE path=?", (os.path.realpath(r),))
        name = os.path.basename(r.rstrip("\\"))
        aliases = [a for a, t in (cfg.get("aliases") or {}).items()
                   if os.path.realpath(a).lower() == r.lower()]
        parts.append({
            "name": name,
            "alias": aliases[0] if aliases else None,
            "path": r,
            "size": row["size"] if row else 0,
            "files": row["file_count"] if row else 0,
            "dirs": row["dir_count"] if row else 0,
            "size_h": human_size(row["size"] if row else 0),
        })
    # Source cards can overlap; aggregate file paths once for the active scope.
    file_scope, file_args = _source_scope(cfg)
    if cfg.get('workspace_managed') is not True:
        cover = asset_scan.minimal_roots([os.path.realpath(r) for r in roots])
        totals = [p for p in parts if os.path.realpath(p['path']) in cover]
        total_size = sum(p['size'] for p in totals)
        total_files = sum(p['files'] for p in totals)
        unique_size = int(db.get_meta('unique_size') or 0)
    else:
        totals = db.one('SELECT COUNT(*) files,COALESCE(SUM(size),0) bytes FROM files WHERE ' + file_scope, file_args)
        total_size, total_files = totals['bytes'], totals['files']
        linked = db.one("SELECT COALESCE(SUM(size),0)-COALESCE(SUM(unique_bytes),0) redundant FROM "
                        "(SELECT SUM(size) size,MAX(size) unique_bytes FROM files WHERE category='model' AND inode<>'' AND " +
                        file_scope + ' GROUP BY inode)', file_args)
        unique_size = total_size - linked['redundant']

    model_scope, model_args = _source_scope(cfg)
    image_scope, image_args = _source_scope(cfg, 'output')
    state_counts = {r["update_state"]: r["c"] for r in
                    db.query("SELECT update_state, COUNT(*) c FROM models WHERE " + model_scope + " GROUP BY update_state", model_args)}
    img_stats = db.one("SELECT COUNT(*) n, SUM(has_meta) m FROM images WHERE " + image_scope, image_args)
    ref_model_scope, ref_model_args = _source_scope(cfg, column='m.path')
    ref_image_scope, ref_image_args = _source_scope(cfg, 'output', 'i.path')
    ref_stats = db.one('SELECT COUNT(DISTINCT r.model_path) models,COUNT(*) refs FROM img_refs r '
                       'JOIN images i ON i.path=r.image_path JOIN models m ON m.path=r.model_path WHERE ' +
                       ref_model_scope + ' AND ' + ref_image_scope, ref_model_args + ref_image_args)
    ghost = [dict(row) for row in db.query('SELECT r.filename,r.role,COUNT(*) count FROM img_refs r JOIN images i ON i.path=r.image_path '
                     'WHERE r.model_path IS NULL AND ' + ref_image_scope + ' GROUP BY r.filename,r.role '
                     'ORDER BY count DESC,r.filename', ref_image_args)]
    disk_root = cfg.get("ai_root") or cfgmod.APP_DIR
    disk = shutil.disk_usage(disk_root if os.path.isdir(disk_root) else cfgmod.APP_DIR)
    pending = db.one("SELECT COUNT(*) c FROM models WHERE update_state IN ('available','maybe') AND " + model_scope, model_args)["c"]
    all_models = _scoped_models(db, cfg)
    facts = classification.FileFacts()
    categories = classification.decorate(all_models, management.catalog(cfg), db.query("SELECT * FROM model_labels"), facts)
    distinct = classification.deduplicate_models(all_models, facts)
    supported = [r for r in distinct if not categories[r['rowid_pk']]['model_evidence_pending']]
    top_used = [_row_json(r) for r in sorted((r for r in supported if r.get('img_count')),
                key=lambda r: r.get('img_count') or 0, reverse=True)[:8]]
    recent = [_row_json(r) for r in sorted((r for r in supported if not r.get('missing') and facts.isfile(r['path'])),
                key=lambda r: r.get('mtime') or 0, reverse=True)[:8]]
    mtype_counts = collections.Counter(categories[r['rowid_pk']]['model_role'] for r in distinct)
    family_counts = collections.Counter(categories[r['rowid_pk']]['architecture'] or '未知' for r in distinct).most_common(12)
    central_counts = collections.Counter(categories[r['rowid_pk']]['model_role'] for r in distinct if categories[r['rowid_pk']]['scope']=='central')
    for items in (top_used, recent):
        for item in items:
            item['classification'] = categories[item['rowid_pk']]

    return _json_bytes({
        "ai_root": cfg.get("ai_root"),
        "workspace": cfgmod.workspace_status(cfg),
        "disk": {"total": disk.total, "free": disk.free, "used_pct": round(100 * disk.used / disk.total, 1)},
        "parts": parts, "total_size": total_size, "total_size_h": human_size(total_size),
        "unique_size": unique_size,
        "unique_size_h": human_size(unique_size),
        "total_files": total_files,
        "model_count": sum(mtype_counts.values()),
        "functional_categories": classification.facets(distinct, categories),
        "central_counts": central_counts,
        "model_evidence_pending": sum(categories[r["rowid_pk"]]["model_evidence_pending"] for r in distinct),
        "indexed_records": len(all_models), "unique_model_files": len(distinct),
        "registered_models": sum(categories[r['rowid_pk']]['registered'] for r in distinct),
        "classification_pending": sum(categories[r['rowid_pk']]['classification_pending'] for r in distinct),
        "mtype_counts": mtype_counts, "family_counts": family_counts,
        "state_counts": state_counts, "pending_updates": pending,
        "image_count": img_stats["n"] or 0, "image_with_meta": img_stats["m"] or 0,
        "used_models": ref_stats["models"] or 0, "ref_count": ref_stats["refs"] or 0,
        "ghost_refs": ghost[:12], "ghost_count": len(ghost),
        "scan_at": db.get_meta("scan_at"), "image_scan_at": db.get_meta("image_scan_at"),
        "update_check_at": db.get_meta("update_check_at"),
        "top_used": top_used, "recent_models": recent,
        "uptime_s": int(_now() - _started),
    })


def model_governance_report(db, cfg, params, body):
    """Explicit metadata diagnostic; never refreshes or rewrites the index."""
    from . import model_governance
    def number(key, default, minimum, maximum):
        value = params.get(key, str(default))
        if isinstance(value, list):
            if len(value) != 1:
                raise ValueError('查询参数不能重复。')
            value = value[0]
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,16}', value):
            raise ValueError('诊断分页参数无效。')
        result = int(value)
        if not minimum <= result <= maximum:
            raise ValueError('诊断分页参数超出范围。')
        return result
    def binding(current):
        scope, args = _source_scope(current)
        payload = [current.get('ai_root'), current.get('workspace_managed'), scope, args]
        token = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode('utf-8')).hexdigest()
        return scope, args, token
    try:
        limit = number('limit', 1000, 1, model_governance.MAX_ROWS)
        after = number('after_id', 0, 0, 9007199254740991)
        with organization.LOCK:
            scope, args, token = binding(cfg)
            if after and _q(params, 'scope_token') != token:
                return _err('诊断来源已变化或续读凭据缺失，请从首批重新核对。', 409)
            rows = db.query('SELECT rowid_pk,path,filename,size,missing FROM models WHERE (' + scope +
                            ') AND rowid_pk>? ORDER BY rowid_pk LIMIT ?', args + [after, limit + 1])
        more = len(rows) > limit
        report = model_governance.build_report(rows[:limit])
        with organization.LOCK:
            if binding(cfg)[2] != token:
                return _err('诊断期间工作环境或来源发生变化，请重新核对。', 409)
        report['coverage'] = {'kind': 'current_source_index_batch', 'after_id': after, 'limit': limit,
                              'has_more': more, 'next_after_id': rows[limit - 1]['rowid_pk'] if more else None,
                              'scope_token': token, 'whole_scope': after == 0 and not more,
                              'cross_batch_totals_supported': False,
                              'unavailable_sources_included': cfg.get('workspace_managed') is not True}
        return _json_bytes(report)
    except ValueError as error:
        return _err(str(error))


def models_list(db, cfg, params, body):
    domain, purpose = _q(params, "domain"), _q(params, "purpose")
    if domain and domain not in classification.DOMAINS:
        return _err("未知的功能分类")
    if purpose and purpose not in classification.PURPOSES:
        return _err("未知的 LoRA 用途")
    scope, args = _source_scope(cfg)
    conds = [scope]
    if _q(params, "ids") is not None:
        ids = [int(value) for value in str(_q(params, "ids")).split(",") if value.isdigit()][:500]
        conds.append("rowid_pk IN (" + ",".join("?" for _ in ids) + ")" if ids else "0=1")
        args += ids
    st = _q(params, "state")
    if st == "pending":
        conds.append("update_state IN ('available','maybe')")
    elif st == "unchecked":
        conds.append("update_state='unchecked'")
    elif st:
        conds.append("update_state=?"); args.append(st)
    if cfg.get('workspace_managed') is not True:
        if _q(params, 'usage') == 'unused':
            conds.append('(img_count IS NULL OR img_count=0)')
        elif _q(params, 'usage') == 'used':
            conds.append('img_count>0')
    q = _q(params, "q")
    if q:
        conds.append("(filename LIKE ? OR IFNULL(trigger_words,'') LIKE ? OR IFNULL(source_url,'') LIKE ? OR COALESCE(training_base,header_meta,'') LIKE ? OR IFNULL(family,'') LIKE ?)")
        args += [f"%{q}%"] * 5
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    sort_map = {
        "mtime": "mtime DESC", "size": "size DESC", "name": "filename COLLATE NOCASE ASC",
        "usage": "img_count DESC", "score": "img_count DESC", "family": "family, filename",
    }
    order = sort_map.get(_q(params, "sort") or "", "mtime DESC")
    page = max(1, _int(_q(params, "page"), 1))
    size = min(200, max(10, _int(_q(params, "size"), 50)))
    all_rows = _scoped_models(db, cfg)
    facts = classification.FileFacts()
    categories = classification.decorate(all_rows, management.catalog(cfg), db.query("SELECT * FROM model_labels"), facts)
    rows = _current_usage(db, cfg, db.query(f"SELECT * FROM models {where} ORDER BY {order}, rowid_pk", args))
    if cfg.get('workspace_managed') is True:
        if _q(params, 'usage') in ('used', 'unused'):
            used = _q(params, 'usage') == 'used'
            rows = [row for row in rows if bool(row['img_count']) == used]
        if _q(params, 'sort') in ('usage', 'score'):
            rows.sort(key=lambda row: row['img_count'], reverse=True)
    kind = _q(params, "kind")
    base_roles = {"Checkpoint", "Diffusion", "LLM", "TTS", "Package"}
    if kind in ("core", "base", "components"):
        roles = {"Checkpoint", "Diffusion", "LoRA"} if kind == "core" else base_roles
        if kind == "components":
            rows = [r for r in rows if categories[r["rowid_pk"]]["model_role"] not in base_roles | {"LoRA"}]
        else:
            rows = [r for r in rows if categories[r["rowid_pk"]]["model_role"] in roles]
    for parameter, field in (("type", "model_role"), ("family", "architecture"), ("scope", "scope")):
        selected = _q(params, parameter)
        if parameter == "family" and selected and selected.casefold() in {"unknown", "unconfirmed", "未知", "待确认"}:
            selected = "未确认"
        if selected:
            rows = [r for r in rows if str(categories[r["rowid_pk"]].get(field) or "Unknown").casefold() == selected.casefold()]
    intake = _q(params, "intake")
    if intake not in (None, "", "indexed", "registered", "pending"):
        return _err("未知的入库状态")
    if intake == "registered":
        rows = [r for r in rows if categories[r["rowid_pk"]].get("registered")]
    elif intake == "pending":
        rows = [r for r in rows if categories[r["rowid_pk"]].get("classification_pending")]
    if domain:
        rows = [r for r in rows if categories[r["rowid_pk"]]["domain"] == domain]
    rows = classification.deduplicate_models(rows, facts)
    purpose_counts = collections.Counter(p for r in rows for p in categories[r["rowid_pk"]]["purposes"])
    if purpose:
        rows = [r for r in rows if purpose in categories[r["rowid_pk"]]["purposes"]]
    total = len(rows)
    page = min(page, max(1, (total + size - 1) // size))
    items = [_row_json(r) for r in rows[(page - 1) * size:page * size]]
    for it in items:
        it["missing"] = int(not facts.isfile(it["path"]))
        it["partition"] = _partition_of(cfg, it["path"])
        it["classification"] = categories[it["rowid_pk"]]
    scope_rows = classification.deduplicate_models([r for r in all_rows if not _q(params, "scope") or categories[r["rowid_pk"]]["scope"] == _q(params, "scope")], facts)
    facet_rows = [r for r in scope_rows if not domain or categories[r["rowid_pk"]]["domain"] == domain]
    facets = {
        "types": sorted({categories[r["rowid_pk"]]["model_role"] for r in facet_rows}),
        "families": sorted({categories[r["rowid_pk"]]["architecture"] for r in facet_rows if categories[r["rowid_pk"]]["architecture"]}, key=str.casefold),
        "domains": classification.facets(scope_rows, categories),
        "purposes": [{"id": key, "label": value, "count": purpose_counts[key]} for key, value in classification.PURPOSES.items()],
        "options": classification_options(),
    }
    return _json_bytes({"total": total, "page": page, "size": size,
                        "items": items, "facets": facets})


def _find_preview(path: str):
    """模型同名预览图约定：stem.preview.png / stem.png / stem.jpg / stem.webp。"""
    base, _ = os.path.splitext(path)
    for cand in (base + ".preview.png", base + ".png", base + ".jpg", base + ".jpeg", base + ".webp"):
        if os.path.isfile(cand):
            return cand
    return None


def model_detail(db, cfg, params, body):
    mid = _int(params.get("id"))
    scope, args = _source_scope(cfg)
    row = db.one("SELECT * FROM models WHERE rowid_pk=? AND " + scope, [mid] + args)
    if not row:
        return _err("model not found", 404)
    d = _row_json(_current_usage(db, cfg, [row])[0])
    d["preview_path"] = _find_preview(d["path"])
    # 相关图片
    image_scope, image_args = _source_scope(cfg, 'output', 'i.path')
    image_where = ' FROM img_refs r JOIN images i ON i.path=r.image_path WHERE r.model_path=? AND ' + image_scope
    d['images'] = [{'path': r['image_path'], 'role': r['role']} for r in db.query(
        'SELECT r.image_path,r.role' + image_where + ' ORDER BY 1 DESC LIMIT 24', [row['path']] + image_args)]
    d['image_total'] = db.one('SELECT COUNT(*) c' + image_where, [row['path']] + image_args)['c']
    # 重复/多入口
    dups = []
    if d.get("size"):
        for r in db.query("SELECT path, filename, mtype, scope FROM models WHERE size=? AND path!=? LIMIT 10",
                          (d["size"], d["path"])):
            dups.append({"path": r["path"], "filename": r["filename"], "same_name": r["filename"] == d["filename"]})
    d["duplicates"] = dups
    # 面包屑（分区归属）
    d["partition"] = _partition_of(cfg, d["path"])
    d["audit"] = management.audit_for_model(cfg, d)
    labels = db.one("SELECT * FROM model_labels WHERE model_path=?", (d["path"],))
    d["classification"] = classification.decorate(db.query("SELECT * FROM models"), management.catalog(cfg), db.query("SELECT * FROM model_labels"))[mid]
    d["classification_options"] = classification_options()
    return _json_bytes(d)


def classification_options():
    return {"domains": classification.DOMAINS, "purposes": classification.PURPOSES,
            "scopes": classification.SCOPES, "roles": classification.MODEL_ROLES}


@_model_mutation
def models_classify(db, cfg, params, body):
    error = _workspace_request_error(cfg, body)
    if error:
        return error
    if not isinstance(body, dict) or not isinstance(body.get("ids"), list):
        return _err("请选择需要分类的模型")
    ids = body["ids"]
    if not ids or len(ids) > 200 or any(type(i) is not int or i < 1 for i in ids):
        return _err("每次请选择 1 至 200 个有效模型")
    ids = list(dict.fromkeys(ids))
    if set(body) - {"ids", "domain", "purposes", "reset", "scope", "model_role", "architecture", "preview", "_workspace_root"}:
        return _err("不支持的分类字段")
    if "reset" in body and type(body["reset"]) is not bool:
        return _err("恢复自动分类参数无效")
    if "preview" in body and type(body["preview"]) is not bool:
        return _err("分类预览参数无效")
    if not any(key in body for key in ("domain", "purposes", "scope", "model_role", "architecture")) and not body.get("reset"):
        return _err("请选择要调整的分类")
    domain = body.get("domain")
    if domain is not None and (not isinstance(domain, str) or domain not in classification.DOMAINS):
        return _err("未知的功能分类")
    purposes = body.get("purposes")
    if purposes is not None and (not isinstance(purposes, list) or len(purposes) > len(classification.PURPOSES)
                                or any(not isinstance(p, str) or p not in classification.PURPOSES for p in purposes)):
        return _err("未知的 LoRA 用途")
    if purposes and "uncategorized" in purposes and len(set(purposes)) > 1:
        return _err("待补充不能与其他用途同时选择")
    for field, choices in (("scope", classification.SCOPES), ("model_role", classification.MODEL_ROLES)):
        if body.get(field) is not None and (not isinstance(body[field], str) or body[field] not in choices):
            return _err("未知的分类字段：" + field)
    architecture = body.get("architecture")
    if architecture is not None and (not isinstance(architecture, str) or not 1 <= len(architecture.strip()) <= 120 or any(ord(c) < 32 for c in architecture)):
        return _err("架构需为 1 至 120 字符的说明")
    with db.lock:
        scope, scope_args = _source_scope(cfg)
        rows = db.query('SELECT path,mtype FROM models WHERE rowid_pk IN (' + ','.join('?' for _ in ids) + ') AND ' + scope, ids + scope_args)
        if len(rows) != len(ids):
            return _err("部分模型已不在索引中，请刷新后重试", 404)
        all_models = _scoped_models(db, cfg)
        labels = db.query("SELECT * FROM model_labels")
        context = classification.classification_context(all_models, management.catalog(cfg), labels)
        pending = []
        for row in rows:
            effective = classification.context_for(context, row["path"])
            model, audit = effective["model"], effective["audit"]
            value = {"domain": None, "purposes": None, **effective["manual"]}
            if body.get("reset"):
                value = {}
            else:
                for field in ("domain", "scope", "model_role", "architecture"):
                    if field in body:
                        value[field] = body[field].strip() if isinstance(body[field], str) else None
                if "purposes" in body and classification.classify(model,audit,value)["model_role"] == "LoRA":
                    value["purposes"] = json.dumps(list(dict.fromkeys(purposes)), ensure_ascii=False) if purposes is not None else None
            identity = classification.file_identity(row["path"])
            keys = {classification.path_key(p) for p in [row["path"], model.get("path"), *model.get("compatibility_paths", [])] if p}
            alias_paths = {row["path"]}
            for label in labels:
                candidate = label["model_path"]
                candidate_identity = classification.file_identity(candidate)
                if candidate_identity:
                    if identity and candidate_identity == identity:
                        alias_paths.add(candidate)
                elif classification.path_key(candidate) in keys:
                    alias_paths.add(candidate)
            pending.append((model,audit,value,alias_paths,effective["manual"]))
        if body.get("preview"):
            return _json_bytes({"preview":True,"items":[{"name":m["filename"],"before":classification.classify(m,a,old),"after":classification.classify(m,a,v)} for m,a,v,paths,old in pending],"asset_files_modified":False})
        with db.conn:
            for model,audit,value,paths,old in pending:
                for path in paths:
                    if body.get("reset"):
                        db.conn.execute("DELETE FROM model_labels WHERE model_path=?", (path,))
                    else:
                        db.conn.execute("INSERT INTO model_labels(model_path,domain,purposes,updated_at,scope,model_role,architecture) VALUES(?,?,?,?,?,?,?) "
                                        "ON CONFLICT(model_path) DO UPDATE SET domain=excluded.domain,purposes=excluded.purposes,updated_at=excluded.updated_at,scope=excluded.scope,model_role=excluded.model_role,architecture=excluded.architecture",
                                        (path, value.get("domain"), value.get("purposes"), time.strftime("%Y-%m-%d %H:%M:%S"), value.get("scope"), value.get("model_role"), value.get("architecture")))
    return _json_bytes({"ok": True, "updated": len(rows)})


def _partition_of(cfg, path):
    path_l = (path or "").lower()
    for r in cfg.get("scan_roots") or []:
        if path_l.startswith(os.path.realpath(r).lower() + os.sep):
            return os.path.basename(r.rstrip("\\"))
    return None


@_model_mutation
def model_set_source(db, cfg, params, body):
    error = _workspace_request_error(cfg, body)
    if error:
        return error
    mid = _int(params.get("id"))
    row = _scoped_model(db, cfg, mid)
    if not row:
        return _err("model not found", 404)
    url = (body or {}).get("url", "").strip()
    if url:
        # 顺手登记
        reg = upd._load_registry()
        reg[(row["filename"] or "").lower()] = url
        upd.save_registry(reg)
        db.upsert_model({"path": row["path"], "source_url": url,
                         "source_type": "manual", "source_conf": "manual",
                         "update_state": "unchecked", "check_error": None})
    else:
        db.upsert_model({"path": row["path"], "source_url": None,
                         "source_type": None, "source_conf": None, "update_state": "unchecked"})
    return _json_bytes({"ok": True})


@_model_mutation
def model_check(db, cfg, params, body):
    error = _workspace_request_error(cfg, body)
    if error:
        return error
    mid = _int(params.get("id"))
    row = _scoped_model(db, cfg, mid)
    if not row:
        return _err("model not found", 404)
    ck = upd.Checker(db, cfg)
    res = ck.check_one(dict(row))
    fresh = db.one("SELECT * FROM models WHERE rowid_pk=?", (mid,))
    return _json_bytes({"result": res, "model": _row_json(fresh)})


@_model_mutation
def model_edit(db, cfg, params, body):
    error = _workspace_request_error(cfg, body)
    if error:
        return error
    mid = _int(params.get("id"))
    row = _scoped_model(db, cfg, mid)
    if not row:
        return _err("model not found", 404)
    upd_model = {"path": row["path"]}
    if body and "rating" in body:
        upd_model["rating"] = max(0, min(10, _int(body["rating"], 0)))
    if body and "notes" in body:
        upd_model["notes"] = str(body["notes"])[:2000]
    db.upsert_model(upd_model)
    return _json_bytes({"ok": True})


@_model_mutation
def check_updates_start(db, cfg, params, body):
    error = _workspace_request_error(cfg, body)
    if error:
        return error
    if jobs.running("check-updates"):
        return _err("更新检查已在运行", 409)
    b = body or {}
    jobs.run_update_check(db, cfg, scope=b.get("scope", "all"), limit=_int(b.get("limit"), 0))
    return _json_bytes({"ok": True})


def check_updates_cancel(db, cfg, params, body):
    """Request cooperative cancellation of exactly one model-check job.

    This does not change model data or release activity admission. It deliberately
    avoids the model mutation lock: a stop request must remain usable while the
    worker is waiting on a network response or a completed write. The worker owns
    its final state and gate release. Existing HTTP Host/Origin checks still apply.
    """
    if (not isinstance(body, dict) or set(body) != {'job_id'} or
            not isinstance(body.get('job_id'), str) or
            not re.fullmatch(r'[0-9a-f]{32}', body['job_id'])):
        return _json_bytes({'error': '请刷新任务状态后取消当前检查。',
                            'code': 'invalid_request'}, 400)
    result = jobs.request_cancel('check-updates', body['job_id'])
    job = result.get('job') or {}
    value = dict(result, job_id=body['job_id'], status=job.get('status'),
                 cancel_requested=bool(job.get('cancel_requested')))
    if result.get('reason') in {'requested', 'already_requested', 'not_running'}:
        return _json_bytes(value)
    value.update(error='检查任务已变化，请刷新后再操作。', code='job_changed')
    return _json_bytes(value, 409)


def media_list(db, cfg, params, body):
    try:
        return _json_bytes(media.listing(db, cfg, params))
    except media.MediaError as error:
        return _err(str(error), error.status)


def images_list(db, cfg, params, body):
    scope, scope_args = _source_scope(cfg, 'output', 'i.path')
    conds, args = [scope], list(scope_args)
    q = _q(params, "q")
    if q:
        conds.append("(i.name LIKE ? OR IFNULL(i.prompt,'') LIKE ?)")
        args += [f"%{q}%"] * 2
    model_path = _q(params, "model")
    if model_path:
        conds.append("EXISTS (SELECT 1 FROM img_refs r JOIN models m ON m.path=r.model_path WHERE r.image_path=i.path AND (r.model_path=? OR m.filename LIKE ?))")
        args += [model_path, "%" + model_path + "%"]
    d = _q(params, "dir")
    if d:
        conds.append("(i.parent=? OR substr(i.parent,1,?)=?)")
        directory = d.rstrip("\\/")
        prefix = directory + os.sep
        args += [directory, len(prefix), prefix]
    if _q(params, "only_meta") == "1":
        conds.append("i.has_meta=1")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    page = max(1, _int(_q(params, "page"), 1))
    size = min(120, max(12, _int(_q(params, "size"), 48)))
    total = db.one(f"SELECT COUNT(*) c FROM images i {where}", args)["c"]
    order = "ASC" if _q(params, "sort") == "oldest" else "DESC"
    rows = db.query(f"SELECT * FROM images i {where} ORDER BY i.mtime {order},i.path LIMIT ? OFFSET ?",
                    args + [size, (page - 1) * size])
    items = []
    for r in rows:
        item = dict(r)
        item["loras"] = jload(item.get("loras"), [])
        item["others"] = jload(item.get("others"), [])
        item["model_refs"] = jload(item.get("model_refs"), [])
        items.append(item)
    dirs = [r["parent"] for r in db.query("SELECT DISTINCT parent FROM images i WHERE " + scope + " LIMIT 400", scope_args)]
    return _json_bytes({"total": total, "page": page, "size": size, "items": items, "dirs": dirs})


def image_delete(db, cfg, params, body):
    body = body if isinstance(body, dict) else {}
    path = body.get("path")
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        return _err("请选择图库中的图片。")
    real = os.path.realpath(path)
    roots = [os.path.normcase(os.path.realpath(root)) for root in cfg.get("output_roots", [])]
    normalized = os.path.normcase(real)
    if not any(normalized.startswith(root.rstrip("\\/") + os.sep) for root in roots):
        return _err("仅可删除已配置出图目录中的图库图片。", 403)
    if os.path.splitext(real)[1].lower() not in meta.IMAGE_EXTS or os.path.islink(path):
        return _err("仅可删除普通图片文件。", 403)
    if jobs.running("scan") or not db.asset_lock.acquire(blocking=False):
        return _err("正在刷新索引，请扫描完成后再删除。", 409)
    try:
        row = db.one("SELECT * FROM images WHERE path=?", (path,))
        if not row:
            return _err("该图片已不在图库中，请刷新页面。", 404)
        try:
            current = os.stat(real)
        except OSError:
            return _err("图片已移动或不存在，请刷新索引。", 404)
        if not os.path.isfile(real):
            return _err("该路径不是普通图片文件。", 403)
        if (body.get("size") != row["size"] or body.get("mtime") != row["mtime"] or
                current.st_size != row["size"] or abs(current.st_mtime - row["mtime"]) > 0.000001):
            return _err("图片在页面打开后已变化，请刷新索引后重新选择。", 409)
        try:
            recycle.recycle_file(real)
        except OSError as error:
            return _err(str(error), 409)
        with db.lock:
            db.conn.execute("DELETE FROM img_refs WHERE image_path=?", (path,))
            db.conn.execute("DELETE FROM images WHERE path=?", (path,))
            file_row = db.one("SELECT path,parent,size FROM files WHERE path=?", (real,))
            if file_row:
                db.conn.execute("DELETE FROM files WHERE path=?", (real,))
                parent = file_row["parent"]
                while parent:
                    db.conn.execute("UPDATE dirs SET size=MAX(0,size-?),file_count=MAX(0,file_count-1) WHERE path=?", (file_row["size"], parent))
                    ancestor = os.path.dirname(parent)
                    if ancestor == parent:
                        break
                    parent = ancestor
                size = max(0, int(db.get_meta("unique_size") or 0) - file_row["size"])
                db.set_meta("unique_size", str(size))
            image_store.recompute_usage(db)
            image_store.refresh_ghost_refs(db)
            db.commit()
        return _json_bytes({"ok": True, "path": path, "destination": "windows_recycle_bin"})
    finally:
        db.asset_lock.release()


def usage_ranking(db, cfg, params, body):
    mtype = _q(params, "type") or "LoRA"
    limit = min(100, max(5, _int(_q(params, "limit"), 30)))
    items = _classified_rows(db,cfg)
    items = [r for r in items if r['classification']['model_role']==mtype and not r['missing']]
    rows = sorted(items,key=lambda r:r.get('img_count') or 0,reverse=True)[:limit]
    unused = sorted([r for r in items if not r.get('img_count')],key=lambda r:r.get('mtime') or 0,reverse=True)[:20]
    return _json_bytes({"type":mtype,"ranking":rows,"unused":unused})


def _classified_rows(db,cfg):
    rows = _scoped_models(db, cfg)
    categories = classification.decorate(rows,management.catalog(cfg),db.query('SELECT * FROM model_labels'))
    return [{**_row_json(row),'classification':categories[row['rowid_pk']]} for row in classification.deduplicate_models(rows)]


def llm_list(db, cfg, params, body):
    items = [r for r in _classified_rows(db,cfg) if not r['missing'] and r['classification']['model_role'] in ('LLM','TTS','Package')]
    for it in items:
        import aihub.meta as meta
        info = meta.llm_info(it["filename"])
        it["quant"] = info["quant"]
        it["params"] = info["params"]
    return _json_bytes({"items": items})


def tree(db, cfg, params, body):
    path = _q(params, "path") or cfg.get("ai_root")
    real = os.path.realpath(path)
    if not _whitelisted(real):
        return _err("path not allowed", 403)
    drow = db.one("SELECT * FROM dirs WHERE path=?", (real,))
    subdirs = [dict(r) for r in db.query(
        "SELECT path, name, size, file_count, dir_count, ignored FROM dirs WHERE parent=? ORDER BY name",
        (real,))]
    for d in subdirs:
        d["size_h"] = human_size(d["size"])
    files = [dict(r) for r in db.query(
        "SELECT path, name, ext, size, mtime, category, mtype FROM files WHERE parent=? "
        "ORDER BY category, name LIMIT 1000", (real,))]
    for f in files:
        f["size_h"] = human_size(f["size"])
    crumb = []
    acc = ""
    for seg in re.split(r"[\\/]+", real):
        if not seg:
            continue
        acc = (acc + "\\" + seg) if acc else seg
        crumb.append({"name": seg, "path": acc})
    return _json_bytes({"path": real, "dir": dict(drow) if drow else None,
                        "subdirs": subdirs, "files": files, "crumb": crumb})


def files_search(db, cfg, params, body):
    q = _q(params, "q") or ""
    if len(q) < 2:
        return _json_bytes({"items": []})
    cat = _q(params, "category")
    conds, args = ["name LIKE ?"], [f"%{q}%"]
    if cat:
        conds.append("category=?"); args.append(cat)
    rows = db.query(f"SELECT path, name, size, mtime, category, mtype FROM files WHERE {' AND '.join(conds)} "
                    "ORDER BY size DESC LIMIT 200", args)
    items = [dict(r) for r in rows]
    for it in items:
        it["size_h"] = human_size(it["size"])
    return _json_bytes({"items": items})


def duplicates(db, cfg, params, body):
    rows = db.query(
        "SELECT size, COUNT(*) c, MIN(filename) fname FROM models WHERE size > 100000000 AND missing=0 "
        "GROUP BY size HAVING c > 1 ORDER BY size*c DESC LIMIT 60")
    items = []
    for r in rows:
        files = db.query("SELECT path, filename, mtype, family, scope FROM models WHERE size=? AND missing=0",
                         (r["size"],))
        items.append({"size": r["size"], "size_h": human_size(r["size"]),
                      "files": [dict(f) for f in files],
                      "same_name": len({f["filename"] for f in files}) == 1})
    return _json_bytes({"items": items})


def scan_start(db, cfg, params, body):
    with organization.LOCK:
        if organization.busy():
            return _err("扫描或整理正在运行，请完成后再试", 409)
        if not cfgmod.workspace_status(cfg)["available"]:
            return _err("资产目录不可用，请先设置安全区")
        try:
            asset_scan.validate_scan_roots(cfg)
        except asset_scan.ScanSourceError as exc:
            return _err(str(exc), 409)
        jobs.run_full_pipeline(db, cfg)
        return _json_bytes({"ok": True})


def jobs_status(db, cfg, params, body):
    return _json_bytes({"jobs": jobs.get_jobs()})


def settings_detect(db, cfg, params, body):
    requested = body.get("ai_root") if isinstance(body, dict) else None
    try:
        ai_root = cfgmod.validate_asset_root(requested)
        layout = cfgmod.detect_layout(ai_root)
        return _json_bytes({**layout, "ai_root": ai_root,
                            "output_roots": cfgmod.detect_output_roots([ai_root]),
                            "catalog_dir": os.path.join(ai_root, "00_Management", "Catalogs")})
    except (ValueError, OSError) as e:
        return _err(str(e))


def settings_get(db, cfg, params, body):
    c = json.loads(json.dumps(cfg))  # deep copy
    tok = (c.get("network") or {}).get("civitai_token")
    if tok:
        c["network"]["civitai_token"] = tok[:4] + "****" if len(tok) > 4 else "****"
    return _json_bytes(c)


def _save_live(cfg, updated):
    cfgmod.save_config(updated)
    cfg.clear()
    cfg.update(updated)
    if APP_CFG is not cfg:
        APP_CFG.clear()
        APP_CFG.update(cfg)


def settings_post(db, cfg, params, body):
    if not isinstance(body, dict):
        return _err("invalid body")
    with organization.LOCK:
        if organization.busy():
            return _err("扫描或整理期间不能更改范围", 409)
        updated = json.loads(json.dumps(cfg))
        for key in ("ai_root", "scan_roots", "output_roots", "scan_exclude_paths", "aliases", "catalog_dir",
                    "ignore_dirs", "network"):
            if key in body:
                updated[key] = body[key]
        try:
            if "ai_root" in body:
                updated["ai_root"] = cfgmod.validate_asset_root(body["ai_root"])
            for key in ("scan_roots", "output_roots", "scan_exclude_paths", "ignore_dirs"):
                if key in body and (not isinstance(body[key], list) or not all(isinstance(x, str) for x in body[key])):
                    raise ValueError(key + " 必须是路径或名称数组")
            if "aliases" in body and (not isinstance(body["aliases"], dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in body["aliases"].items())):
                raise ValueError("目录别名格式无效")
            for key in ("scan_roots", "output_roots"):
                if key in body:
                    selected = [cfgmod.validate_asset_root(path) for path in body[key]]
                    root = cfgmod.validate_asset_root(updated.get("ai_root"))
                    if any(not cfgmod._within(path, root) for path in selected):
                        raise ValueError("扫描和输出目录必须位于资产安全区内部")
                    updated[key] = selected
            if not isinstance(updated.get("network", {}), dict):
                raise ValueError("网络设置无效")
            token = updated.get("network", {}).get("civitai_token") or ""
            if not isinstance(token, str):
                raise ValueError("Token 格式无效")
            if "****" in token:
                updated["network"]["civitai_token"] = cfg.get("network", {}).get("civitai_token", "")
            if updated.get("ai_root") != cfg.get("ai_root"):
                layout = cfgmod.detect_layout(updated["ai_root"])
                for key, value in layout.items():
                    if key not in body:
                        updated[key] = value
                if "output_roots" not in body:
                    updated["output_roots"] = cfgmod.detect_output_roots([updated["ai_root"]])
                updated["organizer"] = {"enabled": False, "root": "", "on_startup": False}
                updated["catalog_dir"] = os.path.join(updated["ai_root"], "00_Management", "Catalogs")
            _save_live(cfg, updated)
        except (ValueError, OSError) as e:
            return _err(str(e))
        return _json_bytes({"ok": True})


def workspace_environment_status(db, cfg, params, body):
    result = workspace_manager.status(cfg)
    result['tools'] = tool_adapters.status(cfg)
    result['scan_at'] = db.get_meta('scan_at')
    result['image_scan_at'] = db.get_meta('image_scan_at')
    result['busy'] = organization.busy()
    return _json_bytes(result)


def workspace_environment_action(db, cfg, params, body):
    if not isinstance(body, dict):
        return _err('工作环境请求必须是对象')
    action = _q(params, 'action')
    if 'scan' in body and type(body['scan']) is not bool:
        return _err('开始索引参数须为布尔值')
    with organization.LOCK:
        try:
            if action == 'preview':
                return _json_bytes(workspace_manager.preview(cfg, body))
            if action in {'detach_preview', 'detach_apply'}:
                if organization.busy():
                    return _err('扫描或整理期间不能移除工作环境', 409)
                if action == 'detach_preview':
                    return _json_bytes(workspace_manager.detach_preview(cfg, body))
                if set(body) != {'token', '_workspace_root'} or not isinstance(body.get('_workspace_root'), str) or cfgmod._key(body['_workspace_root']) != cfgmod._key(cfg.get('ai_root') or ''):
                    return _err('工作环境已切换，请刷新后重试。', 409)
                result = workspace_manager.detach_apply(cfg, body['token'])
                if APP_CFG is not cfg:
                    APP_CFG.clear()
                    APP_CFG.update(cfg)
                return _json_bytes(result)
            if action != 'apply':
                return _err('未知工作环境操作')
            if organization.busy():
                return _err('扫描或整理期间不能切换工作环境', 409)
            result = workspace_manager.apply(cfg, body.get('token'))
            if APP_CFG is not cfg:
                APP_CFG.clear()
                APP_CFG.update(cfg)
            result['scan_started'] = False
            if body.get('scan'):
                jobs.run_full_pipeline(db, cfg)
                result['scan_started'] = True
            return _json_bytes(result)
        except (ValueError, OSError) as error:
            return _err(str(error))


def workspace_project_action(db, cfg, params, body):
    if not isinstance(body, dict):
        return _err('项目请求必须是对象')
    action = _q(params, 'action')
    with organization.LOCK:
        try:
            if action == 'preview':
                return _json_bytes(project_manager.preview(cfg, body))
            if action != 'apply' or set(body) != {'token'}:
                return _err('项目确认请求字段不合法')
            if organization.busy():
                return _err('扫描或整理期间不能创建项目工作区', 409)
            result = project_manager.apply(cfg, body['token'])
            if APP_CFG is not cfg:
                APP_CFG.clear()
                APP_CFG.update(cfg)
            return _json_bytes(result)
        except (ValueError, OSError) as error:
            return _err(str(error))


def workspace_setup(db, cfg, params, body):
    if not isinstance(body, dict) or type(body.get("create", False)) is not bool or type(body.get("on_startup", False)) is not bool:
        return _err("安全区设置格式无效")
    with organization.LOCK:
        if organization.busy():
            return _err("扫描或整理期间不能更换安全区", 409)
        try:
            root = cfgmod.validate_asset_root(body.get("root"), must_exist=not body.get("create", False))
            if body.get("create", False):
                cfgmod.initialize_root(root)
            root = organizer.validate_root(root)
            policy = organizer.library_policy(root)
            if body.get("on_startup") and not policy["apply_allowed"]:
                raise ValueError("已有 Library / Runtime / Packages 模型库只提供统一分类预览，不能启用启动整理。")
            layout = cfgmod.detect_layout(root)
            updated = json.loads(json.dumps(cfg))
            updated.update(layout)
            updated.update({"ai_root": root, "output_roots": cfgmod.detect_output_roots([root]),
                            "catalog_dir": os.path.join(root, "00_Management", "Catalogs"),
                            "organizer": {"enabled": True, "root": root, "on_startup": body.get("on_startup", False)}})
            _save_live(cfg, updated)
            return _json_bytes({"ok": True, "root": root, "scan_roots": updated["scan_roots"], "output_roots": updated["output_roots"]})
        except (ValueError, OSError) as e:
            return _err(str(e))


def organizer_status(db, cfg, params, body):
    options = cfg.get("organizer") or {}
    root = options.get("root") or cfg.get("ai_root") or ""
    try:
        runs = organizer.list_runs(organization.storage() / "runs", root) if root else []
    except (ValueError, OSError):
        runs = []
    policy = organizer.library_policy(root) if root and os.path.isdir(root) else {}
    return _json_bytes({"root": root, "enabled": bool(options.get("enabled")), "policy": policy,
                        "on_startup": bool(options.get("on_startup")), "workspace": cfgmod.workspace_status(cfg),
                        "busy": organization.busy(), "runs": runs})


def organizer_plan(db, cfg, params, body):
    try:
        return _json_bytes(organization.read_plan(cfg))
    except (ValueError, OSError) as e:
        return _err(str(e))


def organizer_action(db, cfg, params, body):
    if body is not None and not isinstance(body, dict):
        return _err("整理请求格式无效")
    with organization.LOCK:
        if organization.busy():
            return _err("扫描或整理正在运行，请完成后再试", 409)
        try:
            action = _q(params, "action")
            if action == "preview":
                job = organization.preview(cfg, db)
            elif action == "apply":
                job = organization.apply(db, cfg, (body or {}).get("plan_id"))
            elif action == "undo":
                run_id = (body or {}).get("run_id")
                if not isinstance(run_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", run_id):
                    raise ValueError("整理记录编号无效")
                job = organization.undo(db, cfg, run_id)
            else:
                raise ValueError("整理操作无效")
            return _json_bytes({"ok": True, "job": job})
        except (ValueError, OSError) as e:
            return _err(str(e))


def report_generate(db, cfg, params, body):
    """Write new managed reports centrally; preserve earlier local reports."""
    cfg = copy.deepcopy(cfg)
    folder = management.generated_report_dir(cfg, cfgmod.REPORTS_DIR)
    cfgmod._check_ancestors(str(folder))
    ov = json.loads(overview(db, cfg, {}, body)[2].decode("utf-8"))
    now = time.strftime("%Y-%m-%d %H:%M")
    lines = [f"# AI Hub 盘点报告 · {now}", "",
             f"- AI 根目录：`{ov['ai_root']}`（逻辑 {ov['total_size_h']}，去重 {ov['unique_size_h']}，"
             f"文件 {ov['total_files']:,}）",
             f"- 模型 {ov['model_count']} 个 · 出图 {ov['image_count']} 张（带元数据 {ov['image_with_meta']}）"
             f"· 被引用模型 {ov['used_models']} 个",
             f"- 待处理更新 {ov['pending_updates']} · 上次扫描 {ov['scan_at']}", "",
             "## 分区分布", "",
             "| 分区 | 体积 | 文件数 |", "|------|------|--------|"]
    for p in ov["parts"]:
        lines.append(f"| {p['alias'] or p['name']} | {p['size_h']} | {p['files']:,} |")
    lines += ["", "## 使用参考排行（LoRA Top 15）", "",
              "仅统计已扫描图片的引用记录，不能据此判断模型质量或认定可删除。", "",
              "| 模型 | 出图引用 | 最近记录 | 参考分 | 标签 |", "|------|------|----------|--------|------|"]
    usage = json.loads(usage_ranking(db, cfg, {"type": "LoRA", "limit": "15"}, body)[2].decode("utf-8"))
    for m in usage["ranking"]:
        lines.append(f"| {m['filename']} | {m['img_count'] or 0} | {m.get('last_used_h') or '暂无记录'} "
                     f"| {m['value_score']} | {m['value_tag']} |")
    lines += ["", "## 当前无引用记录的 LoRA（前 20）", ""]
    for m in usage["unused"][:20]:
        d_str = time.strftime("%Y-%m-%d", time.localtime(m["mtime"])) if m.get("mtime") else "-"
        lines.append(f"- `{m['filename']}`（{m['family'] or '未知'}，{m['size_h']}，文件修改 {d_str}）")
    if ov["ghost_count"]:
        lines += ["", f"## 未匹配引用 {ov['ghost_count']} 种（当前模型索引未能对应，原因尚未确认）", ""]
        for g in ov["ghost_refs"]:
            lines.append(f"- `{g['filename']}`（{g['role']}，被引用 {g['count']} 次）")
    lines += ["", "## 更新状态分布", ""]
    for k, v in ov["state_counts"].items():
        lines.append(f"- {k}: {v}")
    name = f"盘点报告_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.md"
    os.makedirs(folder, exist_ok=True)
    cfgmod._check_ancestors(str(folder))
    path = os.path.join(folder, name)
    with open(path, "x", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return _json_bytes({"ok": True, "name": name, "path": path})


def reports_list(db, cfg, params, body):
    items = management.reports(cfg, cfgmod.REPORTS_DIR)
    return _json_bytes({"items": sorted(items, key=lambda x: -x["mtime"])})


def report_content(db, cfg, params, body):
    path = _q(params, "path") or ""
    if not management.is_report(cfg, cfgmod.REPORTS_DIR, path):
        return _err("path not allowed", 403)
    try:
        content = management.read_report(cfg, cfgmod.REPORTS_DIR, path)
        return _json_bytes({"name": os.path.basename(path), "content": content})
    except ValueError as e:
        return _err(str(e), 403)
    except OSError as e:
        return _err(str(e), 404)


def serve_file(db, cfg, params, body):
    """返回文件内容（图片预览/报告下载），白名单限定在 AI 根目录内。"""
    path = _q(params, "path") or ""
    if not (_whitelisted(path) or management.is_report(cfg, cfgmod.REPORTS_DIR, path)) or not os.path.isfile(path):
        return _err("path not allowed", 403)
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        data = f.read()
    return 200, {"Content-Type": ctype, "Content-Length": str(len(data)),
                 "Cache-Control": "max-age=3600"}, data


def thumb(db, cfg, params, body):
    """缩略图：有 Pillow 则生成，否则回退原图。"""
    path = _q(params, "path") or ""
    if not _whitelisted(path) or not os.path.isfile(path):
        return _err("path not allowed", 403)
    try:
        from PIL import Image  # noqa
        import io
        img = Image.open(path)
        img.thumbnail((320, 320))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=80)
        return 200, {"Content-Type": "image/jpeg", "Cache-Control": "max-age=86400"}, buf.getvalue()
    except Exception:
        return serve_file(db, cfg, params, body)


def model_reveal(db, cfg, params, body):
    """在 Windows 资源管理器中定位模型文件。"""
    mid = _int(params.get("id"))
    row = _scoped_model(db, cfg, mid)
    if not row:
        return _err("model not found", 404)
    path = row["path"]
    if not _whitelisted(path):
        return _err("path not allowed", 403)
    import subprocess
    if os.path.isfile(path):
        subprocess.Popen(["explorer", "/select,", path])
    else:
        subprocess.Popen(["explorer", os.path.dirname(path) or cfg.get("ai_root") or cfgmod.APP_DIR])
    return _json_bytes({"ok": True})


def resolve_source_api(db, cfg, params, body):
    mid = _int(params.get("id"))
    row = _scoped_model(db, cfg, mid)
    if not row:
        return _err("model not found", 404)
    ck = upd.Checker(db, cfg)
    res = ck.resolve_source(dict(row), allow_search=True)
    return _json_bytes(res)


def management_summary(db, cfg, params, body):
    return _json_bytes(management.overview(cfg))


def workflow_summary(db, cfg, params, body):
    return _json_bytes(management.workflows(cfg))


def context_reveal(db, cfg, params, body):
    """Reveal an existing listed resource, never execute a user-supplied path."""
    import stat
    import subprocess
    from . import capabilities
    if not isinstance(body, dict) or set(body) != {'kind', 'path'}:
        return _err('请选择列表中的文件。')
    path, kind = body['path'], body['kind']
    if not isinstance(path, str) or not path or not os.path.isabs(path) or '\x00' in path:
        return _err('文件路径无效。')
    if kind == 'workflow':
        roots = [cfg.get('ai_root', '')] + list(cfg.get('scan_roots') or [])
        if not any(isinstance(root, str) and os.path.isabs(root) and cfgmod._within(path, root) for root in roots):
            return _err('该工作流位于当前工作区与登记来源之外。', 403)
        items = management.workflows(cfg).get('items', [])
        allowed = {p for item in items for p in (item.get('path'), item.get('copy')) if isinstance(p, str)}
    elif kind == 'skill':
        allowed = {item['path'] for item in capabilities.discover(cfg).get('suggestions', [])}
    elif kind == 'indexed':
        roots = [cfg.get('ai_root', '')] + list(cfg.get('scan_roots') or []) + list(cfg.get('output_roots') or [])
        if not any(isinstance(root, str) and os.path.isabs(root) and cfgmod._within(path, root) for root in roots):
            return _err('该路径位于当前登记来源之外。', 403)
        known = any(isinstance(root, str) and root and cfgmod._key(root) == cfgmod._key(path) for root in roots)
        if not known:
            known = (db.one('SELECT path FROM files WHERE path=? OR parent=? LIMIT 1', (path,path))
                or db.one('SELECT path FROM images WHERE path=? LIMIT 1', (path,))
                or db.one('SELECT path FROM dirs WHERE path=? LIMIT 1', (path,)))
        allowed = {path} if known else set()
    else:
        return _err('不支持的资源类型。', 400)
    if path not in allowed:
        return _err('该文件不在当前列表的可访问来源中，请刷新后重试。', 403)
    try:
        cfgmod._check_ancestors(os.path.dirname(path))
        info = os.lstat(path)
        is_directory = kind == 'indexed' and stat.S_ISDIR(info.st_mode)
        if cfgmod._is_reparse(info) or not (stat.S_ISREG(info.st_mode) or is_directory):
            return _err('只支持定位普通文件。', 403)
        if os.name != 'nt':
            return _err('当前系统暂不支持资源管理器定位，请复制路径。', 409)
        executable = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'explorer.exe')
        subprocess.Popen([executable, path] if is_directory else [executable, '/select,', path])
    except (ValueError, OSError):
        return _err('文件已移动、来源不可访问或资源管理器未能打开。', 409)
    return _json_bytes({'ok': True})


def registry_read(db, cfg, params, body):
    """Expected registry read failures stay readable and preserve damaged files."""
    try:
        read = management.registration_backups if params.get('backups') else management.registry_snapshot
        return _json_bytes(read(cfg))
    except (ValueError, TypeError) as error:
        return _err(str(error), 400)
    except OSError as error:
        return _err(str(error), 409)


def registry_request(db, cfg, params, body):
    action = _q(params, "action")
    if not isinstance(body, dict):
        return _err("登记请求必须是对象")
    with organization.LOCK:
        if organization.busy():
            return _err("后台任务运行期间暂不能修改登记", 409)
        try:
            if action == "preview":
                result = management.registration_preview(cfg, body.get("kind"), body.get("record"))
            elif action == "evidence":
                result = management.evidence_preview(cfg, body)
            elif action == "restore-preview":
                result = management.registration_restore_preview(cfg, body.get("backup_id"))
            elif action == "save":
                result = management.registration_save(cfg, body.get("token"))
            else:
                return _err("未知登记操作")
            return _json_bytes(result)
        except (ValueError, OSError) as error:
            return _err(str(error))


def workcenter_request(db, cfg, params, body):
    from . import workcenter
    import copy
    action = _q(params, 'action')
    try:
        if action in {'classify', 'reveal', 'removal-preview', 'removal-apply', 'removal-restore'}:
            if not isinstance(body, dict):
                return _err('工作中心请求必须是对象')
            with organization.LOCK:
                expected = body.get('_workspace_root')
                if not isinstance(expected, str) or cfgmod._key(expected) != cfgmod._key(cfg.get('ai_root') or ''):
                    return _err('工作环境已切换，请刷新后重试。', 409)
                payload = {k: v for k, v in body.items() if k != '_workspace_root'}
                if action.startswith('removal-'):
                    handler = {'removal-preview': workcenter.removal_preview,
                               'removal-apply': workcenter.removal_apply,
                               'removal-restore': workcenter.removal_restore}[action]
                    return _json_bytes(handler(cfg, body))
                if action == 'classify':
                    return _json_bytes(workcenter.classify(cfg, payload))
                if set(payload) != {'document_id'}:
                    return _err('打开目录请求字段不合法')
                path = workcenter.resolve_document(cfg, payload['document_id'])
                import subprocess
                subprocess.Popen(['explorer.exe', '/select,', str(path)])
                return _json_bytes({'ok': True})
        snapshot = copy.deepcopy(cfg)
        query = {k: _q(params, k) for k in params if k != 'action'}
        if action == 'documents':
            result = workcenter.list_documents(snapshot, query)
        elif action == 'removals':
            result = workcenter.removal_list(snapshot, query)
        elif action == 'projects':
            result = workcenter.list_projects(snapshot, query)
        elif action == 'project-resume':
            from . import project_resume
            expected = query.pop('_workspace_root', None)
            if expected is not None and cfgmod._key(expected) != cfgmod._key(snapshot.get('ai_root') or ''):
                return _err('工作环境已切换，请重新选择项目。', 409)
            result = project_resume.resume(snapshot, query)
        elif action == 'document':
            ident = query.get('id')
            if not ident and query.get('path'):
                found = workcenter.lookup_document(snapshot, query['path'])
                ident = found['id'] if isinstance(found, dict) else found
            result = workcenter.read_document(snapshot, ident)
        else:
            return _err('未知工作中心操作', 404)
        return _json_bytes({**result, 'workspace_root': snapshot.get('ai_root', ''), 'root': snapshot.get('ai_root', '')})
    except PermissionError as error:
        return _err(str(error), 403)
    except (ValueError, TypeError, KeyError) as error:
        return _err(str(error), 400)
    except OSError as error:
        return _err(str(error), 409)
    except sqlite3.Error:
        return _err('工作索引暂时不可用，已有文件未修改。', 503)


def capabilities_request(db, cfg, params, body):
    from . import capabilities
    import copy
    import hashlib
    def source_revision(value):
        return hashlib.sha256(json.dumps(value.get('capability_sources', []), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    action = _q(params, 'action')
    try:
        if action == 'sources':
            if not isinstance(body, dict) or set(body) != {'sources', 'revision', '_workspace_root'}:
                return _err('发现来源请求格式无效。')
            with organization.LOCK:
                if not isinstance(body['_workspace_root'], str) or cfgmod._key(body['_workspace_root']) != cfgmod._key(cfg.get('ai_root') or ''):
                    return _err('工作环境已切换，请刷新后重试。', 409)
                if body['revision'] != source_revision(cfg):
                    return _err('发现来源已被修改，请刷新后再保存。', 409)
                sources = capabilities.validate_source_settings({'sources': body['sources']})
                updated = copy.deepcopy(cfg)
                updated['capability_sources'] = sources
                cfgmod.save_config(updated)
                cfg.clear()
                cfg.update(updated)
                return _json_bytes({'saved': True, 'configured_sources': sources, 'sources_revision': source_revision(cfg), 'workspace_root': cfg.get('ai_root', '')})
        if action in {'dispatch', 'dispatch-receipt'}:
            if not isinstance(body, dict):
                return _err('能力调度请求必须是对象')
            with organization.LOCK:
                expected = body.get('_workspace_root')
                if not isinstance(expected, str) or cfgmod._key(expected) != cfgmod._key(cfg.get('ai_root') or ''):
                    return _err('工作环境已切换，请刷新后重试。', 409)
                payload = {k: v for k, v in body.items() if k != '_workspace_root'}
                result = capabilities.dispatch_receipt(cfg, payload) if action == 'dispatch-receipt' else capabilities.execute(cfg, 'capability_dispatch', payload, actor='ui')
                response_root = cfg.get('ai_root', '')
        else:
            snapshot = copy.deepcopy(cfg)
            payload = body if action == 'recommend' else {k: _q(params, k) for k in params if k != 'action'}
            if not isinstance(payload, dict):
                return _err('能力请求必须是对象')
            result = capabilities.execute(snapshot, 'capability_' + action, payload, actor='ui')
            response_root = snapshot.get('ai_root', '')
            if action == 'discover':
                from . import continuity
                result = {**result, 'interfaces': continuity.local_interfaces() + result.get('interfaces',[])}
                result = {**result, 'configured_sources': snapshot.get('capability_sources', []), 'sources_revision': source_revision(snapshot)}
        return _json_bytes({**result, 'workspace_root': response_root, 'root': response_root})
    except PermissionError as error:
        return _err(str(error), 403)
    except (ValueError, TypeError, KeyError) as error:
        return _err(str(error), 400)
    except OSError as error:
        return _err(str(error), 409)
    except sqlite3.Error:
        return _err('能力目录暂时不可用，未确认创建调度任务。', 503)


def harness_request(db, cfg, params, body):
    from . import harness_api, harnesses
    import copy
    action = _q(params, 'action')
    try:
        with organization.LOCK:
            snapshot = copy.deepcopy(cfg)
            if action == 'save':
                if not isinstance(body, dict):
                    return _err('工作端登记必须是对象。')
                expected = body.get('_workspace_root')
                if not isinstance(expected, str) or cfgmod._key(expected) != cfgmod._key(snapshot.get('ai_root') or ''):
                    return _err('工作环境已切换，请刷新接入中心后重试。', 409)
                result = harness_api.save(snapshot, {k: v for k, v in body.items() if k != '_workspace_root'})
            elif action == 'discover':
                result = harnesses.discover(snapshot)
            elif action == 'check':
                result = harness_api.check(snapshot, _q(params, 'id'))
            elif action == 'config':
                result = harness_api.configuration(snapshot, _q(params, 'id'), _q(params, 'client_id'))
            else:
                result = harness_api.list_tools(snapshot)
            return _json_bytes({**result, 'root': snapshot.get('ai_root') or '', 'workspace_root': snapshot.get('ai_root') or ''})
    except harnesses.RevisionConflict as error:
        return _err(str(error), 409)
    except PermissionError as error:
        return _err(str(error), 403)
    except (ValueError, TypeError, KeyError) as error:
        return _err(str(error), 400)
    except OSError as error:
        return _err(str(error), 409)
    except sqlite3.Error:
        return _err('工作端登记暂时不可用，请稍后重试。', 503)


def file_lifecycle_request(db, cfg, params, body):
    from . import file_lifecycle
    action = _q(params, 'action', 'registrations')
    try:
        if action == 'registrations':
            return _json_bytes(file_lifecycle.registrations(cfg))
        if not isinstance(body, dict):
            return _err('文件登记请求必须是对象。')
        with organization.LOCK:
            expected = body.get('_workspace_root')
            if not isinstance(expected, str) or cfgmod._key(expected) != cfgmod._key(cfg.get('ai_root') or ''):
                return _err('工作区已切换，请刷新后重试。', 409)
            if action == 'inventory':
                result = file_lifecycle.inventory(cfg, body.get('path'), body.get('max_entries', 5000))
            elif action == 'registration-preview':
                result = file_lifecycle.registration_preview(cfg, body.get('record'))
            elif action == 'registration-save':
                result = file_lifecycle.registration_save(cfg, body.get('token'))
            else:
                return _err('不支持此操作。')
            return _json_bytes(result)
    except (ValueError, TypeError, OSError) as error:
        return _err(str(error), 400)


def trace_request(db, cfg, params, body):
    from . import trace_history as trace
    action = _q(params, 'action')
    snapshot = copy.deepcopy(cfg)
    args = {k:_q(params,k) for k in params if k!='action'} if body is None else body
    try:
        if not isinstance(args, dict):
            raise ValueError('追溯请求格式不正确。')
        args = dict(args)
        root = args.pop('_workspace_root', None)
        if (body is not None or root is not None) and (not isinstance(root,str) or
                cfgmod._key(root) != cfgmod._key(snapshot.get('ai_root') or '')):
            return _err('工作区已切换，请刷新追溯页面。',409)
        if action == 'status':
            result = trace.status(snapshot)
        elif action == 'sessions':
            result = trace.search(snapshot,args)
        elif action == 'session':
            result = trace.detail(snapshot,args.get('key'))
        elif action == 'sync':
            result = trace.start(snapshot,args.get('tool','all'))
        elif action == 'cancel':
            result = trace.cancel(snapshot)
        elif action == 'share':
            result = trace.share(snapshot,args.get('key'),args.get('revision'),args.get('enabled'))
        elif action == 'review':
            result = trace.file_review(snapshot,args.get('key'),args.get('path'),args.get('state'))
        elif action == 'preview':
            result = trace.preview(snapshot,args.get('key'),args.get('path'))
        elif action == 'recycle':
            with organization.LOCK:
                if cfgmod._key(root) != cfgmod._key(cfg.get('ai_root') or ''):
                    return _err('工作区已切换，请重新预览。',409)
                result = trace.apply_recycle(snapshot,args.get('token'))
        else:
            raise ValueError('未知追溯操作。')
        return _json_bytes({**result,'workspace_root':snapshot.get('ai_root','')})
    except (ValueError,TypeError,OSError,KeyError) as error:
        return _err(str(error),400)
    except sqlite3.Error:
        return _err('本机会话索引暂不可用，请稍后重试。',503)


def continuity_request(db, cfg, params, body):
    from . import continuity
    operation = _q(params, 'action')
    snapshot = copy.deepcopy(cfg)
    try:
        if set(params) != {'action'} or type(body) is not dict:
            raise ValueError('工作接续只接受指定的本机请求。')
        payload = dict(body)
        root = payload.pop('_workspace_root', None)
        if not isinstance(root,str) or not root or cfgmod._key(root)!=cfgmod._key(snapshot.get('ai_root') or ''):
            return _err('工作区已切换，请重新打开工作接续。',409)
        if operation=='search':
            return _json_bytes(continuity.search(snapshot,payload))
        if operation=='verify-refs':
            return _json_bytes(continuity.verify_refs(snapshot,payload))
        if payload or operation not in ('status','connections'):
            raise ValueError('无法识别工作接续请求。')
        return _json_bytes(getattr(continuity,operation)(snapshot))
    except (ValueError, TypeError):
        return _err('无法读取工作区，请核对检索条件与根目录。',400)
    except (OSError, sqlite3.Error):
        return _err('本机索引暂时不可用。',503)


ROUTES = [
    ('POST', r'^/api/continuity/(?P<action>status|search|connections|verify-refs)$', continuity_request),
    ('GET', r'^/api/traces/(?P<action>status|sessions|session)$', trace_request),
    ('POST', r'^/api/traces/(?P<action>sync|cancel|share|review|preview|recycle)$', trace_request),
    ('GET', r'^/api/file-lifecycle$', file_lifecycle_request),
    ('POST', r'^/api/file-lifecycle/(?P<action>inventory|registration-preview|registration-save)$', file_lifecycle_request),
    ('GET', r'^/api/harnesses$', harness_request),
    ('GET', r'^/api/harnesses/(?P<action>discover|check|config)$', harness_request),
    ('POST', r'^/api/harnesses/(?P<action>save)$', harness_request),
    ('GET', r'^/api/workcenter/(?P<action>documents|projects|document|removals|project-resume)$', workcenter_request),
    ('POST', r'^/api/workcenter/(?P<action>classify|reveal|removal-preview|removal-apply|removal-restore)$', workcenter_request),
    ('POST', r'^/api/context/reveal$', context_reveal),
    ('GET', r'^/api/capabilities/(?P<action>list|discover)$', capabilities_request),
    ('POST', r'^/api/capabilities/(?P<action>recommend|dispatch|dispatch-receipt|sources)$', capabilities_request),
    ("GET", r"^/api/workspace/status$", workspace_environment_status),
    ("POST", r"^/api/workspace/(?P<action>preview|apply|detach_preview|detach_apply)$", workspace_environment_action),
    ("POST", r"^/api/workspace/project/(?P<action>preview|apply)$", workspace_project_action),
    ("GET", r"^/api/projects$", lambda db, cfg, params, body: _json_bytes(management.projects(cfg))),
    ("GET", r"^/api/registry(?P<backups>/backups)?$", registry_read),
    ("POST", r"^/api/registry/(?P<action>preview|save|restore-preview|evidence)$", registry_request),
    ("POST", r"^/api/workspace/setup$", workspace_setup),
    ("GET", r"^/api/organizer/status$", organizer_status),
    ("GET", r"^/api/organizer/plan$", organizer_plan),
    ("POST", r"^/api/organizer/(?P<action>preview|apply|undo)$", organizer_action),
    ("GET", r"^/api/health$", lambda db, cfg, params, body: _json_bytes({"app": "ai-hub", "version": "2.14.0", "desktop_shell_version": "2.14.0", "jobs_running": any(j["status"] == "running" for j in jobs.get_jobs())})),
    ("GET", r"^/api/management$", management_summary),
    ("GET", r"^/api/workflows$", workflow_summary),
    ("GET", r"^/api/overview$", overview),
    ("GET", r"^/api/models$", models_list),
    ("GET", r"^/api/models/governance$", model_governance_report),
    ("POST", r"^/api/models/classify$", models_classify),
    ("GET", r"^/api/model/(?P<id>\d+)$", model_detail),
    ("POST", r"^/api/model/(?P<id>\d+)/source$", model_set_source),
    ("POST", r"^/api/model/(?P<id>\d+)/check$", model_check),
    ("POST", r"^/api/model/(?P<id>\d+)/resolve-source$", resolve_source_api),
    ("POST", r"^/api/model/(?P<id>\d+)/edit$", model_edit),
    ("POST", r"^/api/model/(?P<id>\d+)/reveal$", model_reveal),
    ("POST", r"^/api/models/check-updates$", check_updates_start),
    ("POST", r"^/api/models/check-updates/cancel$", check_updates_cancel),
    ("GET", r"^/api/media$", media_list),
    ("GET", r"^/api/images$", images_list),
    ("POST", r"^/api/image/delete$", image_delete),
    ("GET", r"^/api/usage/ranking$", usage_ranking),
    ("GET", r"^/api/llm$", llm_list),
    ("GET", r"^/api/tree$", tree),
    ("GET", r"^/api/files/search$", files_search),
    ("GET", r"^/api/duplicates$", duplicates),
    ("POST", r"^/api/scan/start$", scan_start),
    ("GET", r"^/api/jobs$", jobs_status),
    ("GET", r"^/api/settings$", settings_get),
    ("POST", r"^/api/settings$", settings_post),
    ("POST", r"^/api/settings/detect$", settings_detect),
    ("GET", r"^/api/reports$", reports_list),
    ("POST", r"^/api/report/generate$", report_generate),
    ("GET", r"^/api/report/content$", report_content),
    ("GET", r"^/api/file$", serve_file),
    ("GET", r"^/api/thumb$", thumb),
]


def dispatch(db, cfg, method, path, params, body, *, public_identity=None, execution_bearer=None, execution_owner=False):
    if path.startswith('/api/execution/'):
        from . import execution, interop
        operation = path.removeprefix('/api/execution/')
        if params:
            return _json_bytes({'error': '执行接口不接受查询参数。', 'code': 'invalid_request'}, 400)
        if method != 'POST' and not (method == 'GET' and operation == 'describe' and not params):
            return _json_bytes({'error': '执行接口需要 POST 请求。', 'code': 'invalid_request'}, 400)
        try:
            with organization.LOCK:
                result = execution.execute(cfg, operation, {} if method == 'GET' else body,
                                           bearer=execution_bearer, public_identity=public_identity,
                                           owner_authorized=execution_owner)
            return _json_bytes(result)
        except execution.ExecutionError as error:
            return _json_bytes({'error': str(error), 'code': error.code}, error.http_status)
        except interop.InteropError as error:
            return _json_bytes({'error': str(error), 'code': error.code}, error.http_status)
        except (ValueError, TypeError, UnicodeError):
            return _json_bytes({'error': '执行请求格式无效。', 'code': 'invalid_request'}, 400)
        except (OSError, sqlite3.Error):
            return _json_bytes({'error': '执行账本暂不可用；请按原请求编号查询。', 'code': 'storage_unavailable'}, 503)
    if method == 'GET' and path in {'/api/interop/describe', '/api/interop/capability-snapshot'}:
        from . import interop, collaboration_api
        action = 'interop_describe' if path.endswith('/describe') else 'interop_capability_snapshot'
        try:
            payload = {}
            for key, value in params.items():
                if isinstance(value, list):
                    if len(value) != 1:
                        return _json_bytes({'error': '查询参数不能重复。', 'code': 'invalid_request'}, 400)
                    value = value[0]
                if not isinstance(value, str):
                    return _json_bytes({'error': '查询参数须为文本。', 'code': 'invalid_request'}, 400)
                payload[key] = value
            with organization.LOCK:
                result = collaboration_api.execute(cfg, action, payload, public_identity=public_identity)
            return _json_bytes(result)
        except interop.InteropError as error:
            return _json_bytes({'error': str(error), 'code': error.code}, error.http_status)
        except (ValueError, TypeError):
            return _json_bytes({'error': '联动查询参数无效。', 'code': 'invalid_request'}, 400)
        except (OSError, sqlite3.Error):
            return _json_bytes({'error': '联动只读存储暂不可用。', 'code': 'storage_unavailable'}, 503)
    # Collaboration has its own root-partitioned store; never changes model data.
    if path == '/api/collaboration/report_delivery_status' and method == 'GET':
        from . import report_delivery
        try:
            expected = _q(params, '_workspace_root')
            if not isinstance(expected, str) or cfgmod._key(expected) != cfgmod._key(cfg.get('ai_root') or ''):
                raise ValueError('工作环境已切换，请刷新协作页面。')
            return _json_bytes(report_delivery.status(cfg))
        except (ValueError, OSError):
            return _err('报告提交队列不可用，请刷新当前工作环境。', 400)
    if path == '/api/collaboration/status' and method == 'GET':
        from . import collaboration_api
        try:
            return _json_bytes(collaboration_api.status(cfg))
        except (ValueError, OSError) as error:
            return _err(str(error), 400)
        except sqlite3.Error:
            return _err('协作存储暂时不可用，请稍后重试；没有确认完成本次操作。', 503)
    match = re.fullmatch(r'/api/collaboration/(mcp/)?([a-z_]+)', path)
    if match and method == 'POST':
        from . import collaboration_api
        from . import interop
        try:
            with organization.LOCK:
                return _json_bytes(collaboration_api.execute(cfg, match[2], body,
                                   actor='mcp' if match[1] else 'ui', public_identity=public_identity))
        except interop.InteropError as error:
            return _json_bytes({'error': str(error), 'code': error.code}, error.http_status)
        except PermissionError as error:
            return _err(str(error), 403)
        except (ValueError, TypeError) as error:
            return _err(str(error), 400)
        except OSError as error:
            return _err(str(error), 409)
        except sqlite3.Error:
            return _err('协作存储暂时不可用，请稍后重试；没有确认完成本次操作。', 503)
    for m, rx, fn in ROUTES:
        match = re.match(rx, path)
        if match and m == method:
            params = dict(params)
            params.update({k: v for k, v in match.groupdict().items() if v is not None})
            try:
                return fn(db, cfg, params, body)
            except Exception as e:
                import traceback
                return _json_bytes({"error": str(e), "trace": traceback.format_exc(limit=4)}, 500)
    return _err("not found", 404)
