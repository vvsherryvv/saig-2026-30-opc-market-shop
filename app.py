"""SAIG Order #30: OPC 市集摊主一句话开店 (Pure Python 3 stdlib server).

Default port: 8630 (override via PORT env var), default host: 0.0.0.0.
Uses shared/saig_llm.py and shared/qr_svg.py with zero third-party pip packages.
"""
from __future__ import annotations

import html
import json
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
SHARED_DIR = APP_DIR / "shared" if (APP_DIR / "shared").is_dir() else APP_DIR.parent / "shared"
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import qr_svg  # noqa: E402
import saig_llm  # noqa: E402
from compliance import compliance_check_and_sanitize, sanitize_shop_data  # noqa: E402
from seed_data import SEED_SHOPS  # noqa: E402

DEFAULT_DB_PATH = Path(os.environ.get("DB_PATH", str(APP_DIR / "market_shops.db")))
UNKNOWN_REPLY = "这点摊主暂未写明，建议到黎黄陂路摊位现场确认。"


# ---------------------------------------------------------------------------
# Network / LAN helpers
# ---------------------------------------------------------------------------
def detect_lan_ip() -> str:
    """Best-effort local LAN IP detection so phones on the same Wi-Fi can scan QR."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    return "127.0.0.1"


def resolve_base_url(host_header: str | None, port: int) -> str:
    """Resolve shareable base URL using request Host, upgrading localhost to LAN IP."""
    host = (host_header or "").strip()
    if not host:
        ip = detect_lan_ip()
        return f"http://{ip}:{port}"
    bare = host.split(":")[0].lower()
    if bare in ("localhost", "127.0.0.1", "0.0.0.0"):
        ip = detect_lan_ip()
        req_port = host.split(":")[1] if ":" in host else str(port)
        return f"http://{ip}:{req_port}"
    return f"http://{host}"


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------
class ShopStore:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._seed_defaults()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shops (
                    slug TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    booth TEXT NOT NULL,
                    category TEXT NOT NULL,
                    is_seed INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    data_json TEXT NOT NULL
                )
                """
            )

    def _seed_defaults(self) -> None:
        now = time.time()
        with self._connect() as conn:
            for idx, raw_shop in enumerate(SEED_SHOPS):
                exists = conn.execute(
                    "SELECT 1 FROM shops WHERE slug = ?", (raw_shop["slug"],)
                ).fetchone()
                if exists:
                    continue
                clean_shop, _ = sanitize_shop_data(
                    raw_shop, raw_sentences=raw_shop.get("source_sentences")
                )
                clean_shop["created_at"] = now - (5 - idx) * 60
                conn.execute(
                    """
                    INSERT OR IGNORE INTO shops (slug, name, booth, category, is_seed, created_at, data_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_shop["slug"],
                        clean_shop["name"],
                        clean_shop["booth"],
                        clean_shop.get("category", "craft"),
                        1,
                        clean_shop["created_at"],
                        json.dumps(clean_shop, ensure_ascii=False),
                    ),
                )

    def list_shops(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data_json FROM shops ORDER BY is_seed ASC, created_at DESC"
            ).fetchall()
        return [json.loads(r["data_json"]) for r in rows]

    def get_shop(self, slug: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM shops WHERE slug = ?", (slug,)
            ).fetchone()
        return json.loads(row["data_json"]) if row else None

    def save_shop(self, shop: dict[str, Any]) -> dict[str, Any]:
        slug = shop["slug"]
        created_at = shop.get("created_at") or time.time()
        shop["created_at"] = created_at
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO shops (slug, name, booth, category, is_seed, created_at, data_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    shop["name"],
                    shop.get("booth", "市集流动摊位"),
                    shop.get("category", "craft"),
                    1 if shop.get("is_seed") else 0,
                    created_at,
                    json.dumps(shop, ensure_ascii=False),
                ),
            )
        return shop

    def delete_shop(self, slug: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_seed FROM shops WHERE slug = ?", (slug,)
            ).fetchone()
            if not row or row["is_seed"]:
                return False
            conn.execute("DELETE FROM shops WHERE slug = ?", (slug,))
            return True


# ---------------------------------------------------------------------------
# Custom Inline SVG Product Thumbnails (warm editorial craft style, offline)
# ---------------------------------------------------------------------------
def guess_icon_key(text: str, category: str = "craft") -> str:
    t = (text or "").lower()
    mapping = [
        (("冷萃", "冰萃", "瓶装", "cold"), "coldbrew"),
        (("挂耳", "滤挂", "咖啡豆", "drip"), "dripbag"),
        (("咖啡", "美式", "拿铁", "手冲", "coffee"), "coffee"),
        (("漆扇", "团扇", "折扇", "扇"), "fan"),
        (("手串", "手链", "珠", "耳环", "项链", "饰品"), "bracelet"),
        (("书签", "流苏"), "bookmark"),
        (("明信片", "信封", "贴纸", "水彩", "画"), "postcard"),
        (("冰箱贴", "徽章", "磁贴"), "magnet"),
        (("集章", "手账", "本子", "笔记本"), "notebook"),
        (("司康", "面包", "吐司", "蛋糕", "泡芙", "烘焙"), "scone"),
        (("曲奇", "饼干", "燕麦", "点心"), "cookie"),
        (("礼盒", "伴手礼", "套装"), "giftbox"),
        (("胶卷", "胶片", "冲扫", "底片", "film"), "film"),
        (("相框", "拍立得", "照片"), "frame"),
        (("帆布", "托特", "布袋", "包"), "tote"),
        (("茶", "抹茶", "花茶", "柠檬"), "tea"),
        (("蜡烛", "香薰", "扩香", "精油"), "candle"),
        (("陶瓷", "杯", "陶", "碗"), "ceramic"),
        (("花", "干花", "绿植", "花束"), "flower"),
    ]
    for keywords, key in mapping:
        if any(k in t for k in keywords):
            return key
    cat_defaults = {
        "coffee": "coffee",
        "craft": "fan",
        "illustration": "postcard",
        "bakery": "scone",
        "vintage": "film",
    }
    return cat_defaults.get(category, "giftbox")


def product_svg(icon_key: str, label: str = "") -> str:
    """Return a crisp editorial SVG thumbnail tailored to product category."""
    key = icon_key or "giftbox"
    shapes: dict[str, tuple[str, str]] = {
        "coffee": (
            "#F3E6D8",
            """
            <ellipse cx="100" cy="116" rx="46" ry="10" fill="#DFCBB5"/>
            <path d="M62 66 h68 v34 c0 16-14 26-34 26 s-34-10-34-26 z" fill="#1E3A34"/>
            <path d="M130 74 h12 c10 0 14 6 14 14 s-5 14-14 14 h-12" fill="none" stroke="#1E3A34" stroke-width="7" stroke-linecap="round"/>
            <path d="M74 52 c0-10 8-12 8-22 M96 50 c0-10 8-12 8-22 M116 54 c0-9 7-11 7-19" fill="none" stroke="#C85A32" stroke-width="4" stroke-linecap="round"/>
            <rect x="74" y="82" width="44" height="14" rx="7" fill="#FAF7F2" opacity="0.9"/>
            """,
        ),
        "coldbrew": (
            "#EAE4D7",
            """
            <rect x="78" y="30" width="44" height="12" rx="4" fill="#1E3A34"/>
            <path d="M84 42 h32 l12 22 v58 c0 8-6 14-14 14 h-28 c-8 0-14-6-14-14 v-58 z" fill="#C85A32" opacity="0.9"/>
            <rect x="78" y="74" width="44" height="32" rx="4" fill="#FAF7F2"/>
            <circle cx="92" cy="86" r="4" fill="#D9A05B"/>
            <circle cx="104" cy="82" r="3" fill="#D9A05B"/>
            <circle cx="108" cy="93" r="4" fill="#D9A05B"/>
            <line x1="84" y1="99" x2="116" y2="99" stroke="#1E3A34" stroke-width="2.5" stroke-linecap="round"/>
            """,
        ),
        "dripbag": (
            "#EFE8DC",
            """
            <rect x="58" y="34" width="84" height="96" rx="10" fill="#1E3A34"/>
            <rect x="68" y="46" width="64" height="50" rx="6" fill="#FAF7F2"/>
            <circle cx="100" cy="70" r="14" fill="#C85A32"/>
            <path d="M95 57 c6 6 6 20 0 26" fill="none" stroke="#FAF7F2" stroke-width="3" stroke-linecap="round"/>
            <line x1="72" y1="112" x2="128" y2="112" stroke="#D9A05B" stroke-width="4" stroke-linecap="round"/>
            """,
        ),
        "fan": (
            "#E9EFEA",
            """
            <circle cx="100" cy="70" r="42" fill="#FAF7F2" stroke="#1E3A34" stroke-width="4"/>
            <path d="M62 66 c18-16 32 10 52-6 c10-8 18-4 24 4 c-4 22-22 38-42 36 c-20-2-32-16-34-34 z" fill="#1E3A34" opacity="0.85"/>
            <path d="M68 82 c16-12 34 8 64-12" fill="none" stroke="#C85A32" stroke-width="6" stroke-linecap="round"/>
            <path d="M76 52 c14 8 28-8 46 2" fill="none" stroke="#D9A05B" stroke-width="5" stroke-linecap="round"/>
            <rect x="96" y="110" width="8" height="30" rx="4" fill="#8C5A3C"/>
            <circle cx="100" cy="136" r="5" fill="#C85A32"/>
            """,
        ),
        "bracelet": (
            "#F4EAE2",
            """
            <circle cx="100" cy="80" r="36" fill="none" stroke="#C85A32" stroke-width="2" stroke-dasharray="3 4"/>
            <circle cx="100" cy="44" r="10" fill="#C85A32"/>
            <circle cx="125" cy="54" r="10" fill="#1E3A34"/>
            <circle cx="136" cy="80" r="10" fill="#D9A05B"/>
            <circle cx="125" cy="106" r="10" fill="#C85A32"/>
            <circle cx="100" cy="116" r="10" fill="#1E3A34"/>
            <circle cx="75" cy="106" r="10" fill="#D9A05B"/>
            <circle cx="64" cy="80" r="10" fill="#C85A32"/>
            <circle cx="75" cy="54" r="10" fill="#1E3A34"/>
            """,
        ),
        "bookmark": (
            "#EAEFE9",
            """
            <path d="M78 28 h44 v88 l-22-14 l-22 14 z" fill="#FAF7F2" stroke="#1E3A34" stroke-width="4" stroke-linejoin="round"/>
            <path d="M82 54 c12-10 24 10 36-2 v22 c-12 10-24-8-36 4 z" fill="#1E3A34" opacity="0.82"/>
            <path d="M82 76 c12-6 24 8 36 0" fill="none" stroke="#C85A32" stroke-width="5"/>
            <circle cx="100" cy="40" r="4" fill="#C85A32"/>
            <path d="M100 104 v28 M94 128 l6 8 l6-8" fill="none" stroke="#C85A32" stroke-width="3.5" stroke-linecap="round"/>
            """,
        ),
        "postcard": (
            "#F3EBE1",
            """
            <rect x="42" y="38" width="116" height="84" rx="8" fill="#FAF7F2" stroke="#1E3A34" stroke-width="3.5"/>
            <path d="M52 108 L52 72 L78 58 L104 72 L104 108 Z" fill="#C85A32"/>
            <rect x="64" y="78" width="10" height="14" rx="2" fill="#FAF7F2"/>
            <rect x="82" y="78" width="10" height="14" rx="2" fill="#FAF7F2"/>
            <circle cx="128" cy="60" r="11" fill="#D9A05B"/>
            <path d="M106 108 Q126 84 148 108 Z" fill="#1E3A34"/>
            <rect x="132" y="46" width="18" height="14" rx="2" fill="none" stroke="#C85A32" stroke-width="2" stroke-dasharray="2 2"/>
            """,
        ),
        "magnet": (
            "#F5ECE0",
            """
            <rect x="54" y="36" width="92" height="88" rx="14" fill="#D9A05B"/>
            <rect x="64" y="46" width="72" height="68" rx="8" fill="#FAF7F2"/>
            <path d="M74 104 V68 L100 54 L126 68 V104 Z" fill="#C85A32"/>
            <rect x="92" y="82" width="16" height="22" rx="8" fill="#1E3A34"/>
            <circle cx="84" cy="72" r="4" fill="#FAF7F2"/>
            <circle cx="116" cy="72" r="4" fill="#FAF7F2"/>
            """,
        ),
        "notebook": (
            "#ECEAE2",
            """
            <rect x="58" y="32" width="84" height="98" rx="8" fill="#1E3A34"/>
            <rect x="68" y="32" width="74" height="98" rx="6" fill="#FAF7F2" stroke="#1E3A34" stroke-width="3.5"/>
            <circle cx="105" cy="74" r="18" fill="none" stroke="#C85A32" stroke-width="3" stroke-dasharray="4 3"/>
            <circle cx="105" cy="74" r="8" fill="#C85A32"/>
            <line x1="82" y1="106" x2="128" y2="106" stroke="#1E3A34" stroke-width="3" stroke-linecap="round"/>
            """,
        ),
        "scone": (
            "#F6ECE0",
            """
            <ellipse cx="100" cy="116" rx="54" ry="12" fill="#E3D2BE"/>
            <path d="M56 106 c0-26 16-48 44-48 s44 22 44 48 c0 8-8 12-44 12 s-44-4-44-12 z" fill="#D9A05B"/>
            <path d="M64 96 c18-8 54-8 72 0" fill="none" stroke="#B67832" stroke-width="4" stroke-linecap="round"/>
            <circle cx="82" cy="78" r="3" fill="#5B3A29"/>
            <circle cx="102" cy="72" r="3" fill="#5B3A29"/>
            <circle cx="118" cy="82" r="3" fill="#5B3A29"/>
            <path d="M84 54 c6-14 26-14 32 0" fill="none" stroke="#1E3A34" stroke-width="3.5" stroke-linecap="round"/>
            """,
        ),
        "cookie": (
            "#F5EBDF",
            """
            <circle cx="88" cy="86" r="34" fill="#D9A05B" stroke="#B67832" stroke-width="3"/>
            <circle cx="122" cy="68" r="24" fill="#E5B77B" stroke="#B67832" stroke-width="3"/>
            <circle cx="76" cy="78" r="5" fill="#4A2E20"/>
            <circle cx="96" cy="72" r="4" fill="#4A2E20"/>
            <circle cx="98" cy="96" r="5" fill="#4A2E20"/>
            <circle cx="78" cy="98" r="3.5" fill="#4A2E20"/>
            <circle cx="122" cy="64" r="4" fill="#4A2E20"/>
            <circle cx="130" cy="76" r="3.5" fill="#4A2E20"/>
            """,
        ),
        "giftbox": (
            "#F3EAE1",
            """
            <rect x="54" y="64" width="92" height="58" rx="8" fill="#FAF7F2" stroke="#1E3A34" stroke-width="3.5"/>
            <rect x="48" y="50" width="104" height="20" rx="6" fill="#C85A32"/>
            <rect x="93" y="50" width="14" height="72" fill="#D9A05B"/>
            <path d="M100 50 c-16-18-30-6-16 0 M100 50 c16-18 30-6 16 0" fill="none" stroke="#1E3A34" stroke-width="4" stroke-linecap="round"/>
            """,
        ),
        "film": (
            "#EAE8E1",
            """
            <rect x="58" y="42" width="46" height="78" rx="6" fill="#1E3A34"/>
            <rect x="70" y="32" width="22" height="10" rx="3" fill="#C85A32"/>
            <rect x="66" y="56" width="30" height="46" rx="4" fill="#D9A05B"/>
            <path d="M104 54 h40 v52 h-40 z" fill="#C85A32"/>
            <rect x="110" y="60" width="8" height="6" fill="#FAF7F2"/>
            <rect x="126" y="60" width="8" height="6" fill="#FAF7F2"/>
            <rect x="110" y="94" width="8" height="6" fill="#FAF7F2"/>
            <rect x="126" y="94" width="8" height="6" fill="#FAF7F2"/>
            <rect x="110" y="70" width="24" height="20" rx="2" fill="#FAF7F2" opacity="0.85"/>
            """,
        ),
        "frame": (
            "#F1EAE2",
            """
            <rect x="60" y="30" width="80" height="100" rx="6" fill="#8C5A3C"/>
            <rect x="70" y="40" width="60" height="80" rx="3" fill="#FAF7F2"/>
            <rect x="76" y="46" width="48" height="52" rx="2" fill="#1E3A34"/>
            <circle cx="94" cy="64" r="8" fill="#D9A05B"/>
            <path d="M76 98 L96 76 L112 90 L124 80 V98 Z" fill="#C85A32"/>
            """,
        ),
        "tote": (
            "#EFEAE1",
            """
            <path d="M78 58 v-14 c0-12 10-20 22-20 s22 8 22 20 v14" fill="none" stroke="#1E3A34" stroke-width="5" stroke-linecap="round"/>
            <path d="M58 56 h84 l-6 70 c-1 6-6 10-12 10 h-48 c-6 0-11-4-12-10 z" fill="#FAF7F2" stroke="#1E3A34" stroke-width="4"/>
            <rect x="76" y="76" width="48" height="32" rx="4" fill="#C85A32" opacity="0.9"/>
            <circle cx="100" cy="92" r="9" fill="#FAF7F2"/>
            """,
        ),
        "tea": (
            "#EBF0E8",
            """
            <path d="M66 64 h68 v34 c0 18-15 30-34 30 s-34-12-34-30 z" fill="#1E3A34"/>
            <path d="M84 44 c6-14 26-14 32 0 c-12 6-20 6-32 0 z" fill="#6F9A6D"/>
            <ellipse cx="100" cy="64" rx="34" ry="8" fill="#D9A05B"/>
            """,
        ),
        "candle": (
            "#F5ECE4",
            """
            <path d="M100 32 c8 12 8 20 0 26 c-8-6-8-14 0-26 z" fill="#C85A32"/>
            <rect x="72" y="64" width="56" height="62" rx="10" fill="#FAF7F2" stroke="#1E3A34" stroke-width="3.5"/>
            <rect x="82" y="82" width="36" height="24" rx="4" fill="#D9A05B" opacity="0.8"/>
            """,
        ),
        "ceramic": (
            "#EFECE6",
            """
            <path d="M76 40 h48 l10 38 c4 22-10 46-34 46 s-38-24-34-46 z" fill="#C85A32"/>
            <ellipse cx="100" cy="40" rx="24" ry="6" fill="#1E3A34"/>
            <path d="M70 86 c18 8 42 8 60 0" fill="none" stroke="#FAF7F2" stroke-width="4"/>
            """,
        ),
        "flower": (
            "#F3ECE7",
            """
            <line x1="100" y1="74" x2="100" y2="128" stroke="#1E3A34" stroke-width="5" stroke-linecap="round"/>
            <circle cx="100" cy="52" r="13" fill="#C85A32"/>
            <circle cx="116" cy="66" r="13" fill="#D9A05B"/>
            <circle cx="84" cy="66" r="13" fill="#D9A05B"/>
            <circle cx="100" cy="76" r="13" fill="#C85A32"/>
            <circle cx="100" cy="64" r="9" fill="#FAF7F2"/>
            """,
        ),
    }
    bg, body = shapes.get(key, shapes["giftbox"])
    aria = html.escape(label or key)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 156" '
        f'role="img" aria-label="{aria}" class="prod-svg">'
        f'<rect width="200" height="156" rx="14" fill="{bg}"/>'
        f"{body}</svg>"
    )


# ---------------------------------------------------------------------------
# 3-Sentence Shop Generator (LLM + Smart Deterministic Local Fallback)
# ---------------------------------------------------------------------------
def _make_slug(name: str) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    suffix = f"{int(time.time() * 1000) % 100000:05d}"
    return f"{ascii_part[:20]}-{suffix}" if ascii_part else f"stall-{suffix}"


def _local_parse_three_sentences(s1: str, s2: str, s3: str) -> dict[str, Any]:
    """Deterministic parser when LLM is unavailable — accurately extracts facts."""
    combined = "\n".join(x.strip() for x in (s1, s2, s3) if x.strip())

    # 1. Stall name
    name_m = re.search(
        r"(?:我们是|我是|店名叫|摊名叫|叫作|叫做|名字叫|品牌是|欢迎来到)([^，,。！？!\n]{2,18})",
        s1 or combined,
    )
    if name_m:
        name = name_m.group(1).strip("「」《》\"' ")
    else:
        first_chunk = re.split(r"[，,。！？!\n]", (s1 or combined).strip())[0]
        name = first_chunk[:16].strip() or "黎黄陂路手作小摊"

    # 2. Booth & hours
    booth_m = re.search(r"(?:摊位\s*)?([A-Za-z]\s*\d{1,3}号?)", s3 or combined)
    booth = f"摊位 {booth_m.group(1).replace(' ', '').upper()}" if booth_m else "摊位 现场标识位"

    hours_m = re.search(
        r"((?:周[一二三四五六日天至到、\s]+)?\d{1,2}[:：点]\d{0,2}\s*[-~到至]\s*\d{1,2}[:：点]\d{0,2})",
        s3 or combined,
    )
    hours = hours_m.group(1).strip() if hours_m else "周末 11:00 - 19:30（以市集当日安排为准）"

    # 3. Category guess
    category = "craft"
    if any(k in combined for k in ("咖啡", "拿铁", "美式", "冷萃", "茶饮", "特调")):
        category = "coffee"
    elif any(k in combined for k in ("司康", "烘焙", "曲奇", "蛋糕", "面包", "甜点")):
        category = "bakery"
    elif any(k in combined for k in ("明信片", "插画", "水彩", "手绘", "集章", "贴纸")):
        category = "illustration"
    elif any(k in combined for k in ("胶片", "胶卷", "复古", "旧物", "拍立得", "相机")):
        category = "vintage"

    # 4. Extract priced products from s2 (or combined)
    src_products = s2.strip() or combined
    products: list[dict[str, Any]] = []
    # Match chunks like "桂花拿铁 26元/杯" or "手工香薰蜡烛 ¥48" or "冰箱贴18块"
    segments = [seg.strip() for seg in re.split(r"[，,。；;、\n]+", src_products) if seg.strip()]
    price_re = re.compile(
        r"^(?:主打|有|卖|售卖)?\s*([^¥￥\d]{2,22}?)\s*(?:[¥￥]\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:元|块|rmb|RMB))(?:\s*/\s*([^\s，,。；;]{1,8}))?(.*)$"
    )
    for seg in segments:
        m = price_re.match(seg)
        if not m:
            continue
        pname = m.group(1).strip("：: -—")
        price_val = float(m.group(2) or m.group(3))
        price_num = int(price_val) if price_val.is_integer() else round(price_val, 2)
        unit = (m.group(4) or "件").strip()
        extra = (m.group(5) or "").strip("（）() ")
        if not pname:
            continue
        products.append(
            {
                "id": f"p{len(products) + 1}",
                "name": pname,
                "price": price_num,
                "unit": unit,
                "tag": "摊位主推" if len(products) == 0 else "明码标价",
                "icon": guess_icon_key(pname, category),
                "desc": extra if len(extra) >= 6 else f"摊主现场用心制作的{pname}，明码标价，欢迎到摊位查看实物。",
                "materials": "现场原料/材质可当面核对确认",
                "notes": "请以摊位当日实际出摊批次与现场说明为准。",
                "lead_time": "现货或现场现做",
            }
        )

    # Ensure at least 3 product cards if vendor mentioned fewer priced items
    if not products:
        products = [
            {
                "id": "p1",
                "name": f"{name}招牌主打款",
                "price": 28,
                "unit": "份",
                "tag": "摊位主推",
                "icon": guess_icon_key(s1 + s2, category),
                "desc": (s2 or s1)[:60] or "摊位日常人气主打款，现场可看实物挑选。",
                "materials": "摊主手作选材，详见现场标牌",
                "notes": "具体规格与当日库存请以现场为准。",
                "lead_time": "现货即提",
            },
            {
                "id": "p2",
                "name": f"{name}小巧体验装",
                "price": 18,
                "unit": "份",
                "tag": "轻松尝鲜",
                "icon": guess_icon_key(s1 + s2, category),
                "desc": "适合初次逛摊位尝鲜或送朋友的小规格款式。",
                "materials": "常规手作选材",
                "notes": "欢迎现场试看后再选购。",
                "lead_time": "现货即提",
            },
            {
                "id": "p3",
                "name": f"{name}双件组合礼袋",
                "price": 45,
                "unit": "套",
                "tag": "伴手礼",
                "icon": "giftbox",
                "desc": "含两款人气单品并配简约纸袋包装，方便逛市集带走。",
                "materials": "组合单品 + 环保牛皮纸袋",
                "notes": "款式可现场自由搭配。",
                "lead_time": "现场装袋约 2 分钟",
            },
        ]

    rules = s3.strip() or f"位于武汉黎黄陂路 OPC 市集 {booth}，{hours} 营业，支持现场微信/支付宝明码标价选购。"
    tagline = s1.strip()[:48] if s1.strip() else f"黎黄陂路 OPC 市集 · {name}"
    story = f"{s1.strip()}。摊位坚持明码标价与如实介绍，欢迎来黎黄陂路 {booth} 现场逛逛交流。"

    return {
        "slug": _make_slug(name),
        "name": name,
        "category": category,
        "tagline": tagline,
        "booth": booth,
        "location": f"武汉江岸区黎黄陂路 OPC 市集 · {booth}",
        "hours": hours,
        "story": story,
        "welcome_message": f"你好，欢迎来到「{name}」！商品价格、材质说明、摊位位置和营业时间都可以直接问我。",
        "rules": rules,
        "products": products[:5],
        "faqs": [
            {
                "q": "主打商品和价格是多少？",
                "a": "；".join(f"{p['name']} ¥{p['price']}/{p['unit']}" for p in products[:4]) + "。",
            },
            {
                "q": "摊位在黎黄陂路哪里，几点收摊？",
                "a": f"在武汉黎黄陂路 OPC 市集 {booth}，营业时间：{hours}。",
            },
            {
                "q": "现场购买有什么规则或注意事项？",
                "a": rules,
            },
        ],
        "quick_questions": [
            "招牌推荐和价格？",
            "怎么定制或多久能拿到？",
            "摊位在哪儿，几点收摊？",
        ],
    }


def generate_shop_from_sentences(
    s1: str,
    s2: str,
    s3: str,
    *,
    elapsed_seconds: float | None = None,
    use_llm: bool = True,
) -> tuple[dict[str, Any], str]:
    """Turn 3 vendor sentences into a compliant, structured shop record."""
    started = time.perf_counter()
    raw_sentences = [s1.strip(), s2.strip(), s3.strip()]
    mode = "local:parser"
    shop: dict[str, Any] | None = None

    if use_llm:
        system_prompt = (
            "你是武汉黎黄陂路 OPC 市集的「摊主开店助手」。请根据摊主说的三句话，生成结构化店铺页 JSON。\n"
            "必须严格遵守以下规则：\n"
            "1. 严禁夸大宣传：绝对不能使用「最正宗、第一、顶级、绝对、100%、全网最低、神效、治愈、根治、国家级、天花板、无敌、必买、永久不坏、零缺点、纯天然无副作用、最好吃、最好喝」等广告法极限词或医疗功效词；如果摊主原话包含此类词语，必须改写为平实、客观、克制的表达。\n"
            "2. 严禁编造价格、未提及的折扣或虚假材质；商品名称和价格忠实提取自摊主原话，若只提了1-2个商品可补充1个合理的组合装或同系列标明「现场询价/参考价」。\n"
            "3. 输出严格 JSON 对象（不要 markdown 代码块外多余文字），包含字段：\n"
            "   name (店名), category (coffee/craft/illustration/bakery/vintage 之一), tagline (28字内温和简介),\n"
            "   booth (如 摊位 B08), location (含黎黄陂路 OPC 市集), hours (营业时间), story (60-100字摊主介绍),\n"
            "   welcome_message (客服欢迎语), rules (支付/定制/保存/退换说明),\n"
            "   products (3-5个数组，每项含 id, name, price数字, unit, tag, desc, materials, notes, lead_time),\n"
            "   faqs (3个 {q, a}), quick_questions (3个简短顾客提问字符串)。"
        )
        user_prompt = (
            f"第1句（摊位定位与主打风格）：{s1.strip()}\n"
            f"第2句（主打商品与明码标价）：{s2.strip()}\n"
            f"第3句（摊位位置/营业时间/售卖规则）：{s3.strip()}"
        )
        data, llm_mode = saig_llm.chat_json(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.25,
            max_tokens=1600,
            timeout=18,
        )
        if isinstance(data, dict) and data.get("name") and isinstance(data.get("products"), list) and data["products"]:
            shop = data
            mode = llm_mode
        else:
            mode = llm_mode

    if shop is None:
        shop = _local_parse_three_sentences(s1, s2, s3)

    # Normalize required fields and assign icons
    shop["slug"] = shop.get("slug") or _make_slug(str(shop.get("name", "stall")))
    shop["category"] = shop.get("category") if shop.get("category") in {
        "coffee", "craft", "illustration", "bakery", "vintage"
    } else "craft"
    shop["booth"] = shop.get("booth") or "摊位 现场标识位"
    shop["location"] = shop.get("location") or f"武汉江岸区黎黄陂路 OPC 市集 · {shop['booth']}"
    shop["hours"] = shop.get("hours") or "周末 11:00 - 19:30"
    shop["source_sentences"] = raw_sentences
    shop["is_seed"] = False

    norm_products = []
    for idx, p in enumerate(shop.get("products", [])[:5], start=1):
        if not isinstance(p, dict) or not p.get("name"):
            continue
        raw_price = p.get("price", 0)
        try:
            pf = float(str(raw_price).replace("¥", "").replace("元", "").strip())
            price_val: int | float = int(pf) if pf.is_integer() else round(pf, 2)
        except ValueError:
            price_val = 28
        norm_products.append(
            {
                "id": str(p.get("id") or f"p{idx}"),
                "name": str(p["name"]),
                "price": price_val,
                "unit": str(p.get("unit") or "件"),
                "tag": str(p.get("tag") or "明码标价"),
                "icon": p.get("icon") or guess_icon_key(str(p["name"]), shop["category"]),
                "desc": str(p.get("desc") or "现场手作商品，欢迎到摊位看实物挑选。"),
                "materials": str(p.get("materials") or "详见摊位现场标牌"),
                "notes": str(p.get("notes") or "以当日摊位实物为准"),
                "lead_time": str(p.get("lead_time") or "现货即提"),
            }
        )
    shop["products"] = norm_products or _local_parse_three_sentences(s1, s2, s3)["products"]

    if not isinstance(shop.get("faqs"), list) or not shop["faqs"]:
        shop["faqs"] = _local_parse_three_sentences(s1, s2, s3)["faqs"]
    if not isinstance(shop.get("quick_questions"), list) or len(shop["quick_questions"]) < 2:
        shop["quick_questions"] = [
            "招牌推荐和价格？",
            "怎么定制或多久能拿到？",
            "摊位在哪儿，几点收摊？",
        ]

    # Mandatory Red-Line Anti-Exaggeration Compliance Check & Sanitization
    clean_shop, _ = sanitize_shop_data(shop, raw_sentences=raw_sentences)
    gen_cost = round(time.perf_counter() - started, 2)
    clean_shop["creation_seconds"] = (
        round(float(elapsed_seconds), 1)
        if elapsed_seconds is not None and elapsed_seconds > 0
        else gen_cost
    )
    clean_shop["generation_mode"] = mode
    return clean_shop, mode


# ---------------------------------------------------------------------------
# Grounded Shop AI Customer Service Agent
# ---------------------------------------------------------------------------
def _shop_facts_text(shop: dict[str, Any]) -> str:
    lines = [
        f"店铺名称：{shop['name']}",
        f"店铺简介：{shop.get('tagline', '')}",
        f"摊位号：{shop.get('booth', '')}",
        f"摊位位置：{shop.get('location', '')}",
        f"营业时间：{shop.get('hours', '')}",
        f"摊主介绍：{shop.get('story', '')}",
        f"售卖规则与须知：{shop.get('rules', '')}",
        "在售商品与明码标价：",
    ]
    for p in shop.get("products", []):
        lines.append(
            f"- {p['name']}：¥{p['price']}/{p['unit']}｜标签：{p.get('tag','')}｜介绍：{p.get('desc','')}｜原料/材质：{p.get('materials','')}｜制作/交付：{p.get('lead_time','')}｜注意事项：{p.get('notes','')}"
        )
    if shop.get("faqs"):
        lines.append("常见问答：")
        for f in shop["faqs"]:
            lines.append(f"Q: {f['q']} A: {f['a']}")
    return "\n".join(lines)


def _local_grounded_answer(shop: dict[str, Any], question: str) -> str:
    q = question.strip()
    if not q:
        return shop.get("welcome_message") or f"欢迎来到「{shop['name']}」，有什么可以帮您？"

    facts_blob = _shop_facts_text(shop)

    # Check if customer asks about common unstated topics not actually in facts
    unstated_probes = [
        ("打折", "打折"), ("折扣", "折扣"), ("优惠券", "优惠券"), ("满减", "满减"),
        ("团购", "团购"), ("批发", "批发"), ("加盟", "加盟"), ("外卖", "外卖"),
        ("美团", "美团"), ("饿了么", "饿了么"), ("包邮", "包邮"), ("发票", "发票"),
        ("开票", "开票"), ("保修", "保修"), ("老板电话", "电话"), ("手机号", "手机"),
        ("微信号", "微信号"), ("治病", "治"), ("减肥", "减肥"), ("抗癌", "抗癌"),
    ]
    for trigger, fact_kw in unstated_probes:
        if trigger in q and fact_kw not in facts_blob:
            return UNKNOWN_REPLY

    # 1. Exact FAQ match
    for faq in shop.get("faqs", []):
        fq = faq.get("q", "")
        overlap = sum(1 for ch in set(q) if ch in fq and ch not in "？?，,。的吗呢怎么有什么可以")
        if overlap >= 4:
            return faq["a"]

    # 2. Specific product match
    matched_products = []
    for p in shop.get("products", []):
        tokens = [w for w in re.split(r"[\s·\-（）()]+", p["name"]) if len(w) >= 2]
        if p["name"] in q or any(tok in q for tok in tokens):
            matched_products.append(p)

    parts: list[str] = []

    if matched_products:
        for p in matched_products:
            parts.append(
                f"「{p['name']}」标价 ¥{p['price']}/{p['unit']}。{p['desc']}"
                f"（原料/材质：{p['materials']}；交付：{p['lead_time']}；提示：{p['notes']}）"
            )

    # 3. Price / menu / recommendation
    if any(k in q for k in ("招牌", "推荐", "价格", "多少钱", "价目", "菜单", "卖什么", "有哪些", "商品")):
        menu = "；".join(
            f"「{p['name']}」¥{p['price']}/{p['unit']}（{p.get('tag','明码标价')}）"
            for p in shop.get("products", [])
        )
        parts.append(f"本店目前明码标价商品有：{menu}。")

    # 4. Location / hours
    if any(k in q for k in ("在哪", "位置", "地址", "摊位", "怎么找", "几点", "时间", "收摊", "开门", "营业")):
        parts.append(f"位置在{shop['location']}，营业时间为：{shop['hours']}。")

    # 5. Customization / lead time / experience
    if any(k in q for k in ("定制", "多久", "多长时间", "等待", "现做", "体验", "拿到", "出杯", "冲扫")):
        leads = "；".join(f"{p['name']}（{p['lead_time']}）" for p in shop.get("products", []))
        parts.append(f"制作与取货参考：{leads}。规则说明：{shop.get('rules', '')}")

    # 6. Materials / allergens / care / rules / payment
    if any(k in q for k in ("配料", "原料", "材质", "过敏", "保存", "保质", "退换", "支付", "自带杯", "邮寄", "注意事项", "复烤")):
        mats = "；".join(
            f"{p['name']}：{p['materials']}（{p['notes']}）"
            for p in shop.get("products", [])[:3]
        )
        parts.append(f"配料与说明参考：{mats}。摊位须知：{shop.get('rules', '')}")

    if parts:
        # Deduplicate while preserving order
        seen = set()
        uniq = []
        for item in parts:
            if item not in seen:
                seen.add(item)
                uniq.append(item)
        return "\n".join(uniq)

    return UNKNOWN_REPLY


def ask_shop_agent(
    shop: dict[str, Any],
    question: str,
    history: list[dict[str, str]] | None = None,
    *,
    use_llm: bool = True,
) -> tuple[str, str]:
    """Answer customer question strictly grounded in shop facts."""
    q = (question or "").strip()
    if not q:
        return shop.get("welcome_message", "欢迎光临！请问想了解哪款商品？"), "local:welcome"

    facts = _shop_facts_text(shop)
    reply: str | None = None
    mode = "local:grounded"

    if use_llm:
        system_prompt = (
            f"你是黎黄陂路 OPC 市集店铺「{shop['name']}」的专属客服智能体。\n"
            "严格规则（违反即为严重错误）：\n"
            "1. 你只能根据下方【本店真实档案】回答问题，准确引用商品价格、材质/配料、制作时间、摊位位置、营业时间和规则。\n"
            f"2. 如果顾客问到档案里没有写明的信息（例如未提及的折扣、外卖、外地包邮、未写明的配料/产地、私人联系方式、医疗功效等），"
            f"必须明确回答：「{UNKNOWN_REPLY}」，绝不猜测、不编造、不承诺档案之外的内容。\n"
            "3. 语气亲切自然、简洁明了（120字以内为宜），严禁夸大宣传词（如最正宗/第一/顶级/绝对/100%/治愈/天花板/必买）。\n\n"
            f"【本店真实档案】\n{facts}"
        )
        msgs: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for turn in (history or [])[-4:]:
            role = turn.get("role")
            content = str(turn.get("content", "")).strip()
            if role in ("user", "assistant") and content:
                msgs.append({"role": role, "content": content})
        msgs.append({"role": "user", "content": q})
        raw, llm_mode = saig_llm.chat(msgs, temperature=0.15, max_tokens=320, timeout=12)
        if raw:
            reply = raw
            mode = llm_mode
        else:
            mode = llm_mode

    if not reply:
        reply = _local_grounded_answer(shop, q)

    # Extra safety net: run compliance sanitizer on AI output too
    clean_reply, _ = compliance_check_and_sanitize(reply, field="智能体回复")
    return clean_reply, mode


# ---------------------------------------------------------------------------
# HTML Rendering (Editorial Warm Artisan Market Design, 0 External CDN)
# ---------------------------------------------------------------------------
BASE_CSS = """
:root {
  --bg: #FAF7F2;
  --paper: #FFFFFF;
  --paper-soft: #F3ECE2;
  --ink: #1F2622;
  --ink-muted: #5C645E;
  --terracotta: #C85A32;
  --terracotta-dark: #A54523;
  --forest: #1E3A34;
  --forest-soft: #E9F0ED;
  --ochre: #D9A05B;
  --border: #E5DBCD;
  --ok-bg: #E8F3EC;
  --ok-ink: #1B5E3C;
  --warn-bg: #FDF1E7;
  --warn-ink: #9A3F1D;
  --radius: 16px;
  --shadow: 0 8px 28px rgba(30, 58, 52, 0.07);
}
* { box-sizing: border-box; }
html, body {
  margin: 0; padding: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans SC", sans-serif;
  line-height: 1.6;
  -webkit-font-smoothing: antialiased;
}
a { color: inherit; text-decoration: none; }
button, input, textarea { font-family: inherit; }

.container { max-width: 1160px; margin: 0 auto; padding: 0 20px; }
.topbar {
  position: sticky; top: 0; z-index: 30;
  background: rgba(250, 247, 242, 0.92);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
}
.topbar-inner {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; padding: 14px 20px; max-width: 1160px; margin: 0 auto;
}
.brand { display: flex; align-items: center; gap: 10px; }
.brand-mark {
  width: 36px; height: 36px; border-radius: 10px;
  background: var(--forest); color: #FAF7F2;
  display: grid; place-items: center; font-weight: 800; font-size: 16px;
  letter-spacing: 0.5px;
}
.brand-title { font-weight: 800; font-size: 16px; color: var(--forest); line-height: 1.2; }
.brand-sub { font-size: 12px; color: var(--ink-muted); }
.top-pills { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

.pill {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
  border: 1px solid var(--border); background: var(--paper); color: var(--forest);
}
.pill-ok { background: var(--ok-bg); color: var(--ok-ink); border-color: #C5E2D0; }
.pill-warn { background: var(--warn-bg); color: var(--warn-ink); border-color: #F2CDB7; }
.pill-booth { background: var(--forest); color: #FAF7F2; border-color: var(--forest); }
.pill-accent { background: var(--terracotta); color: #fff; border-color: var(--terracotta); }

.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  padding: 10px 18px; border-radius: 12px; border: 1px solid transparent;
  font-size: 14px; font-weight: 700; cursor: pointer; transition: all 0.16s ease;
}
.btn-primary { background: var(--terracotta); color: #fff; }
.btn-primary:hover { background: var(--terracotta-dark); transform: translateY(-1px); }
.btn-primary:disabled { opacity: 0.6; cursor: not-allowed; transform: none; }
.btn-forest { background: var(--forest); color: #FAF7F2; }
.btn-forest:hover { opacity: 0.92; }
.btn-outline { background: var(--paper); color: var(--forest); border-color: var(--border); }
.btn-outline:hover { border-color: var(--forest); background: var(--paper-soft); }
.btn-sm { padding: 7px 12px; font-size: 13px; border-radius: 10px; }

.card {
  background: var(--paper);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
}

/* Modal */
.modal-backdrop {
  position: fixed; inset: 0; background: rgba(20, 34, 30, 0.56);
  display: none; align-items: center; justify-content: center; z-index: 100; padding: 20px;
}
.modal-backdrop.open { display: flex; }
.modal-box {
  background: var(--bg); border-radius: 20px; max-width: 440px; width: 100%;
  border: 1px solid var(--border); box-shadow: 0 24px 60px rgba(0,0,0,0.22);
  overflow: hidden;
}
.standee-card {
  background: var(--paper); margin: 18px; padding: 22px 20px; border-radius: 16px;
  border: 2px solid var(--forest); text-align: center;
}
.standee-kicker {
  font-size: 11px; letter-spacing: 2px; font-weight: 700; color: var(--terracotta);
  text-transform: uppercase;
}
.standee-name { font-size: 22px; font-weight: 800; color: var(--forest); margin: 6px 0 4px; }
.standee-tagline { font-size: 13px; color: var(--ink-muted); margin-bottom: 14px; }
.standee-qr {
  width: 196px; height: 196px; margin: 0 auto 12px; padding: 8px;
  background: #fff; border-radius: 12px; border: 1px solid var(--border);
  display: grid; place-items: center;
}
.standee-qr img, .standee-qr svg { width: 100%; height: 100%; display: block; }
.standee-url {
  font-size: 11px; color: var(--ink-muted); word-break: break-all;
  background: var(--paper-soft); padding: 6px 10px; border-radius: 8px; margin-top: 8px;
}
.modal-actions {
  display: flex; gap: 8px; justify-content: center; flex-wrap: wrap;
  padding: 0 18px 18px;
}

/* Chat widget */
.chat-box {
  display: flex; flex-direction: column; height: 420px;
  background: var(--paper); border: 1px solid var(--border); border-radius: var(--radius);
  overflow: hidden;
}
.chat-head {
  padding: 13px 16px; background: var(--forest); color: #FAF7F2;
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}
.chat-head-title { font-weight: 700; font-size: 14px; }
.chat-head-sub { font-size: 11px; opacity: 0.85; }
.chat-msgs {
  flex: 1; overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 10px;
  background: #FCF9F4;
}
.msg {
  max-width: 86%; padding: 10px 13px; border-radius: 14px; font-size: 13.5px;
  white-space: pre-wrap; word-break: break-word;
}
.msg.bot {
  align-self: flex-start; background: var(--paper); border: 1px solid var(--border);
  color: var(--ink); border-bottom-left-radius: 4px;
}
.msg.user {
  align-self: flex-end; background: var(--terracotta); color: #fff;
  border-bottom-right-radius: 4px;
}
.chat-chips {
  display: flex; gap: 6px; flex-wrap: wrap; padding: 8px 12px;
  border-top: 1px solid var(--border); background: var(--paper);
}
.chip {
  font-size: 12px; padding: 5px 10px; border-radius: 999px;
  border: 1px solid var(--border); background: var(--bg); color: var(--forest);
  cursor: pointer; transition: 0.15s;
}
.chip:hover { border-color: var(--terracotta); color: var(--terracotta); background: #FFF7F2; }
.chat-input-row {
  display: flex; gap: 8px; padding: 10px 12px; border-top: 1px solid var(--border); background: var(--paper);
}
.chat-input-row input {
  flex: 1; padding: 9px 12px; border-radius: 10px; border: 1px solid var(--border);
  font-size: 13.5px; outline: none; background: var(--bg);
}
.chat-input-row input:focus { border-color: var(--forest); background: #fff; }

.prod-svg { width: 100%; height: auto; display: block; border-radius: 12px; }

/* Compliance panel */
.audit-box {
  border-radius: 12px; padding: 12px 14px; font-size: 13px;
  border: 1px solid #C5E2D0; background: var(--ok-bg); color: var(--ok-ink);
}
.audit-box.intercepted {
  border-color: #F2CDB7; background: var(--warn-bg); color: var(--warn-ink);
}
.audit-list {
  margin: 8px 0 0; padding-left: 18px; font-size: 12.5px; line-height: 1.5;
}
.strike { text-decoration: line-through; opacity: 0.75; }

@media print {
  body * { visibility: hidden; }
  #standeePrintArea, #standeePrintArea * { visibility: visible; }
  #standeePrintArea {
    position: fixed; left: 50%; top: 40px; transform: translateX(-50%);
    width: 360px; box-shadow: none;
  }
}
"""


def render_home_page(shops: list[dict[str, Any]], base_url: str, llm_cfg: dict[str, str]) -> str:
    llm_badge = f"AI 引擎：{llm_cfg['model']}" if llm_cfg.get("key") else "离线规则引擎就绪"
    shop_cards_html = []
    for s in shops:
        slug = html.escape(s["slug"])
        name = html.escape(s["name"])
        booth = html.escape(s.get("booth", ""))
        tagline = html.escape(s.get("tagline", ""))
        hours = html.escape(s.get("hours", ""))
        prods = s.get("products", [])
        min_price = min((p["price"] for p in prods), default=0)
        audit = s.get("compliance_audit", {})
        audit_summary = html.escape(audit.get("summary", "0 项夸大用词 · 已通过校验"))
        is_intercepted = audit.get("intercepted_count", 0) > 0
        audit_cls = "pill-warn" if is_intercepted else "pill-ok"
        first_icon = prods[0].get("icon", "giftbox") if prods else "giftbox"
        thumb = product_svg(first_icon, s["name"])
        prod_pills = "".join(
            f'<span class="mini-item">{html.escape(p["name"][:12])} <b>¥{p["price"]}</b></span>'
            for p in prods[:3]
        )
        badge_seed = '<span class="pill" style="font-size:11px;padding:3px 8px;">样例摊位</span>' if s.get("is_seed") else '<span class="pill pill-accent" style="font-size:11px;padding:3px 8px;">新开小店</span>'
        shop_url = f"{base_url}/shop/{slug}"
        shop_cards_html.append(
            f"""
            <article class="card shop-card">
              <div class="shop-card-thumb">
                {thumb}
                <span class="pill pill-booth thumb-booth">{booth}</span>
              </div>
              <div class="shop-card-body">
                <div class="shop-card-meta">{badge_seed}<span class="pill {audit_cls}" style="font-size:11px;padding:3px 8px;">✓ {audit_summary}</span></div>
                <h3 class="shop-card-title">{name}</h3>
                <p class="shop-card-tagline">{tagline}</p>
                <div class="mini-items">{prod_pills}</div>
                <div class="shop-card-foot">
                  <div>
                    <div class="price-from">¥{min_price} <span>起 · 共{len(prods)}款</span></div>
                    <div class="hours-mini">{hours[:22]}</div>
                  </div>
                  <div class="card-btns">
                    <button class="btn btn-outline btn-sm" onclick="openStandee('{slug}', {html.escape(json.dumps(s['name'], ensure_ascii=False))}, {html.escape(json.dumps(s.get('booth',''), ensure_ascii=False))}, {html.escape(json.dumps(s.get('tagline',''), ensure_ascii=False))}, {html.escape(json.dumps(shop_url, ensure_ascii=False))})">扫码立牌</button>
                    <a class="btn btn-forest btn-sm" href="/shop/{slug}">进店逛逛 →</a>
                  </div>
                </div>
              </div>
            </article>
            """
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OPC 市集摊主一句话开店 · 黎黄陂路创意市集</title>
<style>
{BASE_CSS}
.hero {{
  padding: 28px 0 18px;
  display: grid; grid-template-columns: 1.15fr 0.85fr; gap: 22px; align-items: stretch;
}}
.hero-left h1 {{
  margin: 10px 0 8px; font-size: 32px; line-height: 1.2; color: var(--forest); letter-spacing: -0.5px;
}}
.hero-left p {{ margin: 0 0 14px; color: var(--ink-muted); font-size: 15px; }}
.hero-metrics {{ display: flex; gap: 10px; flex-wrap: wrap; }}
.metric-box {{
  background: var(--paper); border: 1px solid var(--border); border-radius: 12px;
  padding: 10px 14px; min-width: 138px;
}}
.metric-val {{ font-size: 18px; font-weight: 800; color: var(--terracotta); }}
.metric-lbl {{ font-size: 12px; color: var(--ink-muted); }}

.timer-card {{
  background: var(--forest); color: #FAF7F2; border-radius: var(--radius);
  padding: 18px 20px; display: flex; flex-direction: column; justify-content: space-between;
}}
.timer-top {{ display: flex; justify-content: space-between; align-items: center; font-size: 12px; opacity: 0.9; }}
.timer-digits {{ font-size: 40px; font-weight: 800; font-variant-numeric: tabular-nums; letter-spacing: 1px; margin: 6px 0; color: #F5CFA0; }}
.timer-note {{ font-size: 12.5px; opacity: 0.88; }}

.studio {{ padding: 22px; margin-bottom: 28px; }}
.studio-head {{
  display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap;
  margin-bottom: 16px;
}}
.studio-head h2 {{ margin: 0; font-size: 20px; color: var(--forest); }}
.preset-row {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
.preset-btn {{
  font-size: 12.5px; padding: 6px 12px; border-radius: 999px;
  border: 1px dashed var(--terracotta); background: #FFF8F4; color: var(--terracotta-dark);
  cursor: pointer; font-weight: 600;
}}
.preset-btn:hover {{ background: var(--terracotta); color: #fff; border-style: solid; }}
.preset-btn.redline {{ border-color: #9A3F1D; background: #FDF1E7; color: #9A3F1D; }}
.preset-btn.redline:hover {{ background: #9A3F1D; color: #fff; }}

.sentence-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }}
.sentence-box {{
  background: var(--bg); border: 1px solid var(--border); border-radius: 14px; padding: 13px;
  display: flex; flex-direction: column; gap: 8px;
}}
.sentence-label {{ display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 700; color: var(--forest); }}
.mic-btn {{
  border: 1px solid var(--border); background: var(--paper); color: var(--forest);
  border-radius: 8px; padding: 3px 8px; font-size: 12px; cursor: pointer;
}}
.mic-btn.recording {{ background: var(--terracotta); color: #fff; border-color: var(--terracotta); }}
.sentence-box textarea {{
  width: 100%; min-height: 92px; border: 1px solid var(--border); border-radius: 10px;
  padding: 10px; font-size: 13.5px; resize: vertical; background: var(--paper); color: var(--ink);
  outline: none; line-height: 1.55;
}}
.sentence-box textarea:focus {{ border-color: var(--terracotta); }}
.studio-foot {{
  margin-top: 16px; display: flex; align-items: center; justify-content: space-between;
  gap: 12px; flex-wrap: wrap;
}}

.preview-panel {{
  margin-top: 20px; border-top: 1px dashed var(--border); padding-top: 20px; display: none;
}}
.preview-panel.show {{ display: block; }}
.preview-grid {{ display: grid; grid-template-columns: 1.2fr 0.8fr; gap: 18px; margin-top: 14px; }}
.preview-products {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin-top: 12px; }}
.p-mini {{
  background: var(--bg); border: 1px solid var(--border); border-radius: 12px; padding: 10px;
  display: flex; flex-direction: column; gap: 4px;
}}
.p-mini-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 6px; }}
.p-mini-name {{ font-weight: 700; font-size: 13.5px; color: var(--forest); }}
.p-mini-price {{ font-weight: 800; color: var(--terracotta); font-size: 14px; white-space: nowrap; }}
.p-mini-desc {{ font-size: 12px; color: var(--ink-muted); }}

.section-head {{
  display: flex; justify-content: space-between; align-items: flex-end; gap: 12px;
  margin: 12px 0 16px; flex-wrap: wrap;
}}
.section-head h2 {{ margin: 0; font-size: 22px; color: var(--forest); }}
.section-head p {{ margin: 2px 0 0; font-size: 13.5px; color: var(--ink-muted); }}

.shops-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px; padding-bottom: 48px; }}
.shop-card {{ overflow: hidden; display: flex; flex-direction: column; transition: transform 0.16s ease; }}
.shop-card:hover {{ transform: translateY(-2px); }}
.shop-card-thumb {{ position: relative; padding: 12px 12px 0; }}
.thumb-booth {{ position: absolute; top: 20px; left: 20px; }}
.shop-card-body {{ padding: 12px 16px 16px; display: flex; flex-direction: column; flex: 1; }}
.shop-card-meta {{ display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 8px; }}
.shop-card-title {{ margin: 0 0 4px; font-size: 17px; color: var(--forest); }}
.shop-card-tagline {{ margin: 0 0 10px; font-size: 13px; color: var(--ink-muted); min-height: 40px; }}
.mini-items {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }}
.mini-item {{
  font-size: 11.5px; background: var(--paper-soft); color: var(--ink);
  padding: 3px 8px; border-radius: 8px;
}}
.mini-item b {{ color: var(--terracotta); }}
.shop-card-foot {{
  margin-top: auto; padding-top: 10px; border-top: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}}
.price-from {{ font-size: 18px; font-weight: 800; color: var(--terracotta); line-height: 1.1; }}
.price-from span {{ font-size: 11.5px; font-weight: 500; color: var(--ink-muted); }}
.hours-mini {{ font-size: 11px; color: var(--ink-muted); margin-top: 2px; }}
.card-btns {{ display: flex; gap: 6px; }}

@media (max-width: 960px) {{
  .hero, .sentence-grid, .preview-grid, .shops-grid {{ grid-template-columns: 1fr; }}
  .preview-products {{ grid-template-columns: 1fr; }}
}}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <a class="brand" href="/">
      <div class="brand-mark">市</div>
      <div>
        <div class="brand-title">OPC 市集 · 一句话开店</div>
        <div class="brand-sub">武汉黎黄陂路 · 摊主极速上线工作台</div>
      </div>
    </a>
    <div class="top-pills">
      <span class="pill pill-ok">🛡️ 商品描述不夸大红线守护</span>
      <span class="pill">{html.escape(llm_badge)}</span>
      <a class="pill" href="#samples">5家样例店铺 ↓</a>
    </div>
  </div>
</header>

<main class="container">
  <section class="hero">
    <div class="hero-left">
      <span class="pill pill-accent">SAIG #30 · 黎黄陂路 OPC 创意市集</span>
      <h1>摊主说三句话，<br>1 分钟上线专属店铺与 AI 店小二</h1>
      <p>面向手作、咖啡、文创与烘焙摊主：口述或输入 3 句话，自动生成明码标价商品卡、严守不夸大红线的商品文案、仅按本店事实作答的智能客服，以及可打印的摊位扫码立牌。</p>
      <div class="hero-metrics">
        <div class="metric-box"><div class="metric-val">≤ 10 分钟</div><div class="metric-lbl">三句话到店铺上线</div></div>
        <div class="metric-box"><div class="metric-val">0 夸大词</div><div class="metric-lbl">红线实时拦截改写</div></div>
        <div class="metric-box"><div class="metric-val">5 家样例</div><div class="metric-lbl">黎黄陂路真实感市集</div></div>
      </div>
    </div>
    <div class="timer-card">
      <div class="timer-top">
        <span>开店上线实测计时器</span>
        <span id="timerState">准备就绪</span>
      </div>
      <div class="timer-digits" id="timerDisplay">00:00.0</div>
      <div class="timer-note" id="timerNote">开始输入或点击语音/示例即可自动计时，发布店铺时锁定实际耗时。</div>
      <div style="margin-top:12px;display:flex;gap:8px;">
        <button class="btn btn-sm" style="background:rgba(255,255,255,0.14);color:#FAF7F2;" onclick="startStopwatch(true)">重新计时</button>
        <button class="btn btn-sm" style="background:#D9A05B;color:#1E3A34;" onclick="scrollToStudio()">去说三句话 ↓</button>
      </div>
    </div>
  </section>

  <section class="card studio" id="studio">
    <div class="studio-head">
      <div>
        <h2>第一步：摊主说三句话</h2>
        <div style="font-size:13px;color:var(--ink-muted);margin-top:2px;">支持键盘输入或点击麦克风语音听写，系统会自动拆分商品卡并完成「不夸大」合规校验。</div>
      </div>
      <div class="preset-row">
        <span style="font-size:12px;color:var(--ink-muted);">一键试填：</span>
        <button class="preset-btn" type="button" onclick="applyPreset('candle')">🕯️ 梧桐手作香薰摊</button>
        <button class="preset-btn" type="button" onclick="applyPreset('badge')">🎨 汉口方言徽章铺</button>
        <button class="preset-btn redline" type="button" onclick="applyPreset('redline')">🛡️ 红线夸大词拦截演示</button>
      </div>
    </div>

    <div class="sentence-grid">
      <div class="sentence-box">
        <div class="sentence-label">
          <span>① 摊位定位与主打风格</span>
          <button class="mic-btn" type="button" onclick="toggleDictation('s1', this)">🎙️ 语音</button>
        </div>
        <textarea id="s1" oninput="autoStartTimer()" placeholder="例：我们是梧桐香气手作摊，主打大豆蜡手工香薰蜡烛和车载石膏扩香，风格偏自然木质调。"></textarea>
      </div>
      <div class="sentence-box">
        <div class="sentence-label">
          <span>② 主打商品与明码标价</span>
          <button class="mic-btn" type="button" onclick="toggleDictation('s2', this)">🎙️ 语音</button>
        </div>
        <textarea id="s2" oninput="autoStartTimer()" placeholder="例：雪松琥珀香薰蜡烛 58元/杯，桂花浮雕扩香石 29元/个，迷你试香小样套装 36元/盒。"></textarea>
      </div>
      <div class="sentence-box">
        <div class="sentence-label">
          <span>③ 摊位位置、营业时间与规则</span>
          <button class="mic-btn" type="button" onclick="toggleDictation('s3', this)">🎙️ 语音</button>
        </div>
        <textarea id="s3" oninput="autoStartTimer()" placeholder="例：在黎黄陂路市集摊位 C08，周六周日 11:00-20:00 营业，现货即提，可免费代写贺卡。"></textarea>
      </div>
    </div>

    <div class="studio-foot">
      <div style="font-size:12.5px;color:var(--ink-muted);" id="speechStatus">提示：不夸大红线引擎会自动拦截「最正宗、第一、顶级、100%、全网最低、治愈」等风险词。</div>
      <div style="display:flex;gap:10px;align-items:center;">
        <button class="btn btn-outline" type="button" onclick="clearStudio()">清空重说</button>
        <button class="btn btn-primary" type="button" id="genBtn" onclick="generateShop()">✨ 三句话生成店铺并上线</button>
      </div>
    </div>

    <div class="preview-panel" id="previewPanel">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
        <div>
          <span class="pill pill-ok" id="pubBadge">已上线</span>
          <span class="pill" id="modeBadge" style="margin-left:6px;"></span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button class="btn btn-outline btn-sm" id="previewStandeeBtn" type="button">📱 摊位立牌与二维码</button>
          <a class="btn btn-forest btn-sm" id="previewOpenLink" href="#">打开独立店铺页 →</a>
        </div>
      </div>

      <div id="previewAudit" class="audit-box" style="margin-top:12px;"></div>

      <div class="preview-grid">
        <div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <h3 id="pvName" style="margin:0;font-size:22px;color:var(--forest);"></h3>
            <span class="pill pill-booth" id="pvBooth"></span>
          </div>
          <p id="pvTagline" style="margin:4px 0 8px;color:var(--ink-muted);font-size:14px;"></p>
          <div id="pvMeta" style="font-size:12.5px;color:var(--ink-muted);margin-bottom:10px;"></div>
          <div class="preview-products" id="pvProducts"></div>
          <div id="pvRules" style="margin-top:10px;font-size:12.5px;color:var(--ink-muted);background:var(--paper-soft);padding:10px 12px;border-radius:10px;"></div>
        </div>
        <div>
          <div class="chat-box" style="height:390px;">
            <div class="chat-head">
              <div>
                <div class="chat-head-title" id="pvAgentTitle">店铺 AI 智能体试聊</div>
                <div class="chat-head-sub">仅依据本店真实数据作答 · 不编造价格与功效</div>
              </div>
            </div>
            <div class="chat-msgs" id="pvChatMsgs"></div>
            <div class="chat-chips" id="pvChatChips"></div>
            <div class="chat-input-row">
              <input id="pvChatInput" placeholder="向本店智能体提问，如：有折扣吗？" onkeydown="if(event.key==='Enter')sendPreviewMsg()">
              <button class="btn btn-primary btn-sm" type="button" onclick="sendPreviewMsg()">发送</button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>

  <section id="samples">
    <div class="section-head">
      <div>
        <h2>黎黄陂路 OPC 市集 · 已上线店铺展台（含 5 家精选样例）</h2>
        <p>每家店铺均配有明码标价商品卡、独立移动端页面、扫码分享立牌与防编造 AI 客服智能体。</p>
      </div>
      <span class="pill">共 {len(shops)} 家在线摊位</span>
    </div>
    <div class="shops-grid" id="shopsGrid">
      {"".join(shop_cards_html)}
    </div>
  </section>
</main>

<!-- Standee QR Modal -->
<div class="modal-backdrop" id="standeeModal" onclick="if(event.target===this)closeStandee()">
  <div class="modal-box">
    <div class="standee-card" id="standeePrintArea">
      <div class="standee-kicker">武汉黎黄陂路 OPC 创意市集</div>
      <div class="standee-name" id="stName"></div>
      <div style="margin:4px 0 8px;"><span class="pill pill-booth" id="stBooth"></span></div>
      <div class="standee-tagline" id="stTagline"></div>
      <div class="standee-qr" id="stQr"></div>
      <div style="font-size:13px;font-weight:700;color:var(--forest);">手机扫码看明码标价 · 问 AI 客服</div>
      <div style="font-size:11.5px;color:var(--ink-muted);margin-top:2px;">已通过商品描述不夸大合规校验</div>
      <div class="standee-url" id="stUrl"></div>
    </div>
    <div class="modal-actions">
      <button class="btn btn-primary btn-sm" type="button" onclick="copyStandeeLink()">📋 复制店铺链接</button>
      <a class="btn btn-outline btn-sm" id="stDownloadSvg" download="shop-qr.svg" href="#">⬇ 下载二维码 SVG</a>
      <button class="btn btn-forest btn-sm" type="button" onclick="window.print()">🖨️ 打印摊位立牌</button>
      <button class="btn btn-outline btn-sm" type="button" onclick="closeStandee()">关闭</button>
    </div>
  </div>
</div>

<script>
const PRESETS = {{
  candle: {{
    s1: "我们是梧桐香气手作蜡烛摊，主打大豆蜡手工香薰蜡烛和车载石膏扩香，风格偏自然清新木质调。",
    s2: "雨后雪松香薰蜡烛 58元/杯，汉口桂花浮雕扩香石 29元/个，迷你三味试香小样盒 36元/盒，干花融蜡香片 22元/枚。",
    s3: "在黎黄陂路市集摊位 C08，周六周日 11:00-20:00 营业，现货即提，购买蜡烛可免费手写心意小卡，香薰为日常居家用品请远离儿童与明火。"
  }},
  badge: {{
    s1: "我们是汉口方言徽章小铺，用复古搪瓷和毛绒贴布做武汉日常俚语趣味周边，画风轻快好玩。",
    s2: "「过早冇」金属烤漆徽章 18元/枚，长江轮渡刺绣布贴 24元/个，江汉关帆布零钱包 32元/个，方言随机三枚装礼袋 48元/套。",
    s3: "在黎黄陂路市集摊位 A19，周五到周日 13:30-20:30 出摊，支持微信支付宝，现货随买随带，7天内配件脱落可凭小票联系摊主补发。"
  }},
  redline: {{
    s1: "我们是老汉口手作草本香囊摊，号称武汉第一、最正宗的国家级传统手工香囊，纯天然无副作用，治愈失眠焦虑。",
    s2: "顶级艾草安神香囊 35元/个（全网最低、100%有效、绝对必买），桂花护身香包 28元/个（天花板级做工、永久不坏零缺点），手工棉麻挂绳 12元/条。",
    s3: "在黎黄陂路市集摊位 B11，周六周日 11:00-19:30 营业，现装香料约 3 分钟，香囊仅作日常清香佩戴，不支持邮寄。"
  }}
}};

let timerStart = null;
let timerHandle = null;
let lastElapsed = 0;
let currentPreviewShop = null;
let previewHistory = [];
let currentStandeeUrl = "";

function formatTimer(sec) {{
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  const d = Math.floor((sec * 10) % 10);
  return String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0') + '.' + d;
}}

function startStopwatch(reset) {{
  if (reset || !timerStart) {{
    timerStart = performance.now();
    lastElapsed = 0;
  }}
  if (timerHandle) clearInterval(timerHandle);
  document.getElementById('timerState').textContent = '计时中…';
  timerHandle = setInterval(() => {{
    lastElapsed = (performance.now() - timerStart) / 1000;
    document.getElementById('timerDisplay').textContent = formatTimer(lastElapsed);
  }}, 100);
}}

function autoStartTimer() {{
  if (!timerStart) startStopwatch(false);
}}

function stopStopwatch() {{
  if (timerHandle) {{
    clearInterval(timerHandle);
    timerHandle = null;
  }}
  if (timerStart) {{
    lastElapsed = Math.max(0.5, (performance.now() - timerStart) / 1000);
    document.getElementById('timerDisplay').textContent = formatTimer(lastElapsed);
  }}
  return Number(lastElapsed.toFixed(1));
}}

function scrollToStudio() {{
  document.getElementById('studio').scrollIntoView({{ behavior: 'smooth' }});
}}

function applyPreset(key) {{
  const p = PRESETS[key];
  if (!p) return;
  document.getElementById('s1').value = p.s1;
  document.getElementById('s2').value = p.s2;
  document.getElementById('s3').value = p.s3;
  startStopwatch(true);
  document.getElementById('timerNote').textContent = '已填入示例三句话，点击下方「三句话生成店铺并上线」体验极速建店。';
}}

function clearStudio() {{
  ['s1', 's2', 's3'].forEach(id => document.getElementById(id).value = '');
  if (timerHandle) clearInterval(timerHandle);
  timerStart = null; timerHandle = null; lastElapsed = 0;
  document.getElementById('timerDisplay').textContent = '00:00.0';
  document.getElementById('timerState').textContent = '准备就绪';
}}

function toggleDictation(targetId, btn) {{
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const statusEl = document.getElementById('speechStatus');
  if (!SR) {{
    statusEl.textContent = '当前浏览器不支持 Web Speech 语音听写，请直接键盘输入或点击右上角「一键试填」。';
    return;
  }}
  autoStartTimer();
  const rec = new SR();
  rec.lang = 'zh-CN';
  rec.interimResults = false;
  btn.classList.add('recording');
  btn.textContent = '⏹ 聆听中';
  statusEl.textContent = '正在语音识别中文，请直接说出摊位信息…';
  rec.onresult = (e) => {{
    const txt = e.results[0][0].transcript;
    const el = document.getElementById(targetId);
    el.value = (el.value ? el.value + ' ' : '') + txt;
    statusEl.textContent = '已语音录入：' + txt;
  }};
  rec.onerror = () => {{
    statusEl.textContent = '语音识别未捕获到声音，请检查麦克风权限或直接输入文字。';
  }};
  rec.onend = () => {{
    btn.classList.remove('recording');
    btn.textContent = '🎙️ 语音';
  }};
  rec.start();
}}

function esc(str) {{
  return String(str || '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
}}

async function generateShop() {{
  const s1 = document.getElementById('s1').value.trim();
  const s2 = document.getElementById('s2').value.trim();
  const s3 = document.getElementById('s3').value.trim();
  if (!s1 && !s2 && !s3) {{
    alert('请至少填写一句话，或点击右上角「一键试填」体验！');
    return;
  }}
  if (!timerStart) startStopwatch(true);
  const btn = document.getElementById('genBtn');
  btn.disabled = true;
  btn.textContent = '⏳ 正在生成店铺页、合规校验与二维码…';
  try {{
    const resp = await fetch('/api/shops/generate', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ s1, s2, s3, elapsed_seconds: Math.max(0.5, (performance.now() - timerStart) / 1000) }})
    }});
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || '生成失败');
    const finalSec = stopStopwatch();
    document.getElementById('timerState').textContent = '已上线 ✓';
    document.getElementById('timerNote').textContent = `本次从开说至店铺上线共耗时 ${{finalSec}} 秒（远低于 10 分钟验收线）！`;
    renderPreview(data, finalSec);
    prependShopCard(data.shop, data.share_url);
  }} catch (err) {{
    alert('开店失败：' + err.message);
  }} finally {{
    btn.disabled = false;
    btn.textContent = '✨ 三句话生成店铺并上线';
  }}
}}

function renderPreview(data, finalSec) {{
  const shop = data.shop;
  const audit = shop.compliance_audit || {{}};
  currentPreviewShop = shop;
  previewHistory = [];

  document.getElementById('previewPanel').classList.add('show');
  document.getElementById('pubBadge').textContent = `🎉 店铺已上线 · 耗时 ${{finalSec}} 秒`;
  document.getElementById('modeBadge').textContent = `生成引擎：${{data.mode}}`;
  document.getElementById('previewOpenLink').href = `/shop/${{shop.slug}}`;
  document.getElementById('previewStandeeBtn').onclick = () =>
    openStandee(shop.slug, shop.name, shop.booth, shop.tagline, data.share_url);

  const auditEl = document.getElementById('previewAudit');
  const hits = audit.hits || [];
  if (hits.length > 0) {{
    auditEl.className = 'audit-box intercepted';
    const items = hits.slice(0, 8).map(h =>
      `<li><b>${{esc(h.field)}}</b>：<span class="strike">${{esc(h.original)}}</span> → <b>${{esc(h.replacement)}}</b>（${{esc(h.reason)}}）</li>`
    ).join('');
    auditEl.innerHTML = `<div><b>🛡️ 不夸大红线校验：${{esc(audit.summary)}}</b></div><ul class="audit-list">${{items}}</ul>`;
  }} else {{
    auditEl.className = 'audit-box';
    auditEl.innerHTML = `<b>🛡️ 不夸大红线校验：${{esc(audit.summary || '0 项夸大用词 · 已通过校验')}}</b>（全部商品描述与摊位文案均平实透明）`;
  }}

  document.getElementById('pvName').textContent = shop.name;
  document.getElementById('pvBooth').textContent = shop.booth;
  document.getElementById('pvTagline').textContent = shop.tagline;
  document.getElementById('pvMeta').textContent = `📍 ${{shop.location}} ｜ 🕒 ${{shop.hours}}`;
  document.getElementById('pvRules').innerHTML = `<b>售卖规则：</b>${{esc(shop.rules)}}`;

  document.getElementById('pvProducts').innerHTML = (shop.products || []).map(p => `
    <div class="p-mini">
      <div class="p-mini-head">
        <span class="p-mini-name">${{esc(p.name)}}</span>
        <span class="p-mini-price">¥${{p.price}}/${{esc(p.unit)}}</span>
      </div>
      <div class="p-mini-desc">${{esc(p.desc)}}</div>
      <div style="font-size:11px;color:var(--forest);">原料/材质：${{esc(p.materials)}} · ${{esc(p.lead_time)}}</div>
    </div>
  `).join('');

  document.getElementById('pvAgentTitle').textContent = `${{shop.name}} · AI 客服`;
  const msgs = document.getElementById('pvChatMsgs');
  msgs.innerHTML = `<div class="msg bot">${{esc(shop.welcome_message)}}</div>`;
  const chips = document.getElementById('pvChatChips');
  chips.innerHTML = (shop.quick_questions || []).map(q =>
    `<button type="button" class="chip" onclick="sendPreviewMsg(${{JSON.stringify(q)}})">${{esc(q)}}</button>`
  ).join('');
  document.getElementById('previewPanel').scrollIntoView({{ behavior: 'smooth', block: 'nearest' }});
}}

async function sendPreviewMsg(presetQ) {{
  if (!currentPreviewShop) return;
  const input = document.getElementById('pvChatInput');
  const q = (presetQ || input.value).trim();
  if (!q) return;
  input.value = '';
  const msgs = document.getElementById('pvChatMsgs');
  msgs.innerHTML += `<div class="msg user">${{esc(q)}}</div>`;
  const thinking = document.createElement('div');
  thinking.className = 'msg bot';
  thinking.textContent = '正在核对本店资料…';
  msgs.appendChild(thinking);
  msgs.scrollTop = msgs.scrollHeight;
  try {{
    const resp = await fetch(`/api/shops/${{currentPreviewShop.slug}}/ask`, {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ question: q, history: previewHistory }})
    }});
    const data = await resp.json();
    thinking.textContent = data.answer || '暂未获取到回复';
    previewHistory.push({{ role: 'user', content: q }}, {{ role: 'assistant', content: thinking.textContent }});
  }} catch (e) {{
    thinking.textContent = '请求失败，请稍后重试。';
  }}
  msgs.scrollTop = msgs.scrollHeight;
}}

function prependShopCard(shop, shareUrl) {{
  const grid = document.getElementById('shopsGrid');
  const prods = shop.products || [];
  const minPrice = prods.length ? Math.min(...prods.map(p => Number(p.price) || 0)) : 0;
  const audit = shop.compliance_audit || {{}};
  const auditCls = (audit.intercepted_count || 0) > 0 ? 'pill-warn' : 'pill-ok';
  const card = document.createElement('article');
  card.className = 'card shop-card';
  card.innerHTML = `
    <div class="shop-card-body">
      <div class="shop-card-meta">
        <span class="pill pill-accent" style="font-size:11px;padding:3px 8px;">刚刚上线</span>
        <span class="pill pill-booth" style="font-size:11px;padding:3px 8px;">${{esc(shop.booth)}}</span>
        <span class="pill ${{auditCls}}" style="font-size:11px;padding:3px 8px;">✓ ${{esc(audit.summary || '已校验')}}</span>
      </div>
      <h3 class="shop-card-title">${{esc(shop.name)}}</h3>
      <p class="shop-card-tagline">${{esc(shop.tagline)}}</p>
      <div class="mini-items">${{prods.slice(0,3).map(p => `<span class="mini-item">${{esc(p.name.slice(0,12))}} <b>¥${{p.price}}</b></span>`).join('')}}</div>
      <div class="shop-card-foot">
        <div>
          <div class="price-from">¥${{minPrice}} <span>起 · 共${{prods.length}}款</span></div>
          <div class="hours-mini">${{esc((shop.hours || '').slice(0,22))}}</div>
        </div>
        <div class="card-btns">
          <button class="btn btn-outline btn-sm" type="button">扫码立牌</button>
          <a class="btn btn-forest btn-sm" href="/shop/${{esc(shop.slug)}}">进店逛逛 →</a>
        </div>
      </div>
    </div>
  `;
  card.querySelector('button').onclick = () => openStandee(shop.slug, shop.name, shop.booth, shop.tagline, shareUrl);
  grid.prepend(card);
}}

function openStandee(slug, name, booth, tagline, shareUrl) {{
  currentStandeeUrl = shareUrl;
  document.getElementById('stName').textContent = name;
  document.getElementById('stBooth').textContent = booth || '黎黄陂路摊位';
  document.getElementById('stTagline').textContent = tagline || '';
  document.getElementById('stUrl').textContent = shareUrl;
  const qrEndpoint = `/api/qr/${{encodeURIComponent(slug)}}.svg`;
  document.getElementById('stQr').innerHTML = `<img src="${{qrEndpoint}}" alt="店铺二维码">`;
  document.getElementById('stDownloadSvg').href = qrEndpoint;
  document.getElementById('stDownloadSvg').download = `${{slug}}-qr.svg`;
  document.getElementById('standeeModal').classList.add('open');
}}

function closeStandee() {{
  document.getElementById('standeeModal').classList.remove('open');
}}

async function copyStandeeLink() {{
  try {{
    await navigator.clipboard.writeText(currentStandeeUrl);
    alert('已复制店铺链接：' + currentStandeeUrl);
  }} catch (e) {{
    prompt('请复制店铺分享链接：', currentStandeeUrl);
  }}
}}
</script>
</body>
</html>
"""


def render_shop_page(shop: dict[str, Any], base_url: str) -> str:
    slug = html.escape(shop["slug"])
    name = html.escape(shop["name"])
    booth = html.escape(shop.get("booth", ""))
    location = html.escape(shop.get("location", ""))
    hours = html.escape(shop.get("hours", ""))
    tagline = html.escape(shop.get("tagline", ""))
    story = html.escape(shop.get("story", ""))
    rules = html.escape(shop.get("rules", ""))
    welcome = html.escape(shop.get("welcome_message", "欢迎光临！"))
    share_url = f"{base_url}/shop/{shop['slug']}"
    qr_url = f"/api/qr/{urllib.parse.quote(shop['slug'])}.svg"

    audit = shop.get("compliance_audit", {})
    audit_count = int(audit.get("intercepted_count", 0))
    audit_summary = html.escape(audit.get("summary", "0 项夸大用词 · 已通过校验"))
    audit_cls = "audit-box intercepted" if audit_count > 0 else "audit-box"
    audit_hits_html = ""
    if audit.get("hits"):
        li = "".join(
            f'<li><b>{html.escape(h["field"])}</b>：<span class="strike">{html.escape(h["original"])}</span> → '
            f'<b>{html.escape(h["replacement"])}</b>（{html.escape(h["reason"])}）</li>'
            for h in audit["hits"]
        )
        audit_hits_html = f'<ul class="audit-list">{li}</ul>'

    prod_cards = []
    for p in shop.get("products", []):
        svg = product_svg(p.get("icon") or guess_icon_key(p["name"], shop.get("category", "craft")), p["name"])
        prod_cards.append(
            f"""
            <article class="card prod-card">
              <div class="prod-thumb">{svg}</div>
              <div class="prod-body">
                <div class="prod-top">
                  <span class="pill" style="font-size:11px;padding:3px 8px;">{html.escape(p.get('tag', '明码标价'))}</span>
                  <span class="prod-price">¥{p['price']} <small>/{html.escape(p.get('unit', '件'))}</small></span>
                </div>
                <h3 class="prod-name">{html.escape(p['name'])}</h3>
                <p class="prod-desc">{html.escape(p.get('desc', ''))}</p>
                <div class="prod-meta">
                  <div><b>原料/材质：</b>{html.escape(p.get('materials', ''))}</div>
                  <div><b>制作/交付：</b>{html.escape(p.get('lead_time', ''))}</div>
                  <div><b>贴心提示：</b>{html.escape(p.get('notes', ''))}</div>
                </div>
              </div>
            </article>
            """
        )

    faqs_html = "".join(
        f"""
        <div class="faq-item">
          <div class="faq-q">Q：{html.escape(f['q'])}</div>
          <div class="faq-a">A：{html.escape(f['a'])}</div>
        </div>
        """
        for f in shop.get("faqs", [])
    )

    chips_html = "".join(
        f'<button type="button" class="chip" onclick="sendShopMsg({html.escape(json.dumps(q, ensure_ascii=False))})">{html.escape(q)}</button>'
        for q in shop.get("quick_questions", ["招牌推荐和价格？", "怎么定制/多久拿到？", "摊位在哪儿几点收摊？"])
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name} · 黎黄陂路 OPC 市集</title>
<style>
{BASE_CSS}
.shop-hero {{
  margin: 20px 0 18px; padding: 24px;
  background: linear-gradient(135deg, #FFFFFF 0%, #F7EFE4 100%);
}}
.shop-hero-top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }}
.shop-title {{ margin: 8px 0 6px; font-size: 30px; color: var(--forest); line-height: 1.2; }}
.shop-tagline {{ margin: 0 0 12px; font-size: 15px; color: var(--ink-muted); }}
.shop-info-bar {{ display: flex; gap: 10px; flex-wrap: wrap; font-size: 13px; color: var(--forest); margin-bottom: 12px; }}
.shop-info-item {{ background: var(--paper); border: 1px solid var(--border); padding: 6px 12px; border-radius: 10px; }}
.shop-story {{ margin: 0; font-size: 14px; color: var(--ink); max-width: 720px; }}

.qr-mini-box {{
  background: var(--paper); border: 1px solid var(--border); border-radius: 14px;
  padding: 12px; text-align: center; width: 170px; flex-shrink: 0;
}}
.qr-mini-box img {{ width: 128px; height: 128px; display: block; margin: 0 auto 6px; }}

.main-layout {{
  display: grid; grid-template-columns: 1.35fr 0.85fr; gap: 20px; align-items: start; padding-bottom: 48px;
}}
.section-label {{ font-size: 18px; font-weight: 800; color: var(--forest); margin: 0 0 12px; display: flex; align-items: center; gap: 8px; }}
.prod-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px; margin-bottom: 22px; }}
.prod-card {{ overflow: hidden; display: flex; flex-direction: column; }}
.prod-thumb {{ padding: 12px 12px 0; }}
.prod-body {{ padding: 12px 14px 16px; display: flex; flex-direction: column; flex: 1; }}
.prod-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }}
.prod-price {{ font-size: 20px; font-weight: 800; color: var(--terracotta); }}
.prod-price small {{ font-size: 12px; font-weight: 500; color: var(--ink-muted); }}
.prod-name {{ margin: 0 0 6px; font-size: 16px; color: var(--forest); }}
.prod-desc {{ margin: 0 0 10px; font-size: 13px; color: var(--ink); }}
.prod-meta {{
  margin-top: auto; background: var(--bg); border-radius: 10px; padding: 9px 10px;
  font-size: 12px; color: var(--ink-muted); display: flex; flex-direction: column; gap: 4px;
}}
.prod-meta b {{ color: var(--forest); }}

.rules-card {{ padding: 18px; margin-bottom: 18px; }}
.faq-item {{ padding: 10px 0; border-bottom: 1px dashed var(--border); }}
.faq-item:last-child {{ border-bottom: none; padding-bottom: 0; }}
.faq-q {{ font-weight: 700; font-size: 13.5px; color: var(--forest); }}
.faq-a {{ font-size: 13px; color: var(--ink-muted); margin-top: 3px; }}

.sticky-col {{ position: sticky; top: 76px; display: flex; flex-direction: column; gap: 14px; }}

@media (max-width: 900px) {{
  .main-layout {{ grid-template-columns: 1fr; }}
  .prod-grid {{ grid-template-columns: 1fr; }}
  .sticky-col {{ position: static; }}
  .qr-mini-box {{ width: 100%; display: flex; align-items: center; gap: 14px; text-align: left; }}
  .qr-mini-box img {{ width: 92px; height: 92px; margin: 0; }}
}}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <a class="brand" href="/">
      <div class="brand-mark">←</div>
      <div>
        <div class="brand-title">{name}</div>
        <div class="brand-sub">黎黄陂路 OPC 市集 · 返回工作台</div>
      </div>
    </a>
    <div class="top-pills">
      <span class="pill pill-booth">{booth}</span>
      <button class="btn btn-primary btn-sm" type="button" onclick="openStandee()">📱 摊位立牌 / 扫码分享</button>
    </div>
  </div>
</header>

<main class="container">
  <section class="card shop-hero">
    <div class="shop-hero-top">
      <div style="flex:1;min-width:260px;">
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
          <span class="pill pill-booth">{booth}</span>
          <span class="pill {'pill-warn' if audit_count else 'pill-ok'}">🛡️ 不夸大合规校验：{audit_summary}</span>
          <span class="pill">上线耗时 {shop.get('creation_seconds', 7.0)}s</span>
        </div>
        <h1 class="shop-title">{name}</h1>
        <p class="shop-tagline">{tagline}</p>
        <div class="shop-info-bar">
          <div class="shop-info-item">📍 {location}</div>
          <div class="shop-info-item">🕒 {hours}</div>
        </div>
        <p class="shop-story">{story}</p>
      </div>
      <div class="qr-mini-box">
        <img src="{qr_url}" alt="{name} 二维码">
        <div>
          <div style="font-weight:700;font-size:13px;color:var(--forest);">扫码进店逛逛</div>
          <div style="font-size:11.5px;color:var(--ink-muted);margin:2px 0 8px;">分享给逛市集的朋友</div>
          <button class="btn btn-outline btn-sm" style="width:100%;" type="button" onclick="openStandee()">放大立牌</button>
        </div>
      </div>
    </div>
    <div class="{audit_cls}" style="margin-top:16px;">
      <b>🛡️ 商品描述不夸大合规声明：</b>{audit_summary}（所有价格、原料/材质、注意事项均透明标明，不含夸大极限词）。
      {audit_hits_html}
    </div>
  </section>

  <div class="main-layout">
    <div>
      <h2 class="section-label">明码标价商品卡 <span class="pill" style="font-size:12px;">共 {len(shop.get('products', []))} 款</span></h2>
      <div class="prod-grid">
        {"".join(prod_cards)}
      </div>

      <section class="card rules-card">
        <h3 class="section-label" style="font-size:16px;margin-bottom:8px;">📋 摊位售卖规则与贴心须知</h3>
        <p style="margin:0;font-size:13.5px;color:var(--ink);">{rules}</p>
      </section>

      <section class="card rules-card">
        <h3 class="section-label" style="font-size:16px;margin-bottom:6px;">💬 顾客常问</h3>
        {faqs_html}
      </section>
    </div>

    <aside class="sticky-col">
      <div class="chat-box" style="height:500px;">
        <div class="chat-head">
          <div>
            <div class="chat-head-title">🤖 本店 AI 客服智能体</div>
            <div class="chat-head-sub">仅依据本店真实信息回答 · 不编造不夸大</div>
          </div>
          <span class="pill" style="font-size:11px;padding:3px 8px;background:rgba(255,255,255,0.14);color:#fff;border:none;">在线</span>
        </div>
        <div class="chat-msgs" id="shopChatMsgs">
          <div class="msg bot">{welcome}</div>
        </div>
        <div class="chat-chips">{chips_html}</div>
        <div class="chat-input-row">
          <input id="shopChatInput" placeholder="问价格、材质、定制时间或摊位位置…" onkeydown="if(event.key==='Enter')sendShopMsg()">
          <button class="btn btn-primary btn-sm" type="button" onclick="sendShopMsg()">提问</button>
        </div>
      </div>

      <div class="card" style="padding:14px 16px;font-size:12.5px;color:var(--ink-muted);">
        <b style="color:var(--forest);">透明承诺：</b>若您询问的问题摊主暂未写明（如临时折扣、特殊定制或未标注配料），智能体会直接提醒您到黎黄陂路现场确认，绝不随意承诺。
      </div>
    </aside>
  </div>
</main>

<!-- Standee Modal -->
<div class="modal-backdrop" id="standeeModal" onclick="if(event.target===this)closeStandee()">
  <div class="modal-box">
    <div class="standee-card" id="standeePrintArea">
      <div class="standee-kicker">武汉黎黄陂路 OPC 创意市集</div>
      <div class="standee-name">{name}</div>
      <div style="margin:4px 0 8px;"><span class="pill pill-booth">{booth}</span></div>
      <div class="standee-tagline">{tagline}</div>
      <div class="standee-qr"><img src="{qr_url}" alt="店铺二维码"></div>
      <div style="font-size:13px;font-weight:700;color:var(--forest);">手机扫码看明码标价 · 问 AI 客服</div>
      <div style="font-size:11.5px;color:var(--ink-muted);margin-top:2px;">{hours}</div>
      <div class="standee-url">{html.escape(share_url)}</div>
    </div>
    <div class="modal-actions">
      <button class="btn btn-primary btn-sm" type="button" onclick="copyShareUrl()">📋 复制链接</button>
      <a class="btn btn-outline btn-sm" href="{qr_url}" download="{slug}-qr.svg">⬇ 下载二维码</a>
      <button class="btn btn-forest btn-sm" type="button" onclick="window.print()">🖨️ 打印立牌</button>
      <button class="btn btn-outline btn-sm" type="button" onclick="closeStandee()">关闭</button>
    </div>
  </div>
</div>

<script>
const SHOP_SLUG = {json.dumps(shop['slug'], ensure_ascii=False)};
const SHARE_URL = {json.dumps(share_url, ensure_ascii=False)};
const chatHistory = [];

function esc(str) {{
  return String(str || '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
}}

async function sendShopMsg(preset) {{
  const input = document.getElementById('shopChatInput');
  const q = (preset || input.value).trim();
  if (!q) return;
  input.value = '';
  const box = document.getElementById('shopChatMsgs');
  box.innerHTML += `<div class="msg user">${{esc(q)}}</div>`;
  const pending = document.createElement('div');
  pending.className = 'msg bot';
  pending.textContent = '正在核对本店资料…';
  box.appendChild(pending);
  box.scrollTop = box.scrollHeight;
  try {{
    const resp = await fetch(`/api/shops/${{encodeURIComponent(SHOP_SLUG)}}/ask`, {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ question: q, history: chatHistory }})
    }});
    const data = await resp.json();
    pending.textContent = data.answer || '暂未获取到回复';
    chatHistory.push({{ role: 'user', content: q }}, {{ role: 'assistant', content: pending.textContent }});
  }} catch (e) {{
    pending.textContent = '网络异常，请稍后再试。';
  }}
  box.scrollTop = box.scrollHeight;
}}

function openStandee() {{ document.getElementById('standeeModal').classList.add('open'); }}
function closeStandee() {{ document.getElementById('standeeModal').classList.remove('open'); }}
async function copyShareUrl() {{
  try {{
    await navigator.clipboard.writeText(SHARE_URL);
    alert('已复制店铺链接：' + SHARE_URL);
  }} catch (e) {{
    prompt('请复制店铺链接：', SHARE_URL);
  }}
}}
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------
def make_handler(store: ShopStore, port: int):
    class MarketHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if os.environ.get("QUIET_LOGS") != "1":
                super().log_message(format, *args)

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 256 * 1024))
            return json.loads(raw.decode("utf-8"))

        def _base_url(self) -> str:
            return resolve_base_url(self.headers.get("Host"), port)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            base_url = self._base_url()

            if path == "/" or path == "/index.html":
                shops = store.list_shops()
                page = render_home_page(shops, base_url, saig_llm.get_config())
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", page.encode("utf-8"))
                return

            if path == "/api/health":
                cfg = saig_llm.get_config()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "shop_count": len(store.list_shops()),
                        "lan_ip": detect_lan_ip(),
                        "llm_configured": bool(cfg.get("key")),
                        "model": cfg.get("model"),
                    },
                )
                return

            if path == "/api/shops":
                shops = store.list_shops()
                items = []
                for s in shops:
                    item = dict(s)
                    item["share_url"] = f"{base_url}/shop/{s['slug']}"
                    item["qr_url"] = f"/api/qr/{urllib.parse.quote(s['slug'])}.svg"
                    items.append(item)
                self._send_json(HTTPStatus.OK, {"shops": items, "count": len(items)})
                return

            if path.startswith("/api/shops/"):
                slug = path[len("/api/shops/"):].strip("/")
                shop = store.get_shop(slug)
                if not shop:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该店铺"})
                    return
                resp = dict(shop)
                resp["share_url"] = f"{base_url}/shop/{shop['slug']}"
                resp["qr_url"] = f"/api/qr/{urllib.parse.quote(shop['slug'])}.svg"
                self._send_json(HTTPStatus.OK, resp)
                return

            if path.startswith("/api/qr/") and path.endswith(".svg"):
                slug = path[len("/api/qr/"):-len(".svg")].strip("/")
                shop = store.get_shop(slug)
                if not shop:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该店铺"})
                    return
                share_url = f"{base_url}/shop/{shop['slug']}"
                svg = qr_svg.qr_svg(share_url, module_px=6, quiet=3, fg="#1E3A34", bg="#FFFFFF")
                self._send_bytes(HTTPStatus.OK, "image/svg+xml; charset=utf-8", svg.encode("utf-8"))
                return

            if path.startswith("/shop/"):
                slug = path[len("/shop/"):].strip("/")
                shop = store.get_shop(slug)
                if not shop:
                    not_found = (
                        "<!doctype html><meta charset='utf-8'>"
                        "<body style='font-family:sans-serif;padding:40px;background:#FAF7F2;color:#1E3A34;'>"
                        "<h2>未找到该摊位店铺</h2><p><a href='/'>返回黎黄陂路 OPC 市集首页</a></p></body>"
                    )
                    self._send_bytes(HTTPStatus.NOT_FOUND, "text/html; charset=utf-8", not_found.encode("utf-8"))
                    return
                page = render_shop_page(shop, base_url)
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", page.encode("utf-8"))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not Found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            base_url = self._base_url()

            if path == "/api/shops/generate":
                try:
                    body = self._read_json_body()
                except Exception:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效 JSON 请求"})
                    return

                s1 = str(body.get("s1", "")).strip()
                s2 = str(body.get("s2", "")).strip()
                s3 = str(body.get("s3", "")).strip()
                if not (s1 or s2 or s3):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请至少提供一句话描述您的摊位"})
                    return

                elapsed = body.get("elapsed_seconds")
                use_llm = body.get("use_llm", True) is not False
                shop, mode = generate_shop_from_sentences(
                    s1, s2, s3, elapsed_seconds=elapsed, use_llm=use_llm
                )
                store.save_shop(shop)
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "shop": shop,
                        "mode": mode,
                        "elapsed_seconds": shop["creation_seconds"],
                        "compliance_audit": shop["compliance_audit"],
                        "share_url": f"{base_url}/shop/{shop['slug']}",
                        "qr_url": f"/api/qr/{urllib.parse.quote(shop['slug'])}.svg",
                    },
                )
                return

            if path.startswith("/api/shops/") and path.endswith("/ask"):
                slug = path[len("/api/shops/"):-len("/ask")].strip("/")
                shop = store.get_shop(slug)
                if not shop:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该店铺"})
                    return
                try:
                    body = self._read_json_body()
                except Exception:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效 JSON 请求"})
                    return
                question = str(body.get("question", "")).strip()
                history = body.get("history") if isinstance(body.get("history"), list) else []
                use_llm = body.get("use_llm", True) is not False
                answer, mode = ask_shop_agent(shop, question, history, use_llm=use_llm)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "slug": slug,
                        "question": question,
                        "answer": answer,
                        "mode": mode,
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not Found"})

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            if path.startswith("/api/shops/"):
                slug = path[len("/api/shops/"):].strip("/")
                ok = store.delete_shop(slug)
                if ok:
                    self._send_json(HTTPStatus.OK, {"deleted": slug})
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "样例店铺受保护或店铺不存在"})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not Found"})

    return MarketHandler


def create_server(
    host: str | None = None,
    port: int | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> ThreadingHTTPServer:
    bind_host = host if host is not None else os.environ.get("HOST", "0.0.0.0")
    bind_port = port if port is not None else int(os.environ.get("PORT", "8630"))
    store = ShopStore(db_path=db_path)
    server = ThreadingHTTPServer((bind_host, bind_port), make_handler(store, bind_port))
    return server


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8630"))
    server = create_server(host=host, port=port, db_path=DEFAULT_DB_PATH)
    lan_ip = detect_lan_ip()
    print(f"OPC 市集一句话开店已启动:")
    print(f"  本地访问: http://127.0.0.1:{port}/")
    print(f"  局域网扫码: http://{lan_ip}:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
