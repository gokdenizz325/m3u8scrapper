#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
M3U8 Scrapper & Tracker
sites.json'daki siteleri tarar, m3u8 kaynaklarını docs/streams.json'a yazar.
"""

import base64
import json
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import requests

try:
    from playwright.sync_api import sync_playwright
    HAS_PW = True
except ImportError:
    HAS_PW = False

# ---------- Konfigürasyon ----------
ROOT = os.path.dirname(os.path.abspath(__file__))
SITES_PATH = os.path.join(ROOT, "sites.json")
OUT_PATH = os.path.join(ROOT, "docs", "streams.json")

MAX_PAGES = 40
MAX_PER_SITE = 400
MAX_KEEP = 5000
PAGE_BUDGET = 150       # site başına saniye
PROBE_WORKERS = 10      # canlılık kontrolü paralelliği

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Token takibi yapılmayacak query parametreleri
TOKEN_KEYS = {"token", "t", "sig", "signature", "expires", "expire", "exp",
              "e", "hash", "h", "key", "auth", "ts", "time", "_", "v",
              "st", "hdnts", "wmsauthsign"}

# Regex Patternler
M3U8_ABS = re.compile(r"""https?://[^\s"'`<>\\]+?\.m3u8[^\s"'`<>\\]*""", re.I)
M3U8_REL = re.compile(r"""["']([^"'\s<>\\]+?\.m3u8[^"'\s<>\\]*)["']""", re.I)
IFRAME_RE = re.compile(r"""<iframe[^>]+?src\s*=\s*["']([^"
