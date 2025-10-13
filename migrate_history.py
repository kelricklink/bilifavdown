#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
历史记录迁移脚本：将JSON格式的历史记录迁移到SQLite数据库
"""

import json
import sqlite3
from pathlib import Path
from bili_downloader import Config

def migrate_history():
    """迁移历史记录从JSON到数据库"""
    json_file = Path("./config/download_history.json")
    db_file = Path("./config/download_history.db")
    
    if not json_file.exists():
        print("JSON历史记录文件不存在，无需迁移")
        return
    
    if db_file.exists():
        print("数据库文件已存在，请先备份或删除现有数据库文件")
        return
    
    print("开始迁移历史记录...")
    
    # 读取JSON文件
    try:
        with open(json_file, "r", encoding="utf-8") as f:
            records = json.load(f)
        print(f"读取到 {len(records)} 条历史记录")
    except Exception as e:
        print(f"读取JSON文件失败: {e}")
        return
    
    # 创建数据库和表
    try:
        with sqlite3.connect(db_file) as conn:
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
                    UNIQUE(bvid, cid, folder_id)
                )
            ''')
            
            # 插入数据
            for record in records:
                cursor.execute('''
                    INSERT OR REPLACE INTO download_history 
                    (bvid, cid, quality, title, up_name, folder_id, timestamp)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (
                    record["bvid"],
                    record["cid"],
                    record["quality"],
                    record["title"],
                    record["up"],
                    record["folder_id"],
                    record["timestamp"]
                ))
            
            conn.commit()
            print(f"成功迁移 {len(records)} 条记录到数据库")
            
    except Exception as e:
        print(f"数据库操作失败: {e}")
        return
    
    # 备份原JSON文件
    backup_file = json_file.with_suffix('.json.backup')
    try:
        json_file.rename(backup_file)
        print(f"原JSON文件已备份为: {backup_file}")
    except Exception as e:
        print(f"备份原文件失败: {e}")
    
    print("迁移完成！")
    print("现在可以安全删除备份文件，程序将使用数据库存储历史记录")

if __name__ == "__main__":
    migrate_history()
