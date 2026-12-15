#!/usr/bin/env python3
"""Standalone Distributable BOSS Zhipin Desktop App (PyWebView + Edge WebView2).

Dual-mode single-executable entrypoint:
- `app.exe --worker <args...>` -> dispatches directly to bundled `vendor.boss_cdp_raw.main()`
  without initializing WebView2 or CLR.
- `app.exe` -> launches the PyWebView desktop application with:
  * Single search & 6-dim filters
  * Batch polling queue (multi-keyword x multi-city, cooldown jitter, risk stop, multi-round)
  * Persistent scheduled tasks (interval / daily + weekday rules, auto browser wake)
  * Job table & JD preview + Market charts & AI prompt generator
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any


def _maybe_run_worker() -> None:
    """Fast-path worker dispatch BEFORE importing pywebview / pythonnet."""
    if len(sys.argv) >= 2 and sys.argv[1] == "--worker":
        sys.argv = [sys.argv[0], *sys.argv[2:]]
        from vendor import boss_cdp_raw

        boss_cdp_raw.main()
        sys.exit(0)


_maybe_run_worker()

import webview  # noqa: E402

from core import (  # noqa: E402
    BUNDLE_DIR,
    HOT_CITIES,
    IS_FROZEN,
    USER_DATA_DIR,
    WEBVIEW_STORAGE_DIR,
    ScraperBackend,
    compute_next_run_dt,
    export_jobs_to_csv,
    format_next_run,
    kill_process_tree,
    load_batch_config,
    load_schedules,
    load_settings,
    looks_like_risk_or_login_error,
    normalize_schedule,
    open_in_explorer,
    save_batch_config,
    save_schedules,
    save_settings,
)

WEB_INDEX = BUNDLE_DIR / "web" / "index.html"


def _classify_line(line: str) -> str:
    if any(tok in line for tok in ("❌", "Error", "Traceback", "失败", "Exception")):
        return "err"
    if any(tok in line for tok in ("⚠️", "WARNING", "风控", "验证", "限制", "⏳")):
        return "warn"
    if any(tok in line for tok in ("✅", "🆕", "完成", "已保存", "成功")):
        return "ok"
    return "info"


def _quote_arg(arg: str) -> str:
    return f'"{arg}"' if (" " in arg or "\t" in arg) else arg


class DesktopApi:
    """Thread-safe JS-to-Python bridge with single, batch polling, and scheduler engines."""

    def __init__(self) -> None:
        self.backend = ScraperBackend()
        self._window: webview.Window | None = None

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._shutdown_event = threading.Event()

        self._proc: subprocess.Popen[str] | None = None
        self._running = False
        self._mode = ""  # single | batch | schedule
        self._action = ""
        self._action_label = ""
        self._exit_code: int | None = None
        self._scrape_completed_seq = 0
        self._last_output_path = ""

        # Log ring buffer
        self._logs: list[dict[str, Any]] = []
        self._next_seq = 1

        # Batch live runtime state
        self._batch_cfg = load_batch_config()
        self._batch_state: dict[str, Any] = {
            "active": False,
            "current_round": 0,
            "total_rounds": 1,
            "current_index": -1,
            "total_items": 0,
            "phase": "idle",  # idle | running | cooldown | round_wait | done | stopped | risk_stopped
            "cooldown_left": 0,
            "item_statuses": {},  # item_id -> {status, msg, finished_at}
            "succeeded": 0,
            "failed": 0,
        }

        # Scheduler state
        self._schedules: list[dict[str, Any]] = load_schedules()
        self._pending_schedule_ids: list[str] = []
        self._scheduler_thread = threading.Thread(target=self._scheduler_loop, daemon=True)
        self._scheduler_thread.start()

    def bind_window(self, window: webview.Window) -> None:
        self._window = window

    # -------------------------------------------------------------- Logging
    def _push_log(self, text: str, level: str | None = None) -> None:
        with self._lock:
            self._logs.append({
                "seq": self._next_seq,
                "text": text,
                "level": level or _classify_line(text),
            })
            self._next_seq += 1
            if len(self._logs) > 5000:
                self._logs = self._logs[-3500:]

    def clear_logs(self) -> dict[str, Any]:
        with self._lock:
            self._logs.clear()
            return {"ok": True, "next_seq": self._next_seq}

    # -------------------------------------------------------------- Bootstrap & Settings
    def get_bootstrap(self) -> dict[str, Any]:
        settings = load_settings()
        port = int(settings.get("cdp_port") or 9222)
        with self._lock:
            batch_cfg = dict(self._batch_cfg)
            schedules = [self._serialize_schedule(r) for r in self._schedules]
        return {
            "ready": self.backend.is_ready(),
            "frozen": IS_FROZEN,
            "user_data_dir": str(USER_DATA_DIR),
            "result_dir": str(self.backend.default_result_dir),
            "version": self.backend.get_version(),
            "cities": self.backend.get_cities(),
            "hot_cities": list(HOT_CITIES),
            "city_codes": self.backend.get_city_codes(),
            "filters": self.backend.get_filter_options(),
            "settings": settings,
            "cdp": self.backend.check_cdp_status(port),
            "files": self.backend.list_result_files(),
            "batch_config": batch_cfg,
            "schedules": schedules,
        }

    def check_cdp(self, port: int = 9222) -> dict[str, Any]:
        return self.backend.check_cdp_status(int(port or 9222))

    def save_form_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        if isinstance(data, dict):
            save_settings(data)
        return {"ok": True}

    def preview_command(self, params: dict[str, Any]) -> str:
        args = self.backend.build_worker_args("scrape", params or {})
        return "boss-scraper " + " ".join(_quote_arg(a) for a in args)

    # -------------------------------------------------------------- Low-level Subprocess Runner
    def _run_worker_blocking(self, action: str, params: dict[str, Any], header: str) -> tuple[int, str]:
        """Run one worker subprocess synchronously inside a background thread, streaming logs."""
        cmd = self.backend.build_command(action, params)
        ts = datetime.now().strftime("%H:%M:%S")
        self._push_log(f"\n[{ts}] ═══ {header} ═══\n", "head")
        preview_args = self.backend.build_worker_args(action, params)
        self._push_log("$ boss-scraper " + " ".join(_quote_arg(x) for x in preview_args) + "\n\n", "cmd")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(USER_DATA_DIR),
                env=self.backend.build_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except Exception as exc:
            msg = f"❌ 启动子进程失败：{exc}\n"
            self._push_log(msg, "err")
            return 1, msg

        with self._lock:
            self._proc = proc

        captured: list[str] = []
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                captured.append(line)
                self._push_log(line)
        except Exception as exc:
            self._push_log(f"\n⚠️ 读取日志中断：{exc}\n", "warn")
        finally:
            code = proc.wait()
            with self._lock:
                if self._proc is proc:
                    self._proc = None

        return code, "".join(captured)

    def _sleep_interruptible(self, total_seconds: int, on_tick=None) -> bool:
        """Sleep total_seconds while checking stop_event. Returns False if stopped."""
        remaining = max(0, int(total_seconds))
        end_at = time.monotonic() + remaining
        last_reported = -1
        while not self._stop_event.is_set() and not self._shutdown_event.is_set():
            left = int(round(end_at - time.monotonic()))
            if left <= 0:
                if on_tick:
                    on_tick(0)
                return True
            if on_tick and left != last_reported:
                on_tick(left)
                last_reported = left
            time.sleep(0.25)
        return False

    # -------------------------------------------------------------- Single Task
    def start_task(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return {"ok": False, "error": "当前已有任务/轮询在运行，请等待结束或先点击停止。"}
            self._running = True
            self._mode = "single"
            self._action = action
            self._exit_code = None
            self._stop_event.clear()

        params = params or {}
        save_settings(params)
        action_names = {
            "setup": "启动专用浏览器并检测登录",
            "check": "环境与登录态诊断",
            "smoke": "真实 API 测活",
            "stop": "关闭专用浏览器",
            "scrape": f"抓取 {params.get('keyword') or 'AI Agent'} @ {params.get('city') or '上海'}",
        }
        label = action_names.get(action, action)
        with self._lock:
            self._action_label = label
            self._last_output_path = str(params.get("output_path") or "").strip()

        threading.Thread(
            target=self._run_single_thread,
            args=(action, params, label),
            daemon=True,
        ).start()
        return {"ok": True, "label": label}

    def _run_single_thread(self, action: str, params: dict[str, Any], label: str) -> None:
        code = 1
        try:
            code, _ = self._run_worker_blocking(action, params, f"开始任务：{label}")
            ts = datetime.now().strftime("%H:%M:%S")
            if self._stop_event.is_set():
                self._push_log(f"\n[{ts}] ⏹ 任务已停止\n", "warn")
            elif code == 0:
                self._push_log(f"\n[{ts}] ✅ 任务完成（退出码 0）\n", "ok")
            else:
                self._push_log(f"\n[{ts}] ❌ 任务结束（退出码 {code}）\n", "err")
        finally:
            with self._lock:
                self._running = False
                self._exit_code = code
                if action == "scrape" and not self._stop_event.is_set():
                    self._scrape_completed_seq += 1

    def stop_task(self) -> dict[str, Any]:
        self._stop_event.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            self._push_log("\n⚠️ 正在停止当前任务与子进程...\n", "warn")
            kill_process_tree(proc.pid)
            try:
                proc.kill()
            except OSError:
                pass
            return {"ok": True, "stopped": True}
        return {"ok": True, "stopped": False}

    # -------------------------------------------------------------- Batch Polling
    def get_batch_config(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._batch_cfg)

    def save_batch(self, cfg: dict[str, Any]) -> dict[str, Any]:
        saved = save_batch_config(cfg)
        with self._lock:
            self._batch_cfg = saved
        return {"ok": True, "batch_config": saved}

    def start_batch(self, cfg: dict[str, Any] | None = None, global_params: dict[str, Any] | None = None) -> dict[str, Any]:
        if cfg is not None:
            saved = save_batch_config(cfg)
            with self._lock:
                self._batch_cfg = saved
        if global_params is not None:
            save_settings(global_params)

        with self._lock:
            if self._running:
                return {"ok": False, "error": "当前已有任务在运行，请等待完成或先点击停止。"}
            batch_cfg = dict(self._batch_cfg)
            enabled_items = [it for it in batch_cfg.get("items", []) if it.get("enabled", True)]
            if not enabled_items:
                return {"ok": False, "error": "批量队列中没有已启用的任务，请先添加关键词/城市任务。"}
            self._running = True
            self._mode = "batch"
            self._action = "batch"
            self._action_label = f"批量轮询（{len(enabled_items)} 条任务）"
            self._exit_code = None
            self._last_output_path = ""
            self._stop_event.clear()

        base_settings = global_params if isinstance(global_params, dict) else load_settings()
        threading.Thread(
            target=self._run_batch_thread,
            args=(batch_cfg, base_settings, "手动批量轮询", None),
            daemon=True,
        ).start()
        return {"ok": True, "count": len(enabled_items)}

    def _merge_batch_item_params(
        self,
        item: dict[str, Any],
        base_settings: dict[str, Any],
        use_global_filters: bool,
    ) -> dict[str, Any]:
        params = dict(base_settings)
        params["keyword"] = item["keyword"]
        params["city"] = item["city"]
        params["pages"] = item.get("pages", 3)
        params["company"] = item.get("company", "") or (base_settings.get("company", "") if use_global_filters else "")
        params["detail"] = bool(item.get("detail", True))
        params["max_details"] = int(item.get("max_details", 0))
        params["format"] = item.get("format", "json")
        params["analysis"] = True
        params["close_chrome"] = False
        params["output_path"] = ""
        params["merge_path"] = ""
        params["diff_base"] = ""

        item_filters = item.get("filters") if isinstance(item.get("filters"), dict) else {}
        for fkey in ("scale", "stage", "salary", "experience", "degree", "industry"):
            if item_filters.get(fkey):
                params[fkey] = item_filters[fkey]
            elif not use_global_filters:
                params[fkey] = ""
        return params

    def _run_batch_thread(
        self,
        batch_cfg: dict[str, Any],
        base_settings: dict[str, Any],
        trigger_source: str,
        on_done=None,
    ) -> None:
        items = [it for it in batch_cfg.get("items", []) if it.get("enabled", True)]
        delay_sec = max(0, int(batch_cfg.get("delay_sec") or 0))
        jitter_sec = max(0, int(batch_cfg.get("jitter_sec") or 0))
        rounds = int(batch_cfg.get("rounds") if batch_cfg.get("rounds") is not None else 1)
        round_interval_min = max(1, int(batch_cfg.get("round_interval_min") or 60))
        stop_on_risk = bool(batch_cfg.get("stop_on_risk", True))
        use_global_filters = bool(batch_cfg.get("use_global_filters", True))

        # When triggered by a schedule, always run 1 full pass of the queue per schedule firing
        if trigger_source.startswith("定时任务"):
            rounds = 1

        total_succeeded = 0
        total_failed = 0
        risk_halted = False
        final_phase = "done"

        def _update_bstate(**kwargs: Any) -> None:
            with self._lock:
                self._batch_state.update(kwargs)

        _update_bstate(
            active=True,
            current_round=0,
            total_rounds=rounds,
            current_index=-1,
            total_items=len(items),
            phase="running",
            cooldown_left=0,
            item_statuses={it["id"]: {"status": "pending", "msg": "待执行", "finished_at": ""} for it in items},
            succeeded=0,
            failed=0,
        )

        round_no = 0
        try:
            while not self._stop_event.is_set() and not self._shutdown_event.is_set():
                round_no += 1
                round_desc = f"第 {round_no} 轮" if rounds == 0 else f"第 {round_no}/{rounds} 轮"
                self._push_log(
                    f"\n╔══════════════════════════════════════════════════════╗\n"
                    f"║ 🔄 {trigger_source} · {round_desc}（共 {len(items)} 条任务）\n"
                    f"╚══════════════════════════════════════════════════════╝\n",
                    "head",
                )
                _update_bstate(
                    current_round=round_no,
                    phase="running",
                    item_statuses={it["id"]: {"status": "pending", "msg": "待执行", "finished_at": ""} for it in items},
                )

                for idx, item in enumerate(items):
                    if self._stop_event.is_set() or self._shutdown_event.is_set():
                        final_phase = "stopped"
                        break

                    item_id = item["id"]
                    title = f"[{idx + 1}/{len(items)}] {item['keyword']} @ {item['city']}"
                    with self._lock:
                        self._action_label = f"批量轮询 ({round_desc}) {title}"
                        self._batch_state["current_index"] = idx
                        self._batch_state["phase"] = "running"
                        self._batch_state["item_statuses"][item_id] = {
                            "status": "running",
                            "msg": "抓取中...",
                            "finished_at": "",
                        }

                    params = self._merge_batch_item_params(item, base_settings, use_global_filters)
                    code, output = self._run_worker_blocking("scrape", params, f"{round_desc} · {title}")
                    fin_ts = datetime.now().strftime("%H:%M:%S")

                    if self._stop_event.is_set():
                        with self._lock:
                            self._batch_state["item_statuses"][item_id] = {
                                "status": "skipped",
                                "msg": "已手动停止",
                                "finished_at": fin_ts,
                            }
                        final_phase = "stopped"
                        break

                    if code == 0:
                        total_succeeded += 1
                        with self._lock:
                            self._batch_state["succeeded"] = total_succeeded
                            self._batch_state["item_statuses"][item_id] = {
                                "status": "ok",
                                "msg": "完成",
                                "finished_at": fin_ts,
                            }
                            self._scrape_completed_seq += 1
                    else:
                        total_failed += 1
                        hit_risk = looks_like_risk_or_login_error(output)
                        fail_msg = "疑似风控/登录失效" if hit_risk else f"失败 (码 {code})"
                        with self._lock:
                            self._batch_state["failed"] = total_failed
                            self._batch_state["item_statuses"][item_id] = {
                                "status": "fail",
                                "msg": fail_msg,
                                "finished_at": fin_ts,
                            }
                        if stop_on_risk and hit_risk:
                            risk_halted = True
                            final_phase = "risk_stopped"
                            self._push_log(
                                "\n🛑 检测到登录失效或平台风控/验证提示，已按保护策略中止后续批量队列！\n"
                                "   请在专用浏览器确认登录或完成校验后再重新启动。\n",
                                "err",
                            )
                            break

                    # Cooldown between tasks (not after last item of last round)
                    has_next_item = idx + 1 < len(items)
                    if has_next_item and not self._stop_event.is_set():
                        wait_s = delay_sec + (random.randint(0, jitter_sec) if jitter_sec > 0 else 0)
                        if wait_s > 0:
                            self._push_log(f"\n⏳ 任务冷却 {wait_s} 秒（防频率风控）...\n", "warn")
                            _update_bstate(phase="cooldown", cooldown_left=wait_s)
                            ok_sleep = self._sleep_interruptible(
                                wait_s,
                                on_tick=lambda left: _update_bstate(cooldown_left=left),
                            )
                            if not ok_sleep:
                                final_phase = "stopped"
                                break

                if risk_halted or self._stop_event.is_set() or self._shutdown_event.is_set():
                    break
                if rounds > 0 and round_no >= rounds:
                    final_phase = "done"
                    break

                # Wait before next polling round
                wait_round_sec = round_interval_min * 60
                self._push_log(
                    f"\n⏳ {round_desc} 结束，将在 {round_interval_min} 分钟后开始下一轮轮询...\n",
                    "warn",
                )
                _update_bstate(phase="round_wait", cooldown_left=wait_round_sec)
                ok_wait = self._sleep_interruptible(
                    wait_round_sec,
                    on_tick=lambda left: _update_bstate(cooldown_left=left),
                )
                if not ok_wait:
                    final_phase = "stopped"
                    break
        finally:
            summary_msg = f"成功 {total_succeeded} 条，失败 {total_failed} 条"
            ts = datetime.now().strftime("%H:%M:%S")
            self._push_log(f"\n[{ts}] 🏁 批量轮询结束（{final_phase}）：{summary_msg}\n", "ok" if total_failed == 0 else "warn")
            with self._lock:
                self._running = False
                self._exit_code = 0 if (total_failed == 0 and final_phase == "done") else 1
                self._batch_state["active"] = False
                self._batch_state["phase"] = final_phase
                self._batch_state["cooldown_left"] = 0
            if on_done:
                on_done(total_failed == 0 and final_phase == "done", summary_msg)

    # -------------------------------------------------------------- Scheduler Engine
    def _serialize_schedule(self, rule: dict[str, Any]) -> dict[str, Any]:
        out = dict(rule)
        out["next_run_display"] = format_next_run(out.get("next_run_ts", 0.0)) if out.get("enabled") else "已暂停"
        return out

    def get_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._serialize_schedule(r) for r in self._schedules]

    def upsert_schedule(self, raw_rule: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw_rule, dict):
            return {"ok": False, "error": "无效的定时任务参数"}
        now = datetime.now()
        # Force fresh next_run_ts calculation on edit/create
        candidate = dict(raw_rule)
        candidate["next_run_ts"] = 0.0
        normalized = normalize_schedule(candidate, now=now)

        with self._lock:
            replaced = False
            for idx, existing in enumerate(self._schedules):
                if existing["id"] == normalized["id"]:
                    # Preserve historical stats when editing rule
                    normalized["last_run_at"] = existing.get("last_run_at", "")
                    normalized["last_status"] = existing.get("last_status", "")
                    normalized["last_summary"] = existing.get("last_summary", "")
                    normalized["run_count"] = existing.get("run_count", 0)
                    self._schedules[idx] = normalized
                    replaced = True
                    break
            if not replaced:
                self._schedules.append(normalized)
            self._schedules = save_schedules(self._schedules)
            return {"ok": True, "schedules": [self._serialize_schedule(r) for r in self._schedules]}

    def toggle_schedule(self, schedule_id: str, enabled: bool) -> dict[str, Any]:
        now = datetime.now()
        with self._lock:
            for r in self._schedules:
                if r["id"] == schedule_id:
                    r["enabled"] = bool(enabled)
                    if r["enabled"]:
                        r["next_run_ts"] = compute_next_run_dt(r, now=now).timestamp()
                        r["next_run_display"] = format_next_run(r["next_run_ts"], now=now)
                    else:
                        r["next_run_ts"] = 0.0
                        r["next_run_display"] = "已暂停"
                    break
            self._schedules = save_schedules(self._schedules)
            return {"ok": True, "schedules": [self._serialize_schedule(r) for r in self._schedules]}

    def delete_schedule(self, schedule_id: str) -> dict[str, Any]:
        with self._lock:
            self._schedules = [r for r in self._schedules if r["id"] != schedule_id]
            self._pending_schedule_ids = [sid for sid in self._pending_schedule_ids if sid != schedule_id]
            self._schedules = save_schedules(self._schedules)
            return {"ok": True, "schedules": [self._serialize_schedule(r) for r in self._schedules]}

    def run_schedule_now(self, schedule_id: str) -> dict[str, Any]:
        with self._lock:
            target = next((dict(r) for r in self._schedules if r["id"] == schedule_id), None)
            if not target:
                return {"ok": False, "error": "找不到该定时任务"}
            if self._running:
                return {"ok": False, "error": "当前已有任务运行中，请等待完成或停止后再试跑。"}
        started = self._dispatch_schedule(target, manual_trigger=True)
        return {"ok": started, "error": "" if started else "启动失败"}

    def _scheduler_loop(self) -> None:
        while not self._shutdown_event.is_set():
            try:
                now = datetime.now()
                now_ts = now.timestamp()
                due_rule: dict[str, Any] | None = None

                with self._lock:
                    # 1. Check any rules whose next_run_ts has arrived
                    for r in self._schedules:
                        if not r.get("enabled"):
                            continue
                        nxt_ts = float(r.get("next_run_ts") or 0.0)
                        if nxt_ts > 0 and now_ts >= nxt_ts:
                            # Immediately advance next_run_ts to prevent duplicate firing
                            r["next_run_ts"] = compute_next_run_dt(r, now=now).timestamp()
                            r["next_run_display"] = format_next_run(r["next_run_ts"], now=now)
                            if r["id"] not in self._pending_schedule_ids:
                                self._pending_schedule_ids.append(r["id"])
                                if self._running:
                                    self._push_log(
                                        f"\n⏰ 定时任务「{r['name']}」已到达触发时间，待当前任务完成后顺延执行。\n",
                                        "warn",
                                    )
                            save_schedules(self._schedules)

                    # 2. Pop one pending scheduled task when runner is idle
                    if not self._running and self._pending_schedule_ids:
                        next_id = self._pending_schedule_ids.pop(0)
                        due_rule = next((dict(r) for r in self._schedules if r["id"] == next_id), None)

                if due_rule is not None:
                    self._dispatch_schedule(due_rule, manual_trigger=False)
            except Exception as exc:
                self._push_log(f"\n⚠️ 调度器异常：{exc}\n", "warn")

            for _ in range(12):  # 3 seconds total, responsive to shutdown
                if self._shutdown_event.is_set():
                    break
                time.sleep(0.25)

    def _dispatch_schedule(self, rule: dict[str, Any], manual_trigger: bool = False) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._mode = "schedule"
            self._action = "schedule"
            prefix = "立即试跑定时" if manual_trigger else "定时触发"
            self._action_label = f"{prefix}：{rule['name']}"
            self._exit_code = None
            self._last_output_path = ""
            self._stop_event.clear()

        threading.Thread(
            target=self._run_schedule_thread,
            args=(rule, prefix),
            daemon=True,
        ).start()
        return True

    def _record_schedule_result(self, schedule_id: str, ok: bool, summary: str) -> None:
        now = datetime.now()
        with self._lock:
            for r in self._schedules:
                if r["id"] == schedule_id:
                    r["last_run_at"] = now.strftime("%Y-%m-%d %H:%M")
                    r["last_status"] = "ok" if ok else "fail"
                    r["last_summary"] = summary
                    r["run_count"] = int(r.get("run_count") or 0) + 1
                    if r.get("enabled"):
                        r["next_run_ts"] = compute_next_run_dt(r, now=now).timestamp()
                        r["next_run_display"] = format_next_run(r["next_run_ts"], now=now)
                    break
            save_schedules(self._schedules)

    def _run_schedule_thread(self, rule: dict[str, Any], prefix: str) -> None:
        base_settings = load_settings()
        target_params = dict(base_settings)
        if isinstance(rule.get("params"), dict):
            target_params.update(rule["params"])
        port = int(target_params.get("cdp_port") or 9222)

        self._push_log(f"\n⏰ [{datetime.now().strftime('%H:%M:%S')}] {prefix}「{rule['name']}」\n", "head")

        # Optional: auto-wake isolated Chrome/Edge if CDP is offline
        if rule.get("auto_launch_browser") and not self.backend.check_cdp_status(port).get("online"):
            self._push_log(f"🌐 检测到 CDP :{port} 未启动，正在自动拉起专用浏览器（复用已保存登录态）...\n", "warn")
            setup_params = dict(target_params)
            setup_params["no_wait_login"] = True
            self._run_worker_blocking("setup", setup_params, f"自动唤醒浏览器 :{port}")
            time.sleep(2.0)

        if self._stop_event.is_set():
            self._record_schedule_result(rule["id"], False, "已手动停止")
            with self._lock:
                self._running = False
            return

        if rule.get("target_type") == "batch":
            with self._lock:
                batch_cfg = dict(self._batch_cfg)
            enabled_items = [it for it in batch_cfg.get("items", []) if it.get("enabled", True)]
            if not enabled_items:
                msg = "批量队列为空，跳过本次定时执行"
                self._push_log(f"⚠️ {msg}\n", "warn")
                self._record_schedule_result(rule["id"], False, msg)
                with self._lock:
                    self._running = False
                    self._exit_code = 1
                return
            self._run_batch_thread(
                batch_cfg,
                target_params,
                trigger_source=f"定时任务「{rule['name']}」",
                on_done=lambda ok, summary: self._record_schedule_result(rule["id"], ok, summary),
            )
            return

        # Single scheduled scrape
        code = 1
        try:
            label = f"定时任务「{rule['name']}」({target_params.get('keyword')} @ {target_params.get('city')})"
            code, output = self._run_worker_blocking("scrape", target_params, label)
            ok = code == 0 and not self._stop_event.is_set()
            if self._stop_event.is_set():
                summary = "已手动停止"
            elif ok:
                summary = f"完成 ({target_params.get('keyword')} @ {target_params.get('city')})"
            elif looks_like_risk_or_login_error(output):
                summary = "疑似登录失效/风控"
            else:
                summary = f"执行失败 (码 {code})"
            self._record_schedule_result(rule["id"], ok, summary)
        finally:
            with self._lock:
                self._running = False
                self._exit_code = code
                if code == 0 and not self._stop_event.is_set():
                    self._scrape_completed_seq += 1

    # -------------------------------------------------------------- Poll State
    def poll_state(self, since_seq: int = 0) -> dict[str, Any]:
        since = int(since_seq or 0)
        now = datetime.now()
        with self._lock:
            new_logs = [entry for entry in self._logs if entry["seq"] > since]
            schedules_view = [self._serialize_schedule(r) for r in self._schedules]
            enabled_schedules = [r for r in schedules_view if r.get("enabled") and r.get("next_run_ts", 0) > 0]
            next_sched = min(enabled_schedules, key=lambda r: r["next_run_ts"]) if enabled_schedules else None
            batch_snapshot = {
                **self._batch_state,
                "item_statuses": dict(self._batch_state["item_statuses"]),
            }
            return {
                "running": self._running,
                "mode": self._mode,
                "action": self._action,
                "action_label": self._action_label,
                "exit_code": self._exit_code,
                "scrape_completed_seq": self._scrape_completed_seq,
                "last_output_path": self._last_output_path,
                "logs": new_logs,
                "next_seq": self._next_seq - 1,
                "batch_state": batch_snapshot,
                "schedules": schedules_view,
                "active_schedule_count": len(enabled_schedules),
                "next_schedule_text": (
                    f"{next_sched['name']} · {format_next_run(next_sched['next_run_ts'], now=now)}"
                    if next_sched else ""
                ),
            }

    # -------------------------------------------------------------- Results & Summary
    def list_result_files(self) -> list[dict[str, Any]]:
        return self.backend.list_result_files()

    def load_result_file(self, path: str) -> dict[str, Any]:
        try:
            bundle = self.backend.load_result_bundle(path)
            return {
                "ok": True,
                "path": bundle["path"],
                "name": bundle["name"],
                "metadata": bundle["metadata"],
                "jobs": bundle["jobs"],
                "details_count": bundle["details_count"],
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def generate_summary(self, path: str, company_filter: str = "", top: int = 12) -> dict[str, Any]:
        try:
            data = self.backend.generate_summary(path, company_filter=company_filter, top=int(top or 12))
            return {"ok": True, **data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # -------------------------------------------------------------- Dialogs & OS Actions
    def _dialog_enum(self, kind: str) -> Any:
        fd = getattr(webview, "FileDialog", None)
        if fd is not None:
            return getattr(fd, kind)
        legacy = {"OPEN": "OPEN_DIALOG", "SAVE": "SAVE_DIALOG", "FOLDER": "FOLDER_DIALOG"}
        return getattr(webview, legacy[kind])

    def pick_file(self, mode: str) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "path": ""}
        default_dir = str(self.backend.default_result_dir)
        Path(default_dir).mkdir(parents=True, exist_ok=True)

        if mode == "save_output":
            default_name = f"boss_jobs_{datetime.now().strftime('%Y%m%d_%H%M')}.json"
            res = self._window.create_file_dialog(
                self._dialog_enum("SAVE"),
                directory=default_dir,
                save_filename=default_name,
                file_types=("JSON 文件 (*.json)",),
            )
            chosen = res[0] if isinstance(res, (list, tuple)) and res else (res if isinstance(res, str) else "")
            return {"ok": bool(chosen), "path": chosen or ""}

        res = self._window.create_file_dialog(
            self._dialog_enum("OPEN"),
            directory=default_dir,
            file_types=("JSON 文件 (*.json)",),
        )
        chosen = res[0] if isinstance(res, (list, tuple)) and res else (res if isinstance(res, str) else "")
        return {"ok": bool(chosen), "path": chosen or ""}

    def export_csv(self, jobs: list[dict[str, Any]]) -> dict[str, Any]:
        if not jobs:
            return {"ok": False, "error": "当前没有可导出的岗位数据"}
        if self._window is None:
            return {"ok": False, "error": "窗口未就绪"}
        default_dir = str(self.backend.default_result_dir)
        Path(default_dir).mkdir(parents=True, exist_ok=True)
        default_name = f"boss_filtered_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
        res = self._window.create_file_dialog(
            self._dialog_enum("SAVE"),
            directory=default_dir,
            save_filename=default_name,
            file_types=("CSV 文件 (*.csv)",),
        )
        chosen = res[0] if isinstance(res, (list, tuple)) and res else (res if isinstance(res, str) else "")
        if not chosen:
            return {"ok": False, "cancelled": True}
        out = export_jobs_to_csv(jobs, chosen)
        return {"ok": True, "path": out, "count": len(jobs)}

    def open_result_dir(self) -> dict[str, Any]:
        open_in_explorer(self.backend.default_result_dir)
        return {"ok": True}

    def open_user_data_dir(self) -> dict[str, Any]:
        open_in_explorer(USER_DATA_DIR)
        return {"ok": True}

    def open_external_url(self, url: str) -> dict[str, Any]:
        if url and str(url).startswith(("http://", "https://")):
            webbrowser.open(str(url))
            return {"ok": True}
        return {"ok": False}

    def shutdown(self) -> None:
        self._shutdown_event.set()
        self.stop_task()


def main() -> int:
    if not WEB_INDEX.is_file():
        print(f"找不到前端页面: {WEB_INDEX}", file=sys.stderr)
        return 1

    api = DesktopApi()
    mode_tag = "独立版" if IS_FROZEN else "开发版"
    window = webview.create_window(
        title=f"BOSS 直聘抓取桌面端 · {mode_tag} (核心 v{api.backend.get_version()})",
        url=WEB_INDEX.as_uri(),
        js_api=api,
        width=1460,
        height=900,
        min_size=(1160, 700),
        background_color="#F4F6FA",
    )
    api.bind_window(window)

    def _on_closed() -> None:
        api.shutdown()

    window.events.closed += _on_closed

    smoke_exit = "--smoke-exit" in sys.argv
    loaded_flag = threading.Event()

    def _on_loaded() -> None:
        loaded_flag.set()
        if smoke_exit:
            def _close_later() -> None:
                time.sleep(0.8)
                window.destroy()

            threading.Thread(target=_close_later, daemon=True).start()

    window.events.loaded += _on_loaded

    WEBVIEW_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    gui_backend = "edgechromium" if sys.platform == "win32" else None
    webview.start(
        gui=gui_backend,
        debug=False,
        private_mode=False,
        storage_path=str(WEBVIEW_STORAGE_DIR),
    )
    if smoke_exit and not loaded_flag.is_set():
        print("WebView2 页面未完成加载", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
