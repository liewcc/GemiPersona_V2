import asyncio
import time
import httpx
import os
import json
import re
import logging
import subprocess
import traceback
import health_db

logger = logging.getLogger('conductor')

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
REFUSED_FILE = os.path.join(DATA_DIR, "refused_keywords.json")
QUOTA_FILE = os.path.join(DATA_DIR, "quota_full_keywords.json")

# conductor/automation.py -> conductor/ -> project root (same computation server.py uses for BASE_DIR)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE_DIR = os.path.join(BASE_DIR, "Gemi_Engine_V2")

def load_keywords(filepath):
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)

def save_keywords(filepath, keywords):
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(keywords, f, indent=4, ensure_ascii=False)

def load_refused_keywords():
    return load_keywords(REFUSED_FILE)

def save_refused_keywords(keywords):
    save_keywords(REFUSED_FILE, keywords)
    return True

def load_quota_keywords():
    return load_keywords(QUOTA_FILE)

def save_quota_keywords(keywords):
    save_keywords(QUOTA_FILE, keywords)
    return True

def classify_text(text: str) -> str:
    if not text:
        return "error"
    text_lower = text.lower()
    
    quota_kw = load_keywords(QUOTA_FILE)
    for kw in quota_kw:
        if kw.lower() in text_lower:
            return "quota"
            
    refused_kw = load_keywords(REFUSED_FILE)
    for kw in refused_kw:
        if kw.lower() in text_lower:
            return "refused"
            
    return "success"

def write_png_metadata(paths, config):
    """Re-save downloaded PNGs with whitelisted provenance metadata."""
    from PIL import Image, PngImagePlugin
    fields = {
        "aspect_ratio": config.get("aspect_ratio", ""),
        "prompt": config.get("prompt_clean", config.get("prompt", "")),
        "url": config.get("browser_url", ""),
        "upload_path": ", ".join(config.get("selected_files") or []),
    }
    for p in paths:
        try:
            with Image.open(p) as img:
                meta = PngImagePlugin.PngInfo()
                for k in ("aspect_ratio", "prompt", "url", "upload_path"):
                    v = fields.get(k) or img.info.get(k, "")
                    if v:
                        meta.add_text(k, str(v))
                img.save(p, "PNG", pnginfo=meta)
        except Exception as e:
            logger.warning(f"PNG metadata write failed for {p}: {e}")

def _resolve_aspect_ratio(cfg):
    """Mirror of the manual Submit resolution in setup.html: dynamic mode
    (prompt_matrix.enabled) uses the first matrix row with current < target;
    fixed mode uses fixed_aspect_ratio unless it is 'None'.
    Returns (ratio, dynamic, idx); ratio is '' when nothing should be injected."""
    pm = cfg.get("prompt_matrix") or {}
    if pm.get("enabled"):
        for i, it in enumerate(pm.get("items") or []):
            if (it.get("current") or 0) < (it.get("target") or 1):
                return (it.get("ratio") or "", True, i)
        return ("", True, -1)
    fixed = cfg.get("fixed_aspect_ratio") or ""
    return (fixed if fixed != "None" else "", False, -1)


def _inject_ratio(prompt, ratio):
    """Strip any existing 'Aspect Ratio:' prefix, prepend the active one.
    Same regex as the manual path in setup.html.
    Returns (final_prompt, clean_prompt)."""
    clean = re.sub(r"^Aspect Ratio:.*?\n\n", "", prompt or "", flags=re.IGNORECASE | re.DOTALL)
    return (f"Aspect Ratio: {ratio}\n\n{clean}" if ratio else clean, clean)


def filter_ghost_profiles(profiles: list) -> list:
    """Drop profile entries whose browser_user_data directory doesn't exist on disk
    or whose dir is in bypassed_profiles (unless bypassing all)."""
    user_data_root = os.path.join(ENGINE_DIR, "browser_user_data")
    valid_profiles = [
        p for p in profiles
        if p.get("dir") and os.path.isdir(os.path.join(user_data_root, p["dir"]))
    ]
    bypassed = _load_root_config().get("bypassed_profiles")
    if not isinstance(bypassed, list):
        bypassed = []
    filtered = [p for p in valid_profiles if p.get("dir") not in bypassed]
    # ponytail: safety guard - ignore bypass list if filtering leaves zero profiles
    return filtered if filtered else valid_profiles


def _load_root_config():
    try:
        with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


async def do_account_switch(get_engine_url_fn, ensure_service_fn, username: str, profile_dir: str | None = None) -> dict:
    """The proven 6-step account switch (stop -> persist config -> kill orphan
    chromium -> remove sandbox junctions -> sleep -> start), shared by the
    /account/switch HTTP endpoint (server.py) and the automation loop's
    rotation/quota paths, so both go through identical, tested logic."""
    if ensure_service_fn:
        await ensure_service_fn()
    base = get_engine_url_fn()
    async with httpx.AsyncClient(timeout=300.0) as client:
        try:
            await client.post(f"{base}/engine/stop")
        except Exception:
            pass

        await client.post(
            f"{base}/engine/config",
            json={"active_profile": profile_dir, "active_user": username},
        )

        try:
            subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Get-Process -Name chrome -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.Path -like '*playwright*' } | "
                    "Stop-Process -Force -ErrorAction SilentlyContinue",
                ],
                timeout=15,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass

        for sandbox_root in (BASE_DIR, ENGINE_DIR):
            junction = os.path.join(sandbox_root, "browser_session_sandbox", "Default")
            try:
                if os.path.exists(junction):
                    os.rmdir(junction)
            except Exception:
                pass

        await asyncio.sleep(1)

        cfg = _load_root_config()
        headless = bool(cfg.get("headless", False))
        active_service = cfg.get("active_service")
        start_payload = {
            "headless": headless,
            "active_user": username,
            "profile_name": profile_dir,
        }
        if active_service:
            start_payload["active_service"] = active_service
        start_resp = await client.post(f"{base}/engine/start", json=start_payload)
        engine_start = start_resp.json() if start_resp.status_code == 200 else {"error": start_resp.text}

    junction_target = None
    try:
        junction_target = os.readlink(
            os.path.join(ENGINE_DIR, "browser_session_sandbox", "Default")
        )
    except Exception:
        try:
            junction_target = os.readlink(
                os.path.join(BASE_DIR, "browser_session_sandbox", "Default")
            )
        except Exception:
            pass

    return {
        "ok": True,
        "active_user": username,
        "engine_start": engine_start,
        "junction_target": junction_target,
    }

class AutomationManager:
    def __init__(self, get_engine_url_fn, ensure_service_fn=None):
        self.get_engine_url = get_engine_url_fn
        self.ensure_service = ensure_service_fn
        self.automation_status = {
            "is_running": False,
            "mode": "rounds",
            "goal": 0,
            "cycles": 0,
            "current_step": "idle",
            "successes": 0,
            "refusals": 0,
            "resets": 0,
            "pending_refused": 0,
            "pending_resets": 0,
            "current_account_id": None,
            "initial_user": None,
            "start_time": None,
            "current_cycle_start_ts": None,
            "inter_cycle_start_ts": None
        }
        self.config = {}
        self._stop_event = asyncio.Event()
        self._task = None
        
        self._cycle_start_time = None
        
        self._pending_refused = 0
        self._pending_resets = 0
        
        self._lc_time_threshold_start_time = None
        self._needs_new_chat = True
        # Live tool/model discovery runs ONCE per conductor process: the web
        # app's tool set is static, so redo, continue, account switch, and
        # re_login must NOT rescan. Cleared after the first successful scan in
        # _init_session; a failed scan leaves it True so the next init retries.
        self._needs_discovery = True
        self._session_lost = False
        self._run_id = None
        self._ar_ratio = ""
        self._ar_dynamic = False
        self._ar_idx = -1
        health_db.init_db()

        # Load stats of the last run from database upon startup
        try:
            last_runs = health_db.list_runs(limit=1)
            if last_runs:
                last_run = last_runs[0]
                self.automation_status.update({
                    "successes": last_run.get("successes") or 0,
                    "refusals": last_run.get("refusals") or 0,
                    "resets": last_run.get("resets") or 0,
                })
                self.automation_status["cycles"] = (
                    self.automation_status["successes"]
                    + self.automation_status["refusals"]
                    + self.automation_status["resets"]
                )
                self._run_id = last_run.get("run_id")
        except Exception as e:
            logger.warning(f"Failed to load last run stats from db on startup: {e}")

        
    async def _post(self, path, json_data=None):
        url = self.get_engine_url() + path
        async with httpx.AsyncClient(timeout=300.0) as client:
            return await client.post(url, json=json_data)

    async def _get(self, path):
        url = self.get_engine_url() + path
        async with httpx.AsyncClient(timeout=300.0) as client:
            return await client.get(url)

    async def _drop_selection(self, kind: str, value: str):
        """A saved selection is not on the page any more, so it is silently not
        applied and the web app falls back to its own default. Say so in the run
        log — at debug level the user had no way to learn their chosen model was
        never used."""
        msg = (f"[automation] selected {kind} '{value}' is no longer in the "
               f"web app's menu — leaving it unset for this run")
        logger.warning(msg)
        await self.log_to_engine(msg, "warning")

    async def log_to_engine(self, message: str, level: str = "info"):
        try:
            await self._post("/engine/log", {"message": message, "level": level})
        except Exception as e:
            logger.error(f"Failed to log to engine: {e}")

    def start(self, mode: str, goal: int, config: dict, clear_pending: bool, is_continue: bool = False) -> bool:
        if self.automation_status["is_running"]:
            return False
            
        self._stop_event.clear()

        self.automation_status.update({
            "is_running": True,
            "mode": mode,
            "goal": goal,
            "cycles": self.automation_status.get("cycles", 0) if is_continue else 0,
            "successes": self.automation_status.get("successes", 0) if is_continue else 0,
            "refusals": self.automation_status.get("refusals", 0) if is_continue else 0,
            "resets": self.automation_status.get("resets", 0) if is_continue else 0
        })
        
        if clear_pending:
            self._pending_refused = 0
            self._pending_resets = 0
            self.automation_status["pending_refused"] = 0
            self.automation_status["pending_resets"] = 0
            self._lc_time_threshold_start_time = time.time()
            
        if self._lc_time_threshold_start_time is None:
            self._lc_time_threshold_start_time = time.time()
        self.config = config
        
        if self.automation_status.get("start_time") is None or (clear_pending and not is_continue):
            from datetime import datetime
            self.automation_status["start_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        self.automation_status["initial_user"] = config.get("active_user")
        self.automation_status["current_account_id"] = config.get("active_user")

        if not is_continue or not self._run_id:
            self._run_id = time.strftime("%Y%m%d-%H%M%S")
            health_db.record_event(self._run_id, "run_start",
                                   account=config.get("active_user"),
                                   extra={"mode": mode, "goal": goal})
        else:
            health_db.record_event(self._run_id, "run_resume",
                                   account=config.get("active_user"),
                                   extra={"mode": mode, "goal": goal})
            
        self._task = asyncio.create_task(self._run_loop())
        return True

    def stop(self):
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()

    def request_new_chat(self):
        self._needs_new_chat = True
        
    def reset_time_timer(self):
        self._lc_time_threshold_start_time = time.time()
        
    async def _init_session(self, config: dict) -> dict:
        def _step(name):
            self.automation_status["current_step"] = name
            logger.info(f"[automation] step: {name}")
            asyncio.create_task(self.log_to_engine(f"[automation] step: {name}"))

        cfg = _load_root_config()
        _step("engine_start")
        await self._post("/engine/start", {
            "headless": bool(cfg.get("headless", False)),
            "active_user": self.automation_status["current_account_id"],
            "profile_name": cfg.get("active_profile"),
            "active_service": cfg.get("active_service") or "gemini"
        })
        _step("new_chat")
        await self._post("/browser/new_chat", {})
        if self._stop_event.is_set(): return {"interrupted": True}
        await asyncio.sleep(2)
        
        model_to_apply = cfg.get("selected_model")
        if model_to_apply is None:
            model_to_apply = config.get("selected_model")
        
        cfg_tool = cfg.get("selected_sub_tool") or cfg.get("selected_tool")
        if cfg_tool is not None:
            tool_to_apply = cfg_tool
        else:
            tool_to_apply = config.get("selected_sub_tool") or config.get("selected_tool")
            
        thinking_to_apply = cfg.get("selected_thinking_level")
        if thinking_to_apply is None:
            thinking_to_apply = config.get("selected_thinking_level")
        
        # Live-read: the UI saves selected_files to config.json mid-run, so the
        # snapshot taken at start() would resend the stale list. Read outside the
        # try — if the settings block throws before this, the attach guard below
        # must still know what was supposed to be on the page.
        has_files = _load_root_config().get("selected_files") or config.get("selected_files")
        try:
            sel_model = cfg.get("selected_model")
            if sel_model is None:
                sel_model = config.get("selected_model")
            sel_tool = cfg.get("selected_tool")
            if sel_tool is None:
                sel_tool = config.get("selected_tool")
            sel_sub_tool = cfg.get("selected_sub_tool")
            if sel_sub_tool is None:
                sel_sub_tool = config.get("selected_sub_tool")
            sel_thinking = cfg.get("selected_thinking_level")
            if sel_thinking is None:
                sel_thinking = config.get("selected_thinking_level")

            model_to_apply = sel_model
            tool_to_apply = sel_sub_tool or sel_tool
            thinking_to_apply = sel_thinking

            # Only scan the web UI once per browser session. When skipped, apply
            # the selected config values directly (already set above).
            if self._needs_discovery:
                logger.debug("Performing live discovery scan at new chat...")
                _step("discover")
                discovery_resp = await self._post("/browser/discover")
                discovery_res = discovery_resp.json()
            else:
                discovery_res = {"status": "skipped"}

            if discovery_res.get("status") == "success":
                discovered = discovery_res.get("data", {})
                models = discovered.get("models", [])
                main_tools = discovered.get("main_tools", [])
                sub_tools = discovered.get("sub_tools", {})
                thinking_levels = discovered.get("thinking_levels", [])
                # Web tool set is static; never rescan for the rest of this
                # conductor process (redo / continue / account switch included).
                # Gated on a scan that found something: clearing the flag on an
                # empty scan (selector drift) poisoned the whole process — it
                # would never get another chance to scan, and every model/tool
                # check below silently degrades to a no-op when models is empty.
                if models:
                    self._needs_discovery = False

                # Persist the scan so the setup UI has menu options to show
                # before any scan has run this session (otherwise the dropdowns
                # only ever hold the saved selection). Display-only: the checks
                # below still validate against this live scan, never against the
                # stored copy, which may predate a menu change on the web app.
                # Written only when the scan actually found models — a success
                # with empty results (selector drift) must not wipe the last
                # good menu.
                if models:
                    try:
                        await self._post("/engine/config", {"discovery": {
                            "last_updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "available_models": models,
                            "available_thinking_levels": thinking_levels,
                            "available_tools": main_tools,
                            "sub_tools": sub_tools
                        }})
                    except Exception as disc_err:
                        logger.warning(f"Failed to persist discovery for the UI: {disc_err}")

                if sel_model and models:
                    if sel_model not in models:
                        await self._drop_selection("model", sel_model)
                        model_to_apply = None

                if sel_thinking and thinking_levels:
                    if sel_thinking not in thinking_levels:
                        await self._drop_selection("thinking level", sel_thinking)
                        thinking_to_apply = None

                if sel_tool and main_tools:
                    if sel_tool in main_tools:
                        if sel_tool in sub_tools:
                            if sel_sub_tool and sub_tools.get(sel_tool):
                                if sel_sub_tool in sub_tools[sel_tool]:
                                    tool_to_apply = sel_sub_tool
                                else:
                                    await self._drop_selection(f"sub-tool under '{sel_tool}'", sel_sub_tool)
                                    tool_to_apply = None
                            else:
                                tool_to_apply = sel_sub_tool
                        else:
                            tool_to_apply = sel_tool
                    else:
                        await self._drop_selection("tool", sel_tool)
                        tool_to_apply = None
            elif discovery_res.get("status") != "skipped":
                # A provider-level failure now surfaces as HTTP 500 with FastAPI's
                # {"detail": ...}, so fall back to that key or the reason is lost.
                reason = discovery_res.get("message") or discovery_res.get("detail")
                logger.warning(f"Discovery scan failed: {reason}. Applying settings directly from config.")
            
            _step("apply_settings")
            await self._post("/browser/apply_settings", {
                "model": model_to_apply,
                "tool": tool_to_apply,
                "thinking_level": thinking_to_apply
            })
            
            if has_files:
                _step("attach_files")
                for f_path in has_files:
                    await self._post("/browser/file/add", {"path": f_path})
        except Exception as e:
            logger.warning(f"Settings setup failed: {e}")

        # Ask the page what actually landed rather than trusting the POSTs: a
        # signed-out profile fails every upload while answering 200 everywhere
        # else. Submitting regardless spends a cycle — and a quota hit — on a
        # generation with none of its reference images.
        if has_files:
            attached = 0
            try:
                resp = await self._get("/browser/current_attachments")
                attached = len(resp.json().get("attachments", []))
            except Exception as e:
                logger.warning(f"attachment verification failed: {e}")
            if attached < len(has_files):
                logger.warning(f"[automation] attach failed: {attached}/{len(has_files)} "
                               f"files on the page - skipping cycle")
                asyncio.create_task(self.log_to_engine(
                    f"[automation] attach failed: {attached}/{len(has_files)} "
                    f"files on the page - skipping cycle"))
                return {"aborted": "attach_failed"}

        _step("prompt")
        ratio, ar_dynamic, ar_idx = _resolve_aspect_ratio(_load_root_config())
        self._ar_ratio, self._ar_dynamic, self._ar_idx = ratio, ar_dynamic, ar_idx
        live_prompt = _load_root_config().get("prompt")
        if live_prompt is None:
            live_prompt = config.get("prompt", "")
        final_prompt, clean_prompt = _inject_ratio(live_prompt, ratio)
        config["aspect_ratio"] = ratio
        config["prompt_clean"] = clean_prompt
        await self._post("/browser/prompt", {"text": final_prompt})
        if self._stop_event.is_set(): return {"interrupted": True}
        
        _step("submit")
        await self._post("/browser/submit", {})
        if self._stop_event.is_set(): return {"interrupted": True}
        
        return {
            "model": model_to_apply,
            "tool": tool_to_apply,
            "thinking_level": thinking_to_apply,
            "aspect_ratio": ratio,
            "prompt": final_prompt
        }
        
    async def _run_loop(self):
        try:
            def _step(name):
                self.automation_status["current_step"] = name
                logger.info(f"[automation] step: {name}")
                asyncio.create_task(self.log_to_engine(f"[automation] step: {name}"))

            def _note(msg):
                """Log an outcome without touching current_step (the UI shows that)."""
                logger.info(f"[automation] {msg}")
                asyncio.create_task(self.log_to_engine(f"[automation] {msg}"))

            if self.ensure_service:
                ok = await self.ensure_service()
                if not ok:
                    logger.error("Engine service could not be started; aborting automation run.")
                    return
            self._session_lost = False
            while self.automation_status["is_running"]:
                if self._session_lost:
                    logger.warning("Session lost detected. Aborting loop.")
                    break
                    
                if self._stop_event.is_set():
                    break
                    
                mode = self.automation_status.get("mode", "rounds")
                goal = self.automation_status.get("goal", 0)
                cycles = self.automation_status.get("cycles", 0)
                successes = self.automation_status.get("successes", 0)
                
                if mode == "rounds" and cycles >= goal:
                    break
                if mode == "images" and successes >= goal:
                    break
                    
                if self._cycle_start_time is None:
                    self._cycle_start_time = time.time()
                    self.automation_status["current_cycle_start_ts"] = self._cycle_start_time
                    self.automation_status["inter_cycle_start_ts"] = None

                # Mid-run loop-control check: reacts to refusal/reset streaks
                # and elapsed time even when no cycle ever succeeds (the
                # success-branch check further down never runs in that case).
                try:
                    switch, action = self._should_switch()
                    if switch:
                        self._pending_refused = 0
                        self._pending_resets = 0
                        self.automation_status["pending_refused"] = 0
                        self.automation_status["pending_resets"] = 0
                        await self._handle_switch_action(action)
                except Exception as e:
                    logger.warning(f"Loop-control switch failed: {e}", exc_info=True)
                    self._needs_new_chat = True
                
                is_initial = (cycles == 0) or self._needs_new_chat
                if is_initial and self.ensure_service:
                    await self.ensure_service()
                
                try:
                    if is_initial:
                        init = await self._init_session(self.config)
                        if self._stop_event.is_set(): break
                        if (init or {}).get("aborted"):
                            # Same bounded path as a failed redo: the reset streak
                            # feeds loop-control, which switches profile or stops
                            # rather than letting a broken session spin forever.
                            self._record_reset()
                            self._needs_new_chat = True
                            continue
                        self._needs_new_chat = False
                    else:
                        _step("redo")
                        redo_resp = await self._post("/browser/redo", {})
                        if redo_resp.status_code != 200 or redo_resp.json().get("status") != "success":
                            self._record_reset()
                            continue
                    
                    _step("wait_response")
                    wait_resp = await self._post("/browser/wait_response", {"timeout": 180})
                    wait_data = wait_resp.json()
                    
                    status = wait_data.get("status")
                    if status == "done":
                        if wait_data.get("has_image"):
                            dl_cfg = {
                                "save_dir": self.config.get("save_dir", ""),
                                "prefix": self.config.get("name_prefix", ""),
                                "padding": self.config.get("name_padding", 2),
                                "start": self.config.get("name_start", 1),
                                "track_last": bool(self.config.get("track_last_file_num", False))
                            }
                            _step("download")
                            dl_resp = await self._post("/browser/download", dl_cfg)
                            dl_data = dl_resp.json()
                            
                            if dl_data.get("status") == "success":
                                saved_paths = dl_data.get("saved_paths", [])
                                if saved_paths:
                                    write_png_metadata(saved_paths, self.config)
                                    next_start = dl_data.get("next_start", dl_cfg["start"])
                                    _note(f"saved {', '.join(os.path.basename(p) for p in saved_paths)} "
                                          f"in {dl_cfg['save_dir']} (next number {next_start})")
                                    self.config["name_start"] = next_start
                                    # config.json owns the next filename number — persist it
                                    # every cycle, exactly like the manual Submit path does.
                                    # Without this the number only lived in this snapshot and
                                    # was lost on restart, so a later run reused old numbers.
                                    try:
                                        await self._post("/engine/config", {"name_start": next_start})
                                    except Exception as cfg_err:
                                        logger.warning(f"Failed to persist name_start={next_start}: {cfg_err}")
                                    self.automation_status["successes"] += 1
                                    self.automation_status["cycles"] += 1

                                    cycle_dur = time.time() - self._cycle_start_time
                                    health_db.record_event(
                                        self._run_id, "success",
                                        account=self.automation_status["current_account_id"],
                                        cycle_index=self.automation_status["cycles"],
                                        duration_sec=cycle_dur,
                                        filename=os.path.basename(saved_paths[0]) if saved_paths else None)

                                    if self._ar_dynamic and self._ar_idx >= 0:
                                        # Advance the dynamic ratio matrix; persist through the
                                        # engine so writes share one code path with the UI.
                                        try:
                                            pm = _load_root_config().get("prompt_matrix") or {}
                                            items = pm.get("items") or []
                                            if self._ar_idx < len(items):
                                                it = items[self._ar_idx]
                                                it["current"] = (it.get("current") or 0) + 1
                                                await self._post("/engine/config", {"prompt_matrix": pm})
                                                if it["current"] >= (it.get("target") or 1):
                                                    # Row complete: force a new chat so the next
                                                    # cycle re-resolves and injects the next ratio.
                                                    self._needs_new_chat = True
                                        except Exception as e:
                                            logger.warning(f"prompt_matrix advance failed: {e}")
                                    
                                    cycle_refused_snap = self._pending_refused
                                    cycle_resets_snap = self._pending_resets
                                    
                                    self._pending_refused = 0
                                    self._pending_resets = 0
                                    self.automation_status["pending_refused"] = 0
                                    self.automation_status["pending_resets"] = 0
                                    
                                    self._cycle_start_time = None
                                    self.automation_status["current_cycle_start_ts"] = None
                                    self.automation_status["inter_cycle_start_ts"] = time.time()
                                    
                                    result = {
                                        "cycle_duration_sec": cycle_dur,
                                        "cycle_refused": cycle_refused_snap,
                                        "cycle_resets": cycle_resets_snap,
                                        "time_threshold_duration_sec": time.time() - (self._lc_time_threshold_start_time or time.time())
                                    }
                                    
                                    await self._on_cycle_success(result)
                                else:
                                    self._record_reset()
                            else:
                                self._record_reset()
                        else:
                            resp_data = await self._get("/browser/last_response")
                            text = resp_data.json().get("text", "")
                            cls_status = classify_text(text)
                            if cls_status == "refused":
                                self.automation_status["cycles"] += 1
                                self.automation_status["refusals"] += 1
                                health_db.record_event(
                                    self._run_id, "refused",
                                    account=self.automation_status["current_account_id"],
                                    cycle_index=self.automation_status["cycles"],
                                    extra={"text": (text or "")[:200]})
                                self._pending_refused += 1
                                self.automation_status["pending_refused"] = self._pending_refused
                            elif cls_status == "quota":
                                await self._handle_quota()
                            else:
                                self._record_reset()
                    elif status == "error":
                        if "quota" in str(wait_data.get("message", "")).lower():
                            await self._handle_quota()
                        else:
                            self._record_reset()
                    elif status == "timeout":
                        self._record_reset()
                    elif status == "reset":
                        self._record_reset()
                    elif status == "stopped":
                        # User-initiated interrupt (POST /engine/interrupt). Not a
                        # failure: exit the loop cleanly without recording a reset.
                        logger.info("Wait interrupted by stop signal; ending loop.")
                        break
                    else:
                        logger.warning(f"Unhandled wait status: {status}; treating as reset")
                        self._record_reset()
                        
                    await asyncio.sleep(2)
                except Exception as e:
                    logger.warning(f"Recoverable cycle error: {e}", exc_info=True)
                    self._record_reset()
                    
        except Exception as e:
            logger.error(f"Automation loop error: {traceback.format_exc()}")
        finally:
            self.automation_status["is_running"] = False
            self.automation_status["current_step"] = "idle"
            s = self.automation_status
            health_db.record_event(
                self._run_id, "run_end", account=s.get("current_account_id"),
                extra={"cycles": s.get("cycles"), "successes": s.get("successes"),
                       "refusals": s.get("refusals"), "resets": s.get("resets")})

    def _record_reset(self):
        self.automation_status["resets"] += 1
        self.automation_status["cycles"] += 1
        self._pending_resets += 1
        self.automation_status["pending_resets"] = self._pending_resets
        self._needs_new_chat = True
        health_db.record_event(
            self._run_id, "reset",
            account=self.automation_status["current_account_id"],
            cycle_index=self.automation_status["cycles"])
        
    async def _on_cycle_success(self, result: dict):
        """Apply loop-control thresholds after a successful cycle, then restart
        the time-threshold timer.

        The reset MUST happen after the threshold check: a cycle that succeeded
        but already overran the time threshold must still trigger a switch
        ("Strict Timeout" rule). Resetting first would erase the overrun.
        """
        loop_ctrl = self.config.get("automation", {}).get("loop_control", {})
        switch, action = self._check_loop_control_thresholds(loop_ctrl, result)
        if switch:
            await self._handle_switch_action(action)
        self._lc_time_threshold_start_time = time.time()

    def _check_loop_control_thresholds(self, loop_ctrl: dict, result: dict):
        if not loop_ctrl:
            return False, "next_profile"

        dur_min = result.get("cycle_duration_sec", 0) / 60.0
        time_dur_min = result.get("time_threshold_duration_sec", 0) / 60.0
        refused = result.get("cycle_refused", 0)
        resets = result.get("cycle_resets", 0)

        if loop_ctrl.get("time_enabled") and time_dur_min >= loop_ctrl.get("time_minutes", 999):
            return True, loop_ctrl.get("time_action", "next_profile")
        if loop_ctrl.get("refused_enabled") and refused >= loop_ctrl.get("refused_threshold", 999):
            return True, loop_ctrl.get("refused_action", "next_profile")
        if loop_ctrl.get("reset_enabled") and resets >= loop_ctrl.get("reset_threshold", 999):
            return True, loop_ctrl.get("reset_action", "next_profile")

        return False, "next_profile"
        
    def _should_switch(self):
        """Evaluate loop-control thresholds against the LIVE pending
        counters. The pre-existing check in the success branch of _run_loop
        only runs after a successful download; this helper lets the loop also
        react to pure refusal/reset streaks (and elapsed time) that never
        produce a success."""
        loop_ctrl = self.config.get("automation", {}).get("loop_control", {})
        elapsed = time.time() - self._lc_time_threshold_start_time if self._lc_time_threshold_start_time else 0
        return self._check_loop_control_thresholds(loop_ctrl, {
            "cycle_refused": self._pending_refused,
            "cycle_resets": self._pending_resets,
            "time_threshold_duration_sec": elapsed,
        })

    async def _handle_switch_action(self, action):
        self._lc_time_threshold_start_time = time.time()
        if action == "next_profile":
            await self._switch_to_next_profile()
        elif action == "re_login":
            await self._post("/engine/re_login", {})
            self._needs_new_chat = True
            health_db.record_event(
                self._run_id, "re_login",
                account=self.automation_status["current_account_id"])

    async def _switch_to_next_profile(self):
        resp = await self._get("/engine/profiles")
        profiles = filter_ghost_profiles(resp.json().get("profiles", []))
        if not profiles:
            return
            
        cur = self.automation_status["current_account_id"]
        idx = -1
        for i, p in enumerate(profiles):
            if p.get("email") == cur or p.get("name") == cur:
                idx = i
                break
        
        next_idx = (idx + 1) % len(profiles)
        next_profile = profiles[next_idx]
        next_user = next_profile.get("email") or next_profile.get("name")
        
        await do_account_switch(self.get_engine_url, self.ensure_service, next_user, next_profile.get("dir"))
        health_db.record_event(
            self._run_id, "switch", account=next_user,
            extra={"from": cur, "reason": "loop_control"})
        self.automation_status["current_account_id"] = next_user
        self._needs_new_chat = True

    async def _handle_quota(self):
        health_db.record_event(
            self._run_id, "quota",
            account=self.automation_status["current_account_id"])
        await self._post("/engine/stop", {})
        
        resp = await self._get("/engine/profiles")
        profiles = filter_ghost_profiles(resp.json().get("profiles", []))
        if not profiles:
            logger.error("Quota hit but no usable profiles exist; ending run.")
            self._session_lost = True
            return
        
        cur = self.automation_status["current_account_id"]
        idx = -1
        for i, p in enumerate(profiles):
            if p.get("email") == cur or p.get("name") == cur:
                idx = i
                break
        
        next_idx = (idx + 1) % len(profiles)
        next_profile = profiles[next_idx]
        next_user = next_profile.get("email") or next_profile.get("name")
        
        initial = self.automation_status["initial_user"]
        anchor_idx = -1
        for i, p in enumerate(profiles):
            if p.get("email") == initial or p.get("name") == initial:
                anchor_idx = i
                break
        if anchor_idx == -1:
            # ponytail: re-anchoring keeps the wraparound detectable when the original anchor leaves the rotation.
            initial = profiles[0].get("email") or profiles[0].get("name")
            self.automation_status["initial_user"] = initial
            anchor_idx = 0
        
        if next_idx == anchor_idx:
            loop_ctrl = self.config.get("automation", {}).get("loop_control", {})
            inf_en = loop_ctrl.get("infinite_loop_enabled", False)
            if not inf_en:
                self._session_lost = True
                return
            else:
                sleep_min = loop_ctrl.get("infinite_loop_minutes", 60)
                for _ in range(int(sleep_min * 60)):
                    if self._stop_event.is_set():
                        break
                    await asyncio.sleep(1)
                if self._stop_event.is_set():
                    return
        
        await do_account_switch(self.get_engine_url, self.ensure_service, next_user, next_profile.get("dir"))
        health_db.record_event(
            self._run_id, "switch", account=next_user,
            extra={"from": cur, "reason": "quota"})
        self.automation_status["current_account_id"] = next_user
        self._lc_time_threshold_start_time = time.time()  # new account starts with a fresh timer
        self._needs_new_chat = True
