# -*- coding: utf-8 -*-
"""下载来源解析与更新检查：modelspec / sidecar / 手动登记 / Civitai & HuggingFace API。"""
import difflib
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config as cfgmod
from . import meta
from .db import jload

CIVITAI_MODEL_RE = re.compile(r"civitai\.com/models/(\d+)", re.I)
CIVITAI_VER_RE = re.compile(r"modelVersionId=(\d+)|model[-.]version/(\d+)", re.I)
HF_RE = re.compile(r"huggingface\.co/([\w.\-]+/[\w.\-]+)", re.I)

CHECK_BUDGET_SECONDS = 600.0
REQUEST_TIMEOUT_SECONDS = 20.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_CONSECUTIVE_REQUEST_FAILURES = 5


class CheckStopped(RuntimeError):
    """Cooperative control flow: never convert this into a model check error."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__({
            'cancelled': '已取消更新检查；已完成的模型结果保留。',
            'deadline': '检查总时限已到；已完成的模型结果保留。',
            'network_failures': '连续请求失败，已停止本轮检查；已完成的模型结果保留。',
        }[reason])


class UpdateRequestError(RuntimeError):
    """Public error text deliberately excludes URLs, proxy details and tokens."""


class CheckControl:
    """A cooperative deadline and a linearized cancellation/write boundary.

    No thread is abandoned or injected. A write already holding this lock is
    allowed to finish; after cancel() returns, no later write can begin. Native
    DNS/open/header calls must return before a checkpoint can observe cancellation.
    """
    def __init__(self, budget_seconds=CHECK_BUDGET_SECONDS, clock=None):
        self.clock = clock or time.monotonic
        self.deadline = self.clock() + max(0.0, float(budget_seconds))
        self.event = threading.Event()
        self.write_lock = threading.RLock()

    def checkpoint(self):
        if self.event.is_set():
            raise CheckStopped('cancelled')
        if self.clock() >= self.deadline:
            raise CheckStopped('deadline')

    def cancel(self):
        with self.write_lock:
            already = self.event.is_set()
            self.event.set()
            return not already

    def remaining(self):
        self.checkpoint()
        return max(0.001, self.deadline - self.clock())

    def write(self, callback, *args, **kwargs):
        with self.write_lock:
            self.checkpoint()
            return callback(*args, **kwargs)

    def wait(self, seconds):
        self.checkpoint()
        self.event.wait(min(max(0.0, seconds), self.remaining()))
        self.checkpoint()


class Checker:
    def __init__(self, db, cfg, progress_cb=None, control=None):
        self.db = db
        self.cfg = cfg
        self.net = cfg.get("network", {})
        self.progress_cb = progress_cb
        self.control = control
        self.consecutive_request_failures = 0

    def _checkpoint(self):
        if self.control is not None:
            self.control.checkpoint()

    def _write(self, row):
        # ScopedDB owns organization.LOCK -> cancellation lock ordering.
        if (self.control is not None and
                getattr(self.db, 'update_check_control', None) is self.control):
            return self.db.upsert_model(row)
        if self.control is not None:
            return self.control.write(self.db.upsert_model, row)
        return self.db.upsert_model(row)

    # ---------- 网络基础 ----------
    def _opener(self):
        proxy = self.net.get("proxy")
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return urllib.request.build_opener(*handlers)

    def _get_json(self, url: str, headers=None, timeout=20):
        self._checkpoint()
        req = urllib.request.Request(url, headers={
            "User-Agent": "AIHub/1.0 (local asset manager)",
            **(headers or {}),
        })
        token = self.net.get("civitai_token")
        if token and "civitai" in url:
            req.add_header("Authorization", f"Bearer {token}")
        request_timeout = min(float(timeout), REQUEST_TIMEOUT_SECONDS)
        if self.control is not None:
            request_timeout = min(request_timeout, self.control.remaining())
        clock = self.control.clock if self.control is not None else time.monotonic
        request_deadline = clock() + request_timeout

        def request_checkpoint():
            self._checkpoint()
            if clock() >= request_deadline:
                raise UpdateRequestError('单次请求超过时限。')

        try:
            with self._opener().open(req, timeout=request_timeout) as resp:
                request_checkpoint()
                body = bytearray()
                read_chunk = getattr(resp, 'read1', resp.read)
                while True:
                    request_checkpoint()
                    chunk = read_chunk(min(65536, MAX_RESPONSE_BYTES + 1 - len(body)))
                    request_checkpoint()
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise UpdateRequestError('远端响应过大，已停止读取。')
                result = json.loads(body.decode('utf-8', 'replace'))
                if not isinstance(result, dict):
                    raise UpdateRequestError('远端响应格式不正确。')
                self._checkpoint()
        except CheckStopped:
            raise
        except (urllib.error.URLError, OSError, http.client.HTTPException,
                json.JSONDecodeError, UpdateRequestError) as error:
            self._checkpoint()
            self.consecutive_request_failures += 1
            if (self.control is not None and self.consecutive_request_failures >=
                    MAX_CONSECUTIVE_REQUEST_FAILURES):
                raise CheckStopped('network_failures') from None
            raise UpdateRequestError('远端请求失败或响应无效，请稍后重试。') from None
        self.consecutive_request_failures = 0
        return result

    # ---------- 来源解析 ----------
    def resolve_source(self, model: dict, allow_search=True) -> dict:
        """多策略解析下载来源。返回 {url, type, confidence, note}"""
        self._checkpoint()
        path, hdr = model["path"], jload(model.get("header_meta"), {})
        # 1. safetensors modelspec
        for k in ("modelspec.url", "modelspec.timestep_url"):
            v = hdr.get(k)
            if v and re.match(r"https?://", str(v)):
                t = "civitai" if "civitai" in str(v) else ("huggingface" if "huggingface" in str(v) else "web")
                return {"url": str(v), "type": t, "confidence": "header", "note": "模型内嵌 modelspec 元数据"}
        # 2. sidecar 文件
        for cand in _sidecar_paths(path):
            self._checkpoint()
            urls = _urls_in_file(cand)
            if urls:
                t = "civitai" if "civitai" in urls[0] else ("huggingface" if "huggingface" in urls[0] else "web")
                return {"url": urls[0], "type": t, "confidence": "sidecar", "note": f"伴随文件 {os.path.basename(cand)}"}
        # 3. 手动登记表
        reg = _load_registry()
        hit = reg.get(model.get("norm_name") or model["filename"].lower())
        if hit:
            return {"url": hit, "type": "manual", "confidence": "registry", "note": "手动登记"}
        # 4. Civitai 文件名搜索
        if allow_search and "civitai" in (self.net.get("civitai_base") or ""):
            hit = self._search_civitai(model)
            if hit:
                return {"url": hit["url"], "type": "civitai", "confidence": "search",
                        "note": f"文件名搜索命中：{hit['name']}（低置信，请人工确认）"}
        return {"url": None, "type": None, "confidence": "none", "note": "未找到来源"}

    def _search_civitai(self, model: dict):
        query = _clean_name(model["filename"])
        if not query:
            return None
        base = self.net.get("civitai_base")
        try:
            url = f"{base}/api/v1/models?query={urllib.parse.quote(query)}&limit=5" + \
                  ("&token=" + self.net["civitai_token"] if self.net.get("civitai_token") else "")
            data = self._get_json(url)
        except (CheckStopped, UpdateRequestError):
            raise
        best, best_ratio = None, 0.0
        for item in data.get("items", []):
            ratio = difflib.SequenceMatcher(None, query.lower(),
                                            (item.get("name") or "").lower()).ratio()
            if ratio > best_ratio:
                best, best_ratio = item, ratio
        if best and best_ratio >= 0.62:
            return {"url": f"{base}/models/{best['id']}", "name": best.get("name")}
        return None

    # ---------- 更新检查 ----------
    def check_one(self, model: dict, resolve_if_missing=True) -> dict:
        """检查单个模型。返回 {state, message}。state: ok/available/maybe/error/unknown"""
        self._checkpoint()
        url = model.get("source_url")
        if not url:
            try:
                src = self.resolve_source(model)
            except CheckStopped:
                raise
            except UpdateRequestError as error:
                self._save_state(model, 'error', str(error))
                return {'state': 'error', 'message': str(error)}
            if src["url"]:
                model["source_url"], model["source_type"], model["source_conf"] = \
                    src["url"], src["type"], src["confidence"]
                self._write({"path": model["path"], "source_url": src["url"],
                                      "source_type": src["type"], "source_conf": src["confidence"]})
                url = src["url"]
            else:
                self._save_state(model, "unknown", "无来源信息，无法检查")
                return {"state": "unknown", "message": "无来源信息"}
        if "civitai" in url:
            return self._check_civitai(model, url)
        if "huggingface" in url:
            return self._check_hf(model, url)
        self._save_state(model, "unknown", "来源类型不支持自动检查，请人工核对")
        return {"state": "unknown", "message": "来源类型不支持"}

    def _check_civitai(self, model: dict, url: str) -> dict:
        base = self.net.get("civitai_base") or "https://civitai.com"
        m = CIVITAI_MODEL_RE.search(url)
        if not m:
            self._save_state(model, "unknown", "URL 中无模型 ID")
            return {"state": "unknown", "message": "URL 中无模型 ID"}
        mid = m.group(1)
        vm = CIVITAI_VER_RE.search(url)
        try:
            data = self._get_json(f"{base}/api/v1/models/{mid}")
        except CheckStopped:
            raise
        except Exception as e:
            msg = f"Civitai 请求失败：{e}"
            self._save_state(model, "error", msg)
            return {"state": "error", "message": msg}
        versions = data.get("modelVersions") or []
        if not versions:
            self._save_state(model, "unknown", "远端无版本信息")
            return {"state": "unknown", "message": "远端无版本信息"}
        latest = versions[0]
        latest_id, latest_name = str(latest.get("id")), latest.get("name")
        latest_date = (latest.get("updatedAt") or latest.get("createdAt") or "")
        preview_url = None
        imgs = latest.get("images") or []
        if imgs:
            preview_url = imgs[0].get("url")
        known_id = model.get("civitai_version_id") or (vm.group(1) or vm.group(2) if vm else None)
        known_id = str(known_id) if known_id else None
        if known_id and known_id == latest_id:
            state, msg = "ok", "已是最新版本"
        elif known_id:
            state, msg = "available", f"有新版本：{latest_name or latest_id}（{latest_date[:10]}）"
        else:
            # 未绑定版本：比较远端发布时间与本地文件 mtime
            mt = model.get("mtime") or 0
            try:
                remote_ts = time.mktime(time.strptime(latest_date[:19], "%Y-%m-%dT%H:%M:%S"))
            except Exception:
                remote_ts = 0
            if remote_ts and mt and remote_ts > mt + 86400:
                state = "maybe"
                msg = f"远端最新版本晚于本地文件（{latest_date[:10]}），疑似有更新"
            else:
                state = "ok"
                msg = "本地较新或一致（未绑定精确版本）"
        self._write({
            "path": model["path"],
            "civitai_model_id": mid,
            "civitai_version_id": known_id,
            "latest_version_id": latest_id,
            "latest_version_name": latest_name,
            "latest_version_date": latest_date,
            "latest_base_model": latest.get("baseModel"),
            "preview_url": preview_url,
            "update_state": state,
            "last_checked": time.strftime("%Y-%m-%d %H:%M:%S"),
            "check_error": None if state not in ("error",) else msg,
        })
        return {"state": state, "message": msg}

    def _check_hf(self, model: dict, url: str) -> dict:
        m = HF_RE.search(url)
        if not m:
            self._save_state(model, "unknown", "URL 中无仓库 ID")
            return {"state": "unknown", "message": "URL 中无仓库 ID"}
        repo = m.group(1).rstrip("/")
        base = self.net.get("hf_base") or "https://huggingface.co"
        try:
            data = self._get_json(f"{base}/api/models/{repo}")
        except CheckStopped:
            raise
        except Exception as e:
            msg = f"HuggingFace 请求失败：{e}"
            self._save_state(model, "error", msg)
            return {"state": "error", "message": msg}
        last_mod = data.get("lastModified") or ""
        mt = model.get("mtime") or 0
        try:
            remote_ts = time.mktime(time.strptime(last_mod[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            remote_ts = 0
        if remote_ts and mt and remote_ts > mt + 86400:
            state = "maybe"
            msg = f"仓库有更新（lastModified {last_mod[:10]}）"
        else:
            state = "ok"
            msg = "本地与仓库一致或本地较新"
        self._write({
            "path": model["path"],
            "latest_version_date": last_mod,
            "update_state": state,
            "last_checked": time.strftime("%Y-%m-%d %H:%M:%S"),
            "check_error": None,
        })
        return {"state": state, "message": msg}

    def _save_state(self, model: dict, state: str, msg: str):
        self._write({
            "path": model["path"], "update_state": state,
            "last_checked": time.strftime("%Y-%m-%d %H:%M:%S"),
            "check_error": msg if state in ("error", "unknown") else None,
        })

    # ---------- 批量 ----------
    def check_many(self, rows, progress_every=1):
        # CLI batch checks receive the same budget and request-failure guard.
        if self.control is None:
            self.control = CheckControl()
        total = len(rows)
        done = 0
        summary = {"ok": 0, "available": 0, "maybe": 0, "error": 0, "unknown": 0}
        for r in rows:
            self._checkpoint()
            try:
                res = self.check_one(dict(r))
            except CheckStopped:
                raise
            except Exception as e:
                res = {"state": "error", "message": str(e)}
            summary[res["state"]] = summary.get(res["state"], 0) + 1
            done += 1
            if done % progress_every == 0 and self.progress_cb:
                self.progress_cb(f"更新检查 {done}/{total}："
                                 f"最新 {summary['ok']} · 可更新 {summary['available'] + summary['maybe']} · "
                                 f"请求或检查失败 {summary['error']} · 无法判断 {summary['unknown']}")
            if done < total:
                interval = float(self.net.get('request_interval') or 1.0)
                if not math.isfinite(interval) or interval < 0:
                    raise ValueError('请求间隔必须是有限的非负秒数。')
                self.control.wait(interval)
        self._checkpoint()
        return summary


# ---------- 工具 ----------

def _sidecar_paths(model_path: str):
    base, _ = os.path.splitext(model_path)
    parent = os.path.dirname(model_path)
    cands = [base + ext for ext in (".json", ".txt", ".md", ".civitai", ".url")]
    cands.append(os.path.join(parent, "metadata", os.path.basename(base) + ".json"))
    return [c for c in cands if os.path.isfile(c)]


def _urls_in_file(path: str):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(256 * 1024)
    except OSError:
        return []
    urls = re.findall(r"https?://[^\s\"'<>\\]+", text)
    priority = [u for u in urls if "civitai.com/models" in u or "huggingface.co" in u]
    return priority + [u for u in urls if u not in priority][:3]


def _load_registry() -> dict:
    try:
        with open(cfgmod.SOURCES_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_registry(reg: dict):
    os.makedirs(cfgmod.DATA_DIR, exist_ok=True)
    with open(cfgmod.SOURCES_PATH, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=2)


def _clean_name(filename: str) -> str:
    stem = os.path.splitext(filename)[0]
    stem = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", stem)          # 去括号段
    stem = re.sub(r"[-_. ]?\d{4,}([-_.]\d+)*$", " ", stem)     # 去尾部步数
    stem = re.sub(r"\b(v\d+|final|fixed|pruned|fp16|fp8|f16|e?epoch\d+|s\d+|comfyui)\b", " ", stem, flags=re.I)
    stem = re.sub(r"[\\/]+", " ", stem)
    stem = re.sub(r"[_\-.]+", " ", stem)
    return re.sub(r"\s+", " ", stem).strip()
