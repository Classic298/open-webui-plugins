"""
title: Prune
author: classic298
author_url: https://github.com/Classic298
funding_url: https://github.com/Classic298/prune-open-webui
version: 0.12.13
required_open_webui_version: 0.14.0
description: Automatic, throttled database and storage cleanup. Configure retention via Valves (0 = disabled); pruning runs event-driven on one worker only, throttled so a live instance stays responsive.
"""

# Single-file Event function port of https://github.com/Classic298/prune-open-webui.
# Sections below are copied from that repo (prune_models / prune_core /
# prune_operations / standalone_prune) with the import shim replaced by direct
# open_webui imports, plus throttling (_pace), the event-routing layer and the
# session-gated manual admin UI at the bottom. Automatic pruning is configured
# entirely via Valves; the UI (route_prefix, default /prune) is for manual runs.

import asyncio
import threading
from urllib.parse import urlsplit
from pydantic import BaseModel, Field, ValidationError
from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi import HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

# Global throttles, set from the valves on every event dispatch. Deletion sites
# await _pace(), row scans await _scan_pace(), so a pass trickles instead of
# saturating the database or the event loop on a live instance. Manual runs may
# set the run_* overrides for their duration.
_PACE = {
    "rows_per_second": 5000,
    "scan_rows_per_second": 0,
    "run_rows_per_second": None,
    "run_scan_rows_per_second": None,
}

# Cooperative cancellation. The manual UI can cancel the running pass; the flag
# is checked at every throttle point and stage boundary so cancellation lands at
# a batch boundary, never mid-transaction. BaseException (like asyncio's own
# CancelledError) so the engine's broad `except Exception` guards cannot swallow
# it. run_prune clears it at the start of every pass, so it never leaks forward.
_CANCEL = {"active": False, "last_redis_check": 0.0}


class PruneCancelled(BaseException):
    """Raised at a checkpoint when an admin cancels the running pass."""


def _raise_if_cancelled():
    if _CANCEL["active"]:
        raise PruneCancelled()
    # Inside worker threads (vector/storage stages), poll Redis cancel at most once/sec
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        now = time.monotonic()
        if now - _CANCEL["last_redis_check"] >= 1.0:
            _CANCEL["last_redis_check"] = now
            if _redis_cancel_active():
                _CANCEL["active"] = True
                raise PruneCancelled()


async def _check_remote_cancel() -> None:
    now = time.monotonic()
    if now - _CANCEL["last_redis_check"] >= 1.0:
        _CANCEL["last_redis_check"] = now
        if await asyncio.to_thread(_redis_cancel_active):
            _CANCEL["active"] = True
            raise PruneCancelled()


async def _pace(rows: int = 1):
    _raise_if_cancelled()
    await _check_remote_cancel()
    rate = _PACE["run_rows_per_second"]
    if rate is None:
        rate = _PACE["rows_per_second"]
    if rate > 0:
        await asyncio.sleep(min(rows / rate, 30.0))


async def _scan_pace(rows: int = 1):
    # Read-side throttle; at minimum yields the loop so other requests run
    _raise_if_cancelled()
    await _check_remote_cancel()
    rate = _PACE["run_scan_rows_per_second"]
    if rate is None:
        rate = _PACE["scan_rows_per_second"]
    if rate > 0:
        await asyncio.sleep(min(rows / rate, 30.0))
    else:
        await asyncio.sleep(0)


# Live progress of the current pass, read by the manual UI. Plain dict writes
# only, so vector/storage worker threads can update it too.
_PROGRESS = {"active": False}
_PROGRESS_SYNC = {
    "last_write": 0.0,
    "lock": threading.Lock(),
    "io_lock": threading.Lock(),
}


def _schedule_progress_sync(force: bool = False) -> None:
    with _PROGRESS_SYNC["lock"]:
        now = time.monotonic()
        if not force and now - _PROGRESS_SYNC["last_write"] < 1.0:
            return
        _PROGRESS_SYNC["last_write"] = now
    if _STATE.get("redis") is None and _STATE.get("redis_tried"):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _redis_sync_progress()
        return
    task = loop.create_task(asyncio.to_thread(_redis_sync_progress))
    _STATE["tasks"].add(task)
    task.add_done_callback(_STATE["tasks"].discard)


def _prog_begin(mode):
    _PROGRESS.update(
        active=True,
        mode=mode,
        stage="Starting",
        stages_done=0,
        done=0,
        total=None,
        started_at=int(time.time()),
    )
    _schedule_progress_sync(force=True)


def _prog_stage(stage, total=None):
    if not _PROGRESS.get("active"):
        return
    _raise_if_cancelled()  # stage boundary: catches the vector/storage phases
    _PROGRESS.update(
        stage=stage,
        stages_done=_PROGRESS.get("stages_done", 0) + 1,
        done=0,
        total=total,
    )
    _schedule_progress_sync(force=True)


def _prog_tick(n=1, total=None):
    if not _PROGRESS.get("active"):
        return
    _PROGRESS["done"] = _PROGRESS.get("done", 0) + n
    if total is not None:
        _PROGRESS["total"] = total
    _schedule_progress_sync(force=False)


def _prog_end():
    _PROGRESS["active"] = False
    _schedule_progress_sync(force=True)


# ============================================================================
# Models (from prune_models.py)
# ============================================================================

from typing import Optional


class PruneDataForm(BaseModel):
    """
    Configuration form for prune operations.

    This model defines all the parameters that can be configured for a prune
    operation, including age-based deletion, orphaned data cleanup, and
    system optimization settings.
    """

    days: Optional[int] = None
    exempt_archived_chats: bool = True
    exempt_pinned_chats: bool = True
    exempt_chats_in_folders: bool = True
    # Retention policy: delete live, owned, in-use KBs by age (DANGEROUS, opt-in)
    delete_knowledge_bases_older_than_days: Optional[int] = None
    knowledge_bases_age_field: str = "created_at"  # 'created_at' or 'updated_at'
    delete_orphaned_chats: bool = True
    # Shared exemptions: keep orphaned resources that a LIVING principal can
    # still access (live user, group, team, or public/anyone grant).
    exempt_shared_orphaned_knowledge_bases: bool = True
    exempt_shared_orphaned_models: bool = True
    exempt_shared_orphaned_prompts: bool = True
    exempt_shared_orphaned_tools: bool = True
    exempt_shared_orphaned_notes: bool = True
    exempt_shared_orphaned_skills: bool = True
    exempt_shared_orphaned_folders: bool = True
    # Skip files younger than this in orphan sweeps: upload and first
    # reference (message send / KB add) are separate requests.
    orphan_file_grace_hours: int = 24
    delete_orphaned_tools: bool = False
    delete_orphaned_functions: bool = False
    delete_orphaned_prompts: bool = True
    delete_orphaned_knowledge_bases: bool = True
    delete_orphaned_kb_metadata: bool = True
    delete_stale_kb_chunks: bool = True
    delete_orphaned_memories: bool = True
    delete_orphaned_models: bool = True
    delete_orphaned_notes: bool = True
    delete_orphaned_skills: bool = False
    delete_orphaned_folders: bool = True
    delete_orphaned_chat_messages: bool = True
    delete_orphaned_automations: bool = True
    # Channel pruning
    channel_message_max_age_days: Optional[int] = (
        None  # age-based channel message cleanup; opt-in
    )
    exempt_pinned_channel_messages: bool = True
    delete_orphaned_channels: bool = (
        False  # channels owned by deleted users (shared infra — off by default)
    )
    delete_orphaned_channel_messages: bool = (
        True  # messages whose channel no longer exists
    )
    audio_cache_max_age_days: Optional[int] = (
        None  # Changed from 30 to None - must be explicitly enabled
    )
    delete_inactive_users_days: Optional[int] = None
    exempt_admin_users: bool = True
    exempt_pending_users: bool = True
    run_vacuum: bool = False
    dry_run: bool = True


class PrunePreviewResult(BaseModel):
    """
    Preview result showing counts of items that would be deleted.

    This model is returned during dry-run operations to show the user
    exactly what will be deleted without making any changes.
    """

    inactive_users: int = 0
    old_chats: int = 0
    old_knowledge_bases: int = 0
    orphaned_chats: int = 0
    orphaned_files: int = 0
    orphaned_tools: int = 0
    orphaned_functions: int = 0
    orphaned_prompts: int = 0
    orphaned_knowledge_bases: int = 0
    orphaned_models: int = 0
    orphaned_notes: int = 0
    orphaned_skills: int = 0
    orphaned_folders: int = 0
    folder_memories: int = 0
    orphaned_uploads: int = 0
    orphaned_vector_collections: int = 0
    orphaned_kb_metadata: int = 0
    stale_kb_files: int = 0
    orphaned_memories: int = 0
    orphaned_chat_messages: int = 0
    orphaned_automations: int = 0
    orphaned_automation_runs: int = 0
    old_channel_messages: int = 0
    orphaned_channels: int = 0
    orphaned_channel_messages: int = 0
    audio_cache_files: int = 0

    def total_items(self) -> int:
        """Calculate total items that would be deleted."""
        return (
            self.inactive_users
            + self.old_chats
            + self.old_knowledge_bases
            + self.orphaned_chats
            + self.orphaned_files
            + self.orphaned_tools
            + self.orphaned_functions
            + self.orphaned_prompts
            + self.orphaned_knowledge_bases
            + self.orphaned_models
            + self.orphaned_notes
            + self.orphaned_skills
            + self.orphaned_folders
            + self.folder_memories
            + self.orphaned_uploads
            + self.orphaned_vector_collections
            + self.orphaned_kb_metadata
            + self.stale_kb_files
            + self.orphaned_memories
            + self.orphaned_chat_messages
            + self.orphaned_automations
            + self.orphaned_automation_runs
            + self.old_channel_messages
            + self.orphaned_channels
            + self.orphaned_channel_messages
            + self.audio_cache_files
        )

    def get_summary_dict(self) -> dict:
        """Get summary as dictionary for display."""
        return {
            "Users": {
                "Inactive users": self.inactive_users,
            },
            "Chats": {
                "Old chats (age-based)": self.old_chats,
                "Orphaned chats": self.orphaned_chats,
                "Orphaned chat messages": self.orphaned_chat_messages,
            },
            "Automations": {
                "Orphaned automations": self.orphaned_automations,
                "Orphaned automation runs": self.orphaned_automation_runs,
            },
            "Channels": {
                "Old channel messages (age-based)": self.old_channel_messages,
                "Orphaned channels": self.orphaned_channels,
                "Orphaned channel messages": self.orphaned_channel_messages,
            },
            "Files": {
                "Orphaned file records": self.orphaned_files,
                "Orphaned upload files": self.orphaned_uploads,
            },
            "Workspace": {
                "Orphaned tools": self.orphaned_tools,
                "Orphaned functions": self.orphaned_functions,
                "Orphaned prompts": self.orphaned_prompts,
                "Orphaned knowledge bases": self.orphaned_knowledge_bases,
                "Old knowledge bases (age-based)": self.old_knowledge_bases,
                "Orphaned models": self.orphaned_models,
                "Orphaned notes": self.orphaned_notes,
                "Orphaned skills": self.orphaned_skills,
            },
            "Organization": {
                "Orphaned folders": self.orphaned_folders,
                "Memories in deleted folders": self.folder_memories,
            },
            "Storage": {
                "Orphaned vector collections": self.orphaned_vector_collections,
                "Orphaned KB metadata embeddings": self.orphaned_kb_metadata,
                "Files with stale knowledge base embeddings": self.stale_kb_files,
                "Orphaned memories": self.orphaned_memories,
            },
            "Cache": {
                "Old audio cache files": self.audio_cache_files,
            },
        }


# ============================================================================
# Core: lock + vector database cleaners (from prune_core.py)
# ============================================================================

import hashlib
import logging
import json
import uuid
import os
import re
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Generator, Set, Tuple
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor

# Optional database-specific imports
try:
    from sqlalchemy import text, bindparam
except ImportError:
    text = None

try:
    from pymilvus import utility, Collection
except ImportError:
    utility = None
    Collection = None

try:
    from qdrant_client.models import models as qdrant_models
except ImportError:
    qdrant_models = None

log = logging.getLogger(__name__)


class PruneLock:
    """
    Simple file-based locking mechanism to prevent concurrent prune operations.

    This uses a lock file with timestamp to prevent multiple admins from running
    prune simultaneously, which could cause race conditions and data corruption.
    """

    LOCK_FILE = None  # Will be set by init
    LOCK_TIMEOUT = timedelta(hours=2)  # Safety timeout
    _OWNED_OPERATION_ID: Optional[str] = None
    _FILE_IO_LOCK = threading.Lock()

    @classmethod
    def init(cls, cache_dir: Path):
        """Initialize lock file path with cache directory."""
        cls.LOCK_FILE = Path(cache_dir) / ".prune.lock"

    @classmethod
    def acquire(cls) -> bool:
        """
        Try to acquire the lock. Returns True if acquired, False if already locked.

        If lock file exists but is stale (older than timeout), automatically
        removes it and acquires a new lock.
        """
        if cls.LOCK_FILE is None:
            raise RuntimeError(
                "PruneLock not initialized. Call PruneLock.init() first."
            )

        with cls._FILE_IO_LOCK:
            try:
                cls.LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
                operation_id = str(uuid.uuid4())[:8]
                lock_data = {
                    "timestamp": datetime.utcnow().isoformat(),
                    "operation_id": operation_id,
                    "pid": os.getpid(),
                }
                payload = json.dumps(lock_data).encode("utf-8")

                for _ in range(2):
                    try:
                        fd = os.open(
                            str(cls.LOCK_FILE),
                            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                            0o600,
                        )
                        try:
                            os.write(fd, payload)
                        finally:
                            os.close(fd)
                        cls._OWNED_OPERATION_ID = operation_id
                        log.info(f"Acquired prune lock (operation {operation_id})")
                        return True
                    except FileExistsError:
                        try:
                            with open(cls.LOCK_FILE, "r") as f:
                                existing = json.load(f)
                            lock_time = datetime.fromisoformat(existing["timestamp"])
                            existing_op = existing.get("operation_id", "unknown")
                            if datetime.utcnow() - lock_time > cls.LOCK_TIMEOUT:
                                log.warning(
                                    f"Found stale lock from {lock_time} (operation {existing_op}), removing"
                                )
                                cls.LOCK_FILE.unlink(missing_ok=True)
                                continue
                            log.warning(
                                f"Prune operation already in progress (started {lock_time}, operation {existing_op})"
                            )
                            return False
                        except FileNotFoundError:
                            continue
                        except (json.JSONDecodeError, KeyError, ValueError) as e:
                            # A brand-new lock file mid-write may momentarily read empty
                            try:
                                if time.time() - cls.LOCK_FILE.stat().st_mtime < 1.0:
                                    return False
                            except OSError:
                                continue
                            log.warning(f"Found corrupt lock file, removing: {e}")
                            cls.LOCK_FILE.unlink(missing_ok=True)
                            continue
                return False

            except Exception as e:
                log.error(f"Error acquiring prune lock: {e}")
                return False

    @classmethod
    def release(cls) -> None:
        """Release the lock by removing the lock file if still owned by this holder."""
        if cls.LOCK_FILE is None:
            return

        with cls._FILE_IO_LOCK:
            owned_id = cls._OWNED_OPERATION_ID
            cls._OWNED_OPERATION_ID = None
            if owned_id is None:
                return
            try:
                if not cls.LOCK_FILE.exists():
                    return
                try:
                    with open(cls.LOCK_FILE, "r") as f:
                        existing = json.load(f)
                    if existing.get("operation_id") != owned_id:
                        return
                except (FileNotFoundError, json.JSONDecodeError, KeyError, ValueError):
                    return
                cls.LOCK_FILE.unlink(missing_ok=True)
                log.info("Released prune lock")
            except Exception as e:
                log.error(f"Error releasing prune lock: {e}")


UUID_PATTERN = re.compile(
    r"^[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}$"
)
HASH_BASED_COLLECTION_PATTERN = re.compile(r"[0-9a-f]{63}")

# Any UUID-shaped substring. JSON columns are scanned as raw text and the
# matches intersected with the real file ids: a strict superset of the old
# per-field dict walk (id/file_id/fileId/file_ids/fileIds/url/src), an order
# of magnitude cheaper than json-decoding every row, and any overmatch only
# PRESERVES a file, never deletes one.
UUID_ANYWHERE_PATTERN = re.compile(
    r"[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}"
)

# Hash-based collections hold attached web pages; keep those a chat references.
HASH_BASED_COLLECTION_REF_PATTERN = re.compile(
    rf'"collection_name":\s*"({HASH_BASED_COLLECTION_PATTERN.pattern})"'
)


def collect_file_ids_from_text(
    text_val,
    out: Set[str],
    valid_ids: Set[str],
    odd_ids=(),
    *,
    hash_based_collections: Set[str],
    odd_id_pairs: Optional[tuple] = None,
):
    """Collect referenced file ids from a JSON column's raw text."""
    if not text_val:
        return
    if isinstance(text_val, (bytes, bytearray)):
        text_val = text_val.decode("utf-8", "ignore")  # some drivers CAST json to bytes
    elif not isinstance(text_val, str):
        text_val = str(text_val)
    if '"collection_name"' in text_val:
        hash_based_collections.update(
            HASH_BASED_COLLECTION_REF_PATTERN.findall(text_val)
        )
    if valid_ids and len(text_val) >= 36 and "-" in text_val:
        out.update(valid_ids.intersection(UUID_ANYWHERE_PATTERN.findall(text_val)))
    # A non-UUID id with special chars stores escaped in json, raw in jsonb; match
    # both forms. Over-matching only ever preserves a file.
    pairs = (
        odd_id_pairs
        if odd_id_pairs is not None
        else ((odd_id, json.dumps(odd_id)[1:-1]) for odd_id in odd_ids)
    )
    for odd_id, json_escaped_id in pairs:
        if odd_id not in out and (odd_id in text_val or json_escaped_id in text_val):
            out.add(odd_id)


def _collect_file_ids_from_texts(text_values, valid_ids, odd_ids=()):
    """Regex-scan a chunk of JSON column texts and return the referenced file
    ids. Runs in a worker thread (via asyncio.to_thread): the match work is
    CPU-bound and would otherwise starve the request loop on a live instance
    during a manual preview or run."""
    found: Set[str] = set()
    hash_based_collections: Set[str] = set()
    odd_id_pairs = tuple((odd_id, json.dumps(odd_id)[1:-1]) for odd_id in odd_ids)
    for text_val in text_values:
        try:
            collect_file_ids_from_text(
                text_val,
                found,
                valid_ids,
                odd_ids,
                hash_based_collections=hash_based_collections,
                odd_id_pairs=odd_id_pairs,
            )
        except Exception as e:
            log.debug(f"Error scanning row text: {e}")
    return found, hash_based_collections


# Open WebUI stores one metadata embedding per knowledge base (its name +
# description) in this shared collection, used for semantic search across KBs.
# Separate from each KB's own {kb_id} collection that holds file/chunk vectors.
KNOWLEDGE_BASES_COLLECTION = "knowledge-bases"


def _file_ids_from_metadatas(metadatas) -> Set[str]:
    """Collect file_id values from a GetResult-style nested metadata list."""
    file_ids: Set[str] = set()
    for batch in metadatas or []:
        for meta in batch if isinstance(batch, (list, tuple)) else [batch]:
            file_id = meta.get("file_id") if isinstance(meta, dict) else None
            if file_id:
                file_ids.add(str(file_id))
    return file_ids


ActiveIdsLoader = Callable[[], Tuple[Set[str], Set[str], Set[str]]]


class VectorDatabaseCleaner(ABC):
    """
    Abstract base class for vector database cleanup operations.

    This interface defines the contract that all vector database implementations
    must follow. Community contributors can implement support for new vector
    databases by extending this class.

    Supported operations:
    - Count orphaned collections (for dry-run preview)
    - Cleanup orphaned collections (actual deletion)
    - Delete individual collections by name
    """

    @abstractmethod
    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """
        Count how many orphaned vector collections would be deleted.

        Args:
            active_file_ids: Set of file IDs that are still referenced
            active_kb_ids: Set of knowledge base IDs that are still active
            active_user_ids: Set of user IDs that are still active (optional, for multitenancy)

        Returns:
            Number of orphaned collections that would be deleted
        """
        pass

    @abstractmethod
    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """
        Actually delete orphaned vector collections.

        Args:
            load_active_ids: Reads the active (file, KB, user) ids; call it only after listing the store

        Returns:
            Tuple of (deleted_count, error_message)
            - deleted_count: Number of collections that were deleted
            - error_message: None on success, error description on failure
        """
        pass

    @abstractmethod
    def delete_collection(self, collection_name: str) -> bool:
        """
        Delete a specific vector collection by name.

        Args:
            collection_name: Name of the collection to delete

        Returns:
            True if deletion was successful, False otherwise
        """
        pass

    # ── Knowledge base metadata embeddings (shared 'knowledge-bases' collection) ──
    #
    # These default implementations work for any backend whose client follows
    # Open WebUI's unified VectorDBBase interface (get/delete/has_collection),
    # so individual cleaners do not need to override them. Backends without a
    # client (e.g. NoOp) fall through to a safe no-op via getattr.

    def _kb_metadata_ids(self) -> Optional[Set[str]]:
        """Return the KB ids present in the shared metadata collection.

        Returns None when the collection or client is unavailable (so callers
        can distinguish "nothing to do" from "empty"). Reads only the ids —
        the same id-extraction as any other collection — so backends that
        override _collection_point_ids for an ids-only fetch (e.g. PGVector)
        avoid dragging every KB's text and vector over the wire. Best-effort.
        """
        return self._collection_point_ids(KNOWLEDGE_BASES_COLLECTION)

    def delete_kb_metadata(self, kb_ids) -> int:
        """Remove specific KB ids from the shared metadata collection.

        Mirrors Open WebUI's remove_knowledge_base_metadata_embedding. Used when
        a KB is deleted (by age or as orphaned) so no ghost remains in KB search.
        Best-effort; returns the number of ids requested for deletion.
        """
        client = getattr(self, "vector_db_client", None)
        ids = [str(i) for i in (kb_ids or []) if i]
        if client is None or not ids:
            return 0
        try:
            if not client.has_collection(KNOWLEDGE_BASES_COLLECTION):
                return 0
            client.delete(collection_name=KNOWLEDGE_BASES_COLLECTION, ids=ids)
            return len(ids)
        except Exception as e:
            log.debug(f"Failed to delete KB metadata embeddings: {e}")
            return 0

    def count_orphaned_kb_metadata(self, active_kb_ids: Set[str]) -> int:
        """Count KB metadata entries whose knowledge base no longer exists."""
        present = self._kb_metadata_ids()
        if not present:
            return 0
        return sum(1 for kb_id in present if kb_id not in active_kb_ids)

    def cleanup_orphaned_kb_metadata(
        self, load_active_kb_ids: Callable[[], Set[str]]
    ) -> int:
        """Delete KB metadata entries whose knowledge base no longer exists."""
        present = self._kb_metadata_ids()
        if not present:
            return 0
        active_kb_ids = load_active_kb_ids()
        orphaned = [kb_id for kb_id in present if kb_id not in active_kb_ids]
        if not orphaned:
            return 0
        deleted = self.delete_kb_metadata(orphaned)
        if deleted:
            log.info(f"Deleted {deleted} orphaned knowledge base metadata embeddings")
        return deleted

    # ── Stale file embeddings inside live knowledge base collections ──
    # A file removed from a KB whose chunks were left behind keeps being cited.
    def _collection_file_ids(self, collection_name: str) -> Set[str]:
        """Return the file ids referenced by a collection's chunk metadata."""
        client = getattr(self, "vector_db_client", None)
        if client is None:
            return set()
        try:
            if not client.has_collection(collection_name):
                return set()
            result = client.get(collection_name)
        except Exception as e:
            log.debug(f"Could not read collection {collection_name}: {e}")
            return set()
        return _file_ids_from_metadatas(getattr(result, "metadatas", None))

    def _existing_collections(self) -> Optional[Set[str]]:
        """Cached set of existing logical collection names, or None when unknown."""
        return getattr(self, "_known_collections", None)

    def present_kb_file_ids(self, kb_ids) -> dict:
        """Return {kb_id: file ids found in that KB's collection}, probed like the memory collections."""
        kb_list = list(kb_ids)
        existing = self._existing_collections()
        present = {}
        to_probe = []
        for kb_id in kb_list:
            if existing is not None and kb_id not in existing:
                _prog_tick()
                present[kb_id] = set()
            else:
                to_probe.append(kb_id)
        if not to_probe:
            return present
        workers = max(1, min(self._MEMORY_PROBE_WORKERS, len(to_probe)))
        if workers == 1:
            for kb_id in to_probe:
                _raise_if_cancelled()
                _prog_tick()
                present[kb_id] = self._collection_file_ids(kb_id)
            return present
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for kb_id, file_ids in zip(
                to_probe, pool.map(self._collection_file_ids, to_probe)
            ):
                _raise_if_cancelled()
                _prog_tick()
                present[kb_id] = file_ids
        return present

    def delete_kb_file_chunks(self, kb_file_ids: dict) -> int:
        """Delete the chunks of the given {kb_id: file ids}; returns the (KB, file) pairs deleted."""
        client = getattr(self, "vector_db_client", None)
        if client is None:
            return 0
        deleted = 0
        for kb_id, file_ids in kb_file_ids.items():
            for file_id in file_ids:
                _raise_if_cancelled()
                _prog_tick()
                try:
                    client.delete(collection_name=kb_id, filter={"file_id": file_id})
                    deleted += 1
                except Exception as e:
                    log.debug(
                        f"Failed to delete stale chunks of {file_id} in {kb_id}: {e}"
                    )
        return deleted

    # ── Memories (per-user 'user-memory-{uid}' collections) ──
    #
    # Open WebUI stores one vector point per memory, keyed by memory.id. When a
    # user deletes an individual memory the point can be left behind, so these
    # methods reconcile each active user's memory collection against the memory
    # ids still in the database. Generic over the unified client; NoOp-safe.

    def _collection_point_ids(self, collection_name: str) -> Optional[Set[str]]:
        """Return the point ids present in a collection, or None if unavailable."""
        client = getattr(self, "vector_db_client", None)
        if client is None:
            return None
        try:
            if not client.has_collection(collection_name):
                return None
            result = client.get(collection_name)
        except Exception as e:
            log.debug(f"Could not read collection {collection_name}: {e}")
            return None

        ids: Set[str] = set()
        raw = getattr(result, "ids", None) if result is not None else None
        for entry in raw or []:
            if isinstance(entry, (list, tuple)):
                ids.update(str(i) for i in entry if i)
            elif entry:
                ids.add(str(entry))
        return ids

    # How many per-user memory collections to probe concurrently when no bulk
    # path exists. Each probe is an independent, blocking round trip to the
    # vector store, so a small thread pool collapses N sequential network waits
    # into roughly N/pool_size — this is what makes "Reconciling memory
    # embeddings" crawl at one user per round trip on large installs. Backends
    # whose client is not safe to call from multiple threads (e.g. PGVector's
    # shared SQLAlchemy session) set this to 1 to stay sequential.
    _MEMORY_PROBE_WORKERS = 8

    def _present_memory_ids_by_user(self, uids: "list") -> Optional[dict]:
        """Bulk-fetch {uid: {present point id, ...}} for user memory collections.

        Returns None when the backend has no bulk path, signalling the caller to
        probe each collection individually. Backends that can enumerate every
        memory point in a single query (e.g. PGVector) override this to avoid
        the per-user round trips that make reconciliation crawl. The point ids
        returned MUST be in the same id space as the generic client's get()
        (i.e. the resource ids the database rows are keyed by), so counts and
        deletions stay correct.
        """
        return None

    def _iter_present_memory_ids(
        self, uids, tick: bool = True
    ) -> Generator[Tuple[str, Set[str]], None, None]:
        """Yield (uid, present_point_ids) for each user's memory collection.

        Uses the backend bulk path when available; otherwise fans the
        independent per-user probes out across a small thread pool so one slow
        round trip does not stall the rest. Progress is ticked once per user
        (from the consuming thread) unless ``tick`` is False.
        """
        uid_list = [str(u) for u in uids]
        if not uid_list:
            return

        bulk = self._present_memory_ids_by_user(uid_list)
        if bulk is not None:
            for uid in uid_list:
                _raise_if_cancelled()
                if tick:
                    _prog_tick()
                yield uid, (bulk.get(uid) or set())
            return

        existing = self._existing_collections()
        to_probe = []
        for uid in uid_list:
            if existing is not None and f"user-memory-{uid}" not in existing:
                if tick:
                    _prog_tick()
                yield uid, set()
            else:
                to_probe.append(uid)
        if not to_probe:
            return

        def _probe(uid: str) -> Tuple[str, Set[str]]:
            return uid, (self._collection_point_ids(f"user-memory-{uid}") or set())

        workers = max(1, min(self._MEMORY_PROBE_WORKERS, len(to_probe)))
        if workers == 1:
            for uid in to_probe:
                _raise_if_cancelled()
                if tick:
                    _prog_tick()
                yield _probe(uid)
            return

        # ThreadPoolExecutor.map preserves input order and yields each result as
        # it becomes ready, so progress advances smoothly while many probes run
        # concurrently underneath.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for uid, present in pool.map(_probe, to_probe):
                _raise_if_cancelled()
                if tick:
                    _prog_tick()
                yield uid, present

    def count_orphaned_memories(self, valid_ids_by_user: dict) -> int:
        """Count memories whose database row no longer exists, per active user."""
        valid_ids_by_user = valid_ids_by_user or {}
        total = 0
        for uid, present in self._iter_present_memory_ids(valid_ids_by_user.keys()):
            if not present:
                continue
            valid = valid_ids_by_user.get(uid) or set()
            total += sum(1 for pid in present if pid not in valid)
        return total

    def cleanup_orphaned_memories(
        self,
        user_ids: Set[str],
        load_memory_ids: Callable[[Set[str]], dict[str, Set[str]]],
    ) -> int:
        """Delete memories whose database row no longer exists, per active user."""
        client = getattr(self, "vector_db_client", None)
        if client is None:
            return 0
        non_empty = [
            (uid, present)
            for uid, present in self._iter_present_memory_ids(user_ids)
            if present
        ]
        if not non_empty:
            return 0
        # Bulk-load all valid memory IDs in one DB query after the vector snapshot
        valid_by_user = load_memory_ids({uid for uid, _ in non_empty})
        deleted = 0
        for uid, present in non_empty:
            _raise_if_cancelled()
            valid = valid_by_user.get(uid) or set()
            orphans = [pid for pid in present if pid not in valid]
            if not orphans:
                continue
            collection = f"user-memory-{uid}"
            try:
                client.delete(collection_name=collection, ids=orphans)
                deleted += len(orphans)
            except Exception as e:
                log.debug(f"Failed to delete orphaned memories for {uid}: {e}")
        if deleted:
            log.info(f"Deleted {deleted} orphaned memories")
        return deleted

    def delete_memories(self, uid: str, memory_ids: list[str]) -> None:
        """Remove specific memories from one user's memory collection."""
        client = getattr(self, "vector_db_client", None)
        if client is None:
            return
        try:
            client.delete(collection_name=f"user-memory-{uid}", ids=memory_ids)
        except Exception as e:
            log.debug(f"Failed to delete memories for {uid}: {e}")


class ChromaDatabaseCleaner(VectorDatabaseCleaner):
    """
    ChromaDB-specific implementation of vector database cleanup.

    Handles ChromaDB's specific storage structure including:
    - SQLite metadata database (chroma.sqlite3)
    - Physical vector storage directories
    - Collection name to UUID mapping
    - Segment-based storage architecture
    """

    def __init__(self, vector_db_client, cache_dir: Path):
        """Initialize ChromaDB cleaner with paths."""
        self.vector_db_client = vector_db_client
        self.vector_dir = Path(cache_dir).parent / "vector_db"
        self.chroma_db_path = self.vector_dir / "chroma.sqlite3"
        # Folders of collections this cleaner deleted; the client leaves them on disk
        self.deleted_segment_dirs: Set[str] = set()
        self._segment_dirs_by_name: Optional[dict[str, Set[str]]] = None

    def _collection_point_ids(self, collection_name: str) -> Optional[Set[str]]:
        """IDs-only paginated fetch; avoids loading documents and metadatas."""
        try:
            collection = self.vector_db_client.client.get_collection(
                name=collection_name, embedding_function=None
            )
            ids: Set[str] = set()
            offset = 0
            page_size = 10000
            while True:
                _raise_if_cancelled()
                batch = collection.get(include=[], limit=page_size, offset=offset)
                raw = (batch or {}).get("ids") or []
                if not raw:
                    break
                ids.update(str(i) for i in raw if i)
                if len(raw) < page_size:
                    break
                offset += page_size
            return ids
        except PruneCancelled:
            raise
        except Exception as e:
            if "does not exist" in str(e).lower() or "not found" in str(e).lower():
                return None
            log.debug(f"ChromaDB id fetch failed for {collection_name}: {e}")
            return super()._collection_point_ids(collection_name)

    def _collection_file_ids(self, collection_name: str) -> Set[str]:
        """Metadata-only paginated fetch; avoids loading documents and SQLite bind limits."""
        try:
            collection = self.vector_db_client.client.get_collection(
                name=collection_name, embedding_function=None
            )
            file_ids: Set[str] = set()
            offset = 0
            page_size = 10000
            while True:
                _raise_if_cancelled()
                batch = collection.get(
                    include=["metadatas"], limit=page_size, offset=offset
                )
                metas = (batch or {}).get("metadatas") or []
                if not metas:
                    break
                file_ids.update(_file_ids_from_metadatas([metas]))
                if len(metas) < page_size:
                    break
                offset += page_size
            return file_ids
        except PruneCancelled:
            raise
        except Exception as e:
            if "does not exist" in str(e).lower() or "not found" in str(e).lower():
                return set()
            log.debug(f"ChromaDB metadata fetch failed for {collection_name}: {e}")
            return super()._collection_file_ids(collection_name)

    def delete_kb_file_chunks(self, kb_file_ids: dict) -> int:
        """Batch stale-file chunk deletes per KB via Chroma $in filter."""
        client = getattr(self, "vector_db_client", None)
        if client is None:
            return 0
        deleted = 0
        for kb_id, file_ids in kb_file_ids.items():
            file_list = list(file_ids)
            if not file_list:
                continue
            batch_start = 0
            try:
                collection = client.client.get_collection(
                    name=kb_id, embedding_function=None
                )
                for batch_start in range(0, len(file_list), 500):
                    _raise_if_cancelled()
                    batch = file_list[batch_start : batch_start + 500]
                    collection.delete(where={"file_id": {"$in": batch}})
                    deleted += len(batch)
                    _prog_tick(len(batch))
            except PruneCancelled:
                raise
            except Exception:
                deleted += super().delete_kb_file_chunks(
                    {kb_id: file_list[batch_start:]}
                )
        return deleted

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """Count orphaned ChromaDB collections for preview."""
        if not self.chroma_db_path.exists():
            return 0

        expected_collections = self._build_expected_collections(
            active_file_ids, active_kb_ids, active_user_ids
        )
        uuid_to_collection = self._get_collection_mappings()
        if uuid_to_collection is None:
            return 0

        count = 0
        try:
            for collection_dir in self.vector_dir.iterdir():
                if not collection_dir.is_dir() or collection_dir.name.startswith("."):
                    continue

                dir_uuid = collection_dir.name
                collection_name = uuid_to_collection.get(dir_uuid)

                if (
                    collection_name is None
                    or collection_name not in expected_collections
                ):
                    count += 1
        except Exception as e:
            log.debug(f"Error counting orphaned ChromaDB collections: {e}")

        return count

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """Actually delete orphaned ChromaDB collections and database records."""
        if not self.chroma_db_path.exists():
            return (0, None)

        try:
            # List before reading active ids: later additions are never candidates
            collection_dirs = [
                path
                for path in self.vector_dir.iterdir()
                if path.is_dir() and not path.name.startswith(".")
            ]
            uuid_to_collection = self._get_collection_mappings()
            if uuid_to_collection is None:
                return (0, "ChromaDB cleanup failed: could not read ChromaDB metadata")
            expected_collections = self._build_expected_collections(*load_active_ids())
        except Exception as e:
            error_msg = f"ChromaDB cleanup failed: {e}"
            log.error(error_msg)
            return (0, error_msg)

        deleted_count = 0
        errors = []

        # Delete mapped orphans through the client first: Chroma releases its
        # segment handles, so the folder it leaves can be removed below; plain
        # rmtree fails on Windows (an open data_level0.bin locks the directory).
        client = getattr(self, "vector_db_client", None)
        if client is not None:
            for dir_uuid, collection_name in list(uuid_to_collection.items()):
                if collection_name in expected_collections:
                    continue
                try:
                    client.delete_collection(collection_name=collection_name)
                    deleted_count += 1
                    _prog_tick()
                    self.deleted_segment_dirs.add(dir_uuid)
                    log.info(f"Deleted orphaned ChromaDB collection: {collection_name}")
                except Exception as e:
                    # Fall through to the directory sweep below
                    log.debug(f"Client delete failed for {collection_name}: {e}")

        # Then clean up orphaned database records
        try:
            self._cleanup_orphaned_database_records()
        except Exception as e:
            error_msg = f"ChromaDB database cleanup failed: {e}"
            log.error(error_msg)
            errors.append(error_msg)

        # Finally sweep leftover physical directories (strays with no mapping)
        def rmtree_or_defer(path, label):
            try:
                shutil.rmtree(path)
                log.info(f"Deleted orphaned ChromaDB directory: {label}")
                return 1
            except OSError as e:
                if isinstance(e, PermissionError) or getattr(e, "winerror", None) == 32:
                    # Windows: the running server still holds the mmap; the
                    # mapping is gone, a sweep after the next restart reclaims it
                    log.info(
                        f"Deferred locked ChromaDB directory {label} (reclaimed after restart)"
                    )
                else:
                    errors.append(f"Failed to delete directory {label}: {e}")
                    log.error(errors[-1])
                return 0

        try:
            for collection_dir in collection_dirs:
                if not collection_dir.is_dir():
                    continue

                _prog_tick()
                dir_uuid = collection_dir.name
                collection_name = uuid_to_collection.get(dir_uuid)

                # Delete if no corresponding collection name or collection is not expected
                if dir_uuid in self.deleted_segment_dirs:
                    rmtree_or_defer(collection_dir, f"(deleted collection) {dir_uuid}")
                elif collection_name is None:
                    deleted_count += rmtree_or_defer(
                        collection_dir, f"(no mapping) {dir_uuid}"
                    )
                elif collection_name not in expected_collections:
                    deleted_count += rmtree_or_defer(
                        collection_dir, f"{collection_name} ({dir_uuid})"
                    )
                else:
                    log.debug(
                        f"Keeping expected collection: {collection_name} ({dir_uuid})"
                    )

        except Exception as e:
            error_msg = f"ChromaDB directory cleanup failed: {e}"
            log.error(error_msg)
            errors.append(error_msg)

        if deleted_count > 0:
            log.info(f"Deleted {deleted_count} orphaned ChromaDB collections")

        # Return error if any critical failures occurred
        if errors:
            return (deleted_count, "; ".join(errors))
        return (deleted_count, None)

    def delete_collection(self, collection_name: str) -> bool:
        """Delete a specific ChromaDB collection by name."""
        try:
            # Attempt to delete via ChromaDB client first
            try:
                segment_dirs = self._segment_dirs(collection_name)
                self.vector_db_client.delete_collection(collection_name=collection_name)
                self.deleted_segment_dirs.update(segment_dirs)
                log.debug(f"Deleted ChromaDB collection via client: {collection_name}")
            except Exception as e:
                log.debug(
                    f"Collection {collection_name} may not exist in ChromaDB: {e}"
                )

            # Also clean up physical directory if it exists
            # Note: ChromaDB uses UUID directories, so we'd need to map collection name to UUID
            # For now, let the cleanup_orphaned_collections method handle physical cleanup
            return True

        except Exception as e:
            log.error(f"Error deleting ChromaDB collection {collection_name}: {e}")
            return False

    def _build_expected_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> Set[str]:
        """Build set of collection names that should exist."""
        expected_collections = set()

        # File collections use "file-{id}" pattern
        for file_id in active_file_ids:
            expected_collections.add(f"file-{file_id}")

        # Knowledge base collections use the KB ID directly
        for kb_id in active_kb_ids:
            expected_collections.add(kb_id)

        # Preserve active users' memory collections (user-memory-{id}); only a
        # deleted user's memory collection should be treated as orphaned.
        for user_id in active_user_ids or set():
            expected_collections.add(f"user-memory-{user_id}")

        # Shared KB-metadata collection is pruned per-entry, never wholesale.
        expected_collections.add(KNOWLEDGE_BASES_COLLECTION)

        return expected_collections

    def _segment_dirs(self, collection_name: str) -> Set[str]:
        """Folder names of one collection's vector segments."""
        if not self.chroma_db_path.exists():
            return set()
        if self._segment_dirs_by_name is None:
            # Read once per run; a collection created later is swept as unmapped
            mappings = self._get_collection_mappings()
            if not mappings:
                return set()  # a failed read is retried on the next call
            self._segment_dirs_by_name = {}
            for dir_uuid, name in mappings.items():
                self._segment_dirs_by_name.setdefault(name, set()).add(dir_uuid)
        return self._segment_dirs_by_name.get(collection_name, set())

    def _get_collection_mappings(self) -> Optional[dict]:
        """Get mapping from ChromaDB directory UUID to collection name."""
        uuid_to_collection = {}

        try:
            with sqlite3.connect(str(self.chroma_db_path)) as conn:
                # First, get collection ID to name mapping
                collection_id_to_name = {}
                cursor = conn.execute("SELECT id, name FROM collections")
                for collection_id, collection_name in cursor.fetchall():
                    collection_id_to_name[collection_id] = collection_name
                self._known_collections = set(collection_id_to_name.values())

                # Then, get segment ID to collection mapping (segments are the directory UUIDs)
                cursor = conn.execute(
                    "SELECT id, collection FROM segments WHERE scope = 'VECTOR'"
                )
                for segment_id, collection_id in cursor.fetchall():
                    if collection_id in collection_id_to_name:
                        collection_name = collection_id_to_name[collection_id]
                        uuid_to_collection[segment_id] = collection_name

            log.debug(f"Found {len(uuid_to_collection)} ChromaDB vector segments")

        except Exception as e:
            log.error(f"Error reading ChromaDB metadata: {e}")
            return None

        return uuid_to_collection

    def _cleanup_orphaned_database_records(self) -> int:
        """
        Clean up orphaned database records that ChromaDB's delete_collection() method leaves behind.

        This is the key fix for the file size issue - ChromaDB doesn't properly cascade
        deletions, leaving orphaned embeddings, metadata, and FTS data that prevent
        VACUUM from reclaiming space.

        Returns:
            Number of orphaned records cleaned up
        """
        cleaned_records = 0

        try:
            with sqlite3.connect(str(self.chroma_db_path)) as conn:
                conn.execute("DROP TABLE IF EXISTS _orphaned_emb_ids")
                conn.execute("""
                    CREATE TEMP TABLE _orphaned_emb_ids AS
                    SELECT id FROM embeddings
                    WHERE segment_id NOT IN (SELECT id FROM segments)
                """)
                orphaned_embeddings = conn.execute(
                    "SELECT COUNT(*) FROM _orphaned_emb_ids"
                ).fetchone()[0]

                if orphaned_embeddings == 0:
                    conn.execute("DROP TABLE IF EXISTS _orphaned_emb_ids")
                    log.debug("No orphaned ChromaDB embeddings found")
                    return 0

                log.info(
                    f"Cleaning up {orphaned_embeddings} orphaned ChromaDB embeddings and related data"
                )

                # Full-text rows are keyed by embedding id
                cursor = conn.execute("""
                    DELETE FROM embedding_fulltext_search
                    WHERE rowid IN (SELECT id FROM _orphaned_emb_ids)
                """)
                fts_deleted = cursor.rowcount
                cleaned_records += fts_deleted

                # Delete orphaned embedding_metadata (child records)
                cursor = conn.execute("""
                    DELETE FROM embedding_metadata
                    WHERE id IN (SELECT id FROM _orphaned_emb_ids)
                """)
                metadata_deleted = cursor.rowcount
                cleaned_records += metadata_deleted

                # Delete orphaned embeddings
                cursor = conn.execute("""
                    DELETE FROM embeddings
                    WHERE id IN (SELECT id FROM _orphaned_emb_ids)
                """)
                embeddings_deleted = cursor.rowcount
                cleaned_records += embeddings_deleted
                conn.execute("DROP TABLE IF EXISTS _orphaned_emb_ids")

                # Clean up orphaned collection and segment metadata
                cursor = conn.execute("""
                    DELETE FROM collection_metadata
                    WHERE collection_id NOT IN (SELECT id FROM collections)
                """)
                collection_meta_deleted = cursor.rowcount
                cleaned_records += collection_meta_deleted

                cursor = conn.execute("""
                    DELETE FROM segment_metadata
                    WHERE segment_id NOT IN (SELECT id FROM segments)
                """)
                segment_meta_deleted = cursor.rowcount
                cleaned_records += segment_meta_deleted

                # Clean up orphaned max_seq_id records
                cursor = conn.execute("""
                    DELETE FROM max_seq_id
                    WHERE segment_id NOT IN (SELECT id FROM segments)
                """)
                seq_id_deleted = cursor.rowcount
                cleaned_records += seq_id_deleted

                # Force FTS index rebuild - this is crucial for VACUUM to work properly
                conn.execute(
                    "INSERT INTO embedding_fulltext_search(embedding_fulltext_search) VALUES('rebuild')"
                )

                # Commit changes
                conn.commit()

                log.info(
                    f"ChromaDB cleanup: {embeddings_deleted} embeddings, {metadata_deleted} metadata, "
                    f"{fts_deleted} full-text entries, "
                    f"{collection_meta_deleted} collection metadata, {segment_meta_deleted} segment metadata, "
                    f"{seq_id_deleted} sequence IDs"
                )

                # Log database size before VACUUM for diagnostic purposes
                db_size_mb = self.chroma_db_path.stat().st_size / (1024 * 1024)
                log.info(
                    f"ChromaDB size after cleanup, before VACUUM: {db_size_mb:.1f}MB (VACUUM needed to reclaim space)"
                )

        except Exception as e:
            log.error(f"Error cleaning orphaned ChromaDB database records: {e}")
            raise

        return cleaned_records


class RemoteChromaDatabaseCleaner(ChromaDatabaseCleaner):
    """ChromaDB on a Chroma server (CHROMA_HTTP_HOST), cleaned through its API."""

    def _segment_dirs(self, collection_name: str) -> Set[str]:
        return set()  # the server keeps its own folders

    def _orphaned_collection_names(
        self, load_active_ids: ActiveIdsLoader
    ) -> Optional[list[str]]:
        """Orphans among Open WebUI-named collections; None if listing failed."""
        try:
            collections = self.vector_db_client.client.list_collections()
        except Exception as e:
            log.error(f"ChromaDB collection listing failed: {e}")
            return None
        expected_collections = self._build_expected_collections(*load_active_ids())
        return [
            collection.name
            for collection in collections
            if collection.name not in expected_collections
            and (
                collection.name.startswith(("file-", "user-memory-", "web-search-"))
                or UUID_PATTERN.match(collection.name)
                or HASH_BASED_COLLECTION_PATTERN.fullmatch(collection.name)
            )
        ]

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """Count orphaned collections on the Chroma server for preview."""
        orphaned_collections = self._orphaned_collection_names(
            lambda: (active_file_ids, active_kb_ids, active_user_ids)
        )
        return len(orphaned_collections or [])

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """Delete orphaned collections through the Chroma server."""
        try:
            orphaned_collections = self._orphaned_collection_names(load_active_ids)
        except Exception as e:
            error_msg = f"ChromaDB cleanup failed: {e}"
            log.error(error_msg)
            return (0, error_msg)
        if orphaned_collections is None:
            return (0, "ChromaDB collection listing failed")

        deleted_count = 0
        errors = []
        for collection_name in orphaned_collections:
            _prog_tick()
            try:
                self.vector_db_client.delete_collection(collection_name=collection_name)
                deleted_count += 1
                log.info(f"Deleted orphaned ChromaDB collection: {collection_name}")
            except Exception as e:
                errors.append(f"Failed to delete collection {collection_name}: {e}")
                log.error(errors[-1])

        if errors:
            return (deleted_count, "; ".join(errors))
        return (deleted_count, None)


class PGVectorDatabaseCleaner(VectorDatabaseCleaner):
    """
    PGVector database cleanup implementation.

    Leverages the existing PGVector client's delete() method for simple,
    reliable collection cleanup while maintaining comprehensive error handling
    and safety features.
    """

    # PGVector shares one SQLAlchemy session; never probe it from worker
    # threads. The bulk override below removes the need for per-user probes
    # entirely, but this keeps the fallback path (if the bulk query fails)
    # sequential and session-safe.
    _MEMORY_PROBE_WORKERS = 1

    def __init__(self, vector_db_client):
        """Initialize PGVector cleaner with client."""
        self.vector_db_client = vector_db_client
        # Validate that we can access the PGVector client
        try:
            if hasattr(vector_db_client, "session") and vector_db_client.session:
                self.session = vector_db_client.session
                log.debug("PGVector cleaner initialized successfully")
            else:
                raise Exception("PGVector client session not available")
        except Exception as e:
            log.error(f"Failed to initialize PGVector client for cleanup: {e}")
            self.session = None

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """Count orphaned PGVector collections for preview."""
        if not self.session:
            log.warning(
                "PGVector session not available for counting orphaned collections"
            )
            return 0

        try:
            orphaned_collections = self._get_orphaned_collections(
                lambda: (active_file_ids, active_kb_ids, active_user_ids)
            )
            self.session.rollback()  # Read-only transaction
            return len(orphaned_collections)

        except Exception as e:
            if self.session:
                self.session.rollback()
            log.error(f"Error counting orphaned PGVector collections: {e}")
            return 0

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """
        Delete orphaned PGVector collections using the existing client's delete method.

        This is the "super easy" approach suggested by @recrudesce - just use the
        existing PGVector client's delete() method for each orphaned collection.
        """
        if not self.session:
            error_msg = "PGVector session not available for cleanup"
            log.warning(error_msg)
            return (0, error_msg)

        try:
            orphaned_collections = self._get_orphaned_collections(load_active_ids)

            deleted_count = 0
            if orphaned_collections:
                log.info(
                    f"Deleting {len(orphaned_collections)} orphaned PGVector collections"
                )
                orphaned_list = list(orphaned_collections)
                for i in range(0, len(orphaned_list), 500):
                    _raise_if_cancelled()
                    batch = orphaned_list[i : i + 500]
                    try:
                        self.session.execute(
                            text(
                                "DELETE FROM document_chunk WHERE collection_name IN :cols"
                            ).bindparams(bindparam("cols", expanding=True)),
                            {"cols": batch},
                        )
                        self.session.commit()
                        deleted_count += len(batch)
                    except Exception as e:
                        self.session.rollback()
                        log.warning(
                            f"Batch PGVector collection delete failed, falling back per collection: {e}"
                        )
                        for collection_name in batch:
                            try:
                                self.vector_db_client.delete(collection_name)
                                deleted_count += 1
                            except Exception as inner_e:
                                log.error(
                                    f"Failed to delete PGVector collection '{collection_name}': {inner_e}"
                                )
            else:
                log.debug("No orphaned PGVector collections found")

            # CRITICAL: Clean up orphaned chunks within active KB collections
            # Runs even when orphaned_collections is empty.
            orphaned_chunks_deleted = 0
            try:
                if self.session:
                    log.debug("Cleaning orphaned chunks from active KB collections")
                    # Index-only eligible scan on idx_document_chunk_file_id (collection_name, vmetadata->>'file_id')
                    pair_rows = self.session.execute(text("""
                        SELECT DISTINCT collection_name, vmetadata->>'file_id' AS file_id
                        FROM document_chunk
                        WHERE vmetadata->>'file_id' IS NOT NULL
                    """)).fetchall()
                    self.session.rollback()
                    # Reread after listing the chunks: a file embedded since keeps them
                    active_file_ids, _, _ = load_active_ids()

                    orphans_by_collection: dict[str, list[str]] = {}
                    for col_name, file_id in pair_rows:
                        if file_id and str(file_id) not in active_file_ids:
                            orphans_by_collection.setdefault(col_name, []).append(
                                str(file_id)
                            )

                    if orphans_by_collection:
                        for col_name, file_ids in orphans_by_collection.items():
                            for i in range(0, len(file_ids), 500):
                                _raise_if_cancelled()
                                batch = file_ids[i : i + 500]
                                result = self.session.execute(
                                    text("""
                                        DELETE FROM document_chunk
                                        WHERE collection_name = :col_name
                                          AND vmetadata->>'file_id' IN :file_ids
                                    """).bindparams(
                                        bindparam("file_ids", expanding=True)
                                    ),
                                    {"col_name": col_name, "file_ids": batch},
                                )
                                self.session.commit()
                                orphaned_chunks_deleted += result.rowcount
                    if orphaned_chunks_deleted > 0:
                        log.info(
                            f"Deleted {orphaned_chunks_deleted} orphaned chunks from active collections"
                        )
            except PruneCancelled:
                if self.session:
                    self.session.rollback()
                raise
            except Exception as e:
                log.error(f"Failed to clean orphaned chunks: {e}")
                if self.session:
                    self.session.rollback()

            total_deleted = deleted_count + orphaned_chunks_deleted
            if total_deleted > 0:
                log.info(
                    f"Successfully deleted {deleted_count} orphaned collections and {orphaned_chunks_deleted} orphaned chunks"
                )

            return (deleted_count, None)

        except Exception as e:
            if self.session:
                self.session.rollback()
            error_msg = f"PGVector cleanup failed: {e}"
            log.error(error_msg)
            return (0, error_msg)

    def delete_collection(self, collection_name: str) -> bool:
        """
        Delete a specific PGVector collection using the existing client method.

        Super simple - just call the existing delete method!
        """
        try:
            # @recrudesce's "super easy" approach: use existing client!
            self.vector_db_client.delete(collection_name)
            log.debug(f"Deleted PGVector collection: {collection_name}")
            return True

        except Exception as e:
            log.error(f"Error deleting PGVector collection '{collection_name}': {e}")
            return False

    def _get_orphaned_collections(self, load_active_ids: ActiveIdsLoader) -> Set[str]:
        """
        Find collections that exist in PGVector but are no longer referenced.

        This is the only "complex" part - discovery. The actual deletion is simple!
        """
        try:
            # Query distinct collection names from document_chunk table
            result = self.session.execute(
                text("SELECT DISTINCT collection_name FROM document_chunk")
            ).fetchall()
            self.session.rollback()  # no open transaction during the reference scan
        except Exception as e:
            log.error(f"Error finding orphaned PGVector collections: {e}")
            return set()
        # Outside the catch: a failed id read must not look like "no orphans"
        expected_collections = self._build_expected_collections(*load_active_ids())

        existing_collections = {row[0] for row in result}
        self._known_collections = existing_collections
        orphaned_collections = existing_collections - expected_collections

        log.debug(
            f"Found {len(existing_collections)} existing collections, "
            f"{len(expected_collections)} expected, "
            f"{len(orphaned_collections)} orphaned"
        )

        return orphaned_collections

    def _build_expected_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> Set[str]:
        """Build set of collection names that should exist."""
        expected_collections = set()

        # File collections use "file-{id}" pattern (same as ChromaDB)
        for file_id in active_file_ids:
            expected_collections.add(f"file-{file_id}")

        # Knowledge base collections use the KB ID directly (same as ChromaDB)
        for kb_id in active_kb_ids:
            expected_collections.add(kb_id)

        # Preserve active users' memory collections (user-memory-{id}); only a
        # deleted user's memory collection should be treated as orphaned.
        for user_id in active_user_ids or set():
            expected_collections.add(f"user-memory-{user_id}")

        # Shared KB-metadata collection is pruned per-entry, never wholesale.
        expected_collections.add(KNOWLEDGE_BASES_COLLECTION)

        return expected_collections

    def _collection_point_ids(self, collection_name: str) -> Optional[Set[str]]:
        """Read one collection's point ids straight from document_chunk.

        The generic base version calls client.get(), which materialises every
        row's text and vector just to hand back the ids. Here we select only
        the id column. Used for the shared KB-metadata collection and as the
        per-user memory fallback when the bulk scan is unavailable; runs on the
        shared session, so it stays sequential (see _MEMORY_PROBE_WORKERS).
        A missing collection simply yields an empty set, which every caller
        treats the same as "nothing to reconcile".
        """
        if not self.session or text is None:
            return super()._collection_point_ids(collection_name)
        try:
            rows = self.session.execute(
                text("SELECT id FROM document_chunk WHERE collection_name = :c"),
                {"c": collection_name},
            )
            ids = {str(pid) for (pid,) in rows if pid is not None}
            self.session.rollback()  # read-only transaction
            return ids
        except Exception as e:
            if self.session:
                self.session.rollback()
            log.debug(f"PGVector id-only fetch failed for {collection_name}: {e}")
            return super()._collection_point_ids(collection_name)

    def _collection_file_ids(self, collection_name: str) -> Set[str]:
        """Select only the file_id metadata key; falls back to client.get() (e.g. pgcrypto)."""
        if not self.session or text is None:
            return super()._collection_file_ids(collection_name)
        try:
            rows = self.session.execute(
                text(
                    "SELECT DISTINCT vmetadata->>'file_id' FROM document_chunk WHERE collection_name = :c"
                ),
                {"c": collection_name},
            )
            file_ids = {str(fid) for (fid,) in rows if fid}
            self.session.rollback()  # read-only transaction
            return file_ids
        except Exception as e:
            if self.session:
                self.session.rollback()
            log.debug(f"PGVector file_id fetch failed for {collection_name}: {e}")
            return super()._collection_file_ids(collection_name)

    def present_kb_file_ids(self, kb_ids: Set[str]) -> dict:
        """Batch-fetch {kb_id: file ids} in chunks hitting idx_document_chunk_file_id."""
        kb_list = [str(k) for k in kb_ids]
        if not kb_list:
            return {}
        if not self.session or text is None:
            return super().present_kb_file_ids(kb_list)
        present = {kb_id: set() for kb_id in kb_list}
        try:
            for i in range(0, len(kb_list), 500):
                _raise_if_cancelled()
                batch = kb_list[i : i + 500]
                rows = self.session.execute(
                    text(
                        "SELECT DISTINCT collection_name, vmetadata->>'file_id' "
                        "FROM document_chunk "
                        "WHERE collection_name IN :kbs AND vmetadata->>'file_id' IS NOT NULL"
                    ).bindparams(bindparam("kbs", expanding=True)),
                    {"kbs": batch},
                )
                for col_name, fid in rows:
                    if col_name in present and fid:
                        present[col_name].add(str(fid))
                _prog_tick(len(batch))
            self.session.rollback()
            return present
        except PruneCancelled:
            self.session.rollback()
            raise
        except Exception as e:
            self.session.rollback()
            log.debug(f"PGVector batched KB file_id fetch failed, falling back: {e}")
            return super().present_kb_file_ids(kb_list)

    def delete_kb_file_chunks(self, kb_file_ids: dict) -> int:
        """Batch stale-file chunk deletes per KB hitting idx_document_chunk_file_id."""
        if not self.session or text is None:
            return super().delete_kb_file_chunks(kb_file_ids)
        deleted = 0
        for kb_id, file_ids in kb_file_ids.items():
            file_list = [str(f) for f in file_ids]
            batch_start = 0
            try:
                for batch_start in range(0, len(file_list), 500):
                    _raise_if_cancelled()
                    batch = file_list[batch_start : batch_start + 500]
                    self.session.execute(
                        text(
                            "DELETE FROM document_chunk "
                            "WHERE collection_name = :kb_id AND vmetadata->>'file_id' IN :fids"
                        ).bindparams(bindparam("fids", expanding=True)),
                        {"kb_id": str(kb_id), "fids": batch},
                    )
                    self.session.commit()
                    deleted += len(batch)
                    _prog_tick(len(batch))
            except PruneCancelled:
                self.session.rollback()
                raise
            except Exception as e:
                self.session.rollback()
                log.debug(
                    f"PGVector batched stale chunk delete failed for {kb_id}, falling back: {e}"
                )
                deleted += super().delete_kb_file_chunks(
                    {kb_id: file_list[batch_start:]}
                )
        return deleted

    def _present_memory_ids_by_user(self, uids: "list") -> Optional[dict]:
        """Enumerate every user's memory point ids using batched IN queries on idx_document_chunk_collection_name."""
        if not self.session or text is None:
            return None

        wanted = [str(u) for u in uids]
        if not wanted:
            return {}

        prefix = "user-memory-"
        present = {uid: set() for uid in wanted}
        cols = [f"{prefix}{uid}" for uid in wanted]
        try:
            for i in range(0, len(cols), 1000):
                _raise_if_cancelled()
                batch = cols[i : i + 1000]
                rows = self.session.execute(
                    text(
                        "SELECT collection_name, id FROM document_chunk "
                        "WHERE collection_name IN :cols"
                    ).bindparams(bindparam("cols", expanding=True)),
                    {"cols": batch},
                )
                for collection_name, pid in rows:
                    if not collection_name or pid is None:
                        continue
                    uid = str(collection_name)[len(prefix) :]
                    bucket = present.get(uid)
                    if bucket is not None:
                        bucket.add(str(pid))
            self.session.rollback()  # read-only transaction
        except PruneCancelled:
            if self.session:
                self.session.rollback()
            raise
        except Exception as e:
            if self.session:
                self.session.rollback()
            log.debug(f"PGVector bulk memory id scan failed, using per-user probe: {e}")
            return None

        return present


def _ensure_milvus_default_connection():
    """utility.*/Collection() use pymilvus' global 'default' alias, which
    Open WebUI's Milvus clients (standard and multitenancy) never open.
    Connect it if missing so cleanup works on a fresh process."""
    try:
        from pymilvus import connections

        if connections.has_connection("default"):
            return
        try:
            from open_webui.config import MILVUS_URI, MILVUS_TOKEN, MILVUS_DB
        except ImportError:
            from backend.open_webui.config import MILVUS_URI, MILVUS_TOKEN, MILVUS_DB
        connections.connect(uri=MILVUS_URI, token=MILVUS_TOKEN, db_name=MILVUS_DB)
    except Exception as e:
        log.debug(f"Could not establish Milvus default connection: {e}")


_MILVUS_BM25_STAGING_SUFFIX = "_bm25_staging"


class MilvusDatabaseCleaner(VectorDatabaseCleaner):
    """
    Milvus database cleanup implementation (standard mode).

    Handles Milvus's collection-based storage where each collection is independent.
    Collections use the pattern: "{prefix}_{collection_name}" where collection_name
    is typically "file-{id}" for files or knowledge base IDs.
    """

    def __init__(self, vector_db_client):
        """Initialize Milvus cleaner with client."""
        self.vector_db_client = vector_db_client
        self.collection_prefix = getattr(
            vector_db_client, "collection_prefix", "open_webui"
        )
        log.debug(f"Milvus cleaner initialized with prefix: {self.collection_prefix}")

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """Count orphaned Milvus collections for preview."""
        try:
            expected_collections = self._build_expected_collections(
                active_file_ids, active_kb_ids, active_user_ids
            )

            # List all collections
            all_collections = self.vector_db_client.client.list_collections()

            # Count collections with our prefix that are not expected
            count = 0
            known = set()
            prefix = f"{self.collection_prefix}_"
            prefix_len = len(self.collection_prefix) + 1
            for collection_name in all_collections:
                if collection_name.startswith(
                    prefix
                ) and not collection_name.endswith(_MILVUS_BM25_STAGING_SUFFIX):
                    # Extract the original name (remove prefix)
                    raw_name = collection_name[prefix_len:]
                    # Restore dashes (Milvus converts - to _)
                    original_name = raw_name.replace("_", "-")
                    known.add(raw_name)
                    known.add(original_name)

                    if original_name not in expected_collections:
                        count += 1
                        log.debug(
                            f"Found orphaned Milvus collection: {collection_name}"
                        )

            self._known_collections = known
            return count

        except Exception as e:
            log.error(f"Error counting orphaned Milvus collections: {e}")
            return 0

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """Actually delete orphaned Milvus collections."""
        try:
            _ensure_milvus_default_connection()

            # List all collections
            all_collections = self.vector_db_client.client.list_collections()
            expected_collections = self._build_expected_collections(*load_active_ids())

            deleted_count = 0
            errors = []
            known = set()

            prefix = f"{self.collection_prefix}_"
            prefix_len = len(self.collection_prefix) + 1
            for collection_name in all_collections:
                if collection_name.startswith(
                    prefix
                ) and not collection_name.endswith(_MILVUS_BM25_STAGING_SUFFIX):
                    # Extract the original name (remove prefix)
                    raw_name = collection_name[prefix_len:]
                    # Restore dashes (Milvus converts - to _)
                    original_name = raw_name.replace("_", "-")

                    if original_name not in expected_collections:
                        try:
                            # Use utility.drop_collection instead of client method
                            utility.drop_collection(collection_name)
                            deleted_count += 1
                            log.info(
                                f"Deleted orphaned Milvus collection: {collection_name}"
                            )
                        except Exception as e:
                            error_msg = (
                                f"Failed to delete collection {collection_name}: {e}"
                            )
                            log.error(error_msg)
                            errors.append(error_msg)
                    else:
                        known.add(raw_name)
                        known.add(original_name)
            self._known_collections = known

            if deleted_count > 0:
                log.info(f"Deleted {deleted_count} orphaned Milvus collections")

            if errors:
                return (deleted_count, "; ".join(errors))
            return (deleted_count, None)

        except Exception as e:
            error_msg = f"Milvus cleanup failed: {e}"
            log.error(error_msg)
            return (0, error_msg)

    def delete_collection(self, collection_name: str) -> bool:
        """Delete a specific Milvus collection by name."""
        try:
            _ensure_milvus_default_connection()
            # Convert dashes to underscores (Milvus naming convention)
            collection_name = collection_name.replace("-", "_")
            full_name = f"{self.collection_prefix}_{collection_name}"

            # Check if collection exists using utility module
            if utility.has_collection(full_name):
                utility.drop_collection(full_name)
                log.debug(f"Deleted Milvus collection: {full_name}")
                return True
            else:
                log.debug(f"Milvus collection does not exist: {full_name}")
                return True  # Not existing is effectively deleted

        except Exception as e:
            log.error(f"Error deleting Milvus collection '{collection_name}': {e}")
            return False

    def _milvus_collection_name(self, collection_name: str) -> str:
        return f"{self.collection_prefix}_{collection_name.replace('-', '_')}"

    def _collection_point_ids(self, collection_name: str) -> Optional[Set[str]]:
        """IDs-only iterator; avoids fetching document text and metadata."""
        try:
            _ensure_milvus_default_connection()
            full_name = self._milvus_collection_name(collection_name)
            if not utility.has_collection(full_name):
                return None
            collection = Collection(full_name)
            collection.load()
            ids: Set[str] = set()
            iterator = collection.query_iterator(
                expr="", output_fields=["id"], batch_size=1000
            )
            try:
                while True:
                    _raise_if_cancelled()
                    rows = iterator.next()
                    if not rows:
                        break
                    for row in rows:
                        if row.get("id") is not None:
                            ids.add(str(row["id"]))
            finally:
                iterator.close()
            return ids
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Milvus id fetch failed for {collection_name}: {e}")
            return super()._collection_point_ids(collection_name)

    def _collection_file_ids(self, collection_name: str) -> Set[str]:
        """Metadata-only iterator; avoids fetching document text/data."""
        try:
            _ensure_milvus_default_connection()
            full_name = self._milvus_collection_name(collection_name)
            if not utility.has_collection(full_name):
                return set()
            collection = Collection(full_name)
            collection.load()
            file_ids: Set[str] = set()
            iterator = collection.query_iterator(
                expr="", output_fields=["metadata"], batch_size=1000
            )
            try:
                while True:
                    _raise_if_cancelled()
                    rows = iterator.next()
                    if not rows:
                        break
                    for row in rows:
                        meta = row.get("metadata")
                        if isinstance(meta, dict) and meta.get("file_id"):
                            file_ids.add(str(meta["file_id"]))
            finally:
                iterator.close()
            return file_ids
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Milvus metadata fetch failed for {collection_name}: {e}")
            return super()._collection_file_ids(collection_name)

    def _build_expected_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> Set[str]:
        """Build set of collection names that should exist."""
        expected_collections = set()

        # File collections use "file-{id}" pattern
        for file_id in active_file_ids:
            expected_collections.add(f"file-{file_id}")

        # Knowledge base collections use the KB ID directly
        for kb_id in active_kb_ids:
            expected_collections.add(kb_id)

        # Preserve active users' memory collections (user-memory-{id}); only a
        # deleted user's memory collection should be treated as orphaned.
        for user_id in active_user_ids or set():
            expected_collections.add(f"user-memory-{user_id}")

        # Shared KB-metadata collection is pruned per-entry, never wholesale.
        expected_collections.add(KNOWLEDGE_BASES_COLLECTION)

        return expected_collections


# Milvus delete filters are interpolated strings with no parameter binding; only
# ids matching Open WebUI's own resource_id charset may reach one. Mirrors core.
_MILVUS_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")


_MILVUS_MT_PK_SHARDS = (
    "id < '4'",
    "id >= '4' and id < '8'",
    "id >= '8' and id < 'c'",
    "id >= 'c'",
)
_MILVUS_MT_IN_LIMIT = 2000


def _milvus_resource_id_expr(ids: Set[str], negate: bool = False) -> Optional[str]:
    if not ids or len(ids) > _MILVUS_MT_IN_LIMIT:
        return None
    if not all(_MILVUS_RESOURCE_ID_RE.match(rid) for rid in ids):
        return None
    quoted = ", ".join(f"'{rid}'" for rid in ids)
    op = "not in" if negate else "in"
    return f"resource_id {op} [{quoted}]"


class MilvusMultitenancyDatabaseCleaner(VectorDatabaseCleaner):
    """
    Milvus multitenancy database cleanup implementation.

    Handles Milvus's multitenancy mode where multiple logical collections
    share physical collections using a resource_id field for partitioning.

    In multitenancy mode, there are shared collections like:
    - {prefix}_memories - for user memories
    - {prefix}_knowledge - for knowledge bases
    - {prefix}_files - for file-based collections
    - {prefix}_web_search - for web search results
    - {prefix}_hash_based - for hash-based collections

    Each shared collection contains data from multiple logical collections,
    distinguished by the resource_id field.
    """

    def __init__(self, vector_db_client):
        """Initialize Milvus multitenancy cleaner with client."""
        self.vector_db_client = vector_db_client
        self.collection_prefix = getattr(
            vector_db_client, "collection_prefix", "open_webui"
        )

        # Get shared collection names
        self.shared_collections = getattr(
            vector_db_client,
            "shared_collections",
            [
                f"{self.collection_prefix}_memories",
                f"{self.collection_prefix}_knowledge",
                f"{self.collection_prefix}_files",
                f"{self.collection_prefix}_web_search",
                f"{self.collection_prefix}_hash_based",
            ],
        )
        log.debug(
            f"Milvus multitenancy cleaner initialized with prefix: {self.collection_prefix}"
        )
        log.debug(f"Shared collections: {self.shared_collections}")

    def _skip_shared_collection(self, collection_name, active_user_ids) -> bool:
        # Memory tenants can't be classified orphaned without the active-user set,
        # so protect them all when it is unknown rather than wiping every memory.
        return active_user_ids is None and collection_name.endswith("_memories")

    def _ensure_loaded(self, collection: Any) -> None:
        try:
            state = utility.load_state(collection.name)
            if getattr(state, "name", str(state)) == "Loaded":
                return
        except Exception:
            pass
        collection.load()

    def _shared_collection_for(self, resource_id: str) -> str:
        if resource_id.startswith("user-memory-"):
            return f"{self.collection_prefix}_memories"
        if resource_id.startswith("file-"):
            return f"{self.collection_prefix}_files"
        if resource_id.startswith("web-search-"):
            return f"{self.collection_prefix}_web_search"
        if len(resource_id) == 63 and all(c in "0123456789abcdef" for c in resource_id):
            return f"{self.collection_prefix}_hash_based"
        return f"{self.collection_prefix}_knowledge"

    def _scan_collection(
        self,
        collection: Any,
        output_fields: list[str],
        batch_size: int,
        on_rows: Callable[[list[dict]], None],
        *,
        filter_expr: Optional[str] = None,
    ) -> None:
        lock = threading.Lock()
        delivered = False

        def _deliver(rows: list[dict]) -> None:
            nonlocal delivered
            with lock:
                delivered = True
                on_rows(rows)

        def _run_iter(
            expr: str,
            step_batch_size: int = batch_size,
            stop: Optional[threading.Event] = None,
        ) -> None:
            _raise_if_cancelled()
            if stop is not None and stop.is_set():
                return
            iterator = collection.query_iterator(
                expr=expr,
                output_fields=output_fields,
                batch_size=step_batch_size,
            )
            try:
                while True:
                    _raise_if_cancelled()
                    if stop is not None and stop.is_set():
                        return
                    rows = iterator.next()
                    if not rows:
                        break
                    _deliver(rows)
            finally:
                iterator.close()

        def _run_sharded() -> None:
            stop = threading.Event()

            def _shard(shard_expr: str) -> None:
                try:
                    _run_iter(shard_expr, batch_size, stop)
                except BaseException:
                    stop.set()
                    raise

            with ThreadPoolExecutor(max_workers=len(_MILVUS_MT_PK_SHARDS)) as pool:
                futures = [
                    pool.submit(_shard, shard_expr)
                    for shard_expr in _MILVUS_MT_PK_SHARDS
                ]
                for future in futures:
                    future.result()

        try:
            if filter_expr:
                _run_iter(filter_expr)
            else:
                _run_sharded()
            return
        except Exception as e:
            if delivered and "exceed the limit size" not in str(e).lower():
                raise
            fallback_batch = min(batch_size, 1000)
            log.debug(
                "Optimized Milvus scan failed in %s, falling back to single iterator (batch_size=%d): %s",
                collection.name,
                fallback_batch,
                e,
            )
        while True:
            try:
                _run_iter("", fallback_batch)
                return
            except Exception as e:
                if (
                    "exceed the limit size" not in str(e).lower()
                    or fallback_batch <= 64
                ):
                    raise
                fallback_batch = max(64, fallback_batch // 4)
                log.debug(
                    "Milvus scan hit result size limit in %s, retrying with batch_size=%d",
                    collection.name,
                    fallback_batch,
                )

    def _scan_resource_ids(
        self,
        shared_collection_name: str,
        exclude_ids: Optional[Set[str]] = None,
    ) -> tuple[Any, Set[str]]:
        collection = Collection(shared_collection_name)
        self._ensure_loaded(collection)
        found: Set[str] = set()

        def _collect(rows: list[dict]) -> None:
            found.update(row["resource_id"] for row in rows)
            _prog_tick(len(rows))

        not_in_expr = (
            _milvus_resource_id_expr(exclude_ids, negate=True) if exclude_ids else None
        )
        self._scan_collection(
            collection,
            ["resource_id"],
            4096,
            _collect,
            filter_expr=not_in_expr,
        )
        log.info("Scanned %d resource_ids in %s", len(found), shared_collection_name)
        return collection, found

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """
        Count orphaned resource_ids across all shared collections.

        In multitenancy mode, we count distinct resource_ids that are not
        in our expected set across all shared collections.
        """
        try:
            _ensure_milvus_default_connection()
            expected_resource_ids = self._build_expected_resource_ids(
                active_file_ids, active_kb_ids, active_user_ids
            )
            expected_by_collection: dict[str, Set[str]] = {}
            for rid in expected_resource_ids:
                expected_by_collection.setdefault(
                    self._shared_collection_for(rid), set()
                ).add(rid)

            count = 0

            # Import pymilvus utilities
            for shared_collection_name in self.shared_collections:
                _raise_if_cancelled()
                if self._skip_shared_collection(
                    shared_collection_name, active_user_ids
                ):
                    continue
                if not utility.has_collection(shared_collection_name):
                    continue

                try:
                    _, resource_ids = self._scan_resource_ids(
                        shared_collection_name,
                        exclude_ids=expected_by_collection.get(shared_collection_name),
                    )

                    # Count orphaned ones
                    for resource_id in resource_ids:
                        if resource_id not in expected_resource_ids:
                            count += 1
                            log.debug(
                                f"Found orphaned resource_id in {shared_collection_name}: {resource_id}"
                            )
                except Exception as e:
                    log.error(
                        f"Error checking shared collection {shared_collection_name}: {e}"
                    )

            return count

        except Exception as e:
            log.error(f"Error counting orphaned Milvus multitenancy collections: {e}")
            return 0

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """
        Delete orphaned resource_ids from shared collections.

        In multitenancy mode, we delete records by resource_id filter
        from the shared collections.
        """
        try:
            _ensure_milvus_default_connection()
            deleted_count = 0
            errors = []
            listed_collections = []

            # Import pymilvus utilities
            for shared_collection_name in self.shared_collections:
                _raise_if_cancelled()
                if not utility.has_collection(shared_collection_name):
                    continue

                try:
                    collection, all_resource_ids = self._scan_resource_ids(
                        shared_collection_name
                    )
                    listed_collections.append(
                        (shared_collection_name, collection, all_resource_ids)
                    )
                except Exception as e:
                    error_msg = f"Error processing shared collection {shared_collection_name}: {e}"
                    log.error(error_msg)
                    errors.append(error_msg)

            _raise_if_cancelled()
            expected_resource_ids = self._build_expected_resource_ids(
                *load_active_ids()
            )
            for shared_collection_name, collection, resource_ids in listed_collections:
                try:
                    # Get unique orphaned resource_ids
                    orphaned_ids = [
                        rid for rid in resource_ids if rid not in expected_resource_ids
                    ]

                    log.info(
                        f"Found {len(orphaned_ids)} orphaned resource_ids in {shared_collection_name}"
                    )

                    # Batch-delete safe orphaned resource_ids
                    safe_ids = []
                    for resource_id in orphaned_ids:
                        if not _MILVUS_RESOURCE_ID_RE.match(str(resource_id)):
                            log.warning(
                                f"Skipping unsafe resource_id in {shared_collection_name}: {resource_id!r}"
                            )
                            continue
                        safe_ids.append(str(resource_id))

                    for i in range(0, len(safe_ids), 500):
                        _raise_if_cancelled()
                        batch = safe_ids[i : i + 500]
                        quoted = ", ".join(f"'{rid}'" for rid in batch)
                        try:
                            collection.delete(f"resource_id in [{quoted}]")
                            deleted_count += len(batch)
                        except Exception as e:
                            log.warning(
                                f"Batch Milvus delete failed in {shared_collection_name}, falling back per id: {e}"
                            )
                            for rid in batch:
                                _raise_if_cancelled()
                                try:
                                    collection.delete(f"resource_id == '{rid}'")
                                    deleted_count += 1
                                except Exception as inner_e:
                                    error_msg = f"Failed to delete resource_id {rid} from {shared_collection_name}: {inner_e}"
                                    log.error(error_msg)
                                    errors.append(error_msg)

                except Exception as e:
                    error_msg = f"Error processing shared collection {shared_collection_name}: {e}"
                    log.error(error_msg)
                    errors.append(error_msg)

            if deleted_count > 0:
                log.info(
                    f"Deleted {deleted_count} orphaned Milvus multitenancy resource_ids"
                )

            if errors:
                return (deleted_count, "; ".join(errors))
            return (deleted_count, None)

        except Exception as e:
            error_msg = f"Milvus multitenancy cleanup failed: {e}"
            log.error(error_msg)
            return (0, error_msg)

    def delete_collection(self, collection_name: str) -> bool:
        """
        Delete a specific logical collection in multitenancy mode.

        This deletes all records with the matching resource_id from
        the appropriate shared collection.
        """
        try:
            _ensure_milvus_default_connection()
            # Use the reference implementation's _get_collection_and_resource_id logic
            # to determine which shared collection contains this resource_id
            resource_id = collection_name

            if not _MILVUS_RESOURCE_ID_RE.match(str(resource_id)):
                log.warning(f"Refusing unsafe Milvus resource_id: {resource_id!r}")
                return False

            # Determine which shared collection based on naming pattern
            mt_collection = self._shared_collection_for(collection_name)

            # Check if the shared collection exists
            if not utility.has_collection(mt_collection):
                log.debug(f"Shared collection {mt_collection} does not exist")
                return True  # Not existing is effectively deleted

            # Delete by resource_id without per-item load/flush (matches Open WebUI's client)
            collection = Collection(mt_collection)
            expr = f"resource_id == '{resource_id}'"
            collection.delete(expr)

            log.debug(
                f"Deleted Milvus multitenancy collection: {collection_name} from {mt_collection}"
            )
            return True

        except Exception as e:
            log.error(
                f"Error deleting Milvus multitenancy collection '{collection_name}': {e}"
            )
            return False

    def _present_memory_ids_by_user(self, uids: "list") -> Optional[dict]:
        """Single projection-only scan of the shared memories collection."""
        wanted = {str(u) for u in uids}
        if not wanted:
            return {}
        mt_collection = f"{self.collection_prefix}_memories"
        prefix = "user-memory-"
        present = {uid: set() for uid in wanted}
        try:
            _ensure_milvus_default_connection()
            if not utility.has_collection(mt_collection):
                return present
            collection = Collection(mt_collection)
            self._ensure_loaded(collection)

            def _collect(rows: list[dict]) -> None:
                for row in rows:
                    rid = str(row.get("resource_id") or "")
                    pid = row.get("id")
                    if pid is None or not rid.startswith(prefix):
                        continue
                    bucket = present.get(rid[len(prefix) :])
                    if bucket is not None:
                        bucket.add(str(pid))

            in_expr = _milvus_resource_id_expr(
                {f"{prefix}{uid}" for uid in wanted}, negate=False
            )
            self._scan_collection(
                collection,
                ["id", "resource_id"],
                4096,
                _collect,
                filter_expr=in_expr,
            )
            return present
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Milvus MT bulk memory scan failed, falling back: {e}")
            return None

    def present_kb_file_ids(self, kb_ids: Set[str]) -> dict:
        """Single projection-only scan of the shared knowledge collection."""
        kb_set = {str(k) for k in kb_ids}
        if not kb_set:
            return {}
        mt_collection = f"{self.collection_prefix}_knowledge"
        present = {kb_id: set() for kb_id in kb_set}
        try:
            _ensure_milvus_default_connection()
            if not utility.has_collection(mt_collection):
                _prog_tick(len(kb_set))
                return present
            collection = Collection(mt_collection)
            self._ensure_loaded(collection)

            def _collect(rows: list[dict]) -> None:
                for row in rows:
                    rid = str(row.get("resource_id") or "")
                    bucket = present.get(rid)
                    if bucket is None:
                        continue
                    meta = row.get("metadata")
                    if isinstance(meta, dict) and meta.get("file_id"):
                        bucket.add(str(meta["file_id"]))

            in_expr = _milvus_resource_id_expr(kb_set, negate=False)
            self._scan_collection(
                collection,
                ["resource_id", "metadata"],
                2048,
                _collect,
                filter_expr=in_expr,
            )
            _prog_tick(len(kb_set))
            return present
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Milvus MT bulk KB scan failed, falling back: {e}")
            return super().present_kb_file_ids(kb_set)

    def delete_kb_file_chunks(self, kb_file_ids: dict) -> int:
        """Batch stale-file chunk deletes in the shared knowledge collection."""
        if not kb_file_ids:
            return 0
        mt_collection = f"{self.collection_prefix}_knowledge"
        try:
            _ensure_milvus_default_connection()
            if not utility.has_collection(mt_collection):
                _prog_tick(sum(len(fids) for fids in kb_file_ids.values()))
                return 0
            collection = Collection(mt_collection)
            self._ensure_loaded(collection)
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(
                f"Milvus MT batched stale chunk delete setup failed, falling back: {e}"
            )
            return super().delete_kb_file_chunks(kb_file_ids)

        batches: list[tuple[str, int, dict]] = []
        clauses: list[str] = []
        batch_map: dict[str, list[str]] = {}
        batch_count = 0
        unsafe: dict[str, list[str]] = {}

        def _flush_batch() -> None:
            nonlocal clauses, batch_map, batch_count
            if clauses:
                batches.append((" or ".join(clauses), batch_count, batch_map))
                clauses = []
                batch_map = {}
                batch_count = 0

        for kb_id, file_ids in kb_file_ids.items():
            kb = str(kb_id)
            fids = [str(f) for f in file_ids]
            if not fids:
                continue
            if not _MILVUS_RESOURCE_ID_RE.match(kb):
                unsafe.setdefault(kb, []).extend(fids)
                continue
            safe_fids = []
            for fid in fids:
                if _MILVUS_RESOURCE_ID_RE.match(fid):
                    safe_fids.append(fid)
                else:
                    unsafe.setdefault(kb, []).append(fid)
            for i in range(0, len(safe_fids), 200):
                chunk = safe_fids[i : i + 200]
                if clauses and (len(clauses) >= 25 or batch_count + len(chunk) > 200):
                    _flush_batch()
                quoted = ", ".join(f"'{fid}'" for fid in chunk)
                clauses.append(
                    f"(resource_id == '{kb}' and metadata[\"file_id\"] in [{quoted}])"
                )
                batch_map.setdefault(kb, []).extend(chunk)
                batch_count += len(chunk)
        _flush_batch()

        deleted = 0
        for expr, count, bmap in batches:
            _raise_if_cancelled()
            try:
                collection.delete(expr)
                deleted += count
                _prog_tick(count)
            except PruneCancelled:
                raise
            except Exception as e:
                if "left side of 'in'" in str(e).lower():
                    # Milvus Lite rejects `in` on JSON paths; batch with `or`ed equality instead.
                    or_expr = " or ".join(
                        f"(resource_id == '{kb}' and ("
                        + " or ".join(
                            f"metadata[\"file_id\"] == '{fid}'" for fid in fids
                        )
                        + "))"
                        for kb, fids in bmap.items()
                    )
                    try:
                        collection.delete(or_expr)
                        deleted += count
                        _prog_tick(count)
                        continue
                    except PruneCancelled:
                        raise
                    except Exception as inner_e:
                        e = inner_e
                log.debug(
                    f"Milvus MT batched stale chunk delete failed, falling back: {e}"
                )
                deleted += super().delete_kb_file_chunks(bmap)

        if unsafe:
            deleted += super().delete_kb_file_chunks(unsafe)
        return deleted

    def _build_expected_resource_ids(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> Set[str]:
        """
        Build set of resource_ids that should exist across all shared collections.

        This provides 100% coverage by identifying ALL resource_ids that should be preserved.
        Any resource_id NOT in this set will be deleted as orphaned, which includes:
        - Orphaned file collections (files deleted from DB)
        - Orphaned knowledge bases (KBs deleted from DB)
        - Orphaned user memories (users deleted from DB)
        - Web-search collections (ephemeral cache, not tracked in DB)
        - Hash-based collections that no chat references anymore

        This matches ChromaDB/PGVector behavior where ONLY DB-tracked items are preserved.

        Args:
            active_file_ids: Active file IDs from Files table
            active_kb_ids: Active knowledge base IDs from Knowledges table
            active_user_ids: Active user IDs from Users table (optional)

        Returns:
            Set of expected resource_ids across all 5 shared collections
        """
        expected_resource_ids = set()

        # FILE_COLLECTION: file-{id} pattern
        for file_id in active_file_ids:
            expected_resource_ids.add(f"file-{file_id}")

        # KNOWLEDGE_COLLECTION: KB ID directly (fallback for unrecognized patterns)
        for kb_id in active_kb_ids:
            expected_resource_ids.add(kb_id)

        # MEMORY_COLLECTION: user-memory-{user_id} pattern
        if active_user_ids is not None:
            for user_id in active_user_ids:
                expected_resource_ids.add(f"user-memory-{user_id}")

        # Shared KB-metadata collection is pruned per-entry, never wholesale.
        expected_resource_ids.add(KNOWLEDGE_BASES_COLLECTION)

        # WEB_SEARCH_COLLECTION: web-search-{hash} patterns
        # These are NOT in expected set → will be deleted as orphaned ✓
        # Rationale: Ephemeral caches, not tracked in DB, safe to clean

        # HASH_BASED_COLLECTION: kept only while a chat references it (active_kb_ids)

        return expected_resource_ids


class QdrantDatabaseCleaner(VectorDatabaseCleaner):
    """
    Qdrant vector database cleaner for standard (non-multitenancy) mode.

    In standard mode, each file/KB gets its own collection with naming:
    - {prefix}_file-{file_id}
    - {prefix}_{kb_id}

    Collections are deleted entirely when orphaned.
    """

    def __init__(self, vector_db_client):
        self.vector_db_client = vector_db_client
        self.client = vector_db_client.client
        self.collection_prefix = vector_db_client.collection_prefix

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """Count orphaned Qdrant collections."""
        try:
            expected_collections = self._build_expected_collections(
                active_file_ids, active_kb_ids, active_user_ids
            )

            # Get all collections with our prefix
            all_collections = self.client.get_collections().collections
            count = 0
            known = set()

            prefix = f"{self.collection_prefix}_"
            prefix_len = len(self.collection_prefix) + 1
            for collection in all_collections:
                collection_name = collection.name
                if collection_name.startswith(prefix):
                    # Remove prefix to get original name
                    original_name = collection_name[prefix_len:]
                    known.add(original_name)

                    if original_name not in expected_collections:
                        count += 1
            self._known_collections = known

        except Exception as e:
            log.error(f"Error counting orphaned Qdrant collections: {e}")
            return 0

        return count

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """Delete orphaned Qdrant collections."""
        try:
            # Get all collections with our prefix
            all_collections = self.client.get_collections().collections
            expected_collections = self._build_expected_collections(*load_active_ids())
            deleted_count = 0
            errors = []
            known = set()

            prefix = f"{self.collection_prefix}_"
            prefix_len = len(self.collection_prefix) + 1
            for collection in all_collections:
                collection_name = collection.name
                if collection_name.startswith(prefix):
                    # Remove prefix to get original name
                    original_name = collection_name[prefix_len:]

                    if original_name not in expected_collections:
                        try:
                            self.client.delete_collection(
                                collection_name=collection_name
                            )
                            deleted_count += 1
                            log.info(
                                f"Deleted orphaned Qdrant collection: {original_name}"
                            )
                        except Exception as e:
                            error_msg = f"Failed to delete Qdrant collection {collection_name}: {e}"
                            log.error(error_msg)
                            errors.append(error_msg)
                    else:
                        known.add(original_name)
            self._known_collections = known

        except Exception as e:
            error_msg = f"Qdrant cleanup failed: {e}"
            log.error(error_msg)
            return (0, error_msg)

        if errors:
            return (deleted_count, "; ".join(errors))
        return (deleted_count, None)

    def delete_collection(self, collection_name: str) -> bool:
        """Delete a specific Qdrant collection by name."""
        try:
            full_name = f"{self.collection_prefix}_{collection_name}"
            if self.client.collection_exists(collection_name=full_name):
                self.client.delete_collection(collection_name=full_name)
                log.debug(f"Deleted Qdrant collection: {collection_name}")
            return True
        except Exception as e:
            log.error(f"Error deleting Qdrant collection {collection_name}: {e}")
            return False

    def _collection_point_ids(self, collection_name: str) -> Optional[Set[str]]:
        """IDs-only Qdrant scroll; avoids transferring payload text and vectors."""
        try:
            full_name = f"{self.collection_prefix}_{collection_name}"
            if not self.client.collection_exists(collection_name=full_name):
                return None
            ids: Set[str] = set()
            offset = None
            while True:
                _raise_if_cancelled()
                points, next_offset = self.client.scroll(
                    collection_name=full_name,
                    limit=1000,
                    offset=offset,
                    with_payload=False,
                    with_vectors=False,
                )
                if not points:
                    break
                for point in points:
                    if point.id is not None:
                        ids.add(str(point.id))
                if next_offset is None:
                    break
                offset = next_offset
            return ids
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Qdrant id scroll failed for {collection_name}: {e}")
            return super()._collection_point_ids(collection_name)

    def _collection_file_ids(self, collection_name: str) -> Set[str]:
        """Projection-only Qdrant scroll for metadata.file_id."""
        try:
            full_name = f"{self.collection_prefix}_{collection_name}"
            if not self.client.collection_exists(collection_name=full_name):
                return set()
            file_ids: Set[str] = set()
            offset = None
            while True:
                _raise_if_cancelled()
                points, next_offset = self.client.scroll(
                    collection_name=full_name,
                    limit=1000,
                    offset=offset,
                    with_payload=["metadata.file_id"],
                    with_vectors=False,
                )
                if not points:
                    break
                for point in points:
                    meta = (point.payload or {}).get("metadata")
                    if isinstance(meta, dict) and meta.get("file_id"):
                        file_ids.add(str(meta["file_id"]))
                if next_offset is None:
                    break
                offset = next_offset
            return file_ids
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Qdrant file_id scroll failed for {collection_name}: {e}")
            return super()._collection_file_ids(collection_name)

    def _build_expected_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> Set[str]:
        """Build set of expected collection names (without prefix)."""
        expected_collections = set()

        # File collections use file-{id} pattern
        for file_id in active_file_ids:
            expected_collections.add(f"file-{file_id}")

        # Knowledge base collections use the KB ID directly
        for kb_id in active_kb_ids:
            expected_collections.add(kb_id)

        # Preserve active users' memory collections (user-memory-{id}); only a
        # deleted user's memory collection should be treated as orphaned.
        for user_id in active_user_ids or set():
            expected_collections.add(f"user-memory-{user_id}")

        # Shared KB-metadata collection is pruned per-entry, never wholesale.
        expected_collections.add(KNOWLEDGE_BASES_COLLECTION)

        return expected_collections


class QdrantMultitenancyDatabaseCleaner(VectorDatabaseCleaner):
    """
    Qdrant multitenancy vector database cleaner.

    In multitenancy mode, there are 5 shared collections:
    - {prefix}_memories - for user-memory-{user_id}
    - {prefix}_files - for file-{file_id}
    - {prefix}_knowledge - for {kb_id} (default)
    - {prefix}_web-search - for web-search-{hash} (ephemeral)
    - {prefix}_hash-based - for {63-char-hex}

    Each collection stores points with a tenant_id field. Cleanup deletes
    orphaned tenant_ids (not entire collections).

    Uses scroll() with pagination to handle unlimited tenant IDs without
    exceeding memory limits.
    """

    def __init__(self, vector_db_client):
        self.vector_db_client = vector_db_client
        self.client = vector_db_client.client
        self.collection_prefix = vector_db_client.collection_prefix

        # Shared collection names
        self.shared_collections = [
            f"{self.collection_prefix}_memories",
            f"{self.collection_prefix}_files",
            f"{self.collection_prefix}_knowledge",
            f"{self.collection_prefix}_web-search",
            f"{self.collection_prefix}_hash-based",
        ]

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """
        Count orphaned tenant_ids across all shared collections.

        Uses Qdrant's scroll() API with pagination for memory efficiency.
        """
        try:
            expected_tenant_ids = self._build_expected_tenant_ids(
                active_file_ids, active_kb_ids, active_user_ids or set()
            )

            log.info(
                f"Qdrant multitenancy: {len(active_kb_ids)} active KBs, {len(active_file_ids)} active files, {len(active_user_ids or set())} active users"
            )
            log.info(
                f"Qdrant multitenancy: Built {len(expected_tenant_ids)} expected tenant_ids"
            )
            log.debug(f"Expected tenant_ids sample: {list(expected_tenant_ids)[:10]}")

            orphaned_count = 0

            for collection_name in self.shared_collections:
                if not self.client.collection_exists(collection_name=collection_name):
                    continue

                try:
                    # Get all unique tenant_ids in this collection using scroll
                    # Qdrant doesn't have a direct "get unique values" API, so we scroll through points
                    all_tenant_ids = set()
                    offset = None

                    while True:
                        # Scroll through points in batches
                        scroll_result = self.client.scroll(
                            collection_name=collection_name,
                            limit=1000,  # Batch size
                            offset=offset,
                            with_payload=["tenant_id"],
                            with_vectors=False,  # Don't need vectors, save bandwidth
                        )

                        points, next_offset = scroll_result

                        if not points:
                            break

                        # Extract unique tenant_ids from this batch
                        for point in points:
                            if "tenant_id" in point.payload:
                                all_tenant_ids.add(point.payload["tenant_id"])

                        # Check if there are more results
                        if next_offset is None:
                            break

                        offset = next_offset

                    log.debug(
                        f"Found {len(all_tenant_ids)} tenant_ids in {collection_name}"
                    )

                    # Count orphaned tenant_ids
                    orphaned_in_this_collection = []
                    for tenant_id in all_tenant_ids:
                        if tenant_id not in expected_tenant_ids:
                            orphaned_count += 1
                            orphaned_in_this_collection.append(tenant_id)

                    if orphaned_in_this_collection:
                        log.warning(
                            f"Found {len(orphaned_in_this_collection)} orphaned tenant_ids in {collection_name}: {orphaned_in_this_collection}"
                        )

                except Exception as e:
                    log.error(
                        f"Error scanning Qdrant collection {collection_name}: {e}"
                    )

        except Exception as e:
            log.error(f"Error counting orphaned Qdrant multitenancy tenant_ids: {e}")
            return 0

        return orphaned_count

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """
        Delete orphaned tenant_ids from shared collections.

        Uses scroll() for memory-safe iteration and batched deletions.
        """
        try:
            deleted_count = 0
            errors = []
            listed_collections = []

            for collection_name in self.shared_collections:
                if not self.client.collection_exists(collection_name=collection_name):
                    continue

                try:
                    # Get all unique tenant_ids using scroll (memory-safe)
                    all_tenant_ids = set()
                    offset = None

                    while True:
                        scroll_result = self.client.scroll(
                            collection_name=collection_name,
                            limit=1000,  # Batch size
                            offset=offset,
                            with_payload=["tenant_id"],
                            with_vectors=False,
                        )

                        points, next_offset = scroll_result

                        if not points:
                            break

                        # Extract unique tenant_ids
                        for point in points:
                            if "tenant_id" in point.payload:
                                all_tenant_ids.add(point.payload["tenant_id"])

                        if next_offset is None:
                            break

                        offset = next_offset

                    log.info(
                        f"Total tenant_ids in {collection_name}: {len(all_tenant_ids)}"
                    )
                    listed_collections.append((collection_name, all_tenant_ids))

                except Exception as e:
                    error_msg = (
                        f"Error processing Qdrant collection {collection_name}: {e}"
                    )
                    log.error(error_msg)
                    errors.append(error_msg)

            active_file_ids, active_kb_ids, active_user_ids = load_active_ids()
            expected_tenant_ids = self._build_expected_tenant_ids(
                active_file_ids, active_kb_ids, active_user_ids
            )

            log.info(
                f"Qdrant multitenancy cleanup: {len(active_kb_ids)} active KBs, {len(active_file_ids)} active files, {len(active_user_ids)} active users"
            )
            log.info(
                f"Qdrant multitenancy cleanup: Built {len(expected_tenant_ids)} expected tenant_ids"
            )

            for collection_name, all_tenant_ids in listed_collections:
                try:
                    # Delete orphaned tenant_ids
                    orphaned_tenant_ids = [
                        tid for tid in all_tenant_ids if tid not in expected_tenant_ids
                    ]

                    if orphaned_tenant_ids:
                        log.warning(
                            f"Found {len(orphaned_tenant_ids)} orphaned tenant_ids in {collection_name}: {orphaned_tenant_ids}"
                        )
                    else:
                        log.info(f"No orphaned tenant_ids found in {collection_name}")

                    for i in range(0, len(orphaned_tenant_ids), 500):
                        _raise_if_cancelled()
                        batch = orphaned_tenant_ids[i : i + 500]
                        try:
                            self.client.delete(
                                collection_name=collection_name,
                                points_selector=qdrant_models.FilterSelector(
                                    filter=qdrant_models.Filter(
                                        must=[
                                            qdrant_models.FieldCondition(
                                                key="tenant_id",
                                                match=qdrant_models.MatchAny(any=batch),
                                            )
                                        ]
                                    )
                                ),
                            )
                            deleted_count += len(batch)
                        except Exception as e:
                            log.warning(
                                f"Batch Qdrant delete failed in {collection_name}, falling back per tenant: {e}"
                            )
                            for tenant_id in batch:
                                try:
                                    self.client.delete(
                                        collection_name=collection_name,
                                        points_selector=qdrant_models.FilterSelector(
                                            filter=qdrant_models.Filter(
                                                must=[
                                                    qdrant_models.FieldCondition(
                                                        key="tenant_id",
                                                        match=qdrant_models.MatchValue(
                                                            value=tenant_id
                                                        ),
                                                    )
                                                ]
                                            )
                                        ),
                                    )
                                    deleted_count += 1
                                except Exception as inner_e:
                                    error_msg = f"Failed to delete tenant_id {tenant_id} from {collection_name}: {inner_e}"
                                    log.error(error_msg)
                                    errors.append(error_msg)

                except Exception as e:
                    error_msg = (
                        f"Error processing Qdrant collection {collection_name}: {e}"
                    )
                    log.error(error_msg)
                    errors.append(error_msg)

        except Exception as e:
            error_msg = f"Qdrant multitenancy cleanup failed: {e}"
            log.error(error_msg)
            return (0, error_msg)

        if errors:
            return (deleted_count, "; ".join(errors))
        return (deleted_count, None)

    def delete_collection(self, collection_name: str) -> bool:
        """Delete a specific tenant_id from the appropriate shared collection."""
        try:
            # Determine which shared collection and tenant_id
            tenant_id = collection_name

            # Map collection name to shared collection (same logic as backend)
            if collection_name.startswith("user-memory-"):
                mt_collection = f"{self.collection_prefix}_memories"
            elif collection_name.startswith("file-"):
                mt_collection = f"{self.collection_prefix}_files"
            elif collection_name.startswith("web-search-"):
                mt_collection = f"{self.collection_prefix}_web-search"
            elif len(collection_name) == 63 and all(
                c in "0123456789abcdef" for c in collection_name
            ):
                mt_collection = f"{self.collection_prefix}_hash-based"
            else:
                mt_collection = f"{self.collection_prefix}_knowledge"

            if not self.client.collection_exists(collection_name=mt_collection):
                return True

            # Delete all points with this tenant_id
            self.client.delete(
                collection_name=mt_collection,
                points_selector=qdrant_models.FilterSelector(
                    filter=qdrant_models.Filter(
                        must=[
                            qdrant_models.FieldCondition(
                                key="tenant_id",
                                match=qdrant_models.MatchValue(value=tenant_id),
                            )
                        ]
                    )
                ),
            )
            log.debug(f"Deleted Qdrant tenant_id: {tenant_id} from {mt_collection}")
            return True
        except Exception as e:
            log.error(f"Error deleting Qdrant tenant_id {collection_name}: {e}")
            return False

    def _present_memory_ids_by_user(self, uids: "list") -> Optional[dict]:
        """Single projection-only scroll of the shared memories collection."""
        wanted = {str(u) for u in uids}
        if not wanted:
            return {}
        mt_collection = f"{self.collection_prefix}_memories"
        prefix = "user-memory-"
        present = {uid: set() for uid in wanted}
        try:
            if not self.client.collection_exists(collection_name=mt_collection):
                return present
            offset = None
            while True:
                _raise_if_cancelled()
                points, next_offset = self.client.scroll(
                    collection_name=mt_collection,
                    limit=1000,
                    offset=offset,
                    with_payload=["tenant_id"],
                    with_vectors=False,
                )
                if not points:
                    break
                for point in points:
                    tid = str((point.payload or {}).get("tenant_id") or "")
                    if not tid.startswith(prefix) or point.id is None:
                        continue
                    uid = tid[len(prefix) :]
                    bucket = present.get(uid)
                    if bucket is not None:
                        bucket.add(str(point.id))
                if next_offset is None:
                    break
                offset = next_offset
            return present
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Qdrant MT bulk memory scroll failed, falling back: {e}")
            return None

    def present_kb_file_ids(self, kb_ids: Set[str]) -> dict:
        """Single projection-only scroll of the shared knowledge collection."""
        kb_set = {str(k) for k in kb_ids}
        if not kb_set:
            return {}
        mt_collection = f"{self.collection_prefix}_knowledge"
        present = {kb_id: set() for kb_id in kb_set}
        try:
            if not self.client.collection_exists(collection_name=mt_collection):
                _prog_tick(len(kb_set))
                return present
            offset = None
            while True:
                _raise_if_cancelled()
                points, next_offset = self.client.scroll(
                    collection_name=mt_collection,
                    limit=1000,
                    offset=offset,
                    with_payload=["tenant_id", "metadata.file_id"],
                    with_vectors=False,
                )
                if not points:
                    break
                for point in points:
                    payload = point.payload or {}
                    tid = str(payload.get("tenant_id") or "")
                    bucket = present.get(tid)
                    if bucket is None:
                        continue
                    meta = payload.get("metadata")
                    if isinstance(meta, dict) and meta.get("file_id"):
                        bucket.add(str(meta["file_id"]))
                if next_offset is None:
                    break
                offset = next_offset
            _prog_tick(len(kb_set))
            return present
        except PruneCancelled:
            raise
        except Exception as e:
            log.debug(f"Qdrant MT bulk KB scroll failed, falling back: {e}")
            return super().present_kb_file_ids(kb_set)

    def _build_expected_tenant_ids(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Set[str],
    ) -> Set[str]:
        """
        Build set of expected tenant_ids.

        Tenant IDs are the same as collection names in the mapping:
        - file-{file_id} for files
        - {kb_id} for knowledge bases
        - user-memory-{user_id} for memories
        - web-search-{hash} (ephemeral - always orphaned)
        - {63-char-hex}
        """
        expected_tenant_ids = set()

        # File tenant_ids: file-{id}
        file_tenant_ids_count = 0
        for file_id in active_file_ids:
            expected_tenant_ids.add(f"file-{file_id}")
            file_tenant_ids_count += 1

        # Knowledge base tenant_ids: {kb_id}
        kb_tenant_ids_count = 0
        kb_ids_sample = []
        for kb_id in active_kb_ids:
            expected_tenant_ids.add(kb_id)
            kb_tenant_ids_count += 1
            if kb_tenant_ids_count <= 5:  # Sample first 5 for logging
                kb_ids_sample.append(kb_id)

        # User memory tenant_ids: user-memory-{user_id}
        memory_tenant_ids_count = 0
        for user_id in active_user_ids:
            expected_tenant_ids.add(f"user-memory-{user_id}")
            memory_tenant_ids_count += 1

        # Shared KB-metadata collection is pruned per-entry, never wholesale.
        expected_tenant_ids.add(KNOWLEDGE_BASES_COLLECTION)

        log.debug(
            f"Built expected tenant_ids: {file_tenant_ids_count} files, {kb_tenant_ids_count} KBs, {memory_tenant_ids_count} memories"
        )
        if kb_ids_sample:
            log.debug(f"Sample KB IDs added as tenant_ids: {kb_ids_sample}")

        # Note: web-search-* are ephemeral
        # They are NOT added to expected set, so they will be cleaned up

        return expected_tenant_ids


class NoOpVectorDatabaseCleaner(VectorDatabaseCleaner):
    """
    No-operation implementation for unsupported vector databases.

    This implementation does nothing and is used when the configured
    vector database is not supported by the cleanup system.
    """

    def count_orphaned_collections(
        self,
        active_file_ids: Set[str],
        active_kb_ids: Set[str],
        active_user_ids: Optional[Set[str]] = None,
    ) -> int:
        """No orphaned collections to count for unsupported databases."""
        return 0

    def cleanup_orphaned_collections(
        self, load_active_ids: ActiveIdsLoader
    ) -> tuple[int, Optional[str]]:
        """No collections to cleanup for unsupported databases."""
        return (0, None)

    def delete_collection(self, collection_name: str) -> bool:
        """No collection to delete for unsupported databases."""
        return True


def get_vector_database_cleaner(
    vector_db_type: str,
    vector_db_client,
    cache_dir: Path,
    enable_milvus_multitenancy: bool = False,
    enable_qdrant_multitenancy: bool = False,
) -> VectorDatabaseCleaner:
    """
    Factory function to get the appropriate vector database cleaner.

    This function detects the configured vector database type and returns
    the appropriate cleaner implementation. Community contributors can
    extend this function to support additional vector databases.

    Multitenancy detection uses the Open WebUI config flags
    (ENABLE_MILVUS_MULTITENANCY_MODE, ENABLE_QDRANT_MULTITENANCY_MODE).

    Supported databases:
    - ChromaDB: SQLite-based vector database with directory storage
    - PGVector: PostgreSQL extension for vector operations
    - Milvus: Standalone vector database with standard collections
    - Milvus Multitenancy: Milvus with shared collections and resource_id partitioning
    - Qdrant: Standalone vector database with standard collections
    - Qdrant Multitenancy: Qdrant with shared collections and tenant_id filtering

    Returns:
        VectorDatabaseCleaner: Appropriate implementation for the configured database
    """
    vector_db_type = vector_db_type.lower()

    if "chroma" in vector_db_type:
        if CHROMA_HTTP_HOST:
            log.debug("Using remote ChromaDB cleaner")
            return RemoteChromaDatabaseCleaner(vector_db_client, cache_dir)
        log.debug("Using ChromaDB cleaner")
        return ChromaDatabaseCleaner(vector_db_client, cache_dir)
    elif "pgvector" in vector_db_type:
        log.debug("Using PGVector cleaner")
        return PGVectorDatabaseCleaner(vector_db_client)
    elif "milvus" in vector_db_type:
        if enable_milvus_multitenancy:
            log.debug("Using Milvus Multitenancy cleaner")
            return MilvusMultitenancyDatabaseCleaner(vector_db_client)
        else:
            log.debug("Using Milvus standard cleaner")
            return MilvusDatabaseCleaner(vector_db_client)
    elif "qdrant" in vector_db_type:
        if enable_qdrant_multitenancy:
            log.debug("Using Qdrant Multitenancy cleaner")
            return QdrantMultitenancyDatabaseCleaner(vector_db_client)
        else:
            log.debug("Using Qdrant standard cleaner")
            return QdrantDatabaseCleaner(vector_db_client)
    else:
        log.debug(
            f"No specific cleaner for vector database type: {vector_db_type}, using no-op cleaner"
        )
        return NoOpVectorDatabaseCleaner()


# ============================================================================
# Operations (from prune_operations.py, throttled)
# ============================================================================

import inspect
import time
from typing import Iterator, Any
from sqlalchemy import (
    select,
    text,
    func,
    and_,
    or_,
    not_,
    delete,
    update,
    cast,
    Text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

# Exception types raised for missing tables across database dialects.
# SQLite raises OperationalError; PostgreSQL raises ProgrammingError.
_TABLE_MISSING_ERRORS = (OperationalError, ProgrammingError)


def _is_table_missing_error(exc: Exception) -> bool:
    """Return True if the exception indicates a missing table or relation."""
    msg = str(exc).lower()
    # SQLite: "no such table: xxx"
    # PostgreSQL: 'relation "xxx" does not exist' / 'undefined table'
    return (
        "no such table" in msg
        or ("relation" in msg and "does not exist" in msg)
        or "undefined table" in msg
    )


async def retry_on_db_lock(
    func: Callable, max_retries: int = 3, base_delay: float = 0.5
) -> Any:
    """
    Retry an async database operation if it fails due to database lock.
    Uses exponential backoff: 0.5s, 1s, 2s

    Args:
        func: Async function to retry
        max_retries: Maximum number of retry attempts
        base_delay: Base delay in seconds (doubles each retry)

    Returns:
        Result from the function

    Raises:
        Last exception if all retries fail
    """
    last_exception = None
    for attempt in range(max_retries + 1):
        try:
            return await func()
        except OperationalError as e:
            last_exception = e
            if "database is locked" in str(e).lower() and attempt < max_retries:
                delay = base_delay * (2**attempt)
                log.warning(
                    f"Database locked, retrying in {delay}s (attempt {attempt + 1}/{max_retries})"
                )
                await asyncio.sleep(delay)
            else:
                raise

    # This should never be reached, but just in case
    raise last_exception


async def stream_rows(db, *columns, filter_clause=None, batch_size=5000):
    """
    Yield rows in batches using keyset pagination on the first column.

    Unlike stream_results=True (server-side cursors), this approach
    guarantees bounded memory regardless of DB driver or transaction
    configuration.  Each batch executes a fresh LIMIT query.

    IMPORTANT: The first column is used as the keyset cursor and must be
    both **unique** and **non-nullable**.  Non-unique keys can cause rows
    to be silently skipped at batch boundaries (WHERE col > last_key skips
    remaining rows with the same value).  NULLs are excluded automatically
    to prevent infinite re-fetch.

    Args:
        db: SQLAlchemy async session
        *columns: One or more ORM column descriptors to SELECT.
                  The first column is used for ordering/keysetting
                  and MUST be unique (typically a primary key).
        filter_clause: Optional SQLAlchemy filter expression
        batch_size: Number of rows per batch (default 5000)

    Raises:
        ValueError: If no columns are provided or batch_size is invalid

    Yields:
        Row tuples from the query
    """
    if not columns:
        raise ValueError("stream_rows requires at least one column")
    if batch_size < 1:
        raise ValueError(f"batch_size must be >= 1, got {batch_size}")

    order_col = columns[0]
    base_stmt = select(*columns).where(order_col.isnot(None))
    if filter_clause is not None:
        base_stmt = base_stmt.where(filter_clause)
    base_stmt = base_stmt.order_by(order_col)

    last_key = None
    while True:
        stmt = base_stmt
        if last_key is not None:
            stmt = stmt.where(order_col > last_key)
        stmt = stmt.limit(batch_size)
        result = await db.execute(stmt)
        batch = result.fetchall()
        if not batch:
            break
        # Yield the event loop (and honor the scan throttle) between batches
        await _scan_pace(len(batch))
        for row in batch:
            yield row
        last_key = batch[-1][0]
        if len(batch) < batch_size:
            break


async def _count_rows(db, table, filter_clause=None) -> Optional[int]:
    """Cheap COUNT(*) used only for progress totals; skipped when UI progress is inactive."""
    if not _PROGRESS.get("active"):
        return None
    try:
        if filter_clause is None and db.get_bind().dialect.name == "postgresql":
            table_name = getattr(table, "__tablename__", None)
            if table_name:
                est = (
                    await db.execute(
                        text(
                            "SELECT reltuples::bigint FROM pg_class "
                            "WHERE relname = :t AND pg_table_is_visible(oid)"
                        ),
                        {"t": table_name},
                    )
                ).scalar_one_or_none()
                if est is not None and est > 0:
                    return int(est)
        stmt = select(func.count()).select_from(table)
        if filter_clause is not None:
            stmt = stmt.where(filter_clause)
        return (await db.execute(stmt)).scalar_one_or_none() or 0
    except Exception:
        return 0


# Direct Open WebUI imports — this module runs inside the Open WebUI process.
from open_webui.models.users import User
from open_webui.models.groups import Group
from open_webui.models.auths import Auths
from open_webui.models.chats import Chat, ChatFile
from open_webui.models.chat_messages import ChatMessage
from open_webui.models.messages import Message, MessageReaction
from open_webui.models.memories import Memory, Memories
from open_webui.models.oauth_sessions import OAuthSessions
from open_webui.models.files import File
from open_webui.models.notes import Note, Notes
from open_webui.models.prompts import Prompt, Prompts
from open_webui.models.models import Model, Models
from open_webui.models.knowledge import Knowledge, KnowledgeFile, Knowledges
from open_webui.models.functions import Function, Functions
from open_webui.models.tools import Tool, Tools
from open_webui.models.skills import Skill, Skills
from open_webui.models.folders import Folder
from open_webui.models.config import Config
from open_webui.models.teams import Team
from open_webui.models.tool_history import ToolHistory
from open_webui.internal.db import get_async_db, get_async_db_context
from open_webui.config import CACHE_DIR, UPLOAD_DIR, STORAGE_PROVIDER
from open_webui.config import (
    ENABLE_QDRANT_MULTITENANCY_MODE,
    ENABLE_MILVUS_MULTITENANCY_MODE,
)
from open_webui.utils.json_codec import JSONCodec
from open_webui.storage.provider import Storage
from open_webui.events import EVENTS, publish_event

try:
    from open_webui.models.shared_chats import SharedChat
except ImportError:
    SharedChat = None
try:
    from open_webui.models.chat_views import ChatViewState
except ImportError:
    ChatViewState = None
try:
    from open_webui.models.comments import delete_resource_comments
except ImportError:
    delete_resource_comments = None
try:
    from open_webui.models.tags import delete_resource_tags
except ImportError:
    delete_resource_tags = None
try:
    from open_webui.models.notifications import emit_changes
except ImportError:
    emit_changes = None

try:
    from open_webui.config import S3_KEY_PREFIX
except ImportError:
    S3_KEY_PREFIX = ""

try:
    from open_webui.config import CHROMA_HTTP_HOST
except ImportError:  # only defined when VECTOR_DB is chroma
    CHROMA_HTTP_HOST = ""

try:
    from open_webui.models.automations import Automation, AutomationRun
except ImportError:
    Automation = None
    AutomationRun = None

try:
    from open_webui.models.channels import (
        Channel,
        ChannelMember,
        ChannelFile,
    )
except ImportError:
    Channel = ChannelMember = ChannelFile = None
try:
    from open_webui.models.channels import ChannelWebhook
except ImportError:
    ChannelWebhook = None
try:
    from open_webui.models.model_history import ModelHistory
except ImportError:
    ModelHistory = None
try:
    from open_webui.models.access_grants import AccessGrant
except ImportError:
    AccessGrant = None
try:
    from open_webui.models.folder_views import FolderViewState
except ImportError:
    FolderViewState = None
try:
    from open_webui.models.artifacts import Artifact
except ImportError:
    Artifact = None
try:
    from open_webui.models.artifact_history import ArtifactHistory
except ImportError:
    ArtifactHistory = None
try:
    from open_webui.models.canvases import Canvas
except ImportError:
    Canvas = None
try:
    from open_webui.models.notes import NoteHistory
except ImportError:
    NoteHistory = None
try:
    from open_webui.models.pins import delete_resource_pins
except ImportError:
    delete_resource_pins = None
try:
    from open_webui.utils.sessions import same_origin as _webui_same_origin
except ImportError:
    _webui_same_origin = None

try:
    from open_webui.retrieval.vector.factory import VECTOR_DB_CLIENT, VECTOR_DB
except ImportError:
    VECTOR_DB_CLIENT = None
    VECTOR_DB = None
from open_webui.retrieval.vector.main import VectorDBBase

try:
    # The slim image creates its vector client on first use, after this module loads
    from open_webui.retrieval.vector.factory import get_vector_db_client
except ImportError:

    def get_vector_db_client():
        return VECTOR_DB_CLIENT


async def _is_same_origin(request: Request) -> bool:
    if _webui_same_origin is not None:
        return await _webui_same_origin(request)
    site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    if site == "same-origin" and origin != "null":
        return True
    if site or not origin or origin == "null":
        return False
    webui_url = await Config.get("webui.url")
    expected = urlsplit(webui_url or str(request.base_url))
    return origin == f"{expected.scheme}://{expected.netloc}"


async def _require_bearer_or_same_origin(request: Request) -> Optional[JSONResponse]:
    if request.headers.get("authorization", "").lower().startswith("bearer "):
        return None
    if not await _is_same_origin(request):
        return JSONResponse(
            status_code=403,
            content={"ok": False, "error": "Invalid request origin"},
        )
    return None


def get_vector_db_client_or_none() -> Optional[VectorDBBase]:
    try:
        return get_vector_db_client()
    except HTTPException:
        return None


def get_sync_engine():
    """VACUUM cannot run inside an async transaction; use the sync engine."""
    from open_webui.internal.db import engine

    return engine


async def get_all_user_ids() -> Set[str]:
    """Return all user ids via unordered sequential scan (avoids random UUID heap seeks)."""

    async def _scan():
        t0 = time.perf_counter()
        ids: Set[str] = set()
        async with get_async_db_context() as db:
            result = await db.execute(select(User.id))
            while True:
                rows = result.fetchmany(5000)
                if not rows:
                    break
                _raise_if_cancelled()
                await asyncio.sleep(0)
                for (uid,) in rows:
                    ids.add(str(uid))
        log.info("Loaded %d user ids in %.2fs", len(ids), time.perf_counter() - t0)
        return ids

    return await retry_on_db_lock(_scan)


async def _load_active_user_ids(form_data: PruneDataForm) -> Set[str]:
    if form_data.delete_inactive_users_days is None:
        return await get_all_user_ids()
    all_users, primary_admin_id = await get_user_activity_rows()
    return _active_user_ids_excluding_inactive(
        all_users, form_data, primary_admin_id=primary_admin_id
    )


async def get_user_activity_rows() -> (
    Tuple[list[tuple[str, Optional[str], Optional[int]]], Optional[str]]
):
    """Return ([(id, role, last_active_at)], primary_admin_id) in one unordered sequential scan."""

    async def _scan():
        t0 = time.perf_counter()
        users = []
        primary_admin_id: Optional[str] = None
        earliest_created: Optional[int] = None
        async with get_async_db_context() as db:
            result = await db.execute(
                select(User.id, User.role, User.last_active_at, User.created_at)
            )
            while True:
                rows = result.fetchmany(5000)
                if not rows:
                    break
                _raise_if_cancelled()
                await asyncio.sleep(0)
                for uid, role, last_active_at, created_at in rows:
                    uid_str = str(uid)
                    users.append((uid_str, role, last_active_at))
                    if created_at is not None and (
                        earliest_created is None or created_at < earliest_created
                    ):
                        earliest_created = created_at
                        primary_admin_id = uid_str
        log.info(f"Loaded {len(users)} users in {time.perf_counter() - t0:.2f}s")
        return users, primary_admin_id

    return await retry_on_db_lock(_scan)


async def get_first_user_id() -> Optional[str]:
    """Return the primary admin id (earliest user), matching Open WebUI's delete guard."""

    async def _query():
        async with get_async_db_context() as db:
            uid = (
                await db.execute(select(User.id).order_by(User.created_at).limit(1))
            ).scalar_one_or_none()
            return str(uid) if uid is not None else None

    return await retry_on_db_lock(_query)


async def get_folder_memory_author_ids() -> Set[str]:
    """Return user IDs who authored memories stored inside folders."""

    async def _query():
        async with get_async_db_context() as db:
            result = await db.execute(
                select(Memory.user_id)
                .where(Memory.folder_id.isnot(None), Memory.user_id.isnot(None))
                .distinct()
            )
            return {str(row[0]) for row in result.fetchall()}

    return await retry_on_db_lock(_query)


async def get_memory_ids_by_user(
    active_user_ids: Optional[Set[str]] = None,
    *,
    return_orphan_count: bool = False,
):
    """Return {user_id: {memory_id, ...}} for reconciling memory vector points.

    When active_user_ids is given, the result includes every listed user (with
    at least an empty set) plus any deleted authors who still own folder
    memories, so callers keep those folder-memory vectors and probe them. With
    return_orphan_count=True, deleted authors' account memory IDs are also
    merged into existing result entries so preview counts them once.
    """

    async def _scan():
        result = {}
        orphan_rows = 0
        orphan_account_ids: dict[str, Set[str]] = {}
        preserved_user_ids = (
            {str(uid) for uid in active_user_ids}
            if active_user_ids is not None
            else None
        )
        if preserved_user_ids is not None:
            result = {uid: set() for uid in preserved_user_ids}
        async with get_async_db() as db:
            async for mid, uid, folder_id in stream_rows(
                db, Memory.id, Memory.user_id, Memory.folder_id
            ):
                if uid is None:
                    if folder_id is None and preserved_user_ids is not None:
                        orphan_rows += 1
                    continue
                uid_str = str(uid)
                if preserved_user_ids is not None and uid_str not in preserved_user_ids:
                    if folder_id is not None:
                        result.setdefault(uid_str, set()).add(str(mid))
                    else:
                        orphan_rows += 1
                        if return_orphan_count:
                            orphan_account_ids.setdefault(uid_str, set()).add(str(mid))
                    continue
                result.setdefault(uid_str, set()).add(str(mid))
        if return_orphan_count:
            # Treat deleted users' account rows as known so they are not counted twice.
            for uid_str, account_ids in orphan_account_ids.items():
                if uid_str in result:
                    result[uid_str] |= account_ids
            return result, orphan_rows
        return result

    return await retry_on_db_lock(_scan)


async def get_kb_user_map() -> dict:
    """Return {kb_id: user_id} from the knowledge table using lightweight SQL.

    This replaces Knowledges.get_knowledge_bases() which can OOM on large
    databases because SQLAlchemy eager-loads File objects through the
    knowledge_file relationship, pulling hundreds of MB of JSONB into memory.

    Raises on failure — callers (prune execution) must not proceed with an
    empty preservation set, as that could cause over-deletion.
    """

    async def _scan():
        result = {}
        async with get_async_db() as db:
            async for kb_id, uid in stream_rows(db, Knowledge.id, Knowledge.user_id):
                result[str(kb_id)] = str(uid)
        return result

    return await retry_on_db_lock(_scan)


def _expand_folder_subfolders(
    children_by_parent: dict[str, list[str]], folder_ids: Set[str]
) -> Set[str]:
    seen = set(folder_ids)
    pending = list(folder_ids)
    while pending:
        for child_id in children_by_parent.get(pending.pop(), []):
            if child_id not in seen:
                seen.add(child_id)
                pending.append(child_id)
    return seen


async def _get_folder_ids_with_subfolders(
    db: Optional[AsyncSession], folder_ids: Set[str]
) -> Set[str]:
    """The given folders plus every folder below them, at any depth."""
    children_by_parent = {}
    async for folder_id, parent_id in stream_rows(db, Folder.id, Folder.parent_id):
        if parent_id:
            children_by_parent.setdefault(str(parent_id), []).append(str(folder_id))
    return _expand_folder_subfolders(children_by_parent, folder_ids)


async def get_all_shared_resource_ids(
    resource_types: list[str],
    active_user_ids: Set[str],
    *,
    expand_folders: bool = True,
) -> dict[str, Set[str]]:
    """Batch-load shared resource ids for multiple resource_types."""
    out: dict[str, Set[str]] = {rt: set() for rt in resource_types}
    if AccessGrant is None or not resource_types:
        return out
    try:
        async with get_async_db_context() as db:
            grants = (
                await db.execute(
                    select(
                        AccessGrant.resource_type,
                        AccessGrant.resource_id,
                        AccessGrant.principal_type,
                        AccessGrant.principal_id,
                    ).where(AccessGrant.resource_type.in_(resource_types))
                )
            ).fetchall()
    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"access_grant table does not exist: {e}")
            return out
        raise

    live_ids_by_type: dict[str, Set[str]] = {}
    for model_cls, ptype_name in ((Group, "group"), (Team, "team")):
        if not any(ptype == ptype_name for _rt, _rid, ptype, _pid in grants):
            continue
        try:
            async with get_async_db_context() as lookup_db:
                result = await lookup_db.execute(select(model_cls.id))
                live_ids_by_type[ptype_name] = {
                    str(row[0]) for row in result.fetchall()
                }
        except _TABLE_MISSING_ERRORS as e:
            if not _is_table_missing_error(e):
                raise
            log.debug("%s table does not exist: %s", ptype_name, e)
            live_ids_by_type[ptype_name] = set()

    for rtype, rid, ptype, pid in grants:
        pid_str = str(pid)
        if ptype == "user" and (pid_str == "*" or pid_str in active_user_ids):
            out[rtype].add(str(rid))
        elif ptype in live_ids_by_type and pid_str in live_ids_by_type[ptype]:
            out[rtype].add(str(rid))
        elif ptype == "anyone" and pid_str == "*":
            out[rtype].add(str(rid))
    if expand_folders and "folder" in out and out["folder"]:
        async with get_async_db_context() as db:
            out["folder"] = await _get_folder_ids_with_subfolders(db, out["folder"])
    return out


async def get_shared_resource_ids(
    resource_type: str, active_user_ids: Set[str]
) -> Set[str]:
    """Resource ids of the given type (folders with their subfolders) that a LIVING principal can still reach."""
    return (await get_all_shared_resource_ids([resource_type], active_user_ids))[
        resource_type
    ]


async def get_preserved_kb_ids(
    form_data,
    active_user_ids: Set[str],
    *,
    kb_map: Optional[dict] = None,
    shared_kbs: Optional[Set[str]] = None,
) -> Set[str]:
    """The single KB preservation decision every consumer follows.

    Preserved = owned by a live user, plus ALL ghost KBs when orphaned-KB
    deletion is disabled (the off-flag protects contents, not just the row),
    plus ghost KBs a living principal can still access when the shared
    exemption is on. File references, vector collections, metadata embeddings
    and the deletion loop all consume this one set.
    """
    if kb_map is None:
        kb_map = await get_kb_user_map()
    preserved = {kb_id for kb_id, uid in kb_map.items() if uid in active_user_ids}
    ghost = set(kb_map) - preserved

    if not getattr(form_data, "delete_orphaned_knowledge_bases", True):
        return set(kb_map)

    if ghost and getattr(form_data, "exempt_shared_orphaned_knowledge_bases", True):
        shared = (
            shared_kbs
            if shared_kbs is not None
            else await get_shared_resource_ids("knowledge", active_user_ids)
        )
        kept = ghost & shared
        if kept:
            sample = sorted(kept)[:10]
            log.info(
                f"Keeping {len(kept)} ownerless SHARED knowledge bases "
                f"(exempt_shared_orphaned_knowledge_bases): {sample}"
                f"{' ...' if len(kept) > 10 else ''}"
            )
        preserved |= kept
    return preserved


async def get_preserved_folder_ids(
    form_data: PruneDataForm,
    active_user_ids: Set[str],
    *,
    shared_folders: Optional[Set[str]] = None,
) -> Set[str]:
    """Folders living users own plus shared folders this run keeps, with subfolders (single Folder scan)."""
    seed_folder_ids: Set[str] = set()
    if (
        not form_data.delete_orphaned_folders
        or form_data.exempt_shared_orphaned_folders
    ):
        if shared_folders is not None:
            seed_folder_ids = set(shared_folders)
        else:
            seed_folder_ids = (
                await get_all_shared_resource_ids(
                    ["folder"], active_user_ids, expand_folders=False
                )
            )["folder"]

    children_by_parent: dict[str, list[str]] = {}
    async with get_async_db_context() as db:
        async for folder_id, parent_id, owner_id in stream_rows(
            db, Folder.id, Folder.parent_id, Folder.user_id
        ):
            fid = str(folder_id)
            if parent_id:
                children_by_parent.setdefault(str(parent_id), []).append(fid)
            if str(owner_id) in active_user_ids:
                seed_folder_ids.add(fid)
    return _expand_folder_subfolders(children_by_parent, seed_folder_ids)


async def get_preserved_note_ids(
    form_data: PruneDataForm,
    active_user_ids: Set[str],
    preserved_folder_ids: Set[str],
    *,
    shared_notes: Optional[Set[str]] = None,
) -> Set[str]:
    """Notes to keep: shared while their toggle is on, or in a kept folder."""
    preserved = set()
    if form_data.exempt_shared_orphaned_notes:
        preserved = (
            set(shared_notes)
            if shared_notes is not None
            else await get_shared_resource_ids("note", active_user_ids)
        )
    if not hasattr(Note, "folder_id") or not preserved_folder_ids:
        return preserved

    async with get_async_db_context() as db:
        async for note_id, folder_id in stream_rows(
            db, Note.id, Note.folder_id, filter_clause=Note.folder_id.isnot(None)
        ):
            if str(folder_id) in preserved_folder_ids:
                preserved.add(str(note_id))
    return preserved


def _add_active_storage_path(active_paths: Set[str], path: Any) -> None:
    if isinstance(path, str) and path:
        active_paths.add(path)
        active_paths.add(os.path.normpath(path))
        # Basename covers paths stored before a DATA_DIR/UPLOAD_DIR move.
        basename = re.split(r"[\\/]", path)[-1]
        if basename:
            active_paths.add(basename)


def _collect_snapshot_file_paths(active_paths: Set[str], data: Any) -> None:
    if not isinstance(data, dict):
        return
    files = data.get("files")
    if not isinstance(files, list):
        return
    for entry in files:
        if isinstance(entry, dict):
            _add_active_storage_path(active_paths, entry.get("storage_path"))


async def _collect_artifact_storage_paths(active_paths: Set[str]) -> None:
    # Separate sessions so a missing table cannot abort a caller's transaction on Postgres.
    if Artifact is not None:
        try:
            async with get_async_db_context() as db:
                async for _aid, data, meta in stream_rows(
                    db, Artifact.id, Artifact.data, Artifact.meta
                ):
                    _collect_snapshot_file_paths(active_paths, data)
                    if isinstance(meta, dict):
                        preview = meta.get("preview")
                        if isinstance(preview, dict):
                            _add_active_storage_path(
                                active_paths, preview.get("storage_path")
                            )
        except _TABLE_MISSING_ERRORS as e:
            if not _is_table_missing_error(e):
                raise
            log.debug("artifact table does not exist: %s", e)

    if ArtifactHistory is not None:
        try:
            async with get_async_db_context() as db:
                async for _hid, snapshot in stream_rows(
                    db, ArtifactHistory.id, ArtifactHistory.snapshot
                ):
                    if isinstance(snapshot, dict):
                        _collect_snapshot_file_paths(active_paths, snapshot.get("data"))
        except _TABLE_MISSING_ERRORS as e:
            if not _is_table_missing_error(e):
                raise
            log.debug("artifact_history table does not exist: %s", e)


async def _scan_file_metadata(grace_hours: int) -> dict:
    """Single unordered sequential scan of the file table (avoids random UUID heap seeks)."""
    grace_cutoff = int(time.time()) - max(0, int(grace_hours or 0)) * 3600
    all_ids: Set[str] = set()
    active_paths: Set[str] = set()
    recent_ids: Set[str] = set()
    grace_protected_ids: Set[str] = set()
    async with get_async_db_context() as db:
        result = await db.execute(
            select(File.id, File.path, File.created_at, File.updated_at)
        )
        while True:
            rows = result.fetchmany(5000)
            if not rows:
                break
            _raise_if_cancelled()
            await asyncio.sleep(0)
            for fid, path, created_at, updated_at in rows:
                fid_str = str(fid)
                all_ids.add(fid_str)
                _add_active_storage_path(active_paths, path)
                if created_at is not None and created_at > grace_cutoff:
                    grace_protected_ids.add(fid_str)
                if updated_at is not None and updated_at > grace_cutoff:
                    recent_ids.add(fid_str)
    await _collect_artifact_storage_paths(active_paths)
    return {
        "all_ids": all_ids,
        "active_paths": active_paths,
        "recent_ids": recent_ids,
        "grace_protected_ids": grace_protected_ids,
    }


async def get_all_file_row_ids() -> Set[str]:
    """Return the ids of ALL existing file rows.

    Vector collections must follow file rows exactly like storage bytes do: a
    grace-protected or sweep-deferred row keeps its embeddings, otherwise a
    file uploaded minutes before a prune would survive as row and bytes but
    silently lose its vectors. Raises on failure.
    """
    async with get_async_db_context() as db:
        return {str(fid) async for (fid,) in stream_rows(db, File.id)}


async def get_current_active_kb_ids(form_data: PruneDataForm) -> Set[str]:
    """Preserved KB ids against the current user list."""
    active_user_ids = await get_all_user_ids()
    return await get_preserved_kb_ids(form_data, active_user_ids)


async def get_current_active_ids(
    form_data: PruneDataForm, referenced: dict[str, Set[str]]
) -> Tuple[Set[str], Set[str], Set[str]]:
    """Current (file row, preserved KB plus referenced web page, user) ids for the vector cleanup."""
    active_user_ids = await get_all_user_ids()
    folder_memory_author_ids = await get_folder_memory_author_ids()
    active_kb_ids = await get_preserved_kb_ids(form_data, active_user_ids)
    if "hash_based_collections" not in referenced:  # one reference scan per run
        _, referenced["hash_based_collections"] = await get_active_file_ids(
            active_user_ids=active_user_ids, preserved_kb_ids=active_kb_ids
        )
        _prog_stage("Cleaning vector collections")  # the scan set its own stages
    return (
        await get_all_file_row_ids(),
        active_kb_ids | referenced["hash_based_collections"],
        active_user_ids | folder_memory_author_ids,
    )


def _needed_shared_resource_types(form_data: PruneDataForm) -> list[str]:
    """Resource types whose shared-exemption grants this pass needs to inspect."""
    needed = []
    for rtype, enabled_flag, exempt_flag in (
        (
            "knowledge",
            form_data.delete_orphaned_knowledge_bases,
            getattr(form_data, "exempt_shared_orphaned_knowledge_bases", True),
        ),
        (
            "model",
            form_data.delete_orphaned_models,
            getattr(form_data, "exempt_shared_orphaned_models", True),
        ),
        (
            "prompt",
            form_data.delete_orphaned_prompts,
            getattr(form_data, "exempt_shared_orphaned_prompts", True),
        ),
        (
            "tool",
            form_data.delete_orphaned_tools,
            getattr(form_data, "exempt_shared_orphaned_tools", True),
        ),
        (
            "skill",
            form_data.delete_orphaned_skills,
            getattr(form_data, "exempt_shared_orphaned_skills", True),
        ),
    ):
        if enabled_flag and exempt_flag:
            needed.append(rtype)
    if (form_data.delete_orphaned_notes or form_data.delete_orphaned_folders) and (
        not form_data.delete_orphaned_folders
        or form_data.exempt_shared_orphaned_folders
    ):
        needed.append("folder")
    if form_data.delete_orphaned_notes and form_data.exempt_shared_orphaned_notes:
        needed.append("note")
    return needed


def _blocking_on_loop(coroutine_function: Callable[..., Any]) -> Callable[..., Any]:
    """Blocking version of coroutine_function for the cleaners' worker threads."""
    loop = asyncio.get_running_loop()
    return lambda *args: asyncio.run_coroutine_threadsafe(
        coroutine_function(*args), loop
    ).result()


async def _linked_file_ids_in_batch(db: AsyncSession, file_ids: list[str]) -> Set[str]:
    """Return the subset of file_ids linked by a chat, knowledge base or channel right now."""
    if not file_ids:
        return set()
    linked: Set[str] = set()
    for query in (
        "SELECT DISTINCT cf.file_id FROM chat_file cf JOIN chat c ON c.id = cf.chat_id "
        "WHERE cf.file_id IN :file_ids",
        "SELECT DISTINCT kf.file_id FROM knowledge_file kf JOIN knowledge k ON k.id = kf.knowledge_id "
        "WHERE kf.file_id IN :file_ids",
        "SELECT DISTINCT cf.file_id FROM channel_file cf JOIN channel c ON c.id = cf.channel_id "
        "WHERE cf.file_id IN :file_ids AND (cf.message_id IS NULL "
        "OR EXISTS (SELECT 1 FROM message m WHERE m.id = cf.message_id))",
    ):
        result = await db.execute(
            text(query).bindparams(bindparam("file_ids", expanding=True)),
            {"file_ids": file_ids},
        )
        for (fid,) in result.fetchall():
            if fid:
                linked.add(str(fid))
    return linked


async def _owner_is_gone(
    owner_id,
    active_user_ids: Set[str],
    owner_checks: dict[str, bool],
    db: Optional[AsyncSession] = None,
) -> bool:
    """True when the owner is in neither the snapshot nor the current user list."""
    if owner_id is None:
        return True
    owner_id = str(owner_id)
    if owner_id in active_user_ids:
        return False
    if owner_id not in owner_checks:

        async def _exists():
            async with get_async_db_context(db) as session:
                row = (
                    await session.execute(
                        select(User.id).where(User.id == owner_id).limit(1)
                    )
                ).first()
                return row is None

        owner_checks[owner_id] = await retry_on_db_lock(_exists)
    return owner_checks[owner_id]


async def get_kb_file_ids(kb_ids: Set[str]) -> dict:
    """Return {kb_id: file ids linked in knowledge_file} for the given KBs."""
    kb_file_ids = {kb_id: set() for kb_id in kb_ids}

    async def _scan():
        async with get_async_db_context() as db:
            # The run's junction cleanup already removes links to deleted files; this keeps the preview in step
            existing_file_links = KnowledgeFile.file_id.in_(select(File.id))
            _prog_stage(
                "Scanning knowledge base links",
                await _count_rows(db, KnowledgeFile, existing_file_links),
            )
            async for _row_id, kb_id, file_id in stream_rows(
                db,
                KnowledgeFile.id,
                KnowledgeFile.knowledge_id,
                KnowledgeFile.file_id,
                filter_clause=existing_file_links,
            ):
                _prog_tick()
                linked = kb_file_ids.get(str(kb_id))
                if linked is not None and file_id:
                    linked.add(str(file_id))

    await retry_on_db_lock(_scan)
    return kb_file_ids


async def get_recent_file_ids(grace_hours: int) -> Set[str]:
    """File rows touched inside the grace window: a file is embedded (and updated) before it is linked."""
    grace_cutoff = int(time.time()) - grace_hours * 3600
    async with get_async_db_context() as db:
        _prog_stage("Scanning recently touched files", await _count_rows(db, File))
        recent = set()
        async for (fid,) in stream_rows(
            db, File.id, filter_clause=File.updated_at > grace_cutoff
        ):
            _prog_tick()
            recent.add(str(fid))
        return recent


async def get_stale_kb_file_ids(
    vector_cleaner,
    active_kb_ids: Set[str],
    grace_hours: int,
    *,
    recent_file_ids: Optional[Set[str]] = None,
) -> dict:
    """Return {kb_id: file ids} whose chunks sit in the KB collection without a knowledge_file link."""
    # Vector snapshot first: a file is embedded before it is linked, and the
    # grace window covers the touch that lands between the two.
    _prog_stage("Reading knowledge base embeddings", len(active_kb_ids))
    present = await asyncio.to_thread(vector_cleaner.present_kb_file_ids, active_kb_ids)
    kb_file_ids = await get_kb_file_ids(active_kb_ids)
    if recent_file_ids is None:
        recent_file_ids = await get_recent_file_ids(grace_hours)
    stale = {}
    for kb_id, file_ids in present.items():
        extra = file_ids - kb_file_ids[kb_id] - recent_file_ids
        if extra:
            stale[kb_id] = extra
    return stale


def _dangling_row_statement(
    table: str, column: str, parent_table: str
) -> Tuple[str, str]:
    """(table, DELETE of rows whose column points at a missing parent row)."""
    return (
        table,
        f"DELETE FROM {table} WHERE NOT EXISTS "
        f"(SELECT 1 FROM {parent_table} parent WHERE parent.id = {table}.{column})",
    )


async def cleanup_dangling_junction_rows() -> int:
    """Delete junction rows whose parent or file is gone.

    SQLite never enforces the declared ON DELETE CASCADE (Open WebUI does not
    set PRAGMA foreign_keys), so chat/KB/channel deletions strand junction
    rows. Stale chat_file rows are worse than cruft: the reference scan would
    trust them and pin deleted chats' attachments as active forever.
    """
    deleted = 0
    statements = [
        _dangling_row_statement("chat_file", "chat_id", "chat"),
        _dangling_row_statement("knowledge_file", "knowledge_id", "knowledge"),
        _dangling_row_statement("channel_file", "channel_id", "channel"),
        _dangling_row_statement("chat_file", "file_id", "file"),
        _dangling_row_statement("knowledge_file", "file_id", "file"),
        _dangling_row_statement("channel_file", "file_id", "file"),
        # On SQLite, Open WebUI's message delete keeps the row, pinning the attachment forever
        (
            "channel_file",
            "DELETE FROM channel_file WHERE message_id IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM message WHERE message.id = channel_file.message_id)",
        ),
        _dangling_row_statement("knowledge_directory", "knowledge_id", "knowledge"),
        _dangling_row_statement("channel_member", "channel_id", "channel"),
        _dangling_row_statement("channel_webhook", "channel_id", "channel"),
        # On SQLite, chats deleted with their folder leave share snapshots behind
        _dangling_row_statement("shared_chat", "chat_id", "chat"),
    ]
    async with get_async_db_context() as db:
        for table, stmt in statements:
            try:
                async with db.begin_nested():
                    result = await db.execute(text(stmt))
                await db.commit()
                if result.rowcount and result.rowcount > 0:
                    deleted += result.rowcount
                    log.info(f"Deleted {result.rowcount} dangling {table} rows")
            except _TABLE_MISSING_ERRORS as e:
                if _is_table_missing_error(e):
                    log.debug(f"{table} hygiene skipped (table missing): {e}")
                else:
                    raise
    return deleted


def _is_inactive_user(
    user,
    cutoff_time: int,
    exempt_admin: bool,
    exempt_pending: bool,
    primary_admin_id: Optional[str] = None,
) -> bool:
    """The inactive-user rule, shared by count, delete and preview."""
    if isinstance(user, tuple):
        uid, role, last_active_at = user
    else:
        uid, role, last_active_at = user.id, user.role, user.last_active_at
    if primary_admin_id is not None and str(uid) == primary_admin_id:
        return False
    if exempt_admin and role == "admin":
        return False
    if exempt_pending and role == "pending":
        return False
    if last_active_at is None:
        return False
    return last_active_at < cutoff_time


def _inactive_user_sql_conditions(
    cutoff_time: int,
    exempt_admin: bool,
    exempt_pending: bool,
    primary_admin_id: Optional[str] = None,
) -> list:
    conditions = [User.last_active_at.isnot(None), User.last_active_at < cutoff_time]
    if primary_admin_id is not None:
        conditions.append(User.id != primary_admin_id)
    if exempt_admin:
        conditions.append(or_(User.role != "admin", User.role == None))
    if exempt_pending:
        conditions.append(or_(User.role != "pending", User.role == None))
    return conditions


def _active_user_ids_excluding_inactive(
    all_users: list,
    form_data: PruneDataForm,
    primary_admin_id: Optional[str] = None,
) -> Set[str]:
    """Current user ids minus the users the inactive-user rule would delete."""
    if form_data.delete_inactive_users_days is None:
        return {str(u[0] if isinstance(u, tuple) else u.id) for u in all_users}
    cutoff_time = int(time.time()) - form_data.delete_inactive_users_days * 86400
    return {
        str(u[0] if isinstance(u, tuple) else u.id)
        for u in all_users
        if not _is_inactive_user(
            u,
            cutoff_time,
            form_data.exempt_admin_users,
            form_data.exempt_pending_users,
            primary_admin_id=primary_admin_id,
        )
    }


async def count_inactive_users(
    inactive_days: Optional[int],
    exempt_admin: bool,
    exempt_pending: bool,
    all_users=None,
    primary_admin_id: Optional[str] = None,
) -> int:
    """Count users that would be deleted for inactivity.

    Args:
        inactive_days: Number of days of inactivity before deletion
        exempt_admin: Whether to exempt admin users
        exempt_pending: Whether to exempt pending users
        all_users: Optional pre-fetched list of users to avoid duplicate queries
    """
    if inactive_days is None:
        return 0

    cutoff_time = int(time.time()) - (inactive_days * 86400)
    count = 0

    try:
        if primary_admin_id is None:
            primary_admin_id = await get_first_user_id()
        if all_users is not None:
            for user in all_users:
                if _is_inactive_user(
                    user,
                    cutoff_time,
                    exempt_admin,
                    exempt_pending,
                    primary_admin_id=primary_admin_id,
                ):
                    count += 1
            return count

        conditions = _inactive_user_sql_conditions(
            cutoff_time, exempt_admin, exempt_pending, primary_admin_id=primary_admin_id
        )
        async with get_async_db_context() as db:
            result = await db.execute(
                select(func.count(User.id)).where(and_(*conditions))
            )
            return result.scalar_one_or_none() or 0
    except Exception as e:
        log.debug(f"Error counting inactive users: {e}")

    return count


async def count_old_chats(
    days: Optional[int],
    exempt_archived: bool,
    exempt_in_folders: bool,
    exempt_pinned: bool = False,
    timer_parent_ids: Optional[Set[str]] = None,
) -> int:
    """Count chats that would be deleted by age.

    Uses a SQL COUNT query instead of loading full ORM objects,
    avoiding the expensive deserialization of large JSONB chat columns.
    """
    if days is None:
        return 0

    cutoff_time = int(time.time()) - (days * 86400)

    try:
        async with get_async_db_context() as db:
            if timer_parent_ids is None:
                timer_parent_ids = await _get_timer_parent_chat_ids(db)
            conditions = [_old_chat_filter(cutoff_time, timer_parent_ids)]

            if exempt_archived:
                conditions.append(or_(Chat.archived == False, Chat.archived == None))

            if exempt_pinned and hasattr(Chat, "pinned"):
                conditions.append(or_(Chat.pinned == False, Chat.pinned == None))

            if exempt_in_folders:
                folder_conditions = []
                if hasattr(Chat, "folder_id"):
                    folder_conditions.append(Chat.folder_id == None)
                if folder_conditions:
                    conditions.append(and_(*folder_conditions))

            result = await db.execute(
                select(func.count(Chat.id)).where(and_(*conditions))
            )
            return result.scalar_one_or_none() or 0
    except Exception as e:
        log.debug(f"Error counting old chats: {e}")
        return 0


async def _get_timer_parent_chat_ids(db: AsyncSession) -> Optional[Set[str]]:
    """Pre-fetch parent_chat_ids of pending timers; returns None on error so callers fall back safely."""
    parent_ids: Set[str] = set()
    try:
        result = await db.execute(select(Chat.meta).where(Chat.timer_at.isnot(None)))
        for (meta,) in result.fetchall():
            if isinstance(meta, dict) and meta.get("parent_chat_id"):
                parent_ids.add(str(meta["parent_chat_id"]))
        return parent_ids
    except Exception as e:
        log.warning(
            f"Error loading timer parent chats, falling back to SQL subquery: {e}"
        )
        return None


async def _delete_chats_batch(db: AsyncSession, chat_ids: list[str]) -> int:
    """Delete a batch of chats and their dependent rows in one transaction, with per-chat fallback."""
    if not chat_ids:
        return 0
    try:
        id_subquery = select(Chat.id).where(Chat.id.in_(chat_ids))
        if AutomationRun is not None:
            try:
                async with db.begin_nested():
                    await db.execute(
                        update(AutomationRun)
                        .where(AutomationRun.chat_id.in_(chat_ids))
                        .values(chat_id=None)
                    )
            except _TABLE_MISSING_ERRORS as e:
                if not _is_table_missing_error(e):
                    raise
        recipients = None
        if delete_resource_comments is not None:
            try:
                async with db.begin_nested():
                    recipients = await delete_resource_comments(
                        "chat", id_subquery, db=db
                    )
            except _TABLE_MISSING_ERRORS as e:
                if not _is_table_missing_error(e):
                    raise
        await db.execute(delete(ChatMessage).where(ChatMessage.chat_id.in_(chat_ids)))
        if delete_resource_tags is not None:
            await delete_resource_tags("chat", id_subquery, db)
        if ChatViewState is not None:
            try:
                async with db.begin_nested():
                    await db.execute(
                        delete(ChatViewState).where(ChatViewState.chat_id.in_(chat_ids))
                    )
            except _TABLE_MISSING_ERRORS as e:
                if not _is_table_missing_error(e):
                    raise
        await db.execute(delete(ChatFile).where(ChatFile.chat_id.in_(chat_ids)))
        if SharedChat is not None:
            try:
                async with db.begin_nested():
                    await db.execute(
                        delete(SharedChat).where(SharedChat.chat_id.in_(chat_ids))
                    )
            except _TABLE_MISSING_ERRORS as e:
                if not _is_table_missing_error(e):
                    raise
        result = await db.execute(delete(Chat).where(Chat.id.in_(chat_ids)))
        await db.commit()
        if recipients and emit_changes is not None:
            try:
                await emit_changes(recipients)
            except Exception as e:
                log.debug(f"Error emitting comment change notifications: {e}")
        return result.rowcount or 0
    except PruneCancelled:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        if len(chat_ids) == 1:
            log.error(f"Error deleting chat {chat_ids[0]}: {e}")
            return 0
        log.warning(f"Batch chat delete failed, falling back per chat: {e}")
        deleted = 0
        for cid in chat_ids:
            _raise_if_cancelled()
            deleted += await _delete_chats_batch(db, [cid])
        return deleted


async def _stream_old_chat_ids(
    db: AsyncSession, filter_clause: Any, batch_size: int = 5000
):
    """Keyset-paginate old chats on (Chat.updated_at, Chat.id) to range-scan the updated_at index."""
    base_stmt = (
        select(Chat.updated_at, Chat.id)
        .where(Chat.updated_at.isnot(None), filter_clause)
        .order_by(Chat.updated_at, Chat.id)
    )
    last_ts = None
    last_id = None
    while True:
        stmt = base_stmt
        if last_ts is not None:
            stmt = stmt.where(
                or_(
                    Chat.updated_at > last_ts,
                    and_(Chat.updated_at == last_ts, Chat.id > last_id),
                )
            )
        batch = (await db.execute(stmt.limit(batch_size))).fetchall()
        if not batch:
            break
        await _scan_pace(len(batch))
        for ts, cid in batch:
            yield cid
        last_ts, last_id = batch[-1]
        if len(batch) < batch_size:
            break


def _old_chat_filter(cutoff_time: int, timer_parent_ids: Optional[Set[str]] = None):
    """Chats idle since cutoff_time, except pending timers and their chats."""
    conditions = [
        Chat.updated_at < cutoff_time,
        or_(Chat.last_read_at == None, Chat.last_read_at < cutoff_time),
        Chat.timer_at == None,
    ]
    if timer_parent_ids is None or len(timer_parent_ids) > 400:
        timer_chat = aliased(Chat)
        conditions.append(
            ~select(timer_chat.id)
            .where(
                timer_chat.timer_at != None,
                timer_chat.user_id == Chat.user_id,
                timer_chat.meta["parent_chat_id"].as_string() == Chat.id,
            )
            .exists()
        )
    elif timer_parent_ids:
        conditions.append(Chat.id.notin_(list(timer_parent_ids)))
    return and_(*conditions)


def _knowledge_age_column(age_field: str):
    """Resolve the timestamp column used for KB age comparisons."""
    return Knowledge.updated_at if age_field == "updated_at" else Knowledge.created_at


def _not_deleted_by_age_rules(
    table, form_data: PruneDataForm, timer_parent_ids: Optional[Set[str]] = None
):
    """Filter for rows the age rules leave to the orphan sweep."""
    kb_days = form_data.delete_knowledge_bases_older_than_days or 0
    if table is Chat and form_data.days is not None:
        conditions = [
            _old_chat_filter(
                int(time.time()) - form_data.days * 86400, timer_parent_ids
            )
        ]
        if form_data.exempt_archived_chats:
            conditions.append(or_(Chat.archived == False, Chat.archived == None))
        if form_data.exempt_pinned_chats and hasattr(Chat, "pinned"):
            conditions.append(or_(Chat.pinned == False, Chat.pinned == None))
        if form_data.exempt_chats_in_folders and hasattr(Chat, "folder_id"):
            conditions.append(Chat.folder_id == None)
    elif table is Knowledge and kb_days > 0:
        age_column = _knowledge_age_column(form_data.knowledge_bases_age_field)
        conditions = [age_column < int(time.time()) - kb_days * 86400]
    else:
        return true()
    # The age columns are nullable, and a NULL age is not old to the age delete
    return not_(func.coalesce(and_(*conditions), False))


async def count_old_knowledge_bases(
    days: Optional[int], age_field: str = "created_at"
) -> int:
    """Count knowledge bases that would be deleted by age.

    age_field selects the timestamp: 'created_at' (default) or 'updated_at'.
    This is a retention policy: it targets live, owned, in-use KBs, not orphans.
    """
    # days<=0 would set the cutoff to now and match every KB; never retention-all
    if not days or days <= 0:
        return 0

    cutoff_time = int(time.time()) - (days * 86400)
    age_col = _knowledge_age_column(age_field)

    try:
        async with get_async_db_context() as db:
            result = await db.execute(
                select(func.count(Knowledge.id)).where(age_col < cutoff_time)
            )
            return result.scalar_one_or_none() or 0
    except Exception as e:
        log.debug(f"Error counting old knowledge bases: {e}")
        return 0


def _knowledge_base_ref_id(entry) -> Optional[str]:
    """The KB id a model knowledge entry points at, else None."""
    if not isinstance(entry, dict) or "collection_name" in entry or not entry.get("id"):
        return None
    if entry.get("type", "collection") != "collection":
        return None
    return str(entry["id"])


async def _dereference_knowledge_from_models() -> int:
    """Strip KBs that no longer exist from every model's meta.knowledge list.

    Mirrors Open WebUI's delete_knowledge_by_id router so deleted KBs do
    not leave dangling references in workspace models. Best-effort: a failure
    here never blocks the pass.
    """
    updated = 0
    try:
        async with get_async_db() as db:
            existing_kb_ids = {
                str(kb_id) async for (kb_id,) in stream_rows(db, Knowledge.id)
            }
            async for mid, meta in stream_rows(db, Model.id, Model.meta):
                if not isinstance(meta, dict):
                    continue
                kb_list = meta.get("knowledge")
                if not isinstance(kb_list, list) or not kb_list:
                    continue
                referenced_kb_ids = {
                    kb_id for kb_id in map(_knowledge_base_ref_id, kb_list) if kb_id
                }
                missing_kb_ids = referenced_kb_ids - existing_kb_ids
                if not missing_kb_ids:
                    continue
                # Reread right before writing so an edit made during the run is kept
                result = await db.execute(select(Model.meta).where(Model.id == mid))
                meta = result.scalar_one_or_none()
                kb_list = meta.get("knowledge") if isinstance(meta, dict) else None
                if not isinstance(kb_list, list):
                    continue
                new_list = [
                    k
                    for k in kb_list
                    if _knowledge_base_ref_id(k) not in missing_kb_ids
                ]
                if len(new_list) != len(kb_list):
                    new_meta = dict(meta)
                    new_meta["knowledge"] = new_list
                    await db.execute(
                        update(Model).where(Model.id == mid).values(meta=new_meta)
                    )
                    updated += 1
                    await db.commit()
                    await _pace()
        if updated:
            log.info(f"De-referenced deleted knowledge bases from {updated} models")
    except Exception as e:
        log.warning(f"Failed to de-reference knowledge bases from models: {e}")
    return updated


async def delete_old_knowledge_bases(
    days: Optional[int], vector_cleaner, age_field: str = "created_at"
) -> int:
    """Delete knowledge bases older than `days`, by created_at (default) or updated_at.

    DANGER: deletes live, owned, in-use KBs regardless of whether the owner
    still exists — a retention policy, not orphan cleanup. Mirrors Open WebUI's
    own KB deletion: drops the KB vector collection and the KB row; the pass
    then removes it from any model's meta.knowledge. The KB's now-unreferenced
    files are reclaimed by the normal orphan sweep that runs afterwards.
    """
    # days<=0 would delete every KB (see count_old_knowledge_bases)
    if not days or days <= 0:
        return 0

    cutoff_time = int(time.time()) - (days * 86400)
    age_col = _knowledge_age_column(age_field)
    deleted = 0
    deleted_ids = []

    try:
        async with get_async_db() as db:
            async for (kb_id,) in stream_rows(
                db, Knowledge.id, filter_clause=(age_col < cutoff_time)
            ):
                _prog_tick()
                try:
                    if vector_cleaner is not None:
                        await asyncio.to_thread(vector_cleaner.delete_collection, kb_id)
                except Exception as e:
                    log.warning(
                        f"Failed to delete vector collection for KB {kb_id}: {e}"
                    )
                await Knowledges.delete_knowledge_by_id(kb_id, db=db)
                deleted_ids.append(str(kb_id))
                deleted += 1
                await db.commit()
                await _pace()
    except Exception as e:
        log.error(f"Error deleting old knowledge bases: {e}")

    if deleted_ids:
        # Remove each KB's metadata embedding from the shared KB-search
        # collection (mirrors Open WebUI's own KB deletion). Best-effort.
        try:
            if vector_cleaner is not None:
                await asyncio.to_thread(vector_cleaner.delete_kb_metadata, deleted_ids)
        except Exception as e:
            log.warning(f"Failed to delete KB metadata embeddings: {e}")
        log.info(
            f"Deleted {deleted} knowledge bases older than {days} days (by {age_field})"
        )
    return deleted


async def _distinct_orphan_user_ids(
    db: AsyncSession, user_id_col, active_user_ids: Set[str]
) -> Tuple[list[str], bool]:
    """Return (orphan_non_null_user_ids, has_null_owner) via DISTINCT user_id index scan."""
    result = await db.execute(select(user_id_col).distinct())
    orphan_uids = []
    has_null = False
    for (uid,) in result.fetchall():
        if uid is None:
            has_null = True
        elif str(uid) not in active_user_ids:
            orphan_uids.append(str(uid))
    return orphan_uids, has_null


async def _stream_orphan_rows_by_owner(
    db: AsyncSession,
    table_cls,
    user_id_col,
    active_user_ids: Set[str],
    extra_cols=(),
    extra_filter=None,
):
    """Stream only rows whose user_id is NULL or not in active_user_ids, using user_id index."""
    orphan_uids, has_null = await _distinct_orphan_user_ids(
        db, user_id_col, active_user_ids
    )
    if not orphan_uids and not has_null:
        return
    cols = (table_cls.id, user_id_col, *extra_cols)
    if has_null:
        f = user_id_col.is_(None)
        if extra_filter is not None:
            f = and_(f, extra_filter)
        async for row in stream_rows(db, *cols, filter_clause=f):
            yield row
    for i in range(0, len(orphan_uids), 500):
        chunk = orphan_uids[i : i + 500]
        f = user_id_col.in_(chunk)
        if extra_filter is not None:
            f = and_(f, extra_filter)
        async for row in stream_rows(db, *cols, filter_clause=f):
            yield row


async def count_orphaned_records(
    form_data: PruneDataForm,
    active_file_ids: Set[str],
    active_user_ids: Set[str],
    *,
    file_meta: Optional[dict] = None,
    shared_by_type: Optional[dict] = None,
    timer_parent_ids: Optional[Set[str]] = None,
) -> dict:
    """Count orphaned database records that would be deleted."""
    counts = {
        "chats": 0,
        "files": 0,
        "tools": 0,
        "functions": 0,
        "prompts": 0,
        "knowledge_bases": 0,
        "models": 0,
        "notes": 0,
        "skills": 0,
        "folders": 0,
        "chat_messages": 0,
        "automations": 0,
        "automation_runs": 0,
        "channels": 0,
        "channel_messages": 0,
        "folder_memories": 0,
    }

    try:
        async with get_async_db_context() as db:
            # Reference-only and grace-aware, byte-for-byte matching the execute sweep
            _prog_stage("Counting orphaned files")
            if file_meta is not None:
                counts["files"] = len(
                    file_meta["all_ids"]
                    - file_meta["grace_protected_ids"]
                    - active_file_ids
                )
            else:
                orphaned_file_count = 0
                grace_cutoff = (
                    int(time.time())
                    - max(0, int(getattr(form_data, "orphan_file_grace_hours", 0) or 0))
                    * 3600
                )
                async for (fid,) in stream_rows(
                    db,
                    File.id,
                    filter_clause=or_(
                        File.created_at.is_(None), File.created_at <= grace_cutoff
                    ),
                ):
                    _prog_tick()
                    if str(fid) not in active_file_ids:
                        orphaned_file_count += 1
                counts["files"] = orphaned_file_count

            # Count other orphaned records by user ownership
            _table_flag_map = [
                ("chats", Chat, Chat.user_id, form_data.delete_orphaned_chats),
                ("tools", Tool, Tool.user_id, form_data.delete_orphaned_tools),
                (
                    "functions",
                    Function,
                    Function.user_id,
                    form_data.delete_orphaned_functions,
                ),
                ("prompts", Prompt, Prompt.user_id, form_data.delete_orphaned_prompts),
                (
                    "knowledge_bases",
                    Knowledge,
                    Knowledge.user_id,
                    form_data.delete_orphaned_knowledge_bases,
                ),
                ("models", Model, Model.user_id, form_data.delete_orphaned_models),
                ("notes", Note, Note.user_id, form_data.delete_orphaned_notes),
                ("skills", Skill, Skill.user_id, form_data.delete_orphaned_skills),
                ("folders", Folder, Folder.user_id, form_data.delete_orphaned_folders),
            ]

            if shared_by_type is None:
                shared_by_type = await get_all_shared_resource_ids(
                    _needed_shared_resource_types(form_data),
                    active_user_ids,
                    expand_folders=False,
                )

            _shared_exempt = {}
            for cnt_key, rtype, enabled_flag, exempt_flag in (
                (
                    "knowledge_bases",
                    "knowledge",
                    form_data.delete_orphaned_knowledge_bases,
                    getattr(form_data, "exempt_shared_orphaned_knowledge_bases", True),
                ),
                (
                    "models",
                    "model",
                    form_data.delete_orphaned_models,
                    getattr(form_data, "exempt_shared_orphaned_models", True),
                ),
                (
                    "prompts",
                    "prompt",
                    form_data.delete_orphaned_prompts,
                    getattr(form_data, "exempt_shared_orphaned_prompts", True),
                ),
                (
                    "tools",
                    "tool",
                    form_data.delete_orphaned_tools,
                    getattr(form_data, "exempt_shared_orphaned_tools", True),
                ),
                (
                    "skills",
                    "skill",
                    form_data.delete_orphaned_skills,
                    getattr(form_data, "exempt_shared_orphaned_skills", True),
                ),
            ):
                if enabled_flag and exempt_flag:
                    _shared_exempt[cnt_key] = shared_by_type.get(rtype, set())
            preserved_folder_ids = set()
            if form_data.delete_orphaned_notes or form_data.delete_orphaned_folders:
                preserved_folder_ids = await get_preserved_folder_ids(
                    form_data,
                    active_user_ids,
                    shared_folders=shared_by_type.get("folder"),
                )
            if form_data.delete_orphaned_notes:
                _shared_exempt["notes"] = await get_preserved_note_ids(
                    form_data,
                    active_user_ids,
                    preserved_folder_ids,
                    shared_notes=shared_by_type.get("note"),
                )
            if form_data.delete_orphaned_folders:
                _shared_exempt["folders"] = preserved_folder_ids

            if (
                form_data.delete_orphaned_chats
                and form_data.days is not None
                and timer_parent_ids is None
            ):
                timer_parent_ids = await _get_timer_parent_chat_ids(db)

            orphan_folder_ids = set()
            for key, table_cls, user_id_col, enabled in _table_flag_map:
                if not enabled:
                    continue
                _prog_stage(f"Counting orphaned {key.replace('_', ' ')}")
                not_aged_out = _not_deleted_by_age_rules(
                    table_cls, form_data, timer_parent_ids=timer_parent_ids
                )
                exempt_ids = _shared_exempt.get(key, set())
                n = 0
                async for _rid, _row_uid in _stream_orphan_rows_by_owner(
                    db,
                    table_cls,
                    user_id_col,
                    active_user_ids,
                    extra_filter=not_aged_out,
                ):
                    _prog_tick()
                    if str(_rid) not in exempt_ids:
                        n += 1
                        if key == "folders":
                            orphan_folder_ids.add(str(_rid))
                counts[key] = n

            # Execute deletes the memories filed in these folders with them
            if orphan_folder_ids and hasattr(Memories, "delete_memories_by_folder_ids"):
                _prog_stage("Counting memories in deleted folders")
                orphan_folder_list = list(orphan_folder_ids)
                for i in range(0, len(orphan_folder_list), 500):
                    chunk = orphan_folder_list[i : i + 500]
                    async for (_mid,) in stream_rows(
                        db,
                        Memory.id,
                        filter_clause=Memory.folder_id.in_(chunk),
                    ):
                        _prog_tick()
                        counts["folder_memories"] += 1

            # Count orphaned chat_messages (chat_id references a chat that no longer exists)
            if form_data.delete_orphaned_chat_messages:
                _prog_stage("Counting orphaned chat messages")
                try:
                    result = await db.execute(
                        select(func.count(ChatMessage.id)).where(
                            ~select(Chat.id)
                            .where(Chat.id == ChatMessage.chat_id)
                            .exists()
                        )
                    )
                    counts["chat_messages"] = result.scalar_one_or_none() or 0
                except _TABLE_MISSING_ERRORS as e:
                    if _is_table_missing_error(e):
                        log.debug(f"chat_message table does not exist: {e}")
                    else:
                        raise

            # Count orphaned automations and their runs
            if form_data.delete_orphaned_automations and Automation is not None:
                _prog_stage("Counting orphaned automations")
                try:
                    orphaned_auto_count = 0
                    orphaned_auto_ids = set()
                    all_auto_ids = set()
                    async for auto_id, auto_uid in stream_rows(
                        db, Automation.id, Automation.user_id
                    ):
                        all_auto_ids.add(auto_id)
                        if str(auto_uid) not in active_user_ids:
                            orphaned_auto_count += 1
                            orphaned_auto_ids.add(auto_id)
                    counts["automations"] = orphaned_auto_count
                except _TABLE_MISSING_ERRORS as e:
                    if _is_table_missing_error(e):
                        log.debug(f"automation table does not exist: {e}")
                        orphaned_auto_ids = set()
                        all_auto_ids = set()
                    else:
                        raise

                if AutomationRun is not None:
                    try:
                        orphaned_run_count = 0
                        async for _, parent_id in stream_rows(
                            db, AutomationRun.id, AutomationRun.automation_id
                        ):
                            if (
                                parent_id is None
                                or parent_id not in all_auto_ids
                                or parent_id in orphaned_auto_ids
                            ):
                                orphaned_run_count += 1
                        counts["automation_runs"] = orphaned_run_count
                    except _TABLE_MISSING_ERRORS as e:
                        if _is_table_missing_error(e):
                            log.debug(f"automation_run table does not exist: {e}")
                        else:
                            raise

            # Count orphaned channels and channel messages together.
            if (
                form_data.delete_orphaned_channels
                or form_data.delete_orphaned_channel_messages
            ) and Channel is not None:
                _prog_stage("Counting orphaned channels and messages")
                try:
                    all_channel_ids = set()
                    orphan_channel_ids = set()
                    async for ch_id, ch_uid in stream_rows(
                        db, Channel.id, Channel.user_id
                    ):
                        all_channel_ids.add(ch_id)
                        if active_user_ids and str(ch_uid) not in active_user_ids:
                            orphan_channel_ids.add(ch_id)
                    if form_data.delete_orphaned_channels:
                        counts["channels"] = len(orphan_channel_ids)

                    # Exclude messages already counted by age-based channel message pruning
                    msg_filter = Message.channel_id.isnot(None)
                    if form_data.channel_message_max_age_days is not None:
                        cutoff_ns = (
                            int(time.time())
                            - form_data.channel_message_max_age_days * 86400
                        ) * 1_000_000_000
                        msg_filter = and_(
                            msg_filter,
                            not_(
                                func.coalesce(
                                    _old_channel_message_filter(
                                        cutoff_ns,
                                        form_data.exempt_pinned_channel_messages,
                                    ),
                                    False,
                                )
                            ),
                        )

                    reply_columns = (
                        [_orphaned_reply_filter()]
                        if form_data.delete_orphaned_channel_messages
                        else []
                    )
                    n = 0
                    async for _mid, m_ch_id, *orphaned in stream_rows(
                        db,
                        Message.id,
                        Message.channel_id,
                        *reply_columns,
                        filter_clause=msg_filter,
                    ):
                        if form_data.delete_orphaned_channel_messages and (
                            m_ch_id not in all_channel_ids or any(orphaned)
                        ):
                            n += 1
                        elif (
                            form_data.delete_orphaned_channels
                            and m_ch_id in orphan_channel_ids
                        ):
                            n += 1
                    counts["channel_messages"] = n
                except _TABLE_MISSING_ERRORS as e:
                    if _is_table_missing_error(e):
                        log.debug(f"channel/message table does not exist: {e}")
                    else:
                        raise

    except Exception as e:
        log.debug(f"Error counting orphaned records: {e}")

    return counts


async def delete_orphaned_chat_messages() -> int:
    """Delete chat_message rows whose parent chat no longer exists (bounded streaming batches)."""
    try:
        async with get_async_db_context() as db:
            orphan_filter = (
                ~select(Chat.id).where(Chat.id == ChatMessage.chat_id).exists()
            )
            deleted = 0
            batch: list = []
            async for (cm_id,) in stream_rows(
                db, ChatMessage.id, filter_clause=orphan_filter, batch_size=500
            ):
                batch.append(cm_id)
                if len(batch) >= 500:
                    result = await db.execute(
                        delete(ChatMessage).where(ChatMessage.id.in_(batch))
                    )
                    deleted += result.rowcount or 0
                    _prog_tick(len(batch))
                    await db.commit()
                    await _pace(len(batch))
                    batch.clear()
            if batch:
                result = await db.execute(
                    delete(ChatMessage).where(ChatMessage.id.in_(batch))
                )
                deleted += result.rowcount or 0
                _prog_tick(len(batch))
                await db.commit()
                await _pace(len(batch))

            if deleted > 0:
                log.info(f"Deleted {deleted} orphaned chat_message rows")
            return deleted
    except Exception as e:
        log.error(f"Error deleting orphaned chat_messages: {e}")
        return 0


async def _delete_channel_messages_by_ids(
    db, message_ids: list, *, tick_progress: bool = True
) -> int:
    """Delete channel `message` rows plus their reactions and channel_file links.

    SQLite-safe (does not rely on FK CASCADE). The attached files themselves are
    cleaned afterwards by the orphaned-file / upload / vector pass, which already
    scans message.data and so drops anything no longer referenced.
    """
    if not message_ids:
        return 0
    deleted = 0
    batch_size = 500
    for i in range(0, len(message_ids), batch_size):
        batch = message_ids[i : i + batch_size]
        if MessageReaction is not None:
            await db.execute(
                delete(MessageReaction).where(MessageReaction.message_id.in_(batch))
            )
        if ChannelFile is not None:
            await db.execute(
                delete(ChannelFile).where(ChannelFile.message_id.in_(batch))
            )
        result = await db.execute(delete(Message).where(Message.id.in_(batch)))
        deleted += result.rowcount or 0
        if tick_progress:
            _prog_tick(len(batch))
        await db.commit()
        await _pace(len(batch))
    return deleted


def _is_unpinned(message):
    return or_(message.is_pinned == False, message.is_pinned == None)


def _old_channel_message_filter(cutoff_ns: int, exempt_pinned: bool):
    """Build the WHERE clause for age-based channel message pruning, replies of old thread parents included."""
    skip_pinned = exempt_pinned and hasattr(Message, "is_pinned")
    thread_parent = aliased(Message)
    thread_parent_conditions = [
        thread_parent.id == Message.parent_id,
        thread_parent.created_at < cutoff_ns,
    ]
    if skip_pinned:
        thread_parent_conditions.append(_is_unpinned(thread_parent))
    # Postgres, 1.5M old rows: an IN subquery timed out after 60s, this EXISTS took 0.31s
    old_thread_parent = (
        select(thread_parent.id).where(*thread_parent_conditions).exists()
    )
    conditions = [
        Message.channel_id.isnot(None),
        Message.created_at.isnot(None),
        or_(Message.created_at < cutoff_ns, old_thread_parent),
    ]
    if skip_pinned:
        conditions.append(_is_unpinned(Message))
    return and_(*conditions)


async def count_old_channel_messages(
    max_age_days: Optional[int], exempt_pinned: bool = True
) -> int:
    """Count channel messages older than max_age_days, plus newer replies of old thread parents (created_at is ns)."""
    if max_age_days is None or Message is None:
        return 0
    cutoff_ns = (int(time.time()) - max_age_days * 86400) * 1_000_000_000
    try:
        async with get_async_db_context() as db:
            result = await db.execute(
                select(func.count(Message.id)).where(
                    _old_channel_message_filter(cutoff_ns, exempt_pinned)
                )
            )
            return result.scalar_one_or_none() or 0
    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"message table does not exist: {e}")
            return 0
        raise
    except Exception as e:
        log.debug(f"Error counting old channel messages: {e}")
        return 0


async def delete_old_channel_messages(
    max_age_days: Optional[int], exempt_pinned: bool = True
) -> int:
    """Delete channel messages older than max_age_days, plus newer replies of old thread parents. Pinned messages exempt by default."""
    if max_age_days is None or Message is None:
        return 0
    cutoff_ns = (int(time.time()) - max_age_days * 86400) * 1_000_000_000
    try:
        async with get_async_db_context() as db:
            old_filter = _old_channel_message_filter(cutoff_ns, exempt_pinned)
            deleted = 0
            batch: list = []
            async for (msg_id,) in stream_rows(
                db, Message.id, filter_clause=old_filter, batch_size=500
            ):
                batch.append(msg_id)
                if len(batch) >= 500:
                    deleted += await _delete_channel_messages_by_ids(db, batch)
                    batch.clear()
            if batch:
                deleted += await _delete_channel_messages_by_ids(db, batch)
            if deleted > 0:
                log.info(
                    f"Deleted {deleted} channel messages older than {max_age_days} days or in an old thread"
                )
            return deleted
    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"message table does not exist: {e}")
            return 0
        raise
    except Exception as e:
        log.error(f"Error deleting old channel messages: {e}")
        return 0


def _orphaned_reply_filter():
    """Unpinned replies whose thread parent is gone; pinned ones still show in the pinned list."""
    thread_parent = aliased(Message)
    conditions = [
        Message.parent_id.isnot(None),
        ~select(thread_parent.id).where(thread_parent.id == Message.parent_id).exists(),
    ]
    if hasattr(Message, "is_pinned"):
        conditions.append(_is_unpinned(Message))
    return and_(*conditions)


def _orphaned_channel_message_filter():
    """Channel messages whose channel is gone, plus orphaned thread replies."""
    return and_(
        Message.channel_id.isnot(None),
        or_(
            ~select(Channel.id).where(Channel.id == Message.channel_id).exists(),
            _orphaned_reply_filter(),
        ),
    )


async def delete_orphaned_channel_messages() -> int:
    """Delete channel messages whose channel or thread parent no longer exists."""
    if Message is None or Channel is None:
        return 0
    try:
        async with get_async_db_context() as db:
            orphan_filter = _orphaned_channel_message_filter()
            deleted = 0
            batch: list = []
            async for (msg_id,) in stream_rows(
                db, Message.id, filter_clause=orphan_filter, batch_size=500
            ):
                batch.append(msg_id)
                if len(batch) >= 500:
                    deleted += await _delete_channel_messages_by_ids(db, batch)
                    batch.clear()
            if batch:
                deleted += await _delete_channel_messages_by_ids(db, batch)
            if deleted > 0:
                log.info(f"Deleted {deleted} orphaned channel messages")
            return deleted
    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"channel/message table does not exist: {e}")
            return 0
        raise
    except Exception as e:
        log.error(f"Error deleting orphaned channel messages: {e}")
        return 0


async def delete_orphaned_channels(active_user_ids: Set[str]) -> int:
    """Delete channels owned by deleted users, plus their messages, reactions,
    members, file links, webhooks and access grants. Attached files are cleaned
    by the later orphaned-file pass. Returns the number of channels deleted."""
    if Channel is None or not active_user_ids:
        return 0
    try:
        async with get_async_db_context() as db:
            orphan_ids = []
            owner_checks = {}
            async for cid, uid in _stream_orphan_rows_by_owner(
                db, Channel, Channel.user_id, active_user_ids
            ):
                if await _owner_is_gone(uid, active_user_ids, owner_checks, db=db):
                    orphan_ids.append(cid)
            if not orphan_ids:
                return 0

            _prog_tick(0, len(orphan_ids))
            deleted_channels = 0
            batch_size = 200
            for i in range(0, len(orphan_ids), batch_size):
                batch = orphan_ids[i : i + batch_size]

                msg_batch: list = []
                async for (msg_id,) in stream_rows(
                    db,
                    Message.id,
                    filter_clause=Message.channel_id.in_(batch),
                    batch_size=500,
                ):
                    msg_batch.append(msg_id)
                    if len(msg_batch) >= 500:
                        await _delete_channel_messages_by_ids(
                            db, msg_batch, tick_progress=False
                        )
                        msg_batch.clear()
                if msg_batch:
                    await _delete_channel_messages_by_ids(
                        db, msg_batch, tick_progress=False
                    )

                if ChannelFile is not None:
                    await db.execute(
                        delete(ChannelFile).where(ChannelFile.channel_id.in_(batch))
                    )
                if ChannelMember is not None:
                    await db.execute(
                        delete(ChannelMember).where(ChannelMember.channel_id.in_(batch))
                    )
                if ChannelWebhook is not None:
                    await db.execute(
                        delete(ChannelWebhook).where(
                            ChannelWebhook.channel_id.in_(batch)
                        )
                    )
                if AccessGrant is not None:
                    try:
                        await db.execute(
                            delete(AccessGrant).where(
                                and_(
                                    AccessGrant.resource_type == "channel",
                                    AccessGrant.resource_id.in_(batch),
                                )
                            )
                        )
                    except _TABLE_MISSING_ERRORS as e:
                        if not _is_table_missing_error(e):
                            raise

                result = await db.execute(delete(Channel).where(Channel.id.in_(batch)))
                deleted_channels += result.rowcount or 0
                _prog_tick(len(batch))
                await db.commit()
                await _pace(len(batch))

            if deleted_channels > 0:
                log.info(f"Deleted {deleted_channels} orphaned channels")
            return deleted_channels
    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"channel table does not exist: {e}")
            return 0
        raise
    except Exception as e:
        log.error(f"Error deleting orphaned channels: {e}")
        return 0


def _epoch_or_none(moment: Optional[datetime]) -> Optional[float]:
    return moment.timestamp() if moment is not None else None


def _within_grace(
    modified_at: Optional[float],
    grace_hours: int,
    grace_cutoff: Optional[float] = None,
) -> bool:
    """Young or undated objects may be uploads still missing their file row."""
    if grace_hours <= 0:
        return False
    if modified_at is None:
        return True
    cutoff = (
        grace_cutoff if grace_cutoff is not None else time.time() - grace_hours * 3600
    )
    return modified_at > cutoff


def iter_storage_objects(
    skip_names: Optional[Set[str]] = None,
) -> Iterator[Tuple[str, str, Optional[int], Optional[float]]]:
    """
    Yield (ref, display_name, size_bytes, modified_at) for every object in the configured
    storage backend. `ref` matches the format stored in File.path and is safe
    to pass to Storage.delete_file().

    When `skip_names` is provided on local storage, matching entries are skipped
    before calling stat() (eliminating stat syscalls on 99%+ of active files).
    """
    provider = (STORAGE_PROVIDER or "local").lower()

    if provider == "local":
        upload_dir = (
            Path(UPLOAD_DIR) if UPLOAD_DIR else (Path(CACHE_DIR).parent / "uploads")
        )
        if not upload_dir.exists():
            return
        with os.scandir(upload_dir) as entries:
            for entry in entries:
                if skip_names is not None and entry.name in skip_names:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                try:
                    stat = entry.stat(follow_symlinks=True)
                    size, modified_at = stat.st_size, stat.st_mtime
                except OSError:
                    size = modified_at = None
                yield (entry.path, entry.name, size, modified_at)
        return

    if provider == "s3":
        # Reuse the already-configured boto3 client on the Storage singleton.
        bucket = Storage.bucket_name
        key_prefix = S3_KEY_PREFIX or ""
        paginator = Storage.s3_client.get_paginator("list_objects_v2")
        paginate_kwargs = {"Bucket": bucket}
        if key_prefix:
            paginate_kwargs["Prefix"] = key_prefix
        for page in paginator.paginate(**paginate_kwargs):
            for obj in page.get("Contents", []) or []:
                key = obj["Key"]
                # Mirrors the safety check in S3StorageProvider.delete_all_files
                if key_prefix and not key.startswith(key_prefix):
                    continue
                yield (
                    f"s3://{bucket}/{key}",
                    key.rsplit("/", 1)[-1],
                    obj.get("Size"),
                    _epoch_or_none(obj.get("LastModified")),
                )
        return

    if provider == "gcs":
        bucket_name = Storage.bucket_name
        for blob in Storage.bucket.list_blobs():
            yield (
                f"gs://{bucket_name}/{blob.name}",
                blob.name,
                getattr(blob, "size", None),
                _epoch_or_none(getattr(blob, "updated", None)),
            )
        return

    if provider == "azure":
        endpoint = Storage.endpoint
        container = Storage.container_name
        for blob in Storage.container_client.list_blobs():
            size = None
            try:
                size = blob.size
            except AttributeError:
                pass
            yield (
                f"{endpoint}/{container}/{blob.name}",
                blob.name,
                size,
                _epoch_or_none(getattr(blob, "last_modified", None)),
            )
        return

    log.warning(f"Unknown STORAGE_PROVIDER '{provider}' — orphan storage scan skipped")


async def _get_active_file_paths() -> Set[str]:
    """Return the storage refs of ALL existing file rows.

    Any file row (referenced or not) protects its storage object; the DB
    orphan pass removes unreferenced rows first, so whatever still has a row
    must keep its bytes. Raises on failure: an empty set here would classify
    EVERY stored object as orphaned and delete it. Paths are also added
    normalized so a non-canonical UPLOAD_DIR (trailing slash, mixed
    separators) cannot make every ref mismatch.
    """
    async with get_async_db_context() as db:
        active_paths: Set[str] = set()
        async for _fid, path in stream_rows(db, File.id, File.path):
            _add_active_storage_path(active_paths, path)
    await _collect_artifact_storage_paths(active_paths)
    return active_paths


async def count_orphaned_uploads(
    grace_hours: int, active_paths: Optional[Set[str]] = None
) -> int:
    """Count orphaned objects in the configured storage backend (local/S3/GCS/Azure)."""
    if active_paths is None:
        active_paths = await _get_active_file_paths()

    provider = (STORAGE_PROVIDER or "local").lower()
    grace_cutoff = time.time() - grace_hours * 3600

    def _count() -> int:
        n = 0
        for ref, name, _size, modified_at in iter_storage_objects(
            skip_names=active_paths
        ):
            _prog_tick()
            if ref in active_paths or name in active_paths:
                continue
            if _within_grace(modified_at, grace_hours, grace_cutoff):
                continue
            # GCS/Azure delete_file cannot round-trip nested blob names and
            # could target the wrong key; skip them (foreign objects anyway)
            if provider in ("gcs", "azure") and "/" in name:
                continue
            n += 1
        return n

    try:
        return await asyncio.to_thread(_count)
    except Exception as e:
        log.debug(f"Error counting orphaned storage objects: {e}")
        return 0


def count_audio_cache_files(max_age_days: Optional[int]) -> int:
    """Count audio cache files that would be deleted."""
    if max_age_days is None:
        return 0

    cutoff_time = time.time() - (max_age_days * 86400)
    count = 0

    audio_dirs = [
        Path(CACHE_DIR) / "audio" / "speech",
        Path(CACHE_DIR) / "audio" / "transcriptions",
    ]

    for audio_dir in audio_dirs:
        if not audio_dir.exists():
            continue

        try:
            with os.scandir(audio_dir) as entries:
                for entry in entries:
                    try:
                        if entry.is_file() and entry.stat().st_mtime < cutoff_time:
                            count += 1
                    except OSError:
                        continue
        except Exception as e:
            log.debug(f"Error counting audio files in {audio_dir}: {e}")

    return count


# Cross-request caches for the preview detail pages. Cursors let page N+1
# resume a streamed scan after page N's last primary key instead of
# re-walking the table from row zero (an export would otherwise be O(n^2)).
# Classification sets are reused across the pages of one export burst.
_DETAIL_CURSORS: dict = {}  # (run_id, category, page, page_size) -> resume-after PK
_DETAIL_SETS: dict = {}  # (run_id, category) -> (expires_at, payload)
_DETAIL_SETS_TTL = 120


def _detail_sets_get(run_id, category):
    entry = _DETAIL_SETS.get((run_id, category)) if run_id else None
    if entry and entry[0] > time.time():
        return entry[1]
    _DETAIL_SETS.pop((run_id, category), None)
    return None


def _detail_sets_put(run_id, category, payload):
    if not run_id:
        return
    if len(_DETAIL_SETS) > 32:
        _DETAIL_SETS.clear()
    _DETAIL_SETS[(run_id, category)] = (time.time() + _DETAIL_SETS_TTL, payload)


async def get_preview_detail_page(
    form_data: PruneDataForm, category: str, page: int, page_size: int, run_id=None
) -> dict:
    """Return one read-only page of identifiers selected by the preview rules."""
    page = max(1, page)
    page_size = 100 if page_size == 100 else 50
    start = (page - 1) * page_size

    resume_after = (
        _DETAIL_CURSORS.get((run_id, category, page, page_size)) if page > 1 else None
    )
    skip = 0 if resume_after is not None else start

    def remember_next_cursor(last_pk):
        if run_id is not None and last_pk is not None:
            if len(_DETAIL_CURSORS) > 4096:
                _DETAIL_CURSORS.clear()
            _DETAIL_CURSORS[(run_id, category, page + 1, page_size)] = last_pk

    async def collect(keyed_rows):
        """Collect one page from an async stream of (primary_key, item)."""
        items, last_pk, seen = [], None, 0
        async for pk, item in keyed_rows:
            seen += 1
            if seen <= skip:
                continue
            items.append(item)
            last_pk = pk
            if len(items) == page_size:
                break
        remember_next_cursor(last_pk)
        return items

    async def page_query(stmt, pk_column):
        """One page of a plain SELECT, keyset-resumed when a cursor is known."""
        if resume_after is not None:
            stmt = stmt.where(pk_column > resume_after)
        else:
            stmt = stmt.offset(start)
        async with get_async_db_context() as db:
            result = await db.execute(stmt.order_by(pk_column).limit(page_size))
            rows = result.fetchall()
        remember_next_cursor(rows[-1][0] if rows else None)
        return rows

    async def liveness_sets(shared_resource_type, shared_exempt):
        cached = _detail_sets_get(run_id, category)
        if cached is not None:
            return cached
        active_user_ids = await _load_active_user_ids(form_data)
        exempt_ids = set()
        if shared_resource_type == "note":
            exempt_ids = await get_preserved_note_ids(
                form_data,
                active_user_ids,
                await get_preserved_folder_ids(form_data, active_user_ids),
            )
        elif shared_resource_type == "folder":
            exempt_ids = await get_preserved_folder_ids(form_data, active_user_ids)
        elif shared_resource_type and shared_exempt:
            exempt_ids = await get_shared_resource_ids(
                shared_resource_type, active_user_ids
            )
        _detail_sets_put(run_id, category, (active_user_ids, exempt_ids))
        return active_user_ids, exempt_ids

    async def owned_rows(
        model,
        owner_column,
        shared_resource_type=None,
        shared_exempt=True,
        label_column=None,
    ):
        active_user_ids, exempt_ids = await liveness_sets(
            shared_resource_type, shared_exempt
        )
        resume_clause = model.id > resume_after if resume_after is not None else true()
        async with get_async_db_context() as db:
            timer_parent_ids = (
                await _get_timer_parent_chat_ids(db)
                if model is Chat and form_data.days is not None
                else None
            )

            async def matching_rows():
                columns = (model.id, owner_column)
                if label_column is not None:
                    columns += (label_column,)
                async for row in stream_rows(
                    db,
                    *columns,
                    filter_clause=and_(
                        resume_clause,
                        _not_deleted_by_age_rules(
                            model, form_data, timer_parent_ids=timer_parent_ids
                        ),
                    ),
                ):
                    record_id, owner_id = row[:2]
                    if (
                        str(owner_id) not in active_user_ids
                        and str(record_id) not in exempt_ids
                    ):
                        item = {"id": str(record_id), "owner": str(owner_id)}
                        if label_column is not None:
                            item["title"] = row[2] or "(untitled)"
                        yield record_id, item

            return await collect(matching_rows())

    if category == "inactive_users":
        if not form_data.delete_inactive_users_days:
            items = []
        else:
            cutoff_time = (
                int(time.time()) - form_data.delete_inactive_users_days * 86400
            )
            primary_admin_id = await get_first_user_id()
            conditions = _inactive_user_sql_conditions(
                cutoff_time,
                form_data.exempt_admin_users,
                form_data.exempt_pending_users,
                primary_admin_id=primary_admin_id,
            )
            rows = await page_query(
                select(User.id, User.email, User.name, User.role).where(
                    and_(*conditions)
                ),
                User.id,
            )
            items = [
                {
                    "id": str(uid),
                    "label": email or name or str(uid),
                    "role": role or "",
                }
                for uid, email, name, role in rows
            ]
    elif category == "old_chats":
        if form_data.days is None:
            items = []
        else:
            cutoff_time = int(time.time()) - form_data.days * 86400
            async with get_async_db_context() as db:
                timer_parent_ids = await _get_timer_parent_chat_ids(db)
            conditions = [_old_chat_filter(cutoff_time, timer_parent_ids)]
            if form_data.exempt_archived_chats:
                conditions.append(or_(Chat.archived == False, Chat.archived == None))
            if form_data.exempt_pinned_chats and hasattr(Chat, "pinned"):
                conditions.append(or_(Chat.pinned == False, Chat.pinned == None))
            if form_data.exempt_chats_in_folders and hasattr(Chat, "folder_id"):
                conditions.append(Chat.folder_id == None)
            rows = await page_query(
                select(Chat.id, Chat.user_id, Chat.title).where(and_(*conditions)),
                Chat.id,
            )
            items = [
                {
                    "id": str(row[0]),
                    "owner": str(row[1]),
                    "title": row[2] or "(untitled)",
                }
                for row in rows
            ]
    elif category == "old_knowledge_bases":
        if not form_data.delete_knowledge_bases_older_than_days:
            items = []
        else:
            cutoff_time = (
                int(time.time())
                - form_data.delete_knowledge_bases_older_than_days * 86400
            )
            rows = await page_query(
                select(Knowledge.id, Knowledge.user_id, Knowledge.name).where(
                    _knowledge_age_column(form_data.knowledge_bases_age_field)
                    < cutoff_time
                ),
                Knowledge.id,
            )
            items = [
                {
                    "id": str(row[0]),
                    "owner": str(row[1]),
                    "title": row[2] or "(unnamed)",
                }
                for row in rows
            ]
    elif category in {
        "orphaned_chats",
        "orphaned_tools",
        "orphaned_functions",
        "orphaned_prompts",
        "orphaned_knowledge_bases",
        "orphaned_models",
        "orphaned_notes",
        "orphaned_skills",
        "orphaned_folders",
    }:
        model_map = {
            "orphaned_chats": (Chat, Chat.user_id, None, True, Chat.title),
            "orphaned_tools": (
                Tool,
                Tool.user_id,
                "tool",
                form_data.exempt_shared_orphaned_tools,
                None,
            ),
            "orphaned_functions": (Function, Function.user_id, None, True, None),
            "orphaned_prompts": (
                Prompt,
                Prompt.user_id,
                "prompt",
                form_data.exempt_shared_orphaned_prompts,
                None,
            ),
            "orphaned_knowledge_bases": (
                Knowledge,
                Knowledge.user_id,
                "knowledge",
                form_data.exempt_shared_orphaned_knowledge_bases,
                Knowledge.name,
            ),
            "orphaned_models": (
                Model,
                Model.user_id,
                "model",
                form_data.exempt_shared_orphaned_models,
                None,
            ),
            "orphaned_notes": (
                Note,
                Note.user_id,
                "note",
                form_data.exempt_shared_orphaned_notes,
                None,
            ),
            "orphaned_skills": (
                Skill,
                Skill.user_id,
                "skill",
                form_data.exempt_shared_orphaned_skills,
                None,
            ),
            "orphaned_folders": (
                Folder,
                Folder.user_id,
                "folder",
                form_data.exempt_shared_orphaned_folders,
                None,
            ),
        }
        model, owner_column, shared_type, shared_exempt, label_column = model_map[
            category
        ]
        items = await owned_rows(
            model, owner_column, shared_type, shared_exempt, label_column
        )
    elif category == "orphaned_chat_messages":
        rows = await page_query(
            select(ChatMessage.id, ChatMessage.chat_id).where(
                ~select(Chat.id).where(Chat.id == ChatMessage.chat_id).exists()
            ),
            ChatMessage.id,
        )
        items = [{"id": str(row[0]), "parent": str(row[1])} for row in rows]
    elif category == "old_channel_messages":
        if form_data.channel_message_max_age_days is None or Message is None:
            items = []
        else:
            cutoff_ns = (
                int(time.time()) - form_data.channel_message_max_age_days * 86400
            ) * 1_000_000_000
            rows = await page_query(
                select(Message.id, Message.channel_id).where(
                    _old_channel_message_filter(
                        cutoff_ns, form_data.exempt_pinned_channel_messages
                    )
                ),
                Message.id,
            )
            items = [{"id": str(row[0]), "parent": str(row[1])} for row in rows]
    elif category in {"orphaned_automations", "orphaned_automation_runs"}:
        if Automation is None or (
            category == "orphaned_automation_runs" and AutomationRun is None
        ):
            items = []
        else:
            automation_sets = _detail_sets_get(run_id, category)
            if automation_sets is None:
                active_user_ids = await _load_active_user_ids(form_data)
                all_automation_ids = set()
                orphaned_automation_ids = set()
                async with get_async_db_context() as db:
                    async for automation_id, owner_id in stream_rows(
                        db, Automation.id, Automation.user_id
                    ):
                        all_automation_ids.add(automation_id)
                        if str(owner_id) not in active_user_ids:
                            orphaned_automation_ids.add(automation_id)
                _detail_sets_put(
                    run_id, category, (all_automation_ids, orphaned_automation_ids)
                )
            else:
                all_automation_ids, orphaned_automation_ids = automation_sets
            async with get_async_db_context() as db:
                if category == "orphaned_automations":
                    resume_clause = (
                        Automation.id > resume_after
                        if resume_after is not None
                        else None
                    )

                    async def matching_rows():
                        async for automation_id, owner_id in stream_rows(
                            db,
                            Automation.id,
                            Automation.user_id,
                            filter_clause=resume_clause,
                        ):
                            if automation_id in orphaned_automation_ids:
                                yield automation_id, {
                                    "id": str(automation_id),
                                    "owner": str(owner_id),
                                }

                else:
                    resume_clause = (
                        AutomationRun.id > resume_after
                        if resume_after is not None
                        else None
                    )

                    async def matching_rows():
                        async for automation_run_id, automation_id in stream_rows(
                            db,
                            AutomationRun.id,
                            AutomationRun.automation_id,
                            filter_clause=resume_clause,
                        ):
                            if (
                                automation_id is None
                                or automation_id not in all_automation_ids
                                or automation_id in orphaned_automation_ids
                            ):
                                yield automation_run_id, {
                                    "id": str(automation_run_id),
                                    "parent": str(automation_id),
                                }

                items = await collect(matching_rows())
    elif category in {"orphaned_channels", "orphaned_channel_messages"}:
        if Channel is None or Message is None:
            items = []
        else:
            channel_sets = _detail_sets_get(run_id, category)
            if channel_sets is None:
                active_user_ids = await _load_active_user_ids(form_data)
                all_channel_ids = set()
                orphaned_channel_ids = set()
                async with get_async_db_context() as db:
                    async for channel_id, owner_id in stream_rows(
                        db, Channel.id, Channel.user_id
                    ):
                        all_channel_ids.add(channel_id)
                        if str(owner_id) not in active_user_ids:
                            orphaned_channel_ids.add(channel_id)
                _detail_sets_put(
                    run_id, category, (all_channel_ids, orphaned_channel_ids)
                )
            else:
                all_channel_ids, orphaned_channel_ids = channel_sets
            async with get_async_db_context() as db:
                if category == "orphaned_channels":
                    resume_clause = (
                        Channel.id > resume_after if resume_after is not None else None
                    )

                    async def matching_rows():
                        async for channel_id, owner_id in stream_rows(
                            db, Channel.id, Channel.user_id, filter_clause=resume_clause
                        ):
                            if channel_id in orphaned_channel_ids:
                                yield channel_id, {
                                    "id": str(channel_id),
                                    "owner": str(owner_id),
                                }

                else:
                    msg_filter = Message.channel_id.isnot(None)
                    if resume_after is not None:
                        msg_filter = and_(msg_filter, Message.id > resume_after)
                    if form_data.channel_message_max_age_days is not None:
                        cutoff_ns = (
                            int(time.time())
                            - form_data.channel_message_max_age_days * 86400
                        ) * 1_000_000_000
                        msg_filter = and_(
                            msg_filter,
                            not_(
                                func.coalesce(
                                    _old_channel_message_filter(
                                        cutoff_ns,
                                        form_data.exempt_pinned_channel_messages,
                                    ),
                                    False,
                                )
                            ),
                        )
                    reply_columns = (
                        [_orphaned_reply_filter()]
                        if form_data.delete_orphaned_channel_messages
                        else []
                    )

                    async def matching_rows():
                        async for message_id, channel_id, *orphaned in stream_rows(
                            db,
                            Message.id,
                            Message.channel_id,
                            *reply_columns,
                            filter_clause=msg_filter,
                        ):
                            if (
                                form_data.delete_orphaned_channel_messages
                                and (channel_id not in all_channel_ids or any(orphaned))
                            ) or (
                                form_data.delete_orphaned_channels
                                and channel_id in orphaned_channel_ids
                            ):
                                yield message_id, {
                                    "id": str(message_id),
                                    "parent": str(channel_id),
                                }

                items = await collect(matching_rows())
    elif category == "orphaned_uploads":
        # Positional paging: storage listings have no primary key to keyset on,
        # so every page re-enumerates the backend. Exports of huge buckets are
        # size-confirmed in the UI.
        active_paths = await _get_active_file_paths()
        provider = (STORAGE_PROVIDER or "local").lower()

        def scan_uploads():
            items = []
            index = 0
            grace_cutoff = time.time() - form_data.orphan_file_grace_hours * 3600
            for ref, name, size, modified_at in iter_storage_objects(
                skip_names=active_paths
            ):
                if ref in active_paths or name in active_paths:
                    continue
                if _within_grace(
                    modified_at, form_data.orphan_file_grace_hours, grace_cutoff
                ):
                    continue
                if provider in ("gcs", "azure") and "/" in name:
                    continue
                if index >= start and len(items) < page_size:
                    item = {"id": ref, "label": name}
                    if size is not None:
                        item["bytes"] = str(size)
                    items.append(item)
                index += 1
                if len(items) == page_size:
                    break
            return items

        items = await asyncio.to_thread(scan_uploads)
    elif category == "audio_cache_files":
        if form_data.audio_cache_max_age_days is None:
            items = []
        else:
            cutoff_time = time.time() - form_data.audio_cache_max_age_days * 86400

            def scan_audio_cache():
                matches = []
                for audio_dir in (
                    Path(CACHE_DIR) / "audio" / "speech",
                    Path(CACHE_DIR) / "audio" / "transcriptions",
                ):
                    # The cache churns concurrently; a file vanishing mid-walk
                    # must not fail the page (mirrors count_audio_cache_files).
                    try:
                        if not audio_dir.exists():
                            continue
                        matches.extend(
                            {"id": str(path), "label": path.name}
                            for path in audio_dir.iterdir()
                            if path.is_file() and path.stat().st_mtime < cutoff_time
                        )
                    except OSError:
                        continue
                return matches[start : start + page_size]

            items = await asyncio.to_thread(scan_audio_cache)
    else:
        return {"items": [], "available": False}

    return {"items": items, "available": True}


async def get_active_file_ids(
    active_user_ids=None,
    preserved_kb_ids=None,
    *,
    all_file_ids: Optional[Set[str]] = None,
) -> Tuple[Set[str], Set[str]]:
    """
    Get all file IDs that are actively referenced by knowledge bases, chats, folders, messages, and models.

    Uses lightweight SQL queries (streaming only IDs / small columns) to avoid
    loading full ORM objects with large JSONB payload into memory.
    """
    active_file_ids = set()
    hash_based_collections = set()

    # Defensively normalize to Set[str] — callers may pass UUID objects
    if active_user_ids is not None:
        active_user_ids = {str(uid) for uid in active_user_ids}

    try:
        if all_file_ids is None:
            _prog_stage("Indexing file rows")

            async def _load_file_ids():
                async with get_async_db() as db:
                    return {str(fid) async for (fid,) in stream_rows(db, File.id)}

            all_file_ids = await retry_on_db_lock(_load_file_ids)
        log.debug(f"Preloaded {len(all_file_ids)} file IDs for validation")
        odd_file_ids = tuple(fid for fid in all_file_ids if not UUID_PATTERN.match(fid))

        if preserved_kb_ids is not None:
            # CRITICAL: only preserved/active KBs may keep files alive; a KB
            # slated for deletion must not protect its contents, and a KB the
            # preservation decision keeps (off-flag, shared exemption) must.
            active_kb_ids = set(preserved_kb_ids)
        else:
            # Build active KB IDs using lightweight SQL (just id + user_id).
            # Knowledges.get_knowledge_bases() must NOT be used here — on databases
            # with many files it eager-loads File objects through the knowledge_file
            # relationship, pulling hundreds of MB of JSONB into memory.
            kb_user_map = await get_kb_user_map()
            active_kb_ids = set()
            for kb_id, user_id in kb_user_map.items():
                if active_user_ids is None or user_id in active_user_ids:
                    active_kb_ids.add(kb_id)
        log.debug(f"Found {len(active_kb_ids)} active knowledge bases")

        # Query the knowledge_file junction table directly for file IDs.
        # This replaces the N+1 pattern of Knowledges.get_files_by_id() per KB,
        # and avoids loading full File ORM objects (large JSONB data/meta columns).
        _prog_stage("Scanning attachment links")

        async def scan_knowledge_files():
            async with get_async_db() as db:
                result = await db.execute(
                    text("SELECT knowledge_id, file_id FROM knowledge_file")
                )
                kf_count = 0
                while True:
                    rows = result.fetchmany(5000)
                    if not rows:
                        break
                    _raise_if_cancelled()
                    await asyncio.sleep(0)
                    _prog_tick(len(rows))
                    for kb_id, file_id in rows:
                        kf_count += 1
                        # Normalize to str — text() queries can return
                        # driver-native types (e.g. uuid.UUID on Postgres)
                        file_id_str = str(file_id) if file_id else None
                        kb_id_str = str(kb_id) if kb_id else None
                        if kb_id_str in active_kb_ids and file_id_str in all_file_ids:
                            active_file_ids.add(file_id_str)
                log.debug(
                    f"Scanned {kf_count} knowledge_file entries for file references"
                )

        try:
            await retry_on_db_lock(scan_knowledge_files)
        except _TABLE_MISSING_ERRORS as e:
            if _is_table_missing_error(e):
                log.debug(
                    f"knowledge_file table does not exist (pre-v0.6.41 schema): {e}"
                )
            else:
                raise  # Transient DB errors must abort, not produce incomplete sets

        # Scan chat_file junction table (cheap — just UUIDs, no JSONB).
        # Since v0.6.41+ chat files are stored in a dedicated junction table.
        # Use fetchmany (not stream_rows) because chat_file.file_id is
        # non-unique — keyset pagination requires a unique cursor column.
        async def scan_chat_files():
            async with get_async_db() as db:
                # JOIN on chat existence: without PRAGMA foreign_keys, SQLite
                # keeps chat_file rows of deleted chats, and trusting them
                # would pin those attachments as active forever.
                result = await db.execute(
                    text(
                        "SELECT cf.file_id FROM chat_file cf "
                        "JOIN chat c ON c.id = cf.chat_id"
                    )
                )
                chat_file_count = 0
                while True:
                    rows = result.fetchmany(5000)
                    if not rows:
                        break
                    _raise_if_cancelled()
                    await asyncio.sleep(0)
                    _prog_tick(len(rows))
                    for (file_id,) in rows:
                        chat_file_count += 1
                        # Normalize to str — text() queries can return
                        # driver-native types (e.g. uuid.UUID on Postgres)
                        file_id_str = str(file_id) if file_id else None
                        if file_id_str and file_id_str in all_file_ids:
                            active_file_ids.add(file_id_str)
                log.debug(
                    f"Scanned {chat_file_count} chat_file entries for file references"
                )

        try:
            await retry_on_db_lock(scan_chat_files)
        except _TABLE_MISSING_ERRORS as e:
            if _is_table_missing_error(e):
                log.debug(f"chat_file table does not exist (pre-v0.6.41 schema): {e}")
            else:
                raise  # Transient DB errors must abort, not produce incomplete sets

        # Scan channel_file junction. Channel uploads get their row at upload
        # time; the message may not be posted yet, so Message.data alone would
        # miss them and the upload would be classified orphaned.
        async def scan_channel_files():
            async with get_async_db() as db:
                result = await db.execute(
                    text(
                        "SELECT cf.file_id FROM channel_file cf "
                        "JOIN channel c ON c.id = cf.channel_id "
                        "WHERE cf.message_id IS NULL "
                        "OR EXISTS (SELECT 1 FROM message m WHERE m.id = cf.message_id)"
                    )
                )
                while True:
                    rows = result.fetchmany(5000)
                    if not rows:
                        break
                    _raise_if_cancelled()
                    await asyncio.sleep(0)
                    _prog_tick(len(rows))
                    for (file_id,) in rows:
                        file_id_str = str(file_id) if file_id else None
                        if file_id_str and file_id_str in all_file_ids:
                            active_file_ids.add(file_id_str)

        try:
            await retry_on_db_lock(scan_channel_files)
        except _TABLE_MISSING_ERRORS as e:
            if _is_table_missing_error(e):
                log.debug(f"channel_file table does not exist: {e}")
            else:
                raise

        remaining_ids = set(all_file_ids)
        remaining_odd = set(odd_file_ids)

        # JSON columns are selected as raw text (CAST) and regex-scanned:
        # no json decode, no dict tree, no event-loop-starving recursion.
        async def scan_text_refs(
            label: str,
            table: Any,
            id_col: Any,
            json_cols: list,
            batch_size: int = 200,
            *,
            extra_filter: Any = None,
        ):
            remaining_ids.difference_update(active_file_ids)
            remaining_odd.difference_update(active_file_ids)

            async def _scan():
                n = 0
                non_null_filter = or_(*(c.isnot(None) for c in json_cols))
                row_filter = (
                    and_(non_null_filter, extra_filter)
                    if extra_filter is not None
                    else non_null_filter
                )
                async with get_async_db() as db:
                    total = await _count_rows(db, table, filter_clause=extra_filter)
                    _prog_stage(label, total)
                    chunk = []
                    chunk_bytes = 0
                    max_chunk_bytes = 4 * 1024 * 1024

                    async def _flush():
                        nonlocal chunk_bytes
                        if not chunk:
                            return
                        found, found_collections = await asyncio.to_thread(
                            _collect_file_ids_from_texts,
                            chunk,
                            remaining_ids,
                            tuple(remaining_odd) if remaining_odd else (),
                        )
                        if found:
                            active_file_ids.update(found)
                            remaining_ids.difference_update(found)
                            if remaining_odd:
                                remaining_odd.difference_update(found)
                        hash_based_collections.update(found_collections)
                        chunk.clear()
                        chunk_bytes = 0

                    async for row in stream_rows(
                        db,
                        id_col,
                        *[cast(c, Text) for c in json_cols],
                        filter_clause=row_filter,
                        batch_size=batch_size,
                    ):
                        n += 1
                        _prog_tick()
                        for text_val in row[1:]:
                            if text_val:
                                chunk.append(text_val)
                                chunk_bytes += len(text_val)
                        if (
                            chunk_bytes >= max_chunk_bytes
                            or len(chunk) >= batch_size * 4
                        ):
                            await _flush()
                    await _flush()
                return n

            try:
                return await retry_on_db_lock(_scan)
            except _TABLE_MISSING_ERRORS as e:
                if _is_table_missing_error(e):
                    log.debug(f"{label} skipped (table missing): {e}")
                    return 0
                raise

        # Always scan legacy chat.chat JSON as well — during upgrades from
        # pre-v0.6.41 databases, some file references may exist only in the
        # JSON column while newer chats use chat_file.
        chat_count = await scan_text_refs(
            "Scanning chats for file references",
            Chat,
            Chat.id,
            [Chat.chat],
            batch_size=200,
        )
        log.debug(f"Scanned {chat_count} chats (legacy JSON) for file references")

        # Folders (Folder.items/data)
        folder_cols = [
            c
            for c in (getattr(Folder, "items", None), getattr(Folder, "data", None))
            if c is not None
        ]
        if folder_cols:
            await scan_text_refs(
                "Scanning folders",
                Folder,
                Folder.id,
                folder_cols,
            )

        # Standalone (channel) messages
        if hasattr(Message, "data"):
            await scan_text_refs(
                "Scanning channel messages",
                Message,
                Message.id,
                [Message.data],
                batch_size=500,
            )

        # Models (params and meta fields)
        model_cols = [
            c
            for c in (getattr(Model, "params", None), getattr(Model, "meta", None))
            if c is not None
        ]
        if model_cols:
            await scan_text_refs(
                "Scanning models",
                Model,
                Model.id,
                model_cols,
            )

        # Older model versions can be restored, so their files stay in use
        if ModelHistory is not None:
            await scan_text_refs(
                "Scanning model history",
                ModelHistory,
                ModelHistory.id,
                [ModelHistory.snapshot],
            )

        # Notes store attachments in note.data.files as {"id": ...} entries
        if hasattr(Note, "data"):
            await scan_text_refs(
                "Scanning notes",
                Note,
                Note.id,
                [Note.data],
            )

        if NoteHistory is not None:
            await scan_text_refs(
                "Scanning note history",
                NoteHistory,
                NoteHistory.id,
                [NoteHistory.snapshot],
            )

        if Canvas is not None:
            await scan_text_refs(
                "Scanning canvases",
                Canvas,
                Canvas.id,
                [Canvas.data],
            )

        if hasattr(Tool, "meta"):
            await scan_text_refs(
                "Scanning tools",
                Tool,
                Tool.id,
                [Tool.meta],
            )

        await scan_text_refs(
            "Scanning tool history",
            ToolHistory,
            ToolHistory.id,
            [ToolHistory.snapshot],
        )

        await scan_text_refs(
            "Scanning connection icons",
            Config,
            Config.key,
            [Config.value],
            extra_filter=Config.key.in_(
                ("tool_server.connections", "openai.api_configs", "ollama.api_configs")
            ),
        )

        if SharedChat is not None and hasattr(SharedChat, "chat"):
            await scan_text_refs(
                "Scanning shared chats",
                SharedChat,
                SharedChat.id,
                [SharedChat.chat],
            )

        await scan_text_refs(
            "Scanning profile banners",
            User,
            User.id,
            [User.profile_banner_image_url],
            batch_size=1000,
        )

        # Tool results and cloned or forked chats link files only here.
        # When all file ids are UUIDs, pre-filter in SQL so plain-text rows without
        # any UUID or collection_name never cross the wire.
        chat_message_cols = [
            column
            for column in (
                getattr(ChatMessage, "files", None),
                getattr(ChatMessage, "content", None),
                getattr(ChatMessage, "output", None),
                getattr(ChatMessage, "sources", None),
                getattr(ChatMessage, "embeds", None),
                getattr(ChatMessage, "data", None),
            )
            if column is not None
        ]
        if chat_message_cols:
            pg_scanned = False
            remaining_ids.difference_update(active_file_ids)
            remaining_odd.difference_update(active_file_ids)
            # Cap SQL unnest fan-out when many non-UUID ids remain
            if len(remaining_odd) <= 500:
                try:
                    async with get_async_db() as snap_db:
                        if snap_db.get_bind().dialect.name == "postgresql":
                            iso_sql = text(
                                "SET TRANSACTION ISOLATION LEVEL "
                                "REPEATABLE READ READ ONLY"
                            )
                            await snap_db.execute(iso_sql)
                            total = await _count_rows(snap_db, ChatMessage)
                            _prog_stage("Scanning chat messages", total)
                            block_count = (
                                await snap_db.execute(
                                    text(
                                        "SELECT (pg_relation_size('chat_message') / "
                                        "current_setting('block_size')::bigint)::bigint"
                                    )
                                )
                            ).scalar() or 0
                            values_sql = ", ".join(
                                f"(chat_message.{col.name}::text)"
                                for col in chat_message_cols
                            )
                            page_step = 4096
                            chunks: list[tuple[str, int]] = []
                            for start_block in range(0, block_count, page_step):
                                end_block = min(start_block + page_step, block_count)
                                est_rows = (
                                    int(total * (end_block - start_block) / block_count)
                                    if total is not None
                                    else page_step
                                )
                                chunks.append(
                                    (
                                        f"chat_message.ctid >= '({start_block},0)'::tid "
                                        f"AND chat_message.ctid < '({end_block},0)'::tid",
                                        est_rows,
                                    )
                                )
                            if not chunks:
                                chunks.append(("chat_message.ctid >= '(0,0)'::tid", 0))

                            chunk_iter = iter(chunks)
                            pace_lock = asyncio.Lock()

                            async def _run_chunks(worker_db: AsyncSession) -> None:
                                for where_tid, est_rows in chunk_iter:
                                    _raise_if_cancelled()
                                    query_params: dict[str, Any] = {
                                        "hash_re": HASH_BASED_COLLECTION_REF_PATTERN.pattern,
                                    }
                                    selects = [
                                        "SELECT 'hash' AS kind, "
                                        "(regexp_matches(v.txt, :hash_re, 'g'))[1] AS val "
                                        "WHERE strpos(v.txt, '\"collection_name\"') > 0"
                                    ]
                                    if len(remaining_ids) > len(remaining_odd):
                                        query_params["uuid_re"] = (
                                            UUID_ANYWHERE_PATTERN.pattern
                                        )
                                        selects.append(
                                            "SELECT 'file' AS kind, "
                                            "(regexp_matches(v.txt, :uuid_re, 'g'))[1] AS val "
                                            "WHERE v.txt LIKE '%-%-%-%-%'"
                                        )
                                    odd_map: dict[str, list[str]] = {}
                                    for odd_id in remaining_odd:
                                        odd_map.setdefault(odd_id, []).append(odd_id)
                                        escaped = json.dumps(odd_id)[1:-1]
                                        if escaped != odd_id:
                                            odd_map.setdefault(escaped, []).append(
                                                odd_id
                                            )
                                    if odd_map:
                                        query_params["odd_ids"] = list(odd_map)
                                        selects.append(
                                            "SELECT 'file' AS kind, o AS val "
                                            "FROM unnest(:odd_ids) AS o "
                                            "WHERE strpos(v.txt, o) > 0"
                                        )
                                    sql = (
                                        f"SELECT DISTINCT m.kind, m.val "
                                        f"FROM chat_message "
                                        f"CROSS JOIN LATERAL (VALUES {values_sql}) AS v(txt) "
                                        f"CROSS JOIN LATERAL ({' UNION ALL '.join(selects)}) AS m "
                                        f"WHERE {where_tid} AND v.txt IS NOT NULL"
                                    )
                                    stmt = text(sql)
                                    if odd_map:
                                        stmt = stmt.bindparams(
                                            bindparam("odd_ids", type_=PG_ARRAY(Text))
                                        )
                                    rows = (
                                        await worker_db.execute(stmt, query_params)
                                    ).fetchall()
                                    for kind, val in rows:
                                        if not val:
                                            continue
                                        val_str = str(val)
                                        if kind == "file":
                                            for matched_id in odd_map.get(
                                                val_str, (val_str,)
                                            ):
                                                if matched_id in remaining_ids:
                                                    active_file_ids.add(matched_id)
                                                    remaining_ids.discard(matched_id)
                                                    remaining_odd.discard(matched_id)
                                        else:
                                            hash_based_collections.add(val_str)
                                    if est_rows:
                                        _prog_tick(est_rows)
                                    async with pace_lock:
                                        await _scan_pace(est_rows)

                            if len(chunks) == 1:
                                await _run_chunks(snap_db)
                            else:
                                snapshot_id = (
                                    await snap_db.execute(
                                        text("SELECT pg_export_snapshot()")
                                    )
                                ).scalar()
                                snap_sql = text(
                                    f"SET TRANSACTION SNAPSHOT '{snapshot_id}'"
                                )

                                async def _peer_worker() -> None:
                                    async with get_async_db() as peer_db:
                                        await peer_db.execute(iso_sql)
                                        await peer_db.execute(snap_sql)
                                        await _run_chunks(peer_db)

                                extra_workers = min(3, len(chunks) - 1)
                                try:
                                    async with asyncio.TaskGroup() as task_group:
                                        task_group.create_task(_run_chunks(snap_db))
                                        for _ in range(extra_workers):
                                            task_group.create_task(_peer_worker())
                                except* PruneCancelled:
                                    raise PruneCancelled()
                            pg_scanned = True
                except PruneCancelled:
                    raise
                except Exception as e:
                    log.warning(
                        f"Postgres chat_message SQL scan failed, falling back to text scan: {e}"
                    )

            if not pg_scanned:
                cm_filter = None
                if not remaining_odd:
                    like_clauses = []
                    for col in chat_message_cols:
                        text_col = cast(col, Text)
                        like_clauses.append(text_col.like("%-%-%-%-%"))
                        like_clauses.append(text_col.like("%collection_name%"))
                    cm_filter = or_(*like_clauses)
                await scan_text_refs(
                    "Scanning chat messages",
                    ChatMessage,
                    ChatMessage.id,
                    chat_message_cols,
                    batch_size=500,
                    extra_filter=cm_filter,
                )

    except Exception:
        # Do NOT return an empty set — callers use this for deletion decisions.
        # An empty preservation set would mark ALL files as orphaned.
        raise

    log.info(f"Found {len(active_file_ids)} active file IDs")
    return active_file_ids, hash_based_collections


def _delete_local_mirrors(refs: list[str]) -> None:
    """Remove any local upload-dir mirror for deleted remote refs."""
    upload_dir = UPLOAD_DIR or str(Path(CACHE_DIR).parent / "uploads")
    for ref in refs:
        local_path = os.path.join(upload_dir, os.path.basename(ref))
        try:
            if os.path.isfile(local_path):
                os.remove(local_path)
        except OSError:
            pass


def _delete_storage_refs_batch(refs: list[str]) -> int:
    """Bulk-delete storage objects where the provider supports batch APIs, with per-ref fallback."""
    if not refs:
        return 0
    provider = (STORAGE_PROVIDER or "local").lower()

    if (
        provider == "s3"
        and hasattr(Storage, "s3_client")
        and hasattr(Storage, "_extract_s3_key")
    ):
        deleted = 0
        for i in range(0, len(refs), 1000):
            batch = refs[i : i + 1000]
            try:
                key_pairs = [(r, Storage._extract_s3_key(r)) for r in batch]
                resp = Storage.s3_client.delete_objects(
                    Bucket=Storage.bucket_name,
                    Delete={
                        "Objects": [{"Key": key} for _r, key in key_pairs],
                        "Quiet": True,
                    },
                )
                failed_keys = (
                    {
                        err.get("Key")
                        for err in (resp.get("Errors") or [])
                        if isinstance(err, dict)
                    }
                    if isinstance(resp, dict)
                    else set()
                )
                succeeded_refs = [r for r, key in key_pairs if key not in failed_keys]
                deleted += len(succeeded_refs)
                _delete_local_mirrors(succeeded_refs)
                for ref, key in key_pairs:
                    if key in failed_keys:
                        try:
                            Storage.delete_file(ref)
                            deleted += 1
                        except Exception as inner_e:
                            log.warning(f"Failed to delete S3 object {ref}: {inner_e}")
            except Exception as e:
                log.debug(f"S3 batch delete failed, falling back per object: {e}")
                for ref in batch:
                    try:
                        Storage.delete_file(ref)
                        deleted += 1
                    except Exception:
                        pass
        return deleted

    if (
        provider == "azure"
        and hasattr(Storage, "container_client")
        and hasattr(Storage.container_client, "delete_blobs")
    ):
        deleted = 0
        for i in range(0, len(refs), 256):
            batch = refs[i : i + 256]
            try:
                Storage.container_client.delete_blobs(
                    *[r.rsplit("/", 1)[-1] for r in batch]
                )
                deleted += len(batch)
                _delete_local_mirrors(batch)
            except Exception as e:
                log.debug(f"Azure batch delete failed, falling back per object: {e}")
                for ref in batch:
                    try:
                        Storage.delete_file(ref)
                        deleted += 1
                    except Exception:
                        pass
        return deleted

    if (
        provider == "gcs"
        and hasattr(Storage, "bucket")
        and hasattr(Storage.bucket, "delete_blobs")
    ):
        deleted = 0
        for i in range(0, len(refs), 100):
            batch = refs[i : i + 100]
            try:
                pairs = []
                for ref in batch:
                    parts = ref.removeprefix("gs://").split("/", 1)
                    if len(parts) < 2:
                        Storage.delete_file(ref)
                        deleted += 1
                    else:
                        pairs.append((ref, parts[1]))
                if pairs:
                    failed_names: Set[str] = set()
                    Storage.bucket.delete_blobs(
                        [name for _r, name in pairs],
                        on_error=lambda blob: failed_names.add(
                            getattr(blob, "name", str(blob))
                        ),
                    )
                    succeeded_refs = [
                        r for r, name in pairs if name not in failed_names
                    ]
                    deleted += len(succeeded_refs)
                    _delete_local_mirrors(succeeded_refs)
                    for ref, name in pairs:
                        if name in failed_names:
                            try:
                                Storage.delete_file(ref)
                                deleted += 1
                            except Exception as inner_e:
                                log.warning(
                                    f"Failed to delete GCS object {ref}: {inner_e}"
                                )
            except Exception as e:
                log.debug(f"GCS batch delete failed, falling back per object: {e}")
                for ref in batch:
                    try:
                        Storage.delete_file(ref)
                        deleted += 1
                    except Exception:
                        pass
        return deleted

    deleted = 0
    for ref in refs:
        try:
            Storage.delete_file(ref)
            deleted += 1
        except Exception as e:
            log.debug(f"Failed to delete storage object {ref}: {e}")
    return deleted


async def cleanup_orphaned_uploads(
    grace_hours: int, active_paths: Optional[Set[str]] = None
) -> int:
    """
    Delete orphaned objects from the configured storage backend
    (local/S3/GCS/Azure). An object is orphaned when its storage ref does
    not match any active File.path in the database.

    Returns the number of objects deleted.
    """
    if active_paths is None:
        active_paths = await _get_active_file_paths()
    deleted_count = 0

    provider = (STORAGE_PROVIDER or "local").lower()
    grace_cutoff = time.time() - grace_hours * 3600

    def _list_orphans():
        return [
            ref
            for ref, name, _size, modified_at in iter_storage_objects(
                skip_names=active_paths
            )
            if ref not in active_paths
            and name not in active_paths
            and not _within_grace(modified_at, grace_hours, grace_cutoff)
            and not (provider in ("gcs", "azure") and "/" in name)
        ]

    try:
        orphans = await asyncio.to_thread(_list_orphans)
        _prog_tick(0, len(orphans))
        batch_size = 500 if provider in ("s3", "azure", "gcs") else 100
        for i in range(0, len(orphans), batch_size):
            batch = orphans[i : i + batch_size]
            deleted_count += await asyncio.to_thread(_delete_storage_refs_batch, batch)
            _prog_tick(len(batch))
            await _pace(len(batch))
    except PruneCancelled:
        raise
    except Exception as e:
        log.error(f"Error scanning storage for orphans: {e}")

    if deleted_count > 0:
        log.info(f"Deleted {deleted_count} orphaned storage objects")

    return deleted_count


async def delete_inactive_users(
    inactive_days: int,
    vector_cleaner=None,
    exempt_admin: bool = True,
    exempt_pending: bool = True,
) -> int:
    """
    Delete users who have been inactive for the specified number of days.

    The primary admin (first user) is always protected, matching Open WebUI's
    admin delete route.
    """
    if inactive_days is None:
        return 0

    cutoff_time = int(time.time()) - (inactive_days * 86400)
    deleted_count = 0

    try:
        primary_admin_id = await get_first_user_id()
        conditions = _inactive_user_sql_conditions(
            cutoff_time, exempt_admin, exempt_pending, primary_admin_id=primary_admin_id
        )
        async with get_async_db() as db:
            users_to_delete = [
                (str(uid), email, last_active_at)
                async for uid, email, last_active_at in stream_rows(
                    db,
                    User.id,
                    User.email,
                    User.last_active_at,
                    filter_clause=and_(*conditions),
                )
            ]

            _prog_tick(0, len(users_to_delete))
            for user_id, user_email, last_active_at in users_to_delete:
                _prog_tick()
                try:
                    # Delete user's automations and their runs
                    await delete_user_automations(user_id, db=db)

                    # Removed before the user, so a failed delete is retried next pass
                    oauth_deleted = await OAuthSessions.delete_sessions_by_user_id(
                        user_id, db=db
                    )
                    if not oauth_deleted:
                        log.error(
                            "Failed to delete OAuth sessions of user %s; user kept",
                            user_id,
                        )
                        await _pace()
                        continue
                    # Direct SQL keeps folder memories on v0.14.0 too.
                    try:
                        user_memories = (
                            await db.execute(
                                select(Memory.id, Memory.folder_id).where(
                                    Memory.user_id == user_id
                                )
                            )
                        ).all()
                        account_memory_ids = [
                            str(mid)
                            for mid, folder_id in user_memories
                            if folder_id is None
                        ]
                        has_folder_memories = len(account_memory_ids) != len(
                            user_memories
                        )
                        if account_memory_ids:
                            await db.execute(
                                delete(Memory).where(
                                    Memory.user_id == user_id,
                                    Memory.folder_id.is_(None),
                                )
                            )
                            await db.commit()
                    except Exception as e:
                        await db.rollback()
                        log.error(
                            "Failed to delete account memories for user %s; user kept: %s",
                            user_id,
                            e,
                        )
                        await _pace()
                        continue
                    if vector_cleaner is not None:
                        if has_folder_memories:
                            for i in range(0, len(account_memory_ids), 500):
                                await asyncio.to_thread(
                                    vector_cleaner.delete_memories,
                                    user_id,
                                    account_memory_ids[i : i + 500],
                                )
                        else:
                            await asyncio.to_thread(
                                vector_cleaner.delete_collection,
                                f"user-memory-{user_id}",
                            )

                    if await Auths.delete_auth_by_id(user_id, db=db):
                        deleted_count += 1
                        await _pace()
                        log.info(
                            f"Deleted inactive user: {user_email} (last active: {last_active_at})"
                        )
                        try:
                            await publish_event(
                                Request(
                                    {
                                        "type": "http",
                                        "method": "GET",
                                        "path": "/internal",
                                        "query_string": b"",
                                        "headers": [],
                                        "scheme": "http",
                                        "app": _STATE["app"],
                                    }
                                ),
                                EVENTS.USER_DELETED,
                                subject_id=user_id,
                                source="prune",
                            )
                        except Exception as e:
                            log.warning(
                                f"Could not announce deleted user {user_id}: {e}"
                            )
                    else:
                        log.error(f"Failed to delete user {user_id}")
                except PruneCancelled:
                    raise
                except Exception as e:
                    log.error(f"Failed to delete user {user_id}: {e}")

    except PruneCancelled:
        raise
    except Exception as e:
        log.error(f"Error during inactive user deletion: {e}")

    return deleted_count


async def delete_user_automations(
    user_id: str, db: Optional[AsyncSession] = None
) -> int:
    """
    Delete all automations and their runs for a given user.

    Called during user deletion to ensure automation data is cleaned up
    before the user row is removed.

    Args:
        user_id: The user ID whose automations should be deleted
        db: Optional database session to reuse

    Returns:
        Number of automations deleted
    """
    if Automation is None:
        return 0

    owns_session = db is None
    deleted_count = 0
    try:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Automation.id).where(Automation.user_id == user_id)
            )
            automation_ids = [row[0] for row in result.fetchall()]

            if not automation_ids:
                return 0

            # Delete runs for these automations first (batched for SQLite)
            batch_size = 500
            if AutomationRun is not None:
                runs_deleted = 0
                for i in range(0, len(automation_ids), batch_size):
                    batch = automation_ids[i : i + batch_size]
                    result = await session.execute(
                        delete(AutomationRun).where(
                            AutomationRun.automation_id.in_(batch)
                        )
                    )
                    runs_deleted += result.rowcount
            else:
                log.warning("AutomationRun model not available, skipping run cleanup")
                runs_deleted = 0

            # Delete the automations themselves
            result = await session.execute(
                delete(Automation).where(Automation.user_id == user_id)
            )
            deleted_count = result.rowcount

            # Commit unconditionally: get_async_db_context only reuses a passed
            # session when DATABASE_ENABLE_SESSION_SHARING is on (off by
            # default), so with a borrowed session this block may hold its OWN
            # session and skipping the commit silently rolls back the deletes
            # while the success log still prints. Committing a caller's session
            # is safe; OWUI managers commit borrowed sessions too.
            await session.commit()

            if deleted_count > 0:
                log.info(
                    f"Deleted {deleted_count} automations and "
                    f"{runs_deleted} automation runs for user {user_id}"
                )

    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"Automation tables do not exist: {e}")
        elif not owns_session:
            raise  # Let caller handle transaction policy
        else:
            log.warning(f"Error deleting automations for user {user_id}: {e}")
    except Exception as e:
        if not owns_session:
            raise  # Let caller handle transaction policy
        log.warning(f"Error deleting automations for user {user_id}: {e}")

    return deleted_count


async def delete_orphaned_automations(active_user_ids: Set[str]) -> int:
    """
    Delete automation rows whose owner user no longer exists.

    Also deletes associated automation_run rows (best-effort) to avoid
    leaving doubly-orphaned records.  If the automation_run table is
    missing or inaccessible, automation deletion still proceeds.

    Uses stream-and-batch-delete to avoid materializing all orphaned IDs
    in memory at once, preserving scalability on large instances.

    Args:
        active_user_ids: Set of user IDs that still exist

    Returns:
        Number of automations deleted

    Raises:
        Exception on operational errors (non-table-missing)
    """
    if Automation is None:
        return 0

    batch_size = 500

    async def _delete_runs_for_batch(db, batch: list) -> int:
        """Best-effort deletion of automation runs for a batch of automation IDs.

        Returns the number of runs deleted.  If the automation_run table
        does not exist, logs a debug message and returns 0 so automation
        deletion can proceed.
        """
        if AutomationRun is None:
            return 0
        try:
            result = await db.execute(
                delete(AutomationRun).where(AutomationRun.automation_id.in_(batch))
            )
            return result.rowcount
        except _TABLE_MISSING_ERRORS as e:
            if _is_table_missing_error(e):
                log.debug(
                    f"automation_run table not available, skipping run cleanup: {e}"
                )
                return 0
            raise

    try:
        async with get_async_db_context() as db:
            # Stream-and-batch: accumulate IDs up to batch_size, then flush
            # a DELETE before accumulating the next batch.
            total_autos_deleted = 0
            total_runs_deleted = 0
            batch = []
            owner_checks = {}

            async for auto_id, auto_uid in _stream_orphan_rows_by_owner(
                db, Automation, Automation.user_id, active_user_ids
            ):
                _prog_tick()
                if await _owner_is_gone(auto_uid, active_user_ids, owner_checks, db=db):
                    batch.append(str(auto_id))

                if len(batch) >= batch_size:
                    # Flush: delete runs first (best-effort), then automations
                    total_runs_deleted += await _delete_runs_for_batch(db, batch)
                    result = await db.execute(
                        delete(Automation).where(Automation.id.in_(batch))
                    )
                    total_autos_deleted += result.rowcount
                    await db.commit()
                    await _pace(len(batch))
                    batch.clear()

            # Flush remaining batch
            if batch:
                total_runs_deleted += await _delete_runs_for_batch(db, batch)
                result = await db.execute(
                    delete(Automation).where(Automation.id.in_(batch))
                )
                total_autos_deleted += result.rowcount

            await db.commit()
            await _pace(len(batch))

            if total_autos_deleted > 0:
                log.info(
                    f"Deleted {total_autos_deleted} orphaned automations and "
                    f"{total_runs_deleted} associated automation runs"
                )
            return total_autos_deleted

    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"Automation table does not exist: {e}")
            return 0
        raise


async def delete_orphaned_automation_runs() -> int:
    """
    Delete automation_run rows whose parent automation no longer exists.

    These can be left behind if an automation was deleted without cleaning
    up its runs, or on SQLite where FK CASCADE is not enforced.

    Uses stream-and-batch-delete to avoid materializing all orphaned IDs
    in memory at once.

    Returns:
        Number of automation_run rows deleted

    Raises:
        Exception on operational errors (non-table-missing)
    """
    if AutomationRun is None or Automation is None:
        return 0

    batch_size = 500

    try:
        async with get_async_db_context() as db:
            # Build the set of valid automation IDs for fast lookup.
            # Automation IDs are few relative to runs, so this is safe.
            valid_auto_ids = set()
            async for (aid,) in stream_rows(db, Automation.id):
                valid_auto_ids.add(aid)

            # Stream runs and batch-delete orphans on-the-fly
            deleted = 0
            batch = []

            async for run_id, parent_id in stream_rows(
                db, AutomationRun.id, AutomationRun.automation_id
            ):
                _prog_tick()
                if parent_id is None or parent_id not in valid_auto_ids:
                    batch.append(str(run_id))

                if len(batch) >= batch_size:
                    result = await db.execute(
                        delete(AutomationRun).where(AutomationRun.id.in_(batch))
                    )
                    deleted += result.rowcount
                    await db.commit()
                    await _pace(len(batch))
                    batch.clear()

            # Flush remaining batch
            if batch:
                result = await db.execute(
                    delete(AutomationRun).where(AutomationRun.id.in_(batch))
                )
                deleted += result.rowcount

            await db.commit()
            await _pace(len(batch))

            if deleted > 0:
                log.info(f"Deleted {deleted} orphaned automation_run rows")
            return deleted

    except _TABLE_MISSING_ERRORS as e:
        if _is_table_missing_error(e):
            log.debug(f"Automation tables do not exist: {e}")
            return 0
        raise


async def delete_orphaned_memory_rows(active_user_ids) -> int:
    """Delete memory rows whose owner no longer exists."""
    deleted = 0
    try:
        async with get_async_db_context() as db:
            batch = []
            owner_checks = {}
            async for mem_id, mem_uid in _stream_orphan_rows_by_owner(
                db,
                Memory,
                Memory.user_id,
                active_user_ids,
                extra_filter=Memory.folder_id.is_(None),
            ):
                if await _owner_is_gone(mem_uid, active_user_ids, owner_checks, db=db):
                    batch.append(mem_id)
                if len(batch) >= 500:
                    result = await db.execute(
                        delete(Memory).where(Memory.id.in_(batch))
                    )
                    deleted += result.rowcount or 0
                    await db.commit()
                    await _pace(len(batch))
                    batch.clear()
            if batch:
                result = await db.execute(delete(Memory).where(Memory.id.in_(batch)))
                deleted += result.rowcount or 0
                await db.commit()
                await _pace(len(batch))
        if deleted:
            log.info(f"Deleted {deleted} orphaned memory rows")
    except PruneCancelled:
        raise
    except Exception as e:
        log.error(f"Error deleting orphaned memory rows: {e}")
    return deleted


def cleanup_audio_cache(max_age_days: Optional[int] = 30) -> int:
    """
    Clean up audio cache files older than specified days.

    Returns:
        Number of files deleted
    """
    if max_age_days is None:
        log.info("Skipping audio cache cleanup (max_age_days is None)")
        return 0

    cutoff_time = time.time() - (max_age_days * 86400)
    deleted_count = 0
    total_size_deleted = 0

    audio_dirs = [
        Path(CACHE_DIR) / "audio" / "speech",
        Path(CACHE_DIR) / "audio" / "transcriptions",
    ]

    for audio_dir in audio_dirs:
        if not audio_dir.exists():
            continue

        try:
            with os.scandir(audio_dir) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file():
                            continue
                        stat_info = entry.stat()
                        if stat_info.st_mtime < cutoff_time:
                            os.unlink(entry.path)
                            deleted_count += 1
                            total_size_deleted += stat_info.st_size
                    except Exception as e:
                        log.error(f"Failed to delete audio file {entry.path}: {e}")

        except Exception as e:
            log.error(f"Error cleaning audio directory {audio_dir}: {e}")

    log.info(
        f"Audio cache cleanup: deleted {deleted_count} files, freed {total_size_deleted} bytes"
    )
    return deleted_count


# ============================================================================
# Orchestration (from standalone_prune.py run_prune, throttled)
# ============================================================================


async def run_prune(form_data: PruneDataForm) -> dict:
    """Run a prune preview (dry_run) or actual deletion; returns a result dict."""
    # Acquire lock to prevent concurrent operations
    if not PruneLock.acquire():
        return {
            "ok": False,
            "error": "A prune operation is already in progress. Please wait for it to complete.",
        }

    _CANCEL["active"] = False  # a stale cancel must never abort a fresh pass
    _CANCEL["last_redis_check"] = 0.0
    await asyncio.to_thread(_redis_set_cancel, False)
    try:
        _prog_begin("preview" if form_data.dry_run else "execute")
        # Get vector database cleaner based on configuration
        vector_cleaner = get_vector_database_cleaner(
            VECTOR_DB,
            get_vector_db_client_or_none(),
            Path(CACHE_DIR),
            enable_milvus_multitenancy=ENABLE_MILVUS_MULTITENANCY_MODE,
            enable_qdrant_multitenancy=ENABLE_QDRANT_MULTITENANCY_MODE,
        )

        if form_data.dry_run:
            log.info("Starting data pruning preview (dry run)")

            # Single lightweight scan of users, files, KBs, shared grants and timer parents
            _prog_stage("Loading users")
            if form_data.delete_inactive_users_days is not None:
                all_users, primary_admin_id = await get_user_activity_rows()
                all_user_ids = {uid for uid, _role, _la in all_users}
                active_user_ids = _active_user_ids_excluding_inactive(
                    all_users, form_data, primary_admin_id=primary_admin_id
                )
            else:
                all_users = None
                primary_admin_id = None
                all_user_ids = await get_all_user_ids()
                active_user_ids = all_user_ids

            _prog_stage("Indexing file rows")
            file_meta = await _scan_file_metadata(form_data.orphan_file_grace_hours)

            _prog_stage("Deciding which knowledge bases to keep")
            kb_user_map = await get_kb_user_map()
            shared_by_type = await get_all_shared_resource_ids(
                _needed_shared_resource_types(form_data),
                active_user_ids,
                expand_folders=False,
            )

            active_kb_ids = await get_preserved_kb_ids(
                form_data,
                active_user_ids,
                kb_map=kb_user_map,
                shared_kbs=shared_by_type.get("knowledge"),
            )
            active_file_ids, hash_based_collections = await get_active_file_ids(
                active_user_ids=active_user_ids,
                preserved_kb_ids=active_kb_ids,
                all_file_ids=file_meta["all_ids"],
            )
            all_file_row_ids = file_meta["all_ids"]

            timer_parent_ids = None
            if form_data.days is not None:
                async with get_async_db_context() as db:
                    timer_parent_ids = await _get_timer_parent_chat_ids(db)

            orphaned_counts = await count_orphaned_records(
                form_data,
                active_file_ids,
                active_user_ids,
                file_meta=file_meta,
                shared_by_type=shared_by_type,
                timer_parent_ids=timer_parent_ids,
            )

            _prog_stage("Counting inactive users")
            inactive_users = await count_inactive_users(
                form_data.delete_inactive_users_days,
                form_data.exempt_admin_users,
                form_data.exempt_pending_users,
                all_users,
                primary_admin_id=primary_admin_id,
            )
            _prog_stage("Counting old chats")
            old_chats = await count_old_chats(
                form_data.days,
                form_data.exempt_archived_chats,
                form_data.exempt_chats_in_folders,
                form_data.exempt_pinned_chats,
                timer_parent_ids=timer_parent_ids,
            )
            old_knowledge_bases = await count_old_knowledge_bases(
                form_data.delete_knowledge_bases_older_than_days,
                form_data.knowledge_bases_age_field,
            )
            _prog_stage("Scanning storage for orphaned uploads")
            orphaned_uploads = await count_orphaned_uploads(
                form_data.orphan_file_grace_hours,
                active_paths=file_meta["active_paths"],
            )
            _prog_stage("Scanning vector collections")
            all_kb_ids = set(kb_user_map)
            folder_memory_author_ids = await get_folder_memory_author_ids()
            orphaned_vector_collections = await asyncio.to_thread(
                vector_cleaner.count_orphaned_collections,
                all_file_row_ids,
                all_kb_ids | hash_based_collections,
                all_user_ids | folder_memory_author_ids,
            )
            _prog_stage("Checking the knowledge-base search index")
            orphaned_kb_metadata = (
                await asyncio.to_thread(
                    vector_cleaner.count_orphaned_kb_metadata, all_kb_ids
                )
                if form_data.delete_orphaned_kb_metadata
                else 0
            )
            stale_kb_files = 0
            if form_data.delete_stale_kb_chunks:
                stale = await get_stale_kb_file_ids(
                    vector_cleaner,
                    active_kb_ids,
                    form_data.orphan_file_grace_hours,
                    recent_file_ids=file_meta["recent_ids"],
                )
                stale_kb_files = sum(len(file_ids) for file_ids in stale.values())
            orphaned_memories = 0
            if form_data.delete_orphaned_memories:
                memory_ids_by_user, orphaned_mem_rows = await get_memory_ids_by_user(
                    active_user_ids, return_orphan_count=True
                )
                _prog_stage("Reconciling memory embeddings", len(memory_ids_by_user))
                orphaned_memories = (
                    await asyncio.to_thread(
                        vector_cleaner.count_orphaned_memories, memory_ids_by_user
                    )
                    + orphaned_mem_rows
                )
            _prog_stage("Counting audio cache files")
            audio_cache_files = await asyncio.to_thread(
                count_audio_cache_files, form_data.audio_cache_max_age_days
            )
            _prog_stage("Counting old channel messages")
            old_channel_messages = await count_old_channel_messages(
                form_data.channel_message_max_age_days,
                form_data.exempt_pinned_channel_messages,
            )

            result = PrunePreviewResult(
                inactive_users=inactive_users,
                old_chats=old_chats,
                old_knowledge_bases=old_knowledge_bases,
                orphaned_chats=orphaned_counts["chats"],
                orphaned_files=orphaned_counts["files"],
                orphaned_tools=orphaned_counts["tools"],
                orphaned_functions=orphaned_counts["functions"],
                orphaned_prompts=orphaned_counts["prompts"],
                orphaned_knowledge_bases=orphaned_counts["knowledge_bases"],
                orphaned_models=orphaned_counts["models"],
                orphaned_notes=orphaned_counts["notes"],
                orphaned_skills=orphaned_counts["skills"],
                orphaned_folders=orphaned_counts["folders"],
                folder_memories=orphaned_counts["folder_memories"],
                orphaned_uploads=orphaned_uploads,
                orphaned_vector_collections=orphaned_vector_collections,
                orphaned_kb_metadata=orphaned_kb_metadata,
                stale_kb_files=stale_kb_files,
                orphaned_memories=orphaned_memories,
                audio_cache_files=audio_cache_files,
                orphaned_chat_messages=orphaned_counts["chat_messages"],
                orphaned_automations=orphaned_counts["automations"],
                orphaned_automation_runs=orphaned_counts["automation_runs"],
                old_channel_messages=old_channel_messages,
                orphaned_channels=orphaned_counts["channels"],
                orphaned_channel_messages=orphaned_counts["channel_messages"],
            )

            log.info("Data pruning preview completed")
            return {"ok": True, "dry_run": True, "preview": result}

        # Actual deletion logic (dry_run=False)
        log.info("Starting data pruning process (ACTUAL DELETION)")

        # Stage 0: Delete inactive users (if enabled)
        deleted_users = 0
        if form_data.delete_inactive_users_days is not None:
            _prog_stage("Deleting inactive users")
            log.info(
                f"Deleting users inactive for more than {form_data.delete_inactive_users_days} days"
            )
            deleted_users = await delete_inactive_users(
                form_data.delete_inactive_users_days,
                vector_cleaner,
                form_data.exempt_admin_users,
                form_data.exempt_pending_users,
            )
            if deleted_users > 0:
                log.info(f"Deleted {deleted_users} inactive users")
            else:
                log.info("No inactive users found to delete")
        else:
            log.info("Skipping inactive user deletion (disabled)")

        # Stage 1: Delete old chats — keyset-stream on (updated_at, id) and batch-delete
        if form_data.days is not None:
            cutoff_time = int(time.time()) - (form_data.days * 86400)

            async with get_async_db() as db:
                timer_parent_ids = await _get_timer_parent_chat_ids(db)
                conditions = _old_chat_filter(cutoff_time, timer_parent_ids)
                if form_data.exempt_archived_chats:
                    conditions &= or_(Chat.archived == False, Chat.archived == None)
                if form_data.exempt_pinned_chats and hasattr(Chat, "pinned"):
                    conditions &= or_(Chat.pinned == False, Chat.pinned == None)
                if form_data.exempt_chats_in_folders:
                    if hasattr(Chat, "folder_id"):
                        conditions &= Chat.folder_id == None

                _prog_stage(
                    "Deleting old chats", await _count_rows(db, Chat, conditions)
                )
                deleted = 0
                chat_batch: list[str] = []
                async for chat_id in _stream_old_chat_ids(db, conditions):
                    chat_batch.append(chat_id)
                    if len(chat_batch) >= 200:
                        deleted += await _delete_chats_batch(db, chat_batch)
                        _prog_tick(len(chat_batch))
                        await _pace(len(chat_batch))
                        chat_batch.clear()
                if chat_batch:
                    deleted += await _delete_chats_batch(db, chat_batch)
                    _prog_tick(len(chat_batch))
                    await _pace(len(chat_batch))
                if deleted > 0:
                    log.info(
                        f"Deleting {deleted} old chats (idle for {form_data.days} days)"
                    )
                else:
                    log.info(f"No chats found idle for {form_data.days} days")
        else:
            log.info("Skipping chat deletion (days parameter is None)")

        # Stage 1b: Delete old knowledge bases (age-based retention policy).
        # Runs before the preservation set is built so the KB's now-unreferenced
        # files, uploads and per-file vector collections are reclaimed by the
        # normal orphan sweep in Stages 3-4.
        if form_data.delete_knowledge_bases_older_than_days is not None:
            _prog_stage("Deleting old knowledge bases")
            deleted_old_kbs = await delete_old_knowledge_bases(
                form_data.delete_knowledge_bases_older_than_days,
                vector_cleaner,
                form_data.knowledge_bases_age_field,
            )
            if deleted_old_kbs > 0:
                log.info(
                    f"Deleted {deleted_old_kbs} knowledge bases older than "
                    f"{form_data.delete_knowledge_bases_older_than_days} days "
                    f"(by {form_data.knowledge_bases_age_field})"
                )
            else:
                log.info(
                    f"No knowledge bases found older than "
                    f"{form_data.delete_knowledge_bases_older_than_days} days"
                )
        else:
            log.info("Skipping age-based knowledge base deletion (disabled)")

        # Stage 1c: junction hygiene. SQLite never enforces the declared
        # cascades, so deleted chats/KBs/channels strand junction rows; stale
        # chat_file rows would pin deleted chats' attachments as active forever.
        # Must run BEFORE the preservation set is built.
        _prog_stage("Cleaning junction tables")
        await cleanup_dangling_junction_rows()

        # Stage 2: Build preservation set
        log.info("Building preservation set")

        _prog_stage("Building preservation set")
        active_user_ids = await get_all_user_ids()
        log.info(f"Found {len(active_user_ids)} active users")

        shared_by_type = await get_all_shared_resource_ids(
            _needed_shared_resource_types(form_data),
            active_user_ids,
            expand_folders=False,
        )

        active_kb_ids = await get_preserved_kb_ids(
            form_data, active_user_ids, shared_kbs=shared_by_type.get("knowledge")
        )
        log.info(f"Found {len(active_kb_ids)} preserved knowledge bases")
        owner_checks = {}

        shared_models = shared_by_type.get("model", set())
        shared_prompts = shared_by_type.get("prompt", set())
        shared_tools = shared_by_type.get("tool", set())
        preserved_folder_ids = (
            await get_preserved_folder_ids(
                form_data, active_user_ids, shared_folders=shared_by_type.get("folder")
            )
            if form_data.delete_orphaned_notes or form_data.delete_orphaned_folders
            else set()
        )
        preserved_note_ids = (
            await get_preserved_note_ids(
                form_data,
                active_user_ids,
                preserved_folder_ids,
                shared_notes=shared_by_type.get("note"),
            )
            if form_data.delete_orphaned_notes
            else set()
        )
        shared_skills = shared_by_type.get("skill", set())

        # Stage 3: Delete orphaned database records
        log.info("Deleting orphaned database records")

        deleted_kbs = 0
        if form_data.delete_orphaned_knowledge_bases:
            _prog_stage("Deleting orphaned knowledge bases")
            deleted_kb_ids = []
            async with get_async_db() as db:
                orphan_kb_ids = []
                async for kb_id, owner_id in _stream_orphan_rows_by_owner(
                    db, Knowledge, Knowledge.user_id, active_user_ids
                ):
                    if str(kb_id) not in active_kb_ids and await _owner_is_gone(
                        owner_id, active_user_ids, owner_checks, db=db
                    ):
                        orphan_kb_ids.append(str(kb_id))
                _prog_tick(0, len(orphan_kb_ids))
                for kb_id in orphan_kb_ids:
                    _raise_if_cancelled()
                    _prog_tick()
                    if await asyncio.to_thread(vector_cleaner.delete_collection, kb_id):
                        await Knowledges.delete_knowledge_by_id(kb_id, db=db)
                        deleted_kb_ids.append(kb_id)
                        deleted_kbs += 1
                        await db.commit()
                        await _pace()

            if deleted_kb_ids:
                await asyncio.to_thread(
                    vector_cleaner.delete_kb_metadata, deleted_kb_ids
                )
            if deleted_kbs > 0:
                log.info(f"Deleted {deleted_kbs} orphaned knowledge bases")
        else:
            log.info("Skipping knowledge base deletion (disabled)")

        # Every pass, so links a cancelled or crashed pass left behind heal too
        await _dereference_knowledge_from_models()

        deleted_others = 0

        # Chats — use DISTINCT user_id index fast path + batched deletes
        if form_data.delete_orphaned_chats:
            chats_deleted = 0
            async with get_async_db() as db:
                _prog_stage("Deleting chats of deleted users")
                chat_batch: list[str] = []
                async for chat_id, chat_uid in _stream_orphan_rows_by_owner(
                    db, Chat, Chat.user_id, active_user_ids
                ):
                    if await _owner_is_gone(
                        chat_uid, active_user_ids, owner_checks, db=db
                    ):
                        chat_batch.append(chat_id)
                        if len(chat_batch) >= 200:
                            n_del = await _delete_chats_batch(db, chat_batch)
                            chats_deleted += n_del
                            deleted_others += n_del
                            _prog_tick(len(chat_batch))
                            await _pace(len(chat_batch))
                            chat_batch.clear()
                if chat_batch:
                    n_del = await _delete_chats_batch(db, chat_batch)
                    chats_deleted += n_del
                    deleted_others += n_del
                    _prog_tick(len(chat_batch))
                    await _pace(len(chat_batch))
            if chats_deleted > 0:
                log.info(f"Deleted {chats_deleted} orphaned chats")
        else:
            log.info("Skipping orphaned chat deletion (disabled)")

        if form_data.delete_orphaned_tools:
            tools_deleted = 0
            _prog_stage("Deleting orphaned tools")
            async with get_async_db() as db:
                async for tool_id, tool_uid in _stream_orphan_rows_by_owner(
                    db, Tool, Tool.user_id, active_user_ids
                ):
                    _prog_tick()
                    if await _owner_is_gone(
                        tool_uid, active_user_ids, owner_checks, db=db
                    ):
                        if str(tool_id) in shared_tools:
                            continue
                        await Tools.delete_tool_by_id(tool_id, db=db)
                        tools_deleted += 1
                        deleted_others += 1
                        await db.commit()
                        await _pace()
            if tools_deleted > 0:
                log.info(f"Deleted {tools_deleted} orphaned tools")
        else:
            log.info("Skipping tool deletion (disabled)")

        if form_data.delete_orphaned_functions:
            functions_deleted = 0
            _prog_stage("Deleting orphaned functions")
            async with get_async_db() as db:
                async for fn_id, fn_uid in _stream_orphan_rows_by_owner(
                    db, Function, Function.user_id, active_user_ids
                ):
                    _prog_tick()
                    if await _owner_is_gone(
                        fn_uid, active_user_ids, owner_checks, db=db
                    ):
                        await Functions.delete_function_by_id(fn_id, db=db)
                        functions_deleted += 1
                        deleted_others += 1
                        await db.commit()
                        await _pace()
            if functions_deleted > 0:
                log.info(f"Deleted {functions_deleted} orphaned functions")
        else:
            log.info("Skipping function deletion (disabled)")

        if form_data.delete_orphaned_notes:
            notes_deleted = 0
            _prog_stage("Deleting orphaned notes")
            async with get_async_db() as db:
                async for note_id, note_uid in _stream_orphan_rows_by_owner(
                    db, Note, Note.user_id, active_user_ids
                ):
                    _prog_tick()
                    if await _owner_is_gone(
                        note_uid, active_user_ids, owner_checks, db=db
                    ):
                        if str(note_id) in preserved_note_ids:
                            continue
                        await Notes.delete_note_by_id(note_id, db=db)
                        notes_deleted += 1
                        deleted_others += 1
                        await db.commit()
                        await _pace()
            if notes_deleted > 0:
                log.info(f"Deleted {notes_deleted} orphaned notes")
        else:
            log.info("Skipping note deletion (disabled)")

        if form_data.delete_orphaned_skills:
            skills_deleted = 0
            _prog_stage("Deleting orphaned skills")
            async with get_async_db() as db:
                async for skill_id, skill_uid in _stream_orphan_rows_by_owner(
                    db, Skill, Skill.user_id, active_user_ids
                ):
                    _prog_tick()
                    if await _owner_is_gone(
                        skill_uid, active_user_ids, owner_checks, db=db
                    ):
                        if str(skill_id) in shared_skills:
                            continue
                        await Skills.delete_skill_by_id(skill_id, db=db)
                        skills_deleted += 1
                        deleted_others += 1
                        await db.commit()
                        await _pace()
            if skills_deleted > 0:
                log.info(f"Deleted {skills_deleted} orphaned skills")
        else:
            log.info("Skipping skill deletion (disabled)")

        if form_data.delete_orphaned_prompts:
            prompts_deleted = 0
            _prog_stage("Deleting orphaned prompts")
            async with get_async_db() as db:
                async for _pid, prompt_uid, command in _stream_orphan_rows_by_owner(
                    db,
                    Prompt,
                    Prompt.user_id,
                    active_user_ids,
                    extra_cols=(Prompt.command,),
                ):
                    _prog_tick()
                    if await _owner_is_gone(
                        prompt_uid, active_user_ids, owner_checks, db=db
                    ):
                        if str(_pid) in shared_prompts:
                            continue
                        await Prompts.delete_prompt_by_command(command, db=db)
                        prompts_deleted += 1
                        deleted_others += 1
                        await db.commit()
                        await _pace()
            if prompts_deleted > 0:
                log.info(f"Deleted {prompts_deleted} orphaned prompts")
        else:
            log.info("Skipping prompt deletion (disabled)")

        if form_data.delete_orphaned_models:
            models_deleted = 0
            _prog_stage("Deleting orphaned models")
            async with get_async_db() as db:
                async for model_id, model_uid in _stream_orphan_rows_by_owner(
                    db, Model, Model.user_id, active_user_ids
                ):
                    _prog_tick()
                    if await _owner_is_gone(
                        model_uid, active_user_ids, owner_checks, db=db
                    ):
                        if str(model_id) in shared_models:
                            continue
                        await Models.delete_model_by_id(model_id, db=db)
                        models_deleted += 1
                        deleted_others += 1
                        await db.commit()
                        await _pace()
            if models_deleted > 0:
                log.info(f"Deleted {models_deleted} orphaned models")
        else:
            log.info("Skipping model deletion (disabled)")

        if form_data.delete_orphaned_folders:
            folders_deleted = 0
            deleted_folder_ids = []
            _prog_stage("Deleting orphaned folders")
            async with get_async_db() as db:
                folder_batch: list[str] = []

                async def _flush_folders():
                    nonlocal folders_deleted, deleted_others
                    if not folder_batch:
                        return
                    result = await db.execute(
                        delete(Folder).where(Folder.id.in_(folder_batch))
                    )
                    if AccessGrant is not None:
                        await db.execute(
                            delete(AccessGrant).where(
                                and_(
                                    AccessGrant.resource_type == "folder",
                                    AccessGrant.resource_id.in_(folder_batch),
                                )
                            )
                        )
                    if FolderViewState is not None:
                        await db.execute(
                            delete(FolderViewState).where(
                                FolderViewState.folder_id.in_(folder_batch)
                            )
                        )
                    if delete_resource_pins is not None:
                        await delete_resource_pins("folder", folder_batch, db)
                    n_del = result.rowcount or 0
                    folders_deleted += n_del
                    deleted_others += n_del
                    deleted_folder_ids.extend(folder_batch)
                    _prog_tick(len(folder_batch))
                    await db.commit()
                    await _pace(len(folder_batch))
                    folder_batch.clear()

                async for folder_id, folder_uid in _stream_orphan_rows_by_owner(
                    db, Folder, Folder.user_id, active_user_ids
                ):
                    if await _owner_is_gone(
                        folder_uid, active_user_ids, owner_checks, db=db
                    ):
                        if str(folder_id) in preserved_folder_ids:
                            continue
                        folder_batch.append(str(folder_id))
                        if len(folder_batch) >= 200:
                            await _flush_folders()
                await _flush_folders()
            if deleted_folder_ids and hasattr(
                Memories, "delete_memories_by_folder_ids"
            ):
                _prog_stage(
                    "Deleting memories in deleted folders", len(deleted_folder_ids)
                )
                folder_memories_deleted = 0
                batch_size = 500
                for i in range(0, len(deleted_folder_ids), batch_size):
                    batch = deleted_folder_ids[i : i + batch_size]
                    batch_deleted = 0
                    for memory_user_id, memory_ids in (
                        await Memories.delete_memories_by_folder_ids(batch)
                    ).items():
                        await asyncio.to_thread(
                            vector_cleaner.delete_memories, memory_user_id, memory_ids
                        )
                        batch_deleted += len(memory_ids)
                    folder_memories_deleted += batch_deleted
                    _prog_tick(len(batch))
                    await _pace(batch_deleted)
                if folder_memories_deleted > 0:
                    log.info(
                        f"Deleted {folder_memories_deleted} memories in deleted folders"
                    )
            if folders_deleted > 0:
                log.info(f"Deleted {folders_deleted} orphaned folders")
        else:
            log.info("Skipping folder deletion (disabled)")

        if deleted_others > 0:
            log.info(f"Total other orphaned records deleted: {deleted_others}")

        # Stage 3b: Delete orphaned chat messages
        if form_data.delete_orphaned_chat_messages:
            _prog_stage("Deleting orphaned chat messages")
            deleted_chat_messages = await delete_orphaned_chat_messages()
            if deleted_chat_messages > 0:
                log.info(f"Deleted {deleted_chat_messages} orphaned chat messages")
        else:
            log.info("Skipping orphaned chat_message deletion (disabled)")

        # Stage 3c: Delete orphaned automations and automation runs
        if form_data.delete_orphaned_automations:
            _prog_stage("Deleting orphaned automations")
            deleted_automations = await delete_orphaned_automations(active_user_ids)
            if deleted_automations > 0:
                log.info(f"Deleted {deleted_automations} orphaned automations")

            deleted_automation_runs = await delete_orphaned_automation_runs()
            if deleted_automation_runs > 0:
                log.info(f"Deleted {deleted_automation_runs} orphaned automation runs")
        else:
            log.info("Skipping orphaned automation deletion (disabled)")

        # Stage 3d: Channel pruning. Runs before Stage 4 so that files attached to
        # pruned channel content become unreferenced and get cleaned below.
        if form_data.delete_orphaned_channels:
            _prog_stage("Deleting orphaned channels")
            deleted_channels = await delete_orphaned_channels(active_user_ids)
            if deleted_channels > 0:
                log.info(f"Deleted {deleted_channels} orphaned channels")
        else:
            log.info("Skipping orphaned channel deletion (disabled)")

        if form_data.delete_orphaned_channel_messages:
            _prog_stage("Deleting orphaned channel messages")
            deleted_ch_msgs = await delete_orphaned_channel_messages()
            if deleted_ch_msgs > 0:
                log.info(f"Deleted {deleted_ch_msgs} orphaned channel messages")
        else:
            log.info("Skipping orphaned channel message deletion (disabled)")

        if form_data.channel_message_max_age_days is not None:
            _prog_stage("Deleting old channel messages")
            deleted_old_ch_msgs = await delete_old_channel_messages(
                form_data.channel_message_max_age_days,
                form_data.exempt_pinned_channel_messages,
            )
            if deleted_old_ch_msgs > 0:
                log.info(
                    f"Deleted {deleted_old_ch_msgs} channel messages older than "
                    f"{form_data.channel_message_max_age_days} days"
                )
        else:
            log.info("Skipping age-based channel message deletion (disabled)")

        # Stage 4: Clean up orphaned physical files and vector collections.
        _prog_stage("Cleaning junction tables")
        await cleanup_dangling_junction_rows()
        log.info("Computing preservation sets after deletions")
        _prog_stage("Computing preservation set")
        active_user_ids = await get_all_user_ids()
        active_kb_ids = await get_preserved_kb_ids(form_data, active_user_ids)
        active_file_ids, hash_based_collections = await get_active_file_ids(
            active_user_ids=active_user_ids, preserved_kb_ids=active_kb_ids
        )

        deleted_files = 0
        # A file is orphaned only when unreferenced; batch-check links & delete rows/storage
        grace_cutoff = (
            int(time.time())
            - max(0, int(getattr(form_data, "orphan_file_grace_hours", 0) or 0)) * 3600
        )
        age_filter = or_(File.created_at.is_(None), File.created_at <= grace_cutoff)
        async with get_async_db() as db:
            _prog_stage(
                "Sweeping orphaned files", await _count_rows(db, File, age_filter)
            )
            candidate_batch: list[tuple[str, Optional[str]]] = []

            async def _flush_orphan_files():
                nonlocal deleted_files
                if not candidate_batch:
                    return
                batch_ids = [fid for fid, _path in candidate_batch]
                linked_ids = await _linked_file_ids_in_batch(db, batch_ids)
                to_delete = [
                    (fid, path)
                    for fid, path in candidate_batch
                    if fid not in linked_ids
                ]
                candidate_batch.clear()
                if not to_delete:
                    return
                del_ids = [fid for fid, _path in to_delete]
                succeeded_paths: list[str] = []
                try:
                    result = await db.execute(delete(File).where(File.id.in_(del_ids)))
                    await db.commit()
                    deleted_files += result.rowcount or 0
                    succeeded_paths = [path for _fid, path in to_delete if path]
                except Exception as e:
                    await db.rollback()
                    log.warning(
                        f"Batch file row delete failed, falling back per file: {e}"
                    )
                    for fid, fpath in to_delete:
                        try:
                            res = await db.execute(delete(File).where(File.id == fid))
                            await db.commit()
                            if res.rowcount:
                                deleted_files += res.rowcount
                                if fpath:
                                    succeeded_paths.append(fpath)
                        except Exception as inner_e:
                            await db.rollback()
                            log.warning(
                                f"File row {fid} not deleted; keeping its bytes: {inner_e}"
                            )
                if succeeded_paths:
                    await asyncio.to_thread(_delete_storage_refs_batch, succeeded_paths)
                # Standalone file-{id} vector collections are swept in bulk by
                # cleanup_orphaned_collections immediately below.
                await _pace(len(del_ids))

            async for fid, fpath in stream_rows(
                db, File.id, File.path, filter_clause=age_filter
            ):
                _prog_tick()
                file_id = str(fid)
                if file_id not in active_file_ids:
                    candidate_batch.append((file_id, fpath))
                    if len(candidate_batch) >= 250:
                        await _flush_orphan_files()
            await _flush_orphan_files()

        if deleted_files > 0:
            log.info(f"Deleted {deleted_files} orphaned files")

        log.info("Cleaning up orphaned physical files")

        _prog_stage("Deleting orphaned uploads from storage")
        deleted_uploads = await cleanup_orphaned_uploads(
            form_data.orphan_file_grace_hours
        )
        if deleted_uploads > 0:
            log.info(f"Deleted {deleted_uploads} orphaned upload files")

        # Audio cache cleanup
        if form_data.audio_cache_max_age_days is not None:
            _prog_stage("Cleaning audio cache")
            log.info(
                f"Cleaning audio cache files older than {form_data.audio_cache_max_age_days} days"
            )
            await asyncio.to_thread(
                cleanup_audio_cache, form_data.audio_cache_max_age_days
            )

        # Use modular vector database cleanup
        _prog_stage("Cleaning vector collections")
        warnings = []
        # Reuse hash_based_collections from Stage 4's scan above (avoids a full 2nd DB scan).
        referenced = {"hash_based_collections": hash_based_collections}
        load_active_ids = _blocking_on_loop(
            lambda: get_current_active_ids(form_data, referenced)
        )
        _, vector_error = await asyncio.to_thread(
            vector_cleaner.cleanup_orphaned_collections, load_active_ids
        )
        if vector_error:
            warnings.append(f"Vector cleanup warning: {vector_error}")
            log.warning(f"Vector cleanup completed with errors: {vector_error}")

        # Clean orphaned KB metadata embeddings
        if form_data.delete_orphaned_kb_metadata:
            _prog_stage("Cleaning the knowledge-base search index")
            deleted_kb_meta = await asyncio.to_thread(
                vector_cleaner.cleanup_orphaned_kb_metadata,
                _blocking_on_loop(lambda: get_current_active_kb_ids(form_data)),
            )
            if deleted_kb_meta > 0:
                log.info(f"Deleted {deleted_kb_meta} orphaned KB metadata embeddings")
        else:
            log.info("Skipping orphaned KB metadata cleanup (disabled)")

        # Chunks of files removed from a knowledge base while their file row lives on.
        if form_data.delete_stale_kb_chunks:
            stale = await get_stale_kb_file_ids(
                vector_cleaner, active_kb_ids, form_data.orphan_file_grace_hours
            )
            _prog_stage(
                "Deleting stale knowledge base embeddings",
                sum(len(file_ids) for file_ids in stale.values()),
            )
            deleted_stale = await asyncio.to_thread(
                vector_cleaner.delete_kb_file_chunks, stale
            )
            if deleted_stale > 0:
                log.info(
                    f"Deleted stale embeddings of {deleted_stale} removed knowledge base files"
                )
        else:
            log.info("Skipping stale KB chunk cleanup (disabled)")

        # Clean orphaned memories (memories deleted by active users that
        # left their vector point behind).
        if form_data.delete_orphaned_memories:
            await delete_orphaned_memory_rows(active_user_ids)
            memory_user_ids = active_user_ids | await get_folder_memory_author_ids()
            _prog_stage("Reconciling memory embeddings", len(memory_user_ids))
            deleted_mem = await asyncio.to_thread(
                vector_cleaner.cleanup_orphaned_memories,
                memory_user_ids,
                _blocking_on_loop(get_memory_ids_by_user),
            )
            if deleted_mem > 0:
                log.info(f"Deleted {deleted_mem} orphaned memories")
        else:
            log.info("Skipping orphaned memory cleanup (disabled)")

        # Stage 5: Database optimization (optional)
        #
        # VACUUM is a DDL/maintenance command that CANNOT run inside a
        # transaction.  The async engine always opens a transaction, so we
        # use the sync engine directly with a raw DBAPI connection in
        # autocommit mode.  The sync engine is retained by Open WebUI
        # specifically for startup and maintenance tasks.
        if form_data.run_vacuum:
            _prog_stage("Running VACUUM")
            await asyncio.to_thread(_run_vacuum_sync, vector_cleaner)
        else:
            log.info("Skipping VACUUM optimization (not enabled)")

        # Log any warnings collected during pruning
        if warnings:
            log.warning(f"Data pruning completed with warnings: {'; '.join(warnings)}")

        log.info("Data pruning completed successfully")
        return {"ok": True, "dry_run": False, "warnings": warnings}

    except Exception as e:
        log.exception(f"Error during data pruning: {e}")
        return {"ok": False, "error": str(e)}
    finally:
        # Always release lock, even if operation fails or is cancelled
        # (PruneCancelled is a BaseException and passes straight through here).
        _CANCEL["active"] = False
        _CANCEL["last_redis_check"] = 0.0
        await asyncio.to_thread(_redis_set_cancel, False)
        _prog_end()
        PruneLock.release()


# ===========================================================================
# Live reload broadcast
# ---------------------------------------------------------------------------
# Each load publishes over Redis; a peer whose cached code differs from the
# database re-executes it. register(app) is yours and must be idempotent; gate
# each producer on reload_active(app).
# ===========================================================================
RELOAD_STATE_ATTR = "_owui_live_reload"  # {key: {active, exec_id, listener, impl}}
# Bump when the listener changes: a newer copy replaces a running listener.
RELOAD_IMPL_VERSION = 3
RELOAD_EXEC_ID = uuid.uuid4().hex  # new on every exec of this source
# Open WebUI runs each function as module "function_<id>_<hex>" (older: "function_<id>").
RELOAD_FUNCTION_ID = re.sub(r"_[0-9a-f]{32}$", "", __name__.removeprefix("function_"))

reload_log = logging.getLogger("owui-live-reload")
# asyncio only keeps weak references to tasks.
reload_tasks: set = set()


def reload_state(app: Any) -> dict:
    registry = getattr(app.state, RELOAD_STATE_ATTR, None)
    if not isinstance(registry, dict):
        registry = {}
        app.state.__setattr__(RELOAD_STATE_ATTR, registry)
    return registry.setdefault(ASSET_KEY, {})


def reload_active(app: Any) -> bool:
    return bool(reload_state(app).get("active"))


def reload_channel(key: Optional[str] = None) -> str:
    from open_webui.env import REDIS_KEY_PREFIX

    return f"{REDIS_KEY_PREFIX}:live-reload:{key or ASSET_KEY}"


def reload_mark_loaded(app: Any) -> None:
    register(app)
    state = reload_state(app)
    state["active"] = True
    state["exec_id"] = RELOAD_EXEC_ID


async def reload_publish(app: Any, active: bool, key: Optional[str] = None) -> None:
    redis = getattr(app.state, "redis", None)
    if redis is None:
        return
    try:
        await redis.publish(
            reload_channel(key),
            JSONCodec.dumps({"active": active, "exec_id": RELOAD_EXEC_ID}),
        )
    except Exception as e:
        reload_log.warning("[%s] publish failed: %s", ASSET_KEY, type(e).__name__)


async def reload_ensure_listener(app: Any) -> None:
    state = reload_state(app)
    listener = state.get("listener")
    if listener is not None:
        # True: an older copy is still subscribing; it gets replaced on a later event.
        if listener is True or state.get("impl", 0) >= RELOAD_IMPL_VERSION:
            return
        listener.cancel()
    redis = getattr(app.state, "redis", None)
    if redis is None:
        return

    from types import SimpleNamespace

    from open_webui.models.functions import Functions
    from open_webui.utils.plugin import (
        get_function_module_from_cache,
        get_functions_cache,
    )

    async def listen():
        delay = 1
        while True:
            pubsub = redis.pubsub()
            connected_at = None
            try:
                await pubsub.subscribe(reload_channel())
                connected_at = asyncio.get_running_loop().time()
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    payload = JSONCodec.loads(message["data"])
                    if not payload["active"]:
                        state["active"] = False
                        state["disabled"] = True
                        continue
                    exec_id = payload.get("exec_id")
                    if state.get("active") and exec_id and exec_id == state.get("exec_id"):
                        continue
                    state["disabled"] = False
                    was_active = state.get("active")
                    # Enable broadcasts arrive before is_active commits; bootstrap trusts this flag.
                    state["active"] = True
                    context = SimpleNamespace(app=app)
                    if not was_active:
                        # Force a fresh exec so its bootstrap registers again.
                        get_functions_cache(context).pop(RELOAD_FUNCTION_ID, None)
                    try:
                        function_module, _, _ = await get_function_module_from_cache(
                            context, RELOAD_FUNCTION_ID
                        )
                        # Peers never see a valves save; re-read them like Open WebUI's dispatch does.
                        if hasattr(function_module, "Valves"):
                            valves = await Functions.get_function_valves_by_id(
                                RELOAD_FUNCTION_ID
                            )
                            try:
                                function_module.valves = function_module.Valves(
                                    **(valves or {})
                                )
                            except Exception as e:
                                reload_log.warning(
                                    "[%s] invalid stored valves, using defaults: %s",
                                    ASSET_KEY,
                                    type(e).__name__,
                                )
                                function_module.valves = function_module.Valves()
                    except Exception as e:
                        reload_log.warning(
                            "[%s] reload from db failed: %s",
                            ASSET_KEY,
                            type(e).__name__,
                        )
            except Exception as e:
                # Only a link that held for a minute starts a new outage; flaps don't.
                now = asyncio.get_running_loop().time()
                if connected_at is not None and now - connected_at > 60:
                    delay = 1
                if delay == 1:
                    reload_log.warning(
                        "[%s] listener failed: %s, retrying until Redis is back",
                        ASSET_KEY,
                        type(e).__name__,
                    )
            finally:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    state["listener"] = asyncio.create_task(listen())
    state["impl"] = RELOAD_IMPL_VERSION


def reload_bootstrap() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def bootstrap():
        try:
            from open_webui.main import app
            from open_webui.models.functions import Functions

            own = await Functions.get_function_by_id(RELOAD_FUNCTION_ID)
            # Loading a disabled function (e.g. for its valves) must not switch it on.
            if own is None or not (own.is_active or reload_active(app)):
                return
            reload_mark_loaded(app)
            await reload_ensure_listener(app)
            await reload_publish(app, True)
        except Exception as e:
            reload_log.warning("[%s] bootstrap failed: %s", ASSET_KEY, type(e).__name__)

    task = loop.create_task(bootstrap())
    reload_tasks.add(task)
    task.add_done_callback(reload_tasks.discard)


async def reload_on_event(
    app: Any, event: Optional[dict], event_name: Optional[str]
) -> None:
    await reload_ensure_listener(app)
    state = reload_state(app)

    subject_id = ((event or {}).get("subject") or {}).get("id")
    asset_withdraw_deleted(app, event, event_name)
    if event_name == "function.deleted" and subject_id:
        # Its own listeners on other containers switch its fragment off.
        await reload_publish(app, False, f"function_{subject_id}")

    is_own = subject_id == RELOAD_FUNCTION_ID
    # function.disable_started/enable_started: old names up to Open WebUI 0.13.5, remove them in a future version.
    if is_own and event_name in ("function.disabling", "function.disable_started"):
        state["active"] = False
        state["disabled"] = True
        await reload_publish(app, False)
        return
    if is_own and event_name in ("function.enabling", "function.enable_started"):
        state["disabled"] = False
    elif state.get("disabled"):
        # Events read the function list before is_active commits and still arrive.
        return
    if is_own and event_name in ("function.valves_updated", "function.updated"):
        await reload_publish(app, True)

    current = state.get("active") and state.get("exec_id") == RELOAD_EXEC_ID
    if current and event_name != "system.startup.completed":
        return
    reload_mark_loaded(app)
    await reload_publish(app, True)


# =========================== end live reload block =========================


# ===========================================================================
# Shared static-asset registry
# --- KEEP BYTE-IDENTICAL IN EVERY PLUGIN THAT USES IT ----------------------
# ---------------------------------------------------------------------------
# Each plugin publishes a fragment into one app.state registry and the route
# composes them per request, so load order is irrelevant. Per-process: each
# container serves what it has loaded.
#
# Contract:
#   * ASSET_REGISTRY_ATTR, ASSET_ROUTE_ATTR, the entry shape and the paths are
#     the interop surface. The route owner's copy serves everyone.
#   * Fragments are keyed by the plugin's module name (ASSET_KEY), which Open
#     WebUI keeps unique per install.
#   * Lower `order` composes first (default 0).
#   * Producers run on the event loop for every request, 304s included: return
#     a prebuilt string, no I/O, no locks.
#   * Return "" to withdraw. A deleted plugin never sees its own deletion; any
#     other plugin calling asset_withdraw_deleted() drops its fragments.
#   * Inline fragments only: <script src> / @import lands after hydration.
# ===========================================================================
LOADER_PATH = "/static/loader.js"
CUSTOM_CSS_PATH = "/static/custom.css"
SHARED_ASSET_TYPES = {
    LOADER_PATH: "application/javascript; charset=utf-8",
    CUSTOM_CSS_PATH: "text/css; charset=utf-8",
}
ASSET_REGISTRY_ATTR = "_owui_static_fragments"  # {path: {key: entry}}
ASSET_ROUTE_ATTR = "_owui_shared_asset"  # set to the path the route serves
ASSET_IMPL_ATTR = "_owui_shared_asset_impl"  # implementation version of the route
# Bump on any behaviour change: the newest copy takes over the route.
ASSET_IMPL_VERSION = 5
# "function_<id>" or "tool_<id>"; newer Open WebUI adds a random "_<hex>".
ASSET_KEY = re.sub(r"^((?:function|tool)_.+?)_[0-9a-f]{32}$", r"\1", __name__)

# Warn once per (path, key, exception type): compose runs on every page load.
_ASSET_WARNED: set = set()


def asset_fragments(app: Any, path: str) -> dict:
    registry = getattr(app.state, ASSET_REGISTRY_ATTR, None)
    if not isinstance(registry, dict):
        registry = {}
        app.state.__setattr__(ASSET_REGISTRY_ATTR, registry)
    bucket = registry.get(path)
    if not isinstance(bucket, dict):
        bucket = {}
        registry[path] = bucket
    return bucket


def asset_sort_key(item):
    """(order, key); a non-int order falls back to 0 so it cannot break sorted()."""
    key, entry = item
    try:
        order = int(entry.get("order", 0))
    except (TypeError, ValueError):
        order = 0
    return (order, key)


def asset_withdraw_deleted(app: Any, event: Any, event_name: Any) -> None:
    """Drop a deleted plugin's fragments; call it from your event handler."""
    if event_name not in ("function.deleted", "tool.deleted"):
        return
    kind = event_name.split(".")[0]
    subject_id = ((event or {}).get("subject") or {}).get("id")
    for bucket in getattr(app.state, ASSET_REGISTRY_ATTR, {}).values():
        bucket.pop(f"{kind}_{subject_id}", None)


def asset_strip_block(content: str, start_marker: str, end_marker: str) -> str:
    """Remove every marker-wrapped block, leaving other content untouched."""
    while start_marker in content:
        start = content.find(start_marker)
        end = content.find(end_marker, start)
        if end == -1:
            # No end marker: the block was appended last, so drop to EOF.
            content = content[:start]
            break
        end += len(end_marker)
        if content[end : end + 1] == "\n":
            end += 1
        content = content[:start] + content[end:]
    return content


def asset_compose(app: Any, path: str) -> str:
    """Disk file plus every registered fragment, in (order, key) order."""
    import logging

    try:
        from open_webui.env import STATIC_DIR

        target = Path(STATIC_DIR) / path.rsplit("/", 1)[-1]
        body = (
            ""
            if (target.is_symlink() or not target.is_file())
            else target.read_text(encoding="utf-8")
        )
    except Exception:
        body = ""

    ordered = sorted(asset_fragments(app, path).items(), key=asset_sort_key)
    # A bare newline lets one fragment run into the next: "a\n(b)" is a call.
    separator = "\n;\n" if path == LOADER_PATH else "\n\n"
    # Strip first: an older file-writing build may have left a block on disk.
    for _key, entry in ordered:
        body = asset_strip_block(body, entry["start"], entry["end"])
    body = body.rstrip()

    for key, entry in ordered:
        try:
            block = (entry["js"]() or "").strip()
        except Exception as exc:
            mark = (path, key, type(exc).__name__)
            if mark not in _ASSET_WARNED:
                if len(_ASSET_WARNED) > 256:
                    _ASSET_WARNED.clear()
                _ASSET_WARNED.add(mark)
                logging.getLogger("owui-shared-assets").warning(
                    "fragment %r failed for %s - it will be omitted",
                    key,
                    path,
                    exc_info=True,
                )
            continue
        if block:
            body = (body + separator if body else "") + block
    return body + "\n" if body else ""


def asset_register(
    app: Any, path: str, start: str, end: str, producer, order: int = 0
) -> None:
    """Publish a fragment and ensure the route exists. Idempotent."""
    from starlette.responses import Response
    from starlette.routing import Mount, Route

    asset_fragments(app, path)[ASSET_KEY] = {
        "start": start,
        "end": end,
        "js": producer,
        "order": order,
    }

    for existing in app.routes:
        if getattr(existing, ASSET_ROUTE_ATTR, None) != path:
            continue
        if getattr(existing, ASSET_IMPL_ATTR, 0) >= ASSET_IMPL_VERSION:
            return  # an equal or newer implementation already owns the route
        break  # ours is newer - fall through and replace it

    # Fragments live on app.state, so replacing the route loses nothing.
    app.routes[:] = [r for r in app.routes if getattr(r, "path", "") != path]
    media_type = SHARED_ASSET_TYPES.get(path, "text/plain; charset=utf-8")

    async def serve_asset(request):
        content = asset_compose(app, path)
        etag = (
            '"owui-'
            # Cache validator only; a bare md5() raises on FIPS hosts.
            + hashlib.md5(
                (path + "\x00" + content).encode("utf-8"), usedforsecurity=False
            ).hexdigest()
            + '"'
        )
        # no-cache, not no-store: no-store would disable the 304 below.
        headers = {
            "Cache-Control": "no-cache, must-revalidate, private",
            "ETag": etag,
        }
        # Gzipping proxies send the tag back weakened to W/"...".
        if request.headers.get("if-none-match", "").removeprefix("W/") == etag:
            return Response(status_code=304, headers=headers)
        # Starlette only adds charset for text/*.
        return Response(content, media_type=media_type, headers=headers)

    insert_at = len(app.routes)
    for position, existing in enumerate(app.routes):
        if isinstance(existing, Mount) and getattr(existing, "name", "") == "static":
            insert_at = position
            break
    shared = Route(path, serve_asset, methods=["GET"])
    setattr(shared, ASSET_ROUTE_ATTR, path)
    setattr(shared, ASSET_IMPL_ATTR, ASSET_IMPL_VERSION)
    app.routes.insert(insert_at, shared)


# =========================== end shared asset block ========================


# ============================================================================
# Event plugin layer: valves, single-worker election, event routing,
# manual admin UI + API (same deletion engine as the automatic passes)
# ============================================================================

PLUGIN_VERSION = "0.12.13"
MAX_RUN_LOG_LINES = 4000
MAX_RUNS_KEPT = 20

_STATE = {
    "started": False,
    "lock": None,  # in-process: never run two passes concurrently
    "claims": {},  # local claim fallback when Redis is unavailable
    "tasks": set(),  # keep task refs so passes are not garbage-collected
    "runs": [],  # manual run history for the UI
    "redis": None,
    "redis_prefix": "open-webui",
    "redis_tried": False,
    "function_id": RELOAD_FUNCTION_ID,
    "app": None,
    "full_sweep_pending": False,
}


def _redis():
    if _STATE["redis_tried"]:
        return _STATE["redis"]
    _STATE["redis_tried"] = True
    try:
        from open_webui.env import REDIS_URL, REDIS_KEY_PREFIX

        try:
            from open_webui.env import (
                REDIS_CLUSTER,
                REDIS_SENTINEL_HOSTS,
                REDIS_SENTINEL_PORT,
            )
        except ImportError:
            REDIS_CLUSTER, REDIS_SENTINEL_HOSTS, REDIS_SENTINEL_PORT = False, "", ""
        from open_webui.utils.redis import get_redis_connection

        sentinels = []
        try:
            from open_webui.utils.redis import get_sentinels_from_env

            sentinels = get_sentinels_from_env(
                REDIS_SENTINEL_HOSTS, REDIS_SENTINEL_PORT
            )
        except Exception:
            pass

        if REDIS_URL or sentinels:
            _STATE["redis"] = get_redis_connection(
                REDIS_URL,
                redis_sentinels=sentinels,
                redis_cluster=bool(REDIS_CLUSTER),
                decode_responses=True,
            )
            _STATE["redis_prefix"] = REDIS_KEY_PREFIX or "open-webui"
            log.info("prune: using Redis for cross-worker coordination")
    except Exception as e:
        log.warning(f"prune: Redis unavailable, falling back to per-worker claims: {e}")
    return _STATE["redis"]


def _claim(key: str, ttl_seconds: int) -> bool:
    """Atomically claim a prune pass for this worker (Redis SET NX EX).

    Exactly one worker across all replicas gets True within the ttl window; the
    ttl doubles as the cooldown between event-triggered rechecks. Falls back to
    an in-process expiry map when Redis is not configured (single-worker setups).
    """
    ttl = max(1, int(ttl_seconds))
    r = _redis()
    if r is not None:
        try:
            return bool(
                r.set(f"{_STATE['redis_prefix']}:prune:{key}", "1", nx=True, ex=ttl)
            )
        except Exception as e:
            log.warning(f"prune: Redis claim failed, using local fallback: {e}")
    now = time.time()
    if _STATE["claims"].get(key, 0) > now:
        return False
    _STATE["claims"][key] = now + ttl
    return True


# ---- global run lock ----
# The file-based PruneLock only serializes within one node (each replica has
# its own CACHE_DIR, even on S3-storage deployments). When Redis is available,
# layer a cross-replica lock on top and rebind PruneLock so every call site
# (run_prune, targeted passes, manual runs) gets global exclusion for free.

RUN_LOCK_TTL = int(PruneLock.LOCK_TIMEOUT.total_seconds())
_RUN_LOCK_TOKEN = {"value": None}
_REDIS_UNLOCK_LUA = (
    'if redis.call("get", KEYS[1]) == ARGV[1] then '
    'return redis.call("del", KEYS[1]) else return 0 end'
)
_REDIS_EXPIRE_LUA = (
    'if redis.call("get", KEYS[1]) == ARGV[1] then '
    'return redis.call("expire", KEYS[1], ARGV[2]) else return 0 end'
)


def _redis_sync_progress() -> None:
    r = _redis()
    if r is None:
        return
    key = f"{_STATE['redis_prefix']}:prune:progress"
    with _PROGRESS_SYNC["io_lock"]:
        snapshot = dict(_PROGRESS)
        try:
            if snapshot.get("active"):
                r.set(key, json.dumps(snapshot), ex=RUN_LOCK_TTL)
            else:
                r.delete(key)
        except Exception:
            pass


def _redis_is_locked() -> bool:
    r = _redis()
    if r is None:
        return False
    try:
        return bool(r.exists(f"{_STATE['redis_prefix']}:prune:running"))
    except Exception:
        return False


def _redis_get_progress() -> Optional[dict]:
    if _PROGRESS.get("active"):
        return dict(_PROGRESS)
    r = _redis()
    if r is None:
        return None
    try:
        raw = r.get(f"{_STATE['redis_prefix']}:prune:progress")
        if raw:
            data = json.loads(raw)
            if data.get("active"):
                return data
    except Exception:
        pass
    return None


def _redis_cancel_active() -> bool:
    r = _redis()
    if r is None:
        return False
    try:
        return bool(r.exists(f"{_STATE['redis_prefix']}:prune:cancel"))
    except Exception:
        return False


def _redis_set_cancel(active: bool) -> None:
    r = _redis()
    if r is None:
        return
    key = f"{_STATE['redis_prefix']}:prune:cancel"
    try:
        if active:
            r.set(key, "1", ex=300)
        else:
            r.delete(key)
    except Exception:
        pass


def _redis_save_run(run: dict) -> None:
    r = _redis()
    if r is None:
        return
    prefix = _STATE["redis_prefix"]
    try:
        payload = json.dumps(run)
        r.set(f"{prefix}:prune:run:{run['id']}", payload, ex=86400)
        list_key = f"{prefix}:prune:run-ids"
        r.lrem(list_key, 0, run["id"])
        r.lpush(list_key, run["id"])
        r.ltrim(list_key, 0, MAX_RUNS_KEPT - 1)
        r.expire(list_key, 86400)
    except Exception:
        pass


def _redis_load_run(run_id: str) -> Optional[dict]:
    for item in _STATE["runs"]:
        if item["id"] == run_id:
            return item
    r = _redis()
    if r is None:
        return None
    try:
        raw = r.get(f"{_STATE['redis_prefix']}:prune:run:{run_id}")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _redis_list_runs() -> list[dict]:
    r = _redis()
    if r is None:
        return list(_STATE["runs"])
    prefix = _STATE["redis_prefix"]
    try:
        run_ids = r.lrange(f"{prefix}:prune:run-ids", 0, MAX_RUNS_KEPT - 1)
        if not run_ids:
            return list(_STATE["runs"])
        local_by_id = {item["id"]: item for item in _STATE["runs"]}
        missing_ids = [rid for rid in run_ids if rid not in local_by_id]
        remote_by_id: dict[str, dict] = {}
        if missing_ids:
            raws = r.mget([f"{prefix}:prune:run:{rid}" for rid in missing_ids])
            for rid, raw in zip(missing_ids, raws or []):
                if raw:
                    remote_by_id[rid] = json.loads(raw)
        out = []
        for rid in run_ids:
            if rid in local_by_id:
                out.append(local_by_id[rid])
            elif rid in remote_by_id:
                out.append(remote_by_id[rid])
        return out
    except Exception:
        return list(_STATE["runs"])


def _redis_run_lock_acquire() -> bool:
    r = _redis()
    if r is None:
        return True  # no Redis: the per-node file lock is all we can do
    token = uuid.uuid4().hex
    key = f"{_STATE['redis_prefix']}:prune:running"
    try:
        if r.set(key, token, nx=True, ex=RUN_LOCK_TTL):
            _RUN_LOCK_TOKEN["value"] = token
            return True
        log.info("prune: another replica holds the global prune lock")
        return False
    except Exception as e:
        log.warning(f"prune: Redis run lock failed, relying on file lock only: {e}")
        return True


def _redis_run_lock_release() -> None:
    r = _redis()
    token = _RUN_LOCK_TOKEN["value"]
    _RUN_LOCK_TOKEN["value"] = None
    if r is None or not token:
        return
    key = f"{_STATE['redis_prefix']}:prune:running"
    try:
        r.eval(_REDIS_UNLOCK_LUA, 1, key, token)
    except Exception as e:
        log.warning(
            f"prune: Redis run lock release failed (expires in {RUN_LOCK_TTL}s): {e}"
        )


async def _lock_heartbeat():
    """Refresh both locks every 10 min so a slow throttled pass never outlives
    the 2h TTL/staleness cutoff and loses exclusivity mid-run."""
    key = f"{_STATE['redis_prefix']}:prune:running"

    def _beat(token: Optional[str]) -> None:
        r = _redis()
        if r is not None and token:
            try:
                r.eval(_REDIS_EXPIRE_LUA, 1, key, token, RUN_LOCK_TTL)
            except Exception as e:
                log.debug(f"prune: redis lock heartbeat failed: {e}")
        with PruneLock._FILE_IO_LOCK:
            tmp_path = None
            try:
                owned_id = PruneLock._OWNED_OPERATION_ID
                if (
                    owned_id is not None
                    and PruneLock.LOCK_FILE is not None
                    and PruneLock.LOCK_FILE.exists()
                ):
                    data = json.loads(PruneLock.LOCK_FILE.read_text())
                    if data.get("operation_id") == owned_id:
                        data["timestamp"] = datetime.utcnow().isoformat()
                        tmp_path = (
                            PruneLock.LOCK_FILE.parent
                            / f".prune.lock.{os.getpid()}.hb.tmp"
                        )
                        tmp_path.write_text(json.dumps(data))
                        os.replace(str(tmp_path), str(PruneLock.LOCK_FILE))
                        tmp_path = None
            except Exception as e:
                log.debug(f"prune: file lock heartbeat failed: {e}")
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

    while True:
        await asyncio.sleep(600)
        await asyncio.to_thread(_beat, _RUN_LOCK_TOKEN["value"])


_file_lock_acquire = PruneLock.acquire
_file_lock_release = PruneLock.release


def _combined_lock_acquire() -> bool:
    token_before = _RUN_LOCK_TOKEN["value"]
    if not _redis_run_lock_acquire():
        return False
    if not _file_lock_acquire():
        # Release only what THIS call acquired: on a Redis-exception fallback
        # the token slot still belongs to the active holder, and releasing it
        # here would delete the live global lock out from under a running pass.
        if _RUN_LOCK_TOKEN["value"] != token_before:
            _redis_run_lock_release()
        return False
    try:
        _RUN_LOCK_TOKEN["hb"] = asyncio.get_running_loop().create_task(
            _lock_heartbeat()
        )
    except RuntimeError:
        _RUN_LOCK_TOKEN["hb"] = None
    return True


def _combined_lock_release() -> None:
    hb = _RUN_LOCK_TOKEN.pop("hb", None)
    if hb:
        hb.cancel()
    _file_lock_release()
    _redis_run_lock_release()


PruneLock.acquire = _combined_lock_acquire
PruneLock.release = _combined_lock_release


def _set_full_sweep_pending(pending: bool) -> None:
    """Kept where the claims live, so whichever worker wins the next pass sees it."""
    r = _redis()
    if r is not None:
        key = f"{_STATE['redis_prefix']}:prune:full-sweep-pending"
        try:
            if pending:
                r.set(key, "1")
            else:
                r.delete(key)
            return
        except Exception as e:
            log.warning(f"prune: Redis pending flag failed, using local fallback: {e}")
    _STATE["full_sweep_pending"] = pending


def _full_sweep_pending() -> bool:
    r = _redis()
    if r is not None:
        try:
            return bool(r.exists(f"{_STATE['redis_prefix']}:prune:full-sweep-pending"))
        except Exception as e:
            log.warning(f"prune: Redis pending flag failed, using local fallback: {e}")
    return _STATE["full_sweep_pending"]


def _unclaim(key: str) -> None:
    """Undo a claim whose pass never ran, so the cooldown isn't burned."""
    r = _redis()
    if r is not None:
        try:
            r.delete(f"{_STATE['redis_prefix']}:prune:{key}")
            return
        except Exception as e:
            log.debug(f"prune: unclaim of '{key}' failed: {e}")
    _STATE["claims"].pop(key, None)


def _spawn(name: str, factory, on_skip=None):
    """Run a prune pass as a background task, one at a time per worker."""

    async def runner():
        lock = _STATE["lock"]
        if lock.locked():
            log.info(f"prune: skipping '{name}' pass, another pass is running")
            if on_skip:
                on_skip()
            return
        async with lock:
            try:
                await factory()
            except Exception:
                log.exception(f"prune: '{name}' pass failed")

    task = asyncio.create_task(runner())
    _STATE["tasks"].add(task)
    task.add_done_callback(_STATE["tasks"].discard)


def _days(value) -> Optional[int]:
    """Valve convention: 0 or empty means disabled."""
    try:
        value = int(value or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _make_cleaner():
    return get_vector_database_cleaner(
        VECTOR_DB,
        get_vector_db_client_or_none(),
        Path(CACHE_DIR),
        enable_milvus_multitenancy=ENABLE_MILVUS_MULTITENANCY_MODE,
        enable_qdrant_multitenancy=ENABLE_QDRANT_MULTITENANCY_MODE,
    )


def _form_from_valves(v: dict) -> PruneDataForm:
    return PruneDataForm(
        days=_days(v["chat_max_age_days"]),
        exempt_archived_chats=v["exempt_archived_chats"],
        exempt_pinned_chats=v["exempt_pinned_chats"],
        exempt_chats_in_folders=v["exempt_chats_in_folders"],
        delete_knowledge_bases_older_than_days=_days(
            v.get("knowledge_base_max_age_days", v.get("kb_max_age_days", 0))
        ),
        knowledge_bases_age_field=(
            "updated_at"
            if v.get("knowledge_base_age_basis", v.get("kb_age_field")) == "updated_at"
            else "created_at"
        ),
        delete_orphaned_chats=v["delete_orphaned_chats"],
        delete_orphaned_tools=v["delete_orphaned_tools"],
        delete_orphaned_functions=v.get("delete_orphaned_functions", False),
        delete_orphaned_prompts=v["delete_orphaned_prompts"],
        delete_orphaned_knowledge_bases=v["delete_orphaned_knowledge_bases"],
        exempt_shared_orphaned_knowledge_bases=v.get(
            "exempt_shared_orphaned_knowledge_bases", True
        ),
        exempt_shared_orphaned_models=v.get("exempt_shared_orphaned_models", True),
        exempt_shared_orphaned_prompts=v.get("exempt_shared_orphaned_prompts", True),
        exempt_shared_orphaned_tools=v.get("exempt_shared_orphaned_tools", True),
        delete_orphaned_kb_metadata=v.get(
            "delete_orphaned_knowledge_base_metadata",
            v.get("delete_orphaned_kb_metadata", True),
        ),
        delete_stale_kb_chunks=v.get("delete_stale_knowledge_base_chunks", True),
        delete_orphaned_memories=v["delete_orphaned_memories"],
        delete_orphaned_models=v["delete_orphaned_models"],
        delete_orphaned_notes=v["delete_orphaned_notes"],
        exempt_shared_orphaned_notes=v.get("exempt_shared_orphaned_notes", True),
        exempt_shared_orphaned_skills=v.get("exempt_shared_orphaned_skills", True),
        delete_orphaned_skills=v["delete_orphaned_skills"],
        delete_orphaned_folders=v["delete_orphaned_folders"],
        exempt_shared_orphaned_folders=v.get("exempt_shared_orphaned_folders", True),
        delete_orphaned_chat_messages=v["delete_orphaned_chat_messages"],
        delete_orphaned_automations=v["delete_orphaned_automations"],
        channel_message_max_age_days=_days(v["channel_message_max_age_days"]),
        exempt_pinned_channel_messages=v["exempt_pinned_channel_messages"],
        delete_orphaned_channels=v["delete_orphaned_channels"],
        delete_orphaned_channel_messages=v["delete_orphaned_channel_messages"],
        audio_cache_max_age_days=_days(v["audio_cache_max_age_days"]),
        orphan_file_grace_hours=max(0, int(v.get("orphan_file_grace_hours", 24) or 0)),
        delete_inactive_users_days=_days(v["inactive_user_days"]),
        exempt_admin_users=v["exempt_admin_users"],
        exempt_pending_users=v["exempt_pending_users"],
        run_vacuum=False,  # vacuum only ever runs via the one-shot valve
        # Automatic passes DELETE FOR REAL; the manual preview endpoint sets
        # dry_run explicitly. The master switch is the safety gate.
        dry_run=False,
    )


# ---- targeted passes (cheap, event-triggered; no whole-database scans) ----


async def _delete_old_chats_paced(
    days: int, exempt_archived: bool, exempt_pinned: bool, exempt_in_folders: bool
) -> int:
    cutoff_time = int(time.time()) - (days * 86400)
    async with get_async_db() as db:
        timer_parent_ids = await _get_timer_parent_chat_ids(db)
        conditions = _old_chat_filter(cutoff_time, timer_parent_ids)
        if exempt_archived:
            conditions &= or_(Chat.archived == False, Chat.archived == None)
        if exempt_pinned and hasattr(Chat, "pinned"):
            conditions &= or_(Chat.pinned == False, Chat.pinned == None)
        if exempt_in_folders and hasattr(Chat, "folder_id"):
            conditions &= Chat.folder_id == None

        deleted = 0
        chat_batch: list[str] = []
        async for chat_id in _stream_old_chat_ids(db, conditions):
            chat_batch.append(chat_id)
            if len(chat_batch) >= 200:
                deleted += await _delete_chats_batch(db, chat_batch)
                _prog_tick(len(chat_batch))
                await _pace(len(chat_batch))
                chat_batch.clear()
        if chat_batch:
            deleted += await _delete_chats_batch(db, chat_batch)
            _prog_tick(len(chat_batch))
            await _pace(len(chat_batch))
    if deleted:
        log.info(f"Deleted {deleted} chats idle for {days} days")
    return deleted


async def _pass_chats(v: dict):
    chat_days = _days(v["chat_max_age_days"])
    ch_msg_days = _days(v["channel_message_max_age_days"])
    if chat_days is None and ch_msg_days is None:
        return

    if not PruneLock.acquire():
        log.info("prune: chats pass skipped, prune lock held")
        return
    _prog_begin("auto")
    try:
        if chat_days is not None:
            _prog_stage("Deleting old chats")
            await _delete_old_chats_paced(
                chat_days,
                v["exempt_archived_chats"],
                v["exempt_pinned_chats"],
                v["exempt_chats_in_folders"],
            )
        if ch_msg_days is not None:
            _prog_stage("Deleting old channel messages")
            await delete_old_channel_messages(
                ch_msg_days, v["exempt_pinned_channel_messages"]
            )
    finally:
        _prog_end()
        PruneLock.release()


async def _pass_users(v: dict):
    inactive_days = _days(v["inactive_user_days"])
    if inactive_days is None:
        return

    if not PruneLock.acquire():
        log.info("prune: users pass skipped, prune lock held")
        return
    deleted_users = 0
    _prog_begin("auto")
    try:
        _prog_stage("Deleting inactive users")
        deleted_users = await delete_inactive_users(
            inactive_days,
            _make_cleaner(),
            v["exempt_admin_users"],
            v["exempt_pending_users"],
        )
        if deleted_users:
            _set_full_sweep_pending(True)
    finally:
        _prog_end()
        PruneLock.release()
    if deleted_users and _claim_full_sweep(v):
        await _pass_pending_full(v)


async def _pass_full(v: dict) -> bool:
    """Full sweep: everything configured, incl. orphan + vector + storage cleanup."""
    form_data = _form_from_valves(v)
    outcome = await run_prune(form_data)
    if not outcome.get("ok"):
        log.error(f"prune: full pass failed: {outcome.get('error')}")
    else:
        _set_full_sweep_pending(False)
    return bool(outcome.get("ok"))


async def _pass_pending_full(v: dict, replaced_pass: Optional[str] = None) -> None:
    """The pending full sweep after deleted accounts; frees its claims unless it succeeds."""
    succeeded = False
    try:
        succeeded = await _pass_full(v)
    finally:
        if not succeeded:
            _unclaim("full-sweep")
            if replaced_pass:
                _unclaim(replaced_pass)


# ---- one-shot VACUUM (sync body from standalone Stage 5, run in a thread) ----


def _run_vacuum_sync(vector_cleaner):
    log.info(
        "Optimizing database with VACUUM (this may take a while and lock the database)"
    )
    try:
        engine = get_sync_engine()
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            if "postgresql" in str(engine.url):
                conn.execute(text("VACUUM ANALYZE"))
                log.info("Vacuumed PostgreSQL main database")
            else:
                conn.execute(text("VACUUM"))
                log.info("Vacuumed SQLite main database")
    except Exception as e:
        log.error(f"Failed to vacuum main database: {e}")

    if isinstance(vector_cleaner, ChromaDatabaseCleaner) and not isinstance(
        vector_cleaner, RemoteChromaDatabaseCleaner
    ):
        try:
            with sqlite3.connect(str(vector_cleaner.chroma_db_path)) as conn:
                conn.execute("VACUUM")
                log.info("Vacuumed ChromaDB database")
        except Exception as e:
            log.error(f"Failed to vacuum ChromaDB database: {e}")
    elif isinstance(vector_cleaner, PGVectorDatabaseCleaner) and vector_cleaner.session:
        try:
            pg_engine = vector_cleaner.session.get_bind()
            with pg_engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as pg_conn:
                pg_conn.execute(text("VACUUM ANALYZE"))
                log.info("Executed VACUUM ANALYZE on PostgreSQL vector database")
        except Exception as e:
            log.error(f"Failed to vacuum PostgreSQL vector database: {e}")


def _full_sweep_ttl(v: dict) -> int:
    hours = int(v["full_sweep_interval_hours"] or 0)
    return hours * 3600 if hours > 0 else 600


def _claim_full_sweep(v: dict) -> bool:
    """Interval claim for an event-triggered full sweep; never with interval 0 (startup only)."""
    return int(v["full_sweep_interval_hours"] or 0) > 0 and _claim(
        "full-sweep", _full_sweep_ttl(v)
    )


def _spawn_targeted_pass(v: dict, name: str, factory: Callable) -> None:
    """Spawn a chats or users pass, or the pending full sweep instead, which runs both."""
    if _full_sweep_pending() and _claim_full_sweep(v):
        _spawn(
            "full",
            lambda: _pass_pending_full(v, name),
            on_skip=lambda: (_unclaim("full-sweep"), _unclaim(name)),
        )
    else:
        _spawn(name, factory, on_skip=lambda: _unclaim(name))


# ---- manual runs (UI/API); same engine, with per-run log capture ----


class _RunLogHandler(logging.Handler):
    """Captures this module's log lines into a run record for the UI."""

    def __init__(self, sink: list):
        super().__init__(logging.INFO)
        self.sink = sink

    def emit(self, record):
        try:
            ts = datetime.utcnow().strftime("%H:%M:%S")
            self.sink.append(f"{ts} {record.levelname} {record.getMessage()}")
            if len(self.sink) > MAX_RUN_LOG_LINES:
                del self.sink[: len(self.sink) - MAX_RUN_LOG_LINES]
                self.sink[0] = "... (older log lines truncated)"
        except Exception:
            pass


def _run_summary(run: dict, log_tail: int = 0, progress: Optional[dict] = None) -> dict:
    out = {k: v for k, v in run.items() if k != "log"}
    out["log_lines"] = len(run["log"])
    out["log"] = run["log"][-log_tail:] if log_tail else run["log"]
    if run["status"] == "running" and progress:
        out["progress"] = progress
    return out


def _rate_override(body: dict, key: str):
    """Optional per-run speed override; non-negative int or None."""
    try:
        value = int(body.get(key))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


async def _manual_execute(form_data: "PruneDataForm", run: dict, rates: dict = None):
    handler = _RunLogHandler(run["log"])
    log.addHandler(handler)
    rates = rates or {}
    _PACE["run_rows_per_second"] = rates.get("deletion_rows_per_second")
    _PACE["run_scan_rows_per_second"] = rates.get("scan_rows_per_second")
    await asyncio.to_thread(_redis_save_run, run)
    try:
        outcome = await run_prune(form_data)
        if outcome.get("ok") and outcome.get("dry_run"):
            # Store the UI-ready payload; PrunePreviewResult itself is not JSON
            preview = outcome["preview"]
            run["result"] = {
                "ok": True,
                "dry_run": True,
                "total": preview.total_items(),
                "summary": preview.get_summary_dict(),
                "detail": preview.model_dump(),
            }
        else:
            run["result"] = outcome
        run["status"] = "done" if outcome.get("ok") else "failed"
    except PruneCancelled:
        verb = "scan" if run["mode"] == "preview" else "deletion"
        log.warning(
            f"Prune {run['mode']} cancelled by admin; the {verb} stopped at a "
            "batch boundary. Anything already deleted stays deleted."
        )
        run["result"] = {"ok": False, "cancelled": True}
        run["status"] = "cancelled"
    except Exception as e:
        log.exception(f"Prune run failed: {e}")
        run["result"] = {"ok": False, "error": str(e)}
        run["status"] = "failed"
    finally:
        _PACE["run_rows_per_second"] = None
        _PACE["run_scan_rows_per_second"] = None
        log.removeHandler(handler)
        run["finished_at"] = int(time.time())
        await asyncio.to_thread(_redis_save_run, run)


async def _verify_session_or_none(request, response, background_tasks, auth_token):
    """Full check incl. token revocation. Returns UserModel or None."""
    from open_webui.utils.auth import get_current_user

    try:
        return await get_current_user(request, response, background_tasks, auth_token)
    except Exception as e:
        log.debug(f"prune page auth failed (redirecting): {e}")
        return None


def _sanitize_manual_form(body: dict) -> dict:
    """Age fields: anything not a positive int means disabled. Prevents a typed
    0 or negative from arming a rule with cutoff=now (which deletes everything)."""
    out = dict(body or {})
    for key in (
        "days",
        "delete_knowledge_bases_older_than_days",
        "channel_message_max_age_days",
        "audio_cache_max_age_days",
        "delete_inactive_users_days",
    ):
        if key in out:
            try:
                value = int(out[key]) if out[key] is not None else None
            except (TypeError, ValueError):
                value = None
            out[key] = value if value is not None and value > 0 else None
    # Grace hours is a PROTECTION, so it fails CLOSED: garbage or negative
    # values fall back to the default instead of silently disabling the window
    # (explicit 0 remains a deliberate opt-out).
    if "orphan_file_grace_hours" in out:
        try:
            grace = int(out["orphan_file_grace_hours"])
        except (TypeError, ValueError):
            grace = -1
        out["orphan_file_grace_hours"] = grace if grace >= 0 else 24
    return out


def _without_load_suffix(module_name: str) -> str:
    return re.sub(r"_[0-9a-f]{32}$", "", module_name)


def mount_routes(app, settings: dict):
    from open_webui.utils.auth import get_admin_user, bearer_security

    prefix = "/" + settings["route_prefix"].strip("/ ")
    if prefix == "/":
        prefix = "/prune"  # an empty valve would shadow the SPA at '/'
    # __PREFIX__ resolves to a fixed value for this router's life, so substitute
    # once here rather than rescanning the multi-KB template on every page load.
    page_html = _PAGE_HTML.replace("__PREFIX__", prefix)
    own_mod = _without_load_suffix(__name__)
    stale = [
        r
        for r in app.router.routes
        # never Open WebUI's own routes, e.g. with a route_prefix of /api
        if getattr(r, "_owui_prune_route", False)
        or any(
            hasattr(sub, "endpoint")
            and _without_load_suffix(sub.endpoint.__module__) == own_mod
            for sub in (
                getattr(getattr(r, "original_router", None), "routes", None) or (r,)
            )
        )
    ]
    if stale:
        # Module was re-executed (in-place code update). Starlette can't swap a
        # route's handler in place, so the previous version's page and API keep
        # serving until a full server restart -- which is why a freshly updated
        # plugin still shows the old UI (e.g. a preview with no progress bar).
        # Drop our stale routes here so the fresh handlers mounted below take
        # effect on update, no restart required.
        stale_ids = {id(r) for r in stale}
        app.router.routes[:] = [r for r in app.router.routes if id(r) not in stale_ids]
        log.info("prune: refreshed %d route(s) after code update", len(stale))

    async def get_active_admin(user=Depends(get_admin_user)):
        # Routes outlive a disable or delete until restart
        function = await Functions.get_function_by_id(_STATE["function_id"])
        if function is None or not function.is_active:
            raise HTTPException(status_code=404)
        return user

    router = APIRouter()

    # ---- page: session-gated BEFORE any HTML is served; admins only ----
    @router.get(prefix, include_in_schema=False)
    async def page(
        request: Request,
        response: Response,
        background_tasks: BackgroundTasks,
        auth_token=Depends(bearer_security),
    ):
        user = await _verify_session_or_none(
            request, response, background_tasks, auth_token
        )
        if user is None or getattr(user, "role", None) != "admin":
            redirect = RedirectResponse(url="/", status_code=302)
            # get_current_user cleared invalid token cookies on the injected
            # response; carry those Set-Cookie headers onto the redirect so a
            # dead cookie is dropped like on core routes.
            for header_key, header_value in response.headers.raw:
                if header_key == b"set-cookie":
                    redirect.raw_headers.append((header_key, header_value))
            return redirect
        await get_active_admin(user)
        return HTMLResponse(
            page_html,
            headers={"Cache-Control": "no-store"},
        )

    @router.get(f"{prefix}/api/status", include_in_schema=False)
    async def status(user=Depends(get_active_admin)):
        all_runs = await asyncio.to_thread(_redis_list_runs)
        prog = await asyncio.to_thread(_redis_get_progress)
        redis_locked = await asyncio.to_thread(_redis_is_locked)
        running = (
            _STATE["lock"] is not None and _STATE["lock"].locked()
        ) or redis_locked
        current = (
            next((r for r in all_runs if r["status"] == "running"), None)
            if running
            else None
        )
        return {
            "version": PLUGIN_VERSION,
            "vector_db": str(VECTOR_DB) if VECTOR_DB else None,
            "storage_provider": str(STORAGE_PROVIDER or "local"),
            "running": running,
            "current": (
                _run_summary(current, log_tail=20, progress=prog) if current else None
            ),
            "progress": prog if running else None,
        }

    async def _start_manual_run(body: dict, user, dry_run: bool):
        """Create a run record and launch preview/execute in the background."""
        if (
            _STATE["lock"] is not None and _STATE["lock"].locked()
        ) or await asyncio.to_thread(_redis_is_locked):
            return JSONResponse(
                status_code=409,
                content={"ok": False, "error": "A prune pass is already in progress"},
            )
        sanitized = _sanitize_manual_form(body)
        rates = {
            k: _rate_override(sanitized, k)
            for k in ("deletion_rows_per_second", "scan_rows_per_second")
        }
        sanitized.pop("deletion_rows_per_second", None)
        sanitized.pop("scan_rows_per_second", None)
        try:
            form_data = PruneDataForm(**{**sanitized, "dry_run": dry_run})
        except ValidationError as e:
            return JSONResponse(
                status_code=422,
                content={
                    "ok": False,
                    "error": f"Invalid prune options: {e.errors()[0].get('msg', str(e))}",
                },
            )
        run = {
            "id": str(uuid.uuid4())[:8],
            "mode": "preview" if dry_run else "manual",
            "started_at": int(time.time()),
            "finished_at": None,
            "status": "running",
            "by": user.email,
            "form": form_data.model_dump(),
            "log": [],
            "result": None,
        }
        _STATE["runs"].insert(0, run)
        del _STATE["runs"][MAX_RUNS_KEPT:]
        await asyncio.to_thread(_redis_save_run, run)

        def on_skip():
            run["status"] = "failed"
            run["finished_at"] = int(time.time())
            run["result"] = {"ok": False, "error": "another pass won the start race"}
            task = asyncio.create_task(asyncio.to_thread(_redis_save_run, run))
            _STATE["tasks"].add(task)
            task.add_done_callback(_STATE["tasks"].discard)

        _spawn(
            f"{run['mode']}-{run['id']}",
            lambda: _manual_execute(form_data, run, rates),
            on_skip,
        )
        return {"ok": True, "run_id": run["id"]}

    @router.post(f"{prefix}/api/preview", include_in_schema=False)
    async def preview(request: Request, body: dict, user=Depends(get_active_admin)):
        if rejected := await _require_bearer_or_same_origin(request):
            return rejected
        return await _start_manual_run(body, user, dry_run=True)

    @router.post(f"{prefix}/api/execute", include_in_schema=False)
    async def execute(request: Request, body: dict, user=Depends(get_active_admin)):
        if rejected := await _require_bearer_or_same_origin(request):
            return rejected
        return await _start_manual_run(body, user, dry_run=False)

    @router.get(f"{prefix}/api/runs/{{run_id}}/details", include_in_schema=False)
    async def preview_details(
        request: Request,
        run_id: str,
        category: str,
        page: int = 1,
        page_size: int = 50,
        user=Depends(get_active_admin),
    ):
        if not request.headers.get("authorization", "").lower().startswith("bearer "):
            if request.headers.get("x-prune-client") != "browser":
                return JSONResponse(
                    status_code=403,
                    content={"error": "Missing required browser request header"},
                )
            # Plain-HTTP LAN GETs omit Origin and Sec-Fetch-Site.
            has_no_origin_headers = not any(
                key in request.headers for key in ("origin", "sec-fetch-site")
            )
            if not (has_no_origin_headers or await _is_same_origin(request)):
                return JSONResponse(
                    status_code=403, content={"error": "Invalid request origin"}
                )
        run = await asyncio.to_thread(_redis_load_run, run_id)
        if run is None or run["mode"] != "preview" or run["status"] != "done":
            return JSONResponse(status_code=404, content={"error": "Preview not found"})
        try:
            details = await get_preview_detail_page(
                PruneDataForm(**run["form"]), category, page, page_size, run_id=run_id
            )
            details.update(
                {"page": max(1, page), "page_size": 100 if page_size == 100 else 50}
            )
            return details
        except Exception as e:
            log.warning(f"prune preview details failed for {category}: {e}")
            return JSONResponse(
                status_code=500, content={"error": "Could not load preview details"}
            )

    @router.post(f"{prefix}/api/runs/{{run_id}}/cancel", include_in_schema=False)
    async def cancel_run(request: Request, run_id: str, user=Depends(get_active_admin)):
        if rejected := await _require_bearer_or_same_origin(request):
            return rejected
        run = await asyncio.to_thread(_redis_load_run, run_id)
        if run is None:
            return JSONResponse(
                status_code=404, content={"ok": False, "error": "not found"}
            )
        if run["status"] != "running":
            # Already finished; nothing to stop. Not an error.
            return {"ok": True, "run_id": run_id, "status": run["status"]}
        if _STATE["lock"] is not None and _STATE["lock"].locked():
            run["cancel_requested"] = True
            _CANCEL["active"] = True
        await asyncio.to_thread(_redis_set_cancel, True)
        log.info(
            f"prune: cancel requested for {run['mode']} run {run_id} by {user.email}"
        )
        return {"ok": True, "run_id": run_id, "status": "cancelling"}

    @router.get(f"{prefix}/api/runs", include_in_schema=False)
    async def runs(user=Depends(get_active_admin)):
        all_runs = await asyncio.to_thread(_redis_list_runs)
        prog = await asyncio.to_thread(_redis_get_progress)
        return {"runs": [_run_summary(r, log_tail=5, progress=prog) for r in all_runs]}

    @router.get(f"{prefix}/api/runs/{{run_id}}", include_in_schema=False)
    async def run_detail(run_id: str, user=Depends(get_active_admin)):
        r = await asyncio.to_thread(_redis_load_run, run_id)
        if r is not None:
            prog = (
                await asyncio.to_thread(_redis_get_progress)
                if r["status"] == "running"
                else None
            )
            return _run_summary(r, log_tail=1000, progress=prog)
        return JSONResponse(
            status_code=404, content={"ok": False, "error": "not found"}
        )

    before = len(app.router.routes)
    app.include_router(router)
    # OWUI mounts its SPA catch-all at '/' at import time; routes appended during
    # the startup event land after it and get shadowed. Move ours ahead of it.
    routes = app.router.routes
    added = routes[before:]
    for r in added:
        setattr(r, "_owui_prune_route", True)
    spa_i = next(
        (
            i
            for i, r in enumerate(routes)
            if getattr(r, "name", None) == "spa-static-files"
        ),
        None,
    )
    if spa_i is not None and added:
        del routes[before:]
        routes[spa_i:spa_i] = added


def register(app: Any) -> None:
    async def init_from_db():
        try:
            # Open WebUI sets valves only on dispatch, so a fresh load reads them itself.
            valves = await Functions.get_function_valves_by_id(RELOAD_FUNCTION_ID)
            try:
                settings = Event.Valves(**(valves or {})).model_dump()
            except (ValidationError, TypeError, ValueError) as e:
                log.warning("prune: invalid stored valves, using defaults: %s", e)
                settings = Event.Valves().model_dump()
            _PACE["rows_per_second"] = max(
                0, int(settings["deletion_rows_per_second"] or 0)
            )
            _PACE["scan_rows_per_second"] = max(
                0, int(settings.get("scan_rows_per_second") or 0)
            )
            Event.instance._init(app, settings)
        except Exception as e:
            state = reload_state(app)
            if state.get("exec_id") == RELOAD_EXEC_ID:
                state.pop("exec_id", None)
            log.warning("prune: register init failed: %s", e)

    task = asyncio.create_task(init_from_db())
    reload_tasks.add(task)
    task.add_done_callback(reload_tasks.discard)


class Event:
    class Valves(BaseModel):
        enable_automatic_deletion: bool = Field(
            default=False,
            description="\U0001f9f9 \u27a1\ufe0f **[Open the Prune UI](/prune)** to preview and run cleanups by hand (link follows the route_prefix valve). This toggle is the **MASTER SWITCH for automatic pruning**: when on, the rules below run on their own in reaction to server events and **DELETE FOR REAL**. Rehearse with the Preview button in the Prune UI first.",
        )
        route_prefix: str = Field(
            default="/prune",
            description="URL path of the manual Prune page. Changing it requires a server restart.",
        )
        deletion_rows_per_second: int = Field(
            default=5000,
            description="Speed limit for all pruning, in database rows per second, so large cleanups never slow down a live instance. Applies immediately, even to a pass that is already running. 0 = no limit.",
        )
        scan_rows_per_second: int = Field(
            default=10000,
            description="Speed limit for the read-side scans (preview counts and orphan detection), in rows per second, so a preview or run never saturates a live database. Defaults to a bounded 10000/s; raise it for faster previews on a quiet instance, or set 0 for no limit.",
        )
        event_recheck_minutes: int = Field(
            default=60,
            description="At most one automatic recheck of old chats and inactive users per this many minutes, triggered by normal activity such as logins and chat updates. 0 = never recheck on events. Full sweeps are controlled by Full Sweep Interval Hours instead; a full sweep still pending after inactive users were deleted runs in place of a recheck.",
        )
        full_sweep_interval_hours: int = Field(
            default=24,
            description="At most one full cleanup sweep (orphaned records, storage, vector collections) per this many hours, triggered at startup, by user and knowledge base deletions, or after the inactive-user check deleted accounts. 0 = sweep only at server startup, on every startup.",
        )
        orphan_file_grace_hours: int = Field(
            default=24,
            description="Never treat files or stored upload objects younger than this many hours as orphaned, and never touch knowledge base embeddings of files updated within the window. Protects uploads the user has not yet attached to a chat or knowledge base, and uploads still being written (0 = no protection).\n\n---\n\n#### 🕒 Age Rules",
        )
        chat_max_age_days: int = Field(
            default=0,
            description="Delete chats not updated or opened by their owner for this many days, except timers still waiting to fire and the chats they were set in (0 = keep forever).",
        )
        exempt_archived_chats: bool = Field(
            default=True,
            description="\u21b3 Never auto-delete archived chats, even past the age limit.",
        )
        exempt_pinned_chats: bool = Field(
            default=True,
            description="\u21b3 Never auto-delete pinned chats, even past the age limit.",
        )
        exempt_chats_in_folders: bool = Field(
            default=True,
            description="\u21b3 Never auto-delete chats that are organized into folders.",
        )
        audio_cache_max_age_days: int = Field(
            default=0,
            description="Delete cached text-to-speech and transcription audio older than this many days (0 = keep forever).\n\n---\n\n#### 👤 Inactive Users",
        )
        inactive_user_days: int = Field(
            default=0,
            description="\u26a0\ufe0f Delete user accounts inactive for this many days (0 = never), with their chats, automations, account memories and OAuth sign-ins. Memories they added to folders stay with those folders, and files they uploaded that other users still rely on are kept.",
        )
        exempt_admin_users: bool = Field(
            default=True,
            description="\u21b3 Never delete admin accounts (strongly recommended).",
        )
        exempt_pending_users: bool = Field(
            default=True,
            description="\u21b3 Never delete accounts still pending approval.\n\n---\n\n#### 🧹 Orphaned: Chats & Messages",
        )
        delete_orphaned_chats: bool = Field(
            default=True, description="Delete chats that belonged to deleted users."
        )
        delete_orphaned_chat_messages: bool = Field(
            default=True,
            description="Delete leftover message rows whose chat no longer exists.\n\n---\n\n#### 📚 Orphaned: Knowledge Bases & Memories",
        )
        delete_orphaned_knowledge_bases: bool = Field(
            default=True,
            description="Delete knowledge bases that belonged to deleted users.",
        )
        exempt_shared_orphaned_knowledge_bases: bool = Field(
            default=True,
            description="\u21b3 Keep them, files included, when a living user, an existing group, a team or a public grant can still access them.",
        )
        delete_orphaned_knowledge_base_metadata: bool = Field(
            default=True,
            description="Delete leftover search-index entries of knowledge bases that no longer exist (every knowledge base has one hidden embedding used for searching across knowledge bases).",
        )
        delete_stale_knowledge_base_chunks: bool = Field(
            default=True,
            description="Delete embeddings of files a knowledge base no longer lists (left behind by a deleted folder, a bug or a crashed removal), so retrieval stops citing those files. Files touched inside the grace window are skipped, so keep the window above 0 while files get added. Chroma, PGVector, Milvus and Qdrant read only metadata/file IDs during the check.",
        )
        delete_orphaned_memories: bool = Field(
            default=False,
            description="Off by default: memory reconciliation probes each user's vector collection one by one (~1 min/user without dedicated DB indexes, so 1000 users can take 1000+ min on a constrained database). When on, removes leftover embeddings whose memory entry is gone, plus the account memories of deleted users (memories they added to folders stay with those folders).\n\n---\n\n#### 🧰 Orphaned: Workspace",
        )
        delete_orphaned_prompts: bool = Field(
            default=True, description="Delete prompts that belonged to deleted users."
        )
        exempt_shared_orphaned_prompts: bool = Field(
            default=True,
            description="\u21b3 Keep them when a living user, an existing group, a team or a public grant can still access them.",
        )
        delete_orphaned_models: bool = Field(
            default=True,
            description="Delete workspace models that belonged to deleted users.",
        )
        exempt_shared_orphaned_models: bool = Field(
            default=True,
            description="\u21b3 Keep them when a living user, an existing group, a team or a public grant can still access them.",
        )
        delete_orphaned_tools: bool = Field(
            default=False, description="Delete tools that belonged to deleted users."
        )
        exempt_shared_orphaned_tools: bool = Field(
            default=True,
            description="\u21b3 Keep them when a living user, an existing group, a team or a public grant can still access them.",
        )
        delete_orphaned_functions: bool = Field(
            default=False,
            description="Delete every function whose owner was deleted, active or not. This includes global filters, pipes and actions all users rely on, and Prune itself when the admin who installed it is deleted. Off by default; review before enabling.",
        )
        delete_orphaned_skills: bool = Field(
            default=False, description="Delete skills that belonged to deleted users."
        )
        exempt_shared_orphaned_skills: bool = Field(
            default=True,
            description="\u21b3 Keep them when a living user, an existing group, a team or a public grant can still access them.\n\n---\n\n#### 🗂 Orphaned: Notes, Folders & Automations",
        )
        delete_orphaned_notes: bool = Field(
            default=True,
            description="Delete notes that belonged to deleted users, except notes in or below a folder a living user owns, or in or below a shared folder while Delete Orphaned Folders is off or Exempt Shared Orphaned Folders is on.",
        )
        exempt_shared_orphaned_notes: bool = Field(
            default=True,
            description="\u21b3 Keep them when a living user, an existing group, a team or a public grant can still access them.",
        )
        delete_orphaned_folders: bool = Field(
            default=True,
            description="Delete folders that belonged to deleted users, with the memories filed in them, except those below a folder a living user owns.",
        )
        exempt_shared_orphaned_folders: bool = Field(
            default=True,
            description="\u21b3 Keep them, with their subfolders and the deleted users' notes inside, when a living user, an existing group, a team or a public grant can still access them.",
        )
        delete_orphaned_automations: bool = Field(
            default=True,
            description="Delete automations, including their run history, that belonged to deleted users.\n\n---\n\n#### 💬 Channels",
        )
        channel_message_max_age_days: int = Field(
            default=0,
            description="Delete channel messages older than this many days, replies of an old thread included (0 = keep forever).",
        )
        exempt_pinned_channel_messages: bool = Field(
            default=True,
            description="\u21b3 Never auto-delete pinned channel messages; replies of a pinned thread parent are only deleted by their own age.",
        )
        delete_orphaned_channel_messages: bool = Field(
            default=True,
            description="Delete channel messages whose channel no longer exists, and unpinned thread replies whose thread parent is gone.",
        )
        delete_orphaned_channels: bool = Field(
            default=False,
            description="Delete every channel whose creator was deleted, with all messages of every member, reactions, members, file links and webhooks. This includes public channels, group channels and direct messages living users still use. There is no shared exemption for channels. Off by default.\n\n---\n\n#### 📚 Knowledge Base Retention",
        )
        knowledge_base_max_age_days: int = Field(
            default=0,
            description="\u26a0\ufe0f **Retention policy, not orphan cleanup:** permanently delete knowledge bases older than this many days, **even when they are shared and actively in use** (0 = never).",
        )
        knowledge_base_age_basis: str = Field(
            default="created_at",
            description="\u21b3 How a knowledge base's age is measured: `created_at` (time since it was created) or `updated_at` (time since it was last changed).",
        )

    instance: Optional["Event"] = None

    def __init__(self):
        self.valves = self.Valves()
        Event.instance = self
        reload_bootstrap()

    def _init(self, app, v: dict):
        """Idempotent per-worker init; also runs lazily after an in-place code
        update, when the fresh module never sees system.startup.completed."""
        if _STATE["started"]:
            return
        if _STATE["lock"] is None:
            _STATE["lock"] = asyncio.Lock()
        log.setLevel(logging.INFO)
        PruneLock.init(Path(CACHE_DIR))
        _STATE["app"] = app
        if app is not None:
            mount_routes(app, v)
        _STATE["started"] = True
        log.info(
            f"prune plugin v{PLUGIN_VERSION} ready at {v['route_prefix']} "
            f"(automatic={v['enable_automatic_deletion']}, "
            f"rate={_PACE['rows_per_second']}/s)"
        )

    async def event(
        self,
        event: dict,
        __event_name__: str = None,
        __app__=None,
        __id__: str = None,
        **kwargs,
    ):
        await reload_on_event(__app__, event, __event_name__)
        # Snapshot valves; the module is a shared singleton reassigned per dispatch.
        v = self.valves.model_dump()
        _PACE["rows_per_second"] = max(0, int(v["deletion_rows_per_second"] or 0))
        _PACE["scan_rows_per_second"] = max(0, int(v.get("scan_rows_per_second") or 0))
        name = __event_name__ or ""
        if __id__:
            _STATE["function_id"] = __id__

        if name == "system.startup.completed":
            self._init(__app__, v)
            if v["enable_automatic_deletion"] and await asyncio.to_thread(
                _claim, "full-sweep-boot", 600
            ):
                interval_hours = int(v["full_sweep_interval_hours"] or 0)
                if interval_hours == 0 or await asyncio.to_thread(
                    _claim, "full-sweep", _full_sweep_ttl(v)
                ):
                    _spawn(
                        "startup-full",
                        lambda: _pass_full(v),
                        on_skip=lambda: (
                            _unclaim("full-sweep-boot"),
                            _unclaim("full-sweep"),
                        ),
                    )
            return

        if not _STATE["started"]:
            if __app__ is None:
                return
            log.info("prune: late init after code update (no restart seen)")
            self._init(__app__, v)

        if not v["enable_automatic_deletion"]:
            return

        if _STATE["lock"] is not None and _STATE["lock"].locked():
            return  # a pass is running; don't burn cross-replica claims

        cooldown_minutes = int(v["event_recheck_minutes"] or 0)
        cooldown = max(60, cooldown_minutes * 60)

        # chat.deleted_all, auth.login, file.deleted_all: old names up to Open WebUI 0.13.5, remove them in a future version.
        if name in (
            "chat.created",
            "chat.deleted",
            "chat.all_deleted",
            "chat.deleted_all",
            "message.created",
        ):
            if (
                cooldown_minutes > 0
                and (
                    _days(v["chat_max_age_days"]) is not None
                    or _days(v["channel_message_max_age_days"]) is not None
                )
                and await asyncio.to_thread(_claim, "chats", cooldown)
            ):
                _spawn_targeted_pass(v, "chats", lambda: _pass_chats(v))

        elif name in ("auth.logged_in", "auth.login", "user.created"):
            if (
                cooldown_minutes > 0
                and _days(v["inactive_user_days"]) is not None
                and await asyncio.to_thread(_claim, "users", cooldown)
            ):
                _spawn_targeted_pass(v, "users", lambda: _pass_users(v))

        elif name in (
            "user.deleted",
            "knowledge.deleted",
            "file.all_deleted",
            "file.deleted_all",
        ):
            if event.get("source") != "prune" and await asyncio.to_thread(
                _claim_full_sweep, v
            ):
                _spawn(
                    "full",
                    lambda: _pass_full(v),
                    on_skip=lambda: _unclaim("full-sweep"),
                )


_PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Prune - Open WebUI</title>
<script>
// Open WebUI's 'her' theme is light
const systemDark=matchMedia('(prefers-color-scheme: dark)');
const applyTheme=()=>{
  const theme=localStorage.theme||'system';
  const isDark=theme==='system'?systemDark.matches:theme!=='light'&&theme!=='her';
  document.documentElement.classList.toggle('dark',isDark);
};
applyTheme();
systemDark.addEventListener('change',applyTheme);
</script>
<style>
:root{color-scheme:light;
--bg:#f9f9f9;--surface:#fff;--surface-2:#f9f9f9;--hover:#f3f3f3;--border:#ececec;--border-strong:#e3e3e3;
--text:#171717;--text-2:#4e4e4e;--muted:#676767;--faint:#9b9b9b;
--accent:#171717;
--track-off:#cdcdcd;--track-on:#171717;--thumb:#fff;--thumb-on:#fff;
--danger:#dc2626;--danger-bg:#fef2f2;--danger-border:#fecaca;--danger-solid:#dc2626;
--ok:#15803d;--ok-bg:#f0fdf4;--warn:#92400e;--warn-bg:#fffbeb;--warn-border:#fde68a;
--info-bg:#eff6ff;--info:#1d4ed8;
--tip-bg:#171717;--tip-text:#ececec;--tip-muted:#b4b4b4;
--shadow:0 1px 2px rgba(0,0,0,.04),0 4px 16px rgba(0,0,0,.06);
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
:root.dark{color-scheme:dark;
--bg:#171717;--surface:#1e1e1e;--surface-2:#262626;--hover:#262626;--border:#2b2b2b;--border-strong:#333;
--text:#ececec;--text-2:#cdcdcd;--muted:#9b9b9b;--faint:#676767;
--accent:#ececec;
--track-off:#4e4e4e;--track-on:#ececec;--thumb:#9b9b9b;--thumb-on:#171717;
--danger:#f87171;--danger-bg:rgba(239,68,68,.11);--danger-border:rgba(239,68,68,.38);
--ok:#4ade80;--ok-bg:rgba(34,197,94,.12);--warn:#fbbf24;--warn-bg:rgba(245,158,11,.1);--warn-border:rgba(245,158,11,.32);
--info-bg:rgba(59,130,246,.14);--info:#93c5fd;
--tip-bg:#333;
--shadow:0 1px 2px rgba(0,0,0,.3),0 8px 24px rgba(0,0,0,.35)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.5 -apple-system,BlinkMacSystemFont,Inter,ui-sans-serif,system-ui,"Segoe UI",Roboto,Ubuntu,Cantarell,"Noto Sans",sans-serif,"Apple Color Emoji","Segoe UI Emoji","Noto Color Emoji";
-webkit-font-smoothing:antialiased}
.wrap{max-width:820px;margin:0 auto;padding:32px 16px 48px}
header.top{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:20px}
h1{font-size:22px;font-weight:600;margin:0 0 4px;letter-spacing:-.01em}
.sub{color:var(--muted);font-size:13px;margin:0;max-width:600px}
.meta{display:flex;gap:6px;flex-wrap:wrap;margin-top:4px}
.chip{font-size:11px;color:var(--muted);background:var(--surface);border:1px solid var(--border);
border-radius:999px;padding:2px 9px;white-space:nowrap}
.section{background:var(--surface);border:1px solid var(--border);border-radius:16px;margin-bottom:12px;overflow:hidden}
.section-head{display:flex;align-items:center;gap:8px;padding:12px 16px 4px}
.section-head h2{font-size:13px;font-weight:600;margin:0;color:var(--text)}
.section-flag{display:none;align-items:center;gap:5px;font-size:11px;font-weight:600;color:var(--danger);
background:var(--danger-bg);border:1px solid var(--danger-border);border-radius:999px;padding:1px 8px}
.section-flag::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--danger)}
.section.has-danger .section-flag{display:inline-flex}
.section-body{padding:4px 6px 6px}
.row{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:9px 10px;
border-radius:10px;border:1px solid transparent;transition:background-color .15s,border-color .15s}
.row+.row,.warn+.row{margin-top:1px}
.row:hover{background:var(--hover)}
.row.child{margin-left:18px;position:relative}
.row.child::before{content:"";position:absolute;left:-9px;top:6px;bottom:6px;width:2px;border-radius:2px;background:var(--border-strong)}
.row.is-disabled .row-text,.row.is-disabled .row-control{opacity:.45}
.row.is-disabled label{cursor:not-allowed}
.row-text{min-width:0;flex:1}
.row-label{display:inline;font-size:14px;font-weight:500;color:var(--text);cursor:pointer}
.row-desc{font-size:12px;color:var(--muted);margin-top:1px}
.row-danger{display:none;font-size:12px;font-weight:600;color:var(--danger);margin-top:3px}
.row-danger::before{content:"\\26A0\\FE0E  "}
.row.danger{background:var(--danger-bg);border-color:var(--danger-border)}
.row.danger .row-danger{display:block}
.row.danger .row-desc{color:var(--text-2)}
.row-control{flex:none;display:flex;align-items:center}
.switch{position:relative;display:inline-flex;width:32px;height:18px;flex:none}
.switch input{position:absolute;inset:0;margin:0;opacity:0;cursor:pointer;z-index:1}
.switch input:disabled{cursor:not-allowed}
.switch .track{width:100%;height:100%;border-radius:999px;background:var(--track-off);transition:background-color .15s}
.switch .track::after{content:"";position:absolute;top:3px;left:3px;width:12px;height:12px;border-radius:50%;
background:var(--thumb);transition:transform .15s,background-color .15s;box-shadow:0 1px 2px rgba(0,0,0,.2)}
.switch input:checked+.track{background:var(--track-on)}
.switch input:checked+.track::after{transform:translateX(14px);background:var(--thumb-on)}
.switch input:focus-visible+.track{outline:2px solid #3b82f6;outline-offset:2px}
.field{display:inline-flex;align-items:center;border:1px solid var(--border-strong);border-radius:10px;
background:var(--surface-2);overflow:hidden;transition:border-color .15s}
.field:focus-within{border-color:var(--muted)}
.row.danger .field{border-color:var(--danger-border)}
.field input{width:84px;border:0;background:transparent;color:var(--text);font:inherit;font-size:13px;
padding:5px 4px 5px 10px;outline:none;text-align:right;font-variant-numeric:tabular-nums}
.field input::placeholder{color:var(--faint)}
.field .unit{font-size:12px;color:var(--muted);padding:0 10px 0 4px;white-space:nowrap}
select{font:inherit;font-size:13px;color:var(--text);background:var(--surface-2);border:1px solid var(--border-strong);
border-radius:10px;padding:5px 8px;outline:none;cursor:pointer}
select:focus{border-color:var(--muted)}
.tipi{display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;margin-left:5px;
vertical-align:-2px;border-radius:50%;border:1px solid var(--border-strong);background:transparent;color:var(--faint);
font:600 10px/1 var(--mono);cursor:help;padding:0;transition:color .15s,border-color .15s}
.tipi:hover,.tipi:focus-visible,.tipi[aria-expanded="true"]{color:var(--text);border-color:var(--muted);outline:none}
#tip{position:fixed;z-index:50;max-width:min(360px,calc(100vw - 16px));background:var(--tip-bg);color:var(--tip-text);
border-radius:12px;padding:10px 12px;font-size:12px;line-height:1.5;box-shadow:var(--shadow);pointer-events:none;
opacity:0;transform:translateY(2px);transition:opacity .12s,transform .12s;visibility:hidden}
#tip.open{opacity:1;transform:none;visibility:visible}
#tip .tip-line+.tip-line{margin-top:5px}
#tip b{color:#fff;font-weight:600;margin-right:4px}
#tip .tip-line.deletes b{color:#fca5a5}
#tip .tip-line.keeps b{color:#86efac}
#tip .tip-line.example{color:var(--tip-muted)}
.warn{display:none;margin:4px 10px 6px 10px;padding:8px 12px;border-radius:10px;background:var(--warn-bg);
border:1px solid var(--warn-border);color:var(--warn);font-size:12px;line-height:1.45}
button{font:inherit;font-size:13px;font-weight:500;border:1px solid var(--border-strong);border-radius:999px;
padding:6px 14px;cursor:pointer;background:var(--surface);color:var(--text);transition:background-color .15s,opacity .15s}
button:hover:not(:disabled){background:var(--hover)}
button.danger{background:var(--danger-solid);color:#fff;border-color:transparent}
button.danger:hover:not(:disabled){background:#b91c1c}
button.ghost{background:transparent;color:var(--danger);border-color:var(--danger-border)}
button.ghost:hover:not(:disabled){background:var(--danger-bg)}
button:disabled{opacity:.45;cursor:not-allowed}
.actionbar{position:sticky;top:12px;bottom:12px;z-index:10;margin:16px 0;background:color-mix(in srgb,var(--surface) 88%,transparent);
backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border:1px solid var(--border);border-radius:16px;
box-shadow:var(--shadow);padding:10px 12px}
.actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.actions .spacer{flex:1;min-width:0}
#status{font-size:12px;color:var(--muted)}
.danger-summary{display:none;align-items:center;gap:6px;font-size:12px;font-weight:600;color:var(--danger);
background:none;border:0;padding:0;border-radius:6px;text-align:left;cursor:pointer}
.danger-summary.on{display:inline-flex;flex:1 1 220px;min-width:200px;max-width:100%;overflow:hidden}
#dangerCount{white-space:nowrap}
.danger-summary .names{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;font-weight:400;color:var(--text-2)}
.danger-summary:hover:not(:disabled){background:none;text-decoration:underline}
.danger-summary .dot{width:7px;height:7px;border-radius:50%;background:var(--danger);flex:none}
.prog{margin:10px 2px 0;display:none}
.prog .lbl{font-size:12px;color:var(--muted);margin-bottom:5px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
#progStage{color:var(--text-2)}
#progCount{font-variant-numeric:tabular-nums}
.prog .bar{height:6px;border-radius:999px;background:var(--border-strong);overflow:hidden}
.prog .fill{height:100%;width:0%;background:var(--accent);border-radius:999px;transition:width .4s ease}
.prog.indet .fill{width:30%;animation:pslide 1.2s ease-in-out infinite;transition:none}
@keyframes pslide{from{margin-left:-30%}to{margin-left:100%}}
.msg{font-size:12px;color:var(--text-2);margin:0 2px}
.msg:not(:empty){margin-top:8px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:16px;margin-bottom:12px}
.card-head{display:flex;align-items:center;gap:8px;margin:0 0 12px;flex-wrap:wrap}
.card-head h2{font-size:15px;font-weight:600;margin:0}
.card-head .grow{flex:1}
.result-group{border:1px solid var(--border);border-radius:12px;overflow:hidden;margin-bottom:10px}
.result-group table{width:100%;border-collapse:collapse;font-size:13px}
.result-group th{font-size:12px;font-weight:600;color:var(--muted);text-align:left;padding:8px 12px;background:var(--surface-2)}
.result-group td{padding:0;border-top:1px solid var(--border)}
td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;padding-right:6px}
.result-row:hover td{background:var(--hover)}
.detail-toggle{font:inherit;color:var(--text);background:none;border:0;border-radius:0;padding:8px 12px;cursor:pointer;
text-align:left;width:100%;font-weight:400}
.detail-toggle:hover:not(:disabled){background:none}
.detail-icon{width:auto;padding:8px 10px 8px 6px;color:var(--muted)}
.count{font-weight:600}
.detail-chevron{display:inline-block;transition:transform .15s ease;font-size:13px}
.detail-chevron.open{transform:rotate(180deg)}
.detail-row td{padding:10px 12px;background:var(--surface-2)}
.detail-controls{display:flex;align-items:center;gap:6px;margin:0 0 8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.detail-controls select{font-size:12px;padding:3px 6px}
.detail-controls button{font-size:12px;padding:3px 10px}
.detail-export{margin-left:auto}
.detail-list{margin:0;padding:0;list-style:none;max-height:280px;overflow:auto;font-family:var(--mono);font-size:11.5px;
border:1px solid var(--border);border-radius:8px;background:var(--surface)}
.detail-list li{padding:5px 10px;border-bottom:1px solid var(--border);word-break:break-all}
.detail-list li:last-child{border-bottom:0}
.total{display:flex;justify-content:space-between;align-items:baseline;font-weight:600;padding:4px 2px 0;margin:0;font-size:14px}
.total span:last-child{font-variant-numeric:tabular-nums;font-size:18px}
.empty{color:var(--muted);margin:0}
.badge{display:inline-flex;align-items:center;gap:5px;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600;
background:var(--danger-bg);color:var(--danger)}
.badge.ok{background:var(--ok-bg);color:var(--ok)}
.badge.running{background:var(--info-bg);color:var(--info)}
.badge.running::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;animation:pulse 1.2s ease-in-out infinite}
.badge.cancelled{background:var(--warn-bg);color:var(--warn)}
@keyframes pulse{50%{opacity:.3}}
#runId{font-family:var(--mono);font-weight:500;color:var(--muted);font-size:13px}
pre.log{background:#0d0d0d;color:#cdcdcd;border:1px solid var(--border);border-radius:12px;padding:12px 14px;max-height:340px;
overflow:auto;font:12px/1.55 var(--mono);white-space:pre-wrap;margin:0}
.modal-backdrop{position:fixed;inset:0;z-index:40;background:rgba(0,0,0,.55);backdrop-filter:blur(2px);
display:flex;align-items:center;justify-content:center;padding:16px}
.modal-backdrop[hidden]{display:none}
.modal{background:var(--surface);border:1px solid var(--border);border-radius:20px;box-shadow:var(--shadow);width:100%;max-width:440px;padding:20px}
.modal h3{margin:0 0 6px;font-size:16px;font-weight:600}
.modal p{margin:0 0 12px;font-size:13px;color:var(--text-2)}
.modal .confirm-danger{display:none;font-size:12px;color:var(--danger);background:var(--danger-bg);border:1px solid var(--danger-border);
border-radius:10px;padding:8px 10px;margin:0 0 12px}
.modal .confirm-danger.on{display:block}
.modal input{width:100%;font:inherit;font-family:var(--mono);font-size:14px;padding:8px 12px;border-radius:10px;
border:1px solid var(--border-strong);background:var(--surface-2);color:var(--text);outline:none}
.modal input:focus{border-color:var(--danger)}
.modal-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}
@media(max-width:640px){
.wrap{padding:20px 10px 32px}
.row{flex-wrap:wrap;gap:8px 12px}
.row.child{margin-left:12px}
.row-text{flex-basis:calc(100% - 60px)}
.row-control.wide{flex-basis:100%;justify-content:flex-end}
.danger-summary.on{flex-basis:100%}
.actionbar{bottom:8px;border-radius:14px}
}
</style>
</head>
<body data-prefix="__PREFIX__">
<div class="wrap">
<header class="top">
  <div>
    <h1>Prune</h1>
    <p class="sub">Manual cleanup of old and orphaned Open WebUI data. Preview is always safe; Execute permanently deletes. Automatic pruning is configured separately in this function's Valves.</p>
  </div>
  <div class="meta" id="meta"></div>
</header>

<div id="form"></div>

<div class="actionbar">
  <div class="actions">
    <button type="button" class="danger-summary" id="dangerSummary"><span class="dot"></span><span id="dangerCount"></span><span class="names" id="dangerNames"></span></button>
    <span id="status"></span>
    <span class="spacer"></span>
    <button type="button" id="btnReset">Reset defaults</button>
    <button type="button" id="btnSave">Save config</button>
    <button type="button" class="ghost" id="btnCancel" style="display:none">Cancel</button>
    <button type="button" id="btnPreview">Preview</button>
    <button type="button" class="danger" id="btnExecute">Execute…</button>
  </div>
  <div class="prog" id="prog">
    <div class="lbl"><span id="progStage"></span><span id="progCount"></span></div>
    <div class="bar"><div class="fill" id="progFill"></div></div>
  </div>
  <div class="msg" id="msg"></div>
</div>

<div class="card" id="previewCard" style="display:none">
  <div class="card-head"><h2>Preview result</h2></div>
  <div id="previewBody"></div>
</div>

<div class="card" id="runCard" style="display:none">
  <div class="card-head"><h2>Run <span id="runId"></span></h2><span class="grow"></span><span class="badge" id="runStatus"></span></div>
  <pre class="log" id="runLog"></pre>
</div>
</div>

<div id="tip" role="tooltip"></div>

<div class="modal-backdrop" id="confirmModal" hidden>
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="confirmTitle">
    <h3 id="confirmTitle">Delete data permanently?</h3>
    <p>This will PERMANENTLY DELETE the selected data. Type DELETE to confirm.</p>
    <div class="confirm-danger" id="confirmDanger"></div>
    <input id="confirmInput" autocomplete="off" spellcheck="false" placeholder="DELETE" aria-label="Type DELETE to confirm">
    <div class="modal-actions">
      <button type="button" id="confirmCancel">Cancel</button>
      <button type="button" class="danger" id="confirmOk" disabled>Delete permanently</button>
    </div>
  </div>
</div>

<script>
const PREFIX = document.body.dataset.prefix;
const SESSION_EXPIRED_MSG='Session expired. Reopen Open WebUI and sign in again.';
const SESSION_LOCK_KEY='webui-session-lock';
const SESSION_REQ_KEY='webui-session-request-id';

const KEEP_SHARED_TIP={keeps:'Kept when a living user, an existing group, a team or a public grant can still access it.',
 deletes:'With this off, it is deleted even while others still use it.'};

const SECTIONS = [
 {title:'🛡️ Safety', fields:[
  {k:'orphan_file_grace_hours',t:'num',label:'Protect uploads younger than',unit:'hours',val:24,
   desc:'Uploads younger than this are never treated as orphaned. 0 = no protection.',
   tip:{keeps:'Files and stored upload objects younger than this, even when nothing uses them yet, and the knowledge base embeddings of files updated inside the window.',
    note:'Uploading and attaching are separate steps in Open WebUI, so this protects uploads not yet attached to a chat or knowledge base, and uploads still being written. An empty field counts as 0, which disables the protection.',
    example:'24 means a file uploaded this morning and not attached yet survives a run today.'}},
 ]},
 {title:'🚦 Speed (this run only)', fields:[
  {k:'scan_rows_per_second',t:'num',label:'Scan speed',unit:'rows/s',val:50000,ph:'valve',
   desc:'Read speed for this run’s database scans.',
   tip:{note:'Caps every database scan of THIS run (preview counts, orphan detection and the scans Execute does while deleting), overriding the valve. Higher = faster, lower = gentler on a live database. Seeded at 50000/s for snappy on-demand runs. Clear the field to use the valve (default 10000/s). 0 = no limit.',
    example:'5000 makes a preview on a busy server slower but lighter.'}},
  {k:'deletion_rows_per_second',t:'num',label:'Deletion speed',unit:'rows/s',val:5000,ph:'valve',
   desc:'Delete speed, Execute only.',
   tip:{note:'Overrides the valve for THIS run only (Execute only). Higher = faster cleanup, lower = gentler on a live instance. Seeded at 5000/s for hand-run cleanups. Clear the field to use the valve (default 5000/s). 0 = no limit.',
    example:'50 deletes about 50 rows a second, so 30,000 rows take about 10 minutes.'}},
 ]},
 {title:'🕒 Age Rules', fields:[
  {k:'days',t:'num',label:'Delete chats idle for',unit:'days',
   desc:'Chats not updated or opened by their owner for this long. Empty = off.',
   tip:{deletes:'Chats their owner has neither updated nor opened for this many days, admins’ chats included, with their messages. Files only these chats used go in the same run, once older than the grace window.',
    keeps:'Archived and pinned chats while their toggles are on, chats in folders when that toggle is on, and timers that have not fired yet along with the chats they were set in.',
    example:'90 means a chat last opened in March is deleted in June.'}},
  {k:'exempt_archived_chats',t:'chk',def:true,label:'Keep archived chats',
   desc:'Archived chats survive the age rule above.',
   tip:{keeps:'Every archived chat, however old.',deletes:'With this off, old archived chats are deleted like any other chat.'}},
  {k:'exempt_pinned_chats',t:'chk',def:true,label:'Keep pinned chats',
   desc:'Pinned chats survive the age rule above.',
   tip:{keeps:'Every pinned chat, however old.',deletes:'With this off, old pinned chats are deleted like any other chat.'}},
  {k:'exempt_chats_in_folders',t:'chk',def:true,label:'Keep chats in folders',
   desc:'Chats organized into folders survive the age rule above.',
   tip:{keeps:'Every chat inside a folder, however old.',deletes:'With this off, chats in folders age like any other chat.'}},
  {k:'audio_cache_max_age_days',t:'num',label:'Delete audio cache older than',unit:'days',
   desc:'Cached text-to-speech and transcription audio. Empty = keep forever.',
   tip:{deletes:'Text-to-speech and transcription audio files in the cache whose file date is older than this many days.',
    keeps:'Chats, file records and uploads. Only the audio cache folder is touched.',
    example:'30 clears speech audio generated more than a month ago.'}},
 ]},
 {title:'👤 Inactive Users', fields:[
  {k:'delete_inactive_users_days',t:'num',label:'Delete users inactive for',unit:'days',
   desc:'DESTRUCTIVE: deletes accounts. Empty = off.',
   tip:{deletes:'Accounts whose last activity is older than this many days, with their login, chats, automations, account memories, OAuth sign-ins and group and team memberships. Memories they added to folders stay with those folders. Their notes, knowledge bases, prompts, models, folders, tools, functions, skills and channels go in the same run only when the matching orphaned option below is on.',
    keeps:'Admins and pending users while their toggles are on. Their files stay while a chat (tool results included), shared chat, knowledge base, note, saved note version, canvas, artifact, saved artifact version or preview, folder, channel, model, saved model version, tool icon, saved tool version, connection icon or profile banner still uses them.',
    example:'365 deletes an account last active more than a year ago, chats included.'}},
  {k:'exempt_admin_users',t:'chk',def:true,label:'Never delete admins',
   desc:'Strongly recommended.',
   tip:{keeps:'Every admin account, whatever its last activity.',
    deletes:'With this off, inactive admins are deleted like any other user, the first admin and the one who installed Prune included, and the orphaned options then remove what they owned.'}},
  {k:'exempt_pending_users',t:'chk',def:true,label:'Never delete pending users',
   desc:'Accounts awaiting approval are never deleted.',
   tip:{keeps:'Every account still awaiting approval.',deletes:'With this off, pending accounts past the inactivity limit are deleted.'}},
 ]},
 {title:'🧹 Orphaned: Chats & Messages', fields:[
  {k:'delete_orphaned_chats',t:'chk',def:true,label:'Chats of deleted users',
   desc:'Chats whose owner account no longer exists.',
   tip:{deletes:'Chats whose owner account no longer exists.',keeps:'Every chat of an existing user.'}},
  {k:'delete_orphaned_chat_messages',t:'chk',def:true,label:'Leftover chat message rows',
   desc:'Message rows whose chat no longer exists.',
   tip:{deletes:'Message rows whose parent chat no longer exists (left behind because SQLite does not enforce cascades).',keeps:'Every message of an existing chat.'}},
 ]},
 {title:'📚 Orphaned: Knowledge Bases & Memories', fields:[
  {k:'delete_orphaned_knowledge_bases',t:'chk',def:true,label:'Knowledge bases of deleted users',
   desc:'Knowledge bases whose owner account no longer exists.',
   tip:{deletes:'Knowledge bases whose owner account no longer exists, with their vectors. Their files go in the same run once nothing else uses them.',
    keeps:'Shared ones while the toggle below is on. Turning this off keeps their files and vectors too.'}},
  {k:'exempt_shared_orphaned_knowledge_bases',t:'chk',def:true,parent:'delete_orphaned_knowledge_bases',label:'↳ Keep shared ones, files included',
   desc:'Shared knowledge bases stay, with all their files.',
   tip:{keeps:'A knowledge base a living user, an existing group, a team or a public grant can still access, with all its files and vectors.',
    deletes:'With this off, it is deleted even while others still use it.',
    note:'Grants to deleted users or to groups or teams that no longer exist do not count.',
    example:'A team knowledge base created by someone who left stays while the team can still open it.'}},
  {k:'delete_orphaned_kb_metadata',t:'chk',def:true,label:'Leftover search-index entries',
   desc:'Search entries whose knowledge base is gone.',
   tip:{deletes:'Every knowledge base has one hidden embedding used for searching across knowledge bases; this removes entries whose knowledge base is gone.',keeps:'Entries of every existing knowledge base.'}},
  {k:'delete_stale_kb_chunks',t:'chk',def:true,label:'Files with stale knowledge base embeddings',
   desc:'Embeddings of files a knowledge base no longer lists.',
   tip:{deletes:'Chunks of files a knowledge base no longer lists (left behind by a deleted folder, a bug or a crashed removal), which otherwise keep getting cited.',
    keeps:'The files themselves (only their chunks go), and files touched inside the grace window.',
    note:'On Milvus and Qdrant the check loads each knowledge base’s chunks.'}},
  {k:'delete_orphaned_memories',t:'chk',def:false,label:'Orphaned memories',
   desc:'Leftover memory embeddings and account memories of deleted users.',
   tip:{deletes:'Leftover memory embeddings whose entry was deleted, and the account memories of deleted users.',keeps:'Memories of every existing user, and memories deleted users added to folders (those go only when the folder is deleted).'},
   warn:'Not recommended yet: memory scanning runs per-user (~1 min each without DB indexes), so ~1000 users can take 1000+ minutes on a constrained database.'},
 ]},
 {title:'🧰 Orphaned: Workspace', fields:[
  {k:'delete_orphaned_prompts',t:'chk',def:true,label:'Prompts of deleted users',desc:'Prompts whose owner account no longer exists.',
   tip:{deletes:'Prompts whose owner account no longer exists.',keeps:'Shared ones while the toggle below is on.'}},
  {k:'exempt_shared_orphaned_prompts',t:'chk',def:true,parent:'delete_orphaned_prompts',label:'↳ Keep shared ones',
   desc:'Prompts others can still use stay.',tip:KEEP_SHARED_TIP},
  {k:'delete_orphaned_models',t:'chk',def:true,label:'Models of deleted users',desc:'Workspace model presets whose owner account no longer exists.',
   tip:{deletes:'Workspace models whose owner account no longer exists, including the settings an admin saved for a base model.',keeps:'Shared ones while the toggle below is on.'}},
  {k:'exempt_shared_orphaned_models',t:'chk',def:true,parent:'delete_orphaned_models',label:'↳ Keep shared ones',
   desc:'Models others can still use stay.',tip:KEEP_SHARED_TIP},
  {k:'delete_orphaned_tools',t:'chk',def:false,label:'Tools of deleted users',desc:'Off by default: tools are server-side code.',
   tip:{deletes:'Tools whose owner account no longer exists. Tools are server-side code other users may depend on.',keeps:'Shared ones while the toggle below is on.'}},
  {k:'exempt_shared_orphaned_tools',t:'chk',def:true,parent:'delete_orphaned_tools',label:'↳ Keep shared ones',
   desc:'Tools others can still use stay.',tip:KEEP_SHARED_TIP},
  {k:'delete_orphaned_functions',t:'chk',def:false,label:'Functions of deleted users',desc:'Off by default. Includes global filters and Prune itself.',
   tip:{deletes:'Every function whose owner was deleted, active or not, including global filters, pipes, actions and Prune itself.',keeps:'Nothing by sharing: functions have no shared exemption.'}},
  {k:'delete_orphaned_skills',t:'chk',def:false,label:'Skills of deleted users',desc:'Off by default.',
   tip:{deletes:'Skills whose owner account no longer exists.',keeps:'Shared ones while the toggle below is on.'}},
  {k:'exempt_shared_orphaned_skills',t:'chk',def:true,parent:'delete_orphaned_skills',label:'↳ Keep shared ones',
   desc:'Skills others can still use stay.',tip:KEEP_SHARED_TIP},
 ]},
 {title:'🗂️ Orphaned: Notes, Folders & Automations', fields:[
  {k:'delete_orphaned_notes',t:'chk',def:true,label:'Notes of deleted users',desc:'Notes whose owner account no longer exists.',
   tip:{deletes:'Notes whose owner account no longer exists.',keeps:'Shared ones while the toggle below is on, and notes inside a folder a living user owns or that is still shared with a living user, an existing group, a team or everyone. A shared folder only keeps its notes while "Folders of deleted users" is off or its "Keep shared ones" is on.'}},
  {k:'exempt_shared_orphaned_notes',t:'chk',def:true,parent:'delete_orphaned_notes',label:'↳ Keep shared ones',
   desc:'Notes others can still read stay.',
   tip:{keeps:'Kept when shared directly with a living user, an existing group, a team or everyone.',deletes:'With this off, a note shared directly is deleted even while others still read it. Notes inside a kept folder stay either way.'}},
  {k:'delete_orphaned_folders',t:'chk',def:true,label:'Folders of deleted users',desc:'Chat folders whose owner account no longer exists.',
   tip:{deletes:'Chat folders whose owner account no longer exists, and the memories filed in them.',keeps:'Folders below a folder a living user owns, and shared ones while the toggle below is on.'}},
  {k:'exempt_shared_orphaned_folders',t:'chk',def:true,parent:'delete_orphaned_folders',label:'↳ Keep shared ones',
   desc:'Shared folders stay, with their subfolders and the notes inside.',
   tip:{keeps:'Kept, subfolders included, when a living user, an existing group, a team or a public grant can still access them, and so are deleted users’ notes inside them.',deletes:'With this off, they are deleted even while others still use them, and deleted users’ notes inside them are no longer kept.'}},
  {k:'delete_orphaned_automations',t:'chk',def:true,label:'Automations of deleted users',desc:'Automations and their run history.',
   tip:{deletes:'Automations whose owner account no longer exists, and their run history.',keeps:'Automations of every existing user.'}},
 ]},
 {title:'💬 Channels', fields:[
  {k:'channel_message_max_age_days',t:'num',label:'Delete channel messages older than',unit:'days',
   desc:'Old channel messages; the channels stay. Empty = off.',
   tip:{deletes:'Channel messages posted more than this many days ago by any member, admins included, and the replies of an old thread.',
    keeps:'The channels themselves, and pinned messages while the toggle below is on.',
    example:'30 keeps only the last month of channel history.'}},
  {k:'exempt_pinned_channel_messages',t:'chk',def:true,label:'↳ Keep pinned channel messages',
   desc:'Pinned messages survive the age rule above.',
   tip:{keeps:'Pinned messages, however old.',note:'Replies of a pinned thread parent are only deleted by their own age.'}},
  {k:'delete_orphaned_channel_messages',t:'chk',def:true,label:'Messages of deleted channels',
   desc:'Messages whose channel no longer exists.',
   tip:{deletes:'Channel messages whose channel no longer exists, and unpinned thread replies whose thread parent is gone.',keeps:'Messages of every existing channel.'}},
  {k:'delete_orphaned_channels',t:'chk',def:false,label:'Channels of deleted users',
   desc:'Off by default. Deletes whole channels with every message.',
   tip:{deletes:'Every channel whose creator was deleted, with all messages of every member, including public channels, group channels and direct messages living users still use.',
    keeps:'Nothing by sharing: channels have no shared exemption.'}},
 ]},
 {title:'⚠️ Knowledge Base Retention', fields:[
  {k:'delete_knowledge_bases_older_than_days',t:'num',label:'Delete knowledge bases older than',unit:'days',
   desc:'RETENTION POLICY, NOT CLEANUP. Empty = off.',
   tip:{deletes:'Every knowledge base past this age, whoever owns it (admins included), even when it is shared and actively in use, with its vectors. Its files go once nothing else uses them, and models lose their link to it.',
    keeps:'Nothing by owner or sharing: this is a retention policy.',
    example:'365 with created_at deletes every knowledge base created more than a year ago.'}},
  {k:'knowledge_bases_age_field',t:'sel',label:'Age measured by',options:['created_at','updated_at'],
   desc:'Which date the age above counts from.',
   tip:{note:'created_at = time since the knowledge base was created; updated_at = time since it was last changed.'}},
 ]},
 {title:'🛠️ Maintenance', fields:[
  {k:'run_vacuum',t:'chk',def:false,label:'Run VACUUM afterwards',
   desc:'Reclaims disk space. Can lock the database while it runs.',
   tip:{note:'Execute only. Reclaims disk space from the main database after this run, and from the vector database on local ChromaDB or PGVector. On SQLite it LOCKS THE DATABASE while running; use a maintenance window.'}},
 ]},
];

// Options an admin must deliberately move away from their safe default
const isOff=value=>value===false, isOn=value=>value===true, isSet=value=>value!==null;
const offWhileSet=ruleKey=>(value,values)=>isOff(value)&&isSet(values[ruleKey]);
const DANGER={
 orphan_file_grace_hours:{when:value=>value===0,reason:'Uploads not attached yet can be deleted'},
 days:{when:value=>isSet(value)&&value<180,reason:'Chats get deleted after less than 6 months idle'},
 delete_inactive_users_days:{when:isSet,reason:'Deletes accounts with their chats'},
 exempt_admin_users:{when:offWhileSet('delete_inactive_users_days'),reason:'Admin accounts can be deleted'},
 exempt_pending_users:{when:offWhileSet('delete_inactive_users_days'),reason:'Accounts awaiting approval can be deleted'},
 exempt_archived_chats:{when:offWhileSet('days'),reason:'Old archived chats get deleted too'},
 exempt_pinned_chats:{when:offWhileSet('days'),reason:'Old pinned chats get deleted too'},
 exempt_chats_in_folders:{when:offWhileSet('days'),reason:'Old chats in folders get deleted too'},
 exempt_shared_orphaned_knowledge_bases:{when:isOff,reason:'Deletes knowledge bases others still use'},
 exempt_shared_orphaned_prompts:{when:isOff,reason:'Deletes prompts others still use'},
 exempt_shared_orphaned_models:{when:isOff,reason:'Deletes models others still use'},
 exempt_shared_orphaned_tools:{when:isOff,reason:'Deletes tools others still use'},
 exempt_shared_orphaned_notes:{when:isOff,reason:'Deletes notes others still read'},
 exempt_shared_orphaned_folders:{when:isOff,reason:'Deletes folders others still use, and stops keeping deleted users’ notes inside'},
 exempt_shared_orphaned_skills:{when:isOff,reason:'Deletes skills others still use'},
 delete_orphaned_tools:{when:isOn,reason:'Deletes server-side tool code'},
 delete_orphaned_functions:{when:isOn,reason:'Deletes functions, global filters and Prune itself included'},
 delete_orphaned_skills:{when:isOn,reason:'Deletes skills of deleted users'},
 delete_orphaned_channels:{when:isOn,reason:"Deletes channels with all members' messages"},
 delete_knowledge_bases_older_than_days:{when:isSet,reason:'Deletes knowledge bases in active use'},
 run_vacuum:{when:isOn,reason:'Can lock the database while it runs'},
 channel_message_max_age_days:{when:isSet,reason:'Deletes channel messages of every member, admins included'},
 exempt_pinned_channel_messages:{when:offWhileSet('channel_message_max_age_days'),reason:'Old pinned channel messages get deleted too'},
};

const TIP_LABELS=[['deletes','Deletes'],['keeps','Keeps'],['example','Example'],['note','Note']];
const tipText=tip=>TIP_LABELS.filter(([key])=>tip[key]).map(([key,label])=>label+': '+tip[key]).join(' ');
function tipIcon(field){
  return `<button type="button" class="tipi" data-key="${field.k}" aria-expanded="false">i</button>`;
}
const plainLabel=field=>field.label.startsWith('↳ ')?field.label.slice(2):field.label;
const FIELDS={};
const CONFIG_KEY='owui_prune_config:'+PREFIX;

function controlHtml(field){
  if(field.t==='num'){
    return `<span class="field"><input type="number" min="0" id="f_${field.k}" `+
      `${field.val!==undefined?`value="${field.val}"`:''} placeholder="${field.ph||'off'}"><span class="unit">${field.unit}</span></span>`;
  }
  if(field.t==='sel'){
    return `<select id="f_${field.k}">`+field.options.map(option=>`<option value="${option}">${option}</option>`).join('')+'</select>';
  }
  return `<span class="switch"><input type="checkbox" role="switch" id="f_${field.k}" ${field.def?'checked':''}><span class="track"></span></span>`;
}

function build(){
  const root=document.getElementById('form');
  for(const sec of SECTIONS){
    const section=document.createElement('section');section.className='section';
    section.innerHTML=`<div class="section-head"><h2></h2><span class="section-flag"></span></div><div class="section-body"></div>`;
    section.querySelector('h2').textContent=sec.title;
    const body=section.querySelector('.section-body');
    root.appendChild(section);
    for(const field of sec.fields){
      FIELDS[field.k]=field;
      const row=document.createElement('div');
      row.className='row'+(field.parent?' child':'');
      row.dataset.key=field.k;
      row.innerHTML=`<div class="row-text"><label class="row-label" for="f_${field.k}"></label>${tipIcon(field)}`+
        `<div class="row-desc"></div><div class="row-danger"></div></div>`+
        `<div class="row-control${field.t==='chk'?'':' wide'}">${controlHtml(field)}</div>`;
      row.querySelector('.row-label').textContent=plainLabel(field);
      row.querySelector('.tipi').setAttribute('aria-label','About '+plainLabel(field)+': '+tipText(field.tip));
      row.querySelector('.row-desc').textContent=field.desc;
      body.appendChild(row);
      if(field.warn){
        const warning=document.createElement('div');warning.className='warn';warning.textContent=field.warn;
        body.appendChild(warning);
        const input=row.querySelector('input');
        const syncWarn=()=>{warning.style.display=input.checked?'block':'none';};
        input.addEventListener('change',syncWarn);syncWarn();
      }
      if(field.parent){
        const parentInput=document.getElementById('f_'+field.parent),input=row.querySelector('input');
        const sync=()=>{input.disabled=!parentInput.checked;row.classList.toggle('is-disabled',!parentInput.checked);};
        parentInput.addEventListener('change',sync);sync();
      }
    }
  }
  root.addEventListener('input',refreshDanger);
  root.addEventListener('change',refreshDanger);
  refreshDanger();
}

function dangerousRows(){
  const values=form();
  return [...document.querySelectorAll('#form .row')].filter(row=>{
    const rule=DANGER[row.dataset.key];
    // A disabled sub-option has no effect while its parent is off
    return rule&&!document.getElementById('f_'+row.dataset.key).disabled&&rule.when(values[row.dataset.key],values);
  });
}

function refreshDanger(){
  const dangerous=new Set(dangerousRows());
  document.querySelectorAll('#form .row').forEach(row=>{
    const isDangerous=dangerous.has(row);
    row.classList.toggle('danger',isDangerous);
    row.querySelector('.row-danger').textContent=isDangerous?DANGER[row.dataset.key].reason:'';
  });
  document.querySelectorAll('#form .section').forEach(section=>{
    const count=section.querySelectorAll('.row.danger').length;
    section.classList.toggle('has-danger',count>0);
    section.querySelector('.section-flag').textContent=count?count+' dangerous':'';
  });
  const names=[...dangerous].map(row=>plainLabel(FIELDS[row.dataset.key]));
  const summary=document.getElementById('dangerSummary');
  summary.classList.toggle('on',names.length>0);
  document.getElementById('dangerCount').textContent=names.length===1?'1 dangerous option on':names.length+' dangerous options on';
  document.getElementById('dangerNames').textContent=names.length?'· '+names.join(', '):'';
  summary.title=names.join('\\n');
}

function scrollToFirstDanger(){
  const row=document.querySelector('#form .row.danger');
  if(row)row.scrollIntoView({behavior:'smooth',block:'center'});
}

let tipOwner=null,tipPinned=false;
function showTip(button){
  const tip=document.getElementById('tip'),field=FIELDS[button.dataset.key];
  tip.textContent='';
  for(const [key,label] of TIP_LABELS){
    if(!field.tip[key])continue;
    const line=document.createElement('div');line.className='tip-line '+key;
    const strong=document.createElement('b');strong.textContent=label;
    line.append(strong,field.tip[key]);tip.appendChild(line);
  }
  if(tipOwner&&tipOwner!==button)tipOwner.setAttribute('aria-expanded','false');
  tipOwner=button;button.setAttribute('aria-expanded','true');
  tip.classList.add('open');
  positionTip(button);
}
function positionTip(button){
  const tip=document.getElementById('tip');
  const anchor=button.getBoundingClientRect(),box=tip.getBoundingClientRect(),gap=8,edge=8;
  let top=anchor.bottom+gap;
  if(top+box.height>window.innerHeight-edge&&anchor.top-gap-box.height>edge)top=anchor.top-gap-box.height;
  const left=Math.min(Math.max(edge,anchor.left+anchor.width/2-box.width/2),window.innerWidth-box.width-edge);
  tip.style.top=Math.max(edge,top)+'px';tip.style.left=left+'px';
}
function hideTip(){
  document.getElementById('tip').classList.remove('open');
  if(tipOwner)tipOwner.setAttribute('aria-expanded','false');
  tipOwner=null;tipPinned=false;
}
function bindTips(){
  const root=document.getElementById('form');
  root.addEventListener('mouseover',event=>{const button=event.target.closest('.tipi');if(button&&!tipPinned)showTip(button);});
  root.addEventListener('mouseout',event=>{const button=event.target.closest('.tipi');if(button&&!tipPinned&&!button.contains(event.relatedTarget))hideTip();});
  root.addEventListener('focusin',event=>{const button=event.target.closest('.tipi');if(button)showTip(button);});
  root.addEventListener('focusout',event=>{if(event.target.closest('.tipi')&&!tipPinned)hideTip();});
  // Touch screens have no hover
  root.addEventListener('click',event=>{
    const button=event.target.closest('.tipi');if(!button)return;
    event.preventDefault();
    if(tipPinned&&tipOwner===button){hideTip();return;}
    showTip(button);tipPinned=true;
  });
  document.addEventListener('click',event=>{if(tipPinned&&!event.target.closest('.tipi'))hideTip();});
  document.addEventListener('keydown',event=>{if(event.key==='Escape')hideTip();});
  window.addEventListener('scroll',()=>{if(tipOwner)positionTip(tipOwner);},{passive:true});
  window.addEventListener('resize',()=>{if(tipOwner)positionTip(tipOwner);});
}

const ZERO_OK=new Set(['orphan_file_grace_hours','scan_rows_per_second','deletion_rows_per_second']);
function form(){
  const f={};
  for(const sec of SECTIONS)for(const fl of sec.fields){
    const el=document.getElementById('f_'+fl.k);
    if(fl.t==='num'){const n=parseInt(el.value,10);f[fl.k]=el.value&&Number.isFinite(n)&&n>0?n:(ZERO_OK.has(fl.k)&&el.value==='0'?0:null);}
    else if(fl.t==='sel'){f[fl.k]=el.value;}
    else{f[fl.k]=el.checked;}
  }
  if(f.orphan_file_grace_hours===null)f.orphan_file_grace_hours=0;
  return f;
}

function parseNumValue(key,raw){
  if(raw==='')return '';
  if(!/^[0-9]+$/.test(raw))return null;
  const n=parseInt(raw,10);
  if(!Number.isSafeInteger(n)||(n===0&&!ZERO_OK.has(key)))return null;
  return String(n);
}
function loadConfig(){
  let saved;
  try{
    const raw=localStorage.getItem(CONFIG_KEY);
    if(!raw)return;
    saved=JSON.parse(raw);
  }catch(e){return;}
  if(!saved||typeof saved!=='object')return;
  for(const section of SECTIONS)for(const field of section.fields){
    const value=saved[field.k];
    if(value===undefined)continue;
    const input=document.getElementById('f_'+field.k);
    if(field.t==='chk'){
      if(typeof value==='boolean'){input.checked=value;input.dispatchEvent(new Event('change'));}
    }else if(field.t==='sel'){
      if(typeof value==='string'&&field.options.includes(value))input.value=value;
    }else if(typeof value==='string'){
      const normalized=parseNumValue(field.k,value.trim());
      if(normalized!==null)input.value=normalized;
    }
  }
  refreshDanger();
}
function saveConfig(){
  const saved={};
  for(const section of SECTIONS)for(const field of section.fields){
    const input=document.getElementById('f_'+field.k);
    if(field.t==='chk'){saved[field.k]=input.checked;}
    else if(field.t==='sel'){saved[field.k]=input.value;}
    else{
      const bad=input.validity&&input.validity.badInput;
      const normalized=bad?null:parseNumValue(field.k,input.value.trim());
      if(normalized===null){
        msg('Enter a whole number >= '+(ZERO_OK.has(field.k)?'0':'1')+' for '+plainLabel(field)+'.');
        return;
      }
      saved[field.k]=normalized;
    }
  }
  try{
    localStorage.setItem(CONFIG_KEY,JSON.stringify(saved));
    for(const section of SECTIONS)for(const field of section.fields){
      if(field.t==='num')document.getElementById('f_'+field.k).value=saved[field.k];
    }
    refreshDanger();
    msg('Configuration saved.');
  }catch(e){
    msg('Could not save configuration: '+e.message);
  }
}
function resetConfig(){
  try{localStorage.removeItem(CONFIG_KEY);}catch(e){}
  for(const section of SECTIONS)for(const field of section.fields){
    const input=document.getElementById('f_'+field.k);
    if(field.t==='chk'){input.checked=Boolean(field.def);input.dispatchEvent(new Event('change'));}
    else if(field.t==='sel'){input.value=field.options[0];}
    else{input.value=field.val!==undefined?String(field.val):'';}
  }
  refreshDanger();
  msg('Reset to defaults.');
}

function newUuid(){
  if(typeof crypto!=='undefined'&&crypto.randomUUID)return crypto.randomUUID();
  const bytes=new Uint8Array(16);crypto.getRandomValues(bytes);
  bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
  const hex=Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');
  return hex.slice(0,8)+'-'+hex.slice(8,12)+'-'+hex.slice(12,16)+'-'+hex.slice(16,20)+'-'+hex.slice(20);
}
const sessionSleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function readSessionLock(){
  try{return JSON.parse(localStorage.getItem(SESSION_LOCK_KEY)||'null');}catch{return null;}
}
async function withSessionLock(operation){
  if(typeof navigator!=='undefined'&&navigator.locks){
    return navigator.locks.request('webui-session',operation);
  }
  const id=newUuid();
  const release=()=>{
    const holder=readSessionLock();
    if(holder&&holder.id===id){try{localStorage.removeItem(SESSION_LOCK_KEY);}catch{}}
  };
  window.addEventListener('pagehide',release);
  for(;;){
    const holder=readSessionLock();
    if(!holder||!Number.isFinite(holder.expires)||holder.expires<Date.now()){
      try{localStorage.setItem(SESSION_LOCK_KEY,JSON.stringify({id,expires:Date.now()+15000}));}catch{break;}
      await sessionSleep(50);
      const current=readSessionLock();
      if(!current||current.id===id)break;
    }
    await sessionSleep(50+Math.random()*100);
  }
  try{return await operation();}
  finally{window.removeEventListener('pagehide',release);release();}
}
async function signBrowserChallenge(detail){
  if(!detail||detail.register||!/^[a-f0-9]{64}$/.test(detail.challenge))return null;
  if(typeof indexedDB==='undefined'||typeof crypto==='undefined'||!crypto.subtle)return null;
  let db;
  try{
    db=await new Promise((resolve,reject)=>{
      let aborted=false;
      const request=indexedDB.open('webui-session-binding',1);
      request.onupgradeneeded=event=>{
        aborted=true;
        event.target.transaction.abort();
      };
      request.onsuccess=()=>resolve(request.result);
      request.onerror=()=>aborted?resolve(undefined):reject(request.error);
    });
    if(!db)return null;
    const keys=await new Promise((resolve,reject)=>{
      const request=db.transaction('keys').objectStore('keys').get('browser');
      request.onsuccess=()=>resolve(request.result);
      request.onerror=()=>reject(request.error);
    });
    if(!keys||!keys.privateKey)return null;
    const signature=await crypto.subtle.sign(
      {name:'ECDSA',hash:'SHA-256'},
      keys.privateKey,
      new TextEncoder().encode(detail.challenge)
    );
    return {
      issued_at:detail.issued_at,
      signature:btoa(String.fromCharCode(...new Uint8Array(signature)))
    };
  }catch{return null;}
  finally{if(db)db.close();}
}
let sessionRenewal=null;
let loggedOut=false;
function renewBrowserSession(){
  if(loggedOut)return Promise.resolve(false);
  if(sessionRenewal)return sessionRenewal;
  sessionRenewal=withSessionLock(async()=>{
    if(loggedOut)return false;
    let request_id;
    try{
      request_id=localStorage.getItem(SESSION_REQ_KEY)||newUuid();
      localStorage.setItem(SESSION_REQ_KEY,request_id);
    }catch{request_id=newUuid();}
    const post=proof=>fetch('/api/v1/auths/sessions/refresh/browser',{
      method:'POST',credentials:'same-origin',cache:'no-store',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({request_id,proof})
    });
    const send=async()=>{
      const response=await post();
      if(response.status!==428||loggedOut)return response;
      const body=await response.json().catch(()=>({}));
      const proof=await signBrowserChallenge(body.detail);
      if(!proof||loggedOut)return null;
      return post(proof);
    };
    const response=await send().catch(error=>{
      if(loggedOut)return null;
      if(error instanceof TypeError)return send();
      throw error;
    });
    if(loggedOut||!response)return false;
    if(response.status===404){
      try{localStorage.removeItem(SESSION_REQ_KEY);}catch{}
      return false;
    }
    if(response.status===401)return false;
    if(!response.ok)throw new Error('Session refresh failed ('+response.status+')');
    try{localStorage.removeItem(SESSION_REQ_KEY);}catch{}
    return Boolean(await response.json().catch(()=>null));
  }).finally(()=>{sessionRenewal=null;});
  return sessionRenewal;
}
function markLoggedOut(){
  loggedOut=true;
  const modal=document.getElementById('confirmModal');
  if(modal)modal.hidden=true;
  ['btnPreview','btnExecute','btnCancel','confirmOk'].forEach(id=>{const el=document.getElementById(id);if(el)el.disabled=true;});
}
async function initActivityReporting(){
  let lastReport=-Infinity;
  const channel=typeof BroadcastChannel!=='undefined'?new BroadcastChannel('webui-session'):null;
  if(channel){
    window.addEventListener('pagehide',()=>channel.close());
    channel.onmessage=({data})=>{
      if(data==='activity'){lastReport=performance.now();return;}
      if(data==='logout'){markLoggedOut();msg(SESSION_EXPIRED_MSG);return;}
      if(data==='login'){location.reload();}
    };
  }
  try{
    const response=await fetch('/api/config',{credentials:'same-origin',cache:'no-store'});
    if(!response.ok)return;
    const config=await response.json().catch(()=>null);
    const timeoutSec=config&&config.features&&config.features.browser_session_idle_timeout;
    if(!(timeoutSec>0))return;
    const interval=Math.min(60000,(timeoutSec*1000)/4);
    const report=async event=>{
      if(loggedOut||!event.isTrusted||document.hidden)return;
      const now=performance.now();
      if(now-lastReport<interval)return;
      lastReport=now;
      try{
        const res=await fetch('/api/v1/auths/sessions/activity',{
          method:'POST',credentials:'same-origin',cache:'no-store'
        });
        if(res.ok&&channel)channel.postMessage('activity');
      }catch{lastReport=now-interval+1000;}
    };
    for(const name of ['pointerdown','keydown','wheel','touchmove']){
      window.addEventListener(name,report,{capture:true,passive:true});
    }
  }catch{}
}

async function api(path,opts={},retried=false){
  if(loggedOut){const err=new Error(SESSION_EXPIRED_MSG);err.status=401;throw err;}
  const r=await fetch(PREFIX+path,{...opts,credentials:'same-origin',headers:{
    'Content-Type':'application/json','X-Prune-Client':'browser',...(opts.headers||{})}});
  if(r.status===401){
    if(!retried&&!loggedOut&&await renewBrowserSession())return api(path,opts,true);
    markLoggedOut();
    const err=new Error(SESSION_EXPIRED_MSG);err.status=401;throw err;
  }
  const data=await r.json().catch(()=>({}));
  if(!r.ok){
    const detail=typeof data.detail==='string'?data.detail:(data.detail!=null?JSON.stringify(data.detail):'');
    const fallback=r.status===403?'Not authorized: admin session required.':'HTTP '+r.status;
    const err=new Error(data.error||detail||fallback);err.status=r.status;throw err;
  }
  return data;
}

const msg=t=>{document.getElementById('msg').textContent=t||'';};
const fmt=n=>(n||0).toLocaleString();

let currentRunId=null;
function setBusy(b){
  document.getElementById('btnPreview').disabled=b||loggedOut;
  document.getElementById('btnExecute').disabled=b||loggedOut;
  const cancel=document.getElementById('btnCancel');
  cancel.style.display=b?'':'none';
  if(b){cancel.disabled=loggedOut;cancel.textContent='Cancel';}
  if(loggedOut){const ok=document.getElementById('confirmOk');if(ok)ok.disabled=true;}
}

async function doCancel(){
  if(!currentRunId)return;
  const cancel=document.getElementById('btnCancel');
  cancel.disabled=true;cancel.textContent='Cancelling…';
  try{await api('/api/runs/'+currentRunId+'/cancel',{method:'POST'});}
  catch(e){cancel.disabled=false;cancel.textContent='Cancel';msg('Cancel failed: '+e.message);}
}

// A preview is an unthrottled scan that often finishes inside a single
// animation frame (small DB / localhost): the whole POST -> scan -> first
// poll round-trip completes before the browser paints, so it coalesces the
// show and the subsequent hide and the bar never actually appears. Hold the
// bar for a minimum visible duration so it is always perceptible.
const PROG_MIN_MS=650;
let progShownAt=0,progHideTimer=null;
function showProgress(p,mode){
  const box=document.getElementById('prog');
  if(!p){
    // Defer hiding until the bar has been on screen long enough to paint.
    if(box.style.display==='block'){
      const remaining=PROG_MIN_MS-(Date.now()-progShownAt);
      clearTimeout(progHideTimer);
      if(remaining>0){progHideTimer=setTimeout(()=>{box.style.display='none';},remaining);return;}
    }
    box.style.display='none';return;
  }
  clearTimeout(progHideTimer);
  if(box.style.display!=='block'){progShownAt=Date.now();}
  box.style.display='block';
  const kind=mode==='preview'?'Preview':'Run';
  document.getElementById('progStage').textContent=
    kind+' · step '+(p.stages_done||1)+' · '+(p.stage||'working');
  const fill=document.getElementById('progFill');
  const count=document.getElementById('progCount');
  if(p.total){
    box.classList.remove('indet');
    const pct=Math.min(100,Math.round(100*(p.done||0)/p.total));
    fill.style.width=pct+'%';
    count.textContent=fmt(p.done)+' / '+fmt(p.total)+' ('+pct+'%)';
  }else{
    box.classList.add('indet');
    count.textContent=p.done?fmt(p.done)+' processed':'';
  }
}

const SUMMARY_KEYS={
  'Inactive users':'inactive_users','Old chats (age-based)':'old_chats','Orphaned chats':'orphaned_chats',
  'Orphaned chat messages':'orphaned_chat_messages','Orphaned automations':'orphaned_automations',
  'Orphaned automation runs':'orphaned_automation_runs','Old channel messages (age-based)':'old_channel_messages',
  'Orphaned channels':'orphaned_channels','Orphaned channel messages':'orphaned_channel_messages',
  'Orphaned file records':'orphaned_files','Orphaned upload files':'orphaned_uploads','Orphaned tools':'orphaned_tools',
  'Orphaned functions':'orphaned_functions','Orphaned prompts':'orphaned_prompts','Orphaned knowledge bases':'orphaned_knowledge_bases',
  'Old knowledge bases (age-based)':'old_knowledge_bases','Orphaned models':'orphaned_models','Orphaned notes':'orphaned_notes',
  'Orphaned skills':'orphaned_skills','Orphaned folders':'orphaned_folders','Memories in deleted folders':'folder_memories','Orphaned vector collections':'orphaned_vector_collections',
  'Orphaned KB metadata embeddings':'orphaned_kb_metadata','Files with stale knowledge base embeddings':'stale_kb_files','Orphaned memories':'orphaned_memories','Old audio cache files':'audio_cache_files'
};
let previewRunId=null;
function renderPreview(result,runId){
  previewRunId=runId;
  document.getElementById('previewCard').style.display='';
  let html='';
  for(const [group,items] of Object.entries(result.summary||{})){
    const rows=Object.entries(items).filter(([,v])=>v>0);
    if(!rows.length)continue;
    html+=`<div class="result-group"><table><tr><th colspan="2">${group}</th></tr>`+
      rows.map(([k,v])=>
        `<tr class="result-row"><td><button class="detail-toggle" data-category="${SUMMARY_KEYS[k]}" data-total="${v}" aria-expanded="false">${k}</button></td>`+
        `<td class="n"><button class="detail-toggle detail-icon" data-category="${SUMMARY_KEYS[k]}" data-total="${v}" aria-expanded="false" aria-label="Show details for ${k}">`+
        `<span class="count">${fmt(v)}</span> <span class="detail-chevron" aria-hidden="true">⌄</span></button></td></tr>`+
        `<tr class="detail-row" style="display:none"><td colspan="2"></td></tr>`
      ).join('')+'</table></div>';
  }
  html+=`<p class="total"><span>Total items</span><span>${fmt(result.total)}</span></p>`;
  if(!result.total)html='<p class="empty">Nothing to delete — database is clean for the selected options.</p>';
  const body=document.getElementById('previewBody');body.innerHTML=html;
  body.querySelectorAll('.detail-toggle').forEach(button=>button.onclick=()=>toggleDetails(button));
}

async function toggleDetails(button){
  const row=button.closest('tr').nextElementSibling;
  const controls=button.closest('tr').querySelectorAll('.detail-toggle');
  const chevron=button.closest('tr').querySelector('.detail-chevron');
  if(row.style.display!=='none'){row.style.display='none';controls.forEach(control=>control.setAttribute('aria-expanded','false'));chevron.classList.remove('open');return;}
  row.style.display='';
  controls.forEach(control=>control.setAttribute('aria-expanded','true'));
  chevron.classList.add('open');
  const cell=row.firstElementChild;cell.textContent='Loading…';
  await loadDetails(button,cell,1,50);
}

async function loadDetails(button,cell,page,pageSize){
  try{
    const data=await api('/api/runs/'+previewRunId+'/details?category='+encodeURIComponent(button.dataset.category)+'&page='+page+'&page_size='+pageSize);
    if(!data.available){cell.textContent='This backend reports this category as a count only.';return;}
    cell.textContent='';
    const controls=document.createElement('div');controls.className='detail-controls';
    const size=document.createElement('select');
    [50,100].forEach(value=>{const option=document.createElement('option');option.value=value;option.textContent=value+' per page';option.selected=value===pageSize;size.appendChild(option);});
    size.onchange=()=>loadDetails(button,cell,1,Number(size.value));controls.appendChild(size);
    const previous=document.createElement('button');previous.textContent='Previous';previous.disabled=page===1;previous.onclick=()=>loadDetails(button,cell,page-1,pageSize);controls.appendChild(previous);
    const next=document.createElement('button');next.textContent='Next';next.disabled=data.items.length<pageSize||page*pageSize>=Number(button.dataset.total);next.onclick=()=>loadDetails(button,cell,page+1,pageSize);controls.appendChild(next);
    const label=document.createElement('span');label.textContent='Page '+page;controls.appendChild(label);
    const exportButton=document.createElement('button');exportButton.className='detail-export';exportButton.textContent='Export JSON';exportButton.onclick=()=>exportDetails(button,exportButton);controls.appendChild(exportButton);
    cell.appendChild(controls);
    const list=document.createElement('ol');list.className='detail-list';
    for(const [index,item] of data.items.entries()){const entry=document.createElement('li');entry.textContent=((page-1)*pageSize+index+1)+'. '+Object.entries(item).map(([key,value])=>key+': '+value).join(' · ');list.appendChild(entry);}
    if(!data.items.length){const entry=document.createElement('li');entry.textContent='No matching items remain.';list.appendChild(entry);}
    cell.appendChild(list);
  }catch(error){cell.textContent='Could not load details: '+error.message;}
}

async function exportDetails(button,exportButton){
  const category=button.dataset.category;
  const total=Number(button.dataset.total);
  if(total>10000&&!confirm('Export will fetch '+total.toLocaleString()+' items in about '+Math.ceil(total/100).toLocaleString()+' requests and may take a while. Continue?'))return;
  const originalText=exportButton.textContent;
  exportButton.disabled=true;exportButton.textContent='Exporting…';
  try{
    const pageSize=100,items=[];
    for(let page=1;items.length<total;page++){
      const data=await api('/api/runs/'+previewRunId+'/details?category='+encodeURIComponent(category)+'&page='+page+'&page_size='+pageSize);
      if(!data.available)throw new Error('This category cannot be exported.');
      items.push(...data.items);
      if(data.items.length<pageSize)break;
    }
    const payload={
      category,
      preview_run_id:previewRunId,
      exported_at:new Date().toISOString(),
      item_count:items.length,
      items
    };
    const blob=new Blob([JSON.stringify(payload,null,2)],{type:'application/json'});
    const link=document.createElement('a');
    link.href=URL.createObjectURL(blob);
    link.download='prune-preview-'+category+'-'+previewRunId+'.json';
    document.body.appendChild(link);link.click();link.remove();URL.revokeObjectURL(link.href);
  }catch(error){alert('Export failed: '+error.message);}
  finally{exportButton.disabled=false;exportButton.textContent=originalText;}
}

async function pollRun(id){
  if(loggedOut)return;
  try{
    const r=await api('/api/runs/'+id);
    const isPreview=r.mode==='preview';
    showProgress(r.status==='running'?(r.progress||{}):null,r.mode);
    if(!isPreview){
      document.getElementById('runCard').style.display='';
      const runId=document.getElementById('runId');
      const isNewRun=runId.textContent!==id;
      runId.textContent=id;
      const b=document.getElementById('runStatus');
      b.textContent=r.status;b.className='badge '+(r.status==='done'?'ok':r.status);
      const pre=document.getElementById('runLog');
      const atBottom=isNewRun||pre.scrollHeight-pre.scrollTop-pre.clientHeight<=8;
      const logText=r.log.join('\\n');
      if(pre.textContent!==logText)pre.textContent=logText;
      if(atBottom)pre.scrollTop=pre.scrollHeight;
    }
    if(r.status==='running'){if(!loggedOut)setTimeout(()=>pollRun(id),1000);return;}
    setBusy(false);
    if(r.status==='cancelled'){
      msg(isPreview?'Preview cancelled.':'Run cancelled — anything already deleted was kept. Re-run to finish (safe, every write is idempotent).');
    }else if(isPreview){
      if(r.status==='done'&&r.result){msg('');renderPreview(r.result,id);}
      else msg('Preview failed: '+((r.result&&r.result.error)||'see server log.'));
    }else{
      msg(r.status==='done'?'Run finished.':'Run failed — see log.');
    }
  }catch(e){msg(e&&(e.status===401||e.status===403)?e.message:'Poll failed: '+e.message);showProgress(null);setBusy(false);}
}

async function startRun(path,startMsg){
  setBusy(true);msg(startMsg);
  // Show an indeterminate bar immediately. A preview is an unthrottled scan and
  // often finishes within the round-trip before the first poll can observe the
  // 'running' state, so relying on pollRun to reveal the bar means it never
  // appears at all. pollRun still takes over once the first poll returns.
  showProgress({},path.indexOf('preview')>=0?'preview':'manual');
  try{
    const data=await api(path,{method:'POST',body:JSON.stringify(form())});
    currentRunId=data.run_id;msg('');pollRun(data.run_id);
  }catch(e){msg(e.message);showProgress(null);setBusy(false);}
}

function doPreview(){
  document.getElementById('previewCard').style.display='none';
  startRun('/api/preview','Starting preview…');
}

function doExecute(){
  if(loggedOut)return;
  const modal=document.getElementById('confirmModal'),input=document.getElementById('confirmInput');
  const names=dangerousRows().map(row=>plainLabel(FIELDS[row.dataset.key]));
  const dangerBox=document.getElementById('confirmDanger');
  dangerBox.textContent=names.length?(names.length===1?'1 dangerous option is on: ':names.length+' dangerous options are on: ')+names.join(', ')+'.':'';
  dangerBox.classList.toggle('on',names.length>0);
  input.value='';document.getElementById('confirmOk').disabled=true;
  modal.hidden=false;input.focus();
}
function closeConfirm(){document.getElementById('confirmModal').hidden=true;document.getElementById('btnExecute').focus();}
function confirmExecute(){
  if(loggedOut||document.getElementById('confirmInput').value!=='DELETE')return;
  closeConfirm();
  startRun('/api/execute','Starting run…');
}
function bindConfirm(){
  const input=document.getElementById('confirmInput');
  input.addEventListener('input',()=>{document.getElementById('confirmOk').disabled=loggedOut||input.value!=='DELETE';});
  input.addEventListener('keydown',event=>{if(event.key==='Enter')confirmExecute();});
  document.getElementById('confirmOk').onclick=confirmExecute;
  document.getElementById('confirmCancel').onclick=closeConfirm;
  const modal=document.getElementById('confirmModal');
  modal.addEventListener('click',event=>{if(event.target===modal)closeConfirm();});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!modal.hidden)closeConfirm();});
}

function renderMeta(status){
  const chips=['v'+status.version,'Vector DB: '+(status.vector_db||'none'),'Storage: '+status.storage_provider];
  const meta=document.getElementById('meta');meta.textContent='';
  for(const text of chips){const chip=document.createElement('span');chip.className='chip';chip.textContent=text;meta.appendChild(chip);}
}

async function initStatus(){
  if(loggedOut)return;
  try{
    const s=await api('/api/status');
    renderMeta(s);
    if(s.running&&s.current){msg('A prune run is already in progress.');currentRunId=s.current.id;setBusy(true);pollRun(s.current.id);}
    else if(s.running){
      document.getElementById('status').textContent='An automatic prune pass is currently running.';
      showProgress(s.progress||{},s.progress&&s.progress.mode);
      if(!loggedOut)setTimeout(initStatus,2000);
    }else{
      document.getElementById('status').textContent='';
      showProgress(null);
    }
  }catch(e){msg(e&&e.message?e.message:String(e));}
}

build();
loadConfig();
bindTips();
bindConfirm();
document.getElementById('btnReset').onclick=resetConfig;
document.getElementById('btnSave').onclick=saveConfig;
document.getElementById('btnPreview').onclick=doPreview;
document.getElementById('btnExecute').onclick=doExecute;
document.getElementById('btnCancel').onclick=doCancel;
document.getElementById('dangerSummary').onclick=scrollToFirstDanger;
initActivityReporting();
initStatus();
</script>
</body>
</html>"""
