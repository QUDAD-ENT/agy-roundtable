"""
Official Antigravity CLI ('agy.exe') Worker Adapter.
Supports user-initiated execution on the local collaboration panel using official agy CLI 1.5.10+:
- Discovers real available Antigravity models & reasoning effort tiers via 'agy models'
- Executes non-interactive turns via 'agy -p --output-format stream-json'
- Streams 'init', 'step_update' (live text_delta), and 'result' events
- Resumes conversations via '--conversation <id>'
- Keeps Antigravity 2.0 desktop sidebar clean (NEVER passes '--new-project'; runs headless turns cleanly inside CLI's default-cli-project + '--add-dir')
- Supports confirmed Windows process-tree cancellation (abort)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from codex_adapter import (
    CREATE_NO_WINDOW,
    CodexExecutionResult,
    _safe_env,
    get_runtime_dirs,
    hidden_subprocess_kwargs,
    is_transient_network_error,
    kill_process_tree,
    resolve_idle_timeout,
)
from context_engine import classify_turn_error, get_model_adaptation_profile


EFFORT_SUFFIX_RE = re.compile(r"^(.*)-(low|medium|high|xhigh|max)$")
EFFORT_ORDER = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "max": 4, "default": 5}


class AgyAdapter:
    def __init__(
        self,
        agy_bin: Optional[str] = None,
        runner_override: Optional[Callable[..., CodexExecutionResult]] = None,
    ):
        candidates = [
            agy_bin,
            os.environ.get("AGY_BIN"),
            r"D:\gemini\tooling\agy\bin\agy.exe" if os.name == "nt" else None,
            os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe") if os.name == "nt" else None,
            os.path.expanduser("~/.local/bin/agy"),
            shutil.which("agy.exe"),
            shutil.which("agy"),
        ]
        self.agy_bin = next((c for c in candidates if c and os.path.exists(c)), "agy")
        _, cache_dir = get_runtime_dirs()
        self.cache_file = os.path.join(cache_dir, "agy_models_cache.json")
        self.runner_override = runner_override
        self._lock = threading.Lock()
        self._active_procs: Dict[str, Tuple[subprocess.Popen, Dict[str, Any]]] = {}
        self._cached_caps: Optional[Dict[str, Any]] = None

    def discover_capabilities(self, refresh_cli: bool = False) -> Dict[str, Any]:
        if not refresh_cli and self._cached_caps is not None:
            return self._cached_caps
        if not refresh_cli and os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, "r", encoding="utf-8") as f:
                    disk_caps = json.load(f)
                if disk_caps.get("models") and (time.time() - disk_caps.get("cli", {}).get("probed_at", 0) < 7200):
                    for dm in disk_caps["models"]:
                        if isinstance(dm, dict) and dm.get("slug"):
                            prof = get_model_adaptation_profile(dm["slug"], client="antigravity")
                            dm["context_window"] = prof["window_tokens"]
                            dm["model_profile"] = prof
                    self._cached_caps = disk_caps
                    return self._cached_caps
            except Exception:
                pass

        installed = os.path.exists(self.agy_bin)
        cli_version = None
        raw_variants: List[Tuple[str, str]] = []
        logged_in = False
        err_note = None

        if installed:
            try:
                pv = subprocess.run(
                    [self.agy_bin, "--version"],
                    capture_output=True,
                    text=True,
                    env=_safe_env(),
                    timeout=8,
                    **hidden_subprocess_kwargs(),
                )
                cli_version = f"agy {(pv.stdout or pv.stderr).strip()}"
            except Exception as exc:
                cli_version = f"error: {exc}"

            try:
                pm = subprocess.run(
                    [self.agy_bin, "models"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_safe_env(),
                    timeout=18,
                    **hidden_subprocess_kwargs(),
                )
                if pm.returncode == 0 and pm.stdout.strip():
                    logged_in = True
                    for line in pm.stdout.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        parts = line.split("\t", 1)
                        slug = parts[0].strip()
                        disp = parts[1].strip() if len(parts) > 1 else slug
                        raw_variants.append((slug, disp))
                else:
                    err_note = (pm.stderr or pm.stdout).strip()
            except Exception as exc:
                err_note = str(exc)

        # Group variants into clean (base_model, supported_efforts, variant_map)
        grouped: Dict[str, Dict[str, Any]] = {}
        for full_slug, disp in raw_variants:
            m = EFFORT_SUFFIX_RE.match(full_slug)
            if m:
                base_slug, eff = m.group(1), m.group(2)
                base_disp = re.sub(r"\s*\((Low|Medium|High|XHigh|Max)\)\s*$", "", disp, flags=re.I).strip()
            else:
                base_slug, eff = full_slug, "default"
                base_disp = disp

            entry = grouped.setdefault(
                base_slug,
                {
                    "slug": base_slug,
                    "display_name": base_disp,
                    "description": "Google Antigravity 官方 CLI 可用模型",
                    "supported_reasoning_efforts": [],
                    "variants": {},
                },
            )
            if eff not in entry["supported_reasoning_efforts"]:
                entry["supported_reasoning_efforts"].append(eff)
            entry["variants"][eff] = full_slug

        models_list: List[Dict[str, Any]] = []
        for entry in grouped.values():
            effs = sorted(entry["supported_reasoning_efforts"], key=lambda x: EFFORT_ORDER.get(x, 99))
            entry["supported_reasoning_efforts"] = effs
            entry["default_reasoning_effort"] = "medium" if "medium" in effs else effs[0]
            prof = get_model_adaptation_profile(entry["slug"], client="antigravity")
            entry["context_window"] = prof["window_tokens"]
            entry["model_profile"] = prof
            models_list.append(entry)

        self._cached_caps = {
            "cli": {
                "installed": installed,
                "binary": self.agy_bin,
                "cli_version": cli_version,
                "logged_in": logged_in,
                "login_status": "Logged in via Antigravity account" if logged_in else (err_note or "Not logged in"),
                "probed_at": time.time(),
            },
            "models": models_list,
        }
        if models_list:
            try:
                os.makedirs(os.path.dirname(self.cache_file), exist_ok=True)
                with open(self.cache_file, "w", encoding="utf-8") as f:
                    json.dump(self._cached_caps, f, ensure_ascii=False, indent=2)
            except Exception:
                pass
        return self._cached_caps

    def resolve_full_model_slug(self, model: Optional[str], reasoning_effort: Optional[str]) -> Tuple[bool, Optional[str], Optional[str], Dict[str, Any]]:
        caps = self.discover_capabilities(refresh_cli=False)
        if not caps["cli"]["installed"]:
            return False, "本机未找到官方 agy.exe", None, {}
        models = caps["models"]
        if not models:
            # Pass through if catalog empty
            return True, None, model, {
                "client": "antigravity",
                "model": model or "client_default",
                "reasoning_effort": reasoning_effort or "default",
                "verified_against": "agy_cli_passthrough",
            }

        by_base = {m["slug"]: m for m in models}
        # Also allow passing full variant slug directly (e.g., 'gemini-4-carbon-high')
        for m in models:
            for eff, full_s in m["variants"].items():
                if model == full_s:
                    return True, None, full_s, {
                        "client": "antigravity",
                        "model": m["slug"],
                        "full_model_slug": full_s,
                        "reasoning_effort": eff,
                        "verified_against": "agy_models",
                    }

        if not model or model in ("client_default", "client_current_setting"):
            chosen_m = by_base.get("gemini-4-carbon") or models[0]
        elif model in by_base:
            chosen_m = by_base[model]
        else:
            return False, f"Antigravity 模型 '{model}' 不在官方可用列表中", None, {}

        eff = reasoning_effort if reasoning_effort and reasoning_effort not in ("client_default", "client_current_setting") else chosen_m["default_reasoning_effort"]
        if eff not in chosen_m["variants"]:
            return (
                False,
                f"模型 '{chosen_m['display_name']}' 不支持强度 '{eff}'（可选：{', '.join(chosen_m['supported_reasoning_efforts'])}）",
                None,
                {},
            )
        full_slug = chosen_m["variants"][eff]
        return True, None, full_slug, {
            "client": "antigravity",
            "model": chosen_m["slug"],
            "full_model_slug": full_slug,
            "reasoning_effort": eff,
            "verified_against": "agy_models",
        }

    def abort_attempt(self, attempt_id: str) -> Dict[str, Any]:
        with self._lock:
            entry = self._active_procs.get(attempt_id)
        if not entry:
            return {"found": False, "terminated": True, "pid": None}
        proc, meta = entry
        meta["abort_requested"] = True
        pid = proc.pid
        terminated = kill_process_tree(pid)
        return {"found": True, "terminated": terminated, "pid": pid}

    def execute_turn(
        self,
        prompt: str,
        session_id: Optional[str] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        cwd: Optional[str] = None,
        sandbox: str = "read-only",
        add_dirs: Optional[List[str]] = None,
        agy_project_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        idle_timeout_sec: Optional[float] = None,
        max_transient_retries: int = 2,
        on_start: Optional[Callable[[int], None]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_partial_text: Optional[Callable[[str], None]] = None,
    ) -> CodexExecutionResult:
        eff_idle_timeout = resolve_idle_timeout(reasoning_effort, idle_timeout_sec)
        clean_add_dirs = [os.path.normpath(os.path.abspath(d)) for d in (add_dirs or []) if d and os.path.isdir(str(d).strip())]
        requested_cfg = {
            "client": "antigravity",
            "model": model,
            "reasoning_effort": reasoning_effort,
            "sandbox": sandbox,
            "add_dirs": clean_add_dirs,
        }
        ok, err_reason, full_slug, accepted_cfg = self.resolve_full_model_slug(model, reasoning_effort)
        if not ok:
            return CodexExecutionResult(
                session_id=session_id,
                response_text="",
                partial_text="",
                exit_code=2,
                error=err_reason,
                blocking_reason=err_reason,
                requested_config=requested_cfg,
                accepted_config={},
            )

        if self.runner_override is not None:
            return self.runner_override(
                prompt=prompt,
                session_id=session_id,
                model=full_slug,
                reasoning_effort=reasoning_effort,
                cwd=cwd,
                sandbox=sandbox,
                attempt_id=attempt_id,
                on_start=on_start,
                on_event=on_event,
                requested_config=requested_cfg,
                accepted_config=accepted_cfg,
            )

        def _build_agy_prompt(raw_p: str, sess: Optional[str]) -> str:
            """
            KV-Cache Prefix-Stable wrapper:
            - Resumed session (`sess` non-empty): pass Delta prompt cleanly without re-scanning/prepending volatile dir_index!
            - Fresh/rollover session (`sess` is None): static byte-frozen tool rule at top, volatile dir_index at the END (Zone C)!
            """
            if sess:
                return raw_p
            base_dir = cwd or os.getcwd()
            dir_idx = self._build_workdir_index(base_dir)
            repomap = ""
            try:
                from memory_index import build_structural_repomap
                repomap = build_structural_repomap(base_dir, max_chars=2000)
            except Exception:
                repomap = ""
            static_rule = (
                "【Antigravity 无头 CLI 规范：你当前拥有的可用只读工具为 read_file 与 search_web"
                + ("，以及写入工具 write_file / edit_file" if sandbox in ("workspace-write", "danger-full-access") else "")
                + "。严禁调用 run_command、run_workflow、invoke_subagent、ask_question 或 codex-team MCP 工具！"
                "文末已为你列出当前项目的结构化代码符号图谱（AST RepoMap）与文件绝对路径索引，请直接将所需文件的绝对路径传给 read_file 读取；"
                "读取巨型数据表/计数矩阵时优先查看汇总表与脚本，避免对同一大文件连续多次分块翻页；核查后直接输出高密度、结构化正文结论。】"
            )
            tail_blocks = [b for b in (repomap, dir_idx) if b]
            return f"{static_rule}\n\n{raw_p}\n\n" + "\n\n".join(tail_blocks)

        agy_safe_prompt = _build_agy_prompt(prompt, session_id)

        def _invoke_agy(p_txt: str, sess: Optional[str]) -> CodexExecutionResult:
            # v5.7.2: NEVER auto-retry with `--new-project`! Headless agy CLI runs natively inside
            # `default-cli-project` with `--add-dir <work_dir>`, whereas `--new-project` registers empty
            # ghost projects in Antigravity 2.0's desktop sidebar (CLI trajectories are hidden in desktop UI).
            # Transient "empty conversation id" hiccups are handled cleanly by the backoff retry loop below.
            return self._run_agy_once(
                prompt=p_txt,
                session_id=sess,
                full_slug=full_slug,
                cwd=cwd,
                sandbox=sandbox,
                add_dirs=clean_add_dirs,
                agy_project_id=agy_project_id,
                attempt_id=attempt_id,
                idle_timeout_sec=eff_idle_timeout,
                requested_cfg=requested_cfg,
                accepted_cfg=accepted_cfg,
                on_start=on_start,
                on_event=on_event,
                on_partial_text=on_partial_text,
            )

        cur_sess = session_id
        res: Optional[CodexExecutionResult] = None
        for retry_idx in range(max_transient_retries + 1):
            cur_prompt = _build_agy_prompt(prompt, cur_sess) if retry_idx > 0 else agy_safe_prompt
            res = _invoke_agy(cur_prompt, cur_sess)

            # If headless mode denied a tool and produced empty output, retry once instructing allowed built-in file tools
            joined_err = f"{res.error or ''}\n" + "\n".join(res.stderr_lines).lower()
            if (
                not res.aborted
                and not res.context_overflow
                and not res.response_text.strip()
                and ("no output produced" in joined_err or "permission" in joined_err or "未产生任何文本输出" in joined_err)
            ):
                if on_event:
                    on_event({"type": "agy.retry_file_tools", "activity_label": "🔄 切换内置读取工具重试", "summary": "自动切换已授权内置文件工具重新生成输出", "ts": time.time()})
                retry_prompt = _build_agy_prompt(
                    "上一轮因调用了未授权命令未产生文字输出。严禁调用 run_command 或 run_workflow！"
                    "请直接从文末目录索引中挑选路径并调用 read_file（或 search_web），随后必须直接输出完整的文字分析结论。\n\n"
                    + prompt,
                    None,
                )
                res = _invoke_agy(retry_prompt, None)

            if res.aborted or res.final_status == "succeeded" or res.session_not_found or res.context_overflow:
                return res

            combined_err = f"{res.error or ''}\n" + "\n".join(res.stderr_lines[-8:])
            is_backend_hiccup = (
                is_transient_network_error(combined_err)
                or "empty conversation id" in combined_err.lower()
                or "failed to start conversation" in combined_err.lower()
            )
            is_watchdog = "watchdog_idle_timeout" in combined_err.lower()
            allowed_retries = min(max_transient_retries, 1) if is_watchdog else max_transient_retries
            if retry_idx < allowed_retries and is_backend_hiccup:
                backoff = 2.5 * (retry_idx + 1)
                if on_event:
                    on_event({
                        "type": "agy.transient_retry",
                        "activity_label": f"🔄 网络波动第{retry_idx + 1}次重连",
                        "summary": f"检测到网络闪断或空闲超时，{backoff:.1f}秒后开启干净会话自动重试 ({retry_idx + 1}/{max_transient_retries})",
                        "ts": time.time(),
                    })
                time.sleep(backoff)
                # Reset session_id on transient failure so corrupted remote state doesn't trap retries
                cur_sess = None
                continue
            return res
        return res  # type: ignore[return-value]

    def _build_workdir_index(self, raw_dir: str, max_entries: int = 140, max_depth: int = 4) -> str:
        root = os.path.normpath(os.path.abspath(raw_dir))
        if not os.path.isdir(root):
            return ""
        skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".codex", ".idea", ".vscode"}
        priority_items: List[str] = []
        regular_items: List[str] = []
        priority_exts = {".svg", ".pdf", ".png", ".tif", ".tiff", ".csv", ".tsv", ".py", ".r", ".rmd", ".ipynb"}
        try:
            for cur_root, dirs, files in os.walk(root):
                rel_dir = os.path.relpath(cur_root, root)
                depth = 0 if rel_dir == "." else (rel_dir.count(os.sep) + 1)
                dirs[:] = [d for d in sorted(dirs) if d not in skip_dirs and not d.startswith(".")]
                if depth >= max_depth:
                    dirs[:] = []
                for fn in sorted(files):
                    if fn.startswith(".") or fn.endswith((".pyc", ".tmp")):
                        continue
                    full_p = os.path.join(cur_root, fn).replace("\\", "/")
                    low_fn = fn.lower()
                    ext = os.path.splitext(low_fn)[1]
                    if "manifest" in low_fn or ext in priority_exts:
                        priority_items.append(f"  - {full_p}")
                    else:
                        regular_items.append(f"  - {full_p}")
        except Exception:
            return ""
        items = (priority_items + regular_items)[:max_entries]
        if not items:
            return "【当前目录文件索引】（目录为空）"
        total_found = len(priority_items) + len(regular_items)
        more = f"（共 {total_found} 项，已优先置顶图件/Manifest/数据表/脚本并展示前 {max_entries} 项）" if total_found > max_entries else ""
        return f"【当前项目文件绝对路径索引{more}】\n" + "\n".join(items)

    def _build_session_settings_json(self, work_dir: str, sandbox: str, add_dirs: Optional[List[str]] = None) -> str:
        allow_rules = [
            "read_file(*)",
            "search_web(*)",
            "list_resources(*)",
            "read_resource(*)",
        ]
        if sandbox == "danger-full-access":
            for tool_n in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
                allow_rules.append(f"{tool_n}(*)")
        elif sandbox == "workspace-write":
            dirs = [work_dir] + [d for d in (add_dirs or []) if d and os.path.isdir(d)]
            for d_raw in dirs:
                wd_fwd = d_raw.replace("\\", "/").rstrip("/")
                wd_win = d_raw.rstrip("\\")
                for tool_n in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
                    allow_rules.append(f"{tool_n}({wd_fwd}/*)")
                    allow_rules.append(f"{tool_n}({wd_win}\\*)")
        return json.dumps({"permissions": {"allow": allow_rules}}, ensure_ascii=False)

    def _run_agy_once(
        self,
        prompt: str,
        session_id: Optional[str],
        full_slug: Optional[str],
        cwd: Optional[str],
        sandbox: str,
        add_dirs: Optional[List[str]],
        agy_project_id: Optional[str],
        attempt_id: Optional[str],
        idle_timeout_sec: float,
        requested_cfg: Dict[str, Any],
        accepted_cfg: Dict[str, Any],
        on_start: Optional[Callable[[int], None]],
        on_event: Optional[Callable[[Dict[str, Any]], None]],
        on_partial_text: Optional[Callable[[str], None]],
    ) -> CodexExecutionResult:
        if sandbox not in ("read-only", "workspace-write", "danger-full-access"):
            raise ValueError(f"非法 sandbox 策略（仅允许 read-only / workspace-write / danger-full-access）: {sandbox}")
        mode = "plan" if sandbox == "read-only" else "accept-edits"
        work_dir = os.path.normpath(os.path.abspath(cwd or os.getcwd()))
        if sandbox == "read-only":
            if not os.path.isdir(work_dir):
                raise ValueError(f"只读工作目录不存在: {work_dir}")
        else:
            os.makedirs(work_dir, exist_ok=True)
        valid_add_dirs = [
            os.path.normpath(os.path.abspath(d))
            for d in (add_dirs or [])
            if d and os.path.isdir(str(d).strip()) and os.path.normcase(os.path.abspath(d)) != os.path.normcase(work_dir)
        ]
        settings_json = self._build_session_settings_json(work_dir, sandbox, add_dirs=valid_add_dirs)

        # Stream the prompt over stdin as NDJSON (--input-format stream-json) so Windows never hits
        # CreateProcess's 32KB argv limit ([WinError 206]) on rich multi-round Roundtable transcripts!
        argv = [
            self.agy_bin,
            "--print=",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mode",
            mode,
            "--add-dir",
            work_dir,
        ]
        for ad in valid_add_dirs:
            argv.extend(["--add-dir", ad])
        argv.extend([
            "--settings",
            settings_json,
        ])
        if full_slug:
            argv.extend(["--model", full_slug])
        if session_id:
            argv.extend(["--conversation", session_id])
        elif agy_project_id:
            argv.extend(["--project", agy_project_id])

        turn_start_mono = time.monotonic()
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=work_dir,
            env=_safe_env(),
            **hidden_subprocess_kwargs(),
        )

        # Feed prompt via background stdin writer so large multi-turn prompts never deadlock pipes
        def _feed_stdin() -> None:
            if not proc.stdin:
                return
            try:
                ndjson_line = json.dumps(
                    {"event": "user", "message": {"role": "user", "content": prompt}},
                    ensure_ascii=False,
                ) + "\n"
                proc.stdin.write(ndjson_line)
                proc.stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        threading.Thread(target=_feed_stdin, daemon=True).start()

        meta: Dict[str, Any] = {"abort_requested": False, "watchdog_timed_out": False, "last_io_ts": time.time()}
        key = attempt_id or f"agy-{proc.pid}-{time.time()}"
        with self._lock:
            self._active_procs[key] = (proc, meta)

        def _watchdog_loop() -> None:
            if idle_timeout_sec <= 0:
                return
            last_hb_ts = time.time()
            while proc.poll() is None and not meta.get("abort_requested"):
                now_w = time.time()
                silent = now_w - meta["last_io_ts"]
                if silent > idle_timeout_sec:
                    meta["watchdog_timed_out"] = True
                    kill_process_tree(proc.pid)
                    break
                if silent >= 45.0 and (now_w - last_hb_ts) >= 30.0:
                    last_hb_ts = now_w
                    if on_event:
                        try:
                            on_event({
                                "type": "thinking.heartbeat",
                                "activity_label": f"🧠 深度思考推理中（已静默 {int(silent)}s · 进程活跃）",
                                "summary": f"深度思考推理中（已静默 {int(silent)}s / 上限 {int(idle_timeout_sec)}s）",
                                "ts": now_w,
                            })
                        except Exception:
                            pass
                time.sleep(2.0)

        threading.Thread(target=_watchdog_loop, daemon=True).start()

        if on_start:
            try:
                on_start(proc.pid)
            except Exception:
                pass

        stderr_lines: List[str] = []
        session_missing = {"value": False}

        def _read_stderr():
            if not proc.stderr:
                return
            for raw in proc.stderr:
                meta["last_io_ts"] = time.time()
                ln = raw.strip()
                if not ln:
                    continue
                stderr_lines.append(ln)
                low = ln.lower()
                if "conversation not found" in low or ("not found" in low and "conversation" in low):
                    session_missing["value"] = True

        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        stderr_thread.start()

        res_session_id = session_id
        events: List[Dict[str, Any]] = []
        streamed_text = ""
        final_response = ""
        turn_completed = False
        usage_info: Dict[str, Any] = {}
        stream_error: Optional[str] = None
        accepted_final = dict(accepted_cfg)
        agy_tool_events = 0
        agy_tool_batches = 0
        agy_in_tool_batch = False
        agy_active_tool_keys: set = set()
        agy_seen_active_keys: set = set()

        if proc.stdout:
            for raw_line in proc.stdout:
                meta["last_io_ts"] = time.time()
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                events.append(ev)
                etype = ev.get("event")

                if etype == "init":
                    res_session_id = ev.get("conversation_id") or res_session_id
                    init_obj = ev.get("init") or {}
                    if init_obj.get("model"):
                        accepted_final["backend_reported_model"] = init_obj["model"]
                    if on_event:
                        on_event({
                            "type": "agy.init",
                            "session_id": res_session_id,
                            "activity_label": "🚀 已接通模型推理",
                            "summary": f"Antigravity 会话已启动 ({init_obj.get('model', full_slug)})",
                            "ts": time.time(),
                        })
                elif etype == "step_update":
                    su = ev.get("step_update") or {}
                    res_session_id = su.get("conversation_id") or res_session_id
                    stype = su.get("step_type", "step")
                    delta = su.get("text_delta") or ""
                    if stype == "agent_response" and delta:
                        agy_in_tool_batch = False
                        agy_active_tool_keys.clear()
                        streamed_text += delta
                        if on_partial_text:
                            try:
                                on_partial_text(streamed_text)
                            except Exception:
                                pass
                    elif stype in ("thinking", "planner_thought", "reasoning"):
                        agy_in_tool_batch = False
                        agy_active_tool_keys.clear()
                    elif stype not in ("user_input", "agent_response"):
                        state_up = str(su.get("state") or "").upper()
                        tkey = str(su.get("step_index") if su.get("step_index") is not None else (su.get("id") or su.get("tool_call_id") or ""))
                        if state_up == "ACTIVE":
                            if not agy_in_tool_batch and not agy_active_tool_keys:
                                agy_tool_batches += 1
                                agy_in_tool_batch = True
                            if tkey:
                                if tkey not in agy_seen_active_keys:
                                    agy_seen_active_keys.add(tkey)
                                    agy_tool_events += 1
                                agy_active_tool_keys.add(tkey)
                            else:
                                agy_tool_events += 1
                            tname = su.get("tool_name") or stype
                            tparams = (su.get("tool_info") or {}).get("parameters") or {}
                            target_hint = ""
                            for pk in ("Path", "SearchPath", "SearchDirectory", "query", "Pattern", "Query"):
                                if tparams.get(pk):
                                    raw_v = str(tparams[pk])
                                    target_hint = os.path.basename(raw_v.rstrip("/\\")) or raw_v[:32]
                                    break
                            tool_cn = {
                                "read_file": "📖 读取文件",
                                "list_dir": "📂 浏览目录",
                                "find_by_name": "🔎 查找文件",
                                "grep_search": "🔎 检索内容",
                                "search_web": "🌐 联网检索",
                                "write_file": "✏️ 写入文件",
                                "edit_file": "✏️ 编辑文件",
                            }.get(tname, f"⚙️ 调用 {tname}")
                            act_lbl = f"{tool_cn}: {target_hint}" if target_hint else tool_cn
                            if on_event:
                                on_event({
                                    "type": f"agy.{tname}",
                                    "session_id": res_session_id,
                                    "activity_label": act_lbl,
                                    "summary": act_lbl,
                                    "ts": time.time(),
                                })
                        elif state_up in ("COMPLETED", "DONE", "SUCCEEDED", "FAILED", "CANCELLED", "ERROR"):
                            if tkey:
                                agy_active_tool_keys.discard(tkey)
                                if not agy_active_tool_keys:
                                    agy_in_tool_batch = False
                            else:
                                agy_in_tool_batch = False
                elif etype == "result":
                    r_obj = ev.get("result") or {}
                    res_session_id = r_obj.get("conversation_id") or res_session_id
                    usage_info = dict(r_obj.get("usage") or {})
                    # Estimate logical LLM API turns from tool batches (AGY executes ~2-4 parallel tool calls per turn)
                    eff_agy_batches = agy_tool_batches if agy_tool_batches >= 2 else (max(agy_tool_batches, (agy_tool_events + 2) // 3) if agy_tool_events > 0 else 0)
                    if not usage_info.get("internal_api_calls"):
                        usage_info["internal_api_calls"] = max(1, 1 + eff_agy_batches)
                    usage_info["tool_items_completed"] = agy_tool_events
                    # v5.8.1 P0-1: Antigravity `--resume` reports cumulative conversation totals in `result.usage`
                    if session_id and (usage_info.get("input_tokens") is not None or usage_info.get("output_tokens") is not None):
                        usage_info["usage_is_cumulative_session"] = True
                    status_str = str(r_obj.get("status", "")).upper()
                    if status_str == "SUCCESS":
                        turn_completed = True
                        final_response = (r_obj.get("response") or streamed_text).strip()
                        # v5.7.3 P2: Measure THIS turn's real wall-clock duration instead of agy's cumulative
                        # conversation duration_seconds (which includes idle minutes between R1 and resumed R2!).
                        real_turn_sec = round(max(0.0, time.monotonic() - turn_start_mono), 1)
                        reported_dur = round(float(r_obj.get("duration_seconds") or 0.0), 1)
                        display_sec = real_turn_sec if (session_id or real_turn_sec >= 0.2) else reported_dur
                        accepted_final["turn_duration_seconds"] = display_sec
                        usage_info["turn_duration_seconds"] = display_sec
                        if on_event:
                            on_event({
                                "type": "agy.completed",
                                "session_id": res_session_id,
                                "summary": f"轮次完成 (耗时 {display_sec}s)",
                                "ts": time.time(),
                            })
                    else:
                        stream_error = r_obj.get("error") or f"agy status={status_str}"
                        if "not found" in str(stream_error).lower() and session_id:
                            session_missing["value"] = True

        exit_code = proc.wait()
        stderr_thread.join(timeout=2.0)

        with self._lock:
            self._active_procs.pop(key, None)

        aborted = bool(meta.get("abort_requested"))
        if not final_response and streamed_text.strip():
            final_response = streamed_text.strip()
        if meta.get("watchdog_timed_out"):
            turn_completed = False
            stream_error = f"watchdog_idle_timeout: 连续 {int(idle_timeout_sec)} 秒无流式响应，已自动中断保护"

        # Never allow a 0-char blank response ('jetski: no output produced') to masquerade as succeeded!
        if turn_completed and not final_response.strip():
            turn_completed = False
            stderr_tail = "\n".join(stderr_lines[-3:])
            stream_error = stream_error or (f"模型未产生任何文本输出: {stderr_tail}" if stderr_tail else "模型未产生任何文本输出 (empty response)")

        # v5.7.3 P0-A mirror guard for agy.exe: never discard a completed SUCCESS result on benign teardown exit!
        benign_post_turn_exit = (
            exit_code != 0
            and turn_completed
            and bool(final_response.strip())
            and not aborted
            and not meta.get("watchdog_timed_out")
            and not stream_error
            and not session_missing["value"]
        )
        eff_exit_code = 0 if benign_post_turn_exit else exit_code
        if not stream_error and eff_exit_code != 0 and stderr_lines:
            stream_error = "\n".join(stderr_lines[-5:])

        accepted_final["session_id"] = res_session_id
        if benign_post_turn_exit:
            accepted_final["post_turn_exit_code"] = exit_code
        succeeded_now = (not aborted) and eff_exit_code == 0 and turn_completed
        err_kind: Optional[str] = None
        if not succeeded_now and not aborted:
            err_kind, _sig = classify_turn_error(stream_error, stderr_lines, events)
            if session_missing["value"] and err_kind != "context_length_exceeded":
                err_kind = "session_not_found"
        ctx_overflow = err_kind == "context_length_exceeded"
        saw_write_tool = any(
            isinstance(ev, dict)
            and ev.get("event") == "step_update"
            and (ev.get("step_update") or {}).get("tool_name") in ("write_file", "edit_file")
            for ev in events
        )
        if sandbox == "read-only":
            se_state = "read_only"
        elif saw_write_tool:
            se_state = "mutated_verified" if succeeded_now else "unknown_mutation"
        else:
            se_state = "none"

        return CodexExecutionResult(
            session_id=res_session_id,
            response_text=final_response,
            partial_text=streamed_text.strip(),
            exit_code=eff_exit_code,
            raw_events=events,
            stderr_lines=stderr_lines,
            error=stream_error,
            turn_completed=turn_completed,
            aborted=aborted,
            policy_blocked=False,
            blocking_reason=None,
            session_not_found=session_missing["value"],
            requested_config=requested_cfg,
            accepted_config=accepted_final,
            usage=usage_info,
            context_overflow=ctx_overflow,
            error_kind=err_kind,
            side_effect_state=se_state,
        )
