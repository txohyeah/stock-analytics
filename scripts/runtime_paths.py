"""Resolve paths shared by the stock analytics runtime scripts."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_data_dir_env = os.environ.get('STOCK_ANALYTICS_DATA')
_stock_db_env = os.environ.get('STOCK_ANALYTICS_DB')
_board_db_env = os.environ.get('BOARD_STRENGTH_DB')

if _data_dir_env:
    DATA_DIR = Path(_data_dir_env)
elif _stock_db_env:
    DATA_DIR = Path(_stock_db_env).parent
else:
    DATA_DIR = ROOT / 'data'
if not DATA_DIR.is_absolute():
    raise ValueError(f'STOCK_ANALYTICS_DATA 或 STOCK_ANALYTICS_DB 必须指向绝对路径：{DATA_DIR}')
if _stock_db_env:
    _stock_db = Path(_stock_db_env)
    if not _stock_db.is_absolute() or not _stock_db.is_file():
        raise ValueError(f'STOCK_ANALYTICS_DB 必须指向已存在的绝对文件路径：{_stock_db}')
else:
    _stock_db = DATA_DIR / 'stock.db'


def data_path(*parts: str) -> Path:
    return DATA_DIR.joinpath(*parts)


def stock_db_path() -> Path:
    return _stock_db


def board_db_path() -> Path:
    db = Path(_board_db_env) if _board_db_env else data_path('board_strength.db')
    if _board_db_env and not db.is_absolute():
        raise ValueError(f'BOARD_STRENGTH_DB 必须是绝对路径：{db}')
    if (_board_db_env or _data_dir_env or _stock_db_env) and not db.exists():
        if not db.parent.is_dir() or not os.access(db.parent, os.W_OK | os.X_OK):
            raise ValueError(f'板块库父目录必须存在且可写：{db.parent}')
    return db
