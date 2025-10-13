import os
import re
import time
import json
import logging
import requests
import subprocess
import sqlite3
import random
import hashlib
import base64
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Set
from dataclasses import dataclass, field
from http.cookies import SimpleCookie, CookieError
from tqdm import tqdm
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def get_session_with_retries(timeout: int = 60, retries: int = 5) -> requests.Session:
    session = requests.Session()
    retry_strategy = Retry(
        total=retries,
        backoff_factor=2,  # 增加退避因子
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS"],
        raise_on_status=False  # 不自动抛出状态码异常
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.request_timeout = timeout
    return session

# ===================== 配置类 =====================
@dataclass
class Config:
    cookies: str
    save_path: Path = Path("./downloads")
    ffmpeg_path: str = "ffmpeg"
    request_interval: float = 1.5  # 恢复基础请求间隔
    max_retries: int = 3
    history_db: Path = Path("./config/download_history.db")
    temp_dir: Path = Path("./temp")
    max_title_length: int = 80
    max_filename_length: int = 240
    upname_max_length: int = 10
    auto_download: bool = False
    interval_hours: int = 6
    folder_history: bool = True  # 是否按收藏夹记录下载历史
    retry_412_max: int = 3  # 默认重试3次
    retry_412_delay: int = 120  # 默认等待120秒
    target_folders: List[str] = field(default_factory=list)  # 指定要下载的收藏夹ID列表

    def __post_init__(self):
        self.save_path = self._resolve_path(self.save_path)
        self.history_db = self._resolve_path(self.history_db)
        self.temp_dir = self._resolve_path(self.temp_dir)
        
        self.save_path.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        
        # 确保数据库文件目录存在
        self.history_db.parent.mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, path: Path) -> Path:
        """Convert relative path to absolute based on project root"""
        if path.is_absolute():
            return path
        return Path(__file__).parent / path


# ===================== 核心下载器类 =====================
class BilibiliDownloader:
    def __init__(self, config: Config):
        self.config = config
        self.session = get_session_with_retries()
        self._init_session()
        self.logger = self._setup_logger()
        self._init_database()

    def _init_session(self):
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
            "Referer": "https://www.bilibili.com",
            "Origin": "https://www.bilibili.com",
            "Cookie": self.config.cookies,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
            "X-Requested-With": "com.bilibili.app"  # 新增移动端标识
        }
        self.session.headers.update(headers)

    def _setup_logger(self):
        logger = logging.getLogger("BiliDownloader")
        logger.setLevel(logging.INFO)
        formatter = logging.Formatter(
            '[%(asctime)s] %(levelname)s - %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S'
        )
        ch = logging.StreamHandler()
        ch.setFormatter(formatter)
        logger.addHandler(ch)
        return logger

    # ------------------- 数据库管理 -------------------
    def _init_database(self):
        """初始化SQLite数据库和表结构"""
        try:
            with sqlite3.connect(self.config.history_db) as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS download_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        bvid TEXT NOT NULL,
                        cid INTEGER NOT NULL,
                        quality INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        up_name TEXT NOT NULL,
                        folder_id TEXT NOT NULL,
                        timestamp INTEGER NOT NULL,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(bvid, cid, folder_id)
                    )
                ''')
                
                # 创建索引以提高查询性能
                cursor.execute('''
                    CREATE INDEX IF NOT EXISTS idx_bvid_cid_folder 
                    ON download_history(bvid, cid, folder_id)
                ''')
                
                cursor.execute('''
                    CREATE INDEX IF NOT EXISTS idx_timestamp 
                    ON download_history(timestamp)
                ''')
                
                conn.commit()
        except Exception as e:
            self.logger.error(f"数据库初始化失败: {str(e)}")

    # ------------------- WBI 签名相关 -------------------
    def _get_wbi_keys(self) -> Optional[tuple]:
        """获取 wbi 签名所需的 imgKey 和 subKey"""
        try:
            resp = self.session.get("https://api.bilibili.com/x/web-interface/nav", timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != 0:
                return None
            
            wbi_img = data.get("data", {}).get("wbi_img", {})
            img_key = wbi_img.get("img_url", "").split("/")[-1].split(".")[0]
            sub_key = wbi_img.get("sub_url", "").split("/")[-1].split(".")[0]
            
            if img_key and sub_key:
                return img_key, sub_key
            return None
        except Exception as e:
            self.logger.error(f"获取 wbi keys 失败: {str(e)}")
            return None

    def _generate_wbi_sign_optimized(self, params: dict) -> dict:
        """优化的WBI签名方法，基于B站API文档的实现"""
        try:
            # 获取WBI密钥
            wbi_keys = self._get_wbi_keys()
            if not wbi_keys:
                return params
                
            img_key, sub_key = wbi_keys
            
            # B站WBI签名算法
            # 使用特定的字符映射
            OE = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 11, 21, 4, 56, 47, 51, 44, 25, 1, 20, 30, 17, 22, 6, 36, 34, 52, 0, 54, 59, 60, 57, 62]
            
            # 生成请求令牌
            val = img_key + sub_key
            request_token = ''.join([val[v] for v in OE])[:32]
            
            # 添加时间戳
            wts = int(time.time())
            params["wts"] = wts
            
            # 排序参数并生成签名字符串
            data = dict(sorted(params.items()))
            data_str = "&".join([f"{k}={v}" for k, v in data.items()]) + request_token
            
            # MD5哈希
            md5 = hashlib.md5(data_str.encode("utf-8")).hexdigest()
            params["w_rid"] = md5
            
            return params
            
        except Exception as e:
            self.logger.error(f"WBI签名生成失败: {str(e)}")
            return params

    # ------------------- 批量对比下载方法 -------------------
    def get_downloaded_bvids_by_folder(self, folder_id: str) -> Set[str]:
        """获取指定收藏夹中已下载的视频BVID列表，返回bvid的集合"""
        max_retries = 3
        retry_delay = 2
        
        for attempt in range(max_retries):
            try:
                self.logger.debug(f"获取已下载BVID列表 - 尝试 {attempt + 1}/{max_retries}: FolderID={folder_id}")
                
                with sqlite3.connect(self.config.history_db) as conn:
                    cursor = conn.cursor()
                    
                    cursor.execute('''
                        SELECT DISTINCT bvid 
                        FROM download_history
                        WHERE folder_id = ?
                    ''', (folder_id,))
                    
                    records = cursor.fetchall()
                    
                    result = {record[0] for record in records}
                    self.logger.debug(f"获取到 {len(result)} 个已下载的BVID")
                    return result
                    
            except sqlite3.OperationalError as e:
                self.logger.warning(f"数据库操作异常 (尝试 {attempt + 1}/{max_retries}): {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    self.logger.error(f"数据库访问失败，已达到最大重试次数: {str(e)}")
                    return set()
                    
            except Exception as e:
                self.logger.error(f"获取已下载BVID列表失败: {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    return set()
        
        return set()

    def batch_check_downloaded_bvids(self, bvids: List[str], folder_id: str) -> Set[str]:
        """批量检查多个BVID是否已下载，返回已下载的BVID集合"""
        if not bvids:
            return set()
            
        max_retries = 3
        retry_delay = 2
        
        self.logger.info(f"  正在连接数据库...")
        
        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    self.logger.info(f"  数据库连接重试 {attempt + 1}/{max_retries}...")
                
                db_start_time = time.time()
                
                with sqlite3.connect(self.config.history_db) as conn:
                    cursor = conn.cursor()
                    
                    self.logger.info(f"  正在执行批量查询 ({len(bvids)} 个BVID)...")
                    
                    # 使用IN子句批量查询
                    placeholders = ','.join(['?'] * len(bvids))
                    cursor.execute(f'''
                        SELECT DISTINCT bvid 
                        FROM download_history
                        WHERE folder_id = ? AND bvid IN ({placeholders})
                    ''', [folder_id] + bvids)
                    
                    records = cursor.fetchall()
                    
                    db_time = time.time() - db_start_time
                    result = {record[0] for record in records}
                    
                    self.logger.info(f"  数据库查询完成: 找到 {len(result)} 个已下载的BVID (耗时: {db_time:.3f}s)")
                    return result
                    
            except sqlite3.OperationalError as e:
                self.logger.warning(f"批量检查数据库操作异常 (尝试 {attempt + 1}/{max_retries}): {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    self.logger.error(f"批量检查数据库访问失败，已达到最大重试次数: {str(e)}")
                    return set()
                    
            except Exception as e:
                self.logger.error(f"批量检查下载状态失败: {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    return set()
        
        return set()

    def batch_check_downloaded_pages(self, bvids: List[str], folder_id: str) -> Set[Tuple[str, int]]:
        """批量检查多个BVID的分P是否已下载，返回已下载的(bvid, cid)集合"""
        if not bvids:
            return set()
            
        max_retries = 3
        retry_delay = 2
        
        self.logger.info(f"  正在连接数据库进行分P级别检查...")
        
        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    self.logger.info(f"  数据库连接重试 {attempt + 1}/{max_retries}...")
                
                db_start_time = time.time()
                
                with sqlite3.connect(self.config.history_db) as conn:
                    cursor = conn.cursor()
                    
                    self.logger.info(f"  正在执行分P级别批量查询 ({len(bvids)} 个BVID)...")
                    
                    # 使用IN子句批量查询分P记录
                    placeholders = ','.join(['?'] * len(bvids))
                    cursor.execute(f'''
                        SELECT bvid, cid 
                        FROM download_history
                        WHERE folder_id = ? AND bvid IN ({placeholders})
                    ''', [folder_id] + bvids)
                    
                    records = cursor.fetchall()
                    
                    db_time = time.time() - db_start_time
                    result = {(record[0], record[1]) for record in records}
                    
                    self.logger.info(f"  分P级别查询完成: 找到 {len(result)} 个已下载的分P (耗时: {db_time:.3f}s)")
                    return result
                    
            except sqlite3.OperationalError as e:
                self.logger.warning(f"分P级别检查数据库操作异常 (尝试 {attempt + 1}/{max_retries}): {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    self.logger.error(f"分P级别检查数据库访问失败，已达到最大重试次数: {str(e)}")
                    return set()
                    
            except Exception as e:
                self.logger.error(f"分P级别检查失败: {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    return set()
        
        return set()

    def get_video_pages_info(self, bvid: str) -> List[Dict]:
        """获取视频的所有分P信息"""
        video_info = self.get_video_info(bvid)
        if not video_info:
            return []
        
        pages = []
        for page in video_info.get("pages", []):
            cid = page.get("cid")
            if cid:
                pages.append({
                    "bvid": bvid,
                    "cid": cid,
                    "title": video_info["title"],
                    "part": page.get("part", ""),
                    "page": page.get("page", 1),
                    "up_name": video_info.get("owner", {}).get("name", "unknown")
                })
        return pages

    # ------------------- 下载记录管理 -------------------
    def _save_download_entry(self, bvid: str, cid: int, quality: int, title: str, up_name: str, folder_id: str):
        """保存下载记录到数据库"""
        max_retries = 3
        retry_delay = 2  # 重试间隔秒数
        
        for attempt in range(max_retries):
            try:
                self.logger.debug(f"保存下载记录 - 尝试 {attempt + 1}/{max_retries}: BVID={bvid}, CID={cid}, FolderID={folder_id}")
                
                with sqlite3.connect(self.config.history_db) as conn:
                    cursor = conn.cursor()
                    
                    # 使用INSERT OR IGNORE避免重复记录
                    cursor.execute('''
                        INSERT OR IGNORE INTO download_history 
                        (bvid, cid, quality, title, up_name, folder_id, timestamp)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''', (bvid, cid, quality, title, up_name, folder_id, int(time.time())))
                    
                    # 检查是否成功插入
                    changes = cursor.rowcount
                    conn.commit()
                    
                    if changes > 0:
                        self.logger.debug(f"下载记录保存成功: 新增 {changes} 条记录")
                    else:
                        self.logger.debug(f"下载记录已存在，跳过保存")
                    return
                    
            except sqlite3.OperationalError as e:
                # 数据库文件被锁定或访问权限问题
                self.logger.warning(f"保存记录时数据库操作异常 (尝试 {attempt + 1}/{max_retries}): {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2  # 指数退避
                else:
                    self.logger.error(f"保存记录失败，已达到最大重试次数: {str(e)}")
                    return
                    
            except sqlite3.DatabaseError as e:
                # 数据库损坏或其他严重错误
                self.logger.error(f"保存记录时数据库错误: {str(e)}")
                return
                
            except FileNotFoundError as e:
                # 数据库文件不存在
                self.logger.error(f"保存记录时数据库文件不存在: {str(e)}")
                return
                
            except Exception as e:
                # 其他未知异常
                self.logger.error(f"保存记录时发生未知错误: {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    return

    def _is_downloaded(self, bvid: str, cid: int, folder_id: str) -> bool:
        """检查视频在指定收藏夹中是否已下载"""
        max_retries = 3
        retry_delay = 2  # 重试间隔秒数
        
        for attempt in range(max_retries):
            try:
                self.logger.debug(f"检查下载状态 - 尝试 {attempt + 1}/{max_retries}: BVID={bvid}, CID={cid}, FolderID={folder_id}")
                
                with sqlite3.connect(self.config.history_db) as conn:
                    cursor = conn.cursor()
                    cursor.execute('''
                        SELECT 1 FROM download_history 
                        WHERE bvid = ? AND cid = ? AND folder_id = ?
                        LIMIT 1
                    ''', (bvid, cid, folder_id))
                    
                    result = cursor.fetchone()
                    
                    is_downloaded = result is not None
                    self.logger.debug(f"下载状态检查结果: {'已下载' if is_downloaded else '未下载'}")
                    return is_downloaded
                    
            except sqlite3.OperationalError as e:
                # 数据库文件被锁定或访问权限问题
                self.logger.warning(f"数据库操作异常 (尝试 {attempt + 1}/{max_retries}): {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2  # 指数退避
                else:
                    self.logger.error(f"数据库访问失败，已达到最大重试次数: {str(e)}")
                    return False
                    
            except sqlite3.DatabaseError as e:
                # 数据库损坏或其他严重错误
                self.logger.error(f"数据库错误: {str(e)}")
                return False
                
            except FileNotFoundError as e:
                # 数据库文件不存在
                self.logger.error(f"数据库文件不存在: {str(e)}")
                return False
                
            except Exception as e:
                # 其他未知异常
                self.logger.error(f"检查下载状态时发生未知错误: {str(e)}")
                if attempt < max_retries - 1:
                    self.logger.info(f"等待 {retry_delay} 秒后重试...")
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    return False
        
        return False

    # ------------------- 收藏夹获取 -------------------
    

    def get_user_folders(self) -> List[Dict]:
        """获取用户收藏夹列表，包括创建的收藏夹和收藏的收藏夹"""
        try:
            cookies = SimpleCookie()
            cookies.load(self.config.cookies.strip())
            dede_userid = cookies.get("DedeUserID")
            
            if not dede_userid:
                self.logger.error("无法从cookies中获取用户ID")
                return []
            
            # 基础参数
            base_params = {
                "up_mid": dede_userid.value,
                "platform": "web",
                "ts": int(time.time() * 1000)
            }

            # 获取创建的收藏夹
            self.logger.info("正在获取创建的收藏夹...")
            created = self._get_paginated_data(
                "https://api.bilibili.com/x/v3/fav/folder/created/list",
                {**base_params, "type": 1},
                data_key="list"
            )
            
            # 获取收藏的收藏夹
            self.logger.info("正在获取收藏的收藏夹...")
            collected = self._get_paginated_data(
                "https://api.bilibili.com/x/v3/fav/folder/collected/list",
                base_params,
                data_key="list"
            )
            
            # 合并结果并添加统计信息
            all_folders = created + collected
            for folder in all_folders:
                # 确保每个收藏夹都有必要的字段
                if "media_count" not in folder:
                    folder["media_count"] = folder.get("media_num", 0)
                if "id" not in folder:
                    folder["id"] = folder.get("fid", folder.get("id"))
            
            self.logger.info(f"成功获取到 {len(created)} 个创建的收藏夹和 {len(collected)} 个收藏的收藏夹")
            return all_folders
            
        except Exception as e:
            self.logger.error(f"获取收藏夹失败: {str(e)}")
            return []


    def _get_paginated_data(self, url: str, params: dict = None, data_key: str = "medias") -> List[Dict]:
        """获取分页数据，显示分页过程"""
        results = []
        page = 1
        page_size = 20  # 使用B站API的标准分页大小
        total_fetched = 0
        total_count = None  # API返回的总数
        
        self.logger.info(f"开始分页获取数据，每页{page_size}条...")
        
        while True:
            try:
                # 构造基础参数
                request_params = {
                    "pn": page,
                    "ps": page_size,
                    "platform": "web",
                    "ts": int(time.time() * 1000)
                }
                
                # 合并传入参数
                if params:
                    request_params.update(params)
                
                self.logger.info(f"  正在获取第{page}页数据...")
                
                # 使用带412重试的请求方法
                data = self._request_with_412_retry(url, params=request_params)
                
                if not data or data["code"] != 0:
                    if data and data["code"] != 0:
                        self.logger.warning(f"  API错误[{url}]: {data.get('message')} (code: {data.get('code')})")
                    else:
                        self.logger.warning(f"  第{page}页返回空数据")
                    break
                
                # 获取总数信息（仅在第一页时获取）
                if page == 1 and total_count is None:
                    # 对于 medialist/gateway/base/spaceDetail API，总数信息可能在不同的位置
                    info = data["data"].get("info", {})
                    total_count = info.get("media_count", 0)
                    
                    # 如果info中没有，尝试从其他位置获取
                    if total_count == 0:
                        total_count = data["data"].get("total", 0)
                    
                    if total_count > 0:
                        self.logger.info(f"  收藏夹总视频数: {total_count}")
                        expected_pages = (total_count + page_size - 1) // page_size
                        self.logger.info(f"  预计需要获取 {expected_pages} 页数据")
                    else:
                        self.logger.warning(f"  无法获取收藏夹总视频数，将按分页逻辑继续获取")
                    
                # 获取数据项
                items = data["data"].get(data_key, [])
                if not items:
                    self.logger.info(f"  第{page}页没有更多数据，分页结束")
                    break
                
                # 添加到结果中
                results.extend(items)
                total_fetched += len(items)
                
                # 显示进度信息
                if total_count and total_count > 0:
                    progress = (total_fetched / total_count) * 100
                    self.logger.info(f"  第{page}页获取到{len(items)}条数据，累计{total_fetched}/{total_count}条 ({progress:.1f}%)")
                else:
                    self.logger.info(f"  第{page}页获取到{len(items)}条数据，累计{total_fetched}条")
                
                # 判断是否还有更多数据
                if len(items) < page_size:
                    self.logger.info(f"  第{page}页数据不足{page_size}条，分页结束")
                    break
                
                # 如果已知总数，检查是否已获取完所有数据
                if total_count and total_fetched >= total_count:
                    self.logger.info(f"  已获取完所有{total_count}条数据，分页结束")
                    break
                    
                page += 1
                time.sleep(self.config.request_interval)
                
            except Exception as e:
                self.logger.error(f"  第{page}页请求失败: {str(e)}")
                break
        
        # 最终统计
        if total_count and total_fetched != total_count:
            self.logger.warning(f"分页获取完成，但数量不匹配: 获取{total_fetched}条，预期{total_count}条")
        else:
            self.logger.info(f"分页获取完成，共获取{total_fetched}条数据，{page-1}页")
        
        return results

    def get_folder_info(self, folder_id: str) -> Optional[Dict]:
        """获取收藏夹的详细信息"""
        try:
            params = {
                "media_id": folder_id,
                "platform": "web",
                "ts": int(time.time() * 1000)
            }
            
            resp = self.session.get(
                "https://api.bilibili.com/x/v3/fav/folder/info",
                params=params,
                timeout=60
            )
            resp.raise_for_status()
            data = resp.json()
            
            if not data or data.get("code") != 0:
                self.logger.warning(f"获取收藏夹信息失败: {data.get('message', '未知错误') if data else '请求失败'}")
                return None
                
            return data.get("data", {})
            
        except Exception as e:
            self.logger.error(f"获取收藏夹信息异常: {str(e)}")
            return None

    # ------------------- 视频处理 -------------------
    def get_video_info(self, bvid: str) -> Optional[Dict]:
        try:
            self.logger.debug(f"    正在请求视频信息 API: {bvid}")
            api_start_time = time.time()
            
            resp = self.session.get(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}", timeout=60)
            resp.raise_for_status()
            data = resp.json()
            
            api_time = time.time() - api_start_time
            self.logger.debug(f"    API响应时间: {api_time:.3f}s")
            
            if data["code"] != 0:
                self.logger.error(f"    视频信息获取失败: {data.get('message')}")
                return None
                
            return data["data"]
        except Exception as e:
            self.logger.error(f"    视频信息请求异常: {str(e)}")
            return None

    def get_available_qualities(self, bvid: str, cid: int) -> Dict[int, str]:
        """
        获取视频可选清晰度列表，支持4K、8K等
        使用多种API参数组合尝试获取清晰度信息
        """
        # 定义多种API参数组合，提高成功率
        api_configs = [
            {
                "name": "标准接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": 0,
                    "fnval": 4048,
                    "fourk": 1,
                    "fnver": 0
                }
            },
            {
                "name": "简化接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": 0,
                    "fnval": 16,
                    "fnver": 0
                }
            },
            {
                "name": "基础接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": 0,
                    "fnval": 0,
                    "fnver": 0
                }
            },
            {
                "name": "移动端接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": 0,
                    "fnval": 16,
                    "fnver": 0,
                    "platform": "html5"
                }
            },
            {
                "name": "Web端接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": 0,
                    "fnval": 1,
                    "fnver": 0,
                    "platform": "web"
                }
            },
            {
                "name": "备用接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": 0,
                    "fnval": 0,
                    "fnver": 0,
                    "platform": "web",
                    "ts": int(time.time() * 1000)
                }
            }
        ]
        
        for config in api_configs:
            try:
                self.logger.debug(f"      尝试使用{config['name']}获取清晰度信息...")
                
                api_start_time = time.time()
                data = self._request_with_412_retry(
                    "https://api.bilibili.com/x/player/playurl",
                    params=config["params"]
                )
                api_time = time.time() - api_start_time
                
                if not data:
                    self.logger.warning(f"      {config['name']}返回空数据")
                    continue
                    
                if data.get("code") != 0:
                    error_code = data.get("code")
                    error_message = data.get("message", "未知错误")
                    
                    # 特殊处理常见错误
                    if error_code == 87008:
                        self.logger.warning(f"      {config['name']}返回87008错误: {error_message} (可能是权限不足或视频需要登录)")
                    elif error_code == -404:
                        self.logger.warning(f"      {config['name']}返回404错误: {error_message} (视频可能不存在或已删除)")
                    elif error_code == -403:
                        self.logger.warning(f"      {config['name']}返回403错误: {error_message} (访问被拒绝)")
                    elif error_code == -400:
                        self.logger.warning(f"      {config['name']}返回400错误: {error_message} (请求参数错误)")
                    else:
                        self.logger.warning(f"      {config['name']}返回错误: code={error_code}, message={error_message}")
                    continue
                
                # 解析清晰度信息
                data_data = data.get("data", {})
                accept_quality = data_data.get("accept_quality", [])
                accept_description = data_data.get("accept_description", [])
                
                if not accept_quality or not accept_description:
                    self.logger.warning(f"      {config['name']}未返回清晰度信息")
                    continue
                
                qualities = {}
                for qn, desc in zip(accept_quality, accept_description):
                    if ":" in desc:
                        _, desc_part = desc.split(":", 1)
                        qualities[qn] = desc_part.strip()
                    else:
                        qualities[qn] = desc.strip()
                
                if qualities:
                    self.logger.info(f"      {config['name']}成功获取{len(qualities)}种清晰度 (耗时: {api_time:.3f}s)")
                    return qualities
                else:
                    self.logger.warning(f"      {config['name']}解析清晰度信息失败")
                    
            except Exception as e:
                self.logger.warning(f"      {config['name']}请求异常: {str(e)}")
                # 在异常时也添加短暂间隔
                if config != api_configs[-1]:  # 不是最后一个配置时才等待
                    time.sleep(0.5)
                continue
        
        self.logger.error(f"      所有接口都无法获取清晰度信息: BVID={bvid}, CID={cid}")
        self._log_error_suggestions(87008, "清晰度获取")
        return {}

    def _download_media(self, url: str, path: Path) -> bool:
        for retry in range(self.config.max_retries):
            try:
                # 增加超时时间，并添加连接超时和读取超时
                timeout = (30, 120)  # (连接超时, 读取超时)
                
                # 添加随机延迟，避免同时请求
                if retry > 0:
                    random_delay = random.uniform(1, 3)
                    time.sleep(random_delay)
                
                with self.session.get(url, stream=True, timeout=timeout) as r:
                    r.raise_for_status()
                    total_size = int(r.headers.get("content-length", 0))
                    
                    # 检查响应内容是否为空
                    if total_size == 0:
                        self.logger.warning(f"响应内容为空，重试中... ({retry+1}/{self.config.max_retries})")
                        time.sleep(2)
                        continue
                        
                    with open(path, "wb") as f, tqdm(
                        desc=f"下载 {path.name}",
                        total=total_size,
                        unit="B",
                        unit_scale=True,
                        unit_divisor=1024,
                    ) as bar:
                        for chunk in r.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)
                                bar.update(len(chunk))
                                
                    # 验证下载的文件大小
                    if path.stat().st_size == 0:
                        self.logger.warning(f"下载的文件大小为0，重试中... ({retry+1}/{self.config.max_retries})")
                        path.unlink()
                        time.sleep(2)
                        continue
                        
                    return True
            except requests.exceptions.ConnectTimeout as e:
                self.logger.warning(f"连接超时（重试 {retry+1}/{self.config.max_retries}）: {str(e)}")
                if path.exists():
                    path.unlink()
                # 连接超时时等待更长时间，并尝试切换CDN
                wait_time = min(5 + retry * 3, 20)  # 5, 8, 11, 14, 17, 20秒
                self.logger.info(f"等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
                
            except requests.exceptions.ReadTimeout as e:
                self.logger.warning(f"读取超时（重试 {retry+1}/{self.config.max_retries}）: {str(e)}")
                if path.exists():
                    path.unlink()
                # 读取超时时等待较短时间
                wait_time = min(3 + retry * 2, 15)  # 3, 5, 7, 9, 11, 15秒
                self.logger.info(f"等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
                
            except requests.exceptions.RequestException as e:
                self.logger.warning(f"下载失败（重试 {retry+1}/{self.config.max_retries}）: {str(e)}")
                if path.exists():
                    path.unlink()
                wait_time = min(2 + retry, 10)  # 2, 3, 4, 5, 6, 10秒
                self.logger.info(f"等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
                
            except Exception as e:
                self.logger.error(f"下载过程发生未知错误: {str(e)}")
                if path.exists():
                    path.unlink()
                wait_time = min(2 + retry, 10)
                self.logger.info(f"等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
        return False

    def _merge_files(self, video_path: Path, audio_path: Path, output_path: Path) -> bool:
        try:
            # 检查输入文件是否存在且大小不为0
            if not video_path.exists() or not audio_path.exists():
                self.logger.error("视频或音频文件不存在")
                return False
                
            if video_path.stat().st_size == 0 or audio_path.stat().st_size == 0:
                self.logger.error("视频或音频文件大小为0")
                return False

            # 使用更详细的FFmpeg命令
            cmd = [
                self.config.ffmpeg_path,
                "-y",
                "-loglevel", "error",
                "-i", str(video_path),
                "-i", str(audio_path),
                "-c:v", "copy",
                "-c:a", "copy",
                "-strict", "experimental",
                str(output_path)
            ]
            
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True
            )
            
            # 验证输出文件
            if not output_path.exists() or output_path.stat().st_size == 0:
                self.logger.error("合并后的文件无效")
                return False
                
            return True
        except subprocess.CalledProcessError as e:
            self.logger.error(f"FFmpeg合并失败: {e.stderr}")
            return False
        except Exception as e:
            self.logger.error(f"合并过程发生未知错误: {str(e)}")
            return False


    def download_video(self, bvid: str, cid: int, quality: int, dest_dir: Path, folder_id: str, suffix: str = "") -> bool:
        try:
            if self._is_downloaded(bvid, cid, folder_id):
                self.logger.info(f"跳过已下载内容: {bvid}-{cid} (收藏夹ID: {folder_id})")
                return True

            video_info = self.get_video_info(bvid)
            if not video_info:
                self.logger.error(f"无法获取视频信息: {bvid}")
                return False

            page_info = next((p for p in video_info["pages"] if p["cid"] == cid), None)
            if not page_info:
                self.logger.error(f"未找到分P信息: {bvid}-{cid}")
                return False

            # 生成优化后的文件名
            owner = video_info.get("owner", {})
            up_name = owner.get("name", "unknown").strip()
            base_filename = self._generate_filename(video_info, page_info, up_name, suffix)
            output_name = f"{base_filename}.mp4"

            # 处理保存路径和文件名冲突
            if dest_dir is None:
                dest_dir = self.config.save_path
            dest_dir.mkdir(parents=True, exist_ok=True)
            output_path = dest_dir / output_name

            # 处理文件名冲突
            counter = 1
            while output_path.exists():
                output_name = f"{base_filename}_{counter}.mp4"
                output_path = dest_dir / output_name
                counter += 1

            # 获取媒体URL
            video_url, audio_url = self._get_media_urls(bvid, cid, quality)
            if not video_url:
                self.logger.error(f"无法获取媒体URL: {bvid}-{cid}")
                return False
            
            # 检查是否为单文件格式（FLV/MP4，音频URL为None）
            is_single_file_format = audio_url is None

            if is_single_file_format:
                # 单文件格式（FLV/MP4）：直接下载到最终文件
                self.logger.info(f"检测到单文件格式，直接下载: {bvid}-{cid}")
                download_success = self._download_media(video_url, output_path)
                if not download_success:
                    self.logger.error(f"单文件下载失败: {bvid}-{cid}")
                    return False
            else:
                # DASH格式：分别下载视频和音频，然后合并
                self.logger.info(f"检测到DASH格式，分别下载视频和音频: {bvid}-{cid}")
                
                # 创建临时文件，使用简短的命名方式
                temp_prefix = f"{bvid}_{cid}"
                temp_video = self.config.temp_dir / f"{temp_prefix}_v.m4s"
                temp_audio = self.config.temp_dir / f"{temp_prefix}_a.m4s"

                # 下载视频和音频
                video_success = self._download_media(video_url, temp_video)
                if not video_success:
                    self.logger.error(f"视频下载失败: {bvid}-{cid}")
                    return False

                audio_success = self._download_media(audio_url, temp_audio)
                if not audio_success:
                    self.logger.error(f"音频下载失败: {bvid}-{cid}")
                    temp_video.unlink(missing_ok=True)
                    return False

                # 合并文件
                merge_success = self._merge_files(temp_video, temp_audio, output_path)
                if not merge_success:
                    self.logger.error(f"文件合并失败: {bvid}-{cid}")
                    temp_video.unlink(missing_ok=True)
                    temp_audio.unlink(missing_ok=True)
                    return False

                # 清理临时文件
                temp_video.unlink(missing_ok=True)
                temp_audio.unlink(missing_ok=True)

            # 保存下载记录
            self._save_download_entry(bvid, cid, quality, base_filename, up_name, folder_id)
            
            self.logger.info(f"下载成功: {output_name}")
            return True

        except Exception as e:
            self.logger.error(f"下载流程异常: {str(e)}")
            # 清理临时文件
            if 'temp_video' in locals():
                temp_video.unlink(missing_ok=True)
            if 'temp_audio' in locals():
                temp_audio.unlink(missing_ok=True)
            return False

    def _get_media_urls(self, bvid: str, cid: int, quality: int) -> Tuple[Optional[str], Optional[str]]:
        """
        获取媒体文件地址，支持多种API接口和参数组合
        并优先选取 hi-res（id==30251）的音频
        """
        # 定义多种API参数组合
        api_configs = [
            {
                "name": "标准DASH接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": quality,
                    "fnval": 4048,
                    "fourk": 1,
                    "fnver": 0
                }
            },
            {
                "name": "简化DASH接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": quality,
                    "fnval": 16,  # 只请求DASH格式
                    "fnver": 0
                }
            },
            {
                "name": "传统FLV接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": quality,
                    "fnval": 0,  # 请求FLV格式
                    "fnver": 0
                }
            },
            {
                "name": "移动端接口",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": quality,
                    "fnval": 16,
                    "fourk": 1,
                    "fnver": 0,
                    "platform": "html5"
                }
            },
            {
                "name": "备用接口1",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": quality,
                    "fnval": 1,  # 请求MP4格式
                    "fnver": 0
                }
            },
            {
                "name": "备用接口2",
                "params": {
                    "bvid": bvid,
                    "cid": cid,
                    "qn": quality,
                    "fnval": 0,  # 请求FLV格式
                    "fnver": 0,
                    "platform": "web"
                }
            }
        ]
        
        for config in api_configs:
            try:
                self.logger.info(f"尝试使用{config['name']}获取媒体URL: BVID={bvid}, CID={cid}, Quality={quality}")
                
                # 为某些接口添加WBI签名
                params = config["params"].copy()
                if config["name"] in ["标准DASH接口", "简化DASH接口"]:
                    params = self._generate_wbi_sign_optimized(params)
                
                data = self._request_with_412_retry(
                    "https://api.bilibili.com/x/player/playurl",
                    params=params
                )
                
                if not data:
                    self.logger.warning(f"{config['name']}返回空数据")
                    continue
                    
                if data.get("code") != 0:
                    error_code = data.get("code")
                    error_message = data.get("message", "未知错误")
                    
                    # 特殊处理常见错误
                    if error_code == 87008:
                        self.logger.warning(f"{config['name']}返回87008错误: {error_message} (可能是权限不足或视频需要登录)")
                    elif error_code == -404:
                        self.logger.warning(f"{config['name']}返回404错误: {error_message} (视频可能不存在或已删除)")
                    elif error_code == -403:
                        self.logger.warning(f"{config['name']}返回403错误: {error_message} (访问被拒绝)")
                    elif error_code == -400:
                        self.logger.warning(f"{config['name']}返回400错误: {error_message} (请求参数错误)")
                    elif error_code == -412:
                        self.logger.warning(f"{config['name']}返回412错误: {error_message} (请求过于频繁，需要等待)")
                    else:
                        self.logger.warning(f"{config['name']}返回错误: code={error_code}, message={error_message}")
                    continue
                
                # 尝试解析DASH格式
                dash = data.get("data", {}).get("dash")
                if dash:
                    self.logger.info(f"{config['name']}成功获取DASH数据")
                    video_stream = max((v for v in dash.get("video", []) if v.get("id") == quality),
                                       key=lambda x: x.get("bandwidth", 0),
                                       default=None)
                    hi_res_audio = next((a for a in dash.get("audio", []) if a.get("id") == 30251), None)
                    if hi_res_audio is not None:
                        audio_stream = hi_res_audio
                    else:
                        audio_stream = max(dash.get("audio", []), key=lambda x: x.get("bandwidth", 0), default=None)
                    
                    if video_stream and audio_stream:
                        video_url = video_stream.get("baseUrl") or video_stream.get("base_url")
                        audio_url = audio_stream.get("baseUrl") or audio_stream.get("base_url")
                        if video_url and audio_url:
                            self.logger.info(f"{config['name']}成功获取媒体URL")
                            return video_url, audio_url
                
                # 尝试解析FLV/MP4格式
                durl = data.get("data", {}).get("durl")
                if durl and len(durl) > 0:
                    self.logger.info(f"{config['name']}获取到FLV/MP4格式数据")
                    # 对于FLV/MP4格式，视频和音频是合并的
                    video_url = durl[0].get("url")
                    if video_url:
                        self.logger.info(f"{config['name']}成功获取FLV/MP4媒体URL")
                        return video_url, None  # FLV/MP4格式没有单独的音频URL
                
                self.logger.warning(f"{config['name']}无法解析媒体流数据")
                
            except Exception as e:
                self.logger.warning(f"{config['name']}请求异常: {str(e)}")
                continue
        
        self.logger.error(f"所有API接口都无法获取媒体URL: BVID={bvid}, CID={cid}, Quality={quality}")
        return None, None

    def _generate_filename(self, video_info: Dict, page_info: Dict, up_name: str, suffix: str) -> str:
        """
        生成优化后的文件名
        参数:
            video_info: 视频信息字典
            page_info: 分P信息字典
            up_name: UP主名称
            suffix: 特殊后缀
        返回:
            优化后的文件名（不含扩展名）
        """
        # 清理基础标题
        raw_title = video_info["title"]
        base_title = re.sub(
            r'[\\/:*?"<>|【】()\[\]《》\s\U00010000-\U0010ffff]',  # 过滤特殊符号和表情
            " ", 
            raw_title
        ).strip()
        
        # 限制标题长度，考虑路径长度限制
        # 假设路径前缀长度为50（包括目录名和扩展名）
        max_title_length = min(self.config.max_title_length, 150)
        base_title = re.sub(r'\s+', ' ', base_title)[:max_title_length]

        # 处理分P信息
        page_num = page_info.get("page", 1)
        total_pages = len(video_info.get("pages", []))
        page_part = re.sub(r'[\\/:*?"<>|]', "", page_info['part']).strip()
        
        # 智能分P后缀处理
        page_suffix = ""
        if total_pages > 1:
            if page_part.lower() in raw_title.lower():  # 分P名已包含在标题中
                page_suffix = f"_P{page_num}"
            else:
                # 限制分P名称长度
                page_suffix = f"_{page_part[:15]}"  # 保留有区分度的部分

        # 处理UP主名称
        up_display = ""
        if up_name != "unknown":
            cleaned_up = re.sub(r'[^a-zA-Z0-9\u4e00-\u9fa5]', '', up_name)  # 去除非中英文字符
            up_display = f"-{cleaned_up[:self.config.upname_max_length]}"

        # 组合各部分
        filename = f"{base_title}{page_suffix}{up_display}{suffix}"
        filename = re.sub(r'_{2,}', '_', filename)  # 清理连续下划线
        
        # 确保最终文件名不超过系统限制
        max_length = min(self.config.max_filename_length, 240)  # 考虑路径长度限制
        return filename[:max_length]
    
    


    def process_folder(self, folder: Dict):
        folder_id = folder["id"]
        folder_title = re.sub(r'[\\/:*?"<>|]', "", folder["title"]).strip() or str(folder_id)
        folder_dir = self.config.save_path / folder_title
        folder_dir.mkdir(parents=True, exist_ok=True)
        
        self.logger.info(f"="*60)
        self.logger.info(f"开始处理收藏夹: {folder_title} (ID: {folder_id})")
        self.logger.info(f"保存路径: {folder_dir}")
        
        # 获取收藏夹详细信息
        folder_info = self.get_folder_info(folder_id)
        if folder_info:
            media_count = folder_info.get("media_count", folder_info.get("media_num", 0))
            self.logger.info(f"收藏夹信息: 视频数量={media_count}, 创建者={folder_info.get('upper', {}).get('name', '未知')}")
        else:
            self.logger.warning("无法获取收藏夹详细信息，使用默认信息")
        
        self.logger.info(f"="*60)
        
        # 步骤1: 获取收藏夹中的所有视频BVID
        self.logger.info(f"步骤 1/3: 正在获取收藏夹中的视频列表...")
        start_time = time.time()
        
        # 使用旧版本的收藏夹内容API，确保能获取到所有视频
        medias = self._get_paginated_data(
            "https://api.bilibili.com/medialist/gateway/base/spaceDetail",
            {
                "media_id": folder_id,
                "platform": "web",
                "ts": int(time.time() * 1000)
            },
            data_key="medias"
        )
        
        fetch_time = time.time() - start_time
        self.logger.info(f"视频列表获取完成，耗时: {fetch_time:.2f}秒")

        # 提取所有BVID
        self.logger.info(f"正在解析视频信息...")
        bvids = []
        for i, media in enumerate(medias, 1):
            bvid = media.get("bvid")
            if bvid:
                bvids.append(bvid)
            if i % 50 == 0:  # 每50个视频显示一次进度
                self.logger.info(f"已解析 {i}/{len(medias)} 个视频信息")
        
        if not bvids:
            self.logger.warning(f"收藏夹[{folder_title}] 没有找到有效的视频")
            return
        
        self.logger.info(f"收藏夹[{folder_title}] 解析完成，共获取到 {len(bvids)} 个有效视频")
        
        # 步骤2: BVID级别快速对比
        self.logger.info(f"步骤 2/3: 正在进行BVID级别快速对比...")
        self._quick_bvid_compare_and_download(bvids, folder_dir, folder_id, folder_title)
    
    def _quick_bvid_compare_and_download(self, bvids: List[str], folder_dir: Path, folder_id: str, folder_title: str):
        """快速BVID对比并下载未下载的视频"""
        if not bvids:
            self.logger.warning(f"收藏夹[{folder_title}] 没有视频")
            return
        
        self.logger.info(f"开始BVID级别快速对比...")
        compare_start_time = time.time()
        
        # 批量检查已下载的BVID
        downloaded_bvids = self.batch_check_downloaded_bvids(bvids, folder_id)
        
        # 进行BVID级别对比
        undownloaded_bvids = []
        already_downloaded_count = 0
        
        self.logger.info(f"开始BVID级别对比...")
        for i, bvid in enumerate(bvids, 1):
            if bvid in downloaded_bvids:
                self.logger.info(f"  [{i}/{len(bvids)}] ✓ 已下载: {bvid}")
                already_downloaded_count += 1
            else:
                self.logger.info(f"  [{i}/{len(bvids)}] ✗ 未下载: {bvid}")
                undownloaded_bvids.append(bvid)
        
        compare_time = time.time() - compare_start_time
        
        # 显示对比统计
        self.logger.info(f"BVID对比完成，耗时: {compare_time:.2f}秒")
        self.logger.info(f"BVID对比完成统计:")
        self.logger.info(f"  - 总视频数: {len(bvids)}")
        self.logger.info(f"  - 已下载视频: {already_downloaded_count}")
        self.logger.info(f"  - 需要下载视频: {len(undownloaded_bvids)}")
        
        if not undownloaded_bvids:
            self.logger.info(f"✓ 所有视频都已下载完成！")
            return
        
        # 步骤3: 下载未下载的视频
        self.logger.info(f"步骤 3/3: 开始下载未下载的视频...")
        self._download_undownloaded_videos(undownloaded_bvids, folder_dir, folder_id, folder_title)
    
    def _download_undownloaded_videos(self, bvids: List[str], folder_dir: Path, folder_id: str, folder_title: str):
        """下载未下载的视频列表"""
        if not bvids:
            return
        
        self.logger.info(f"开始下载 {len(bvids)} 个未下载的视频...")
        download_start_time = time.time()
        
        success_count = 0
        failed_count = 0
        
        for i, bvid in enumerate(bvids, 1):
            self.logger.info(f"UP[{folder_title}] 下载进度 [{i}/{len(bvids)}]: {bvid}")
            
            try:
                # 获取视频信息
                video_info = self.get_video_info(bvid)
                if not video_info:
                    self.logger.error(f"  ✗ 无法获取视频信息: {bvid}")
                    failed_count += 1
                else:
                    # 显示视频基本信息
                    self.logger.info(f"  视频标题: {video_info['title']}")
                    pages = video_info.get("pages", [])
                    self.logger.info(f"  分P数量: {len(pages)}")
                    
                    # 下载每个分P
                    for j, page in enumerate(pages, 1):
                        cid = page["cid"]
                        part_title = page.get("part", f"分P{j}")
                        duration = page.get("duration", 0)
                        
                        # 格式化时长
                        minutes = duration // 60
                        seconds = duration % 60
                        duration_str = f"{minutes:02d}:{seconds:02d}"
                        
                        self.logger.info(f"    分P{j}: {part_title} (时长: {duration_str})")
                        
                        # 检查该分P是否已下载
                        if self._is_downloaded(bvid, cid, folder_id):
                            self.logger.info(f"    ✓ 分P{j} 已下载，跳过")
                            continue
                        
                        # 获取可用质量并选择最高质量
                        qualities = self.get_available_qualities(bvid, cid)
                        if not qualities:
                            self.logger.error(f"    ✗ 分P{j} 无法获取清晰度信息")
                            failed_count += 1
                            continue
                        
                        # 选择最高质量
                        quality = self._select_highest_quality(qualities)
                        
                        self.logger.info(f"    选择清晰度: {qualities.get(quality, '未知')} (质量码: {quality})")
                        
                        # 下载该分P
                        success = self.download_video(bvid, cid, quality, folder_dir, folder_id)
                        if success:
                            success_count += 1
                            self.logger.info(f"    ✓ 分P{j} 下载成功")
                        else:
                            failed_count += 1
                            self.logger.error(f"    ✗ 分P{j} 下载失败")
                
            except Exception as e:
                self.logger.error(f"  ✗ 处理视频 {bvid} 时发生异常: {str(e)}")
                failed_count += 1
            
            # 添加请求间隔 - 确保每两个视频之间都有间隔，无论成功还是失败
            if i < len(bvids):
                self.logger.info(f"  等待 {self.config.request_interval} 秒后继续下一个视频...")
                time.sleep(self.config.request_interval)
        
        download_time = time.time() - download_start_time
        
        # 显示下载统计
        self.logger.info(f"下载完成，耗时: {download_time:.2f}秒")
        self.logger.info(f"下载统计:")
        self.logger.info(f"  - 成功下载: {success_count} 个分P")
        self.logger.info(f"  - 下载失败: {failed_count} 个分P")
        
        if failed_count == 0:
            self.logger.info(f"✓ 所有视频下载完成！")
        else:
            self.logger.warning(f"⚠ 有 {failed_count} 个分P下载失败")
    

    def _select_highest_quality(self, qualities: Dict[int, str]) -> int:
        allowed = {16, 32, 64, 80, 112, 116, 120, 125, 127}
        avail = allowed.intersection(set(qualities.keys()))
        return max(avail) if avail else max(qualities.keys())

    
    def _request_with_412_retry(self, url: str, params: dict = None, method: str = 'GET') -> Optional[dict]:
        """带412错误重试的请求封装，简化版本"""
        retry_count = 0
        params = params or {}
        
        while retry_count <= self.config.retry_412_max:
            try:
                resp = self.session.request(
                    method,
                    url,
                    params=params,
                    timeout=60
                )
                resp.raise_for_status()
                return resp.json()
                
            except requests.HTTPError as e:
                if resp.status_code == 412:
                    retry_count += 1
                    self.logger.warning(
                        f"遇到412错误，将在{self.config.retry_412_delay}秒后重试 "
                        f"({retry_count}/{self.config.retry_412_max})"
                    )
                    time.sleep(self.config.retry_412_delay)
                    continue
                raise e
            except Exception as e:
                raise e
                
        self.logger.error(f"412错误重试次数耗尽，放弃请求")
        return None
    
    def _log_error_suggestions(self, error_code: int, operation: str):
        """记录错误代码的建议解决方案"""
        suggestions = {
            87008: [
                "可能原因：视频需要登录权限或会员权限",
                "建议：检查cookies是否有效，确保已登录B站账号",
                "建议：尝试在浏览器中手动访问该视频，确认是否需要登录",
                "建议：检查视频是否为付费内容或需要特殊权限"
            ],
            -404: [
                "可能原因：视频不存在或已被删除",
                "建议：检查BVID是否正确",
                "建议：在浏览器中确认视频是否可以正常访问"
            ],
            -403: [
                "可能原因：访问被拒绝或IP被限制",
                "建议：检查cookies是否过期",
                "建议：尝试更换网络环境或使用VPN"
            ],
            -400: [
                "可能原因：请求参数错误",
                "建议：检查API参数是否正确",
                "建议：更新程序到最新版本"
            ]
        }
        
        if error_code in suggestions:
            self.logger.error(f"{operation}失败，错误代码: {error_code}")
            self.logger.error("可能的解决方案:")
            for suggestion in suggestions[error_code]:
                self.logger.error(f"  - {suggestion}")
        else:
            self.logger.error(f"{operation}失败，未知错误代码: {error_code}")
            self.logger.error("建议：检查网络连接和cookies有效性")

# ===================== 主程序 =====================
def main():
    try:
        config_path = Path(__file__).parent / "config" / "config.json"
        with open(config_path, encoding="utf-8") as f:
            config_data = json.load(f)
    except FileNotFoundError:
        print(f"错误：配置文件不存在于 {config_path}")
        return
    except json.JSONDecodeError:
        print("错误：配置文件格式不正确")
        return

    config = Config(
        cookies=config_data.get("cookies", ""),
        save_path=Path(config_data.get("save_path", "./downloads")),
        ffmpeg_path=config_data.get("ffmpeg_path", "ffmpeg"),
        request_interval=config_data.get("request_interval", 1.5),
        max_retries=config_data.get("max_retries", 3),
        history_db=Path(config_data.get("history_db", "./config/download_history.db")),
        temp_dir=Path(config_data.get("temp_dir", "./temp")),
        max_title_length=config_data.get("max_title_length", 80),
        max_filename_length=config_data.get("max_filename_length", 240),
        upname_max_length=config_data.get("upname_max_length", 10),
        auto_download=config_data.get("auto_download", False),
        interval_hours=config_data.get("interval_hours", 6),
        target_folders=config_data.get("target_folders", [])
    )

    try:
        program_start_time = time.time()
        
        print("\n" + "=" * 80)
        print("    B站收藏夹视频批量下载器")
        print("=" * 80)
        
        downloader = BilibiliDownloader(config)
        
        print(f"正在获取收藏夹列表...")
        folders = downloader.get_user_folders()
        
        if not folders:
            downloader.logger.error("无法获取收藏夹列表")
            return

        print(f"获取到 {len(folders)} 个收藏夹")
        
        # 如果配置了目标收藏夹，只处理指定的收藏夹
        target_folders = config.target_folders
        if target_folders:
            folders = [f for f in folders if f["id"] in target_folders]
            if not folders:
                downloader.logger.error("未找到指定的收藏夹")
                return
            print(f"按配置过滤后，将处理 {len(folders)} 个收藏夹")
        
        # 显示收藏夹列表
        print("\n将要处理的收藏夹:")
        for i, folder in enumerate(folders, 1):
            folder_title = folder.get("title", "未知")
            folder_id = folder.get("id", "unknown")
            media_count = folder.get("media_count", 0)
            print(f"  {i}. {folder_title} (ID: {folder_id}, 视频数: {media_count})")
        
        print("\n" + "=" * 80)
        print(f"开始批量处理 {len(folders)} 个收藏夹")
        print("=" * 80)
        
        # 处理所有收藏夹
        total_success = 0
        total_failed = 0
        
        for i, folder in enumerate(folders, 1):
            folder_start_time = time.time()
            folder_title = folder.get("title", "未知")
            
            print(f"\n▶▶▶ [{i}/{len(folders)}] 开始处理收藏夹: {folder_title}")
            
            try:
                downloader.process_folder(folder)
                folder_time = time.time() - folder_start_time
                print(f"✓ 收藏夹 '{folder_title}' 处理完成 (耗时: {folder_time/60:.1f}分钟)")
                total_success += 1
            except Exception as e:
                folder_time = time.time() - folder_start_time
                print(f"✗ 收藏夹 '{folder_title}' 处理失败: {str(e)} (耗时: {folder_time/60:.1f}分钟)")
                downloader.logger.error(f"收藏夹处理异常: {str(e)}")
                total_failed += 1
            
            # 显示总体进度
            if i < len(folders):
                remaining = len(folders) - i
                elapsed = time.time() - program_start_time
                avg_time = elapsed / i
                eta = avg_time * remaining
                print(f"总体进度: {i}/{len(folders)} 个收藏夹完成，预计剩余时间: {eta/60:.1f}分钟")
        
        # 显示最终统计
        program_time = time.time() - program_start_time
        
        print("\n" + "=" * 80)
        print("批量下载任务全部完成！")
        print("=" * 80)
        print(f"总耗时: {program_time/60:.1f} 分钟 ({program_time/3600:.1f} 小时)")
        print(f"成功处理: {total_success} 个收藏夹")
        print(f"处理失败: {total_failed} 个收藏夹")
        print(f"成功率: {total_success/(total_success+total_failed)*100:.1f}%" if (total_success+total_failed) > 0 else "成功率: 0%")
        print("=" * 80)

    except Exception as e:
        logging.error(f"程序运行失败: {str(e)}")

if __name__ == "__main__":
    main()
