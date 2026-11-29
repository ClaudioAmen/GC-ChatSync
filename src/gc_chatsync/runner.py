"""Sync lifecycle runner and Antigravity process orchestrator."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from gc_chatsync.config import (
    AppConfig,
    find_antigravity_executable,
    get_antigravity_version,
    get_default_antigravity_projects_dir,
    get_last_push_timestamp,
    get_system_name,
    set_last_push_timestamp,
)
from gc_chatsync.drive import DriveClient, RcloneError, SyncManifest
from gc_chatsync.lock import (
    ProcessLock,
    clear_session_dirty,
    is_session_dirty,
    mark_session_dirty,
)
from gc_chatsync.merger import (
    DatabaseMergeError,
    are_all_dbs_accessible,
    checkpoint_db,
    create_backup,
    is_db_exclusive_accessible,
    merge_summaries_databases,
    needs_db_snapshot,
    snapshot_db,
)
from gc_chatsync.project_mapper import (
    is_sidecar_project,
    project_has_existing_local_folders,
    translate_project_json,
    translate_workspace_uris_string,
)

logger = logging.getLogger("gc_chatsync.runner")


def is_antigravity_process_running() -> bool:
    """Check if any Antigravity application process is currently running on the system."""
    current_pid = os.getpid()
    if sys.platform == "win32":
        try:
            kwargs = {}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq Antigravity.exe", "/NH"],
                text=True,
                timeout=5,
                **kwargs,
            )
            is_running = "antigravity.exe" in out.lower()
            if is_running:
                logger.debug("Detected running Antigravity process on Windows")
            return is_running
        except Exception:
            return False

    if sys.platform == "darwin":
        try:
            res = subprocess.run(["pgrep", "-x", "Antigravity"], stdout=subprocess.DEVNULL, timeout=5)
            if res.returncode == 0:
                logger.debug("Detected running Antigravity process on macOS")
                return True
        except Exception:
            pass
        return False

    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return False

    for entry in proc_dir.iterdir():
        if entry.is_dir() and entry.name.isdigit():
            pid = int(entry.name)
            if pid == current_pid:
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
                if not cmdline:
                    continue
                parts = [p.decode("utf-8", errors="ignore") for p in cmdline.split(b"\x00") if p]
                if not parts:
                    continue

                exe_name = Path(parts[0]).name.lower()
                cmd_str = " ".join(parts).lower()

                # Ignore our own python wrapper or test frameworks
                if "gc-chatsync" in cmd_str or "unittest" in cmd_str or "pytest" in cmd_str:
                    continue

                resolved_exe = ""
                try:
                    resolved_exe = Path(os.readlink(entry / "exe")).name.lower()
                except (OSError, PermissionError):
                    pass

                is_match = False
                if exe_name in ("antigravity", "antigravity.exe"):
                    is_match = True
                elif resolved_exe in ("antigravity", "antigravity.exe"):
                    is_match = True

                if is_match:
                    logger.debug("Detected running Antigravity process (PID %d: %s)", pid, parts[0])
                    return True
            except (OSError, PermissionError):
                continue
    return False


def is_antigravity_updater_running() -> bool:
    """Check if an Antigravity auto-updater / installer process is running (Windows)."""
    if sys.platform != "win32":
        return False
    updater_images = ("Antigravity-x64.exe", "Antigravity-arm64.exe", "AntigravitySetup.exe")
    try:
        kwargs = {}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        out = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            text=True,
            timeout=5,
            **kwargs,
        ).lower()
        for img in updater_images:
            if f'"{img.lower()}"' in out:
                logger.debug("Detected running Antigravity updater: %s", img)
                return True
        return False
    except Exception:
        return False


def was_update_installer_recently_triggered(window_seconds: float = 20.0) -> bool:
    """Detect whether Antigravity's main.log recently recorded an auto-update restart."""
    log_candidates: list[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            log_candidates.append(Path(appdata) / "Antigravity" / "logs" / "main.log")
    else:
        try:
            log_candidates.append(Path.home() / ".config" / "Antigravity" / "logs" / "main.log")
        except RuntimeError:
            pass

    now = time.time()
    markers = (
        "Update installer has already been triggered",
        "Install on explicit quitAndInstall",
        "quitAndInstall",
    )
    for log_path in log_candidates:
        try:
            if not log_path.is_file():
                continue
            stat = log_path.stat()
            if (now - stat.st_mtime) > window_seconds:
                continue
            with open(log_path, "rb") as f:
                if stat.st_size > 4096:
                    f.seek(stat.st_size - 4096)
                tail = f.read().decode("utf-8", errors="ignore")
            if any(m in tail for m in markers):
                logger.info("Detected recent Antigravity auto-update trigger in main.log.")
                return True
        except Exception:
            continue
    return False


@dataclass
class SyncStatus:
    """Status summary of the local and cloud environment."""
    device_id: str
    os_name: str
    data_dir: str
    projects_dir: str
    bin_path: str
    remote_name: str
    drive_connected: bool
    cloud_last_device: Optional[str] = None
    cloud_last_sync_utc: Optional[str] = None
    cloud_epoch: Optional[int] = None
    in_sync: bool = False
    session_dirty: bool = False
    active_device: Optional[str] = None
    active_since_utc: Optional[str] = None

    @property
    def connected(self) -> bool:
        return self.drive_connected

    @property
    def last_device(self) -> Optional[str]:
        return self.cloud_last_device

    @property
    def last_sync_utc(self) -> Optional[str]:
        return self.cloud_last_sync_utc


class SyncRunner:
    """Main orchestrator for GC-ChatSync operations."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.data_dir = Path(config.antigravity_data_dir).resolve()
        self.projects_dir = get_default_antigravity_projects_dir().resolve()
        self.drive = DriveClient(
            remote_name=config.rclone_remote,
            remote_folder=config.remote_folder,
        )

    def get_status(self) -> SyncStatus:
        """Query local and cloud status."""
        connected = self.drive.test_connection()
        cloud_last_dev = None
        cloud_last_utc = None
        cloud_epoch = None
        in_sync = False
        active_dev = None
        active_since = None

        if connected:
            manifest = self.drive.get_manifest()
            if manifest:
                cloud_last_dev = manifest.last_device
                cloud_last_utc = manifest.last_sync_utc
                cloud_epoch = manifest.epoch
                in_sync = (cloud_last_dev == self.config.device_id)
                active_dev = manifest.active_device
                active_since = manifest.active_since_utc

        return SyncStatus(
            device_id=self.config.device_id,
            os_name=get_system_name(),
            data_dir=str(self.data_dir),
            projects_dir=str(self.projects_dir),
            bin_path=self.config.antigravity_bin_path,
            remote_name=self.config.rclone_remote,
            drive_connected=connected,
            cloud_last_device=cloud_last_dev,
            cloud_last_sync_utc=cloud_last_utc,
            cloud_epoch=cloud_epoch,
            in_sync=in_sync,
            session_dirty=is_session_dirty(),
            active_device=active_dev,
            active_since_utc=active_since,
        )

    def pull(self, force: bool = False, progress_cb: Optional[Callable[[int, str], None]] = None) -> bool:
        """Pull deltas from Google Drive and merge them into local storage.

        Returns True if sync was performed or already up to date, False if skipped due to error.
        Raises DatabaseMergeError on schema incompatibility.
        Protected by ProcessLock.
        """
        def report(pct: int, msg: str) -> None:
            if progress_cb and callable(progress_cb):
                try:
                    progress_cb(pct, msg)
                except Exception:
                    pass

        with ProcessLock():
            pull_perf_start = time.perf_counter()
            report(10, "Verifying Google Drive connection...")
            logger.info("Checking Google Drive status...")
            if not self.drive.test_connection():
                logger.warning("Google Drive is unreachable. Skipping pull (working offline).")
                return False

            manifest = self.drive.get_manifest()
            if manifest is None and not force:
                logger.info("Cloud storage has no manifest (clean remote). Skipping pull.")
                report(100, "Clean cloud storage (no pull needed).")
                return True

            if manifest and manifest.last_device == self.config.device_id and not force:
                logger.info(
                    f"Local device ({self.config.device_id}) is already the latest author in cloud "
                    f"(epoch {manifest.epoch}). No pull needed."
                )
                report(100, "Device already up to date with cloud.")
                return True

            local_ver = get_antigravity_version(self.config.antigravity_bin_path)
            if manifest and manifest.antigravity_version and local_ver and manifest.antigravity_version != local_ver:
                logger.warning(
                    f"Different Antigravity versions detected: local={local_ver}, remote={manifest.antigravity_version}. "
                    "Verifying schema compatibility before merge..."
                )

            report(30, "Downloading conversations, brain artifacts, chat titles, and projects...")
            logger.info("Pulling conversations, brain artifacts, and chat titles from Google Drive...")
            conv_dir = self.data_dir / "conversations"
            brain_dir = self.data_dir / "brain"
            annotations_dir = self.data_dir / "annotations"
            chapter_titles_dir = self.data_dir / "chapter_titles"

            current_os = get_system_name()

            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_path = Path(tmp_dir)
                remote_projects_staging = tmp_path / "remote_projects"
                remote_db_staging = tmp_path / "remote_summaries.db"

                def on_conv_pull(sub_msg: str):
                    report(45, f"[Conversations] {sub_msg}")

                def on_brain_pull(sub_msg: str):
                    report(60, f"[Brain] {sub_msg}")

                t0_pull = time.perf_counter()
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
                    f_conv = executor.submit(
                        self.drive.pull_conversations,
                        conv_dir,
                        on_conv_pull,
                        sync_full_brain=self.config.sync_full_brain,
                    )
                    f_brain = executor.submit(
                        self.drive.pull_brain,
                        brain_dir,
                        on_brain_pull,
                        sync_full_brain=self.config.sync_full_brain,
                    )
                    f_ann = executor.submit(self.drive.pull_annotations, annotations_dir)
                    f_chap = executor.submit(self.drive.pull_chapter_titles, chapter_titles_dir)
                    f_proj = executor.submit(self.drive.pull_projects, remote_projects_staging)
                    f_sum = executor.submit(self.drive.pull_summaries, remote_db_staging)

                    f_conv.result()
                    f_brain.result()
                    f_ann.result()
                    f_chap.result()
                    f_proj.result()
                    has_remote_db = f_sum.result()
                t_pull = time.perf_counter() - t0_pull

                report(75, "Translating project definitions...")
                if remote_projects_staging.is_dir():
                    self.projects_dir.mkdir(parents=True, exist_ok=True)
                    for proj_file in remote_projects_staging.glob("*.json"):
                        try:
                            target_file = self.projects_dir / proj_file.name
                            if target_file.is_file() and target_file.stat().st_mtime >= proj_file.stat().st_mtime:
                                logger.debug(f"Local project {target_file.name} is newer than remote. Preserving.")
                                continue
                            with open(proj_file, "r", encoding="utf-8") as f:
                                raw_data = json.load(f)
                            if is_sidecar_project(raw_data):
                                logger.info(
                                    f"Skipping virtual/sidecar project from cloud: {raw_data.get('name', proj_file.name)}"
                                )
                                continue
                            translated_data = translate_project_json(
                                raw_data,
                                target_os=current_os,
                                custom_mappings=self.config.workspace_path_mappings,
                            )
                            if not project_has_existing_local_folders(translated_data):
                                logger.info(
                                    f"Skipping remote project '{translated_data.get('name', proj_file.name)}' "
                                    "(no matching local folder exists on this machine)."
                                )
                                continue
                            with open(target_file, "w", encoding="utf-8") as f:
                                json.dump(translated_data, f, indent=2)
                            logger.debug(f"Translated and saved project definition: {target_file.name}")
                        except Exception as e:
                            logger.warning(f"Failed to translate project file {proj_file.name}: {e}")

                report(90, "Merging conversation_summaries.db index...")
                local_db = self.data_dir / "conversation_summaries.db"
                if has_remote_db and remote_db_staging.is_file():
                    merge_res = merge_summaries_databases(local_db, remote_db_staging)
                    logger.info(
                        f"Index merge complete: {merge_res.inserted} inserted, "
                        f"{merge_res.updated} updated, {merge_res.unchanged} unchanged."
                    )
                    self._translate_local_db_workspace_uris(local_db)
                else:
                    logger.info("No remote conversation_summaries.db found on Drive.")

            total_pull_time = time.perf_counter() - pull_perf_start
            logger.info(f"Pull completed in {total_pull_time:.2f}s (cloud download: {t_pull:.2f}s).")
            report(100, "Synchronization completed successfully!")
            return True

    def _translate_local_db_workspace_uris(self, db_path: Path) -> None:
        """Translate workspace_uris in conversation_summaries table to current OS paths."""
        if not db_path.is_file():
            return
        checkpoint_db(db_path)
        current_os = get_system_name()
        conn = sqlite3.connect(db_path)
        try:
            cursor = conn.cursor()
            rows = cursor.execute(
                "SELECT conversation_id, workspace_uris FROM conversation_summaries WHERE workspace_uris != '';"
            ).fetchall()
            for cid, uris_str in rows:
                translated = translate_workspace_uris_string(
                    uris_str,
                    target_os=current_os,
                    custom_mappings=self.config.workspace_path_mappings,
                )
                if translated != uris_str:
                    cursor.execute(
                        "UPDATE conversation_summaries SET workspace_uris = ? WHERE conversation_id = ?;",
                        (translated, cid),
                    )
            conn.commit()
            logger.debug("Translated workspace_uris in local summaries database.")
        except sqlite3.Error as e:
            logger.warning(f"Failed to translate workspace_uris in SQLite index: {e}")
        finally:
            conn.close()
            checkpoint_db(db_path)

    def push(
        self,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        force: bool = False,
        full: bool = False,
    ) -> bool:
        """Push local conversations, projects, and merged index to Google Drive.
        
        Protected by ProcessLock. Updates monotonic epoch and clears dirty session flag.
        If force=True, skips active Antigravity process checks (DB lock checks remain active).
        If full=True, snapshots and uploads all conversation databases regardless of timestamps.
        """
        def report(pct: int, msg: str) -> None:
            if progress_cb and callable(progress_cb):
                try:
                    progress_cb(pct, msg)
                except Exception:
                    pass

        with ProcessLock():
            push_perf_start = time.perf_counter()

            # Fail-fast: verify locally that Antigravity is not still running BEFORE network calls
            if not force and is_antigravity_process_running():
                logger.warning("Antigravity process is still running. Postponing push to protect database integrity.")
                return False

            report(10, "Verifying Google Drive connection...")
            logger.info("Connecting to Google Drive for push...")
            if not self.drive.test_connection():
                logger.warning("Google Drive is unreachable. Push postponed.")
                return False

            existing_manifest = None
            try:
                existing_manifest = self.drive.get_manifest()
            except Exception as e:
                logger.warning(f"Failed to read existing manifest for epoch check: {e}")

            last_push_ts = get_last_push_timestamp()
            if full or existing_manifest is None or existing_manifest.epoch <= 0:
                logger.info("Full push requested or cloud storage clean/reset. Snapshotting all databases.")
                last_push_ts = 0.0

            push_start_time = time.time()

            # Verify that databases are not locked by background processes
            if not are_all_dbs_accessible(self.data_dir, timeout=2.0, last_push_ts=last_push_ts):
                logger.warning("Databases are still locked by background processes. Postponing push to protect integrity.")
                return False

            report(25, "Creating isolated database snapshots...")
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    tmp_path = Path(tmp_dir)

                    # 1. Snapshot summaries database
                    local_db = self.data_dir / "conversation_summaries.db"
                    staged_summaries_db = None
                    if local_db.is_file():
                        staged_summaries_db = tmp_path / "conversation_summaries.db"
                        if not snapshot_db(local_db, staged_summaries_db):
                            logger.warning("Could not snapshot conversation_summaries.db. Postponing push.")
                            return False

                    # 2. Snapshot only modified conversation databases (or all on first run)
                    conv_dir = self.data_dir / "conversations"
                    staged_conv_dir = tmp_path / "conversations"
                    modified_convs = 0
                    if conv_dir.is_dir():
                        staged_conv_dir.mkdir(parents=True, exist_ok=True)
                        for db_file in conv_dir.glob("*.db"):
                            if needs_db_snapshot(db_file, last_push_ts):
                                target_snap = staged_conv_dir / db_file.name
                                if not snapshot_db(db_file, target_snap):
                                    logger.warning(f"Could not snapshot {db_file.name}. Postponing push.")
                                    return False
                                modified_convs += 1

                    report(50, "Uploading conversations, brain artifacts, chat titles, and projects...")
                    brain_dir = self.data_dir / "brain"
                    annotations_dir = self.data_dir / "annotations"
                    chapter_titles_dir = self.data_dir / "chapter_titles"

                    # Stage non-sidecar project definitions so virtual sidecars (e.g. swarm/swarm_board) are never uploaded
                    staged_projects_dir = tmp_path / "projects"
                    staged_projects_count = 0
                    if self.projects_dir.is_dir():
                        staged_projects_dir.mkdir(parents=True, exist_ok=True)
                        for proj_file in self.projects_dir.glob("*.json"):
                            try:
                                with open(proj_file, "r", encoding="utf-8") as f:
                                    pdata = json.load(f)
                                if is_sidecar_project(pdata):
                                    logger.debug(f"Excluding virtual/sidecar project from push: {proj_file.name}")
                                    continue
                            except Exception:
                                pass
                            shutil.copy2(proj_file, staged_projects_dir / proj_file.name)
                            staged_projects_count += 1

                    logger.info(
                        "Uploading changes concurrently (modified conversations: %d)...",
                        modified_convs,
                    )

                    def on_conv_push(sub_msg: str):
                        report(60, f"[Upload Conversations] {sub_msg}")

                    def on_brain_push(sub_msg: str):
                        report(75, f"[Upload Brain] {sub_msg}")

                    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                        futures = []
                        if staged_conv_dir.is_dir() and modified_convs > 0:
                            futures.append(
                                executor.submit(
                                    self.drive.push_conversations,
                                    staged_conv_dir,
                                    on_conv_push,
                                    sync_full_brain=self.config.sync_full_brain,
                                )
                            )
                        if brain_dir.is_dir():
                            futures.append(
                                executor.submit(
                                    self.drive.push_brain,
                                    brain_dir,
                                    on_brain_push,
                                    sync_full_brain=self.config.sync_full_brain,
                                )
                            )
                        if annotations_dir.is_dir():
                            futures.append(executor.submit(self.drive.push_annotations, annotations_dir))
                        if chapter_titles_dir.is_dir():
                            futures.append(executor.submit(self.drive.push_chapter_titles, chapter_titles_dir))
                        if staged_projects_count > 0:
                            futures.append(executor.submit(self.drive.push_projects, staged_projects_dir))

                        for fut in concurrent.futures.as_completed(futures):
                            fut.result()

                    # 3. Upload summaries database from clean snapshot
                    report(85, "Uploading conversation_summaries.db index...")
                    if staged_summaries_db and staged_summaries_db.is_file():
                        logger.info("Uploading conversation_summaries.db from snapshot...")
                        self.drive.push_summaries(staged_summaries_db)

                    # 4. Update cloud manifest token with incremented epoch and release active witness
                    report(95, "Updating state token on Google Drive...")
                    if existing_manifest is None:
                        try:
                            existing_manifest = self.drive.get_manifest()
                        except Exception as e:
                            logger.warning(f"Failed to read existing manifest for epoch bump ({e}), proceeding with fallback.")

                    next_epoch = (existing_manifest.epoch + 1) if existing_manifest else 1
                    new_manifest = SyncManifest.create_now(
                        self.config.device_id,
                        epoch=next_epoch,
                        active_device=None,
                        active_since_utc=None,
                        active_heartbeat_utc=None,
                        antigravity_version=get_antigravity_version(self.config.antigravity_bin_path),
                    )
                    self.drive.put_manifest(new_manifest)

                    # 5. Persist push timestamp and clear dirty state flag
                    set_last_push_timestamp(push_start_time)
                    clear_session_dirty()
                    total_push_time = time.perf_counter() - push_perf_start
                    logger.info(
                        f"Sync complete! State updated to '{self.config.device_id}' (epoch {next_epoch}) "
                        f"in {total_push_time:.2f}s (modified conversations: {modified_convs})."
                    )
                    report(100, "Upload completed successfully!")
                    return True
            except (RcloneError, OSError, subprocess.SubprocessError) as push_err:
                logger.warning(f"Push could not complete due to network or transfer error: {push_err}")
                report(0, f"Push postponed: {push_err}")
                return False

    def claim_active_witness(self, manifest: Optional[SyncManifest] = None) -> None:
        """Record this device as the active session witness in the cloud manifest."""
        if manifest is None:
            try:
                manifest = self.drive.get_manifest()
            except Exception as e:
                logger.debug(f"Could not fetch manifest before claiming witness: {e}")

        curr_epoch = manifest.epoch if manifest else 1
        self._current_session_epoch = curr_epoch
        try:
            curr_last = manifest.last_device if manifest else ""
            witness_manifest = SyncManifest(
                last_device=curr_last,
                last_sync_utc=manifest.last_sync_utc if manifest else "",
                epoch=curr_epoch,
                active_device=self.config.device_id,
                active_since_utc=datetime.now(timezone.utc).isoformat(),
                antigravity_version=get_antigravity_version(self.config.antigravity_bin_path),
            )
            self.drive.put_manifest(witness_manifest, update_backup=False)
        except Exception as e:
            logger.debug(f"Could not claim active witness: {e}")

    def _run_heartbeat_step(self, session_epoch: Optional[int]) -> bool:
        """Execute one heartbeat cycle. Returns True on success, False if preempted or error occurred."""
        try:
            m = self.drive.get_manifest(force_refresh=True)
            if not m:
                return False
            if m.active_device != self.config.device_id:
                logger.debug(
                    f"Witness active_device is '{m.active_device}', not '{self.config.device_id}'. Stopping heartbeat."
                )
                return False
            if session_epoch is not None and m.epoch != session_epoch:
                logger.warning(
                    f"Manifest epoch changed during session ({m.epoch} != {session_epoch}). Stopping heartbeat."
                )
                return False
            m.active_heartbeat_utc = datetime.now(timezone.utc).isoformat()
            self.drive.put_manifest(m, update_backup=False)
            logger.debug("Cloud witness heartbeat refreshed.")
            return True
        except Exception as hb_err:
            logger.debug(f"Witness heartbeat error: {hb_err}")
            return False

    def _wait_for_app_exit(
        self,
        poll_interval: float = 0.5,
        update_grace_seconds: float = 15.0,
        db_wait_timeout: float = 30.0,
    ) -> None:
        """Wait until all Antigravity processes, auto-updaters, and DB locks have cleared.

        If an auto-updater (e.g. NSIS installer on Windows or Electron quitAndInstall)
        restarts Antigravity after the initial process exits, keep monitoring until the
        restarted Antigravity session also closes completely.
        """
        update_detected = False
        update_idle_since: Optional[float] = None
        db_wait_start: Optional[float] = None

        while True:
            app_alive = is_antigravity_process_running()
            updater_alive = is_antigravity_updater_running()

            if updater_alive:
                if not update_detected:
                    logger.info("Antigravity auto-updater detected; waiting for update and relaunch...")
                    update_detected = True
                update_idle_since = None
                db_wait_start = None
                time.sleep(poll_interval)
                continue

            if app_alive:
                if update_detected:
                    logger.info("Antigravity restarted after update; continuing session monitoring.")
                    update_detected = False
                update_idle_since = None
                db_wait_start = None
                time.sleep(poll_interval)
                continue

            # Neither Antigravity nor updater is currently running
            if not update_detected and was_update_installer_recently_triggered():
                update_detected = True
                update_idle_since = time.monotonic()

            if update_detected:
                if update_idle_since is None:
                    update_idle_since = time.monotonic()
                if (time.monotonic() - update_idle_since) < update_grace_seconds:
                    time.sleep(poll_interval)
                    continue
                logger.info("Auto-updater grace window elapsed with no relaunch; proceeding to push.")
                update_detected = False

            if are_all_dbs_accessible(self.data_dir, timeout=0.5):
                return

            if db_wait_start is None:
                db_wait_start = time.monotonic()
            if (time.monotonic() - db_wait_start) >= db_wait_timeout:
                logger.warning("Timed out waiting for SQLite database locks to release after Antigravity exit.")
                return
            time.sleep(poll_interval)

    def launch_app(
        self,
        extra_args: Optional[list[str]] = None,
        on_launched: Optional[Any] = None,
        enable_heartbeat: bool = True,
    ) -> int:
        """Launch Antigravity executable and wait for it to exit."""
        bin_path_str = self.config.antigravity_bin_path
        if not bin_path_str:
            found = find_antigravity_executable()
            if found:
                bin_path_str = str(found)
                self.config.antigravity_bin_path = bin_path_str

        if not bin_path_str or not Path(bin_path_str).is_file():
            logger.error("Antigravity executable not found. Please set antigravity_bin_path in config.json.")
            print("\n❌ Error: Antigravity executable not found!")
            print("Configure the executable path using: gc-chatsync setup\n")
            return 1

        cmd = [bin_path_str] + (extra_args or [])
        logger.info(f"Starting Antigravity: {bin_path_str}")
        print(f"🚀 Launching Antigravity ({bin_path_str})...")

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        stop_heartbeat = threading.Event()

        def _heartbeat_worker():
            consecutive_errors = 0
            session_epoch = getattr(self, "_current_session_epoch", None)
            while not stop_heartbeat.wait(timeout=120):
                success = self._run_heartbeat_step(session_epoch)
                if success:
                    consecutive_errors = 0
                else:
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        logger.warning("Heartbeat encountered 3 consecutive errors; stopping worker thread.")
                        break

        hb_thread = threading.Thread(target=_heartbeat_worker, daemon=True)

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
            if on_launched and callable(on_launched):
                try:
                    on_launched()
                except Exception as cb_err:
                    logger.debug(f"on_launched callback error: {cb_err}")

            if enable_heartbeat:
                hb_thread.start()
            proc.wait()

            # Wait for all child processes, potential auto-updater relaunches, and DB locks
            self._wait_for_app_exit()

            logger.info("Antigravity closed gracefully.")
            return proc.returncode
        except Exception as e:
            logger.error(f"Failed to launch Antigravity: {e}")
            return 1
        finally:
            stop_heartbeat.set()
            if enable_heartbeat and hb_thread.is_alive():
                hb_thread.join(timeout=5.0)

    def run(self, extra_args: Optional[list[str]] = None) -> int:
        """Full lifecycle: PULL -> LAUNCH -> PUSH with concurrency locking and dirty session recovery."""
        with ProcessLock():
            # If an earlier run crashed before pushing, recover safely (Pull+Merge if cloud advanced, then Push)
            if is_session_dirty():
                logger.warning("Unclean exit detected from previous session. Recovering...")
                print("⚠️ [GC-ChatSync] Unfinished sync detected from previous session. Recovering...")
                try:
                    manifest = self.drive.get_manifest()
                    if manifest and manifest.last_device != self.config.device_id:
                        logger.warning(
                            f"Cloud has newer changes from '{manifest.last_device}' (epoch {manifest.epoch}). "
                            "Merging cloud updates with local changes first..."
                        )
                        print(f"🔄 Merging cloud updates from '{manifest.last_device}' with local changes first...")
                        self.pull(force=True)
                    self.push()
                except DatabaseMergeError as e:
                    logger.critical(f"Aborting dirty recovery due to schema mismatch: {e}")
                    print(f"\n❌ [GC-ChatSync] ABORTING: Database schema incompatibility: {e}\n")
                    return 1
                except RcloneError as e:
                    logger.warning(f"Could not reach Google Drive for recovery ({e}). Continuing.")

            print("🌌 [GC-ChatSync] Step 1/3: Checking & Pulling from Google Drive...")
            pull_ok = False
            try:
                pull_ok = self.pull()
            except DatabaseMergeError as e:
                logger.critical(f"Aborting launch: Database schema incompatibility: {e}")
                print(f"\n❌ [GC-ChatSync] ABORTING: Database schema conflict: {e}")
                print("   To protect your chat history, synchronization has been stopped.")
                print("   Please ensure Antigravity is updated to the same version on all machines.\n")
                return 1
            except (RcloneError, OSError, subprocess.SubprocessError) as e:
                logger.warning(f"Pull could not complete ({e}). Proceeding in local mode.")
                print(f"⚠️ [GC-ChatSync] Offline mode: could not connect to Google Drive ({e}).")
                pull_ok = False
            except Exception as e:
                logger.exception(f"Unexpected error during pull: {e}")
                print(f"\n❌ [GC-ChatSync] ABORTING: Unexpected error during sync: {e}\n")
                return 1

            if not pull_ok:
                mark_session_dirty(self.config.device_id)
                print("🌌 [GC-ChatSync] Step 2/3: Running Antigravity (Offline mode)...")
                exit_code = self.launch_app(extra_args, enable_heartbeat=False)
                print("🌌 [GC-ChatSync] Offline mode: skipping cloud push to protect remote data.")
                print("   Local changes will synchronize on the next online launch.")
                return exit_code

            # Check if another device has an unclosed active session
            manifest = None
            try:
                manifest = self.drive.get_manifest()
            except RcloneError as e:
                logger.debug(f"Could not check manifest for active session: {e}")

            if manifest and manifest.active_device and manifest.active_device != self.config.device_id:
                when_str = (manifest.active_since_utc or "")[:16].replace("T", " ")
                logger.warning(
                    f"Notice: Device '{manifest.active_device}' was marked active since {when_str}. "
                    "It may not have closed cleanly."
                )
                print(f"\n⚠️ [GC-ChatSync] Notice: Device '{manifest.active_device}' was active since {when_str} UTC.")
                print("   If it exited abruptly without pushing, latest changes from that device might not be on Drive.")
                try:
                    ans = input("Do you want to proceed and launch anyway? [Y/n]: ").strip().lower()
                    if ans in ("n", "no"):
                        print("Launch cancelled.")
                        return 0
                except (EOFError, KeyboardInterrupt):
                    return 0

            # Claim active witness in cloud
            self.claim_active_witness(manifest)

            # Mark session dirty before launching the editor
            mark_session_dirty(self.config.device_id)

            print("🌌 [GC-ChatSync] Step 2/3: Running Antigravity...")
            exit_code = self.launch_app(extra_args)

            print("🌌 [GC-ChatSync] Step 3/3: Pushing updates to Google Drive...")
            push_success = self.push()
            if push_success:
                clear_session_dirty()
                print("🌌 [GC-ChatSync] All done!")
                return exit_code
            else:
                logger.warning("Push was postponed or failed. Local session remains dirty.")
                print("⚠️ [GC-ChatSync] Push postponed or incomplete. Local changes are preserved.")
                print("   They will automatically synchronize on the next online launch.")
                return 2 if exit_code == 0 else exit_code
