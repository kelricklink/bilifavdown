import os
import re
import time
import json
import logging
import requests
import subprocess
import sqlite3
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Set
from dataclasses import dataclass, field
from http.cookies import SimpleCookie, CookieError
from tqdm import tqdm
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import random
import hashlib
import base64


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
    request_interval: float = 1.5
    max_retries: int = 3
    history_file: Path = Path("./config/download_history.db")
    temp_dir: Path = Path("./temp")
    max_title_length: int = 80
    max_filename_length: int = 240
    upname_max_length: int = 10
    auto_download: bool = False
    interval_hours: int = 6
    retry_412_max: int = 3  # 默认重试3次
    retry_412_delay: int = 120  # 默认等待120秒
    target_uids: List[str] = field(default_factory=list)  # 可选，仅下载指定UID的UP
    exclude_uids: List[str] = field(default_factory=list)  # 可选，排除的UID列表

    def __post_init__(self):
        self.save_path = self._resolve_path(self.save_path)
        self.history_file = self._resolve_path(self.history_file)
        self.temp_dir = self._resolve_path(self.temp_dir)
        
        self.save_path.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        
        # 初始化数据库
        self._init_database()

    def _resolve_path(self, path: Path) -> Path:
        """Convert relative path to absolute based on project root"""
        if path.is_absolute():
            return path
        return Path(__file__).parent / path

    def _init_database(self):
        """初始化SQLite数据库"""
        try:
            # 确保config目录存在
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            
            # 连接数据库
            conn = sqlite3.connect(str(self.history_file))
            cursor = conn.cursor()
            
            # 创建下载历史表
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
            conn.close()
            
            # 检查是否需要从JSON文件迁移数据
            self._migrate_from_json()
            
        except Exception as e:
            print(f"数据库初始化失败: {str(e)}")
            raise

    def _migrate_from_json(self):
        """从JSON文件迁移数据到数据库"""
        try:
            json_file = self.history_file.parent / "download_history.json"
            if not json_file.exists():
                return
                
            # 检查数据库是否已有数据
            conn = sqlite3.connect(str(self.history_file))
            cursor = conn.cursor()
            cursor.execute('SELECT COUNT(*) FROM download_history')
            count = cursor.fetchone()[0]
            
            if count > 0:
                print("数据库已有数据，跳过JSON迁移")
                conn.close()
                return
                
            print("开始从JSON文件迁移数据到数据库...")
            
            # 读取JSON文件
            with open(json_file, "r", encoding="utf-8") as f:
                records = json.load(f)
            
            # 批量插入数据
            insert_data = []
            for record in records:
                insert_data.append((
                    record["bvid"],
                    record["cid"],
                    record["quality"],
                    record["title"],
                    record["up"],
                    record["folder_id"],
                    record["timestamp"]
                ))
            
            cursor.executemany('''
                INSERT OR IGNORE INTO download_history 
                (bvid, cid, quality, title, up_name, folder_id, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', insert_data)
            
            conn.commit()
            conn.close()
            
            print(f"成功迁移 {len(insert_data)} 条记录到数据库")
            
            # 备份原JSON文件
            backup_file = json_file.with_suffix('.json.backup')
            json_file.rename(backup_file)
            print(f"原JSON文件已备份为: {backup_file}")
            
        except Exception as e:
            print(f"JSON数据迁移失败: {str(e)}")
            # 迁移失败不应该影响程序运行


# ===================== 核心下载器类 =====================
class BilibiliDownloader:
    def __init__(self, config: Config):
        self.config = config
        self.session = get_session_with_retries()
        self._init_session()
        self.logger = self._setup_logger()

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

    # ------------------- 下载记录管理 -------------------
    def _load_download_history(self) -> Set[Tuple[str, int, str]]:
        """从数据库加载下载历史记录，返回(bvid, cid, folder_id)的集合"""
        try:
            conn = sqlite3.connect(str(self.config.history_file))
            cursor = conn.cursor()
            
            cursor.execute('''
                SELECT bvid, cid, folder_id 
                FROM download_history
            ''')
            
            records = cursor.fetchall()
            conn.close()
            
            return {(record[0], record[1], record[2]) for record in records}
            
        except Exception as e:
            self.logger.error(f"加载历史记录失败: {str(e)}")
            return set()

    def _save_download_entry(self, bvid: str, cid: int, quality: int, title: str, up_name: str, folder_id: str):
        """保存下载记录到数据库"""
        max_retries = 3
        retry_delay = 2  # 重试间隔秒数
        
        for attempt in range(max_retries):
            try:
                self.logger.debug(f"保存下载记录 - 尝试 {attempt + 1}/{max_retries}: BVID={bvid}, CID={cid}, FolderID={folder_id}")
                
                conn = sqlite3.connect(str(self.config.history_file))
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
                conn.close()
                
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
        """检查视频在指定UP中是否已下载"""
        max_retries = 3
        retry_delay = 2  # 重试间隔秒数
        
        for attempt in range(max_retries):
            try:
                self.logger.debug(f"检查下载状态 - 尝试 {attempt + 1}/{max_retries}: BVID={bvid}, CID={cid}, FolderID={folder_id}")
                
                conn = sqlite3.connect(str(self.config.history_file))
                cursor = conn.cursor()
                
                cursor.execute('''
                    SELECT 1 FROM download_history 
                    WHERE bvid = ? AND cid = ? AND folder_id = ?
                    LIMIT 1
                ''', (bvid, cid, folder_id))
                
                result = cursor.fetchone()
                conn.close()
                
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

    def _generate_wbi_sign(self, params: dict) -> dict:
        """生成 wbi 签名参数"""
        wbi_keys = self._get_wbi_keys()
        if not wbi_keys:
            return params
            
        img_key, sub_key = wbi_keys
        mixin_key = img_key + sub_key
        
        # 按字母顺序排序参数
        sorted_params = sorted(params.items())
        
        # 生成签名字符串
        sign_str = ""
        for key, value in sorted_params:
            sign_str += f"{key}={value}&"
        sign_str = sign_str.rstrip("&")
        
        # 添加 mixin key
        sign_str += mixin_key
        
        # MD5 哈希
        w_rid = hashlib.md5(sign_str.encode()).hexdigest()
        
        # 添加时间戳
        wts = str(int(time.time()))
        
        params["w_rid"] = w_rid
        params["wts"] = wts
        
        return params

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

    # ------------------- 关注与空间视频获取 -------------------
    def _get_current_uid(self) -> Optional[str]:
        """从 cookies 中解析当前登录用户 UID (DedeUserID)"""
        try:
            cookies = SimpleCookie()
            cookies.load(self.config.cookies.strip())
            dede_userid = cookies.get("DedeUserID")
            return dede_userid.value if dede_userid else None
        except Exception:
            return None

    def get_followings(self) -> List[Dict]:
        """获取当前用户关注列表，返回每项包含 mid 与 uname"""
        uid = self._get_current_uid()
        if not uid:
            self.logger.error("无法从 cookies 解析用户UID，获取关注列表失败")
            return []
        results = []
        page = 1
        page_size = 50
        self.logger.info(f"开始获取关注列表，uid={uid}")
        while True:
            try:
                params = {
                    "vmid": uid,
                    "pn": page,
                    "ps": page_size,
                    "order": "desc",
                    "order_type": "attention",
                    "ts": int(time.time() * 1000)
                }
                data = self._request_with_412_retry(
                    "https://api.bilibili.com/x/relation/followings",
                    params=params
                )
                if not data or data.get("code") != 0:
                    break
                lst = (data.get("data") or {}).get("list", [])
                results.extend(lst)
                self.logger.info(f"关注列表 第{page}页 返回{len(lst)}项，累计{len(results)}项")
                if len(lst) < page_size:
                    break
                page += 1
                time.sleep(self.config.request_interval)
            except Exception as e:
                self.logger.error(f"获取关注列表失败: {str(e)}")
                break
        self.logger.info(f"关注列表获取完成，总计{len(results)}项")
        return results

    def get_user_uploaded_bvids(self, mid: str) -> List[str]:
        """获取指定UP主投稿视频的 bvid 列表（基于B站API文档实现）"""
        bvids: List[str] = []
        page = 1
        page_size = 30
        total_count = None
        over_freq_retries = 0
        max_over_freq_retries = max(2, self.config.max_retries)
        self.logger.info(f"开始获取UP(mid={mid})的投稿视频列表")
        
        # 使用B站API文档中的空间视频接口
        wbi_url = "https://api.bilibili.com/x/space/wbi/arc/search"
        fallback_url = "https://api.bilibili.com/x/space/arc/search"
        
        while True:
            try:
                # 基础参数
                base_params = {
                    "mid": mid,
                    "pn": page,
                    "ps": page_size,
                    "order": "pubdate",
                    "platform": "web",
                    "web_location": "1550101"
                }
                
                # 使用优化的WBI签名
                params = self._generate_wbi_sign_optimized(base_params.copy())
                url = wbi_url
                
                # 如果WBI签名失败，使用原始接口
                if "w_rid" not in params:
                    params = {
                        "mid": mid,
                        "pn": page,
                        "ps": page_size,
                        "order": "pubdate",
                        "index": 1,
                        "jsonp": "json",
                        "ts": int(time.time() * 1000)
                    }
                    url = fallback_url
                    self.logger.info(f"UP(mid={mid}) 使用原始接口")
                else:
                    self.logger.info(f"UP(mid={mid}) 使用WBI签名接口")
                
                data = self._request_with_412_retry(url, params=params)
                if not data:
                    self.logger.warning(f"UP(mid={mid}) 投稿接口无数据返回，page={page}")
                    break
                if data.get("code") != 0:
                    # -799: 请求过于频繁，指数退避重试
                    if data.get("code") == -799 and over_freq_retries < max_over_freq_retries:
                        over_freq_retries += 1
                        backoff = min(60.0, (2 ** (over_freq_retries - 1)) * self.config.request_interval)
                        jitter = random.uniform(0, self.config.request_interval)
                        wait_s = backoff + jitter
                        self.logger.warning(
                            f"UP(mid={mid}) 过于频繁(-799)，第{over_freq_retries}/{max_over_freq_retries}次退避 {wait_s:.1f}s 后重试，page={page}"
                        )
                        time.sleep(wait_s)
                        # 不翻页，原页重试
                        continue
                    self.logger.warning(
                        f"UP(mid={mid}) 投稿接口返回异常 code={data.get('code')} msg={data.get('message')} page={page}"
                    )
                    break
                data_data = data.get("data") or {}
                page_meta = data_data.get("page") or {}
                if total_count is None:
                    total_count = page_meta.get("count")
                    self.logger.info(
                        f"UP(mid={mid}) 投稿总数(接口page.count)={total_count} ps={page_meta.get('ps')} pn={page_meta.get('pn')}"
                    )
                data_list = (data_data.get("list") or {}).get("vlist", [])
                if not data_list:
                    # 没有列表项，结合总数给出提示
                    if total_count is None:
                        self.logger.info(f"UP(mid={mid}) 投稿列表为空 (接口未返回总数)")
                    elif int(total_count or 0) == 0:
                        self.logger.info(f"UP(mid={mid}) 投稿总数为0，可能无公开投稿或全部下架/转私")
                    else:
                        self.logger.warning(
                            f"UP(mid={mid}) 投稿count={total_count}但列表为空，可能接口变更/需要wbi签名/被限流"
                        )
                    break
                for item in data_list:
                    bvid = item.get("bvid")
                    if bvid:
                        bvids.append(bvid)
                self.logger.info(f"UP(mid={mid}) 投稿 第{page}页 返回{len(data_list)}项，累计{len(bvids)}项")
                if len(data_list) < page_size:
                    break
                # 下一页前小憩，降低风控
                time.sleep(self.config.request_interval)
                page += 1
            except Exception as e:
                self.logger.error(f"获取用户[{mid}]投稿失败: {str(e)}")
                break
        self.logger.info(f"UP(mid={mid}) 投稿获取完成，总计{len(bvids)}项")
        return bvids

    # ------------------- 视频处理 -------------------
    def get_video_info(self, bvid: str) -> Optional[Dict]:
        try:
            resp = self.session.get(f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}", timeout=60)
            resp.raise_for_status()
            data = resp.json()
            if data["code"] != 0:
                self.logger.error(f"视频信息获取失败: {data.get('message')}")
                return None
            return data["data"]
        except Exception as e:
            self.logger.error(f"请求异常: {str(e)}")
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
            }
        ]
        
        for config in api_configs:
            try:
                self.logger.debug(f"尝试使用{config['name']}获取清晰度信息: BVID={bvid}, CID={cid}")
                
                data = self._request_with_412_retry(
                    "https://api.bilibili.com/x/player/playurl",
                    params=config["params"]
                )
                
                if not data:
                    self.logger.warning(f"{config['name']}返回空数据")
                    continue
                    
                if data.get("code") != 0:
                    self.logger.warning(f"{config['name']}返回错误: code={data.get('code')}, message={data.get('message')}")
                    continue
                
                # 解析清晰度信息
                data_data = data.get("data", {})
                accept_quality = data_data.get("accept_quality", [])
                accept_description = data_data.get("accept_description", [])
                
                if not accept_quality or not accept_description:
                    self.logger.warning(f"{config['name']}未返回清晰度信息")
                    continue
                
                qualities = {}
                for qn, desc in zip(accept_quality, accept_description):
                    if ":" in desc:
                        _, desc_part = desc.split(":", 1)
                        qualities[qn] = desc_part.strip()
                    else:
                        qualities[qn] = desc.strip()
                
                if qualities:
                    self.logger.info(f"{config['name']}成功获取{len(qualities)}种清晰度")
                    return qualities
                else:
                    self.logger.warning(f"{config['name']}解析清晰度信息失败")
                    
            except Exception as e:
                self.logger.warning(f"{config['name']}请求异常: {str(e)}")
                continue
        
        self.logger.error(f"所有接口都无法获取清晰度信息: BVID={bvid}, CID={cid}")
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
                
                # 尝试切换CDN节点（通过修改URL参数）
                if retry < self.config.max_retries - 1:
                    self.logger.info("尝试切换CDN节点...")
                    # 这里可以添加CDN切换逻辑
                    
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
            # 注意：下载检查已在process_video中完成，这里不再重复检查
            # 如果调用此方法，说明已经确认需要下载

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
            
            # 验证文件名长度
            base_filename = self._validate_filename_length(base_filename, 200)
            output_name = f"{base_filename}.mp4"
            self.logger.info(f"生成文件名: {output_name}")

            # 处理保存路径和文件名冲突
            if dest_dir is None:
                dest_dir = self.config.save_path
            dest_dir.mkdir(parents=True, exist_ok=True)
            output_path = dest_dir / output_name

            # 处理文件名冲突
            counter = 1
            original_path = output_path
            while output_path.exists():
                self.logger.warning(f"文件名冲突: {output_path.name} 已存在，尝试 {base_filename}_{counter}.mp4")
                output_name = f"{base_filename}_{counter}.mp4"
                output_path = dest_dir / output_name
                counter += 1
                
            if counter > 1:
                self.logger.info(f"文件名冲突解决: {original_path.name} -> {output_path.name}")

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
            
            self.logger.info(f"✓ 下载完成: {output_name} (大小: {output_path.stat().st_size / (1024*1024):.1f}MB)")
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
                    self.logger.warning(f"{config['name']}返回错误: code={data.get('code')}, message={data.get('message')}")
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
        生成优化后的文件名，确保长度在系统限制内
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
                page_suffix = f"_{page_part[:10]}"  # 进一步缩短分P名称

        # 处理UP主名称
        up_display = ""
        if up_name != "unknown":
            cleaned_up = re.sub(r'[^a-zA-Z0-9\u4e00-\u9fa5]', '', up_name)  # 去除非中英文字符
            up_display = f"-{cleaned_up[:self.config.upname_max_length]}"  # 恢复原来的10字符长度

        # 计算各部分长度，动态调整标题长度
        # 预留空间：分P后缀(10) + UP主名称(12) + 特殊后缀(10) + 扩展名(5) + 路径前缀(50) = 87
        reserved_length = 87
        max_available_length = min(self.config.max_filename_length, 200) - reserved_length
        
        # 确保标题长度不超过可用空间
        base_title = re.sub(r'\s+', ' ', base_title)[:max_available_length]

        # 组合各部分
        filename = f"{base_title}{page_suffix}{up_display}{suffix}"
        filename = re.sub(r'_{2,}', '_', filename)  # 清理连续下划线
        
        # 最终长度检查，确保不超过系统限制
        max_length = min(self.config.max_filename_length, 200)  # 进一步缩短最大长度
        if len(filename) > max_length:
            # 如果仍然过长，进一步缩短标题
            title_length = max_length - len(page_suffix) - len(up_display) - len(suffix)
            if title_length > 10:  # 确保标题至少保留10个字符
                base_title = base_title[:title_length]
                filename = f"{base_title}{page_suffix}{up_display}{suffix}"
                filename = re.sub(r'_{2,}', '_', filename)
            else:
                # 如果标题空间不足，使用BVID作为标识
                bvid = video_info.get("bvid", "unknown")
                filename = f"{bvid}{page_suffix}{up_display}{suffix}"
        
        return filename[:max_length]

    def _validate_filename_length(self, filename: str, max_length: int = 200) -> str:
        """
        验证并调整文件名长度，确保不超过系统限制
        """
        if len(filename) <= max_length:
            return filename
        
        # 如果文件名过长，尝试缩短
        self.logger.warning(f"文件名过长 ({len(filename)} 字符)，将缩短至 {max_length} 字符")
        self.logger.warning(f"原文件名: {filename}")
        
        # 缩短文件名
        shortened = filename[:max_length]
        self.logger.info(f"缩短后文件名: {shortened}")
        
        return shortened

    def _select_highest_quality(self, qualities: Dict[int, str]) -> int:
        allowed = {16, 32, 64, 80, 112, 116, 120, 125, 127}
        avail = allowed.intersection(set(qualities.keys()))
        return max(avail) if avail else max(qualities.keys())

    def _request_with_412_retry(self, url: str, params: dict = None, method: str = 'GET') -> Optional[dict]:
        """带412错误重试的请求封装"""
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

    # ------------------- 批量对比下载方法 -------------------
    def get_downloaded_videos_by_folder(self, folder_id: str) -> Set[Tuple[str, int]]:
        """获取指定UP中已下载的视频列表，返回(bvid, cid)的集合"""
        try:
            conn = sqlite3.connect(str(self.config.history_file))
            cursor = conn.cursor()
            
            cursor.execute('''
                SELECT bvid, cid 
                FROM download_history
                WHERE folder_id = ?
            ''', (folder_id,))
            
            records = cursor.fetchall()
            conn.close()
            
            return {(record[0], record[1]) for record in records}
            
        except Exception as e:
            self.logger.error(f"获取已下载视频列表失败: {str(e)}")
            return set()

    def get_downloaded_bvids_by_folder(self, folder_id: str) -> Set[str]:
        """获取指定UP中已下载的视频BVID列表，返回bvid的集合"""
        try:
            conn = sqlite3.connect(str(self.config.history_file))
            cursor = conn.cursor()
            
            cursor.execute('''
                SELECT DISTINCT bvid 
                FROM download_history
                WHERE folder_id = ?
            ''', (folder_id,))
            
            records = cursor.fetchall()
            conn.close()
            
            return {record[0] for record in records}
            
        except Exception as e:
            self.logger.error(f"获取已下载BVID列表失败: {str(e)}")
            return set()

    def get_all_follow_downloaded_bvids(self) -> Set[str]:
        """获取所有关注UP已下载的BVID列表，返回bvid的集合"""
        try:
            conn = sqlite3.connect(str(self.config.history_file))
            cursor = conn.cursor()
            
            cursor.execute('''
                SELECT DISTINCT bvid 
                FROM download_history
                WHERE folder_id LIKE 'follow_%'
            ''')
            
            records = cursor.fetchall()
            conn.close()
            
            return {record[0] for record in records}
            
        except Exception as e:
            self.logger.error(f"获取所有关注UP已下载BVID列表失败: {str(e)}")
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

    def batch_compare_and_download_optimized(self, bvids: List[str], up_dir: Path, folder_id: str, up_name: str):
        """优化的批量对比并下载未下载的视频 - 只对比BVID，避免获取分P信息"""
        if not bvids:
            self.logger.info(f"UP[{up_name}] 没有投稿视频")
            return
        
        self.logger.info(f"UP[{up_name}] 开始优化批量对比下载，共{len(bvids)}个视频")
        
        # 获取已下载的BVID列表
        downloaded_bvids = self.get_downloaded_bvids_by_folder(folder_id)
        self.logger.info(f"UP[{up_name}] 已下载视频数量: {len(downloaded_bvids)}")
        
        # 在BVID级别进行对比
        undownloaded_bvids = []
        already_downloaded_count = 0
        
        self.logger.info(f"UP[{up_name}] 开始BVID级别对比...")
        for i, bvid in enumerate(bvids, 1):
            if bvid in downloaded_bvids:
                self.logger.info(f"  [{i}/{len(bvids)}] ✓ 已下载: {bvid}")
                already_downloaded_count += 1
            else:
                self.logger.info(f"  [{i}/{len(bvids)}] ✗ 未下载: {bvid}")
                undownloaded_bvids.append(bvid)
        
        # 显示对比统计
        self.logger.info(f"UP[{up_name}] BVID对比完成统计:")
        self.logger.info(f"  - 总视频数: {len(bvids)}")
        self.logger.info(f"  - 已下载视频: {already_downloaded_count}")
        self.logger.info(f"  - 需要下载视频: {len(undownloaded_bvids)}")
        
        if not undownloaded_bvids:
            self.logger.info(f"UP[{up_name}] 所有视频都已下载完成")
            return
        
        # 下载未下载的视频
        self.logger.info(f"UP[{up_name}] 开始下载未下载的视频...")
        success_count = 0
        fail_count = 0
        
        for i, bvid in enumerate(undownloaded_bvids, 1):
            self.logger.info(f"UP[{up_name}] 下载进度 [{i}/{len(undownloaded_bvids)}]: {bvid}")
            
            # 获取视频信息
            video_info = self.get_video_info(bvid)
            if not video_info:
                self.logger.error(f"  ✗ 无法获取视频信息")
                fail_count += 1
                continue
            
            title = video_info.get("title", "未知标题")
            pages = video_info.get("pages", [])
            
            if not pages:
                self.logger.error(f"  ✗ 视频无分P信息")
                fail_count += 1
                continue
            
            self.logger.info(f"  视频标题: {title}")
            self.logger.info(f"  分P数量: {len(pages)}")
            
            # 下载所有分P
            video_success = True
            for j, page in enumerate(pages, 1):
                cid = page.get("cid")
                part_title = page.get("part", f"分P{j}")
                duration = page.get("duration", 0)
                duration_str = f"{duration//60:02d}:{duration%60:02d}" if duration > 0 else "未知"
                
                self.logger.info(f"    分P{j}: {part_title} (时长: {duration_str})")
                
                # 获取清晰度信息
                qualities = self.get_available_qualities(bvid, cid)
                if not qualities:
                    self.logger.error(f"      ✗ 无法获取清晰度信息")
                    self.logger.error(f"      可能原因：视频需要登录/会员权限，或API限制")
                    video_success = False
                    continue
                
                # 选择最高清晰度
                selected_quality = self._select_highest_quality(qualities)
                quality_name = qualities.get(selected_quality, '未知')
                self.logger.info(f"      选择清晰度: {selected_quality} ({quality_name})")
                
                # 下载视频
                if self.download_video(bvid, cid, selected_quality, up_dir, folder_id):
                    self.logger.info(f"      ✓ 下载成功")
                else:
                    self.logger.error(f"      ✗ 下载失败")
                    video_success = False
                
                # 添加请求间隔
                time.sleep(self.config.request_interval)
            
            if video_success:
                success_count += 1
            else:
                fail_count += 1
        
        # 显示最终下载统计
        self.logger.info(f"UP[{up_name}] 下载完成统计:")
        self.logger.info(f"  - 成功下载: {success_count} 个视频")
        self.logger.info(f"  - 下载失败: {fail_count} 个视频")
        self.logger.info(f"  - 成功率: {success_count/(success_count+fail_count)*100:.1f}%" if (success_count+fail_count) > 0 else "  - 成功率: 0%")

    def batch_compare_and_download(self, bvids: List[str], up_dir: Path, folder_id: str, up_name: str):
        """批量对比并下载未下载的视频"""
        if not bvids:
            self.logger.info(f"UP[{up_name}] 没有投稿视频")
            return
        
        self.logger.info(f"UP[{up_name}] 开始批量对比下载，共{len(bvids)}个视频")
        
        # 获取已下载的视频列表
        downloaded_set = self.get_downloaded_videos_by_folder(folder_id)
        self.logger.info(f"UP[{up_name}] 已下载视频数量: {len(downloaded_set)}")
        
        # 获取所有视频的分P信息
        all_pages = []
        self.logger.info(f"UP[{up_name}] 正在获取视频详细信息...")
        for i, bvid in enumerate(bvids, 1):
            self.logger.info(f"UP[{up_name}] 获取视频信息 [{i}/{len(bvids)}]: {bvid}")
            pages = self.get_video_pages_info(bvid)
            if pages:
                all_pages.extend(pages)
                self.logger.info(f"UP[{up_name}] 视频 {bvid} 包含 {len(pages)} 个分P")
                # 显示每个分P的详细信息
                for j, page in enumerate(pages, 1):
                    duration = page.get('duration', 0)
                    duration_str = f"{duration//60:02d}:{duration%60:02d}" if duration > 0 else "未知"
                    self.logger.info(f"  └─ 分P{j}: {page['title']} - {page['part']} (时长: {duration_str})")
            else:
                self.logger.warning(f"UP[{up_name}] 视频 {bvid} 获取分P信息失败")
            time.sleep(self.config.request_interval)  # 避免请求过于频繁
        
        self.logger.info(f"UP[{up_name}] 获取到{len(all_pages)}个分P")
        
        # 详细对比每个分P
        self.logger.info(f"UP[{up_name}] 开始详细对比...")
        undownloaded_pages = []
        already_downloaded_count = 0
        
        for i, page in enumerate(all_pages, 1):
            bvid = page["bvid"]
            cid = page["cid"]
            title = page["title"]
            part = page["part"]
            duration = page.get('duration', 0)
            duration_str = f"{duration//60:02d}:{duration%60:02d}" if duration > 0 else "未知"
            
            if (bvid, cid) in downloaded_set:
                self.logger.info(f"  [{i}/{len(all_pages)}] ✓ 已下载: {title} - {part} (时长: {duration_str})")
                already_downloaded_count += 1
            else:
                self.logger.info(f"  [{i}/{len(all_pages)}] ✗ 未下载: {title} - {part} (时长: {duration_str})")
                undownloaded_pages.append(page)
        
        # 显示对比统计
        self.logger.info(f"UP[{up_name}] 对比完成统计:")
        self.logger.info(f"  - 总视频数: {len(bvids)}")
        self.logger.info(f"  - 总分P数: {len(all_pages)}")
        self.logger.info(f"  - 已下载分P: {already_downloaded_count}")
        self.logger.info(f"  - 需要下载分P: {len(undownloaded_pages)}")
        
        if not undownloaded_pages:
            self.logger.info(f"UP[{up_name}] 所有视频都已下载完成")
            return
        
        # 下载未下载的分P
        self.logger.info(f"UP[{up_name}] 开始下载未下载的分P...")
        success_count = 0
        fail_count = 0
        
        for i, page in enumerate(undownloaded_pages, 1):
            bvid = page["bvid"]
            cid = page["cid"]
            title = page["title"]
            part = page["part"]
            duration = page.get('duration', 0)
            duration_str = f"{duration//60:02d}:{duration%60:02d}" if duration > 0 else "未知"
            
            self.logger.info(f"UP[{up_name}] 下载进度 [{i}/{len(undownloaded_pages)}]: {title} - {part} (时长: {duration_str})")
            self.logger.info(f"  BVID: {bvid}, CID: {cid}")
            
            # 获取清晰度信息
            qualities = self.get_available_qualities(bvid, cid)
            if not qualities:
                self.logger.error(f"  ✗ 无法获取清晰度信息")
                fail_count += 1
                continue
            
            # 选择最高清晰度
            selected_quality = self._select_highest_quality(qualities)
            quality_name = qualities.get(selected_quality, '未知')
            self.logger.info(f"  选择清晰度: {selected_quality} ({quality_name})")
            
            # 下载视频
            if self.download_video(bvid, cid, selected_quality, up_dir, folder_id):
                self.logger.info(f"  ✓ 下载成功")
                success_count += 1
            else:
                self.logger.error(f"  ✗ 下载失败")
                fail_count += 1
            
            # 添加请求间隔
            time.sleep(self.config.request_interval)
        
        # 显示最终下载统计
        self.logger.info(f"UP[{up_name}] 下载完成统计:")
        self.logger.info(f"  - 成功下载: {success_count} 个分P")
        self.logger.info(f"  - 下载失败: {fail_count} 个分P")
        self.logger.info(f"  - 成功率: {success_count/(success_count+fail_count)*100:.1f}%" if (success_count+fail_count) > 0 else "  - 成功率: 0%")

    # ------------------- 处理关注列表 -------------------
    def process_followings(self):
        followings = self.get_followings()
        if not followings:
            self.logger.error("未获取到关注列表或为空")
            return
        # 可选过滤特定UID
        target_set = set(self.config.target_uids) if self.config.target_uids else None
        exclude_set = set(self.config.exclude_uids) if self.config.exclude_uids else set()
        self.logger.info(
            f"处理关注列表：原始{len(followings)}项，target_uids={len(target_set) if target_set else 0}，exclude_uids={len(exclude_set)}"
        )
        for idx, f in enumerate(followings):
            mid = str(f.get("mid") or f.get("mid"))
            uname = (f.get("uname") or f.get("uname") or "unknown").strip()
            if not mid:
                continue
            if mid in exclude_set:
                self.logger.info(f"跳过排除的UP: {uname} (mid: {mid})")
                continue
            if target_set and mid not in target_set:
                continue
            # 不同UP之间增加轻微间隔，降低连续命中风控
            if idx > 0:
                time.sleep(self.config.request_interval)
            # 清理目录名非法字符
            safe_dir_name = re.sub(r'[\\/:*?"<>|]', "", uname) or mid
            up_dir = self.config.save_path / "subup" / safe_dir_name
            up_dir.mkdir(parents=True, exist_ok=True)
            folder_id = f"follow_{mid}"
            self.logger.info(f"开始处理关注UP: {uname} (mid: {mid})")
            
            # 使用独立实现的API获取投稿视频
            self.logger.info(f"UP[{uname}] (mid={mid}) 使用独立API获取投稿视频...")
            bvids = self.get_user_uploaded_bvids(mid)
            
            if len(bvids) == 0:
                self.logger.info(
                    f"UP[{uname}] (mid={mid}) 未获取到投稿。可能原因：无公开视频/全部合集内/空间加密/地区限制/接口变更/风控限制"
                )
                continue
            
            # 使用优化的批量对比下载方法
            self.batch_compare_and_download_optimized(bvids, up_dir, folder_id, uname)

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
        history_file=Path(config_data.get("history_file", "./config/download_history.db")),
        temp_dir=Path(config_data.get("temp_dir", "./temp")),
        max_title_length=config_data.get("max_title_length", 80),
        max_filename_length=config_data.get("max_filename_length", 240),
        upname_max_length=config_data.get("upname_max_length", 10),
        auto_download=config_data.get("auto_download", False),
        interval_hours=config_data.get("interval_hours", 6),
        target_uids=[str(u) for u in config_data.get("target_uids", [])],
        exclude_uids=[str(u) for u in config_data.get("exclude_uids", [])]
    )

    try:
        downloader = BilibiliDownloader(config)
        # 按关注列表下载
        downloader.process_followings()

    except Exception as e:
        logging.error(f"程序运行失败: {str(e)}")

if __name__ == "__main__":
    main()