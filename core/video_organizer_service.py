# -*- coding: utf-8 -*-
"""
Unified AI Video Organizer Service Layer v2.0
Refactored into a UI-agnostic service layer.
"""

import os
import json
import sqlite3
import cv2
import base64
import shutil
import re
import time
import threading
import csv
import hashlib
import copy
import logging
from core.diagnostic_logging import traced, trace_item, event, register_private_path, register_settings, get_runtime, contextual, in_context
import sys
import numpy as np
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Optional, Set, Union, Any, Callable
from core.ai_gateway import AiRequestGateway
from core.analysis_result import InvalidAnalysisResult, validate_analysis_result, ensure_rename_analysis
from core.watch_config import DEFAULTS as WATCH_DEFAULTS
from core.analysis_recovery import (RecoveryContext, RecoveryDeferred, RecoveryScheduler, RecoveryStore, effective_policy, STATE_LABELS, route_fingerprint)
from core.background_process import hidden_process_options, quiet_ffmpeg_probe
from core.storage_backup import (
    STORAGE_IO_LOCK,
    StorageBackupError,
    StorageBackupManager,
    write_json_atomic,
)
from core.startup_upgrade import (
    StartupUpgradeCoordinator,
    StartupUpgradeError,
    UpgradeStatus,
)
from core.data_directory import (
    DataDirectoryError,
    DataDirectoryManager,
    DataDirectoryInspection,
    DataDirectoryState,
    DataPaths,
    LegacyLayoutDetected,
)
from core.video_catalog import VideoCatalog, VideoQuery, configure_catalog_connection
from core.physical_migration import (
    build_physical_migration_plan,
    _is_within_root,
    _safe_category_name,
)

# 资源路径处理函数
def get_resource_path(relative_path):
    """ 获取资源的绝对路径，兼容 PyInstaller 打包后的环境 """
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath("."), relative_path)

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger("VideoOrganizer")

# 场景检测只在实际抽帧时加载，启动无需探测FFmpeg。
from functools import lru_cache

@lru_cache(maxsize=1)
def _scene_detection_components():
    try:
        with quiet_ffmpeg_probe():
            from scenedetect import ContentDetector, SceneManager, open_video
        return ContentDetector, SceneManager, open_video
    except ImportError:
        return None

try:
    import imagehash
    from PIL import Image
    HAS_IMAGEHASH = True
except ImportError:
    HAS_IMAGEHASH = False

# ================= 配置区域 (Configuration) =================

# 项目根目录（core/ 的上一级），避免 settings 依赖进程 cwd
_CORE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_CORE_DIR)


def _service_data_manager() -> DataDirectoryManager:
    if getattr(sys, "frozen", False):
        application_directory = os.path.dirname(os.path.abspath(sys.executable))
    else:
        application_directory = _PROJECT_ROOT
    return DataDirectoryManager(application_directory=application_directory)


def get_settings_file_path() -> str:
    """兼容入口：返回当前活动数据目录中的设置文件。"""
    return get_data_paths().settings


def get_tag_config_file_path() -> str:
    """兼容入口：返回当前活动数据目录中的标签配置文件。"""
    return get_data_paths().tag_config


def get_data_paths() -> DataPaths:
    """按程序位置解析当前管理数据目录，不依赖进程工作目录。"""
    manager = _service_data_manager()
    inspection = manager.inspect()
    if inspection.state is DataDirectoryState.LEGACY:
        raise LegacyLayoutDetected(inspection)
    return manager.resolve_active_paths(allow_legacy=False)


def get_application_directory() -> str:
    return _service_data_manager().application_directory


def _legacy_settings_path() -> str:
    return os.path.join(_PROJECT_ROOT, "settings.json")


def _legacy_tag_config_path() -> str:
    return os.path.join(_PROJECT_ROOT, "tag_config.json")


_INITIAL_DATA_PATHS = _service_data_manager().default_paths()
SETTINGS_FILE = _INITIAL_DATA_PATHS.settings
RESULTS_FILE_JSON = _INITIAL_DATA_PATHS.results_json
RESULTS_FILE_CSV = _INITIAL_DATA_PATHS.results_csv
BACKUP_DIR = _INITIAL_DATA_PATHS.backups
THUMBNAILS_DIR = _INITIAL_DATA_PATHS.thumbnails
DB_FILE = _INITIAL_DATA_PATHS.database
ENV_FILE = get_resource_path(".env")
DICTIONARY_FILE = os.path.join(_PROJECT_ROOT, "词.txt")
TAG_CONFIG_FILE = _INITIAL_DATA_PATHS.tag_config


def _uses_initial_path(current: str, initial: str) -> bool:
    return os.path.normcase(os.path.abspath(current)) == os.path.normcase(os.path.abspath(initial))


def get_active_tag_config_file_path() -> str:
    if _uses_initial_path(TAG_CONFIG_FILE, _INITIAL_DATA_PATHS.tag_config):
        return get_data_paths().tag_config
    return TAG_CONFIG_FILE


def get_active_backup_dir() -> str:
    if _uses_initial_path(BACKUP_DIR, _INITIAL_DATA_PATHS.backups):
        return get_data_paths().backups
    return BACKUP_DIR


def get_data_directory_inspection():
    return _service_data_manager().inspect()


def migrate_data_directory(target_root: str) -> DataPaths:
    return _service_data_manager().migrate_active(target_root)


def get_active_results_json_path() -> str:
    if _uses_initial_path(RESULTS_FILE_JSON, _INITIAL_DATA_PATHS.results_json):
        return get_data_paths().results_json
    return RESULTS_FILE_JSON


def get_active_results_csv_path() -> str:
    if _uses_initial_path(RESULTS_FILE_CSV, _INITIAL_DATA_PATHS.results_csv):
        return get_data_paths().results_csv
    return RESULTS_FILE_CSV


def get_active_thumbnails_dir() -> str:
    if _uses_initial_path(THUMBNAILS_DIR, _INITIAL_DATA_PATHS.thumbnails):
        return get_data_paths().thumbnails
    return THUMBNAILS_DIR


# 这些引用用于识别测试/嵌入式调用方显式注入的路径。默认应用路径仍必须
# 经过 get_data_paths()，从而保留旧布局门禁。
_DEFAULT_SETTINGS_PATH_RESOLVER = get_settings_file_path
_DEFAULT_TAG_CONFIG_PATH_RESOLVER = get_active_tag_config_file_path
_DEFAULT_BACKUP_PATH_RESOLVER = get_active_backup_dir


def _resolve_storage_paths(
    *,
    db_path: Optional[str] = None,
    results_json: Optional[str] = None,
    results_csv: Optional[str] = None,
) -> tuple[DataPaths, str, str, str]:
    """解析服务实例使用的管理数据路径。

    未显式传入路径时走默认应用路径，旧布局仍会被严格阻止。只要调用方
    显式提供任一存储路径，就把该调用视为临时/嵌入式服务路径，以数据库
    （或结果文件）所在目录作为管理数据根，不触发项目根旧布局门禁。
    """
    if db_path is None and results_json is None and results_csv is None:
        paths = get_data_paths()
        return paths, paths.settings, paths.tag_config, paths.backups

    anchor = db_path or results_json or results_csv
    assert anchor is not None
    custom_root = os.path.dirname(os.path.abspath(os.fspath(anchor)))
    paths = DataPaths.from_root(custom_root)

    # 保留既有测试/嵌入式调用的显式注入点；未注入时使用自定义根目录。
    settings_path = paths.settings
    if get_settings_file_path is not _DEFAULT_SETTINGS_PATH_RESOLVER:
        try:
            settings_path = os.path.abspath(get_settings_file_path())
        except Exception:
            settings_path = paths.settings

    tag_config_path = paths.tag_config
    if get_active_tag_config_file_path is not _DEFAULT_TAG_CONFIG_PATH_RESOLVER:
        try:
            tag_config_path = os.path.abspath(get_active_tag_config_file_path())
        except Exception:
            tag_config_path = paths.tag_config
    elif not _uses_initial_path(TAG_CONFIG_FILE, _INITIAL_DATA_PATHS.tag_config):
        tag_config_path = os.path.abspath(TAG_CONFIG_FILE)

    backup_dir = paths.backups
    if get_active_backup_dir is not _DEFAULT_BACKUP_PATH_RESOLVER:
        try:
            backup_dir = os.path.abspath(get_active_backup_dir())
        except Exception:
            backup_dir = paths.backups
    elif not _uses_initial_path(BACKUP_DIR, _INITIAL_DATA_PATHS.backups):
        backup_dir = os.path.abspath(BACKUP_DIR)

    return paths, settings_path, tag_config_path, backup_dir


DEFAULT_SETTINGS = {
    "api": {
        "key": "",
        "base_url": "https://vqnypowwewrv.ap-northeast-1.clawcloudrun.com/v1",
        "model_personalization": {
            "video_classification": "gemini-2.0-flash",
            "tag_generation": "gemini-2.0-flash",
            "content_description": "gemini-2.0-flash",
        }
    },
    # 模型供应商档案列表 + 当前 id；空列表在 load 时从旧 api 迁为「默认」
    "model_providers": [],
    "current_provider_id": "",
    # 任务模型路由（ADR-0006）：六槽 provider_id + model；空 provider 回退当前供应商
    "task_model_routing": {},
    "tag_ai_prompts": {},

    "prompts": {
        "video_classification": "你是一个视频分类专家，请根据视频帧内容将其归入最合适的分类。返回 JSON 格式，包含 category 字段。",
        "tag_generation": "请为以下视频生成5个准确的中文标签，涵盖氛围、主体、场景、动作和核心对象。返回 JSON 格式，包含 tags 列表。",
        "content_description": "请详细描述视频画面中的元素、动作和氛围，生成一段50字以内的中文摘要。返回 JSON 格式，包含 summary 字段。"
    },
    "ui_preferences": {
        "font_size": 14,
        "thumbnail_size": [160, 90],
        "theme": "dark",
        "default_view": "list",
        "sidebar_width": 220,
        "detail_panel_expanded": True,
        "remember_work_scope": False,
        "last_work_scope": [],
    },
    "processing": {
        # 分析管线并发：可较高（等 AI）；真正抽帧由 extract_parallel 限制
        "max_workers": 16,
        # 入库扫盘缩略图并发
        "extract_workers": 8,
        # 同时进行 OpenCV 抽帧的上限（过大必卡死整机 GUI）
        "extract_parallel": 4,
        "max_frames": 10,
        "target_size": 512,
        "jpeg_quality": 80,
        "enable_scene_detection": True,
        "enable_audio_transcription": False,
        "enable_metadata_injection": False,
        # 分析成功后是否自动写 XMP 侧车（默认关，避免分析阶段静默改盘）
        "auto_sync_xmp_after_analysis": False,
        "media_watch": {**WATCH_DEFAULTS, 'directories': []},
        # 分析任务重试（ADR-0005）
        "analysis_retry": {
            "call_extra_attempts": 2,
            "item_max_attempts": 2,
            "batch_rerun_enabled": True,
            "batch_rerun_max_rounds": 1,
        },
    },
    "rename_pattern": "{category}-{tags}-{summary}-{original_name}",
    "categories": [
        "Aroll", "Broll", "工作", "学习", "生活", "美食", "科技", "人文", 
        "艺术", "运动", "动物", "自然", "城市", "平静", "悲伤", "喜悦", 
        "治愈", "震撼", "唯美", "人物", "风景", "静物", "Vlog"
    ],
    "tag_dimensions": {
        "Mood": ["唯美", "治愈", "悲伤", "喜悦", "科技感", "艺术感", "宁静", "紧张", "庄重"],
        "Subject": ["男性", "女性", "儿童", "老人", "情侣", "家庭", "团队", "手部特写", "剪影", "无人"],
        "Location": ["城市", "自然", "居家", "办公", "学校", "健身房", "公共场所", "抽象背景", "监狱"],
        "Action": ["工作", "学习", "运动", "交流", "生活", "饮食", "数码互动", "思考", "展示"],
        "KeyObjects": ["大脑", "金钱", "时间", "数据", "交通工具", "乐器", "医疗", "食物"]
    }
}

class DatabaseManager:
    """管理 SQLite 数据库，支持视频元数据、标签库、设置、缓存和历史记录"""
    
    def __init__(self, db_path: str = DB_FILE, *, backup_before_upgrade: bool = True):
        self.db_path = db_path
        self.lock = threading.RLock()
        self._connection_local = threading.local()
        if os.path.exists(self.db_path):
            # 现有文件必须先通过只读完整性/版本检查；不能让
            # CREATE TABLE 或 ALTER TABLE 把损坏库伪装成新库。
            from core.startup_upgrade import inspect_database_file
            inspection = inspect_database_file(self.db_path)
            if inspection.version < 5 and backup_before_upgrade:
                # 独立DatabaseManager调用也必须先留一致性快照，不能绕过备份。
                backup_path = self.db_path + ".pre-recovery-" + datetime.now().strftime("%Y%m%d%H%M%S%f") + ".sqlite"
                with sqlite3.connect(self.db_path) as source, sqlite3.connect(backup_path) as target:
                    source.backup(target)
        self._init_db()

    def _get_connection(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        configure_catalog_connection(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _managed_connection(self):
        """让 SQLite 连接在事务上下文退出时明确关闭（Windows 也可安全搬迁/回滚）。"""
        existing = getattr(self._connection_local, 'connection', None)
        if existing is not None:
            with existing:
                yield existing
            return
        conn = self._get_connection()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def reuse_connection(self):
        """批量文件操作复用本线程连接；仍保持每条操作独立提交与补偿。"""
        if getattr(self._connection_local, 'connection', None) is not None:
            yield
            return
        conn = self._get_connection()
        self._connection_local.connection = conn
        try:
            yield
        finally:
            self._connection_local.connection = None
            conn.close()

    def _init_db(self):
        logger.debug(f"正在初始化数据库: {self.db_path}")
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                previous_version = cursor.execute("PRAGMA user_version").fetchone()[0]
                cursor.execute("BEGIN IMMEDIATE")
                
                # 创建视频表
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS videos (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        path TEXT UNIQUE,
                        filename TEXT,
                        file_hash TEXT,
                        phash TEXT,
                        category TEXT,
                        summary TEXT,
                        tags TEXT,
                        transcription TEXT,
                        status TEXT,
                        thumbnail TEXT,
                        manual_override INTEGER DEFAULT 0,
                        metadata_injected INTEGER DEFAULT 0,
                        raw_metadata TEXT,
                        emotion TEXT,
                        composition TEXT,
                        rating INTEGER DEFAULT 0,
                        quality_score FLOAT,
                        is_proxy_needed INTEGER DEFAULT 0,
                        proxy_path TEXT,
                        face_clusters TEXT,
                        vector_id TEXT,
                        tag_groups TEXT,
                        tag_weights TEXT,
                        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)

                # 升级视频表 (V4.0/V5.0/V6.0 增量字段)
                columns = [
                    ("is_missing", "INTEGER NOT NULL DEFAULT 0"),
                    ("emotion", "TEXT"),
                    ("composition", "TEXT"),
                    ("rating", "INTEGER DEFAULT 0"),
                    ("quality_score", "FLOAT"),
                    ("is_proxy_needed", "INTEGER DEFAULT 0"),
                    ("proxy_path", "TEXT"),
                    ("face_clusters", "TEXT"),
                    ("vector_id", "TEXT"),
                    ("tag_groups", "TEXT"),
                    ("tag_weights", "TEXT")
                ]
                for col_name, col_type in columns:
                    try:
                        cursor.execute(f"ALTER TABLE videos ADD COLUMN {col_name} {col_type}")
                    except sqlite3.OperationalError:
                        pass # 字段已存在

                # 创建 API 响应缓存表
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS api_cache (
                        cache_key TEXT PRIMARY KEY,
                        response TEXT,
                        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)

                # 创建重命名历史表
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS rename_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT,
                        old_path TEXT,
                        new_path TEXT,
                        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                
                # 标签库
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS tags_library (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        dimension TEXT,
                        tag_name TEXT,
                        parent_id INTEGER,
                        color TEXT,
                        usage_count INTEGER DEFAULT 0,
                        is_learned INTEGER DEFAULT 0,
                        UNIQUE(dimension, tag_name)
                    )
                """)

                # 升级标签库表 (V5.0/V6.0 增量字段)
                v5_tag_columns = [
                    ("parent_id", "INTEGER"),
                    ("color", "TEXT"),
                    ("usage_count", "INTEGER DEFAULT 0"),
                    ("is_person", "INTEGER DEFAULT 0"),
                    ("name_en", "TEXT"),
                    ("icon", "TEXT")
                ]
                for col_name, col_type in v5_tag_columns:
                    try:
                        cursor.execute(f"ALTER TABLE tags_library ADD COLUMN {col_name} {col_type}")
                    except sqlite3.OperationalError:
                        pass # 字段已存在

                # 标签关联表 (V4.0)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS tag_associations (
                        tag_a TEXT,
                        tag_b TEXT,
                        weight FLOAT,
                        source TEXT,
                        UNIQUE(tag_a, tag_b)
                    )
                """)

                # 同义词映射表 (V6.0)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS synonyms (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        standard_tag TEXT,
                        alias TEXT UNIQUE
                    )
                """)

                # 待审词（封闭组库外词，ADR-0004）
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS pending_tags (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        raw_text TEXT NOT NULL,
                        group_id TEXT,
                        status TEXT DEFAULT 'pending',
                        source_path TEXT,
                        created_at TEXT,
                        UNIQUE(raw_text, group_id, status)
                    )
                """)

                # 物理迁移日志表 (V4.0)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS migration_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        old_path TEXT,
                        new_path TEXT,
                        reason TEXT,
                        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS storage_metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                """)
                # List pages must be able to order and narrow large libraries
                # without scanning an unindexed timestamp column.
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_timestamp_id ON videos(timestamp DESC, id DESC)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_status_timestamp ON videos(status, timestamp DESC, id DESC)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_category_timestamp ON videos(category, timestamp DESC, id DESC)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_path ON videos(path)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_file_hash ON videos(file_hash)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_missing_hash ON videos(is_missing, file_hash)")
                # user_version is a SQLite primitive, so startup can reject a
                # newer database before DatabaseManager attempts any writes.
                from core.analysis_recovery import install_schema, backfill_legacy
                install_schema(conn)
                if previous_version < 2:
                    backfill_legacy(conn)
                from core.analysis_failures import install_schema as install_failures, backfill as backfill_failures
                install_failures(conn)
                # 既有版本即使已经是2，也可能只有普通失败文本，首次启用失败中心时补建索引。
                backfill_failures(conn)
                from core.media_registry import install_schema as install_media_schema
                install_media_schema(conn)
                cursor.execute("PRAGMA user_version = 5")
                if previous_version < 5:
                    if cursor.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise RuntimeError("升级后的数据库完整性检查失败，已回滚事务")
                conn.commit()

    def execute_query(self, query: str, params: tuple = ()) -> List[Dict]:
        event('database.query', statement=str(query).split()[0], parameter_count=len(params or ()))
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, params)
                rows = cursor.fetchall()
                return [dict(row) for row in rows]

    def execute_non_query(self, query: str, params: tuple = ()):
        event('database.write', statement=str(query).split()[0], parameter_count=len(params or ()))
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, params)
                conn.commit()

    def set_storage_metadata(self, key: str, value: Dict[str, Any]) -> None:
        """保存启动升级等管理协议的完成记录。"""
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True)
        self.execute_non_query(
            "INSERT INTO storage_metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, payload),
        )

    def get_storage_metadata(self, key: str) -> Optional[Dict[str, Any]]:
        rows = self.execute_query(
            "SELECT value FROM storage_metadata WHERE key = ?", (key,)
        )
        if not rows:
            return None
        try:
            value = json.loads(rows[0]["value"])
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _video_upsert_params(self, video_data: Dict) -> tuple:
        tags = video_data.get("tags", [])
        tags_str = json.dumps(tags, ensure_ascii=False) if isinstance(tags, list) else tags
        metadata = video_data.get("raw_metadata", {})
        metadata_str = json.dumps(metadata, ensure_ascii=False) if isinstance(metadata, dict) else metadata
        tag_groups = video_data.get("tag_groups", {})
        tag_groups_str = json.dumps(tag_groups, ensure_ascii=False) if isinstance(tag_groups, dict) else tag_groups
        return (
            video_data.get("path"),
            video_data.get("filename"),
            video_data.get("file_hash"),
            video_data.get("phash"),
            video_data.get("category"),
            video_data.get("summary"),
            tags_str,
            video_data.get("transcription"),
            video_data.get("status"),
            self._thumbnail_storage_reference(
                video_data.get("thumbnail_path") or video_data.get("thumbnail")
            ),
            1 if video_data.get("manual_override") else 0,
            1 if video_data.get("metadata_injected") else 0,
            metadata_str,
            None,
            None,
            0,
            None,
            0,
            video_data.get("proxy_path"),
            json.dumps(video_data.get("face_clusters", []), ensure_ascii=False),
            video_data.get("vector_id"),
            tag_groups_str,
            json.dumps({}, ensure_ascii=False),
        )

    def upsert_videos_batch(self, video_data: List[Dict]) -> int:
        """在单个受控事务中写入一批视频，失败时整批回滚。"""
        records = [row for row in (video_data or []) if isinstance(row, dict)]
        if not records:
            return 0
        query = """
            INSERT INTO videos (
                id, path, filename, file_hash, phash, category, summary, tags,
                transcription, status, thumbnail, manual_override, metadata_injected,
                raw_metadata, emotion, composition, rating, quality_score,
                is_proxy_needed, proxy_path, face_clusters, vector_id, tag_groups, tag_weights
            )
            VALUES ((SELECT id FROM videos WHERE path = ?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                filename=excluded.filename, file_hash=excluded.file_hash,
                phash=excluded.phash, category=excluded.category,
                summary=excluded.summary, tags=excluded.tags,
                transcription=excluded.transcription, status=excluded.status,
                thumbnail=excluded.thumbnail, manual_override=excluded.manual_override,
                metadata_injected=excluded.metadata_injected, raw_metadata=excluded.raw_metadata,
                emotion=excluded.emotion, composition=excluded.composition,
                rating=excluded.rating, quality_score=excluded.quality_score,
                is_proxy_needed=excluded.is_proxy_needed, proxy_path=excluded.proxy_path,
                face_clusters=excluded.face_clusters, vector_id=excluded.vector_id,
                tag_groups=excluded.tag_groups, tag_weights=excluded.tag_weights
        """
        with self.lock:
            conn = self._get_connection()
            try:
                # 显式复用原ID，避免SQLite在冲突更新时仍消耗AUTOINCREMENT编号。
                conn.executemany(query, [(row.get("path"),) + self._video_upsert_params(row) for row in records])
                conn.commit()
            finally:
                conn.close()
        return len(records)

    def upsert_video(self, video_data: Dict):
        # 已删字段硬清：写入空值，避免旧数据残留被读出
        query = """
            INSERT INTO videos (
                id, path, filename, file_hash, phash, category, summary, tags,
                transcription, status, thumbnail, manual_override, metadata_injected,
                raw_metadata, emotion, composition, rating, quality_score,
                is_proxy_needed, proxy_path, face_clusters, vector_id, tag_groups, tag_weights
            )
            VALUES ((SELECT id FROM videos WHERE path = ?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                filename=excluded.filename,
                file_hash=excluded.file_hash,
                phash=excluded.phash,
                category=excluded.category,
                summary=excluded.summary,
                tags=excluded.tags,
                transcription=excluded.transcription,
                status=excluded.status,
                thumbnail=excluded.thumbnail,
                manual_override=excluded.manual_override,
                metadata_injected=excluded.metadata_injected,
                raw_metadata=excluded.raw_metadata,
                emotion=excluded.emotion,
                composition=excluded.composition,
                rating=excluded.rating,
                quality_score=excluded.quality_score,
                is_proxy_needed=excluded.is_proxy_needed,
                proxy_path=excluded.proxy_path,
                face_clusters=excluded.face_clusters,
                vector_id=excluded.vector_id,
                tag_groups=excluded.tag_groups,
                tag_weights=excluded.tag_weights
        """
        with self.lock, self._managed_connection() as conn:
            conn.execute(query, (video_data.get("path"),) + self._video_upsert_params(video_data))
            if video_data.get("_analysis_side_effects"):
                conn.executemany("UPDATE tags_library SET usage_count=usage_count+1 WHERE tag_name=?",
                                 [(tag,) for tag in video_data.get("tags", [])])
                pending = (video_data.get("raw_metadata") or {}).get("_pending_tags", [])
                conn.executemany("INSERT OR IGNORE INTO pending_tags(raw_text,group_id,status,source_path,created_at) VALUES (?,?,?,?,?)",
                                 [(item["raw_text"], item.get("group_id") or "", "pending", video_data["path"], datetime.now().isoformat())
                                  for item in pending if isinstance(item, dict) and item.get("raw_text")])
            recovery_round = video_data.get("_recovery_round")
            if recovery_round:
                conn.execute("UPDATE video_recovery SET state='recovered',updated_at=?,detail=? WHERE video_id=(SELECT id FROM videos WHERE path=?) AND round_id=?",
                             (datetime.now().isoformat(), json.dumps(video_data.get("_recovery_detail", {}), ensure_ascii=False), video_data["path"], recovery_round))
                conn.execute("UPDATE video_recovery_rounds SET ended_at=? WHERE id=?", (datetime.now().isoformat(), recovery_round))
            elif video_data.get("status") == "analyzed":
                previous = conn.execute("SELECT detail,round_id FROM video_recovery WHERE video_id=(SELECT id FROM videos WHERE path=?)", (video_data["path"],)).fetchone()
                if previous:
                    detail = json.loads(previous["detail"])
                    detail["successful_route"] = video_data.get("_successful_route", {})
                    conn.execute("UPDATE video_recovery SET state='recovered',updated_at=?,detail=? WHERE video_id=(SELECT id FROM videos WHERE path=?)",
                                 (datetime.now().isoformat(), json.dumps(detail, ensure_ascii=False), video_data["path"]))
                    conn.execute("UPDATE video_recovery_rounds SET ended_at=? WHERE id=?", (datetime.now().isoformat(), previous["round_id"]))

    def update_video_path(self, old_path: str, new_path: str, status: Optional[str] = None) -> None:
        """原地更新素材路径，避免路径变化被当成新素材再次入库。"""
        assignments = ["path = ?", "filename = ?", "is_missing = 0"]
        params = [new_path, os.path.basename(new_path)]
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        params.append(old_path)
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"UPDATE videos SET {', '.join(assignments)} WHERE path = ?",
                    tuple(params),
                )
                if cursor.rowcount != 1:
                    raise ValueError("素材库源路径记录已不存在，无法更新路径")
                conn.execute('UPDATE media_watch_items SET path=? WHERE video_id=(SELECT id FROM videos WHERE path=?)', (new_path, new_path))
                conn.commit()

    def reconcile_monitored_paths(self, root: str, present_paths: List[str], *, recursive: bool = True,
                                  excluded_roots: Optional[List[str]] = None, path_filter=None) -> bool:
        """仅对一次完整扫描覆盖的目录更新素材可用状态，并返回是否有变更。"""
        present = {self._normalized_lookup_path(path) for path in present_paths}
        root_key = self._normalized_lookup_path(root).rstrip("/")
        escaped_root = root_key.replace("%", "\\%").replace("_", "\\_")
        rows = self.execute_query(
            "SELECT path,is_missing FROM videos WHERE "
            "catalog_path_key(path)=? OR catalog_path_key(path) LIKE ? ESCAPE '\\'",
            (root_key, escaped_root + "/%"),
        )
        exclusions = [self._normalized_lookup_path(path).rstrip("/") for path in excluded_roots or []]
        updates = []
        for row in rows:
            path = row.get("path") or ""
            key = self._normalized_lookup_path(path)
            relative = key[len(root_key):].lstrip("/")
            if not recursive and "/" in relative:
                continue
            if any(key == excluded or key.startswith(excluded + "/") for excluded in exclusions):
                continue
            # 被过滤规则排除的素材不属于本次扫描的可用性核对范围。
            if path_filter is not None and not path_filter(path):
                continue
            missing = 0 if key in present else 1
            if missing != int(row.get("is_missing") or 0):
                updates.append((missing, path, 1 - missing))
        if updates:
            with self.lock, self._managed_connection() as conn:
                conn.executemany("UPDATE videos SET is_missing=? WHERE path=? AND is_missing=?", updates)
            return True
        return False

    def monitored_status_counts(self, root: str) -> Dict[str, int]:
        root_key = self._normalized_lookup_path(root).rstrip("/")
        escaped_root = root_key.replace("%", "\\%").replace("_", "\\_")
        rows = self.execute_query(
            "SELECT status,is_missing,COUNT(*) AS count FROM videos WHERE "
            "catalog_path_key(path)=? OR catalog_path_key(path) LIKE ? ESCAPE '\\' "
            "GROUP BY status,is_missing",
            (root_key, escaped_root + "/%"),
        )
        result = {"待处理": 0, "分析中": 0, "成功": 0, "失败": 0, "缺失": 0}
        for row in rows:
            if row.get("is_missing"):
                result["缺失"] += row["count"]
            elif row.get("status") == "pending":
                result["待处理"] += row["count"]
            elif row.get("status") == "processing":
                result["分析中"] += row["count"]
            elif row.get("status") == "failed":
                result["失败"] += row["count"]
            else:
                result["成功"] += row["count"]
        return result

    def find_missing_videos_by_hash(self, file_hash: str) -> List[Dict]:
        if not file_hash:
            return []
        rows = self.execute_query(
            "SELECT * FROM videos WHERE file_hash=? AND is_missing=1", (file_hash,)
        )
        return [self._row_to_video_dict(row) for row in rows]

    def is_path_cataloged(self, path: str) -> bool:
        normalized = self._normalized_lookup_path(path)
        return bool(self.execute_query("SELECT 1 FROM videos WHERE path=? LIMIT 1", (path,)) or
                    self.execute_query("SELECT 1 FROM videos WHERE catalog_path_key(path)=? LIMIT 1", (normalized,)))

    def set_video_missing(self, path: str, missing: bool) -> bool:
        """按规范化路径更新素材缺失状态，返回是否命中记录。"""
        normalized = self._normalized_lookup_path(path)
        with self.lock, self._managed_connection() as conn:
            cursor = conn.cursor()
            target = int(missing)
            cursor.execute(
                "UPDATE videos SET is_missing=? WHERE path=? AND is_missing<>?",
                (target, path, target),
            )
            if cursor.rowcount == 0:
                cursor.execute(
                    "UPDATE videos SET is_missing=? WHERE "
                    "catalog_path_key(path)=? AND is_missing<>?",
                    (target, normalized, target),
                )
            changed = cursor.rowcount > 0
            conn.commit()
            return changed

    def delete_video(self, path: str):
        self.execute_non_query("DELETE FROM videos WHERE path = ?", (path,))

    def move_video_record(self, old_path: str, new_path: str, reason: str) -> None:
        """事务性更新素材路径并记录物理迁移历史。"""
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE videos SET path = ?, filename = ? WHERE path = ?",
                    (new_path, os.path.basename(new_path), old_path),
                )
                if cursor.rowcount != 1:
                    raise ValueError("素材库记录已不存在，无法安全更新迁移路径")
                cursor.execute(
                    "INSERT INTO migration_history (old_path, new_path, reason) VALUES (?, ?, ?)",
                    (old_path, new_path, reason),
                )
                conn.commit()

    def restore_video_record_move(self, old_path: str, new_path: str) -> None:
        """撤销尚未完成文件删除的单条路径更新，并删除对应迁移历史。"""
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE videos SET path = ?, filename = ? WHERE path = ?",
                    (old_path, os.path.basename(old_path), new_path),
                )
                if cursor.rowcount != 1:
                    raise ValueError("素材库目标记录已不存在，无法恢复源路径")
                cursor.execute(
                    "DELETE FROM migration_history WHERE old_path = ? AND new_path = ? "
                    "AND id = (SELECT MAX(id) FROM migration_history WHERE old_path = ? AND new_path = ?)",
                    (old_path, new_path, old_path, new_path),
                )
                conn.commit()

    def _thumbnail_storage_reference(self, reference: Optional[str]) -> Optional[str]:
        """将数据目录内缩略图保存为相对数据根的引用。"""
        if not reference:
            return reference
        raw_reference = os.fspath(reference)
        data_root = os.path.dirname(os.path.abspath(self.db_path))
        thumbnail_root = os.path.realpath(
            os.path.join(data_root, ".thumbnails")
        )
        candidate = (
            raw_reference
            if os.path.isabs(raw_reference)
            else os.path.join(data_root, raw_reference)
        )
        candidate_real = os.path.realpath(candidate)
        try:
            inside_thumbnail_root = os.path.normcase(
                os.path.commonpath((thumbnail_root, candidate_real))
            ) == os.path.normcase(thumbnail_root)
        except ValueError:
            inside_thumbnail_root = False
        if not inside_thumbnail_root:
            return raw_reference
        relative = os.path.relpath(candidate_real, data_root)
        return relative.replace(os.sep, "/")

    def _resolve_thumbnail_reference(self, reference: Optional[str]) -> Optional[str]:
        if not reference:
            return reference
        if os.path.isabs(str(reference)):
            return str(reference)
        return os.path.abspath(os.path.join(os.path.dirname(self.db_path), str(reference)))

    def get_video_by_path(self, path: str) -> Optional[Dict]:
        """按路径取单条视频记录；不存在则返回 None。"""
        normalized = self._normalized_lookup_path(path)
        rows = self.execute_query("SELECT * FROM videos WHERE path=? LIMIT 1", (path,)) or self.execute_query(
            "SELECT * FROM videos WHERE catalog_path_key(path)=? LIMIT 1", (normalized,))
        if not rows:
            return None
        return self._row_to_video_dict(rows[0])

    @staticmethod
    def _normalized_lookup_path(path: str) -> str:
        absolute = os.path.normcase(os.path.abspath(str(path)))
        return absolute.replace("\\", "/") if os.name == "nt" else absolute

    def get_video_statuses_by_paths(self, paths: List[str]) -> List[Dict]:
        """只读取分析目标所需的 path/status 列，避免分析前加载全库。"""
        return self._rows_by_paths(paths, "path, status, is_missing")

    def get_videos_by_paths(self, paths: List[str]) -> List[Dict]:
        """按路径批量读取完整视频记录，不扫描无关素材。"""
        return [self._row_to_video_dict(row) for row in self._rows_by_paths(paths, "*")]

    def _rows_by_paths(self, paths, columns):
        values = list(dict.fromkeys(str(path) for path in paths or () if path))
        rows = []
        for start in range(0, len(values), 400):
            chunk = values[start:start + 400]
            placeholders = ", ".join("?" for _ in chunk)
            rows.extend(self.execute_query(f"SELECT {columns} FROM videos WHERE path IN ({placeholders})", tuple(chunk)))
        seen = {self._normalized_lookup_path(row['path']) for row in rows}
        missing = {self._normalized_lookup_path(p) for p in values} - seen
        if missing:
            rows.extend(self.execute_query(
                f"SELECT {columns} FROM videos WHERE catalog_path_key(path) IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(missing), ensure_ascii=False),)))
        return rows

    def _row_to_video_dict(self, row) -> Dict:
        d = dict(row)
        try:
            d["tags"] = json.loads(d["tags"]) if d["tags"] else []
        except Exception:
            d["tags"] = d["tags"].split(",") if d["tags"] else []
        try:
            d["raw_metadata"] = json.loads(d["raw_metadata"]) if d["raw_metadata"] else {}
        except Exception:
            d["raw_metadata"] = {}
        try:
            d["face_clusters"] = json.loads(d["face_clusters"]) if d["face_clusters"] else []
        except Exception:
            d["face_clusters"] = []
        try:
            d["tag_groups"] = json.loads(d["tag_groups"]) if d["tag_groups"] else {}
        except Exception:
            d["tag_groups"] = {}
        # 产品层不再暴露已删分析结果字段
        d["emotion"] = None
        d["composition"] = None
        d["rating"] = 0
        d["quality_score"] = None
        d["is_proxy_needed"] = 0
        d["tag_weights"] = {}
        d["thumbnail_path"] = self._resolve_thumbnail_reference(d["thumbnail"])
        # 入库编号：使用表主键 id（稳定、首次入库分配）
        if d.get("id") is not None:
            d["library_id"] = d["id"]
        else:
            d["library_id"] = None
        return d

    def insert_video_if_absent(self, video_data: Dict) -> bool:
        """仅当路径尚不在库时插入；已存在则不改写任何字段。"""
        return bool(self.insert_videos_if_absent([video_data]))

    def insert_videos_if_absent(self, video_data: List[Dict]) -> List[Dict]:
        """批量登记新视频，并按输入顺序返回实际新插入的记录。

        扫盘可能一次发现数万条文件。将逐条 ``SELECT`` + ``INSERT``
        合并为一次锁定、一次事务，避免每条记录都创建连接和提交事务。
        """
        records = []
        seen = set()
        for row in video_data or []:
            path = row.get("path") if isinstance(row, dict) else None
            if not path or path in seen:
                continue
            seen.add(path)
            records.append(row)
        if not records:
            return []

        paths = [row["path"] for row in records]
        existing = set()
        query = """
            SELECT path FROM videos WHERE path IN ({})
        """
        insert_query = """
            INSERT INTO videos (
                path, filename, file_hash, phash, category, summary, tags,
                transcription, status, thumbnail, manual_override, metadata_injected,
                raw_metadata, emotion, composition, rating, quality_score,
                is_proxy_needed, proxy_path, face_clusters, vector_id, tag_groups, tag_weights
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO NOTHING
        """

        def params(row: Dict):
            tags = row.get("tags", [])
            metadata = row.get("raw_metadata", {})
            tag_groups = row.get("tag_groups", {})
            return (
                row.get("path"),
                row.get("filename"),
                row.get("file_hash"),
                row.get("phash"),
                row.get("category"),
                row.get("summary"),
                json.dumps(tags, ensure_ascii=False) if isinstance(tags, list) else tags,
                row.get("transcription"),
                row.get("status"),
                self._thumbnail_storage_reference(
                    row.get("thumbnail_path") or row.get("thumbnail")
                ),
                1 if row.get("manual_override") else 0,
                1 if row.get("metadata_injected") else 0,
                json.dumps(metadata, ensure_ascii=False) if isinstance(metadata, dict) else metadata,
                None,
                None,
                0,
                None,
                0,
                row.get("proxy_path"),
                json.dumps(row.get("face_clusters", []), ensure_ascii=False),
                row.get("vector_id"),
                json.dumps(tag_groups, ensure_ascii=False) if isinstance(tag_groups, dict) else tag_groups,
                json.dumps({}, ensure_ascii=False),
            )

        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                # SQLite defaults to a 999-variable limit on many installs;
                # keep existence checks below that limit.
                for start in range(0, len(paths), 500):
                    chunk = paths[start:start + 500]
                    placeholders = ", ".join("?" for _ in chunk)
                    cursor.execute(query.format(placeholders), tuple(chunk))
                    existing.update(row[0] for row in cursor.fetchall())
                new_records = [row for row in records if row["path"] not in existing]
                if new_records:
                    cursor.executemany(insert_query, [params(row) for row in new_records])
                    conn.commit()
                return new_records

    def get_all_videos(self) -> List[Dict]:
        rows = self.execute_query("SELECT * FROM videos ORDER BY timestamp DESC")
        processed_rows = []
        for row in rows:
            d = dict(row)
            try:
                d["tags"] = json.loads(d["tags"]) if d["tags"] else []
            except:
                d["tags"] = d["tags"].split(",") if d["tags"] else []
            
            try:
                d["raw_metadata"] = json.loads(d["raw_metadata"]) if d["raw_metadata"] else {}
            except:
                d["raw_metadata"] = {}

            try:
                d["face_clusters"] = json.loads(d["face_clusters"]) if d["face_clusters"] else []
            except:
                d["face_clusters"] = []
            
            try:
                d["tag_groups"] = json.loads(d["tag_groups"]) if d["tag_groups"] else {}
            except:
                d["tag_groups"] = {}

            # 硬删字段：读出时清空，避免 UI/导出继续依赖
            d["emotion"] = None
            d["composition"] = None
            d["rating"] = 0
            d["quality_score"] = None
            d["is_proxy_needed"] = 0
            d["tag_weights"] = {}
                
            d["thumbnail_path"] = self._resolve_thumbnail_reference(d["thumbnail"])
            if d.get("id") is not None:
                d["library_id"] = d["id"]
            else:
                d["library_id"] = None
            processed_rows.append(d)
        return processed_rows

    def get_cache(self, key: str) -> Optional[Dict]:
        rows = self.execute_query("SELECT response FROM api_cache WHERE cache_key = ?", (key,))
        if rows:
            return json.loads(rows[0]["response"])
        return None

    def set_cache(self, key: str, response: Dict):
        res_str = json.dumps(response, ensure_ascii=False)
        self.execute_non_query("INSERT OR REPLACE INTO api_cache (cache_key, response) VALUES (?, ?)", (key, res_str))

    def delete_cache(self, key: str) -> None:
        """只移除已验证无效的单个响应缓存。"""
        self.execute_non_query("DELETE FROM api_cache WHERE cache_key = ?", (key,))

    def add_rename_record(self, session_id: str, old_path: str, new_path: str):
        self.execute_non_query("INSERT INTO rename_history (session_id, old_path, new_path) VALUES (?, ?, ?)", (session_id, old_path, new_path))

    def delete_rename_record(self, session_id: str, old_path: str, new_path: str) -> None:
        """删除一条尚未对外报告成功的重命名历史记录。"""
        self.execute_non_query(
            "DELETE FROM rename_history WHERE session_id = ? AND old_path = ? AND new_path = ?",
            (session_id, old_path, new_path),
        )

    def get_last_session_id(self) -> Optional[str]:
        rows = self.execute_query("SELECT session_id FROM rename_history ORDER BY timestamp DESC LIMIT 1")
        return rows[0]["session_id"] if rows else None

    def get_history_by_session(self, session_id: str) -> List[Dict]:
        return self.execute_query("SELECT old_path, new_path FROM rename_history WHERE session_id = ?", (session_id,))

    def delete_session(self, session_id: str):
        self.execute_non_query("DELETE FROM rename_history WHERE session_id = ?", (session_id,))

    def save_setting(self, key: str, value: Any):
        val_str = json.dumps(value, ensure_ascii=False)
        query = "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        self.execute_non_query(query, (key, val_str))

    def get_setting(self, key: str, default: Any = None) -> Any:
        rows = self.execute_query("SELECT value FROM settings WHERE key = ?", (key,))
        if rows:
            return json.loads(rows[0]["value"])
        return default

    def add_tag(self, dimension: str, tag_name: str, is_learned: int = 0, parent_id: Optional[int] = None, color: Optional[str] = None, name_en: Optional[str] = None, icon: Optional[str] = None):
        query = "INSERT OR IGNORE INTO tags_library (dimension, tag_name, is_learned, parent_id, color, name_en, icon) VALUES (?, ?, ?, ?, ?, ?, ?)"
        self.execute_non_query(query, (dimension, tag_name, is_learned, parent_id, color, name_en, icon))

    def get_tags(self, dimension: Optional[str] = None) -> List[str]:
        if dimension:
            # 兼容性处理：不区分大小写查询维度
            rows = self.execute_query("SELECT tag_name FROM tags_library WHERE LOWER(dimension) = LOWER(?) ORDER BY usage_count DESC", (dimension,))
        else:
            rows = self.execute_query("SELECT tag_name FROM tags_library ORDER BY usage_count DESC")
        return [row["tag_name"] for row in rows]

    def bulk_add_tags(self, tags: List[tuple]):
        """批量添加标签，使用事务提高性能"""
        if not tags: return
        query = "INSERT OR IGNORE INTO tags_library (dimension, tag_name, is_learned, parent_id, color) VALUES (?, ?, ?, ?, ?)"
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                cursor.executemany(query, tags)
                conn.commit()

    def get_tags_detail(self, dimension: Optional[str] = None) -> List[Dict]:
        if dimension:
            # 兼容性处理：不区分大小写查询维度
            rows = self.execute_query("SELECT * FROM tags_library WHERE LOWER(dimension) = LOWER(?) ORDER BY usage_count DESC", (dimension,))
        else:
            rows = self.execute_query("SELECT * FROM tags_library ORDER BY usage_count DESC")
        return [dict(row) for row in rows]

    def import_tags_batch(self, assignments: Dict[str, str], aliases: Dict[str, str], *, projection_recovery=None) -> None:
        """一次事务改派/插入标准词及别名，保留已有词的ID和附加属性。"""
        with self.lock:
            with self._managed_connection() as conn:
                existing = {}
                for row in conn.execute("SELECT id, dimension, tag_name FROM tags_library ORDER BY id"):
                    existing.setdefault(row['tag_name'], []).append(row)
                for name, dimension in assignments.items():
                    rows = existing.get(name, [])
                    if rows:
                        keep = next((r for r in rows if str(r['dimension'] or '').lower() == dimension.lower()), rows[0])
                        conn.executemany("DELETE FROM tags_library WHERE id = ?", [(r['id'],) for r in rows if r['id'] != keep['id']])
                        conn.execute("UPDATE tags_library SET dimension = ? WHERE id = ?", (dimension, keep['id']))
                    else:
                        conn.execute("INSERT INTO tags_library(dimension,tag_name,is_learned) VALUES(?,?,0)", (dimension, name))
                conn.executemany("INSERT OR REPLACE INTO synonyms(standard_tag,alias) VALUES(?,?)", [(standard, alias) for alias, standard in aliases.items()])
                if projection_recovery is not None:
                    # 与词表同一事务：进程在投影落盘前退出也不能再回灌旧文件。
                    conn.execute(
                        "INSERT OR REPLACE INTO storage_metadata(key,value) VALUES(?,?)",
                        ('tag_import_projection_pending', json.dumps(projection_recovery, ensure_ascii=False)),
                    )

    def bulk_add_tag_definitions(self, definitions: List[tuple]) -> None:
        """兼容多语言/图标的初始化投影，一次事务替代逐词连接和提交。"""
        if not definitions:
            return
        with self.lock:
            with self._managed_connection() as conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO tags_library(dimension,tag_name,is_learned,name_en,icon) VALUES(?,?,?,?,?)",
                    definitions,
                )

    def update_tag(self, tag_id: int, updates: Dict):
        set_clause = ", ".join([f"{k} = ?" for k in updates.keys()])
        params = list(updates.values()) + [tag_id]
        query = f"UPDATE tags_library SET {set_clause} WHERE id = ?"
        self.execute_non_query(query, tuple(params))

    def delete_tag_by_id(self, tag_id: int):
        self.execute_non_query("DELETE FROM tags_library WHERE id = ?", (tag_id,))

    def delete_tag_by_name(self, tag_name: str, dimension: Optional[str] = None):
        name = (tag_name or "").strip()
        if not name:
            return
        if dimension is not None:
            self.execute_non_query(
                "DELETE FROM tags_library WHERE tag_name = ? AND LOWER(dimension) = LOWER(?)",
                (name, dimension),
            )
        else:
            self.execute_non_query("DELETE FROM tags_library WHERE tag_name = ?", (name,))

    def reassign_tags_dimension(self, tag_names: List[str], target_dimension: str):
        """将标准词 dimension 整批改到目标组（标签移动 / 删组改派）。

        同名多行（历史脏数据）时：保留一条写到目标组，删除其余，避免 UNIQUE(dimension, tag_name) 冲突。
        """
        dim = (target_dimension or "").strip()
        if not dim or not tag_names:
            return
        for name in tag_names:
            n = (name or "").strip()
            if not n:
                continue
            rows = self.execute_query(
                "SELECT id, dimension FROM tags_library WHERE tag_name = ?",
                (n,),
            )
            if not rows:
                continue
            keep_id = None
            for r in rows:
                if str(r.get("dimension") or "").strip().lower() == dim.lower():
                    keep_id = r["id"]
                    break
            if keep_id is None:
                keep_id = rows[0]["id"]
                self.execute_non_query(
                    "UPDATE tags_library SET dimension = ? WHERE id = ?",
                    (dim, keep_id),
                )
            for r in rows:
                rid = r["id"]
                if rid != keep_id:
                    self.execute_non_query(
                        "DELETE FROM tags_library WHERE id = ?",
                        (rid,),
                    )

    def increment_tag_usage(self, tag_name: str):
        self.execute_non_query("UPDATE tags_library SET usage_count = usage_count + 1 WHERE tag_name = ?", (tag_name,))

    def refresh_tag_usage_counts(self):
        """根据 videos 表重新计算所有标签的使用频次"""
        videos = self.get_all_videos()
        counts = {}
        for v in videos:
            for t in v.get("tags", []):
                counts[t] = counts.get(t, 0) + 1
        
        with self.lock:
            with self._managed_connection() as conn:
                cursor = conn.cursor()
                # 重置所有频次
                cursor.execute("UPDATE tags_library SET usage_count = 0")
                # 更新
                for tag, count in counts.items():
                    cursor.execute("UPDATE tags_library SET usage_count = ? WHERE tag_name = ?", (count, tag))
                conn.commit()

    def edit_video_rows(self, paths, updates, *, merge_tags=False, replacement=None):
        """仅写入手工编辑字段。整批编辑、标签组和使用次数共用一个事务。"""
        from core.tag_normalize import normalize_flat_tags

        changed = 0
        with self.lock:
            rows = self.get_videos_by_paths(paths) if paths is not None else self.get_all_videos()
            if paths is not None and len(rows) != len({self._normalized_lookup_path(p) for p in paths}):
                raise ValueError("部分素材已移出素材库，请刷新后再试。")
            aliases = self.get_synonyms()
            with self._managed_connection() as conn:
                dimensions = {r["tag_name"]: r["dimension"] for r in conn.execute(
                    "SELECT tag_name, dimension FROM tags_library"
                )}
                for row in rows:
                    old = row.get("tags") or []
                    fields = {key: updates[key] for key in ("category", "summary", "transcription", "status")
                              if key in updates}
                    if replacement is not None:
                        before, after = replacement
                        if before not in old:
                            continue
                        tags = normalize_flat_tags([after if t == before else t for t in old], aliases)
                        if tags == old:
                            continue
                    elif "tags" in updates:
                        tags = normalize_flat_tags((old if merge_tags else []) + list(updates["tags"]), aliases)
                    else:
                        tags = old
                    if tags != old:
                        groups = {key: [t for t in values if t in tags]
                                  for key, values in (row.get("tag_groups") or {}).items()
                                  if isinstance(values, list)}
                        for tag in tags:
                            group = dimensions.get(tag)
                            if tag not in old and group:
                                groups.setdefault(group, []).append(tag)
                        fields["tags"] = json.dumps(tags, ensure_ascii=False)
                        fields["tag_groups"] = json.dumps(groups, ensure_ascii=False)
                        conn.executemany(
                            "UPDATE tags_library SET usage_count=MAX(0,COALESCE(usage_count,0)+?) WHERE tag_name=?",
                            [(1 if tag in tags else -1, tag) for tag in set(tags) ^ set(old)],
                        )
                    fields["manual_override"] = 1
                    assignments = ", ".join(f"{key}=?" for key in fields)
                    result = conn.execute(
                        f"UPDATE videos SET {assignments} WHERE id=? AND path=? AND duplicate_of IS NULL "
                        "AND COALESCE(fingerprint_state,'') <> 'review' AND content_version IS ?",
                        (*fields.values(), row["id"], row["path"], row.get("content_version")),
                    )
                    if result.rowcount != 1:
                        raise ValueError("素材状态已变化，请刷新后再试。")
                    changed += 1
        return changed

    def bulk_replace_tags(self, old_tag: str, new_tag: str, selected_paths: Optional[List[str]] = None):
        return self.edit_video_rows(selected_paths, {}, replacement=(old_tag, new_tag))

    # --- 同义词管理 (V6.0) ---
    def get_synonyms(self) -> Dict[str, str]:
        """获取所有同义词映射表 {别名: 标准标签}"""
        rows = self.execute_query("SELECT alias, standard_tag FROM synonyms")
        return {row["alias"]: row["standard_tag"] for row in rows}

    def add_synonym(self, standard_tag: str, alias: str):
        self.execute_non_query("INSERT OR REPLACE INTO synonyms (standard_tag, alias) VALUES (?, ?)", (standard_tag, alias))

    def remove_synonym(self, alias: str):
        self.execute_non_query("DELETE FROM synonyms WHERE alias = ?", (alias,))

    # --- 待审词 (ADR-0004) ---
    def add_pending_tag(
        self,
        raw_text: str,
        group_id: Optional[str] = None,
        source_path: Optional[str] = None,
        status: str = "pending",
    ):
        raw = (raw_text or "").strip()
        if not raw:
            return
        from datetime import datetime as _dt

        self.execute_non_query(
            """
            INSERT OR IGNORE INTO pending_tags (raw_text, group_id, status, source_path, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (raw, group_id or "", status, source_path, _dt.now().isoformat()),
        )

    def list_pending_tags(self, status: Optional[str] = "pending") -> List[Dict]:
        if status:
            return self.execute_query(
                "SELECT * FROM pending_tags WHERE status = ? ORDER BY id DESC",
                (status,),
            )
        return self.execute_query("SELECT * FROM pending_tags ORDER BY id DESC")

    def update_pending_tag_status(self, pending_id: int, status: str):
        self.execute_non_query(
            "UPDATE pending_tags SET status = ? WHERE id = ?",
            (status, pending_id),
        )

class SettingsManager:
    """以 settings.json 为设置来源，支持嵌套键名和显式旧数据库恢复。"""

    @staticmethod
    def deep_copy_defaults() -> Dict:
        """深拷贝默认配置，避免浅拷贝污染 DEFAULT_SETTINGS。"""
        import copy
        return copy.deepcopy(DEFAULT_SETTINGS)

    @staticmethod
    def deep_update(d: Dict, u: Dict) -> Dict:
        for k, v in (u or {}).items():
            if isinstance(v, dict):
                node = d.get(k)
                if not isinstance(node, dict):
                    node = {}
                    d[k] = node
                SettingsManager.deep_update(node, v)
            else:
                d[k] = v
        return d

    @staticmethod
    def get_setting(settings: Dict, key_path: str, default: Any = None) -> Any:
        """支持路径式键名访问，如 'api.key'"""
        keys = key_path.split('.')
        val = settings
        for key in keys:
            if isinstance(val, dict) and key in val:
                val = val[key]
            else:
                return default
        return val

    @staticmethod
    def update_setting(settings: Dict, key_path: str, value: Any):
        """支持路径式键名更新，如 'api.key'"""
        keys = key_path.split('.')
        val = settings
        for key in keys[:-1]:
            if key not in val or not isinstance(val[key], dict):
                val[key] = {}
            val = val[key]
        val[keys[-1]] = value

    @staticmethod
    def _settings_path(db: Optional[DatabaseManager] = None, settings_path: Optional[str] = None) -> str:
        if settings_path is not None:
            return os.path.abspath(os.fspath(settings_path))
        # 显式数据库服务的配置跟随数据库目录；无数据库时仍使用默认应用目录
        # 解析，以保留默认启动的旧布局门禁。
        if db is not None and getattr(db, "db_path", None):
            return os.path.join(
                os.path.dirname(os.path.abspath(db.db_path)),
                os.path.basename(SETTINGS_FILE),
            )
        return get_settings_file_path()

    @staticmethod
    def load_settings(
        db: Optional[DatabaseManager] = None,
        settings_path: Optional[str] = None,
        *,
        recover_from_database: bool = False,
    ) -> Dict:
        """
        普通启动仅以默认值补齐 settings.json 的缺失字段。
        文件缺失时，只有显式恢复才读取旧 settings_blob；已有文件始终优先。
        """
        from core.config_compatibility import adapt_settings, load_config
        adapter = lambda raw: adapt_settings(raw, DEFAULT_SETTINGS)
        resolved_settings_path = SettingsManager._settings_path(db, settings_path)
        if not os.path.exists(resolved_settings_path) and recover_from_database and db is not None:
            blob = db.get_setting("settings_blob")
            if isinstance(blob, str):
                try:
                    blob = json.loads(blob)
                except ValueError:
                    raise ValueError("数据库设置备份不是有效 JSON") from None
            if blob is not None:
                return adapter(blob)
        return load_config(resolved_settings_path, adapter)

    @staticmethod
    @traced('settings.save')
    def save_settings(
        settings: Dict,
        db: Optional[DatabaseManager] = None,
        settings_path: Optional[str] = None,
    ):
        """保存完整嵌套配置到 settings.json，并写入数据库 settings_blob。"""
        from core.config_compatibility import adapt_settings, prepare_config_write
        register_settings(settings)
        adapter = lambda raw: adapt_settings(raw, DEFAULT_SETTINGS)
        payload = adapter(settings if settings is not None else {})
        register_settings(payload)
        resolved_settings_path = SettingsManager._settings_path(db, settings_path)
        # 原子写入，与管理数据快照共享进程内锁；磁盘未来版本也禁止覆盖。
        with STORAGE_IO_LOCK:
            prepare_config_write(resolved_settings_path, adapter)
            write_json_atomic(resolved_settings_path, payload)
            if settings is not None:
                settings.clear()
                settings.update(payload)

            if db:
                # 数据库写入失败必须向调用方传播：文件已落盘但数据库未同步时，界面不能显示“已保存”。
                # 调用方可据此保留 dirty 状态并允许重试；不吞掉异常制造假成功。
                db.save_setting("settings_blob", payload)
                # 兼容旧扁平键
                for k, v in payload.items():
                    if not isinstance(v, dict):
                        db.save_setting(k, v)

class VideoProcessor:
    """处理视频文件：抽帧、压缩、场景检测、哈希计算"""

    def __init__(self, thumbnails_dir: Optional[str] = None):
        self.thumbnails_dir = thumbnails_dir or THUMBNAILS_DIR
    
    @staticmethod
    def get_file_hash(file_path: str) -> str:
        """计算文件 MD5 哈希"""
        logger.debug(f"正在计算文件哈希: {file_path}")
        with open(file_path, "rb") as f:
            return hashlib.file_digest(f, 'md5').hexdigest()

    @staticmethod
    def calculate_phash(image: np.ndarray) -> str:
        """计算图像的知觉哈希"""
        if not HAS_IMAGEHASH:
            return ""
        try:
            pil_img = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
            h = str(imagehash.phash(pil_img))
            logger.debug(f"计算知觉哈希完成: {h}")
            return h
        except Exception as e:
            logger.debug(f"计算知觉哈希失败: {e}")
            return ""

    @staticmethod
    def resize_image(image: np.ndarray, target_size: int) -> np.ndarray:
        h, w = image.shape[:2]
        if max(h, w) <= target_size:
            return image
        scale = target_size / max(h, w)
        new_w, new_h = int(w * scale), int(h * scale)
        return cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)

    @staticmethod
    def encode_image_to_base64(image: np.ndarray, quality: int = 80) -> str:
        """将 OpenCV 图像编码为 JPEG base64。

        入参必须是 BGR 通道顺序（与 cv2.VideoCapture / imencode 一致）。
        若误传 RGB，红蓝通道会对调，送 AI 的画面会偏蓝/偏紫。
        """
        try:
            encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), quality]
            success, buffer = cv2.imencode('.jpg', image, encode_param)
            if not success:
                return ""
            return base64.b64encode(buffer).decode('utf-8')
        except Exception:
            return ""

    def extract_thumbnail(self, video_path: str, *, target_size=512, thumbnails_dir=None):
        """入库专用：只解首帧和保存缩略图，避免AI编码及感知哈希的额外工作。"""
        frame = None
        try:
            import av
            # PyAV 每任务独立容器，避免 OpenCV 的全局 open 锁；关闭容器后再编码。
            with av.open(video_path, metadata_errors='replace') as container:
                stream = container.streams.video[0]
                stream.codec_context.thread_count = 1
                decoded = next(container.decode(stream))
                scale = min(1.0, target_size / max(decoded.width, decoded.height))
                frame = decoded.to_ndarray(format='bgr24',
                    width=max(1, int(decoded.width * scale)),
                    height=max(1, int(decoded.height * scale)))
                rotation = decoded.rotation
                if rotation in (90, -270):
                    frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
                elif rotation in (-90, 270):
                    frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
                elif abs(rotation) == 180:
                    frame = cv2.rotate(frame, cv2.ROTATE_180)
        except Exception:
            # 保留 OpenCV 后端覆盖 PyAV 不支持的容器；不修改全局解码器锁设置。
            cap = cv2.VideoCapture()
            try:
                try:
                    opened = cap.open(video_path, cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
                except (AttributeError, cv2.error):
                    opened = False
                if not opened:
                    cap.release()
                    cap = cv2.VideoCapture(video_path)
                ok, frame = cap.read()
                if not ok:
                    return None
                frame = self.resize_image(frame, target_size)
            finally:
                cap.release()
        if frame is not None:
            thumbnail_root = thumbnails_dir or self.thumbnails_dir
            os.makedirs(thumbnail_root, exist_ok=True)
            key = hashlib.md5(video_path.encode()).hexdigest()
            for suffix, quality in (('.webp', cv2.IMWRITE_WEBP_QUALITY),
                                    ('.jpg', cv2.IMWRITE_JPEG_QUALITY)):
                try:
                    success, encoded = cv2.imencode(suffix, frame, [quality, 80])
                    if success:
                        destination = os.path.join(thumbnail_root, key + suffix)
                        with open(destination, 'wb') as stream:
                            stream.write(encoded.tobytes())
                        return destination
                except (OSError, cv2.error):
                    continue
            return None

    def extract_frames(self, video_path: str, max_frames: int = 10, target_size: int = 512,
                       save_thumbnail: bool = False, use_scene_detection: bool = True,
                       thumbnails_dir: Optional[str] = None) -> Dict[str, Any]:
        item_id = register_private_path(video_path)
        event('media.extract_start', item_id=item_id, max_frames=max_frames, target_size=target_size)
        if not os.path.exists(video_path):
            logger.warning(f"文件不存在: {video_path}")
            return {"frames": [], "thumbnail": None, "phash": ""}

        base64_frames = []
        thumbnail_path = None
        phash = ""
        
        scene_list = []
        components = _scene_detection_components() if use_scene_detection else None
        if components:
            scene_started = time.monotonic()
            try:
                ContentDetector, SceneManager, open_video = components
                video = open_video(video_path)
                scene_manager = SceneManager()
                scene_manager.add_detector(ContentDetector())
                scene_manager.detect_scenes(video)
                scene_list = scene_manager.get_scene_list()
            except Exception:
                logger.debug('media.scene_detection_failed', exc_info=True)
            finally:
                event('media.scene_detection_end', item_id=item_id,
                      elapsed_ms=round((time.monotonic() - scene_started) * 1000),
                      scene_count=len(scene_list))

        cap = cv2.VideoCapture(video_path)
        decode_started = time.monotonic()
        try:
            try:
                event('media.properties', item_id=item_id, extension=os.path.splitext(video_path)[1], size_bytes=os.path.getsize(video_path), width=cap.get(cv2.CAP_PROP_FRAME_WIDTH), height=cap.get(cv2.CAP_PROP_FRAME_HEIGHT), fps=cap.get(cv2.CAP_PROP_FPS), frame_count=cap.get(cv2.CAP_PROP_FRAME_COUNT), codec=cap.get(cv2.CAP_PROP_FOURCC), opened=cap.isOpened() if hasattr(cap, 'isOpened') else None)
            except (OSError, AttributeError, ValueError):
                logger.debug('media.properties_unavailable', exc_info=True)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total_frames <= 0: total_frames = 1000
            
            indices = []
            if scene_list:
                for scene in scene_list[:max_frames]:
                    start, end = scene[0].get_frames(), scene[1].get_frames()
                    indices.append((start + end) // 2)
            else:
                interval = max(1, total_frames // max_frames)
                indices = [i * interval for i in range(min(max_frames, total_frames))]
            
            for i, frame_idx in enumerate(indices):
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
                ret, frame = cap.read()
                if ret:
                    if i == 0:
                        # phash 走 PIL，需要 RGB
                        phash = self.calculate_phash(frame)
                        
                        if save_thumbnail:
                            thumbnail_root = thumbnails_dir or self.thumbnails_dir
                            os.makedirs(thumbnail_root, exist_ok=True)
                            file_hash = hashlib.md5(video_path.encode()).hexdigest()
                            # OpenCV直接写文件在Windows中文目录中可能静默失败。
                            # 先编码，再由Python写入Unicode路径，仅返回真实成功的文件。
                            for suffix, params in (
                                (".webp", [int(cv2.IMWRITE_WEBP_QUALITY), 80]),
                                (".jpg", [int(cv2.IMWRITE_JPEG_QUALITY), 90]),
                            ):
                                try:
                                    ok, encoded = cv2.imencode(suffix, frame, params)
                                    if not ok:
                                        continue
                                    candidate = os.path.join(thumbnail_root, file_hash + suffix)
                                    with open(candidate, "wb") as output:
                                        output.write(encoded.tobytes())
                                    thumbnail_path = candidate
                                    break
                                except (OSError, cv2.error):
                                    continue

                    # 保持 BGR：cv2.imencode 按 BGR 写 JPEG；切勿先转 RGB 再 encode
                    resized_frame = self.resize_image(frame, target_size)
                    base64_str = self.encode_image_to_base64(resized_frame)
                    if base64_str:
                        base64_frames.append(base64_str)
        except Exception:
            logger.warning('media.extract_failed', exc_info=True)
        finally:
            cap.release()
        event('media.extract_end', item_id=item_id, extracted_frames=len(base64_frames),
              decode_encode_elapsed_ms=round((time.monotonic() - decode_started) * 1000))
            
        return {"frames": base64_frames, "thumbnail": thumbnail_path, "phash": phash}

class AudioTranscriber:
    """音频转录前处理；实际 API 请求统一交给 AiRequestGateway。"""

    @staticmethod
    def transcribe(
        video_path: str,
        api_key: str = "",
        base_url: str = "",
        *,
        gateway: Optional[AiRequestGateway] = None,
        retry_config=None,
        cancel_event=None,
        sleeper=None,
    ) -> str:
        """提取临时音频并通过统一网关转录。

        保留旧的 api_key/base_url 参数以兼容外部调用；活动代码传入 gateway，
        不再在此处自行创建 OpenAI 客户端。
        """
        try:
            subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True, **hidden_process_options())
            # 本次独占临时目录，避免覆盖或清理源素材旁的既有同名音频。
            with tempfile.TemporaryDirectory(prefix="video-organizer-audio-") as temp_dir:
                audio_path = os.path.join(temp_dir, "audio.mp3")
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", video_path, "-vn", "-ar", "16000",
                        "-ac", "1", "-ab", "64k", "-f", "mp3", audio_path,
                    ],
                    capture_output=True,
                    check=True,
                    **hidden_process_options(),
                )

                use_gateway = gateway
                if use_gateway is None:
                    # 兼容旧的静态调用者，但仍通过同一网关实现请求、重试和解析。
                    legacy_settings = {
                        "api": {"key": api_key or "", "base_url": base_url or ""},
                        "model_providers": [],
                        "current_provider_id": "",
                    }
                    use_gateway = AiRequestGateway(legacy_settings)
                transcript = use_gateway.transcribe_audio(
                    audio_path,
                    task_key="content_description",
                    model="whisper-1",
                    retry_config=retry_config,
                    cancel_event=cancel_event,
                    sleeper=sleeper,
                )
                if transcript is None:
                    failure = use_gateway.get_last_failure()
                    return f"转录失败: {(failure.message if failure else 'AI 未返回转录结果')}"
                return transcript
        except RecoveryDeferred:
            raise
        except Exception as e:
            logger.warning('media.transcription_failed', exc_info=True)
            return f"转录失败 (请确保已安装 ffmpeg): {e}"


class MetadataInjector:
    """元数据注入逻辑 (XMP/FFmpeg)"""
    @staticmethod
    def _probe(path):
        info = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_streams', '-show_chapters', '-show_format',
             '-of', 'json', path], capture_output=True, check=True, timeout=60, **hidden_process_options(),
        )
        return json.loads(info.stdout)

    @staticmethod
    def _preserved(before, after, comment):
        def stream_layout(info):
            return [(s.get('codec_type'), s.get('codec_name'), s.get('width'), s.get('height'),
                     s.get('channels'), s.get('sample_rate'), s.get('disposition', {}),
                     s.get('color_space'), s.get('color_transfer'), s.get('color_primaries'))
                    for s in info['streams']]

        def retained_tags(old, new, ignored=()):
            new = {k.lower(): v for k, v in new.items()}
            return all(new.get(k.lower()) == v for k, v in old.items() if k.lower() not in ignored)

        def chapter_layout(info):
            return [(round(float(c['start_time']), 3), round(float(c['end_time']), 3),
                     c.get('tags', {}).get('title')) for c in info.get('chapters', [])]

        def tags(info):
            return {k.lower(): v for k, v in info['format'].get('tags', {}).items()}

        old_tags, new_tags = tags(before), tags(after)
        return (bool(before['streams']) and before['format']['format_name'] == after['format']['format_name']
                and old_tags.get('major_brand') == new_tags.get('major_brand')
                and stream_layout(before) == stream_layout(after)
                and all(retained_tags(old.get('tags', {}), new.get('tags', {}), {'duration', 'encoder'})
                        for old, new in zip(before['streams'], after['streams']))
                and chapter_layout(before) == chapter_layout(after)
                and new_tags.get('comment') == comment
                and all(new_tags.get(k) == v for k, v in old_tags.items()
                        if k not in {'comment', 'encoder', 'compatible_brands', 'minor_version'}))

    @staticmethod
    def inject_tags(video_path: str, tags: List[str], summary: str):
        temp_path = None
        try:
            extension = os.path.splitext(video_path)[1].lower()
            if extension not in WORK_SCOPE_VIDEO_EXTENSIONS:
                return False
            source_stat = os.stat(video_path)
            original = MetadataInjector._probe(video_path)
            comment = f'{summary} | Tags: {",".join(tags)}'
            descriptor, temp_path = tempfile.mkstemp(
                prefix='.video-organizer-metadata-', suffix=extension,
                dir=os.path.dirname(os.path.abspath(video_path)),
            )
            os.close(descriptor)
            cmd = [
                "ffmpeg", "-y", "-i", video_path,
                "-map", "0", "-map_metadata", "0", "-map_chapters", "0",
                "-metadata", f"comment={comment}", "-codec", "copy",
            ]
            if extension in {'.mp4', '.mov', '.m4v'}:
                brand = original['format'].get('tags', {}).get('major_brand')
                if brand:
                    cmd += ['-brand', brand]
                cmd += ['-movflags', 'use_metadata_tags']
            cmd.append(temp_path)
            subprocess.run(cmd, capture_output=True, check=True, **hidden_process_options())
            if not MetadataInjector._preserved(original, MetadataInjector._probe(temp_path), comment):
                return False
            current = os.stat(video_path)
            if ((source_stat.st_size, source_stat.st_mtime_ns, source_stat.st_ino)
                    != (current.st_size, current.st_mtime_ns, current.st_ino)):
                return False
            os.replace(temp_path, video_path)
            return True
        except Exception:
            return False
        finally:
            if temp_path is not None:
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning('media.metadata_temp_cleanup_failed', exc_info=True)

class AIHandler:
    """AI 业务门面；具体请求传输统一由 AiRequestGateway 完成。"""

    @property
    def settings(self):
        context = getattr(getattr(getattr(self, 'gateway', None), '_tls', None), 'recovery_context', None)
        return context.settings if context is not None else self._settings

    @settings.setter
    def settings(self, value):
        self._settings = value

    def __init__(self, settings: Dict, db: Optional[DatabaseManager] = None, tag_config: Optional[Dict] = None):
        self.settings = settings
        self.db = db
        self.tag_config = tag_config
        self._last_api_failure = None
        self._tls = threading.local()
        self._retry_sleeper: Optional[Callable[[float], None]] = None
        self._job_retry_config = None
        self._job_metrics = None
        self.analysis_cancel_event = None

        self.gateway = AiRequestGateway(
            self.settings,
            metrics_recorder=self._record_api_metrics,
        )
        # 保留 client 属性作为兼容门面和测试注入接缝；生产请求仍由 gateway 统一处理。
        self.client = self.gateway.default_client()
        self._clients_by_provider = self.gateway.client_cache

        self.tag_lib_lock = threading.Lock()
        self.init_tag_libraries()

    def reload_client(self):
        """设置变更后清空所有连接缓存并重建当前供应商客户端。"""
        self.gateway.settings = self.settings
        self.client = self.gateway.reload()
        logger.info("AI 客户端已按最新配置重建")

    def resolve_task_route(self, task_key: str) -> Dict:
        """任务模型路由解析（ADR-0006）。"""
        return self.gateway.resolve_route(task_key)

    def client_for_task(self, task_key: str):
        """按任务路由返回 OpenAI 客户端；连接配置变化会自动使用新缓存键。"""
        self.gateway.settings = self.settings
        return self.gateway.client_for_task(task_key)

    def test_connection(self, task_key: str = "video_classification") -> Dict:
        """测试指定任务路由的供应商连接，不暴露凭据。"""
        self.gateway.settings = self.settings
        return self.gateway.test_connection(task_key)

    def transcribe_audio(self, video_path: str) -> str:
        """抽取并转录音频；调用层由统一网关处理。"""
        context = getattr(self.gateway._tls, "recovery_context", None)
        if context:
            context.enter_task("content_description")
        return AudioTranscriber.transcribe(
            video_path,
            gateway=self.gateway,
            retry_config=getattr(self, "_job_retry_config", None),
            cancel_event=getattr(self, "analysis_cancel_event", None),
            sleeper=getattr(self, "_retry_sleeper", None),
        )

    def init_tag_libraries(self):
        """同步设置或 tag_config.json 中的标签到数据库"""
        if not self.db:
            return
            
        definitions = []
        # 优先使用 tag_config (v6.0)
        if self.tag_config:
            # v6.0 结构
            if "tag_groups" in self.tag_config:
                for group in self.tag_config["tag_groups"]:
                    dim = group.get("id")
                    tags = group.get("tags", [])
                    # 处理带多语言和图标的标签定义
                    for tag_def in tags:
                        if isinstance(tag_def, dict):
                            name = tag_def.get("name")
                            name_en = tag_def.get("en")
                            icon = tag_def.get("icon")
                            definitions.append((dim, name, 0, name_en, icon))
                        else:
                            definitions.append((dim, tag_def, 0, None, None))
            # v5.0 结构 (兼容迁移过程中的瞬态)
            elif "config" in self.tag_config:
                for item in self.tag_config["config"]:
                    dim = item.get("id")
                    tags = item.get("tags", [])
                    for tag in tags:
                        definitions.append((dim, tag, 0, None, None))
        else:
            # 兼容旧版 settings 结构
            for dim, tags in self.settings.get("tag_dimensions", {}).items():
                for tag in tags:
                    definitions.append((dim, tag, 0, None, None))
        self.db.bulk_add_tag_definitions(definitions)

    def _get_api_response(
        self,
        model: str,
        system_prompt: str,
        content_parts: List[Any],
        json_mode: bool = True,
        *,
        task_key: Optional[str] = None,
        client=None,
        retry_config=None,
        cancel_event=None,
        route_override=None,
        result_validator=None,
    ) -> Optional[Dict]:
        """兼容门面：所有聊天请求委托给 AiRequestGateway。"""
        self.gateway.settings = self.settings
        # 无 task_key 的显式 client 仍保留给测试/兼容调用；生产入口必须传 task_key。
        use_client = client if client is not None else (None if task_key else self.client)
        result = self.gateway.request_chat(
            model=model,
            system_prompt=system_prompt,
            content_parts=content_parts,
            json_mode=json_mode,
            task_key=task_key,
            client=use_client,
            retry_config=retry_config or getattr(self, "_job_retry_config", None),
            cancel_event=cancel_event if cancel_event is not None else getattr(self, "analysis_cancel_event", None),
            route_override=route_override,
            sleeper=getattr(self, "_retry_sleeper", None),
            result_validator=result_validator,
        )
        failure = self.gateway.get_last_failure()
        self._last_api_failure = failure
        if getattr(self, "_tls", None) is not None:
            self._tls.last_api_failure = failure
        return result

    def _record_api_metrics(
        self,
        *,
        attempt: int,
        model: str = "",
        task_key: str = "",
        ok: bool,
        error: str = "",
        retriable: Optional[bool] = None,
    ) -> None:
        tr = getattr(self, "_job_metrics", None)
        if tr is None:
            return
        try:
            tr.record_api_attempt(
                attempt=attempt,
                model=model,
                task_key=task_key,
                ok=ok,
                error=error,
                retriable=retriable,
            )
        except Exception:
            pass

    def get_last_api_failure(self):
        """线程安全读取上次 API 失败。"""
        gateway = getattr(self, "gateway", None)
        if gateway is not None:
            failure = gateway.get_last_failure()
            if failure is not None:
                return failure
        tls = getattr(self, "_tls", None)
        return getattr(tls, "last_api_failure", None) if tls is not None else None

    def build_analysis_prompts(self, system_prompt_override: Optional[str] = None) -> Dict[str, str]:
        """
        组装主分析真正发给模型的 system / user 提示词（不含视频帧）。
        供 analyze_video 与设置页预览共用。
        使用精瘦分析用词表子集（标准词；排除别名/待审/占位）。
        """
        from core.tag_vocab import (
            build_analysis_vocab_subset,
            standards_map_from_tag_config,
        )

        global_settings = self.tag_config.get("global_settings", {}) if self.tag_config else {}
        default_header = "你是一个资深的影视后期素材整理专家。请通过观察视频帧，提取精准的元数据。"
        system_prompt_header = (
            system_prompt_override
            if system_prompt_override is not None
            else global_settings.get("system_prompt", default_header)
        )
        if not (system_prompt_header or "").strip():
            system_prompt_header = default_header

        categories_list = [c.get("display_name") for c in (self.tag_config or {}).get("categories", [])]
        if not categories_list:
            categories_list = self.settings.get("categories", [])

        tag_groups = (self.tag_config or {}).get("tag_groups", [])
        # 标准词：配置 + DB；排除别名键与待审原文
        standards_map = standards_map_from_tag_config(self.tag_config)
        usage_counts: Dict[str, int] = {}
        exclude_aliases: Set[str] = set()
        exclude_pending: Set[str] = set()
        if self.db:
            try:
                for row in self.db.get_tags_detail() or []:
                    name = row.get("tag_name")
                    dim = row.get("dimension")
                    if name and dim:
                        standards_map.setdefault(dim, [])
                        if name not in standards_map[dim]:
                            standards_map[dim].append(name)
                        usage_counts[name] = int(row.get("usage_count") or 0)
            except Exception:
                pass
            try:
                exclude_aliases = set((self.db.get_synonyms() or {}).keys())
            except Exception:
                pass
            try:
                for p in self.db.list_pending_tags(status="pending") or []:
                    if p.get("raw_text"):
                        exclude_pending.add(p["raw_text"])
            except Exception:
                pass

        group_meta = {}
        for group in tag_groups:
            gid = group.get("id")
            if gid:
                group_meta[gid] = group.get("rules") or {}

        subset = build_analysis_vocab_subset(
            standards_map,
            group_meta=group_meta,
            usage_counts=usage_counts,
            exclude_aliases=exclude_aliases,
            exclude_pending=exclude_pending,
        )

        dimension_rules = []
        # ADR-0002/0003：分析结果只保留分类/摘要/标签；情绪并入氛围标签组
        expected_json_structure = {
            "category": f"从 {categories_list} 中选择一个最合适的视频大类",
            "summary": "50字以内的核心内容摘要",
        }

        for i, group in enumerate(tag_groups, 1):
            dim_id = group.get("id")
            name = group.get("name", dim_id)
            rules = group.get("rules", {})
            selection_mode = rules.get("selection_mode", "single")
            max_count = rules.get("max_count", 1)
            expandable = rules.get("ai_expandable", False)
            local_prompt = rules.get("local_prompt", "")
            pool_names = list(subset.by_group.get(dim_id) or [])

            rule = f"{i}. **{name}** ({dim_id}): {local_prompt}\n"
            mode_desc = "单选" if selection_mode == "single" else "多选"
            rule += f"   - 约束：{mode_desc}，最大数量 {max_count}。\n"
            if not expandable:
                rule += "   - 选词模式：封闭组，必须且只能从下列标准词中精确选择；禁止自造、禁止近义猜测。\n"
                if pool_names:
                    rule += f"   - 标准词候选（分析用词表子集）：[{', '.join(pool_names)}]\n"
                else:
                    rule += "   - 标准词候选：空（该组暂无可用标准词，请留空该字段）。\n"
            else:
                rule += f"   - 选词模式：建议组，可少量自造细节词，总数不超过 {max_count}；不必写入正式标签库。\n"
                if pool_names:
                    rule += f"   - 参考标准词（可选）：[{', '.join(pool_names)}]\n"
                else:
                    rule += "   - 无预设参考词，可按画面自由补充细节。\n"
            dimension_rules.append(rule)

            if selection_mode == "single" and max_count == 1:
                expected_json_structure[dim_id] = "选中的单个标签字符串"
            else:
                expected_json_structure[dim_id] = ["选中的标签列表"]

        rules_str = "\n".join(dimension_rules) if dimension_rules else "（当前未配置任何标签组；请到标签库添加 tag_groups）"
        warn_block = ""
        if subset.warnings:
            warn_block = "\n### 0. 词表提示\n" + "\n".join(f"- {w}" for w in subset.warnings) + "\n"
        json_template = json.dumps(expected_json_structure, ensure_ascii=False, indent=2)
        system_prompt = f"{system_prompt_header.strip()}\n你必须返回一个严格符合给定结构的有效 JSON 对象。"
        user_prompt = f"""请通过观察视频帧分析其内容，并严格遵守以下规则输出 JSON：
{warn_block}
### 1. 分类与标签规则
{rules_str}

### 2. 输出格式要求
你必须返回一个 JSON 对象，包含以下字段：
{json_template}

### 3. 注意事项
1. 结果必须是合法 JSON 格式，不要包含 Markdown 代码块标记（除非接口要求）。
2. 对于禁止新增标签的封闭组：必须且只能从给定预设库中精确选择；若无一匹配则该组留空，禁止编造近义词或猜测最接近项。
3. 摘要需客观描述画面，避免主观臆断。
4. 不要输出构图、星级、质量分、代理建议、标签权重或独立情绪字段。
5. 如果不能读取或分析提供的图片，返回 {{"success": false, "error": "无法分析所提供的图像"}}；不要把错误说明作为正常摘要。
"""
        return {
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "system_prompt_header": system_prompt_header.strip(),
            "vocab_subset": subset.by_group,
            "vocab_warnings": list(subset.warnings),
            "vocab_is_thin": subset.is_thin,
        }

    def apply_tag_normalization(
        self,
        data: Dict,
        *,
        source_path: Optional[str] = None,
        persist_pending: bool = True,
    ) -> Dict:
        """
        对 AI/人工原始分组标签做标签归一（半封闭 + 别名 + 待审）。
        不自动把建议组新词写入标签库；不使用模糊近邻贴词。
        """
        from core.tag_normalize import GroupSpec, group_specs_from_tag_config, normalize_grouped_tags

        if not data:
            return data
        specs = group_specs_from_tag_config(self.tag_config)
        # 合并标签库中的标准词（配置 + DB）
        if self.db and specs:
            merged_specs = []
            for s in specs:
                try:
                    db_names = set(self.db.get_tags(s.id) or [])
                except Exception:
                    db_names = set()
                merged_specs.append(
                    GroupSpec(
                        id=s.id,
                        max_count=s.max_count,
                        ai_expandable=s.ai_expandable,
                        standards=frozenset(set(s.standards) | db_names),
                    )
                )
            specs = merged_specs
        alias_map: Dict[str, str] = {}
        if self.db:
            alias_map.update(self.db.get_synonyms())
        # 兼容 AI 返回扁平 dim 字段或已有 tag_groups
        raw_by_group: Dict[str, Any] = {}
        existing_groups = data.get("tag_groups") if isinstance(data.get("tag_groups"), dict) else {}
        for spec in specs:
            if spec.id in existing_groups and existing_groups[spec.id]:
                raw_by_group[spec.id] = existing_groups[spec.id]
            elif spec.id in data:
                raw_by_group[spec.id] = data.get(spec.id)

        result = normalize_grouped_tags(raw_by_group, specs, alias_map)
        data["tags"] = result.tags
        data["tag_groups"] = result.tag_groups
        data["tags_zh"] = result.tags
        if persist_pending and self.db:
            for p in result.pending:
                self.db.add_pending_tag(p.raw_text, p.group_id, source_path=source_path)
        data["_pending_tags"] = [
            {"raw_text": p.raw_text, "group_id": p.group_id, "status": p.status}
            for p in result.pending
        ]
        return data

    def build_vocab_cache_fingerprint(self) -> str:
        """
        分析 API 缓存键中的词表/提示指纹。
        标准词、别名、tag_config（含组与 prompt）任一变更则指纹变化，避免静默复用旧标签结果。
        """
        import hashlib
        import json

        synonyms: Dict[str, str] = {}
        db_tags: List[tuple] = []
        if self.db:
            try:
                synonyms = {
                    str(k): str(v)
                    for k, v in sorted((self.db.get_synonyms() or {}).items())
                }
            except Exception:
                synonyms = {}
            try:
                detail = self.db.get_tags_detail() or []
                db_tags = sorted(
                    (str(t.get("tag_name") or ""), str(t.get("dimension") or ""))
                    for t in detail
                )
            except Exception:
                db_tags = []
        payload = {
            "tag_config": self.tag_config or {},
            "synonyms": synonyms,
            "db_tags": db_tags,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def validate_video_analysis_result(self, data):
        """业务复核与网关共用配置，避免动态组在下游被误当作协议字段。"""
        group_ids = (group.get('id') for group in (self.tag_config or {}).get('tag_groups', []) if group.get('id'))
        return validate_analysis_result(data, group_ids=group_ids)

    def analyze_video(
        self,
        base64_frames: List[str],
        cache_key: Optional[str] = None,
        *,
        use_cache: bool = True,
    ) -> Optional[Dict]:
        if not base64_frames:
            return None

        validate = self.validate_video_analysis_result

        # use_cache=False：强制重新分析时跳过读缓存，但仍可写回新结果
        context = getattr(self.gateway._tls, "recovery_context", None)
        if context and context.analysis_data is not None:
            try:
                return validate(context.analysis_data)
            except InvalidAnalysisResult:
                context.analysis_data = None
                event('analysis.invalid_cache', source='recovery_context')
        if context:
            route = context.route
            prompts = self.build_analysis_prompts()
            prompt_fp = hashlib.sha256(json.dumps(prompts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
            cache_key = f"{cache_key}_{route_fingerprint(route)}_{prompt_fp}"
            use_cache = use_cache and not context.active
        if use_cache and self.db and cache_key:
            try:
                cached = self.db.get_cache(cache_key)
                if cached is not None:
                    cached = validate(cached)
            except (InvalidAnalysisResult, ValueError, TypeError):
                self.db.delete_cache(cache_key)
                cached = None
                event('analysis.invalid_cache', source='database')
            if cached is not None:
                logger.info("使用 API 响应缓存（按当前词表再归一）")
                tr = getattr(self, "_job_metrics", None)
                if tr is not None:
                    try:
                        tr.record_cache(True, key=cache_key or "")
                    except Exception:
                        pass
                # 键已含词表指纹；命中后再归一，防止极端键碰撞或中间层改写
                data = dict(cached) if isinstance(cached, dict) else cached
                if isinstance(data, dict):
                    data = self.apply_tag_normalization(data, persist_pending=False)
                    if context:
                        import copy
                        context.analysis_data = copy.deepcopy(data)
                    return data
                return cached

        tr = getattr(self, "_job_metrics", None)
        if tr is not None and cache_key:
            try:
                tr.record_cache(False, key=cache_key or "")
            except Exception:
                pass

        # 与设置页预览共用同一条组装链路
        prompts = self.build_analysis_prompts()
        system_prompt = prompts["system_prompt"]
        user_prompt = prompts["user_prompt"]

        content_parts = [{"type": "text", "text": user_prompt}]
        for b64_img in base64_frames:
            content_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64_img}", "detail": "low"}
            })

        # 任务模型路由：视频分类槽
        route = self.resolve_task_route("video_classification")
        model_name = route.get("model") or "gemini-2.0-flash"

        # 执行分析
        data = self._get_api_response(
            model_name, system_prompt, content_parts, task_key="video_classification",
            result_validator=validate,
        )
        
        if data:
            data = validate(data)
            # 归一不在此处写待审：由 _process_single_video 最终路径统一 persist，避免 B 重试重复
            data = self.apply_tag_normalization(data, persist_pending=False)
            if context:
                import copy
                context.analysis_data = copy.deepcopy(data)

            if self.db and cache_key:
                self.db.set_cache(cache_key, data)

        return data

    def recommend_tags(self, current_tags: List[str], limit: int = 5) -> List[Dict]:
        """基于当前标签推荐库内相关标签"""
        if not current_tags:
            return []
        
        # 获取现有库内所有标签
        all_library_tags = []
        if self.db:
            all_library_tags = self.db.get_tags()
        
        system_prompt = "你是一个素材管理专家，请根据用户提供的现有标签，从预设库中推荐最相关的其他标签。"
        user_prompt = f"""
现有标签: {current_tags}
可选库标签: {all_library_tags}

请从中推荐 {limit} 个最相关的标签。
如果你认为有库外非常重要但缺失的标签，也可以建议，但请优先从库中选择。

返回 JSON 格式：
{{
  "recommendations": [
    {{"tag": "标签名", "reason": "推荐理由", "in_library": true/false, "weight": 0.8}}
  ]
}}
"""
        route = self.resolve_task_route("tag_generation")
        model_name = route.get("model") or "gemini-2.0-flash"
        data = self._get_api_response(
            model_name,
            system_prompt,
            [{"type": "text", "text": user_prompt}],
            task_key="tag_generation",
        )

        if data and "recommendations" in data:
            return data["recommendations"]
        return []

    def cluster_cold_start_words(self, words: List[str]):
        """
        词表冷启动：真实 AI 近义分簇 + 归组。
        返回 (clusters, notes)；失败时降级为规则分簇并在 notes 说明。
        """
        from core.tag_ai_assist import (
            COLD_START_AI_CHUNK,
            cold_start_ai_system_prompt,
            cold_start_ai_user_prompt,
            parse_ai_cold_start_clusters,
            rule_cold_start_cluster,
        )
        from core.tag_vocab import ColdStartCluster

        uniq: List[str] = []
        seen = set()
        for w in words or []:
            t = str(w or "").strip()
            if not t or t in seen:
                continue
            seen.add(t)
            uniq.append(t)

        notes: List[str] = []
        if not uniq:
            return [], notes

        route = self.resolve_task_route("tag_generation")
        model_name = route.get("model") or "gemini-2.0-flash"
        system_prompt = cold_start_ai_system_prompt()
        all_clusters: List[ColdStartCluster] = []
        used: Set[str] = set()
        ai_ok_chunks = 0
        ai_fail_chunks = 0

        for i in range(0, len(uniq), COLD_START_AI_CHUNK):
            chunk = uniq[i : i + COLD_START_AI_CHUNK]
            user_prompt = cold_start_ai_user_prompt(chunk)
            data = self._get_api_response(
                model_name,
                system_prompt,
                [{"type": "text", "text": user_prompt}],
                task_key="tag_generation",
            )
            # 必须有非空 clusters 列表才算 AI 成功
            ai_clusters = (
                data.get("clusters")
                if isinstance(data, dict) and isinstance(data.get("clusters"), list)
                else None
            )
            if not ai_clusters:
                ai_fail_chunks += 1
                parsed = rule_cold_start_cluster(chunk)
            else:
                parsed = parse_ai_cold_start_clusters(data, chunk)
                if not parsed:
                    ai_fail_chunks += 1
                    parsed = rule_cold_start_cluster(chunk)
                else:
                    ai_ok_chunks += 1
            for c in parsed:
                if c.standard in used:
                    continue
                aliases = [a for a in (c.aliases or []) if a not in used and a != c.standard]
                for a in aliases:
                    used.add(a)
                used.add(c.standard)
                all_clusters.append(
                    ColdStartCluster(
                        standard=c.standard,
                        aliases=aliases,
                        group_id=c.group_id,
                    )
                )

        # 漏网词
        for w in uniq:
            if w not in used:
                from core.tag_vocab import heuristic_assign_group

                all_clusters.append(
                    ColdStartCluster(standard=w, aliases=[], group_id=heuristic_assign_group(w))
                )
                used.add(w)

        if ai_ok_chunks and not ai_fail_chunks:
            notes.append(f"已使用 AI 近义分簇与归组（模型 {model_name}，{len(uniq)} 词）。")
        elif ai_ok_chunks and ai_fail_chunks:
            notes.append(
                f"部分批次使用 AI 分簇，{ai_fail_chunks} 批失败已降级规则分簇（模型 {model_name}）。"
            )
        else:
            notes.append(
                f"AI 分簇不可用或全部失败，已降级为规则分簇（模型 {model_name}）。"
                "请检查 API 密钥与网络。"
            )
        return all_clusters, notes


class TagProcessor:
    """标签预处理与分类联动逻辑"""
    def __init__(self, settings: Dict, db: Optional[DatabaseManager] = None):
        self.settings = settings
        self.db = db
        self._synonyms_cache = {
            "人": "人物",
            "人类": "人物",
            "景色": "风景",
            "大自然": "自然",
            "电脑": "科技",
            "手机": "科技",
            "办公": "工作",
            "谈话": "交流",
        }
        self.exclude_words = {"视频", "画面", "镜头", "无", "未知"}
        
        # 标签到分类的映射建议
        self.category_mapping = {
            "Aroll": ["人物", "访谈", "主持", "演讲", "对话", "交流"],
            "Broll": ["风景", "空镜", "城市", "自然", "特写", "环境"],
            "美食": ["食物", "烹饪", "餐饮", "蔬菜", "水果"],
            "科技": ["代码", "数码", "电脑", "互联网", "芯片"],
            "动物": ["猫", "狗", "宠物", "野生动物", "飞鸟"],
        }

    def _get_synonyms(self) -> Dict[str, str]:
        """合并硬编码和数据库中的同义词"""
        syns = self._synonyms_cache.copy()
        if self.db:
            db_syns = self.db.get_synonyms()
            syns.update(db_syns)
        return syns

    def process(self, tags: List[str], current_category: str) -> tuple[List[str], str]:
        """清洗标签并建议分类"""
        cleaned_tags = []
        synonyms = self._get_synonyms()
        for tag in tags:
            # 1. 基础清理
            tag = tag.strip().replace("_", "")
            if not tag or tag in self.exclude_words:
                continue
            
            # 2. 处理层级 (如 A/B 转换为 [A, B])
            if "/" in tag:
                parts = [p.strip() for p in tag.split("/") if p.strip()]
                for p in parts:
                    p = synonyms.get(p, p)
                    if p not in cleaned_tags:
                        cleaned_tags.append(p)
                continue

            # 3. 同义词合并
            tag = synonyms.get(tag, tag)
            
            if tag not in cleaned_tags:
                cleaned_tags.append(tag)

        # 4. 分类联动建议
        suggested_category = current_category
        for cat, keywords in self.category_mapping.items():
            if any(kw in "".join(cleaned_tags) for kw in keywords):
                # 只有当当前分类是默认的或不确定时，才进行自动建议
                if current_category in ["Unknown", "Other", "Vlog", "生活"]:
                    suggested_category = cat
                    break
        
        return cleaned_tags[:8], suggested_category # 增加到8个标签以便支持层级

    def suggest_smart_groups(self, tags: List[str]) -> Dict[str, List[str]]:
        """根据标签属性进行智能分组 (AI-Driven)"""
        groups = {
            "场景": [],
            "人物": [],
            "技术": [],
            "情感": [],
            "其他": []
        }
        
        # 预定义的一些映射，用于在 AI 未标注时兜底
        mapping = {
            "场景": ["城市", "自然", "居家", "办公", "室内", "室外", "森林", "海洋", "学校"],
            "人物": ["男性", "女性", "儿童", "老人", "情侣", "家庭", "团队", "人物"],
            "技术": ["特写", "全景", "航拍", "慢动作", "延时", "4K", "对比度", "光影"],
            "情感": ["唯美", "治愈", "悲伤", "喜悦", "震撼", "平静", "紧张"]
        }
        
        for tag in tags:
            found = False
            for group_name, keywords in mapping.items():
                if tag in keywords:
                    groups[group_name].append(tag)
                    found = True
                    break
            if not found:
                groups["其他"].append(tag)
        
        return {k: v for k, v in groups.items() if v}

    def auto_correct_tag(self, tag: str, library: List[str]) -> str:
        """简单的纠错逻辑，基于编辑距离"""
        if not tag:
            return tag
        
        # 如果标签已经在库中，直接返回
        if tag in library:
            return tag
        
        # 简单的编辑距离实现 (Levenshtein)
        def levenshtein(s1, s2):
            if len(s1) < len(s2):
                return levenshtein(s2, s1)
            if not s2:
                return len(s1)
            previous_row = range(len(s2) + 1)
            for i, c1 in enumerate(s1):
                current_row = [i + 1]
                for j, c2 in enumerate(s2):
                    insertions = previous_row[j + 1] + 1
                    deletions = current_row[j] + 1
                    substitutions = previous_row[j] + (c1 != c2)
                    current_row.append(min(insertions, deletions, substitutions))
                previous_row = current_row
            return previous_row[-1]

        best_match = tag
        min_dist = 2 # 降低阈值以提高准确性
        for ref in library:
            dist = levenshtein(tag, ref)
            if dist < min_dist:
                min_dist = dist
                best_match = ref
        
        return best_match

    def check_spelling(self, tags: List[str]) -> Dict[str, str]:
        """
        检查标签拼写，返回 {原始标签: 建议标签} 的映射。
        如果没有建议，则不包含在该字典中。
        """
        if not self.db:
            return {}
        
        library = self.db.get_tags()
        suggestions = {}
        for tag in tags:
            corrected = self.auto_correct_tag(tag, library)
            if corrected != tag:
                suggestions[tag] = corrected
        return suggestions

class FileManager:
    """管理文件 I/O 与索引"""
    
    def __init__(self, db: DatabaseManager, json_path: str = RESULTS_FILE_JSON, csv_path: str = RESULTS_FILE_CSV):
        self.db = db
        self.json_path = json_path
        self.csv_path = csv_path
        self.lock = threading.Lock()

    def scan_videos(self, path: str, progress_callback=None) -> List[str]:
        video_extensions = ('.mp4', '.mov', '.avi', '.mkv', '.m4v', '.flv', '.wmv')
        files_to_process = []
        
        if os.path.isfile(path):
            if path.lower().endswith(video_extensions):
                files_to_process.append(os.path.abspath(path))
        elif os.path.isdir(path):
            for root, _, files in os.walk(path):
                for file in files:
                    if file.lower().endswith(video_extensions):
                        files_to_process.append(os.path.abspath(os.path.join(root, file)))
                if progress_callback:
                    progress_callback(len(files_to_process))
        
        return files_to_process

    def save_results_to_csv(self, videos: List[Dict]):
        try:
            with open(self.csv_path, 'w', newline='', encoding='utf-8-sig') as f:
                writer = csv.writer(f)
                writer.writerow(['文件路径', '文件名', '分类', '摘要', '标签1', '标签2', '标签3', '标签4', '标签5'])
                for r in videos:
                    tags = r.get('tags', [""]*5)
                    if isinstance(tags, str):
                        try: tags = json.loads(tags)
                        except: tags = [tags]
                    if len(tags) < 5: tags += [""] * (5 - len(tags))
                    writer.writerow([r.get('path', ''), r.get('filename', ''), r.get('category', ''), r.get('summary', ''), *tags[:5]])
        except Exception: pass

    @staticmethod
    def sanitize_filename(name: str, max_len: int = 150) -> str:
        invalid_chars = r'[\\/:*?"<>|\x00-\x1f]'
        sanitized = re.sub(invalid_chars, "_", name)
        sanitized = sanitized.replace("\n", " ").replace("\r", " ").strip()
        if len(sanitized) > max_len:
            sanitized = sanitized[:max_len-3] + "..."
        return sanitized

    @staticmethod
    def get_file_index(root_dir: str) -> Dict[str, str]:
        """建立文件索引，用于鲁棒性搜索"""
        index = {}
        for root, _, files in os.walk(root_dir):
            for f in files:
                index[f] = os.path.join(root, f)
                # 同时记录后缀匹配
                if "-" in f:
                    index[f"suffix_{f.split('-')[-1]}"] = os.path.join(root, f)
        return index

# 工作范围：视频扩展名（与 FileManager.scan_videos 保持一致）
WORK_SCOPE_VIDEO_EXTENSIONS = ('.mp4', '.mov', '.avi', '.mkv', '.m4v', '.flv', '.wmv')


def normalize_work_path(path: str) -> str:
    """规范化路径用于比较与去重（绝对路径 + 系统大小写规则）。"""
    return os.path.normcase(os.path.abspath(path))


def is_video_path_in_scope(video_path: str, scope_paths: List[str]) -> bool:
    """
    判定视频路径是否属于工作范围。
    - 范围项为文件：精确匹配
    - 范围项为文件夹：视频位于其下（含任意层子目录）
    - 范围项尚不存在时：按「无扩展名 / 像目录」视为文件夹前缀，否则视为文件精确匹配
    """
    if not video_path or not scope_paths:
        return False
    vp = normalize_work_path(video_path)
    for raw in scope_paths:
        if not raw:
            continue
        sp = normalize_work_path(raw)
        if os.path.isfile(raw):
            if vp == sp:
                return True
            continue
        if os.path.isdir(raw):
            if vp == sp or vp.startswith(sp + os.sep):
                return True
            continue
        # 路径当前不存在：有视频扩展名则按文件，否则按文件夹前缀
        _, ext = os.path.splitext(raw)
        if ext.lower() in WORK_SCOPE_VIDEO_EXTENSIONS:
            if vp == sp:
                return True
        else:
            if vp == sp or vp.startswith(sp + os.sep):
                return True
    return False


def dedupe_scope_paths(paths: List[str]) -> List[str]:
    """去重并规范化工作范围路径列表，保留首次出现顺序与可显示的绝对路径。"""
    seen: Set[str] = set()
    result: List[str] = []
    for p in paths or []:
        if not p or not str(p).strip():
            continue
        abs_p = os.path.abspath(str(p).strip())
        key = os.path.normcase(abs_p)
        if key in seen:
            continue
        seen.add(key)
        result.append(abs_p)
    return result


class VideoOrganizerService:
    @property
    def settings(self):
        return getattr(getattr(self, '_analysis_local', None), 'settings', self._settings)

    @settings.setter
    def settings(self, value):
        self._settings = value
        if not hasattr(self, '_analysis_local'):
            self._analysis_local = threading.local()

    """Core Service Layer: 处理所有业务逻辑"""

    def data_directory_inspection(self):
        if not self._uses_explicit_storage_paths:
            return get_data_directory_inspection()
        return DataDirectoryInspection(
            state=DataDirectoryState.ACTIVE,
            application_directory=os.path.dirname(self._data_paths.root),
            default_root=self._data_paths.root,
            active_root=self._data_paths.root,
            locator_path="",
            message="当前服务使用调用方显式指定的数据目录。",
        )

    def migrate_data_directory(self, target_root: str) -> DataPaths:
        """暂停当前服务的数据库写入后搬迁管理数据。"""
        with STORAGE_IO_LOCK:
            with self.db.lock:
                if self._uses_explicit_storage_paths:
                    source_paths = DataPaths(
                        root=self._data_paths.root,
                        database=self.db.db_path,
                        settings=self._settings_path,
                        tag_config=self._tag_config_path,
                        backups=self._backup_dir,
                        thumbnails=self._thumbnail_dir,
                        results_json=self._results_json_path,
                        results_csv=self._results_csv_path,
                    )
                    manager = DataDirectoryManager(
                        application_directory=os.path.dirname(source_paths.root)
                    )
                    return manager.migrate_root(
                        source_root=source_paths.root,
                        target_root=target_root,
                        source_paths=source_paths,
                    )
                return migrate_data_directory(target_root)

    @staticmethod
    def inspect_startup_upgrade(
        *,
        db_path: Optional[str] = None,
        results_json: Optional[str] = None,
        include_import_report: bool = True,
    ):
        """服务层启动前检查；可选择仅做无需全量读取的启动探测。"""
        active_paths, settings_path, tag_config_path, backup_dir = _resolve_storage_paths(
            db_path=db_path,
            results_json=results_json,
        )
        database_path = db_path if db_path is not None else active_paths.database
        json_path = results_json if results_json is not None else active_paths.results_json
        coordinator = StartupUpgradeCoordinator(
            database_path=database_path,
            json_path=json_path,
            backup_dir=backup_dir,
            settings_path=settings_path,
            tag_config_path=tag_config_path,
        )
        return coordinator.inspect(include_import_report=include_import_report)

    @staticmethod
    def run_startup_upgrade(
        *,
        confirmed: bool,
        db_path: Optional[str] = None,
        results_json: Optional[str] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
    ):
        """服务层显式执行一次旧 JSON 首次导入。"""
        active_paths, settings_path, tag_config_path, backup_dir = _resolve_storage_paths(
            db_path=db_path,
            results_json=results_json,
        )
        database_path = db_path if db_path is not None else active_paths.database
        json_path = results_json if results_json is not None else active_paths.results_json
        coordinator = StartupUpgradeCoordinator(
            database_path=database_path,
            json_path=json_path,
            backup_dir=backup_dir,
            settings_path=settings_path,
            tag_config_path=tag_config_path,
        )
        return coordinator.execute(confirmed=confirmed, on_progress=on_progress)
    
    def __init__(
        self,
        settings: Optional[Dict] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
        db_path: Optional[str] = None,
        results_json: Optional[str] = None,
        results_csv: Optional[str] = None,
        startup_upgrade_confirmed: Optional[bool] = None,
    ):
        (
            storage_paths,
            settings_path,
            tag_config_path,
            backup_dir,
        ) = _resolve_storage_paths(
            db_path=db_path,
            results_json=results_json,
            results_csv=results_csv,
        )
        effective_db_path = db_path if db_path is not None else storage_paths.database
        effective_json_path = (
            results_json if results_json is not None else storage_paths.results_json
        )
        effective_csv_path = (
            results_csv if results_csv is not None else storage_paths.results_csv
        )
        recovery_manager = StorageBackupManager(
            database_path=effective_db_path,
            settings_path=settings_path,
            tag_config_path=tag_config_path,
            backup_dir=backup_dir,
        )
        try:
            recovery_manager.recover_pending_restore()
        except StorageBackupError:
            logger.exception("检测到未完成的管理数据恢复，无法安全启动。")
            raise

        startup_upgrade = StartupUpgradeCoordinator(
            database_path=effective_db_path,
            json_path=effective_json_path,
            backup_dir=backup_dir,
            settings_path=settings_path,
            tag_config_path=tag_config_path,
        )
        upgrade_result = startup_upgrade.inspect()
        if upgrade_result.status == UpgradeStatus.NEEDS_CONFIRMATION:
            if startup_upgrade_confirmed is None:
                raise StartupUpgradeError(upgrade_result)
            upgrade_result = startup_upgrade.execute(
                confirmed=startup_upgrade_confirmed,
                on_progress=on_progress,
            )
        if upgrade_result.status in {
            UpgradeStatus.FAILED,
            UpgradeStatus.CANCELLED,
        }:
            raise StartupUpgradeError(upgrade_result)

        self._database_path = effective_db_path
        self._settings_path = settings_path
        self._tag_config_path = tag_config_path
        self._backup_dir = backup_dir
        self._results_json_path = effective_json_path
        self._results_csv_path = effective_csv_path
        self._data_paths = storage_paths
        self._uses_explicit_storage_paths = any(
            value is not None for value in (db_path, results_json, results_csv)
        )
        self._thumbnail_dir = storage_paths.thumbnails
        self.db = DatabaseManager(effective_db_path)
        self.recovery_store = RecoveryStore(self.db)
        self.recovery_store.interrupt()
        self._analysis_run_lock = threading.Lock()
        if not self._uses_explicit_storage_paths:
            _service_data_manager().mark_database_initialized(storage_paths.root)
        self.catalog = VideoCatalog(self.db)
        self.settings = (
            settings
            if settings is not None
            else SettingsManager.load_settings(
                self.db,
                settings_path=self._settings_path,
            )
        )
        self.tag_config = self.load_tag_config()
        self.on_log = on_log or (lambda m: print(m))
        self.on_progress = on_progress or (lambda c, t: None)
        # 结构化分析进度快照（dict）；UI 优先消费
        self.on_analysis_snapshot: Callable[[Dict], None] = lambda _s: None
        self._analysis_cancel = threading.Event()
        self._progress_lock = threading.Lock()
        # GUI 进度/日志限流，避免大批量分析时信号淹没主线程
        self._snapshot_emit_lock = threading.Lock()
        self._last_snapshot_emit_mono = 0.0
        self._snapshot_min_interval_sec = 0.35
        self._ui_log_lock = threading.Lock()
        self._last_ui_log_mono = 0.0
        self._ui_log_min_interval_sec = 0.5
        # OpenCV 抽帧全局闸门：与 max_workers 解耦，防止 50 路同时解码 4K 卡死整机
        ep = int(
            SettingsManager.get_setting(self.settings, "processing.extract_parallel", 4)
            or 4
        )
        ep = max(1, min(ep, 512))
        self._extract_parallel = ep
        self._extract_sem = threading.Semaphore(ep)
        self._extract_active = 0
        self._extract_peak = 0
        self._xmp_ctx_cache = None
        self._xmp_ctx_lock = threading.Lock()
        self._last_rollback_result = None
        # 测试可注入：跳过真实 sleep
        self._retry_sleeper: Optional[Callable[[float], None]] = None
        self.processor = VideoProcessor(self._thumbnail_dir)
        from core.media_registry import MediaRegistry
        from core.processing_queue import ProcessingQueue
        self.media_registry = MediaRegistry(self.db, hasher=lambda path: self.processor.get_file_hash(path))
        self.processing_queue = ProcessingQueue()
        self._file_operation_lock = threading.RLock()
        self.ai = AIHandler(self.settings, self.db, self.tag_config)
        self.ai.analysis_cancel_event = self._analysis_cancel
        self.tag_processor = TagProcessor(self.settings, self.db)
        self.file_manager = FileManager(self.db, effective_json_path, effective_csv_path)
        
        # V4.0: L1 内存缓存 (三级缓存架构之一)
        # 仅在「完整全库加载」后可直接返回；分析过程中禁止用零散写入冒充全库
        self._memory_cache = {}
        self._memory_cache_complete = False
        self._cache_lock = threading.Lock()
        # 工作范围：当前工作台呈现与处理的路径集合（文件 + 文件夹）
        self._work_scope_paths: List[str] = []
        # 从工作范围「移出」的视频路径（规范化），即使仍落在文件夹范围内也不再呈现
        self._work_scope_exclusions: Set[str] = set()
        # S4：废除中转池 — 启动时将 pool/未分组标准词降为待审（不碰视频 tags 字符串）
        try:
            self.migrate_pool_standard_tags_to_pending()
        except Exception as e:
            logger.warning(f"pool→待审迁移跳过: {e}")

    def reload_ai_from_settings(self) -> None:
        """设置保存后：同步 AI 客户端与依赖 settings 的处理器。"""
        try:
            from core.model_providers import ensure_providers
            ensure_providers(self.settings)
        except Exception:
            pass
        if hasattr(self, "ai") and self.ai is not None:
            self.ai.settings = self.settings
            if hasattr(self.ai, "reload_client"):
                self.ai.reload_client()
        if hasattr(self, "tag_processor") and self.tag_processor is not None:
            self.tag_processor.settings = self.settings

    def test_ai_connection(self, task_key: str = "video_classification") -> Dict:
        """测试指定任务模型路由的连接，不保存设置或暴露凭据。"""
        if not hasattr(self, "ai") or self.ai is None:
            raise RuntimeError("AI 引擎尚未初始化")
        return self.ai.test_connection(task_key)

    def reload_ai_client(self):
        """设置保存后：让 AI 客户端使用最新 api.key / base_url。"""
        try:
            from core.model_providers import ensure_providers
            ensure_providers(self.settings)
        except Exception:
            pass
        if hasattr(self, "ai") and self.ai is not None:
            # 保证 handler 引用同一 settings 对象
            self.ai.settings = self.settings
            if hasattr(self.ai, "reload_client"):
                self.ai.reload_client()
        if hasattr(self, "tag_processor") and self.tag_processor is not None:
            self.tag_processor.settings = self.settings

            self.tag_processor.settings = self.settings

    # --- 工作范围 (Work Scope) ---

    def get_work_scope_paths(self) -> List[str]:
        """返回当前工作范围路径列表（副本）。"""
        return list(self._work_scope_paths)

    def set_work_scope_paths(
        self,
        paths: List[str],
        *,
        scan: bool = True,
        clear_exclusions: bool = True,
    ) -> Dict[str, Any]:
        """
        整份替换工作范围。
        scan=True 时扫描范围内视频并入库：新文件登记为未分析(pending)，已存在不覆盖分析结果。
        clear_exclusions=True：清空「移出工作范围」排除集（浏览替换时应 True；累加时应 False）。
        """
        self._work_scope_paths = dedupe_scope_paths(paths)
        if clear_exclusions:
            self._work_scope_exclusions = set()
        else:
            # 累加后：若排除路径已不在任何范围项下，可保留；仍在范围内的继续排除
            if not hasattr(self, "_work_scope_exclusions"):
                self._work_scope_exclusions = set()
        registered: List[str] = []
        if scan:
            registered = self.scan_and_register_work_scope()
        self.persist_work_scope_if_enabled()
        return {
            "paths": list(self._work_scope_paths),
            "registered": registered,
        }

    def replace_work_scope(self, paths: List[str], *, scan: bool = True) -> Dict[str, Any]:
        """set_work_scope_paths 的别名（语义：浏览确认 = 整份替换）。"""
        return self.set_work_scope_paths(paths, scan=scan, clear_exclusions=True)

    def append_work_scope(self, paths: List[str], *, scan: bool = True) -> Dict[str, Any]:
        """累加路径到当前工作范围（去重），可选扫盘入库；保留已移出排除集。"""
        combined = list(self._work_scope_paths) + list(paths or [])
        return self.set_work_scope_paths(combined, scan=scan, clear_exclusions=False)

    def is_path_in_work_scope(self, video_path: str) -> bool:
        """视频路径是否落在当前工作范围内（排除已移出的路径）。"""
        if not video_path:
            return False
        try:
            np = normalize_work_path(video_path)
        except Exception:
            np = video_path
        if np in getattr(self, "_work_scope_exclusions", set()):
            return False
        return is_video_path_in_scope(video_path, self._work_scope_paths)

    def resolve_operation_target_paths(
        self,
        selected_paths: Optional[List[str]] = None,
        visible_paths: Optional[List[str]] = None,
        *,
        scope_paths: Optional[List[str]] = None,
        checked_paths: Optional[List[str]] = None,
    ) -> List[str]:
        """
        解析批量操作目标路径（对接 core.operation_targets）。

        新语义（UI 推荐）：
        - selected_paths：列表选中（可空 / None）
        - visible_paths：当前可见列表路径
        - scope_paths：工作台传入工作范围内路径；素材库传 None 或不传

        旧语义兼容（test_ops_filter_scope / 仅传 checked）：
        - 仅传 selected_paths/checked_paths 且未传 visible_paths
          → 视为旧「勾选 ∩ 工作范围」：无选中则可见=范围内全部
        - 工作范围为空 → []
        """
        from core.operation_targets import resolve_operation_target_paths as resolve_pure

        selected = selected_paths if selected_paths is not None else checked_paths

        # 旧签名：resolve_operation_target_paths() / ([paths]) / (None)
        if visible_paths is None and scope_paths is None:
            if not getattr(self, "_work_scope_paths", None):
                return []
            in_scope = self.get_videos_in_work_scope()
            scope_list = [v.get("path") for v in in_scope if v.get("path")]
            # None/空选中 → 可见=范围内全部；有选中 → 与范围求交
            return resolve_pure(selected, scope_list, scope_paths=scope_list)

        # 新签名：UI 显式传入 visible（scope 可选）
        vis = list(visible_paths or [])
        if scope_paths is not None:
            scope_list = list(scope_paths)
            # 工作台：范围为空时不操作
            if not scope_list and not getattr(self, "_work_scope_paths", None):
                return []
            return resolve_pure(selected, vis, scope_paths=scope_list)
        return resolve_pure(selected, vis, scope_paths=None)

    def resolve_operation_target_snapshot(
        self,
        selected_paths: Optional[List[str]] = None,
        visible_paths: Optional[List[str]] = None,
        *,
        scope_paths: Optional[List[str]] = None,
        checked_paths: Optional[List[str]] = None,
    ):
        """解析一次批量操作的稳定目标快照，供摘要、确认和执行共用。"""
        from core.operation_targets import resolve_operation_target_snapshot as snapshot_pure

        selected = selected_paths if selected_paths is not None else checked_paths

        # 与 resolve_operation_target_paths 保持旧调用方兼容。
        if visible_paths is None and scope_paths is None:
            if not getattr(self, "_work_scope_paths", None):
                return snapshot_pure(selected, [], scope_paths=[])
            in_scope = self.get_videos_in_work_scope()
            scope_list = [v.get("path") for v in in_scope if v.get("path")]
            return snapshot_pure(selected, scope_list, scope_paths=scope_list)

        vis = list(visible_paths or [])
        if scope_paths is not None:
            scope_list = list(scope_paths)
            if not scope_list and not getattr(self, "_work_scope_paths", None):
                return snapshot_pure(selected, vis, scope_paths=[])
            return snapshot_pure(selected, vis, scope_paths=scope_list)
        return snapshot_pure(selected, vis, scope_paths=None)

    def get_videos_for_operation(
        self,
        selected_paths: Optional[List[str]] = None,
        visible_paths: Optional[List[str]] = None,
        *,
        scope_paths: Optional[List[str]] = None,
        checked_paths: Optional[List[str]] = None,
    ) -> List[Dict]:
        """操作目标视频记录。工作台默认 ⊆ 工作范围；素材库可无 scope。"""
        targets = set(
            normalize_work_path(p)
            for p in self.resolve_operation_target_paths(
                selected_paths,
                visible_paths,
                scope_paths=scope_paths,
                checked_paths=checked_paths,
            )
        )
        if not targets:
            return []
        # 有工作范围约束时从范围内取记录，否则从全库
        if scope_paths is not None or (
            visible_paths is None and scope_paths is None
        ):
            pool = self.get_videos_in_work_scope()
        else:
            pool = self.get_all_videos()
        return [
            v
            for v in pool
            if normalize_work_path(v.get("path", "")) in targets
        ]

    def persist_work_scope_if_enabled(self) -> None:
        """若开启「记住上次工作范围」，把当前路径与移出排除集写入 settings。"""
        prefs = self.settings.setdefault("ui_preferences", {})
        if not prefs.get("remember_work_scope"):
            return
        prefs["last_work_scope"] = list(self._work_scope_paths)
        prefs["last_work_scope_exclusions"] = list(
            getattr(self, "_work_scope_exclusions", set()) or set()
        )
        try:
            SettingsManager.save_settings(self.settings, self.db)
        except Exception as e:
            logger.warning(f"保存工作范围失败: {e}")

    def restore_work_scope_if_enabled(self, *, scan: bool = True) -> bool:
        """启动时若开启记住范围则恢复路径与排除集；成功返回 True。
        scan=False 时仅恢复路径（供 GUI 后台扫盘，避免启动卡死）。
        """
        prefs = self.settings.get("ui_preferences", {}) or {}
        if not prefs.get("remember_work_scope"):
            return False
        paths = prefs.get("last_work_scope") or []
        if not paths:
            return False
        exclusions = prefs.get("last_work_scope_exclusions") or []
        self.set_work_scope_paths(list(paths), scan=scan, clear_exclusions=True)
        # 恢复「移出工作范围」排除（在替换清排除之后写回）
        restored: Set[str] = set()
        for p in exclusions:
            if not p:
                continue
            try:
                restored.add(normalize_work_path(p))
            except Exception:
                restored.add(str(p))
        self._work_scope_exclusions = restored
        self.persist_work_scope_if_enabled()
        return True

    @traced('catalog.scan')
    def scan_and_register_work_scope(self, progress_callback=None) -> List[str]:
        """
        扫描当前工作范围内的视频文件并入库。
        - 尚不在库：登记为 status=pending（未分析）
        - 已在库：保留既有分析结果，不覆盖
        返回本次新登记的路径列表。
        完整指纹有界并行、批量登记，缩略图独立有界解码。
        """
        from core.scan_progress import ScanProgress
        progress = ScanProgress(progress_callback)
        progress.emit('discovery', force=True)
        registered: List[str] = []
        if not self._work_scope_paths:
            progress.emit('complete', percent=1000, force=True)
            self._last_scan_result = dict(progress.snapshot)
            return registered

        candidates: List[Dict] = []
        for scope_path in self._work_scope_paths:
            try:
                if progress_callback:
                    base_count = len(candidates)
                    found = self.file_manager.scan_videos(scope_path, progress_callback=lambda count:
                        progress.emit('discovery', base_count + count, files_found=base_count + count))
                else:
                    found = self.file_manager.scan_videos(scope_path)
            except Exception as e:
                logger.warning(f"扫描工作范围失败 {scope_path}: {e}")
                progress.counts['error_count'] += 1
                continue
            for video_path in found:
                abs_path = os.path.abspath(video_path)
                candidates.append(
                    {
                        "path": abs_path,
                        "filename": os.path.basename(abs_path),
                        "status": "pending",
                        "tags": [],
                        "category": None,
                        "summary": None,
                        "tag_groups": {},
                    }
                )

        paths = list(dict.fromkeys(row['path'] for row in candidates))
        total = len(paths)
        progress.emit('history', percent=50, force=True, files_found=total)
        self.refresh_pending_media_fingerprints(progress=lambda done, count:
            progress.emit('history', done, count))
        completed_work = {'fingerprint': 0, 'register': 0}
        def registration_progress(phase, done, count):
            completed_work[phase] = done
            progress.emit(phase, done, count,
                percent=50 + 700 * sum(completed_work.values()) / max(1, 2 * total))

        extract_workers = max(1, min(int(SettingsManager.get_setting(
            self.settings, 'processing.extract_workers', 100) or 100), 16))
        target_size = SettingsManager.get_setting(self.settings, 'processing.target_size', 512)

        def verify_snapshot(rec):
            stat = os.stat(rec['path'])
            if (stat.st_size, stat.st_mtime_ns) != (rec['file_size'], rec['file_mtime_ns']):
                raise OSError('缩略图生成期间素材发生变化，等待重新扫描')

        def _thumb_one(rec):
            try:
                verify_snapshot(rec)
                thumb = self.processor.extract_thumbnail(rec['path'], target_size=target_size,
                    thumbnails_dir=self._thumbnail_dir)
                verify_snapshot(rec)
                return rec, thumb
            except Exception as exc:
                logger.warning(f"入库缩略图失败 {rec['path']}: {exc}")
                return rec, None

        with ThreadPoolExecutor(max_workers=extract_workers) as executor:
            futures = []

            def committed_batch(items):
                # 此处事务已经提交；下一批完整哈希与本批独立解码重叠。
                self.invalidate_video_memory_cache()
                for rec, is_new in items:
                    progress.counts['new_count'] += int(is_new)
                    progress.counts['duplicate_count'] += int(bool(rec.get('duplicate_of')))
                    if not rec.get('duplicate_of') and rec.get('fingerprint_state') == 'verified' \
                            and not rec.get('thumbnail'):
                        futures.append(executor.submit(contextual(in_context),
                            {'item_id': register_private_path(rec['path'])}, _thumb_one, rec))

            batch = self.media_registry.register_many(paths, source='manual',
                progress=registration_progress, on_batch=committed_batch)
            registered = [row['path'] for row, is_new in batch['items'] if is_new]
            for error in batch['errors']:
                self.log(f"入库等待文件可读取：{error['path']}：{error['reason']}")
            progress.counts.update(new_count=len(registered),
                duplicate_count=sum(bool(row.get('duplicate_of')) for row, _ in batch['items']),
                error_count=progress.counts['error_count'] + len(batch['errors']))
            progress.emit('thumbnail', 0, len(futures), percent=750, force=True)
            writes = []
            for done, future in enumerate(as_completed(futures), 1):
                rec, thumb = future.result()
                if thumb:
                    try:
                        verify_snapshot(rec)
                    except OSError:
                        thumb = None
                if thumb:
                    writes.append((rec, thumb))
                else:
                    progress.counts['error_count'] += 1
                if len(writes) >= 64 or done == len(futures):
                    with self.db.lock, self.db._managed_connection() as conn:
                        # 先取得 SQLite 写锁，再核实素材；不能在等待其它进程提交前核实。
                        conn.execute('BEGIN IMMEDIATE')
                        updates = []
                        for record, thumbnail in writes:
                            try:
                                verify_snapshot(record)
                            except OSError:
                                progress.counts['error_count'] += 1
                                continue
                            updates.append((self.db._thumbnail_storage_reference(thumbnail),
                                record['id'], record['content_version'], record['path']))
                        conn.executemany('UPDATE videos SET thumbnail=? WHERE id=? AND content_version=? '
                            'AND path=? AND duplicate_of IS NULL', updates)
                    writes.clear()
                progress.emit('thumbnail', done, len(futures),
                    percent=750 + 240 * done / len(futures), force=done == len(futures))

        if registered:
            # 新入库后让下次 get_all_videos 从 DB 刷新完整记录
            self.invalidate_video_memory_cache()
            self.log(f"工作范围扫盘：新登记 {len(registered)} 个未分析视频。")
        progress.emit('complete', total, total, percent=1000, force=True)
        self._last_scan_result = dict(progress.snapshot)
        return registered

    def refresh_pending_media_fingerprints(self, progress=None):
        """在批次边界补齐历史指纹，并同步失效可能过期的全库缓存。"""
        changed = self.media_registry.index_existing(progress=progress, force=True)
        if changed:
            self.invalidate_video_memory_cache()
        return changed

    def filter_processable_paths(
        self, paths, *, record_discovery=False, refresh_pending=True
    ):
        """所有内容处理入口共用的全库去重门禁，强制分析也不能绕过。"""
        paths = list(dict.fromkeys(path for path in paths if path))
        verified = {}
        if record_discovery:
            for path in paths:
                if os.path.isfile(path):
                    try:
                        row = self.media_registry.register(path, source='manual', index_existing=False)
                        verified[path] = (row['file_size'], row['file_mtime_ns'], row['id'])
                    except OSError:
                        pass
        if refresh_pending:
            self.refresh_pending_media_fingerprints()
        result = self.media_registry.eligible_paths(paths, force_index=False, verified=verified)
        self._last_duplicate_skipped = len(paths) - len(result)
        if self._last_duplicate_skipped:
            self.log(f"去重检查：跳过 {self._last_duplicate_skipped} 项重复副本或内容变化待核对素材。")
        return result

    def filter_processable_rows(self, rows):
        allowed = set(self.filter_processable_paths([row['path'] for row in rows if row.get('path')]))
        return [row for row in rows if row.get('path') in allowed]

    def query_video_page(
        self,
        filter_params: Optional[Dict[str, Any]] = None,
        *,
        scope_paths: Optional[List[str]] = None,
        offset: int = 0,
        limit: int = 100,
        order_by: str = "timestamp",
        descending: bool = True,
    ):
        """Query a bounded list page without loading full video records."""
        query = VideoQuery.from_filter_params(
            filter_params,
            scope_paths=scope_paths,
            excluded_paths=(
                list(getattr(self, "_work_scope_exclusions", set()) or set())
                if scope_paths is not None else []
            ),
            order_by=order_by,
            descending=descending,
        )
        return self.catalog.list_page(query, offset=offset, limit=limit)

    def count_videos_for_query(
        self,
        filter_params: Optional[Dict[str, Any]] = None,
        *,
        scope_paths: Optional[List[str]] = None,
        order_by: str = "timestamp",
        descending: bool = True,
    ) -> int:
        """Count all rows matching a list query, independent of pagination."""
        query = VideoQuery.from_filter_params(
            filter_params,
            scope_paths=scope_paths,
            excluded_paths=(
                list(getattr(self, "_work_scope_exclusions", set()) or set())
                if scope_paths is not None else []
            ),
            order_by=order_by,
            descending=descending,
        )
        return self.catalog.count(query)

    def resolve_visible_video_paths(
        self,
        filter_params: Optional[Dict[str, Any]] = None,
        *,
        scope_paths: Optional[List[str]] = None,
        order_by: str = "timestamp",
        descending: bool = True,
    ) -> List[str]:
        """Resolve every visible path for operation targets, not only loaded rows."""
        query = VideoQuery.from_filter_params(
            filter_params,
            scope_paths=scope_paths,
            excluded_paths=(
                list(getattr(self, "_work_scope_exclusions", set()) or set())
                if scope_paths is not None else []
            ),
            order_by=order_by,
            descending=descending,
        )
        return self.catalog.resolve_visible_paths(query)

    def get_work_scope_video_paths(self) -> List[str]:
        """Resolve work-scope paths with a narrow SQL projection."""
        if not self._work_scope_paths:
            return []
        return self.resolve_visible_video_paths({}, scope_paths=list(self._work_scope_paths))

    def get_video_detail(self, path: str) -> Optional[Dict[str, Any]]:
        """Load a complete video row only when a detail view needs it."""
        return self.catalog.get_detail(path)

    def get_videos_in_work_scope(self) -> List[Dict]:
        """已入库且属于当前工作范围的视频；空范围返回空列表。"""
        if not self._work_scope_paths:
            return []
        videos = self.get_all_videos()
        return [v for v in videos if self.is_path_in_work_scope(v.get("path", ""))]

    def clear_work_scope(self) -> None:
        """清空工作范围（不删库内记录）。"""
        self._work_scope_paths = []
        self._work_scope_exclusions = set()
        self.persist_work_scope_if_enabled()

    def _list_standard_tag_names(self) -> List[str]:
        standards: List[str] = []
        for g in (self.tag_config or {}).get("tag_groups") or []:
            for t in g.get("tags") or []:
                n = t.get("name") if isinstance(t, dict) else t
                if n:
                    standards.append(str(n).strip())
        return standards

    def _tag_group_ids(self) -> List[str]:
        out: List[str] = []
        for g in (self.tag_config or {}).get("tag_groups") or []:
            gid = str(g.get("id") or "").strip()
            if gid and gid.lower() != "pool":
                out.append(gid)
        return out

    def get_tag_ai_prompt(self, key: str) -> str:
        from core.tag_ai_assist import DEFAULT_TAG_AI_PROMPTS

        store = (self.settings or {}).get("tag_ai_prompts")
        if isinstance(store, dict) and str(store.get(key) or "").strip():
            return str(store.get(key)).strip()
        return DEFAULT_TAG_AI_PROMPTS.get(key, "")

    def set_tag_ai_prompt(self, key: str, text: str) -> None:
        if "tag_ai_prompts" not in self.settings or not isinstance(
            self.settings.get("tag_ai_prompts"), dict
        ):
            self.settings["tag_ai_prompts"] = {}
        self.settings["tag_ai_prompts"][key] = (text or "").strip()

    def set_group_local_prompt(self, group_id: str, local_prompt: str) -> None:
        gid = str(group_id or "").strip()
        for g in (self.tag_config or {}).get("tag_groups") or []:
            if str(g.get("id") or "").strip() == gid:
                rules = g.setdefault("rules", {})
                if not isinstance(rules, dict):
                    rules = {}
                    g["rules"] = rules
                rules["local_prompt"] = local_prompt or ""
                self.save_tag_config(self.tag_config)
                return

    def get_group_local_prompts(self) -> List[Dict[str, str]]:
        rows: List[Dict[str, str]] = []
        for g in (self.tag_config or {}).get("tag_groups") or []:
            gid = str(g.get("id") or "").strip()
            if not gid or gid.lower() == "pool":
                continue
            rules = g.get("rules") if isinstance(g.get("rules"), dict) else {}
            rows.append(
                {
                    "id": gid,
                    "name": str(g.get("name") or gid),
                    "local_prompt": str(rules.get("local_prompt") or ""),
                }
            )
        return rows

    def _call_tag_ai_json(self, task_key: str, system_prompt: str, user_prompt: str):
        """标签库 AI：经任务路由调模型；失败返回 None。"""
        if not hasattr(self, "ai") or self.ai is None:
            return None
        try:
            return self.ai._get_api_response(
                "",
                system_prompt,
                [{"type": "text", "text": user_prompt}],
                task_key=task_key,
            )
        except Exception as e:
            logger.warning(f"标签库 AI 调用失败 ({task_key}): {e}")
            return None

    def suggest_pending_tag(
        self,
        pending_row: Dict,
        *,
        suggest_fn=None,
        use_model: bool = True,
    ):
        """待审词 AI/规则建议（不写库）。默认先模型，失败降级规则。"""
        from core.tag_ai_assist import (
            parse_pending_ai_response,
            pending_ai_user_prompt,
            rule_pending_suggestion,
        )

        standards = self._list_standard_tag_names()
        if suggest_fn is not None:
            return suggest_fn(pending_row, standards)

        if use_model:
            system = self.get_tag_ai_prompt("pending_tag_ai")
            user = pending_ai_user_prompt(pending_row, standards)
            data = self._call_tag_ai_json("pending_tag_ai", system, user)
            parsed = parse_pending_ai_response(data, pending_row, standards)
            if parsed is not None:
                return parsed

        return rule_pending_suggestion(pending_row, standards)

    def batch_suggest_pending_tags(
        self,
        pending_rows: Optional[List[Dict]] = None,
        *,
        use_model: bool = True,
    ) -> List:
        """批量待审建议（不写库）。"""
        if pending_rows is None:
            if self.db and hasattr(self.db, "list_pending_tags"):
                pending_rows = self.db.list_pending_tags(status="pending") or []
            else:
                pending_rows = []
        return [
            self.suggest_pending_tag(row, use_model=use_model)
            for row in (pending_rows or [])
        ]

    def apply_pending_suggestion(self, suggestion, *, confirm: bool = True) -> bool:
        """确认后应用待审建议；confirm=False 时拒绝写库（测试用）。"""
        if not confirm or suggestion is None:
            return False

        def _get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            if hasattr(obj, key):
                return getattr(obj, key)
            return default

        action = _get(suggestion, "action")
        pid = _get(suggestion, "pending_id")
        if action == "discard":
            return self.resolve_pending_tag(pid, "discard")
        if action == "link_alias":
            std = _get(suggestion, "recommended_standard")
            return self.resolve_pending_tag(pid, "link_alias", standard_tag=std)
        if action == "approve_standard":
            gid = _get(suggestion, "recommended_group_id") or _get(suggestion, "group_id")
            return self.resolve_pending_tag(pid, "approve_standard", group_id=gid)
        return False

    def apply_pending_suggestions_selected(
        self, suggestions, *, confirm: bool = True
    ) -> Dict[str, Any]:
        """批量应用选中的待审建议。"""
        if not confirm:
            return {
                "ok": False,
                "applied": 0,
                "failed": 0,
                "total": 0,
                "message": "未确认，未写库",
            }
        items = list(suggestions or [])
        applied = 0
        failed = 0
        for sug in items:
            if self.apply_pending_suggestion(sug, confirm=True):
                applied += 1
            else:
                failed += 1
        return {
            "ok": failed == 0,
            "applied": applied,
            "failed": failed,
            "total": len(items),
            "message": (
                f"成功 {applied}，失败 {failed}"
                if failed
                else f"已应用 {applied} 条"
            ),
        }

    def audit_synonyms(self, *, audit_fn=None, use_model: bool = True):
        """近义巡检：默认模型，失败规则降级（不写库）。"""
        from core.tag_ai_assist import (
            parse_synonym_ai_response,
            rule_synonym_audit,
            synonym_ai_user_prompt,
        )

        standards = self._list_standard_tag_names()
        if audit_fn is not None:
            return audit_fn(standards)

        if use_model:
            system = self.get_tag_ai_prompt("synonym_audit")
            user = synonym_ai_user_prompt(standards)
            data = self._call_tag_ai_json("synonym_audit", system, user)
            parsed = parse_synonym_ai_response(data, standards)
            if parsed:
                return parsed

        return rule_synonym_audit(standards)

    def suggest_standard_tag_assist(
        self,
        tag_name: str,
        current_group_id: str = "",
        *,
        assist_fn=None,
        use_model: bool = True,
    ):
        """标准词 AI 助手：别名 + 改组建议（不写库）。"""
        from core.tag_ai_assist import (
            parse_standard_tag_ai_response,
            rule_standard_tag_assist,
            standard_tag_ai_user_prompt,
        )

        name = str(tag_name or "").strip()
        gid = str(current_group_id or "").strip()
        if not gid:
            for g in (self.tag_config or {}).get("tag_groups") or []:
                for t in g.get("tags") or []:
                    n = t.get("name") if isinstance(t, dict) else t
                    if str(n).strip() == name:
                        gid = str(g.get("id") or "custom")
                        break
        if not gid:
            gid = "custom"

        existing_aliases: List[str] = []
        if self.db and hasattr(self.db, "get_synonyms"):
            for alias, std in (self.db.get_synonyms() or {}).items():
                if str(std).strip() == name:
                    existing_aliases.append(str(alias).strip())

        standards = self._list_standard_tag_names()
        if assist_fn is not None:
            return assist_fn(name, gid, standards, existing_aliases)

        if use_model:
            system = self.get_tag_ai_prompt("standard_tag_ai")
            user = standard_tag_ai_user_prompt(name, gid, existing_aliases)
            data = self._call_tag_ai_json("standard_tag_ai", system, user)
            parsed = parse_standard_tag_ai_response(
                data, name, gid, standard_tags=standards
            )
            if parsed is not None:
                return parsed

        return rule_standard_tag_assist(name, gid, standards, existing_aliases)

    def apply_standard_tag_assist(
        self,
        suggestion,
        *,
        apply_aliases: bool = True,
        apply_regroup: bool = True,
        confirm: bool = True,
    ) -> Dict[str, Any]:
        """确认后应用标准词助手：挂别名 / 标签移动。"""
        if not confirm or suggestion is None:
            return {"ok": False, "message": "未确认，未写库"}

        def _get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            return getattr(obj, key, default)

        name = str(_get(suggestion, "tag_name") or "").strip()
        if not name:
            return {"ok": False, "message": "无标准词名"}

        standards = set(self._list_standard_tag_names())
        aliases_added = 0
        aliases_skipped = 0
        if apply_aliases:
            for a in _get(suggestion, "suggested_aliases") or []:
                al = str(a).strip()
                if not al or al == name:
                    continue
                # 其它标准词不得挂为别名（避免双身份；合并走近义巡检）
                if al in standards:
                    aliases_skipped += 1
                    logger.warning(f"跳过标准词当别名: {al}（请走近义巡检合并）")
                    continue
                try:
                    self.db.add_synonym(name, al)
                    aliases_added += 1
                except Exception as e:
                    logger.warning(f"挂别名失败 {al}->{name}: {e}")

        moved = False
        rg = _get(suggestion, "recommended_group_id")
        if apply_regroup and rg and str(rg).strip() != str(_get(suggestion, "current_group_id") or ""):
            try:
                if hasattr(self, "move_tag_to_group"):
                    moved = bool(self.move_tag_to_group(name, str(rg).strip()))
                else:
                    moved = self._move_standard_tag_group(name, str(rg).strip())
            except Exception as e:
                logger.warning(f"标签移动失败 {name}: {e}")

        return {
            "ok": True,
            "aliases_added": aliases_added,
            "aliases_skipped": aliases_skipped,
            "moved": moved,
        }

    def _move_standard_tag_group(self, tag_name: str, target_group_id: str) -> bool:
        name = str(tag_name or "").strip()
        tid = str(target_group_id or "").strip()
        if not name or not tid:
            return False
        cfg = self.tag_config or {}
        groups = cfg.get("tag_groups") or []
        found = None
        for g in groups:
            tags = g.get("tags") or []
            new_tags = []
            for t in tags:
                n = t.get("name") if isinstance(t, dict) else t
                if str(n).strip() == name:
                    found = t if isinstance(t, dict) else {"name": name}
                else:
                    new_tags.append(t)
            g["tags"] = new_tags
        if found is None:
            return False
        for g in groups:
            if str(g.get("id") or "").strip() == tid:
                g.setdefault("tags", []).append(found)
                self.save_tag_config(cfg)
                try:
                    if self.db:
                        self.db.reassign_tags_dimension([name], tid)
                except Exception as e:
                    logger.warning(f"DB 维度改派失败 {name}->{tid}: {e}")
                return True
        return False

    def apply_synonym_merge_suggestions(
        self, suggestions, *, confirm: bool = True
    ) -> Dict[str, Any]:
        """
        确认后执行近义合并：被合并词 → 保留词的别名，并 bulk_replace 视频标签。
        """
        from core.tag_ai_assist import apply_synonym_merges_plan

        if not confirm:
            return {"ok": False, "applied": 0, "failed": 0, "message": "未确认，未写库"}
        plan = apply_synonym_merges_plan(suggestions or [])
        applied = 0
        failed = 0
        for alias, standard in plan.items():
            try:
                self.db.add_synonym(standard, alias)
                self.bulk_replace_tags(alias, standard)
                # 从 tag_config 各组移除被合并标准词
                cfg = self.tag_config or {}
                for group in cfg.get("tag_groups") or []:
                    tags = group.get("tags") or []
                    new_tags = []
                    for t in tags:
                        name = t.get("name") if isinstance(t, dict) else t
                        if str(name).strip() == alias:
                            continue
                        new_tags.append(t)
                    group["tags"] = new_tags
                self.save_tag_config(cfg)
                # 从 tags_library 表删除被合并标准词，避免「既是标准词又是别名」
                try:
                    if hasattr(self.db, "delete_tag_by_name"):
                        self.db.delete_tag_by_name(alias)
                    applied += 1
                except Exception as e:
                    failed += 1
                    logger.warning(f"删除被合并标准词 {alias} 失败: {e}")
            except Exception as e:
                failed += 1
                logger.warning(f"合并 {alias}->{standard} 失败: {e}")
        return {
            "ok": failed == 0,
            "applied": applied,
            "failed": failed,
            "total": len(plan),
            "plan": plan,
            "message": f"成功 {applied}，失败 {failed}" if failed else f"已应用 {applied}",
        }

    # --- 备份与恢复 (V6.0) ---
    def _storage_backup_manager(self) -> StorageBackupManager:
        """按当前活动路径创建管理数据快照服务。"""
        return StorageBackupManager(
            database_path=self.db.db_path,
            settings_path=self._settings_path,
            tag_config_path=self._tag_config_path,
            backup_dir=self._backup_dir,
            database_lock=self.db.lock,
            settings_payload=self.settings,
            tag_config_payload=self.tag_config,
        )

    @traced('storage.backup')
    def backup_configuration(self) -> str:
        """创建数据库与配套配置的一致性快照，不包含原始视频。"""
        try:
            backup_path = self._storage_backup_manager().create_backup()
            self.log(f"配置已备份至: {backup_path}")
            return backup_path
        except StorageBackupError as exc:
            logger.exception("管理数据快照失败")
            self.log(f"备份失败: {exc}", force_ui=True)
            return ""

    @traced('storage.restore')
    def restore_configuration(self, backup_folder_name: str) -> bool:
        """校验并恢复管理数据；失败时自动回滚当前数据。"""
        try:
            rollback_path = self._storage_backup_manager().restore(backup_folder_name)
            self.invalidate_video_memory_cache()
            self.log(
                "配置恢复成功。当前数据已自动保护至："
                f"{rollback_path}；请重启应用以加载恢复的配置。",
                force_ui=True,
            )
            return True
        except StorageBackupError as exc:
            logger.exception("管理数据恢复失败")
            self.log(f"恢复失败: {exc}", force_ui=True)
            return False

    def list_backups(self) -> List[str]:
        """只列出校验通过的完整管理数据快照。"""
        try:
            return [
                os.path.basename(path)
                for path in self._storage_backup_manager().list_valid_backups()
            ]
        except StorageBackupError:
            return []

    def switch_preset(self, preset_id: str) -> bool:
        """切换当前的活动预设"""
        global_settings = self.tag_config.get("global_settings", {})
        presets = global_settings.get("presets", {})
        
        if preset_id in presets:
            preset = presets[preset_id]
            # 更新当前的导出方案
            global_settings["export_schemes"] = preset
            self.save_tag_config(self.tag_config)
            self.log(f"已切换到预设: {preset_id}")
            return True
        return False

    @traced('media.storyboard')
    def generate_storyboard(self, video_path: str, output_path: str, max_frames: int = 12) -> bool:
        """生成视频故事板 (PDF)"""
        if not self.filter_processable_paths([video_path]):
            return False
        if not HAS_IMAGEHASH: # 借用这个判断 PIL 是否可用，或者直接 try
            self.log("无法生成故事板: 未安装 PIL (Pillow)")
            return False
            
        try:
            from PIL import Image, ImageDraw, ImageFont
            
            # 1. 提取更多帧
            proc_res = self.processor.extract_frames(video_path, max_frames=max_frames, target_size=1024, use_scene_detection=True)
            frames_b64 = proc_res.get("frames", [])
            
            if not frames_b64:
                return False
                
            # 2. 将 base64 转为 PIL Image
            images = []
            for b64 in frames_b64:
                img_data = base64.b64decode(b64)
                from io import BytesIO
                images.append(Image.open(BytesIO(img_data)))
            
            if not images:
                return False
                
            # 3. 布局逻辑 (网格)
            cols = 3
            rows = (len(images) + cols - 1) // cols
            thumb_w = 640
            thumb_h = 360
            margin = 40
            header_h = 200
            
            canvas_w = thumb_w * cols + margin * (cols + 1)
            canvas_h = thumb_h * rows + margin * (rows + 1) + header_h
            
            storyboard = Image.new('RGB', (canvas_w, canvas_h), (255, 255, 255))
            draw = ImageDraw.Draw(storyboard)
            
            # 4. 绘制页眉 (元数据)
            try:
                # 尝试加载中文字体
                font_path = "C:/Windows/Fonts/msyh.ttc" if sys.platform == "win32" else "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"
                title_font = ImageFont.truetype(font_path, 48)
                text_font = ImageFont.truetype(font_path, 24)
            except:
                title_font = ImageFont.load_default()
                text_font = ImageFont.load_default()
                
            video_data = next((v for v in self.get_all_videos() if v["path"] == video_path), {})
            filename = os.path.basename(video_path)
            category = video_data.get("category", "Unknown")
            tags = ", ".join(video_data.get("tags", []))
            summary = video_data.get("summary", "")
            
            draw.text((margin, 40), f"视频故事板: {filename}", fill=(0, 0, 0), font=title_font)
            draw.text((margin, 110), f"分类: {category} | 标签: {tags}", fill=(80, 80, 80), font=text_font)
            draw.text((margin, 150), f"摘要: {summary}", fill=(80, 80, 80), font=text_font)
            
            # 5. 绘制帧网格
            for i, img in enumerate(images):
                r = i // cols
                c = i % cols
                x = margin + c * (thumb_w + margin)
                y = header_h + margin + r * (thumb_h + margin)
                
                # 调整大小
                img.thumbnail((thumb_w, thumb_h))
                storyboard.paste(img, (x, y))
                draw.rectangle([x, y, x + thumb_w, y + thumb_h], outline=(200, 200, 200), width=2)
                draw.text((x, y + thumb_h + 5), f"Frame {i+1}", fill=(150, 150, 150), font=text_font)
                
            # 6. 保存为 PDF 或图片
            if output_path.lower().endswith(".pdf"):
                storyboard.save(output_path, "PDF", resolution=100.0)
            else:
                storyboard.save(output_path)
                
            self.log(f"故事板已生成: {output_path}")
            return True
        except Exception as e:
            self.log(f"生成故事板失败: {e}")
            return False

    def log(self, message: str, *, ui: bool = True, force_ui: bool = False):
        """写文件/logger；ui=True 时再节流转发到 GUI（force_ui 强制推送）。"""
        logger.info(message)
        if not ui:
            return
        now = time.monotonic()
        with self._ui_log_lock:
            if (
                not force_ui
                and (now - self._last_ui_log_mono) < self._ui_log_min_interval_sec
            ):
                return
            self._last_ui_log_mono = now
        try:
            self.on_log(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")
        except Exception:
            pass

    def load_tag_config(self) -> Dict:
        """加载标签配置，并支持从旧版本自动迁移至 v6.0"""
        from core.config_compatibility import adapt_tag_config, guard_tag_projection, load_config
        with STORAGE_IO_LOCK:
            with self.db.lock:
                pending = self.db.get_storage_metadata('tag_import_projection_pending')
                if pending is not None:
                    guard_tag_projection(self._tag_config_path)
                    config = self._tag_config_projection(adapt_tag_config(pending['config']))
                    try:
                        self._write_tag_import_projection(config)
                    except Exception:
                        # 数据库已提交。文件仍不可写也使用正确内存，保留恢复记录。
                        logger.warning('标签配置投影尚未恢复，继续使用数据库词表；恢复记录与备份已保留。')
                    return config
        return load_config(self._tag_config_path, adapt_tag_config)

    def save_tag_config(self, config: Dict):
        from core.config_compatibility import adapt_tag_config, prepare_config_write

        try:
            # 与加载入口使用相同的默认值、格式版本和类型校验。
            adapter = adapt_tag_config
            config = adapter(config)
            self.tag_config = config
            with STORAGE_IO_LOCK, self.db.lock:
                prepare_config_write(self._tag_config_path, adapter)
                pending = self.db.get_storage_metadata('tag_import_projection_pending')
                if pending is not None:
                    # 恢复期间用户又修改组规则：恢复记录也必须跟上最新配置。
                    pending['config'] = config
                    self.db.set_storage_metadata('tag_import_projection_pending', pending)
                write_json_atomic(self._tag_config_path, config)
                if pending is not None:
                    self.db.execute_non_query("DELETE FROM storage_metadata WHERE key = ?", ('tag_import_projection_pending',))
            if hasattr(self, "ai"):
                self.ai.tag_config = config
            return True
        except Exception:
            # 不记录异常值，第三方异常可能包含 Key、URL 或 Prompt 原文。
            logger.error("保存标签配置失败；请检查配置版本、格式、磁盘空间及写入权限，编辑内容已保留。")
            return False

    def build_cold_start_draft(
        self,
        draft_lines: List[str],
        *,
        cluster_fn=None,
        use_ai: Optional[bool] = None,
        direct: Optional[bool] = None,
    ):
        """
        从草稿行生成词表草案（不写库）。

        产品默认 **direct=True**：按词.txt 语义直接解析（分组标题 + 标准词 ← 别名），
        不做 AI/规则分簇、不做精瘦裁剪。

        - cluster_fn：注入时走旧聚类路径（测试保留）
        - use_ai=True：显式走 AI 分簇（代码保留，默认关闭）
        - direct=None：无 cluster_fn 且未强制 AI 时为直接加载
        """
        from core.tag_ai_assist import COLD_START_AI_ENABLED, rule_cold_start_cluster
        from core.tag_vocab import build_cold_start_draft, build_vocab_draft_from_lines

        # 显式聚类函数 → 旧路径
        if cluster_fn is not None:
            draft = build_cold_start_draft(draft_lines, cluster_fn=cluster_fn)
            return draft

        if use_ai is None:
            use_ai = bool(COLD_START_AI_ENABLED)
        if direct is None:
            direct = not use_ai

        # 产品主路径：直接加载
        if direct and not use_ai:
            return build_vocab_draft_from_lines(draft_lines)

        notes_extra: List[str] = []
        if use_ai:
            def _ai_cluster(ws):
                clusters, notes = self.ai.cluster_cold_start_words(list(ws))
                notes_extra.extend(notes)
                return clusters

            draft = build_cold_start_draft(draft_lines, cluster_fn=_ai_cluster)
        else:
            draft = build_cold_start_draft(draft_lines, cluster_fn=rule_cold_start_cluster)
            notes_extra.append("使用规则分簇（非直接加载模式）。")

        try:
            draft.notes = list(draft.notes or []) + notes_extra
        except Exception:
            pass
        return draft

    def load_vocab_file(self, path: Optional[str] = None):
        """从词表文件（默认项目根 词.txt）直接解析为草案，不写库。"""
        from core.tag_vocab import build_vocab_draft_from_lines

        file_path = path or DICTIONARY_FILE
        with open(file_path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        draft = build_vocab_draft_from_lines(lines)
        try:
            draft.notes = list(draft.notes or []) + [f"来源文件：{file_path}"]
        except Exception:
            pass
        return draft

    def _tag_config_projection(self, source: Dict) -> Dict:
        """保留组规则及多语言定义，仅由权威DB生成各组词列表。"""
        import copy
        config = copy.deepcopy(source)
        by_group = {}
        for row in self.db.get_tags_detail():
            by_group.setdefault(row['dimension'], []).append(row['tag_name'])
        definitions = {
            tag['name']: tag
            for group in config.get('tag_groups') or []
            for tag in group.get('tags') or []
            if isinstance(tag, dict) and tag.get('name')
        }
        for group in config.get('tag_groups') or []:
            group['tags'] = [definitions.get(name, name) for name in by_group.get(group['id'], [])]
        return config

    def _write_tag_import_projection(self, config: Dict) -> None:
        from core.config_compatibility import adapt_tag_config, prepare_tag_projection_write
        config = adapt_tag_config(config)
        prepare_tag_projection_write(self._tag_config_path, config)
        write_json_atomic(self._tag_config_path, config)
        self.db.execute_non_query("DELETE FROM storage_metadata WHERE key = ?", ('tag_import_projection_pending',))

    def commit_tag_import(self, classified: Dict[str, List[str]], aliases=None) -> Dict[str, Any]:
        """已确认的导入一次写库，配置仅为DB词表投影；跨文件失败保留可恢复备份。"""
        import copy
        from core.tag_group_ops import known_group_ids, reject_pool_in_classified

        config = copy.deepcopy(self.tag_config)
        known = known_group_ids(config.get('tag_groups') or [])
        ok, error = reject_pool_in_classified(classified or {}, known)
        if not ok:
            raise ValueError(error)
        assignments = {}
        for group, names in (classified or {}).items():
            group = str(group or '').strip()
            for raw in names:
                name = str(raw or '').strip()
                if not name:
                    continue
                if name in assignments and assignments[name] != group:
                    raise ValueError(f'同一标准词不能导入多个组：{name}')
                assignments[name] = group
        alias_map = {str(a).strip(): str(s).strip() for a, s in (aliases or {}).items() if str(a).strip() and str(s).strip() and str(a).strip() != str(s).strip()}
        with STORAGE_IO_LOCK:
            # 同时锁DB，避免备份到提交之间其他任务写入；不自动恢复覆盖后续数据。
            with self.db.lock:
                available = set(assignments) | {r['tag_name'] for r in self.db.get_tags_detail()}
                if any(standard not in available for standard in alias_map.values()):
                    raise ValueError('别名所指标准词不在本次导入或已有词库中')
                backup = self._storage_backup_manager().create_backup()
                try:
                    self.db.import_tags_batch(assignments, alias_map, projection_recovery={'config': config, 'backup': backup})
                except Exception as exc:
                    raise RuntimeError(f'标签导入事务失败，数据库变更已回滚：{exc}。备份保留在 {backup}') from exc
                config = self._tag_config_projection(config)
                self.tag_config = config
                self.ai.tag_config = config
                try:
                    self._write_tag_import_projection(config)
                except Exception as exc:
                    raise RuntimeError(f'标签已写入数据库，但配置投影保存失败：{exc}。请保留备份 {backup}，重试加载词库；不要重复创建空库。') from exc
        return {'imported': len(assignments), 'aliases': len(alias_map), 'backup': backup}

    def commit_cold_start_draft(
        self,
        draft,
        *,
        replace_placeholders: bool = True,
        replace_all_group_tags: bool = False,
        cap_closed_groups: bool = False,
    ) -> Dict[str, Any]:
        """
        终审写入：合并草案到 tag_config + 标签库 + 别名表。
        直接加载词.txt 时默认 cap_closed_groups=False（不截断封闭组）。
        """
        from core.tag_vocab import commit_plan_summary, merge_draft_into_tag_config

        if draft is None:
            return {"ok": False, "error": "empty draft"}
        cfg = merge_draft_into_tag_config(
            self.tag_config or {},
            draft,
            replace_placeholders=replace_placeholders,
            replace_all_group_tags=replace_all_group_tags,
            cap_closed_groups=cap_closed_groups,
            create_missing_groups=True,
        )
        self.save_tag_config(cfg)
        # 同步标准词入库（dimension 用小写组 id）
        definitions = []
        for group in cfg.get("tag_groups") or []:
            gid = group.get("id")
            for t in group.get("tags") or []:
                name = t if isinstance(t, str) else (t.get("name") if isinstance(t, dict) else None)
                if name and gid:
                    definitions.append((str(gid).strip(), str(name).strip(), 0, None, None))
        self.db.bulk_add_tag_definitions(definitions)
        # 别名
        self.db.import_tags_batch({}, {alias: standard for alias, standard in (draft.alias_map or {}).items() if alias and standard})
        # 刷新 AI 侧标签库
        if hasattr(self, "ai") and hasattr(self.ai, "init_tag_libraries"):
            try:
                self.ai.init_tag_libraries()
            except Exception:
                pass
        # 再 heal 一次，确保内存与文件一致
        try:
            self.heal_tag_config_tags_from_db()
        except Exception:
            pass
        summary = commit_plan_summary(draft)
        summary["ok"] = True
        summary["group_counts"] = {
            (g.get("id") or "?"): len(g.get("tags") or [])
            for g in (self.tag_config or {}).get("tag_groups") or []
        }
        return summary

    def heal_tag_config_tags_from_db(self, *, force: bool = False) -> bool:
        """
        保证五组骨架存在，并用 tags_library 回填/补全各组标准词。
        解决：词写入 DB 成功但 tag_config.json 组缺失或 tags 过少，界面「标签组没数据」。
        """
        from core.tag_vocab import ensure_canonical_tag_groups

        cfg = ensure_canonical_tag_groups(self.tag_config or {})
        details = self.db.get_tags_detail() or []
        by_dim: Dict[str, List[str]] = {}
        for t in details:
            name = (t.get("tag_name") or "").strip()
            dim = (t.get("dimension") or "").strip().lower()
            if not name or not dim or dim == "pool":
                continue
            by_dim.setdefault(dim, []).append(name)

        changed = False
        # 组数量/骨架变化
        old_ids = {
            (g.get("id") if isinstance(g, dict) else None)
            for g in (self.tag_config or {}).get("tag_groups") or []
        }
        new_ids = {
            (g.get("id") if isinstance(g, dict) else None)
            for g in (cfg.get("tag_groups") or [])
        }
        if old_ids != new_ids:
            changed = True

        for g in cfg.get("tag_groups") or []:
            if not isinstance(g, dict):
                continue
            gid = (g.get("id") or "").strip()
            if not gid:
                continue
            existing_names: List[str] = []
            for t in g.get("tags") or []:
                if isinstance(t, str) and t.strip():
                    existing_names.append(t.strip())
                elif isinstance(t, dict) and t.get("name"):
                    existing_names.append(str(t["name"]).strip())
            db_names = list(dict.fromkeys(by_dim.get(gid, [])))
            if not db_names and not existing_names:
                continue
            if force or not existing_names:
                merged = db_names or existing_names
            elif len(db_names) > len(existing_names):
                # 库里明显更全：合并补全
                merged = list(dict.fromkeys(existing_names + db_names))
            else:
                merged = list(dict.fromkeys(existing_names + [
                    n for n in db_names if n not in existing_names
                ]))
            if merged != existing_names:
                g["tags"] = merged
                changed = True

        self.tag_config = cfg
        if hasattr(self, "ai") and self.ai is not None:
            self.ai.tag_config = cfg
        if changed:
            self.save_tag_config(cfg)
            self.log("已同步标签组结构，并从数据库补全标准词。")
        return changed

    def rebuild_tag_config_from_vocab_file(self, path: Optional[str] = None) -> Dict[str, Any]:
        """从词.txt 直接解析并整组写入标签库（一键修复）。"""
        draft = self.load_vocab_file(path)
        return self.commit_cold_start_draft(
            draft,
            replace_placeholders=True,
            replace_all_group_tags=True,
            cap_closed_groups=False,
        )

    def migrate_pool_standard_tags_to_pending(self) -> Dict[str, Any]:
        """
        S4：将 tags_library / tag_config 中 pool 或未分组标准词降为待审。
        不批量清空视频素材上的 tags 字符串。
        """
        from core.tag_group_ops import (
            known_group_ids,
            migrate_pool_tags_to_pending,
            strip_names_from_tag_groups,
        )

        cfg = self.tag_config or {}
        groups = cfg.get("tag_groups") or []
        known = known_group_ids(groups)
        tags_list = self.db.get_tags_detail() or []
        pending_list = self.db.list_pending_tags(status="pending") or []
        result = migrate_pool_tags_to_pending(tags_list, pending_list, known)

        for name in result.to_pending:
            self.db.add_pending_tag(name, group_id="", source_path=None)

        for tid in result.remove_library_ids:
            self.db.delete_tag_by_id(tid)

        remaining_names = {
            (t.get("tag_name") or "").strip()
            for t in (self.db.get_tags_detail() or [])
        }
        for name in result.remove_library_names:
            if name not in remaining_names:
                continue
            for row in tags_list:
                if (row.get("tag_name") or "").strip() != name:
                    continue
                rid = row.get("id")
                if rid is not None:
                    try:
                        self.db.delete_tag_by_id(int(rid))
                    except Exception:
                        pass

        if result.strip_from_config:
            # 仅从配置中剔除「未挂在任何合法组」的词名；已在合法组 tags 里的保留
            protected: set = set()
            for g in groups:
                if not isinstance(g, dict):
                    continue
                gid = str(g.get("id") or "").strip()
                if not gid or gid.lower() == "pool" or gid not in known:
                    continue
                for t in g.get("tags") or []:
                    if isinstance(t, dict):
                        n = str(t.get("name") or "").strip()
                    else:
                        n = str(t or "").strip()
                    if n:
                        protected.add(n)
            to_strip = [n for n in result.strip_from_config if n not in protected]
            if to_strip:
                new_groups = strip_names_from_tag_groups(groups, to_strip)
                cfg = dict(cfg)
                cfg["tag_groups"] = new_groups
                self.save_tag_config(cfg)

        summary = {
            "to_pending": list(result.to_pending),
            "removed_from_library": list(result.remove_library_names),
            "count": len(result.remove_library_names),
        }
        if summary["count"]:
            try:
                self.log(
                    f"中转池废除迁移：{summary['count']} 个无组标准词已降为待审（素材标签字符串保留）。"
                )
            except Exception:
                pass
        return summary

    def delete_tag_group(
        self,
        group_id: str,
        *,
        target_group_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        删除标签组：空组可直接删；非空须 target_group_id 整组改派后删；
        唯一剩余组拒绝。
        """
        from core.tag_group_ops import reassign_and_remove_group

        cfg = self.tag_config or {}
        groups = list(cfg.get("tag_groups") or [])
        ok, new_groups, err, moved = reassign_and_remove_group(
            groups, group_id, target_group_id=target_group_id
        )
        if not ok:
            return {"ok": False, "error": err, "moved": []}

        if moved and target_group_id:
            self.db.reassign_tags_dimension(moved, str(target_group_id).strip())

        cfg = dict(cfg)
        cfg["tag_groups"] = new_groups
        self.save_tag_config(cfg)
        return {"ok": True, "error": "", "moved": moved, "groups": new_groups}

    def resolve_pending_tag(
        self,
        pending_id: int,
        action: str,
        *,
        group_id: Optional[str] = None,
        standard_tag: Optional[str] = None,
    ) -> bool:
        """
        处理待审词：approve_standard | link_alias | discard
        approve_standard 必须提供有效 group_id（禁止 pool / 缺省回落 custom）。
        """
        from core.tag_group_ops import known_group_ids, validate_standard_tag_group_id

        rows = self.db.execute_query("SELECT * FROM pending_tags WHERE id = ?", (pending_id,))
        if not rows:
            return False
        row = rows[0]
        raw = (row.get("raw_text") or "").strip()
        if action == "discard":
            self.db.update_pending_tag_status(pending_id, "discarded")
            return True
        if action == "link_alias":
            std = (standard_tag or "").strip()
            if not std or not raw:
                return False
            self.db.add_synonym(std, raw)
            self.db.update_pending_tag_status(pending_id, "linked_as_alias")
            return True
        if action == "approve_standard":
            if not raw:
                return False
            gid = str(group_id or "").strip()
            if not gid:
                gid = str(row.get("group_id") or "").strip()
            known = known_group_ids((self.tag_config or {}).get("tag_groups") or [])
            ok, _err = validate_standard_tag_group_id(gid, known)
            if not ok:
                return False
            for k in known:
                if k.lower() == gid.lower():
                    gid = k
                    break
            # 已存在同名标准词：安全改派 dimension（多行去重），避免 UNIQUE 崩溃
            existing = self.db.execute_query(
                "SELECT id, dimension FROM tags_library WHERE tag_name = ?",
                (raw,),
            )
            try:
                if existing:
                    self.db.reassign_tags_dimension([raw], gid)
                else:
                    self.db.add_tag(gid, raw, is_learned=0)
            except Exception as e:
                logger.error(f"批准待审词写入标准词失败 raw={raw!r} group={gid}: {e}")
                return False
            cfg = self.tag_config or {}
            # 从所有组剥离同名，再挂到目标组（避免双组显示）
            for group in cfg.get("tag_groups") or []:
                tags = group.get("tags") or []
                cleaned = []
                for t in tags:
                    if isinstance(t, dict):
                        n = t.get("name")
                    else:
                        n = t
                    if n != raw:
                        cleaned.append(t)
                group["tags"] = cleaned
            for group in cfg.get("tag_groups") or []:
                if group.get("id") == gid:
                    tags = list(group.get("tags") or [])
                    names = []
                    for t in tags:
                        if isinstance(t, dict):
                            names.append(t.get("name"))
                        else:
                            names.append(t)
                    if raw not in names:
                        tags.append(raw)
                        group["tags"] = tags
                    break
            try:
                self.save_tag_config(cfg)
            except Exception as e:
                logger.error(f"批准待审词后保存 tag_config 失败: {e}")
                return False
            self.db.update_pending_tag_status(pending_id, "approved_as_standard")
            return True
        return False

    def check_spelling(self, tags: List[str]) -> Dict[str, str]:
        """详情面板等 GUI 入口：委托 TagProcessor，失败时降级为空建议。"""
        if not tags:
            return {}
        try:
            return self.tag_processor.check_spelling(tags)
        except Exception as e:
            logger.warning(f"拼写检查失败，已降级: {e}")
            return {}

    def get_system_prompt(self) -> str:
        """主分析实际使用的全局 system_prompt（来自 tag_config）。"""
        global_settings = self.tag_config.get("global_settings", {}) if self.tag_config else {}
        return global_settings.get(
            "system_prompt",
            "你是一个资深的影视后期素材整理专家。请通过观察视频帧，提取精准的元数据。",
        )

    def set_system_prompt(self, text: str) -> None:
        """写入并持久化全局 system_prompt，与 AI 分析链路对齐。"""
        if not self.tag_config:
            self.tag_config = {}
        global_settings = self.tag_config.setdefault("global_settings", {})
        global_settings["system_prompt"] = (text or "").strip()
        self.save_tag_config(self.tag_config)

    def preview_analysis_prompts(self, system_prompt_override: Optional[str] = None) -> Dict[str, str]:
        """预览主分析将发给模型的完整 system/user 提示词（不含视频帧）。"""
        if hasattr(self, "ai") and self.ai is not None:
            self.ai.tag_config = self.tag_config
            self.ai.settings = self.settings
            return self.ai.build_analysis_prompts(system_prompt_override)
        return {
            "system_prompt": "",
            "user_prompt": "",
            "system_prompt_header": system_prompt_override or "",
        }

    def invalidate_video_memory_cache(self) -> None:
        """丢弃 L1 视频缓存，下次 get_all_videos 强制从 DB 重载。"""
        with self._cache_lock:
            self._memory_cache = {}
            self._memory_cache_complete = False

    def _cache_put_video_row(self, path: str, row: Dict) -> None:
        """
        在「完整缓存」上更新单条；禁止向空缓存写入导致 get_all_videos 只返回几条。
        路径按 normalize 对齐，避免 abspath/大小写键不一致留下旧 failed 行。
        """
        if not path or not isinstance(row, dict):
            return
        try:
            np = normalize_work_path(path)
        except Exception:
            np = path
        with self._cache_lock:
            if not self._memory_cache_complete or not self._memory_cache:
                return
            updated = False
            for k in list(self._memory_cache.keys()):
                try:
                    if k == path or k == np or normalize_work_path(k) == np:
                        self._memory_cache[k] = dict(row)
                        updated = True
                except Exception:
                    if k == path:
                        self._memory_cache[k] = dict(row)
                        updated = True
            if not updated:
                self._memory_cache[path] = dict(row)

    def get_all_videos(self) -> List[Dict]:
        """获取所有视频：仅完整 L1 缓存可直出，否则从 DB 全量加载。"""
        with self._cache_lock:
            if self._memory_cache_complete and self._memory_cache:
                return list(self._memory_cache.values())

        videos = self.db.get_all_videos()
        with self._cache_lock:
            self._memory_cache = {v["path"]: v for v in videos if v.get("path")}
            self._memory_cache_complete = True
        return videos

    def _save_l3_backup(self):
        """V4.0: 三级缓存 - 磁盘持久化 JSON 备份"""
        try:
            videos = self.get_all_videos()
            with open(self._results_json_path, 'w', encoding='utf-8') as f:
                json.dump(videos, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    @traced('catalog.update_metadata')
    def update_video_metadata(self, path: str, updates: Dict):
        """更新单条视频的可编辑元数据。"""
        if not self.edit_video_metadata([path], updates):
            raise ValueError('重复副本或内容变化待核对，不能修改内容标签或分析字段。')

    def edit_video_metadata(self, paths, updates, *, merge_tags=False):
        allowed = self.filter_processable_paths(paths)
        if not allowed:
            return 0
        count = self.db.edit_video_rows(allowed, updates, merge_tags=merge_tags)
        self.invalidate_video_memory_cache()
        return count

    def delete_videos(self, paths: List[str]):
        """取消入库：从数据库中删除视频记录（不删磁盘文件）。"""
        for path in paths:
            self.db.delete_video(path)
        self.invalidate_video_memory_cache()

    def uncatalog_videos(self, paths: List[str]):
        """产品语义：取消入库（同 delete_videos，不删磁盘）。"""
        self.delete_videos(paths)
        self.log(f"已取消入库 {len(paths)} 条（磁盘文件保留）。")

    def remove_videos_from_work_scope(self, video_paths: List[str]) -> int:
        """
        移出工作范围：从范围路径中去掉精确文件项，并对仍可能被文件夹覆盖的路径记入排除集。
        不删库记录、不删磁盘文件。
        """
        if not video_paths:
            return 0
        if not hasattr(self, "_work_scope_exclusions"):
            self._work_scope_exclusions: Set[str] = set()
        removed = 0
        to_exclude: List[str] = []
        for p in video_paths:
            if not p:
                continue
            np = normalize_work_path(p)
            to_exclude.append(np)
            # 去掉范围中的精确文件项
            self._work_scope_paths = [
                x for x in self._work_scope_paths if normalize_work_path(x) != np
            ]
            self._work_scope_exclusions.add(np)
            removed += 1
        self.persist_work_scope_if_enabled()
        self.log(f"已移出工作范围 {removed} 条（库记录保留）。")
        return removed

    def bulk_replace_tags(
        self,
        old_tag: str,
        new_tag: str,
        selected_paths: Optional[List[str]] = None,
    ):
        """批量替换标签；selected_paths 限定操作目标集（None=全库，兼容旧调用）。"""
        selected_paths = self.filter_processable_paths(selected_paths if selected_paths is not None
            else [row['path'] for row in self.db.get_all_videos()])
        changed = self.db.bulk_replace_tags(old_tag, new_tag, selected_paths=selected_paths)
        if changed:
            self.invalidate_video_memory_cache()
        self.log(f"已将标签 '{old_tag}' 批量替换为 '{new_tag}'，实际修改 {changed} 条。")
        return changed

    def request_cancel_analysis(self) -> None:
        """协作式取消分析任务。"""
        self._analysis_cancel.set()
        self.log("已请求取消分析…")

    def clear_analysis_cancel(self) -> None:
        self._analysis_cancel.clear()

    def is_analysis_cancelled(self) -> bool:
        return self._analysis_cancel.is_set()

    def _emit_analysis_snapshot(self, reducer, *, force: bool = False) -> None:
        """向 UI 推送进度快照。默认节流；force=True 用于终态/取消/任务结束。"""
        now = time.monotonic()
        with self._snapshot_emit_lock:
            if (
                not force
                and (now - self._last_snapshot_emit_mono) < self._snapshot_min_interval_sec
            ):
                return
            self._last_snapshot_emit_mono = now

        with self._progress_lock:
            snap = reducer.snapshot()
            d = snap.to_dict()
            d["recovery_rows"] = dict(getattr(self, "_recovery_row_updates", {}))
            d["stage"] = getattr(self, "_analysis_stage", "first")
            if d["stage"] == "fallback":
                d["round_label"] = "400集中兜底"
                d["message"] = "400集中兜底 · " + d.get("message", "")
        # 大批量时禁止把上千行临时态塞进 Qt 信号（主因之一）
        try:
            if int(d.get("overall_total") or 0) > 24:
                d["rows"] = {}
        except Exception:
            d["rows"] = {}
        # 附带实时重试/缓存指标（轻量字段，避免每次拷贝 recent_events）
        tr = getattr(self, "_job_metrics", None)
        if tr is not None:
            try:
                m = tr.counters_snapshot()
                rates = m.get("rates") or {}
                d["metrics"] = m
                base_msg = d.get("message") or ""
                extra = (
                    f" | API {m.get('api_attempts', 0)}"
                    f" 重试{m.get('call_retries', 0)}"
                    f"({rates.get('call_retry_rate_pct', 0)}%)"
                    f" 缓存命中{rates.get('cache_hit_rate_pct', 0)}%"
                )
                if extra not in base_msg:
                    d["message"] = (base_msg + extra).strip(" |")
            except Exception:
                pass
        try:
            self.on_analysis_snapshot(d)
        except Exception as e:
            logger.debug(f"on_analysis_snapshot: {e}")
        total = snap.overall_total or 0
        done = snap.overall_done
        if total <= 0:
            self.on_progress(0, 0)
        else:
            self.on_progress(done, total)

    def _persist_analysis_success(
        self,
        res: Dict,
        *,
        xmp_failure_sink: Optional[List[Dict[str, str]]] = None,
    ) -> int:
        with self._file_operation_lock:
            return self._persist_current_analysis(res, xmp_failure_sink=xmp_failure_sink)

    def _persist_current_analysis(self, res, *, xmp_failure_sink=None):
        """入库；可选自动写 XMP，返回自动 XMP 失败条数。"""
        if res.get('_analysis_side_effects'):
            validate_analysis_result(res)
        def verify_identity():
            current = self.media_registry.register(res['path'], record_event=False)
            if (current.get('content_version') != res['_content_version'] or current.get('duplicate_of')
                    or current.get('fingerprint_state') == 'review'
                    or current.get('timestamp') != res.get('_initial_timestamp')):
                self.db.execute_non_query("UPDATE videos SET fingerprint_state='review' WHERE id=?", (current['id'],))
                raise ValueError('分析期间素材内容或人工成果发生变化，结果未覆盖，等待人工核对。')
        if res.get('_content_version') is not None:
            verify_identity()
        metadata_requested = res.pop('_inject_metadata', False)
        if metadata_requested:
            res['metadata_injected'] = MetadataInjector.inject_tags(res['path'], res.get('tags', []), res.get('summary', ''))
            if res['metadata_injected']:
                owned = self.media_registry.register(res['path'], record_event=False, owned_content_update=True)
                if owned.get('duplicate_of'):
                    raise ValueError('写入内嵌元数据后内容属于重复组，停止后续处理。')
                res['file_hash'] = owned['file_hash']
                res['content_version'] = owned['content_version']
                res['_content_version'] = owned['content_version']
            elif res.get('_content_version') is not None:
                # 工具缺失/格式不支持可保留分析成果；外部换片或人工编辑不能提交旧成果。
                verify_identity()
        self.db.upsert_video(res)
        if metadata_requested and not res.get('metadata_injected'):
            missing = [tool for tool in ('ffmpeg', 'ffprobe') if not shutil.which(tool)]
            reason = (f"请安装并将 {'、'.join(missing)} 加入 PATH" if missing
                      else "请检查容器和轨道是否可原样保存，以及文件是否可写、写入期间是否被修改")
            self.log(f"{os.path.basename(res['path'])}：分析数据已保留，未写入源文件。{reason}。", force_ui=True)
        # 仅在完整缓存上按路径对齐更新，禁止写破缓存
        self._cache_put_video_row(res.get("path") or "", res)
        auto_xmp = SettingsManager.get_setting(
            self.settings, "processing.auto_sync_xmp_after_analysis", False
        )
        if not auto_xmp:
            return 0
        try:
            # 单条路径：禁止走全库 get_all_videos（1700+×高并发会卡死）
            report = self.sync_metadata_to_xmp(
                [res["path"]], video_rows=[res], return_details=True
            )
            if isinstance(report, dict):
                failures = list(report.get("failed_items") or [])
                if xmp_failure_sink is not None:
                    xmp_failure_sink.extend(failures)
                return int(report.get("failed_count", 0) or 0)
            # 兼容测试/外部旧注入实现：旧接口返回成功数量，不能把它当失败。
            return 0
        except Exception as e:
            failure = {"path": str(res.get("path") or ""), "reason": str(e) or e.__class__.__name__}
            if xmp_failure_sink is not None:
                xmp_failure_sink.append(failure)
            logger.warning(f"XMP 同步失败 {res.get('path')}: {e}")
            self.log(f"XMP 同步失败 {os.path.basename(res.get('path') or '')}: {e}", ui=False)
            return 1

    def _persist_analysis_failure(self, video_path: str, reason: str) -> None:
        try:
            existing = self.db.get_video_by_path(video_path) or {}
            if existing.get("status") in ("analyzed", "renamed", "edited"):
                return
            meta = existing.get("raw_metadata") or {}
            if not isinstance(meta, dict):
                meta = {}
            meta = {**meta, "last_error": reason}
            fail_row = {
                **existing,
                "path": video_path,
                "filename": existing.get("filename") or os.path.basename(video_path),
                "status": "failed",
                "raw_metadata": meta,
                "last_error": reason,
            }
            self.db.upsert_video(fail_row)
            # 仅在完整缓存上更新该条；禁止向空缓存写入导致列表只剩失败行
            self._cache_put_video_row(video_path, fail_row)
        except Exception as e:
            logger.warning(f"写入失败状态失败 {video_path}: {e}")

    @traced('analysis.run')
    def run_analysis(self, input_path, *, force_reanalyze=False, recovery_mode=None,
                     recovery_override=None, selected_fallback=None, manual_options=None, cancel_event=None,
                     priority=None, callbacks=None, execution_options=None,
                     pending_fingerprints_refreshed=False):
        if priority is not None:
            try:
                with self.processing_queue.claim(priority, cancel_event):
                    return self.run_analysis(input_path, force_reanalyze=force_reanalyze,
                        recovery_mode=recovery_mode, recovery_override=recovery_override,
                        selected_fallback=selected_fallback, manual_options=manual_options,
                        cancel_event=cancel_event, callbacks=callbacks, execution_options=execution_options,
                        pending_fingerprints_refreshed=pending_fingerprints_refreshed)
            except InterruptedError:
                count = len(input_path) if isinstance(input_path, list) else len(self.file_manager.scan_videos(input_path))
                return {'attempted': 0, 'succeeded': 0, 'failed': 0, 'skipped': 0,
                        'cancelled': True, 'cancelled_count': count, 'remaining_failed_paths': [],
                        'message': f'任务在等待执行期间已取消，共 {count} 项未派发。'}
        lock = getattr(self, "_analysis_run_lock", None)
        if lock is None:
            self._analysis_run_lock = lock = threading.Lock()
        if not lock.acquire(blocking=False):
            raise RuntimeError("已有分析任务正在运行，请等待完成或取消后再试。")
        self._analysis_run_started = time.monotonic()
        self._analysis_run_started_wall = time.time()
        previous_callbacks = (self.on_log, self.on_progress, getattr(self, 'on_analysis_snapshot', None))
        previous_settings = self.settings
        if callbacks:
            self.on_log = callbacks.get('log', self.on_log)
            self.on_progress = callbacks.get('progress', self.on_progress)
            self.on_analysis_snapshot = callbacks.get('snapshot', previous_callbacks[2])
        self._analysis_local.settings = copy.deepcopy(previous_settings)
        self._analysis_local.item_started = callbacks.get('item_started') if callbacks else None
        if execution_options:
            self.settings.setdefault('processing', {}).update(execution_options)
        try:
            # 每轮独立令牌；Worker启动前的取消不能被初始化清除。
            self._analysis_cancel = cancel_event if cancel_event is not None else threading.Event()
            self._manual_recovery = recovery_mode is not None
            self._recovery_mode = recovery_mode or "policy"
            self._recovery_override = recovery_override or {}
            self._selected_fallback = selected_fallback
            from core.analysis_failures import validate_manual_options
            self._manual_options = validate_manual_options(manual_options, self.settings) if self._manual_recovery else {}
            validate_policy_input = __import__('core.analysis_recovery', fromlist=['validate_policy']).validate_policy
            validate_policy_input(self._recovery_override, self.settings)
            return self._run_analysis(input_path, force_reanalyze=force_reanalyze or self._manual_recovery,
                pending_fingerprints_refreshed=pending_fingerprints_refreshed)
        finally:
            sampler = getattr(self, "_resource_sampler", None)
            if sampler is not None:
                sampler.stop()
                self._resource_sampler = None
            self.ai.gateway._tls.recovery_context = None
            self._manual_recovery = False
            try:
                for context in getattr(self, "_recovery_contexts", {}).values():
                    if context.active and context.state in ("pending", "retrying", "waiting_fallback"):
                        context.store.state(context, "interrupted")
            finally:
                self._recovery_contexts = {}
                elapsed = time.monotonic() - self._analysis_run_started
                event('analysis.workflow_elapsed', elapsed_ms=round(elapsed * 1000))
                self._analysis_run_started = None
                self._analysis_run_started_wall = None
                self.on_log, self.on_progress, self.on_analysis_snapshot = previous_callbacks
                if hasattr(self._analysis_local, 'settings'):
                    del self._analysis_local.settings
                if hasattr(self._analysis_local, 'item_started'):
                    del self._analysis_local.item_started
                lock.release()

    def get_recovery_detail(self, path):
        detail = RecoveryStore(self.db).detail(path)
        if detail:
            from core.analysis_failures import FailureStore, FailureQuery
            rows = FailureStore(self.db).query(FailureQuery(scope_paths=(path,), state=""), limit=1)["rows"]
            detail["failure"] = rows[0] if rows else {}
        return detail

    def query_analysis_failures(self, query=None, **kwargs):
        from core.analysis_failures import FailureStore, FailureQuery
        return FailureStore(self.db).query(query or FailureQuery(), **kwargs)

    def preview_manual_retry(self, paths, **options):
        from core.analysis_failures import preview_retry
        return preview_retry(self, paths, **options)

    def diagnose_analysis_failures(self, query=None, *, paths=None, force=False, cancel_event=None, on_progress=None):
        """按规范化错误分组主动诊断；不触发分析重试。"""
        from core.analysis_failures import FailureStore, FailureQuery, diagnostic_text, route_fingerprint, valid_diagnosis
        store = FailureStore(self.db)
        if paths is not None:
            from dataclasses import replace
            query = replace(query or FailureQuery(), scope_paths=tuple(paths))
        result = store.query(query or FailureQuery(), groups_only=True)
        route = self.ai.resolve_task_route("error_diagnosis")
        route_hash = route_fingerprint({k: route.get(k, "") for k in ("provider_id", "model", "base_url")})
        output = []
        from core.analysis_job_policy import RetryConfig
        for group in result:
            if cancel_event is not None and cancel_event.is_set():
                break
            metadata = {key: group.get(key) for key in ("fingerprint", "category", "stage", "provider_id", "model", "status_code")}
            metadata["count"] = group["material_count"]
            cached = None if force else store.diagnosis(group["fingerprint"], route_hash)
            if cached and not valid_diagnosis(cached["result"]):
                cached = None
            if cached:
                diagnosis = cached["result"]
            else:
                prompt = (
                    "你是视频分析故障诊断助手。只根据脱敏错误诊断，不要猜测素材内容。"
                    "返回JSON：cause、confidence、evidence、actions、retry_options；actions为字符串数组，"
                    "cause和evidence必须为非空字符串，无法确定时也应说明缺少的依据；"
                    "retry_options只允许concurrency、request_interval，数值必须保守。"
                )
                payload = {"category": group.get("category"), "stage": group.get("stage"),
                           "status_code": group.get("status_code"), "provider_id": group.get("provider_id"),
                           "model": group.get("model"), "message": diagnostic_text(group.get("message"), self.settings),
                           "evidence": diagnostic_text(group.get("evidence"), self.settings), "suggestion": group.get("suggestion")}
                try:
                    diagnosis = self.ai._get_api_response(route.get("model") or "", prompt,
                        [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], json_mode=False, task_key="error_diagnosis",
                        retry_config=RetryConfig(call_extra_attempts=0, item_max_attempts=1, batch_rerun_enabled=False),
                        cancel_event=cancel_event if cancel_event is not None else threading.Event(), route_override=route)
                except Exception:
                    diagnosis = None
                if diagnosis is None and cancel_event is not None and cancel_event.is_set():
                    break
                if isinstance(diagnosis, str):
                    try:
                        diagnosis = json.loads(diagnosis.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip())
                    except ValueError:
                        diagnosis = None
                if not valid_diagnosis(diagnosis):
                    output.append({**metadata, "failed": True, "diagnosis": {"cause": "诊断失败，可稍后重新诊断", "evidence": "请求失败或AI未返回完整有效的诊断（需要原因、依据和建议列表）", "actions": [], "retry_options": {}}})
                    if on_progress: on_progress(len(output), len(result))
                    continue
                diagnosis = {"cause": str(diagnosis.get("cause") or "未能确定原因"),
                             "confidence": diagnosis.get("confidence", "未知"),
                             "evidence": str(diagnosis.get("evidence") or ""),
                             "actions": [str(x) for x in diagnosis.get("actions", [])][:5] if isinstance(diagnosis.get("actions"), list) else [],
                             "retry_options": diagnosis.get("retry_options") if isinstance(diagnosis.get("retry_options"), dict) else {}}
                store.save_diagnosis(group["fingerprint"], route_hash, diagnosis)
            output.append({**metadata, "diagnosis": diagnosis})
            if on_progress: on_progress(len(output), len(result))
        failed = sum(bool(group.get("failed")) for group in output)
        return {"route": {k: route.get(k, "") for k in ("provider_id", "model", "display_name")}, "groups": output,
                "total": len(result), "succeeded": len(output) - failed, "failed": failed,
                "cancelled": len(result) - len(output)}

    def save_recovery_override(self, paths, policy):
        RecoveryStore(self.db).save_override(paths, policy, self.settings)

    def recovery_target_paths(self, paths):
        # 分块查询，不依赖列表已经加载的页，也不逐条读取历史。
        result = []
        for start in range(0, len(paths), 400):
            part = paths[start:start + 400]
            marks = ",".join("?" for _ in part)
            rows = self.db.execute_query(
                f"SELECT v.path FROM videos v JOIN video_recovery r ON r.video_id=v.id JOIN analysis_failure_index f ON f.video_id=v.id WHERE f.ever400=1 AND r.state<>'recovered' AND v.path IN ({marks})", tuple(part))
            result.extend(row["path"] for row in rows)
        return result

    def _run_analysis(
        self,
        input_path: Union[str, List[str]],
        *,
        force_reanalyze: bool = False,
        pending_fingerprints_refreshed: bool = False,
    ) -> Dict[str, Any]:
        """
        执行分析工作流（分析任务）：分析目标集 + 三层重试 + 可选批次补跑。
        返回 {attempted, succeeded, failed, skipped, message, ...}。
        """
        setup_started = time.monotonic()
        from core.analysis_job_policy import (
            ProgressReducer,
            RetryConfig,
            RoundKind,
            should_batch_rerun,
        )
        from core.analysis_targets import (
            build_path_status_map,
            resolve_analysis_target_paths,
            path_status_key,
        )

        self.ai.analysis_cancel_event = self._analysis_cancel
        self.ai._retry_sleeper = self._retry_sleeper
        from core.analysis_job_metrics import (
            new_job_metrics,
            persist_job_metrics,
            ResourceSampler,
            setup_analysis_file_logging,
        )

        try:
            log_path = setup_analysis_file_logging()
            logger.info(f"分析日志文件: {log_path}")
        except Exception as e:
            logger.warning(f"初始化分析文件日志失败: {e}")

        empty = {
            "attempted": 0,
            "succeeded": 0,
            "failed": 0,
            "skipped": 0,
            "message": "未找到视频文件。",
        }
        if isinstance(input_path, list):
            all_videos = list(input_path)
        else:
            all_videos = self.file_manager.scan_videos(input_path)

        if not all_videos:
            logger.warning("未找到视频文件")
            self.log("未找到视频文件。")
            return empty

        all_videos = [os.path.abspath(p) for p in all_videos if p]
        candidate_count = len(all_videos)
        all_videos = self.filter_processable_paths(
            all_videos, record_discovery=True,
            refresh_pending=not pending_fingerprints_refreshed,
        )
        duplicate_skipped = candidate_count - len(all_videos)
        status_rows = self.db.get_video_statuses_by_paths(all_videos)
        status_map = build_path_status_map(status_rows)
        status_map_norm: Dict[str, str] = {}
        for k, v in status_map.items():
            try:
                status_map_norm[path_status_key(k)] = v
            except Exception:
                status_map_norm[k] = v
            status_map_norm[k] = v

        videos_to_process = resolve_analysis_target_paths(
            all_videos, status_map_norm, force=force_reanalyze
        )
        skipped = candidate_count - len(videos_to_process)

        self.log(
            f"候选: {len(all_videos)}, 待分析: {len(videos_to_process)}, "
            f"跳过(已分析): {skipped}, 强制: {force_reanalyze}"
        )
        if not videos_to_process:
            msg = f"没有待分析视频；已跳过 {duplicate_skipped} 项重复副本或待核对素材。" if duplicate_skipped else "没有待分析视频（已分析项已跳过；可勾选「强制重新分析」）。"
            self.log(msg)
            self.on_progress(0, 0)
            return {
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "skipped": skipped,
                "duplicate_skipped": duplicate_skipped,
                "message": msg,
            }

        import copy
        frozen_settings = copy.deepcopy(self.settings)
        store = RecoveryStore(self.db)
        contexts = {}
        for path in dict.fromkeys(videos_to_process):
            policy, _ = effective_policy(frozen_settings, video=store.override(path),
                                         temporary=self._recovery_override)
            if self._manual_recovery:
                from core.analysis_failures import manual_request_budget
                budget = manual_request_budget(frozen_settings, store.override(path), self._recovery_override)
                policy["request_budget"] = min(budget, self._manual_options.get("request_budgets", {}).get(path, budget))
            ctx = RecoveryContext(path, frozen_settings, policy, store,
                                  mode=self._recovery_mode, selected=self._selected_fallback,
                                  selected_task=((store.current(path) or {}).get("detail", {}).get("last_error", {}).get("task_key") or "video_classification") if self._manual_recovery else "video_classification",
                                  video_override=store.override(path), temporary_override=self._recovery_override,
                                  manual_options=self._manual_options)
            ctx.manual = self._manual_recovery
            if ctx.manual:
                ctx.activate()
            contexts[path] = ctx
        videos_to_process = list(contexts)
        self._recovery_contexts = contexts
        scheduler = RecoveryScheduler(contexts, self._analysis_cancel, executor_factory=ThreadPoolExecutor)

        retry_cfg = RetryConfig.from_settings(self.settings)
        if self._manual_recovery:
            from dataclasses import replace
            retry_cfg = replace(retry_cfg, call_extra_attempts=0, item_max_attempts=1, batch_rerun_enabled=False)
        interval = (self._manual_options['request_interval'] if self._manual_recovery
                    else float(self.settings.get('processing', {}).get('request_interval') or 0))
        if interval > 0:
            gate_lock = threading.Lock()
            next_request = [0.0]
            def request_gate():
                with gate_lock:
                    delay = next_request[0] - time.monotonic()
                    if delay > 0:
                        return delay
                    next_request[0] = time.monotonic() + interval
                    return 0
            for ctx in contexts.values():
                ctx.request_gate = request_gate
        # 冻结本任务配置，避免分析中途改设置搅乱 A/B 行为
        self._job_retry_config = retry_cfg
        self.ai._job_retry_config = retry_cfg

        max_workers_cfg = int(
            SettingsManager.get_setting(self.settings, "processing.max_workers", 16)
            or 16
        )
        # 硬顶：过高并发对整机（含 GUI）是灾难；用户可按机器和服务能力调整到512
        max_workers_cfg = max(1, min(max_workers_cfg, 512))
        if self._manual_recovery:
            max_workers_cfg = min(max_workers_cfg, self._manual_options["concurrency"])
        # 刷新抽帧闸门（设置可能已改）
        ep = int(
            SettingsManager.get_setting(self.settings, "processing.extract_parallel", 4)
            or 4
        )
        ep = max(1, min(ep, 512))
        self._extract_parallel = ep
        self._extract_sem = threading.Semaphore(ep)
        self._extract_active = 0
        self._extract_peak = 0
        self._xmp_ctx_cache = None
        metrics = new_job_metrics(
            force_reanalyze=force_reanalyze,
            target_count=len(videos_to_process),
            max_workers=max_workers_cfg,
            extract_parallel=ep,
            started_at=getattr(self, "_analysis_run_started_wall", None),
        )
        metrics.record_phase("target_resolution_and_setup", time.monotonic() - setup_started)
        sampler = ResourceSampler(metrics).start()
        self._resource_sampler = sampler
        analysis_started = time.monotonic()
        self._job_metrics = metrics
        self.ai._job_metrics = metrics
        self.log(
            f"分析任务开始 id={metrics.job_id} 目标={len(videos_to_process)} "
            f"管线并发={max_workers_cfg} 抽帧并行={ep} 强制={force_reanalyze} "
            f"调用层额外重试={retry_cfg.call_extra_attempts} "
            f"单条最大尝试={retry_cfg.item_max_attempts} "
            f"批次补跑={retry_cfg.batch_rerun_enabled}",
            force_ui=True,
        )

        reducer = ProgressReducer()
        reducer.apply("job_started", target_count=len(videos_to_process))
        self._recovery_row_updates = {}
        def recovery_state_changed(path, state):
            from core.analysis_job_policy import normalize_progress_path
            key = normalize_progress_path(path)
            with self._progress_lock:
                from core.analysis_failures import failure_state_label
                self._recovery_row_updates[key] = failure_state_label(state)
                # 独立的有界增量，不向Qt信号拷贝整个批次的行状态。
                while len(self._recovery_row_updates) > 24:
                    self._recovery_row_updates.pop(next(iter(self._recovery_row_updates)))
            self._emit_analysis_snapshot(reducer, force=False)
        for ctx in contexts.values():
            ctx.on_state = recovery_state_changed
        self._emit_analysis_snapshot(reducer, force=True)

        total_target = len(videos_to_process)
        succeeded = 0
        failed = 0
        xmp_failed = 0
        xmp_failure_items: List[Dict[str, str]] = []
        failure_reasons: List[str] = []
        cancelled = False
        on_item_started = getattr(self._analysis_local, 'item_started', None)

        def run_round(paths: List[str], *, kind: RoundKind, fallback_round=False) -> List[str]:
            """处理一轮；返回本轮仍失败的路径。"""
            nonlocal succeeded, failed, xmp_failed, cancelled
            self._analysis_stage = "fallback" if fallback_round else kind.value
            reducer.apply("round_started", kind=kind, item_count=len(paths))
            self._emit_analysis_snapshot(reducer, force=True)
            if kind == RoundKind.RERUN and not fallback_round:
                self.log(f"批次补跑：{len(paths)} 条失败项", force_ui=True)
                try:
                    metrics.record_batch_rerun()
                except Exception:
                    pass
            failed_paths: List[str] = []
            rerun_candidates: List[str] = []
            max_workers = max_workers_cfg
            # 取消后不再提交新任务：用串行检查 + executor
            pending = list(paths)
            def process(path):
                ctx = contexts[path]
                self._analysis_local.settings = ctx.settings
                self.ai.gateway._tls.recovery_context = ctx
                self.ai.gateway._set_failure(None)
                self.ai._tls.last_api_failure = None
                try:
                    if self._analysis_cancel.is_set():
                        return None, '用户取消'
                    if on_item_started and on_item_started(path) is False:
                        return None, '任务已由其他入口接管'
                    result, error = self._process_single_video(
                        path, force_reanalyze or ctx.active,
                        progress_reducer=reducer, retry_cfg=retry_cfg)
                    if not result:
                        ctx.final_reason = error or "分析失败"
                    if result:
                        result["_successful_route"] = ctx.successful_route or {k: ctx.route.get(k, "") for k in ("provider_id", "model", "task_key")}
                    if result and ctx.active:
                        result["_recovery_round"] = ctx.round_id
                        result["_recovery_detail"] = ctx.detail()
                    return result, error
                finally:
                    self.ai.gateway._tls.recovery_context = None
                    if hasattr(self._analysis_local, 'settings'):
                        del self._analysis_local.settings

            def on_wait(path, ctx):
                from core.analysis_job_policy import normalize_progress_path
                with self._progress_lock:
                    key = normalize_progress_path(path)
                    from core.analysis_failures import failure_state_label
                    reducer.rows[key] = failure_state_label(ctx.state)
                    reducer.in_flight_paths.discard(key)
                self._emit_analysis_snapshot(reducer, force=True)

            limit = max_workers
            if fallback_round:
                limit = min(max_workers, min(contexts[p].policy["fallback_concurrency"] for p in paths))
            for video_path, res, err_reason in scheduler.run(paths, process, max_workers=limit, on_wait=on_wait):
                if isinstance(err_reason, RecoveryDeferred):
                    failed_paths.append(video_path)
                    continue
                if self.is_analysis_cancelled():
                    cancelled = True
                if res and res.get("status") == "analyzed":
                    item_xmp_failures: List[Dict[str, str]] = []
                    save_started = time.monotonic()
                    try:
                        xmp_failed += self._persist_analysis_success(res, xmp_failure_sink=item_xmp_failures)
                    except Exception as exc:
                        ctx = contexts[video_path]
                        ctx.stage = "save"
                        ctx.final_reason = str(exc) or type(exc).__name__
                        ctx.last_error = {"message": ctx.final_reason, "stage": "save", "exception_type": type(exc).__name__}
                        failed_paths.append(video_path)
                        with self._progress_lock:
                            reducer.apply("item_terminal", path=video_path, ok=False)
                        continue
                    finally:
                        metrics.record_phase("result_save", time.monotonic() - save_started)
                    if contexts[video_path].active:
                        contexts[video_path].state = "recovered"
                        recovery_state_changed(video_path, "recovered")
                    xmp_failure_items.extend(item_xmp_failures)
                    for failure in item_xmp_failures:
                        failure_reasons.append(
                            f"XMP {failure.get('path') or video_path}: "
                            f"{failure.get('reason') or '写入失败'}"
                        )
                    succeeded += 1
                    with self._progress_lock:
                        reducer.apply("item_terminal", path=video_path, ok=True)
                else:
                    reason = err_reason or "未知原因"
                    if self.is_analysis_cancelled() and (
                        not reason or "取消" not in reason
                    ):
                        reason = reason or "用户取消"
                    short_name = os.path.basename(video_path)
                    if len(failure_reasons) < 8:
                        failure_reasons.append(f"{short_name}: {reason}")
                    contexts[video_path].final_reason = reason
                    failed_paths.append(video_path)
                    # 仅瞬时/可重试失败进入批次补跑；鉴权/取消/文件类跳过 C
                    from core.analysis_job_policy import is_retriable as _is_ret
                    if (
                        "用户取消" not in (reason or "")
                        and _is_ret(reason)
                        and not contexts[video_path].active
                    ):
                        rerun_candidates.append(video_path)
                    with self._progress_lock:
                        reducer.apply(
                            "item_terminal",
                            path=video_path,
                            ok=False,
                            cancelled=self.is_analysis_cancelled(),
                        )
                # 终态后节流推送（非 force，避免每条都打满主线程）
                self._emit_analysis_snapshot(reducer, force=False)
            if cancelled:
                reducer.apply("job_cancelled")
                self._emit_analysis_snapshot(reducer, force=True)
            # 本轮返回「可补跑候选」；永久失败只在 failed_paths 计数
            return failed_paths, rerun_candidates

        # 首轮
        failed_paths, rerun_candidates = run_round(videos_to_process, kind=RoundKind.FIRST)
        first_fail_n = len(failed_paths)
        first_ok = total_target - first_fail_n
        succeeded = first_ok
        failed = first_fail_n

        # 批次补跑：仅可重试失败集
        rerun_done = False
        if should_batch_rerun(
            len(rerun_candidates),
            rerun_done=False,
            enabled=retry_cfg.batch_rerun_enabled,
            cancelled=self.is_analysis_cancelled(),
            max_rounds=retry_cfg.batch_rerun_max_rounds,
        ):
            rerun_done = True
            still_failed, _ = run_round(rerun_candidates, kind=RoundKind.RERUN)
            # 永久失败 + 补跑仍失败
            permanent = [p for p in failed_paths if p not in rerun_candidates]
            recovered = len(rerun_candidates) - len(still_failed)
            succeeded = first_ok + recovered
            failed = len(permanent) + len(still_failed)
            failed_paths = permanent + still_failed

        while scheduler.after_batch and not self.is_analysis_cancelled():
            fallback_paths = list(dict.fromkeys(scheduler.after_batch))
            scheduler.after_batch.clear()
            self.log(f"400集中兜底：{len(fallback_paths)}条", force_ui=True)
            remaining, _ = run_round(fallback_paths, kind=RoundKind.RERUN, fallback_round=True)
            recovered_count = len(fallback_paths) - len(remaining)
            failed -= recovered_count
            succeeded = total_target - failed
            failed_paths = [p for p in failed_paths if p not in fallback_paths] + remaining
        for ctx in contexts.values():
            if self.is_analysis_cancelled() and ctx.active and ctx.state in ("pending", "retrying", "waiting_fallback"):
                store.state(ctx, "cancelled")
                with self._progress_lock:
                    reducer.apply("item_terminal", path=ctx.path, ok=False, cancelled=True)
        for path in dict.fromkeys(failed_paths):
            ctx = contexts[path]
            reason = getattr(ctx, "final_reason", None) or ctx.last_error.get("message") or "分析失败"
            self._persist_analysis_failure(path, reason)
            store.finish_failure(ctx, reason, cancelled="用户取消" in reason)
        # 已恢复的视频不再出现在最终失败摘要中。
        failure_reasons = [f"{os.path.basename(p)}: {contexts[p].last_error.get('message') or '分析失败'}" if contexts[p].active
                           else next((x for x in failure_reasons if x.startswith(os.path.basename(p) + ":")), os.path.basename(p) + ": 分析失败")
                           for p in failed_paths][:8] + [x for x in failure_reasons if x.startswith("XMP ")]

        if self.is_analysis_cancelled():
            cancelled = True
            try:
                metrics.set_cancelled()
            except Exception:
                pass
            reducer.apply("job_cancelled")
            self._emit_analysis_snapshot(reducer, force=True)

        msg = f"分析完成：成功 {succeeded}，失败 {failed}，跳过 {skipped}（重复／待核对 {duplicate_skipped}）。"
        if rerun_done:
            msg += " 已执行批次补跑。"
        if cancelled:
            msg += " （已取消）"
        if xmp_failed:
            msg += f" XMP 侧车失败 {xmp_failed}。"
        if failure_reasons:
            # 去重保留顺序
            uniq = list(dict.fromkeys(failure_reasons))
            msg += " 失败摘要：" + "；".join(uniq[:5])
            if len(uniq) > 5:
                msg += f"…（另有 {len(uniq) - 5} 条）"

        metrics_path = ""
        metrics_snap: Dict[str, Any] = {}
        try:
            sampler.stop()
            metrics.record_phase("analysis_total", time.monotonic() - analysis_started)
            metrics_snap = metrics.snapshot()
            rates = metrics_snap.get("rates") or {}
            msg += (
                f" | API尝试 {metrics_snap.get('api_attempts', 0)}"
                f"（调用层重试 {metrics_snap.get('call_retries', 0)}"
                f"/{rates.get('call_retry_rate_pct', 0)}%"
                f"，缓存命中率 {rates.get('cache_hit_rate_pct', 0)}%"
                f"，单条重试率 {rates.get('item_retry_rate_pct', 0)}%"
                f"，均API/条 {rates.get('avg_api_attempts_per_item', 0)}）"
            )
            self.log(metrics.summary_line(), force_ui=True)
            metrics_path = persist_job_metrics(metrics)
            if metrics_path:
                self.log(f"指标已写入: {metrics_path}", force_ui=True)
        except Exception as e:
            logger.warning(f"落盘分析指标失败: {e}")

        self.log(msg, force_ui=True)
        # 清理绑定，避免泄漏到后续非分析任务
        self._job_metrics = None
        self.ai._job_metrics = None
        self._xmp_ctx_cache = None
        self._resource_sampler = None
        return {
            "attempted": total_target,
            "duplicate_skipped": duplicate_skipped,
            "succeeded": succeeded,
            "failed": failed,
            "skipped": skipped,
            "xmp_failed": xmp_failed,
            "xmp_failure_items": xmp_failure_items,
            "failure_reasons": failure_reasons,
            "batch_rerun": rerun_done,
            "cancelled": cancelled,
            "cancelled_count": sum(contexts[p].state == "cancelled" for p in set(failed_paths)),
            "failed_paths": list(dict.fromkeys(failed_paths)),
            "remaining_failed_paths": [p for p in dict.fromkeys(failed_paths) if contexts[p].state != "cancelled"],
            "message": msg,
            "metrics": metrics_snap,
            "metrics_path": metrics_path,
            "job_id": getattr(metrics, "job_id", ""),
        }

    @trace_item
    def _process_single_video(
        self,
        video_path: str,
        force_reanalyze: bool = False,
        progress_reducer=None,
        retry_cfg=None,
    ) -> tuple:
        """
        分析单条视频（含单条层重试）。
        返回 (result_dict | None, error_reason | None)。
        """
        from core.analysis_job_policy import (
            AnalysisPhase,
            RetryConfig,
            is_retriable,
            should_retry_item,
        )

        initial = self.db.get_video_by_path(video_path) or {}
        cfg = retry_cfg or getattr(self, "_job_retry_config", None) or RetryConfig.from_settings(
            self.settings
        )
        max_b = cfg.item_max_attempts
        last_reason = "未知原因"
        metrics = getattr(self, "_job_metrics", None)
        if metrics is not None:
            try:
                metrics.record_item_start(video_path)
            except Exception:
                pass

        _item_finished = False

        def finish_item(ok: bool, reason: str = "", *, extract_fail: bool = False) -> None:
            nonlocal _item_finished
            if _item_finished or metrics is None:
                return
            _item_finished = True
            try:
                metrics.record_item_result(
                    ok=ok, path=video_path, reason=reason, extract_fail=extract_fail
                )
            except Exception:
                pass

        def emit_phase(phase, attempt_b: int):
            context = getattr(self.ai.gateway._tls, "recovery_context", None)
            if context:
                context.stage = {"ai": "video_classification"}.get(phase.value, phase.value)
            if progress_reducer is None:
                return
            try:
                with self._progress_lock:
                    # 大批量不维护 per-path 行文案，降低锁竞争与内存
                    if getattr(progress_reducer, "overall_total", 0) > 24:
                        path = video_path
                        # 只记 in-flight 粗计数：用轻量 phase 事件但不扩 rows
                        from core.analysis_job_policy import normalize_progress_path
                        p = normalize_progress_path(path)
                        if p:
                            progress_reducer.in_flight_paths.add(p)
                        return
                    progress_reducer.apply(
                        "item_phase",
                        path=video_path,
                        phase=phase,
                        attempt_b=attempt_b,
                    )
                # 阶段变更不主动推 UI（终态/节流推送即可）
            except Exception:
                pass

        for attempt_b in range(1, max_b + 1):
            if self.is_analysis_cancelled():
                finish_item(False, "用户取消")
                return None, "用户取消"
            try:
                filename = os.path.basename(video_path)
                if metrics is not None:
                    try:
                        metrics.record_item_attempt(attempt_b, video_path)
                    except Exception:
                        pass
                self.log(
                    f"正在处理: {filename}"
                    + (" [强制]" if force_reanalyze else "")
                    + (f" [单条尝试 {attempt_b}/{max_b}]" if attempt_b > 1 else ""),
                    ui=False,  # 仅写日志文件，不刷 GUI
                )

                emit_phase(AnalysisPhase.EXTRACT, attempt_b)
                extract_started = time.monotonic()
                if not os.path.exists(video_path):
                    finish_item(False, "文件不存在")
                    return None, "文件不存在"

                file_hash = self.processor.get_file_hash(video_path)

                # 抽帧闸门：高 max_workers 时也只允许少数路同时 OpenCV 解码
                queue_started = time.monotonic()
                with self._extract_sem:
                    metrics = getattr(self, "_job_metrics", None)
                    if metrics is not None:
                        metrics.record_phase("extract_queue_wait", time.monotonic() - queue_started)
                    with self._progress_lock:
                        self._extract_active = getattr(self, "_extract_active", 0) + 1
                        self._extract_peak = max(getattr(self, "_extract_peak", 0), self._extract_active)
                    if metrics is not None:
                        metrics.record_resource_peak(extract_active_peak=self._extract_peak)
                    if self.is_analysis_cancelled():
                        with self._progress_lock:
                            self._extract_active -= 1
                        finish_item(False, "用户取消")
                        return None, "用户取消"
                    try:
                        proc_res = self.processor.extract_frames(
                            video_path,
                            max_frames=SettingsManager.get_setting(
                                self.settings, "processing.max_frames", 10
                            ),
                            target_size=SettingsManager.get_setting(
                                self.settings, "processing.target_size", 512
                            ),
                            save_thumbnail=True,
                            thumbnails_dir=self._thumbnail_dir,
                            use_scene_detection=SettingsManager.get_setting(
                                self.settings, "processing.enable_scene_detection", True
                            ),
                        )
                    finally:
                        if metrics is not None:
                            metrics.record_phase("extract", time.monotonic() - extract_started)
                        with self._progress_lock:
                            self._extract_active -= 1
                frames = proc_res.get("frames", [])
                thumbnail_path = proc_res.get("thumbnail")
                phash = proc_res.get("phash", "")

                if not frames:
                    last_reason = "无法抽取视频帧"
                    self.log(f"处理失败 {filename}: {last_reason}")
                    # 抽帧失败：默认可 B 再试一次（场景检测偶发空），但次数受 item_max 限制
                    if should_retry_item(attempt_b, item_max_attempts=max_b):
                        continue
                    finish_item(False, last_reason, extract_fail=True)
                    return None, last_reason

                if self.is_analysis_cancelled():
                    finish_item(False, "用户取消")
                    return None, "用户取消"

                emit_phase(AnalysisPhase.AI, attempt_b)
                try:
                    from core.model_providers import (
                        DEFAULT_MODEL,
                        resolve_task_route as _resolve_task_route,
                    )

                    model_name = _resolve_task_route(
                        self.settings, "video_classification"
                    ).get("model") or DEFAULT_MODEL
                except Exception:
                    from core.model_providers import DEFAULT_MODEL

                    model_name = DEFAULT_MODEL
                try:
                    vocab_fp = self.ai.build_vocab_cache_fingerprint()
                except Exception:
                    vocab_fp = "novocab"
                # 键 = 文件哈希 + 模型 + 词表指纹（标准词/别名/tag_config 变更即失效）
                cache_key = f"{file_hash}_{model_name}_{vocab_fp}"
                ai_data = self.ai.analyze_video(
                    frames, cache_key=cache_key, use_cache=not force_reanalyze
                )

                if not ai_data:
                    if self.is_analysis_cancelled():
                        finish_item(False, "用户取消")
                        return None, "用户取消"
                    fail = self.ai.get_last_api_failure() if hasattr(self.ai, "get_last_api_failure") else getattr(self.ai, "_last_api_failure", None)
                    if fail is not None:
                        if fail.cancelled:
                            finish_item(False, "用户取消")
                            return None, "用户取消"
                        last_reason = fail.message or "AI 调用失败"
                        self.log(f"处理失败 {filename}: {last_reason}")
                        # 不可重试（鉴权等）→ 禁止 B 层再试
                        if not fail.retriable:
                            finish_item(False, last_reason)
                            return None, last_reason
                        if should_retry_item(attempt_b, item_max_attempts=max_b):
                            continue
                        finish_item(False, last_reason)
                        return None, last_reason
                    last_reason = "AI 未返回有效分析结果"
                    self.log(f"处理失败 {filename}: {last_reason}")
                    if should_retry_item(attempt_b, item_max_attempts=max_b):
                        continue
                    finish_item(False, last_reason)
                    return None, last_reason

                ai_data = self.ai.validate_video_analysis_result(ai_data)
                current = self.media_registry.register(video_path, record_event=False)
                if current.get('content_version') != initial.get('content_version') or current.get('duplicate_of') or current.get('timestamp') != initial.get('timestamp'):
                    self.db.execute_non_query("UPDATE videos SET fingerprint_state='review' WHERE id=?", (current['id'],))
                    finish_item(False, '分析期间内容或人工成果发生变化')
                    return None, '分析期间内容或人工成果发生变化，等待人工核对'
                emit_phase(AnalysisPhase.NORMALIZE, attempt_b)
                pending_tags = list(ai_data.get("_pending_tags") or [])
                processed_tags = ai_data.get("tags", [])
                tag_groups = ai_data.get("tag_groups", {})
                raw_category = ai_data.get("category", "Unknown")

                processed_tags, suggested_category = self.tag_processor.process(
                    processed_tags, raw_category
                )

                synced_tag_groups = {}
                for dim_id, group_tags in tag_groups.items():
                    clean_group, _ = self.tag_processor.process(
                        group_tags, suggested_category
                    )
                    synced_tag_groups[dim_id] = clean_group
                tag_groups = synced_tag_groups

                ai_data = dict(ai_data)
                ai_data["tag_groups"] = tag_groups
                ai_data["tags"] = processed_tags
                # 最终归一 + 待审落库（仅成功路径一次）
                ai_data = self.ai.apply_tag_normalization(
                    ai_data, source_path=video_path, persist_pending=False
                )
                processed_tags = ai_data.get("tags", [])
                tag_groups = ai_data.get("tag_groups", {})

                transcription = ""
                if SettingsManager.get_setting(
                    self.settings, "processing.enable_audio_transcription"
                ):
                    transcription = self.ai.transcribe_audio(video_path)
                    failure = self.ai.gateway.get_last_failure()
                    if failure or transcription.startswith("转录失败"):
                        reason = failure.message if failure else transcription
                        context = getattr(self.ai.gateway._tls, "recovery_context", None)
                        if context and not failure:
                            context.last_error = {"message": reason, "stage": "content_description", "task_key": "content_description"}
                        finish_item(False, reason)
                        return None, reason

                # 仅在所有需恢复的AI请求完成后执行一次持久副作用。
                ai_data = self.ai.apply_tag_normalization(ai_data, source_path=video_path, persist_pending=False)
                processed_tags = ai_data.get("tags", [])
                tag_groups = ai_data.get("tag_groups", {})
                pending_by_key = {(item.get("raw_text"), item.get("group_id")): item
                                  for item in pending_tags + list(ai_data.get("_pending_tags") or []) if isinstance(item, dict)}
                ai_data["_pending_tags"] = list(pending_by_key.values())

                finish_item(True)
                return {
                    "_analysis_side_effects": True,
                    "_inject_metadata": bool(SettingsManager.get_setting(self.settings, 'processing.enable_metadata_injection', False)),
                    "_content_version": current['content_version'],
                    "_initial_timestamp": initial.get('timestamp'),
                    "path": video_path,
                    "filename": filename,
                    "file_hash": file_hash,
                    "phash": phash,
                    "category": suggested_category,
                    "summary": ai_data.get("summary", ""),
                    "tags": processed_tags,
                    "transcription": transcription,
                    "timestamp": datetime.now().isoformat(),
                    "status": "analyzed",
                    "manual_override": False,
                    "metadata_injected": False,
                    "thumbnail_path": thumbnail_path,
                    "raw_metadata": ai_data,
                    "face_clusters": ai_data.get("characters", []),
                    "vector_id": ai_data.get("vector_id"),
                    "tag_groups": tag_groups,
                }, None
            except RecoveryDeferred:
                raise
            except Exception as e:
                last_reason = str(e) or e.__class__.__name__
                if len(last_reason) > 200:
                    last_reason = last_reason[:200] + "…"
                self.log(f"处理失败 {video_path}: {last_reason}")
                if self.is_analysis_cancelled():
                    finish_item(False, "用户取消")
                    return None, "用户取消"
                # 不可恢复：不 B 重试
                if not is_retriable(e) and not is_retriable(last_reason):
                    finish_item(False, last_reason)
                    return None, last_reason
                if should_retry_item(attempt_b, item_max_attempts=max_b):
                    continue
                finish_item(False, last_reason)
                return None, last_reason

        finish_item(False, last_reason)
        return None, last_reason

    def find_physical_file(self, video_data: Dict, index: Dict[str, str]) -> Optional[str]:
        """鲁棒性查找物理文件路径"""
        p = video_data.get("path")
        fn = video_data.get("filename")
        if p and os.path.exists(p):
            return p
        if fn in index:
            return index[fn]
        if fn and "-" in fn:
            sid = f"suffix_{fn.split('-')[-1]}"
            if sid in index:
                return index[sid]
        return None

    def rename_filename(self, item, pattern, regex_find=None, regex_replace='', date_value=None):
        ensure_rename_analysis(item, pattern)
        current = os.path.basename(item.get('path') or '') or item.get('filename') or ''
        values = {
            'category': item.get('category') or 'Other',
            'tags': '_'.join(item.get('tags') or []),
            'summary': FileManager.sanitize_filename(item.get('summary') or '', max_len=50),
            'original_name': item.get('original_filename') or current,
            'date': date_value or datetime.now().strftime('%Y%m%d'),
            'emotion': '', 'composition': '',
        }
        result = pattern
        for key, value in values.items():
            result = result.replace('{' + key + '}', str(value))
        if regex_find:
            result = re.sub(regex_find, regex_replace, result)
        result = FileManager.sanitize_filename(result, max_len=200)
        extension = os.path.splitext(current)[1]
        stem = result[:-len(extension)] if extension and result.lower().endswith(extension.lower()) else result
        if not stem.strip(' .-_'):
            raise InvalidAnalysisResult('命名规则未生成有效文件名，请补充摘要或修改命名规则')
        if extension and not result.lower().endswith(extension.lower()):
            result += extension
        return result

    @traced('files.rename')
    def batch_rename(self, dry_run: bool = False, selected_paths: Optional[List[str]] = None,
                     custom_pattern: Optional[str] = None, regex_find: Optional[str] = None,
                     regex_replace: Optional[str] = "", date_value: Optional[str] = None,
                     progress_callback=None, session_id=None, conflict_policy="suffix") -> List[Dict]:
        with self._file_operation_lock, self.db.reuse_connection():
            selected_paths = self.filter_processable_paths(selected_paths if selected_paths is not None else [r['path'] for r in self.db.get_all_videos()])
            return self._batch_rename(dry_run, selected_paths, custom_pattern, regex_find, regex_replace, date_value, progress_callback, session_id, conflict_policy)

    def _remap_work_scope(self, changes):
        """原地文件操作后同步显式范围和排除集，目录范围自然保持有效。"""
        if not changes:
            return
        mapping = {normalize_work_path(old): new for old, new in changes.items()}
        self._work_scope_paths = dedupe_scope_paths([mapping.get(normalize_work_path(p), p) for p in self._work_scope_paths])
        self._work_scope_exclusions = {normalize_work_path(mapping.get(normalize_work_path(p), p)) for p in self._work_scope_exclusions}
        self.invalidate_video_memory_cache()
        self.persist_work_scope_if_enabled()

    def _batch_rename(self, dry_run=False, selected_paths=None, custom_pattern=None,
                      regex_find=None, regex_replace="", date_value=None, progress_callback=None, session_id=None, conflict_policy="suffix"):
        """批量重命名，支持自定义模式和正则表达式"""
        logger.info(f"开始批量重命名 (模拟模式: {dry_run})")
        self._last_rename_result = {
            'session_id': session_id, 'path_changes': {}, 'planned_count': 0,
            'success_count': 0, 'failed_count': 0, 'failed_items': [],
        }
        videos = self.db.get_videos_by_paths(selected_paths) if selected_paths is not None else self.db.get_all_videos()
        if not videos:
            self.log("没有可重命名的分析结果。")
            return []

        items_to_rename = videos
        # 查询已按数据库的规范化路径限定目标；不得再用原始字符串排除 Windows 等价路径。

        # 建立当前目录索引以增加查找成功率
        # 大部分源路径仍存在，无需每次遍历整个程序目录。仅缺失时懒加载兼容查找索引。
        file_index = None
        path_changes = {}

        success_count = 0
        failed_items = []
        preview_results = []
        session_id = session_id or datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        
        last_progress = 0.0
        for processed, item in enumerate(items_to_rename):
            if progress_callback and time.monotonic() - last_progress >= 0.1:
                progress_callback(processed, len(items_to_rename))
                last_progress = time.monotonic()
            # 只操作已登记的精确路径；外部同名/同内容文件保留各自身份。
            physical_path = item.get('path')
            if not physical_path or not os.path.exists(physical_path):
                message = f"未找到物理文件: {item.get('filename')}"
                self.log(message)
                if not dry_run:
                    failed_items.append({
                        "path": str(item.get("path") or ""),
                        "target_path": "",
                        "reason": message,
                    })
                continue
            
            dir_name = os.path.dirname(physical_path)
            current_fn = os.path.basename(physical_path)
            
            # 提取原始文件名后缀（处理可能已经重命名过的情况）
            original_suffix = item.get('original_filename') or current_fn
            
            category = item.get("category", "Other")
            tags = item.get("tags", ["无"]*5)
            tags_str = "_".join(tags)
            
            # V6.0: 优先级：custom_pattern > 全局设置 > 默认设置
            pattern = custom_pattern
            if not pattern:
                global_settings = self.tag_config.get("global_settings", {})
                export_schemes = global_settings.get("export_schemes", {})
                pattern = export_schemes.get("filename_pattern")
            
            if not pattern:
                pattern = SettingsManager.get_setting(self.settings, "rename_pattern", "{category}-{tags}-{summary}-{original_name}")
            
            try:
                new_fn = self.rename_filename(item, pattern, regex_find, regex_replace, date_value)
            except InvalidAnalysisResult as exc:
                failed_items.append({'path': physical_path, 'target_path': '', 'reason': str(exc)})
                self.log(f"重命名已跳过 {current_fn}: {exc}")
                continue
            target_path = os.path.join(dir_name, new_fn)
            
            if os.path.normpath(physical_path) == os.path.normpath(target_path):
                continue
            
            if dry_run:
                preview_results.append({"old": current_fn, "new": new_fn, "path": physical_path})
                success_count += 1
                continue
                
            try:
                renamed = False
                history_recorded = False
                xmp_renamed = False
                original_item = dict(item)
                old_xmp = os.path.splitext(physical_path)[0] + ".xmp"
                new_xmp = os.path.splitext(target_path)[0] + ".xmp"
                if os.path.exists(target_path):
                    if conflict_policy == 'review':
                        raise FileExistsError('目标名称已存在，未执行重命名')
                    base, ext = os.path.splitext(new_fn)
                    suffix = 1
                    while os.path.exists(target_path):
                        target_path = os.path.join(dir_name, f'{base}_dup_{suffix}{ext}')
                        suffix += 1
                
                os.rename(physical_path, target_path)
                renamed = True

                # 同步重命名 XMP 文件
                old_xmp = os.path.splitext(physical_path)[0] + ".xmp"
                new_xmp = os.path.splitext(target_path)[0] + ".xmp"
                xmp_renamed = False
                if os.path.exists(old_xmp):
                    try:
                        os.rename(old_xmp, new_xmp)
                        xmp_renamed = True
                        logger.info(f"同步重命名 XMP: {os.path.basename(old_xmp)} -> {os.path.basename(new_xmp)}")
                    except Exception as xe:
                        raise IOError(f"XMP 侧车重命名失败：{xe}") from xe

                self.db.add_rename_record(session_id, physical_path, target_path)
                history_recorded = True
                original_item = dict(item)
                self.db.update_video_path(physical_path, target_path, status="renamed")
                path_changes[item["path"]] = target_path
                success_count += 1
            except Exception as e:
                # 数据库历史/路径更新失败时，立即补偿物理重命名；补偿失败则明确留下人工处理项。
                compensation_errors = []
                if locals().get("history_recorded"):
                    try:
                        self.db.delete_rename_record(session_id, physical_path, target_path)
                    except Exception as cleanup_exc:
                        compensation_errors.append(f"清理重命名历史失败：{cleanup_exc}")
                if locals().get("xmp_renamed") and os.path.exists(new_xmp):
                    try:
                        os.rename(new_xmp, old_xmp)
                    except Exception as xmp_exc:
                        compensation_errors.append(f"XMP 补偿失败：{xmp_exc}")
                if locals().get("renamed") and os.path.exists(target_path):
                    try:
                        if not os.path.exists(physical_path):
                            os.rename(target_path, physical_path)
                    except Exception as file_exc:
                        compensation_errors.append(f"文件名补偿失败：{file_exc}")
                # 路径更新失败时数据库仍保留源路径；若更新后后续步骤失败，恢复原路径。
                if locals().get("renamed"):
                    try:
                        if self.db.get_video_by_path(physical_path) is None:
                            self.db.update_video_path(target_path, physical_path)
                    except Exception as db_restore_exc:
                        compensation_errors.append(f"素材库源路径恢复失败：{db_restore_exc}")
                failed_items.append({
                    "path": physical_path,
                    "target_path": target_path,
                    "reason": f"重命名失败：{e}"
                    + ("；" + "；".join(compensation_errors) if compensation_errors else "；已恢复源路径"),
                })
                self.log(f"重命名失败 {current_fn}: {e}")

        if not dry_run:
            self._remap_work_scope(path_changes)
            self.log(f"重命名完成！成功: {success_count}")
        else:
            self.log(f"预览完成！拟重命名: {success_count}")
        self._last_rename_result = {
            "session_id": session_id,
            "path_changes": dict(path_changes),
            "planned_count": len(preview_results) if dry_run else success_count + len(failed_items),
            "success_count": success_count,
            "failed_count": len(failed_items),
            "failed_items": list(failed_items),
        }
        if progress_callback:
            progress_callback(len(items_to_rename), len(items_to_rename))
        return preview_results

    @traced('files.rollback')
    def rollback_last_session(self, session_id=None) -> bool:
        with self._file_operation_lock:
            return self._rollback_session(session_id)

    def _rollback_session(self, session_id=None):
        """尽力回滚上一次重命名会话，并准确报告完整或部分恢复。"""
        session_id = session_id or self.db.get_last_session_id()
        self._last_rollback_result = None
        if not session_id:
            self.log("没有可回滚的历史记录。")
            return False

        history = self.db.get_history_by_session(session_id)
        restored = 0
        path_changes = {}
        failures = []
        for record in reversed(history):
            old_path, new_path = record["old_path"], record["new_path"]
            video_moved = False
            xmp_moved = False
            update_attempted = False
            original_row = None
            new_xmp = os.path.splitext(new_path)[0] + ".xmp"
            old_xmp = os.path.splitext(old_path)[0] + ".xmp"
            try:
                # 在门禁可能登记文件以及任何物理改动之前，核对真正的历史目标记录。
                rows = self.db.execute_query("SELECT * FROM videos WHERE path = ?", (new_path,))
                if not rows:
                    raise ValueError("素材库中找不到目标路径记录")
                original_row = rows[0]
                if not self.filter_processable_paths([new_path]):
                    raise ValueError('重复副本或内容变化待核对，跳过回滚')
                if not os.path.exists(new_path):
                    raise FileNotFoundError(f"目标文件不存在：{new_path}")
                if os.path.exists(old_path):
                    raise FileExistsError(f"源路径已有文件：{old_path}")
                if self.db.get_video_by_path(old_path) is not None:
                    raise ValueError("素材库源路径已有其他记录，未执行回滚")
                if os.path.exists(new_xmp) and os.path.exists(old_xmp):
                    raise FileExistsError("源路径已有 XMP 侧车，未覆盖；视频和目标侧车保持原位置")
                os.rename(new_path, old_path)
                video_moved = True
                if os.path.exists(new_xmp):
                    try:
                        os.rename(new_xmp, old_xmp)
                        xmp_moved = True
                    except Exception as exc:
                        raise OSError(f"XMP 侧车恢复失败：{exc}") from exc

                update_attempted = True
                try:
                    self.db.update_video_path(new_path, old_path, status="analyzed")
                except Exception:
                    # 调用方可能在事务实际提交后抛错；以同一入库编号的实际路径判定。
                    actual = self.db.execute_query("SELECT path FROM videos WHERE id=?", (original_row['id'],))
                    if not actual or actual[0]['path'] != old_path:
                        raise
                try:
                    # 成功项逐条清除历史，后续重试只处理仍未恢复的条目。
                    self.db.delete_rename_record(session_id, old_path, new_path)
                except Exception:
                    remaining = self.db.execute_query(
                        "SELECT 1 FROM rename_history WHERE session_id=? AND old_path=? AND new_path=?",
                        (session_id, old_path, new_path),
                    )
                    if remaining:
                        raise
                path_changes[new_path] = old_path
                restored += 1
            except Exception as exc:
                compensation_errors = []
                compensate_files = video_moved
                if video_moved and update_attempted:
                    try:
                        actual = self.db.execute_query("SELECT path FROM videos WHERE id=?", (original_row['id'],))
                        if actual and actual[0]['path'] == old_path:
                            try:
                                self.db.update_video_path(old_path, new_path, status=original_row.get('status'))
                            except Exception:
                                actual = self.db.execute_query("SELECT path FROM videos WHERE id=?", (original_row['id'],))
                                if not actual or actual[0]['path'] != new_path:
                                    raise
                        elif not actual or actual[0]['path'] != new_path:
                            raise ValueError("无法确认原素材当前数据库路径")
                    except Exception as db_exc:
                        # 数据库路径无法核实时不盲目反向移动，保留所有文件和历史供核对。
                        compensate_files = False
                        compensation_errors.append(f"数据库补偿失败：{db_exc}；文件保持现状，请人工核对")
                if compensate_files:
                    if xmp_moved:
                        try:
                            if os.path.exists(new_xmp):
                                raise FileExistsError("目标 XMP 路径已出现文件，未覆盖")
                            os.rename(old_xmp, new_xmp)
                        except Exception as xmp_exc:
                            compensation_errors.append(f"XMP 补偿失败：{xmp_exc}")
                    try:
                        if os.path.exists(new_path):
                            raise FileExistsError("目标视频路径已出现文件，未覆盖")
                        os.rename(old_path, new_path)
                    except Exception as file_exc:
                        compensation_errors.append(f"视频补偿失败：{file_exc}")
                failures.append(f"{new_path}：{exc}" + ("；" + "；".join(compensation_errors) if compensation_errors else ""))
                self.log(f"回滚失败 {new_path}: {exc}")

        self._remap_work_scope(path_changes)
        complete = bool(history) and restored == len(history) and not failures
        self._last_rollback_result = {
            "session_id": session_id,
            "restored_count": restored,
            "total_count": len(history),
            "failed_count": len(failures),
            "failures": list(failures),
            "complete": complete,
        }
        if complete:
            self.log(f"回滚完成，还原了 {restored} 个文件。")
        else:
            self.log(
                f"回滚未完全完成：已还原 {restored}/{len(history)} 个文件，"
                f"{len(failures)} 项需人工处理；历史记录保留。"
            )
        return complete

    @traced('export.fcpx')
    def export_to_fcpx_xml(self, output_path: str, selected_paths: Optional[List[str]] = None):
        """导出符合 FCPXML 1.7 的资源与事件；None=全库，[]=空集合。"""
        videos = (
            self.db.get_all_videos()
            if selected_paths is None
            else self.db.get_videos_by_paths(selected_paths)
        )
        videos = self.filter_processable_rows(videos)
        if not videos:
            self.log('没有可导出的素材；重复副本和待核对素材已跳过。')
            return False
        root = ET.Element("fcpxml", version="1.7")
        resources = ET.SubElement(root, "resources")
        library = ET.SubElement(root, "library")
        event = ET.SubElement(library, "event", name="AI_Organized_Videos")
        collections = {}
        for index, item in enumerate(videos, start=1):
            path = item.get("path", "")
            name = str(item.get("filename") or "")
            resource_id = f"r{index}"
            ET.SubElement(resources, "asset", id=resource_id, name=name,
                          src=Path(os.path.abspath(path)).as_uri())
            clip = ET.SubElement(event, "asset-clip", name=name, ref=resource_id)
            ET.SubElement(clip, "note").text = str(item.get("summary") or "")
            keywords = [item.get("category"), *(item.get("tags") or [])]
            for keyword in dict.fromkeys(str(value) for value in keywords if value):
                ET.SubElement(clip, "keyword", value=keyword)
                collections[keyword] = None
        for keyword in collections:
            ET.SubElement(event, "keyword-collection", name=keyword)
        ET.indent(root)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n')
            f.write(ET.tostring(root, encoding="unicode"))
        self.log(f"已导出 FCPX XML: {output_path}")

    @traced('export.ale')
    def export_to_ale(self, output_path: str, selected_paths: Optional[List[str]] = None):
        """
        导出 Avid Log Exchange (ALE) 文件，专门用于达芬奇 (DaVinci Resolve) 的元数据导入。
        ALE 是一种通用的、基于制表符分隔的格式，达芬奇对其支持非常出色。
        selected_paths 语义与 FCPX 一致：None=不按路径裁剪；[]=空集合；列表=规范化路径筛选。
        """
        videos = (
            self.db.get_all_videos()
            if selected_paths is None
            else self.db.get_videos_by_paths(selected_paths)
        )
        videos = self.filter_processable_rows(videos)
            
        if not videos:
            self.log("没有可导出的视频数据。")
            return False
            
        # ALE 没有 CSV 式的引号转义，每个字段必须保持为一行中的一格。
        clean = lambda value: re.sub(r"[\r\n\t]+", " ", str(value or ""))
        known = ("Name", "Description", "Keywords", "Category", "Summary")
        configured = (getattr(self, "tag_config", {}) or {}).get("global_settings", {}).get("export_schemes", {}).get("ale_columns", known)
        columns = list(dict.fromkeys(col for col in configured if col in known))
        if not columns:
            self.log("没有可导出的 ALE 列，请在命名与导出中选择支持的字段。")
            return False
        # ALE 头部信息
        lines = [
            "Heading",
            "FIELD_DELIM\tTABS",
            "VIDEO_FORMAT\t1080",
            "FPS\t25", # 默认为 25，实际导入时达芬奇会根据文件名匹配
            "",
            "Column",
            "\t".join(columns)
        ]
        
        lines.append("Data")
        
        for item in videos:
            fields = {"Name": item.get("filename"), "Description": item.get("summary"),
                      "Keywords": ", ".join(item.get("tags") or []), "Category": item.get("category"),
                      "Summary": item.get("summary")}
            lines.append("\t".join(clean(fields[col]) for col in columns))
            
        try:
            with open(output_path, "w", encoding="utf-8-sig") as f: # 修改为 utf-8-sig 以增强达芬奇兼容性
                f.write("\n".join(lines))
            self.log(f"已导出 ALE 文件: {output_path}")
            return True
        except Exception as e:
            self.log(f"导出 ALE 失败: {e}")
            return False

    @traced('export.results')
    def export_analysis_results(self, output_path: str, selected_paths: List[str]) -> int:
        """显式导出冻结目标集中的素材；空集或全是副本时保持现有文件不变。"""
        target = Path(output_path).absolute()
        fmt = target.suffix.lower()
        if fmt not in (".json", ".csv"):
            raise ValueError("分析结果只能导出为 .json 或 .csv 文件。")
        resolved = target.resolve()
        manager = _service_data_manager()
        protected = (self._settings_path, self._tag_config_path, self.db.db_path, manager.locator_path,
                     manager.fallback_locator_path, Path(manager.application_directory) / ".video-organizer-install.json")
        if (resolved in {Path(p).resolve() for p in protected}
                or resolved.is_relative_to(Path(self._backup_dir).resolve())
                or resolved.is_relative_to(Path(self._thumbnail_dir).resolve())):
            raise ValueError("不能用导出结果覆盖应用配置、安装标记、数据库或备份。")
        videos = self.filter_processable_rows(self.db.get_videos_by_paths(selected_paths))
        if not videos:
            return 0
        if fmt == ".json":
            fields = ("path", "filename", "category", "summary", "tags", "tag_groups",
                      "transcription", "status", "timestamp", "manual_override")
            write_json_atomic(str(target), [{key: row.get(key) for key in fields} for row in videos])
        else:
            tag_count = max(5, max(len(row.get("tags") or []) for row in videos))
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=target.parent,
                                                 suffix=".tmp", delete=False) as handle:
                    tmp = Path(handle.name)
                    writer = csv.writer(handle)
                    writer.writerow(["文件路径", "文件名", "分类", "摘要", *(f"标签{i+1}" for i in range(tag_count))])
                    for row in videos:
                        tags = row.get("tags") or []
                        writer.writerow([*(row.get(k) for k in ("path", "filename", "category", "summary")),
                                         *tags, *([""] * (tag_count-len(tags)))])
                os.replace(tmp, target)
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
        return len(videos)

    @traced('export.xmp')
    def sync_metadata_to_xmp(
        self,
        selected_paths: Optional[List[str]] = None,
        *,
        video_rows: Optional[List[Dict]] = None,
        return_details: bool = False,
    ):
        with self._file_operation_lock:
            return self._sync_metadata_to_xmp(selected_paths, video_rows=video_rows, return_details=return_details)

    def _sync_metadata_to_xmp(self, selected_paths=None, *, video_rows=None, return_details=False):
        """
        为视频生成 XMP 侧边文件，优化了达芬奇与 PR 的双重兼容性。
        V6.0: 增加对全局导出方案的支持，并支持数据库驱动的层级标签。
        人物 Region / 层级 lookup 缺失时安全降级，不得抛 NameError。

        video_rows: 可选，直接传入已有视频字典列表，避免 get_all_videos 全表扫描。
        """

        if video_rows is not None:
            videos = list(video_rows)
        elif selected_paths is not None:
            videos = self.db.get_videos_by_paths(selected_paths)
        else:
            videos = self.db.get_all_videos()
        videos = self.filter_processable_rows(videos)
            
        # 获取全局导出设置
        global_settings = self.tag_config.get("global_settings", {}) if self.tag_config else {}
        export_schemes = global_settings.get("export_schemes", {}) or {}
        use_hierarchical = export_schemes.get("xmp_hierarchical", True)
        prefix_category = export_schemes.get("xmp_prefix_category", True)

        # 标签库上下文：分析任务内复用，避免每条视频都扫 tags 表
        with self._xmp_ctx_lock:
            cached = self._xmp_ctx_cache
        if cached is None:
            tags_detail = self.db.get_tags_detail() or []
            zh_to_en = {t["tag_name"]: t.get("name_en") for t in tags_detail if t.get("name_en")}
            en_to_zh = {t.get("name_en"): t["tag_name"] for t in tags_detail if t.get("name_en")}
            tag_lookup: Dict[str, Dict] = {}
            id_lookup: Dict[Any, Dict] = {}
            person_tags: set = set()
            _person_dims = frozenset({"subject", "主体", "person", "人物", "people"})
            for t in tags_detail:
                name = t.get("tag_name")
                if not name:
                    continue
                tag_lookup[name] = t
                tid = t.get("id")
                if tid is not None:
                    id_lookup[tid] = t
                dim = str(t.get("dimension") or "").strip().lower()
                if t.get("is_person") or dim in _person_dims:
                    person_tags.add(name)
            cached = {
                "zh_to_en": zh_to_en,
                "en_to_zh": en_to_zh,
                "tag_lookup": tag_lookup,
                "id_lookup": id_lookup,
                "person_tags": person_tags,
            }
            with self._xmp_ctx_lock:
                self._xmp_ctx_cache = cached
        zh_to_en = cached["zh_to_en"]
        en_to_zh = cached["en_to_zh"]
        tag_lookup = cached["tag_lookup"]
        id_lookup = cached["id_lookup"]
        person_tags = cached["person_tags"]
        
        # 确定目标语言 (V6.0)
        target_lang = global_settings.get("language", "zh-CN")

        def translate_tag(tag):
            if target_lang == "en" and tag in zh_to_en:
                return zh_to_en[tag]
            elif target_lang == "zh-CN" and tag in en_to_zh:
                return en_to_zh[tag]
            return tag

        def get_full_path(tag_name):
            if tag_name not in tag_lookup:
                return [tag_name]
            
            path = []
            curr = tag_lookup[tag_name]
            path.append(curr["tag_name"])
            while curr.get("parent_id"):
                parent = id_lookup.get(curr["parent_id"])
                if parent and parent["tag_name"] not in path: # 避免循环引用
                    path.insert(0, parent["tag_name"])
                    curr = parent
                else:
                    break
            return path

        success_count = 0
        failed_items = []
        for item in videos:
            video_path = item.get("path")
            if not video_path or not os.path.exists(video_path):
                failed_items.append({"path": video_path or "", "reason": "视频文件不存在"})
                continue
                
            xmp_path = os.path.splitext(video_path)[0] + ".xmp"
            tags = item.get("tags", []) or []
            summary = escape(item.get("summary", "") or "")
            category = item.get("category", "") or ""
            
            c1_mood = ""
            h_tags = []
            
            # 处理分类前缀
            if prefix_category and category:
                h_tags.append(f"分类|{category}")

            regions_rdf = ""
            active_person_tags = []

            # face_clusters / characters 名称也视为人物，用于 Region 联动
            face_names = set()
            for face in item.get("face_clusters", []) or []:
                if isinstance(face, dict) and face.get("name"):
                    face_names.add(str(face["name"]))
                elif isinstance(face, str) and face.strip():
                    face_names.add(face.strip())
            item_person_tags = set(person_tags) | face_names

            for t in tags:
                # 翻译标签 (V6.0)
                t_display = translate_tag(t)
                
                if t in item_person_tags or t_display in item_person_tags:
                    active_person_tags.append(t_display)

                if use_hierarchical:
                    full_path = get_full_path(t)
                    full_path = [translate_tag(p) for p in full_path]
                    if len(full_path) > 1:
                        h_tags.append("|".join(full_path))
                    else:
                        # 兜底：如果没在库里，尝试从 tag_config 映射维度
                        dim_found = False
                        if self.tag_config:
                            groups = self.tag_config.get("tag_groups", [])
                            for g in groups:
                                if t in g.get("tags", []):
                                    dim_name = translate_tag(g.get("name", g.get("id")).split(" ")[0])
                                    h_tags.append(f"{dim_name}|{t_display}")
                                    dim_found = True
                                    break
                        if not dim_found:
                            h_tags.append(t_display)
                else:
                    h_tags.append(t_display)
                
                # 特殊逻辑：如果是氛围组的，作为 Label
                if "氛围" in "|".join(get_full_path(t)) or "Mood" in "|".join(get_full_path(t)):
                    c1_mood = escape(t_display)

            # 构建 XMP 内容
            tags_rdf = "\n".join([f"     <rdf:li>{escape(translate_tag(tag))}</rdf:li>" for tag in tags])
            hierarchical_tags_rdf = "\n".join([f"     <rdf:li>{escape(htag)}</rdf:li>" for htag in h_tags])
            
            # 人脸识别 Region 联动 (V6.0)
            if active_person_tags:
                regions_list = []
                faces = item.get("face_clusters", [])
                
                for i, name in enumerate(active_person_tags):
                    face_info = next((f for f in faces if isinstance(f, dict) and f.get("name") == name), None)
                    x, y, w, h = (0.5, 0.5, 0.2, 0.2)
                    if face_info and "box" in face_info:
                        box = face_info["box"]
                        if len(box) == 4: x, y, w, h = box
                    
                    regions_list.append(f"""
      <rdf:li rdf:parseType="Resource">
       <mwg-rs:Name>{escape(name)}</mwg-rs:Name>
       <mwg-rs:Type>Face</mwg-rs:Type>
       <mwg-rs:Area rdf:parseType="Resource">
        <stArea:x>{x}</stArea:x>
        <stArea:y>{y}</stArea:y>
        <stArea:w>{w}</stArea:w>
        <stArea:h>{h}</stArea:h>
        <stArea:unit>normalized</stArea:unit>
       </mwg-rs:Area>
      </rdf:li>""")
                
                if regions_list:
                    regions_rdf = f"""
   <mwg-rs:Regions rdf:parseType="Resource">
    <mwg-rs:AppliedToDimensions rdf:parseType="Resource">
     <stDim:w>1920</stDim:w>
     <stDim:h>1080</stDim:h>
     <stDim:unit>pixel</stDim:unit>
    </mwg-rs:AppliedToDimensions>
    <mwg-rs:RegionList>
     <rdf:Bag>
{"".join(regions_list)}
     </rdf:Bag>
    </mwg-rs:RegionList>
   </mwg-rs:Regions>"""

            xmp_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:dc="http://purl.org/dc/elements/1.1/"
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:lr="http://ns.adobe.com/lightroom/1.0/"
    xmlns:mwg-rs="http://www.metadataworkinggroup.com/schemas/regions/"
    xmlns:stArea="http://ns.adobe.com/xmp/sType/Area#"
    xmlns:stDim="http://ns.adobe.com/xmp/sType/Dimensions#">
   <xmp:Label>{c1_mood}</xmp:Label>
   <dc:description>
    <rdf:Alt>
     <rdf:li xml:lang="x-default">{summary}</rdf:li>
    </rdf:Alt>
   </dc:description>
   <dc:subject>
    <rdf:Bag>
{tags_rdf}
    </rdf:Bag>
   </dc:subject>
   <lr:hierarchicalSubject>
    <rdf:Bag>
{hierarchical_tags_rdf}
    </rdf:Bag>
   </lr:hierarchicalSubject>{regions_rdf}
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>"""
            try:
                with open(xmp_path, "w", encoding="utf-8") as f:
                    f.write(xmp_content)
                success_count += 1
            except Exception as e:
                failed_items.append({"path": video_path, "reason": str(e) or e.__class__.__name__})
                self.log(f"生成 XMP 失败 {video_path}: {e}")

        self.log(f"元数据同步完成，生成了 {success_count} 个 XMP 文件。", ui=False)
        if return_details:
            return {
                "planned_count": len(videos),
                "success_count": success_count,
                "failed_count": len(failed_items),
                "failed_items": failed_items,
            }
        return success_count

    def plan_physical_migration(
        self,
        target_root: str,
        selected_paths: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """生成物理整理模拟预览，不创建目录、不移动文件。

        旧的 ``old_path``/``new_path``/``category``/``filename`` 字段继续保留；
        预览额外提供完整路径、冲突和风险字段，供 GUI 展示与测试使用。
        """
        videos = (
            self.db.get_all_videos()
            if selected_paths is None
            else self.db.get_videos_by_paths(selected_paths)
        )

        def hash_matches(item: Dict[str, Any], source_path: str) -> Optional[bool]:
            expected = str(item.get("file_hash") or "").strip()
            if not expected:
                return None
            try:
                return self.processor.get_file_hash(source_path) == expected
            except (OSError, IOError):
                return None
            except Exception:
                logger.debug("无法比较物理整理源文件哈希: %s", source_path, exc_info=True)
                return None

        raw_plan = build_physical_migration_plan(
            videos,
            target_root,
            hash_matches=hash_matches,
        )
        # 保持执行入口的既有安全语义：源文件已经位于目标位置时不生成步骤，
        # 防止执行函数把同一路径复制后删除源文件。
        return [
            step
            for step in raw_plan
            if os.path.normcase(os.path.normpath(step["old_path"]))
            != os.path.normcase(os.path.normpath(step["new_path"]))
        ]

    @traced('files.organize')
    def execute_physical_migration(
        self,
        target_root: str,
        selected_paths: Optional[List[str]] = None,
        *,
        return_details: bool = False,
        plan: Optional[List[Dict[str, Any]]] = None,
    ):
        """执行物理迁移，并可返回当前会话的逐项结果摘要。

        默认仍返回成功迁移数量，保持旧调用方兼容；GUI 传入
        ``return_details=True`` 时返回不持久化的逐项结果。结果只描述本次
        执行，不承诺对原始视频或 XMP 侧车提供完整恢复能力。
        """
        plan_supplied = plan is not None
        plan = (
            [dict(step) for step in plan]
            if plan_supplied
            else self.plan_physical_migration(target_root, selected_paths)
        )
        # 即使调用方传入预览快照，也必须在执行层验证来源、推导目标和校验快照，
        # 防止外部/旧调用方伪造 plan 后把任意源文件复制并删除。
        root_path = os.path.abspath(str(target_root))
        allowed_sources = {
            normalize_work_path(path)
            for path in (selected_paths or [])
            if path
        }
        plan_requires_scope = plan_supplied
        validated_plan = []

        def has_link_component(path: str, root: str) -> bool:
            """拒绝目标根以下的符号链接/目录联接组件，降低确认后重定向到根外的风险。"""
            current = os.path.abspath(path)
            root_abs = os.path.abspath(root)
            is_junction = getattr(os.path, "isjunction", lambda _path: False)
            while current != root_abs:
                if os.path.islink(current) or is_junction(current):
                    return True
                parent = os.path.dirname(current)
                if parent == current:
                    break
                current = parent
            return False

        for step in plan:
            checked = dict(step)
            old_path = os.path.abspath(str(checked.get("old_path") or checked.get("source_path") or ""))
            row = self.db.get_video_by_path(old_path) if old_path else None
            reasons = list(checked.get("risk_flags") or [])
            category, category_safe = _safe_category_name(row.get("category") if row else checked.get("category"))
            filename = os.path.basename(old_path)
            expected_requested = os.path.abspath(os.path.join(root_path, category, filename)) if old_path else ""
            target_path = os.path.abspath(str(checked.get("new_path") or checked.get("target_path") or ""))
            target_ok = bool(target_path) and _is_within_root(target_path, root_path)
            target_dir_ok = target_ok and os.path.normcase(os.path.dirname(target_path)) == os.path.normcase(os.path.dirname(expected_requested))
            target_name = os.path.basename(target_path)
            requested_name = os.path.basename(expected_requested)
            base, ext = os.path.splitext(requested_name)
            target_name_ok = target_name == requested_name or bool(re.fullmatch(re.escape(base) + r"_\d+" + re.escape(ext), target_name))
            valid = bool(row) and (not plan_requires_scope or normalize_work_path(old_path) in allowed_sources)
            valid = valid and category_safe and target_dir_ok and target_name_ok
            if row:
                expected_hash = str(row.get("file_hash") or "").strip()
                supplied_hash = str(checked.get("expected_file_hash") or "").strip()
                if expected_hash:
                    valid = valid and supplied_hash == expected_hash
                else:
                    valid = valid and checked.get("source_size") is not None and checked.get("source_mtime_ns") is not None
            else:
                reasons.append("素材库中不存在源路径记录")
            if plan_requires_scope and normalize_work_path(old_path) not in allowed_sources:
                reasons.append("源路径不属于非空的本次操作目标集")
            if not target_ok or not target_dir_ok or not target_name_ok:
                reasons.append("执行目标路径不是由目标根、分类和源文件名安全推导出的路径")
            if not category_safe:
                reasons.append("分类名称不安全")
            if row and str(row.get("file_hash") or "").strip() and str(checked.get("expected_file_hash") or "").strip() != str(row.get("file_hash") or "").strip():
                reasons.append("预览校验哈希与素材库记录不一致")
            if row and not str(row.get("file_hash") or "").strip() and (checked.get("source_size") is None or checked.get("source_mtime_ns") is None):
                reasons.append("预览缺少源文件大小/修改时间校验")
            if not valid:
                checked["status"] = "blocked"
                checked["risk_flags"] = list(dict.fromkeys(reasons))
            checked["old_path"] = old_path
            checked["new_path"] = target_path
            checked["category"] = category
            checked["filename"] = filename
            validated_plan.append(checked)
        plan = validated_plan
        result = {
            "planned_count": len(plan),
            "success_count": 0,
            "warning_count": 0,
            "failed_count": 0,
            "blocked_count": 0,
            "conflict_count": sum(1 for step in plan if step.get("target_conflict")),
            "xmp_conflict_count": sum(
                1
                for step in plan
                if step.get("source_xmp_exists") and step.get("target_xmp_exists_before")
            ),
            "items": [],
        }

        def copy_without_overwrite(source: str, destination: str) -> None:
            """独占创建目标；复制或元数据复制失败时清理本次创建的残留。"""
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
            descriptor = -1
            created = False
            try:
                descriptor = os.open(destination, flags, 0o666)
                created = True
                with os.fdopen(descriptor, "wb") as dst:
                    descriptor = -1
                    with open(source, "rb") as src:
                        shutil.copyfileobj(src, dst)
                shutil.copystat(source, destination)
            except Exception:
                if descriptor >= 0:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
                if created:
                    try:
                        os.remove(destination)
                    except OSError:
                        pass
                raise

        for step in plan:
            old_path = step.get("old_path") or ""
            new_path = step.get("new_path") or ""
            category = step.get("category") or "Other"
            filename = step.get("filename") or os.path.basename(old_path)
            item_result = {
                "source_path": old_path,
                "target_path": new_path,
                "target_conflict": bool(step.get("target_conflict")),
                "external_change": step.get("external_change"),
                "risk_flags": list(step.get("risk_flags") or []),
                "status": "blocked",
                "reason": "",
            }

            if step.get("status") == "blocked":
                result["blocked_count"] += 1
                item_result["reason"] = "；".join(item_result["risk_flags"]) or "预览已阻止执行"
                self.log(f"跳过物理迁移 {filename}：{item_result['reason']}")
                result["items"].append(item_result)
                continue

            if not old_path or not os.path.exists(old_path):
                result["blocked_count"] += 1
                item_result["reason"] = "源文件不存在（执行前再次检查）"
                self.log(f"跳过物理迁移 {filename}：{item_result['reason']}")
                result["items"].append(item_result)
                continue

            if os.path.exists(new_path):
                result["blocked_count"] += 1
                item_result["reason"] = "实际目标路径在确认后出现文件；为避免覆盖，已停止此项，请重新预览"
                self.log(f"跳过物理迁移 {filename}：{item_result['reason']}")
                result["items"].append(item_result)
                continue

            item = self.db.get_video_by_path(new_path)
            if item is not None:
                result["blocked_count"] += 1
                item_result["reason"] = "素材库中已有目标路径记录；为避免覆盖记录，已停止此项"
                self.log(f"跳过物理迁移 {filename}：{item_result['reason']}")
                result["items"].append(item_result)
                continue

            expected_hash = str(step.get("expected_file_hash") or "").strip()
            try:
                if expected_hash:
                    actual_source_hash = self.processor.get_file_hash(old_path)
                    if actual_source_hash != expected_hash:
                        result["blocked_count"] += 1
                        item_result["external_change"] = True
                        item_result["reason"] = "源文件在预览后发生变化；为避免移动已变化素材，已停止此项"
                        self.log(f"跳过物理迁移 {filename}：{item_result['reason']}")
                        result["items"].append(item_result)
                        continue
                else:
                    stat_now = os.stat(old_path)
                    mtime_ns = getattr(
                        stat_now, "st_mtime_ns", int(stat_now.st_mtime * 1e9)
                    )
                    if (
                        step.get("source_size") is not None
                        and stat_now.st_size != step["source_size"]
                    ) or (
                        step.get("source_mtime_ns") is not None
                        and mtime_ns != step["source_mtime_ns"]
                    ):
                        result["blocked_count"] += 1
                        item_result["external_change"] = True
                        item_result["reason"] = "源文件在预览后发生变化；为避免移动已变化素材，已停止此项"
                        self.log(f"跳过物理迁移 {filename}：{item_result['reason']}")
                        result["items"].append(item_result)
                        continue
            except (OSError, IOError) as exc:
                result["blocked_count"] += 1
                item_result["reason"] = f"无法重新校验源文件：{exc}"
                self.log(f"跳过物理迁移 {filename}：{item_result['reason']}")
                result["items"].append(item_result)
                continue

            warnings = []
            dest_dir = os.path.dirname(new_path)
            new_xmp = os.path.splitext(new_path)[0] + ".xmp"
            old_xmp = os.path.splitext(old_path)[0] + ".xmp"
            target_created = False
            target_xmp_created = False
            source_removed = False
            database_updated = False
            try:
                root_path = os.path.abspath(str(target_root))
                if not _is_within_root(new_path, root_path) or has_link_component(dest_dir, root_path):
                    raise ValueError("目标路径越出目标根目录或包含不安全的链接目录，已阻止执行")
                if not os.path.exists(dest_dir):
                    os.makedirs(dest_dir)
                # 目录创建后再次按真实路径检查，防止确认后目录被替换为链接。
                if not _is_within_root(new_path, root_path) or has_link_component(dest_dir, root_path):
                    raise ValueError("执行前目标目录已变化或包含不安全的链接目录，已阻止执行")
                logger.info(f"执行物理迁移: {filename} -> {category}/")
                self.log(f"正在迁移: {filename} -> {category}/")
                copy_without_overwrite(old_path, new_path)
                target_created = True

                if os.path.getsize(old_path) != os.path.getsize(new_path):
                    raise IOError("复制校验失败：源文件与目标文件大小不一致")
                if expected_hash and self.processor.get_file_hash(new_path) != expected_hash:
                    raise IOError("复制校验失败：目标文件内容与预览时源文件不一致")

                if os.path.exists(old_xmp):
                    if os.path.exists(new_xmp):
                        warnings.append("目标 XMP 侧车已存在，未覆盖；源侧车保留在原位置")
                    else:
                        try:
                            copy_without_overwrite(old_xmp, new_xmp)
                            target_xmp_created = True
                        except Exception as exc:
                            warnings.append(f"XMP 侧车复制失败，源侧车保留：{exc}")
                            self.log(f"XMP 侧车复制失败 {filename}: {exc}")

                # 先更新数据库；若数据库失败，源文件仍在，可清理本次新建目标并安全重试。
                self.db.move_video_record(
                    old_path,
                    new_path,
                    "Auto-categorization",
                )
                database_updated = True
                try:
                    os.remove(old_path)
                    source_removed = True
                except Exception:
                    # 文件删除失败时恢复数据库指针，避免库内先于磁盘产生错误路径。
                    self.db.restore_video_record_move(old_path, new_path)
                    database_updated = False
                    raise

                if os.path.exists(old_xmp) and target_xmp_created:
                    try:
                        os.remove(old_xmp)
                    except Exception as exc:
                        warnings.append(f"原 XMP 侧车未删除，仍保留在源位置：{exc}")
                        self.log(f"原 XMP 侧车删除失败 {filename}: {exc}")

                result["success_count"] += 1
                if item_result["target_conflict"]:
                    warnings.insert(0, "请求目标已存在，已使用不覆盖路径")
                if warnings:
                    result["warning_count"] += 1
                    item_result["status"] = "success_with_warning"
                    item_result["reason"] = "；".join(warnings)
                else:
                    item_result["status"] = "success"
                    item_result["reason"] = "已完成物理移动"
            except Exception as exc:
                # 数据库尚未提交或已回滚时，清理由本次操作独占创建的目标。
                # 若数据库回滚失败或源已删除，则保留目标并明确要求人工核对。
                if database_updated and not source_removed:
                    try:
                        self.db.restore_video_record_move(old_path, new_path)
                        database_updated = False
                    except Exception as rollback_exc:
                        item_result["reason"] = (
                            f"执行失败：{exc}；数据库路径回滚失败：{rollback_exc}，请人工核对"
                        )
                if not source_removed and not database_updated:
                    if target_xmp_created and os.path.exists(new_xmp):
                        try:
                            os.remove(new_xmp)
                        except OSError:
                            pass
                    if target_created and os.path.exists(new_path):
                        try:
                            os.remove(new_path)
                        except OSError:
                            pass
                result["failed_count"] += 1
                item_result["status"] = "failed"
                if not item_result["reason"]:
                    item_result["reason"] = f"执行失败：{exc}"
                if source_removed:
                    item_result["reason"] += "；源文件已移除，目标文件保留，请人工核对素材库记录和目标路径"
                self.log(f"迁移过程出错 {filename}: {exc}")
            result["items"].append(item_result)

        self._remap_work_scope({
            item['source_path']: item['target_path']
            for item in result['items']
            if item['status'] in ('success', 'success_with_warning')
        })
        self.invalidate_video_memory_cache()
        self.log(f"物理整理完成，成功迁移: {result['success_count']}")
        if return_details:
            return result
        return result["success_count"]

    def smart_semantic_search(self, query: str) -> List[Dict]:
        """V5.0: 增强搜索，支持 tag1 + tag2 (AND) 和 tag1 | tag2 (OR)"""
        videos = self.get_all_videos()
        results = []
        
        query = query.strip()
        if not query:
            return videos

        # 简单的布尔解析
        is_and = "+" in query
        is_or = "|" in query and not is_and
        
        if is_and:
            keywords = [k.strip().lower() for k in query.split("+") if k.strip()]
        elif is_or:
            keywords = [k.strip().lower() for k in query.split("|") if k.strip()]
        else:
            keywords = [k.strip().lower() for k in query.split() if k.strip()]

        for v in videos:
            tags = [t.lower() for t in v.get("tags", [])]
            filename = v.get("filename", "").lower()
            summary = v.get("summary", "").lower()
            
            match_scores = []
            for k in keywords:
                score = 0
                if k in filename: score += 10
                if any(k in t for t in tags): score += 5
                if k in summary: score += 3
                match_scores.append(score)
            
            if is_and:
                # 必须所有关键词都有匹配分
                if all(s > 0 for s in match_scores):
                    v["search_score"] = sum(match_scores)
                    results.append(v)
            elif is_or:
                # 只要有一个匹配
                if any(s > 0 for s in match_scores):
                    v["search_score"] = max(match_scores)
                    results.append(v)
            else:
                # 默认逻辑：任意匹配并累加分
                total_score = sum(match_scores)
                if total_score > 0:
                    v["search_score"] = total_score
                    results.append(v)
                
        # 按分值排序
        results.sort(key=lambda x: x.get("search_score", 0), reverse=True)
        return results

# 为了兼容性
VideoOrganizer = VideoOrganizerService

if __name__ == "__main__":
    # 简单的命令行运行逻辑
    service = VideoOrganizerService()
    print("Video Organizer Service initialized.")
