#!/usr/bin/env python3
"""Standalone backend adapter for BOSS Zhipin Desktop App (PyWebView).

Fully self-contained for both source execution and PyInstaller frozen `.exe`:
- Uses bundled `vendor.boss_cdp_raw`, `vendor.job_summary`, and `vendor/data/city_codes.json`.
- Launches scraping & browser tasks via `[sys.executable, "--worker", ...]` in frozen mode
  (no external Python required on target machines; clean child process isolation & cancellation).
- Stores user settings, batch queues, schedules, and WebView2 cache under
  `%LOCALAPPDATA%\\BossZhipinDesktop` so the app works from any read-only directory.
"""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

IS_FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent


def get_user_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        path = Path(base) / "BossZhipinDesktop"
    else:
        path = Path.home() / ".boss-zhipin-desktop"
    path.mkdir(parents=True, exist_ok=True)
    return path


USER_DATA_DIR = get_user_data_dir()
SETTINGS_PATH = USER_DATA_DIR / "gui_settings.json"
BATCH_CONFIG_PATH = USER_DATA_DIR / "batch_config.json"
SCHEDULES_PATH = USER_DATA_DIR / "schedules.json"
WEBVIEW_STORAGE_DIR = USER_DATA_DIR / "webview2_data"

FALLBACK_FILTERS = {
    "scale": {
        "不限": "",
        "0-20人": "301",
        "20-99人": "302",
        "100-499人": "303",
        "500-999人": "304",
        "1000-9999人": "305",
        "10000人以上": "306",
    },
    "stage": {
        "不限": "",
        "未融资": "801",
        "天使轮": "802",
        "A轮": "803",
        "B轮": "804",
        "C轮": "805",
        "D轮及以上": "806",
        "已上市": "807",
        "不需要融资": "808",
    },
    "salary": {
        "不限": "",
        "3K以下": "402",
        "3-5K": "403",
        "5-10K": "404",
        "10-20K": "405",
        "20-50K": "406",
        "50K以上": "407",
    },
    "experience": {
        "不限": "",
        "在校生": "108",
        "应届生": "102",
        "经验不限": "101",
        "1年以内": "103",
        "1-3年": "104",
        "3-5年": "105",
        "5-10年": "106",
        "10年以上": "107",
    },
    "degree": {
        "不限": "",
        "初中及以下": "209",
        "中专/中技": "208",
        "高中": "206",
        "大专": "202",
        "本科": "203",
        "硕士": "204",
        "博士": "205",
    },
    "industry": {
        "不限": "",
        "互联网": "1001",
        "电子商务": "1002",
        "金融": "1003",
        "游戏": "1004",
        "企业服务": "1005",
        "教育培训": "1006",
        "社交网络": "1007",
        "医疗健康": "1008",
        "生活服务": "1009",
        "广告营销": "1010",
    },
}

HOT_CITIES = [
    "全国", "上海", "北京", "深圳", "杭州", "广州", "成都", "苏州", "南京",
    "武汉", "西安", "厦门", "长沙", "重庆", "天津", "郑州", "合肥",
    "青岛", "宁波", "无锡", "佛山", "东莞", "珠海", "福州", "济南",
]

RISK_KEYWORDS = (
    "环境存在异常",
    "访问频繁",
    "操作太频繁",
    "安全校验",
    "滑块",
    "未登录",
    "登录已失效",
    "请先登录",
    "LoginGateError",
    "无法连接 Chrome CDP",
    "CDP 未就绪",
)

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _read_json(path: Path, default: Any) -> Any:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _write_json(path: Path, payload: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


# ------------------------------------------------------------------ Settings
def load_settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "browser": "chrome",
        "cdp_port": 9222,
        "keyword": "AI Agent",
        "city": "上海",
        "pages": 3,
        "company": "",
        "scale": "",
        "stage": "",
        "salary": "",
        "experience": "",
        "degree": "",
        "industry": "",
        "detail": True,
        "max_details": 0,
        "format": "json",
        "analysis": True,
        "close_chrome": False,
        "allow_dom_fallback": False,
        "no_wait_login": False,
        "output_path": "",
        "merge_path": "",
        "diff_base": "",
    }
    saved = _read_json(SETTINGS_PATH, {})
    if isinstance(saved, dict):
        defaults.update(saved)
    return defaults


def save_settings(data: dict[str, Any]) -> None:
    current = load_settings()
    current.update(data)
    _write_json(SETTINGS_PATH, current)


# ------------------------------------------------------------------ Batch Config
def default_batch_config() -> dict[str, Any]:
    return {
        "delay_sec": 20,
        "jitter_sec": 15,
        "rounds": 1,
        "round_interval_min": 60,
        "stop_on_risk": True,
        "use_global_filters": True,
        "items": [],
    }


def load_batch_config() -> dict[str, Any]:
    cfg = default_batch_config()
    saved = _read_json(BATCH_CONFIG_PATH, {})
    if isinstance(saved, dict):
        cfg.update(saved)
    if not isinstance(cfg.get("items"), list):
        cfg["items"] = []
    return cfg


def save_batch_config(cfg: dict[str, Any]) -> dict[str, Any]:
    merged = default_batch_config()
    if isinstance(cfg, dict):
        merged.update(cfg)
    merged["delay_sec"] = max(0, min(600, int(merged.get("delay_sec") or 0)))
    merged["jitter_sec"] = max(0, min(300, int(merged.get("jitter_sec") or 0)))
    merged["rounds"] = max(0, min(999, int(merged.get("rounds") if merged.get("rounds") is not None else 1)))
    merged["round_interval_min"] = max(1, min(1440, int(merged.get("round_interval_min") or 60)))
    merged["stop_on_risk"] = bool(merged.get("stop_on_risk", True))
    merged["use_global_filters"] = bool(merged.get("use_global_filters", True))

    clean_items: list[dict[str, Any]] = []
    for raw in merged.get("items") or []:
        if not isinstance(raw, dict):
            continue
        kw = str(raw.get("keyword") or "").strip()
        city = str(raw.get("city") or "上海").strip()
        if not kw:
            continue
        clean_items.append({
            "id": str(raw.get("id") or uuid.uuid4().hex[:8]),
            "enabled": bool(raw.get("enabled", True)),
            "keyword": kw,
            "city": city,
            "pages": max(1, min(20, int(raw.get("pages") or 3))),
            "company": str(raw.get("company") or "").strip(),
            "detail": bool(raw.get("detail", True)),
            "max_details": max(0, int(raw.get("max_details") or 0)),
            "format": str(raw.get("format") or "json").lower() if str(raw.get("format") or "").lower() in ("json", "csv") else "json",
            "filters": raw.get("filters") if isinstance(raw.get("filters"), dict) else {},
        })
    merged["items"] = clean_items
    _write_json(BATCH_CONFIG_PATH, merged)
    return merged


# ------------------------------------------------------------------ Schedules
def load_schedules() -> list[dict[str, Any]]:
    raw = _read_json(SCHEDULES_PATH, [])
    if not isinstance(raw, list):
        return []
    now = datetime.now()
    result: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rule = normalize_schedule(item, now=now)
        result.append(rule)
    return result


def save_schedules(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    now = datetime.now()
    normalized = [normalize_schedule(r, now=now) for r in rules if isinstance(r, dict)]
    _write_json(SCHEDULES_PATH, normalized)
    return normalized


def normalize_schedule(raw: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now()
    mode = str(raw.get("mode") or "interval").lower()
    if mode not in ("interval", "daily"):
        mode = "interval"
    target_type = str(raw.get("target_type") or "single").lower()
    if target_type not in ("single", "batch"):
        target_type = "single"

    daily_time = str(raw.get("daily_time") or "09:30").strip()
    if not re.fullmatch(r"\d{2}:\d{2}", daily_time):
        daily_time = "09:30"
    hh, mm = map(int, daily_time.split(":"))
    hh = max(0, min(23, hh))
    mm = max(0, min(59, mm))
    daily_time = f"{hh:02d}:{mm:02d}"

    raw_wd = raw.get("weekdays")
    if isinstance(raw_wd, list):
        weekdays = sorted({int(x) for x in raw_wd if str(x).isdigit() and 0 <= int(x) <= 6})
    else:
        weekdays = [0, 1, 2, 3, 4, 5, 6]
    if not weekdays:
        weekdays = [0, 1, 2, 3, 4, 5, 6]

    interval_min = max(1, min(10080, int(raw.get("interval_minutes") or 60)))
    rule: dict[str, Any] = {
        "id": str(raw.get("id") or uuid.uuid4().hex[:10]),
        "name": str(raw.get("name") or "定时抓取任务").strip() or "定时抓取任务",
        "enabled": bool(raw.get("enabled", True)),
        "target_type": target_type,
        "mode": mode,
        "interval_minutes": interval_min,
        "daily_time": daily_time,
        "weekdays": weekdays,
        "auto_launch_browser": bool(raw.get("auto_launch_browser", True)),
        "params": raw.get("params") if isinstance(raw.get("params"), dict) else {},
        "last_run_at": str(raw.get("last_run_at") or ""),
        "last_status": str(raw.get("last_status") or ""),
        "last_summary": str(raw.get("last_summary") or ""),
        "run_count": max(0, int(raw.get("run_count") or 0)),
        "next_run_ts": float(raw.get("next_run_ts") or 0.0),
        "next_run_display": "",
    }

    if rule["enabled"]:
        # Recompute if missing or stale in past beyond 2 minutes
        if rule["next_run_ts"] <= 0 or (
            mode == "daily" and rule["next_run_ts"] < now.timestamp() - 120
        ):
            nxt = compute_next_run_dt(rule, now=now)
            rule["next_run_ts"] = nxt.timestamp()
        elif mode == "interval" and rule["next_run_ts"] < now.timestamp() - 120:
            nxt = compute_next_run_dt(rule, now=now)
            rule["next_run_ts"] = nxt.timestamp()
        rule["next_run_display"] = format_next_run(rule["next_run_ts"], now=now)
    else:
        rule["next_run_ts"] = 0.0
        rule["next_run_display"] = "已暂停"
    return rule


def compute_next_run_dt(rule: dict[str, Any], now: datetime | None = None) -> datetime:
    now = (now or datetime.now()).replace(second=0, microsecond=0)
    mode = rule.get("mode", "interval")
    if mode == "interval":
        mins = max(1, int(rule.get("interval_minutes") or 60))
        return datetime.now() + timedelta(minutes=mins)

    hh, mm = map(int, str(rule.get("daily_time") or "09:30").split(":"))
    weekdays = set(rule.get("weekdays") or range(7))
    real_now = datetime.now()
    for day_offset in range(0, 8):
        cand_date = real_now.date() + timedelta(days=day_offset)
        if cand_date.weekday() not in weekdays:
            continue
        cand_dt = datetime(cand_date.year, cand_date.month, cand_date.day, hh, mm, 0)
        if cand_dt > real_now + timedelta(seconds=5):
            return cand_dt
    return real_now + timedelta(days=1)


def format_next_run(ts: float, now: datetime | None = None) -> str:
    if not ts or ts <= 0:
        return "—"
    now = now or datetime.now()
    dt = datetime.fromtimestamp(ts)
    if dt.date() == now.date():
        return f"今天 {dt.strftime('%H:%M')}"
    if dt.date() == (now + timedelta(days=1)).date():
        return f"明天 {dt.strftime('%H:%M')}"
    wd = WEEKDAY_NAMES[dt.weekday()]
    return f"{dt.strftime('%m-%d')}({wd}) {dt.strftime('%H:%M')}"


def looks_like_risk_or_login_error(text: str) -> bool:
    return any(kw in text for kw in RISK_KEYWORDS)


# ------------------------------------------------------------------ Python Resolver
def resolve_python_executable() -> str:
    if IS_FROZEN:
        return sys.executable
    if sys.executable and Path(sys.executable).name.lower() == "pythonw.exe":
        sibling = Path(sys.executable).with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return sys.executable


# ------------------------------------------------------------------ Backend Facade
class ScraperBackend:
    """Self-contained facade using bundled `vendor.boss_cdp_raw` & `vendor.job_summary`."""

    def __init__(self) -> None:
        self.default_result_dir = Path.home() / ".boss-zhipin-scraper" / "job-result"
        self.default_result_dir.mkdir(parents=True, exist_ok=True)
        self._boss_mod = None
        self._summary_mod = None
        self._load_modules()

    def _load_modules(self) -> None:
        bundle_str = str(BUNDLE_DIR)
        if bundle_str not in sys.path:
            sys.path.insert(0, bundle_str)
        try:
            from vendor import boss_cdp_raw, job_summary

            self._boss_mod = boss_cdp_raw
            self._summary_mod = job_summary
            if getattr(boss_cdp_raw, "DEFAULT_RESULT_DIR", None):
                self.default_result_dir = Path(boss_cdp_raw.DEFAULT_RESULT_DIR).expanduser()
                self.default_result_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            self._boss_mod = None
            self._summary_mod = None

    def is_ready(self) -> bool:
        return self._boss_mod is not None

    def get_version(self) -> str:
        if self._boss_mod is not None:
            return str(getattr(self._boss_mod, "__version__", "2.4.0"))
        return "2.4.0"

    def get_filter_options(self) -> dict[str, list[dict[str, str]]]:
        source_maps: dict[str, dict[str, str]] = {}
        if self._boss_mod is not None:
            mapping_attrs = {
                "scale": "SCALE_MAP",
                "stage": "STAGE_MAP",
                "salary": "SALARY_MAP",
                "experience": "EXPERIENCE_MAP",
                "degree": "DEGREE_MAP",
                "industry": "INDUSTRY_MAP",
            }
            for key, attr in mapping_attrs.items():
                raw_map = getattr(self._boss_mod, attr, None)
                if isinstance(raw_map, dict) and raw_map:
                    cleaned = {"不限": ""}
                    for k, v in raw_map.items():
                        if k == "不限" or str(v) == "0":
                            cleaned["不限"] = ""
                        else:
                            cleaned[str(k)] = str(v)
                    source_maps[key] = cleaned
        for key, fallback in FALLBACK_FILTERS.items():
            source_maps.setdefault(key, fallback)

        return {
            key: [{"label": label, "code": code} for label, code in mp.items()]
            for key, mp in source_maps.items()
        }

    def get_city_codes(self) -> dict[str, str]:
        if self._boss_mod is not None:
            try:
                name_to_code, _ = self._boss_mod.load_local_city_map()
                if isinstance(name_to_code, dict) and name_to_code:
                    return {str(k): str(v) for k, v in name_to_code.items() if k and v}
            except Exception:
                pass
        for cand in (
            BUNDLE_DIR / "vendor" / "data" / "city_codes.json",
            APP_DIR / "vendor" / "data" / "city_codes.json",
        ):
            if cand.is_file():
                try:
                    raw = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and raw:
                        return {str(k): str(v) for k, v in raw.items() if k and v}
                except Exception:
                    pass
        return {}

    def get_cities(self) -> list[str]:
        city_map = self.get_city_codes()
        city_names = list(city_map.keys())

        ordered: list[str] = []
        seen: set[str] = set()
        for c in HOT_CITIES:
            if c not in seen and (not city_names or c in city_names):
                ordered.append(c)
                seen.add(c)
        # Preserve the natural A-Z Pinyin ordering from city_codes.json
        for c in city_names:
            if c not in seen:
                ordered.append(c)
                seen.add(c)
        return ordered or HOT_CITIES

    def check_cdp_status(self, port: int = 9222) -> dict[str, Any]:
        url = f"http://127.0.0.1:{int(port)}/json/version"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=1.2) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {
                "online": True,
                "port": int(port),
                "browser": data.get("Browser", "Chrome/Edge CDP"),
            }
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return {"online": False, "port": int(port), "browser": ""}

    def build_subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def build_worker_args(self, action: str, params: dict[str, Any] | None = None) -> list[str]:
        """Return pure CLI flags consumed by `boss_cdp_raw.main()`."""
        params = params or {}
        args: list[str] = []
        port = int(params.get("cdp_port") or 9222)

        if action == "setup":
            browser = str(params.get("browser") or "chrome").lower()
            args.append("--setup-edge" if browser == "edge" else "--setup-chrome")
            args.extend(["--cdp-port", str(port)])
            if params.get("no_wait_login"):
                args.append("--no-wait-login")
            if params.get("copy_login_state"):
                args.append("--copy-login-state")
            if params.get("reset_profile"):
                args.append("--reset-chrome-profile")
            return args

        if action == "check":
            return ["--check", "--cdp-port", str(port)]

        if action == "smoke":
            return ["--smoke-test", "--cdp-port", str(port)]

        if action == "stop":
            browser = str(params.get("browser") or "chrome").lower()
            return ["--stop-edge" if browser == "edge" else "--stop-chrome"]

        if action == "scrape":
            keyword = str(params.get("keyword") or "AI Agent").strip()
            city = str(params.get("city") or "上海").strip()
            pages = max(1, min(20, int(params.get("pages") or 3)))
            fmt = str(params.get("format") or "json").lower()
            if fmt not in ("json", "csv"):
                fmt = "json"

            args.extend([
                "--keyword", keyword,
                "--city", city,
                "--pages", str(pages),
                "--cdp-port", str(port),
                "--format", fmt,
            ])

            company = str(params.get("company") or "").strip()
            if company:
                args.extend(["--company", company])

            for fkey in ("scale", "stage", "salary", "experience", "degree", "industry"):
                val = str(params.get(fkey) or "").strip()
                if val and val != "0":
                    args.extend([f"--{fkey}", val])

            if params.get("detail", True):
                args.append("--detail")
                max_details = int(params.get("max_details") or 0)
                if max_details > 0:
                    args.extend(["--max-details", str(max_details)])
            else:
                args.append("--no-detail")

            if params.get("analysis", True):
                args.append("--analysis")
            if params.get("close_chrome"):
                args.append("--close-chrome")
            if params.get("allow_dom_fallback"):
                args.append("--allow-dom-fallback")

            output_path = str(params.get("output_path") or "").strip()
            if output_path:
                args.extend(["--output", output_path])
            merge_path = str(params.get("merge_path") or "").strip()
            if merge_path:
                args.extend(["--merge", merge_path])
            diff_base = str(params.get("diff_base") or "").strip()
            if diff_base:
                args.extend(["--diff-base", diff_base])
            return args

        raise ValueError(f"未知操作: {action}")

    def build_command(self, action: str, params: dict[str, Any] | None = None) -> list[str]:
        worker_args = self.build_worker_args(action, params)
        if IS_FROZEN:
            return [sys.executable, "--worker", *worker_args]
        py = resolve_python_executable()
        app_entry = BUNDLE_DIR / "app.py"
        return [py, "-u", str(app_entry), "--worker", *worker_args]

    def list_result_files(self, result_dir: str | None = None) -> list[dict[str, Any]]:
        directory = Path(result_dir).expanduser() if result_dir else self.default_result_dir
        if not directory.is_dir():
            return []

        entries: list[dict[str, Any]] = []
        json_files = sorted(
            directory.glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for path in json_files:
            name_lower = path.name.lower()
            if "detail" in name_lower and not name_lower.startswith("boss_jobs_"):
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue

            if isinstance(payload, dict) and isinstance(payload.get("jobs"), list):
                jobs = payload["jobs"]
                keyword = str(payload.get("keyword") or "")
                city = str(payload.get("city") or "")
                company_filter = str(payload.get("company_filter") or "")
                scraped_at = str(payload.get("scraped_at") or "")
            elif isinstance(payload, list) and payload and isinstance(payload[0], dict):
                if "jd" in payload[0] and "boss_name" not in payload[0]:
                    continue
                jobs = payload
                keyword = ""
                city = ""
                company_filter = ""
                scraped_at = ""
            else:
                continue

            mtime = datetime.fromtimestamp(path.stat().st_mtime)
            new_count = sum(1 for j in jobs if isinstance(j, dict) and j.get("is_new"))
            tag_parts = [p for p in (keyword, city) if p]
            meta_tag = " @ ".join(tag_parts) if tag_parts else "本地结果"
            display = f"{path.name}  |  {meta_tag} ({len(jobs)}条)  ·  {mtime.strftime('%m-%d %H:%M')}"
            entries.append({
                "path": str(path),
                "name": path.name,
                "display": display,
                "keyword": keyword,
                "city": city,
                "company_filter": company_filter,
                "total": len(jobs),
                "new_count": new_count,
                "scraped_at": scraped_at or mtime.strftime("%Y-%m-%d %H:%M"),
                "mtime": mtime.strftime("%Y-%m-%d %H:%M"),
            })
        return entries

    def load_result_bundle(self, json_path: str) -> dict[str, Any]:
        path = Path(json_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"结果文件不存在: {path}")

        if self._summary_mod is not None:
            jobs, metadata = self._summary_mod.load_jobs_file(str(path))
            details = self._load_matched_details(path, jobs)
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                jobs = raw.get("jobs", []) if isinstance(raw.get("jobs"), list) else []
                metadata = {
                    "keyword": raw.get("keyword", ""),
                    "city": raw.get("city", ""),
                    "company_filter": raw.get("company_filter", ""),
                    "source": str(path),
                }
            elif isinstance(raw, list):
                jobs = raw
                metadata = {"keyword": "", "city": "", "company_filter": "", "source": str(path)}
            else:
                jobs, metadata = [], {"keyword": "", "city": "", "company_filter": "", "source": str(path)}
            details = []

        detail_by_id: dict[str, dict[str, Any]] = {}
        detail_by_link: dict[str, dict[str, Any]] = {}
        for d in details:
            if not isinstance(d, dict):
                continue
            jid = str(d.get("job_id") or "").strip()
            link = str(d.get("job_link") or d.get("link") or "").strip()
            if jid:
                detail_by_id[jid] = d
            if link:
                detail_by_link[link] = d

        enriched_jobs: list[dict[str, Any]] = []
        for idx, job in enumerate(jobs):
            if not isinstance(job, dict):
                continue
            jid = str(job.get("job_id") or "").strip()
            link = str(job.get("job_link") or "").strip()
            detail = detail_by_id.get(jid) or detail_by_link.get(link) or {}
            salary_text = str(job.get("salary") or "")
            s_min, s_max, s_mid = parse_salary_k(salary_text)
            active_status = str(
                detail.get("boss_active_status")
                or job.get("boss_active_status")
                or ""
            ).strip()
            scale_stage = " / ".join(
                p for p in (
                    str(job.get("company_scale") or "").strip(),
                    str(job.get("company_stage") or "").strip(),
                )
                if p
            )
            detail_skills = detail.get("skill_tags") if isinstance(detail.get("skill_tags"), list) else []
            skills_str = str(job.get("skills") or "")
            if detail_skills and not skills_str:
                skills_str = " | ".join(str(s) for s in detail_skills if s)

            enriched_jobs.append({
                "index": idx + 1,
                "job_id": jid,
                "is_new": bool(job.get("is_new")),
                "title": str(job.get("title") or ""),
                "salary": salary_text,
                "salary_min": s_min,
                "salary_max": s_max,
                "salary_mid": s_mid,
                "boss_name": str(job.get("boss_name") or job.get("company") or ""),
                "boss_title": str(job.get("boss_title") or ""),
                "boss_active_status": active_status,
                "company_scale": str(job.get("company_scale") or ""),
                "company_stage": str(job.get("company_stage") or ""),
                "company_industry": str(job.get("company_industry") or ""),
                "scale_stage": scale_stage,
                "location": str(job.get("location") or ""),
                "tags": str(job.get("tags") or ""),
                "job_labels": str(job.get("job_labels") or ""),
                "skills": skills_str,
                "welfare": str(job.get("welfare") or ""),
                "job_link": link,
                "company_link": str(job.get("company_link") or ""),
                "jd": str(detail.get("jd") or ""),
                "detail_skills": [str(s) for s in detail_skills if s],
            })

        return {
            "path": str(path),
            "name": path.name,
            "metadata": metadata,
            "jobs": enriched_jobs,
            "details_count": len(details),
            "raw_jobs": jobs,
            "raw_details": details,
        }

    def _load_matched_details(self, job_path: Path, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._summary_mod is None:
            return []
        try:
            details = self._summary_mod.load_details_for_input(
                str(job_path),
                detail_path=None,
                result_dir=str(job_path.parent),
            )
            if details:
                return self._summary_mod.filter_details_for_jobs(jobs, details)
        except Exception:
            pass
        return []

    def generate_summary(
        self,
        json_path: str,
        company_filter: str = "",
        top: int = 12,
    ) -> dict[str, Any]:
        bundle = self.load_result_bundle(json_path)
        jobs = bundle["raw_jobs"]
        details = bundle["raw_details"]
        meta = bundle["metadata"]
        company_filter_clean = str(company_filter or "").strip()

        if self._summary_mod is not None and self._boss_mod is not None:
            if company_filter_clean:
                jobs, _ = self._boss_mod.filter_job_records(jobs, company_filter_clean)
                details = self._boss_mod.filter_details_to_jobs(jobs, details, company_filter_clean)
                effective_company = ",".join(self._boss_mod.parse_company_filter(company_filter_clean))
            else:
                effective_company = str(meta.get("company_filter") or "")

            summary = self._summary_mod.build_summary(
                jobs,
                details,
                search_keyword=meta.get("keyword", ""),
                city=meta.get("city", ""),
                top=max(1, int(top)),
                company_filter=effective_company,
            )
            return {
                "summary": summary,
                "summary_text": self._summary_mod.format_summary(summary),
                "prompt_text": self._summary_mod.build_prompt(summary),
            }

        return {
            "summary": {
                "keyword": meta.get("keyword", ""),
                "city": meta.get("city", ""),
                "company_filter": company_filter_clean,
                "total_jobs": len(jobs),
                "total_details": len(details),
                "salary_ranges": [],
                "experience": [],
                "degrees": [],
                "districts": [],
                "companies": [],
                "skill_tags": [],
                "jd_terms": [],
            },
            "summary_text": f"共加载 {len(jobs)} 条岗位",
            "prompt_text": "",
        }


def parse_salary_k(salary: str) -> tuple[float, float, float]:
    text = str(salary or "").strip()
    if not text:
        return (0.0, 0.0, 0.0)
    m = re.search(r"(\d+(?:\.\d+)?)\s*[-~–]\s*(\d+(?:\.\d+)?)\s*[Kk]", text)
    if m:
        lo, hi = float(m.group(1)), float(m.group(2))
        return (lo, hi, round((lo + hi) / 2.0, 2))
    m_single = re.search(r"(\d+(?:\.\d+)?)\s*[Kk]", text)
    if m_single:
        val = float(m_single.group(1))
        return (val, val, val)
    m_day = re.search(r"(\d+)\s*[-~–]\s*(\d+)\s*元/天", text)
    if m_day:
        lo = round(float(m_day.group(1)) * 21.75 / 1000.0, 2)
        hi = round(float(m_day.group(2)) * 21.75 / 1000.0, 2)
        return (lo, hi, round((lo + hi) / 2.0, 2))
    m_month = re.search(r"(\d+)\s*[-~–]\s*(\d+)\s*元/月", text)
    if m_month:
        lo = round(float(m_month.group(1)) / 1000.0, 2)
        hi = round(float(m_month.group(2)) / 1000.0, 2)
        return (lo, hi, round((lo + hi) / 2.0, 2))
    return (0.0, 0.0, 0.0)


def export_jobs_to_csv(jobs: list[dict[str, Any]], out_path: str | Path) -> str:
    dest = Path(out_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = [
        ("is_new", "本次新增"),
        ("title", "职位名称"),
        ("salary", "薪资"),
        ("boss_name", "公司名称"),
        ("company_scale", "公司规模"),
        ("company_stage", "融资阶段"),
        ("company_industry", "行业"),
        ("location", "工作地点"),
        ("tags", "经验与学历"),
        ("boss_title", "招聘者职位"),
        ("boss_active_status", "Boss活跃状态"),
        ("skills", "技能标签"),
        ("welfare", "福利待遇"),
        ("job_link", "岗位链接"),
        ("company_link", "公司主页"),
        ("jd", "岗位详情JD"),
    ]
    with dest.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([label for _, label in headers])
        for row in jobs:
            line = []
            for key, _ in headers:
                val = row.get(key, "")
                if key == "is_new":
                    val = "是" if val else "否"
                line.append(val)
            writer.writerow(line)
    return str(dest)


def open_in_explorer(path: str | Path) -> None:
    target = Path(path).expanduser()
    if not target.exists():
        target.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
