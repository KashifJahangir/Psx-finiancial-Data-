import json
import os
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urljoin

try:
    import pymupdf as fitz
except ImportError:
    import fitz

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://dps.psx.com.pk/",
}


def create_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=4,
        connect=4,
        read=4,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(BASE_HEADERS)
    return session


SESSION = create_session()


def safe_request(method: str, url: str, **kwargs) -> requests.Response | None:
    kwargs.setdefault("timeout", 30)
    kwargs.setdefault("verify", False)
    for attempt in range(1, 5):
        try:
            resp = SESSION.request(method, url, **kwargs)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * attempt + random.uniform(0.2, 0.8))
                continue
            return resp
        except Exception as e:
            if attempt == 4:
                print(f"   [WARN] Request failed after 4 attempts ({url}): {e}")
                return None
            time.sleep(1.5 * attempt + random.uniform(0.3, 1.0))
    return None


BUILTIN_KSE100 = [
    ("ABL", "Allied Bank Limited"),
    ("ABOT", "Abbott Laboratories (Pakistan) Limited"),
    ("AGP", "AGP Limited"),
    ("AHCL", "Arif Habib Corporation Limited"),
    ("AICL", "Adamjee Insurance Company Limited"),
    ("AIRLINK", "Air Link Communication Limited"),
    ("AKBL", "Askari Bank Limited"),
    ("APL", "Attock Petroleum Limited"),
    ("ATLH", "Atlas Honda Limited"),
    ("ATRL", "Attock Refinery Limited"),
    ("AVN", "Avanceon Limited"),
    ("BAFL", "Bank Alfalah Limited"),
    ("BAHL", "Bank AL Habib Limited"),
    ("BML", "Bank Makramah Limited"),
    ("BNWM", "Bannu Woollen Mills Limited"),
    ("BOP", "The Bank of Punjab"),
    ("BWCL", "Bestway Cement Limited"),
    ("CHCC", "Cherat Cement Company Limited"),
    ("CNERGY", "Cnergyico PK Limited"),
    ("COLG", "Colgate-Palmolive (Pakistan) Limited"),
    ("CPHL", "Citi Pharma Limited"),
    ("DCR", "Dolmen City REIT"),
    ("DGKC", "D.G. Khan Cement Company Limited"),
    ("EFERT", "Engro Fertilizers Limited"),
    ("EFUG", "EFU General Insurance Limited"),
    ("ENGROH", "Engro Holdings Limited"),
    ("EPCL", "Engro Polymer & Chemicals Limited"),
    ("FABL", "Faysal Bank Limited"),
    ("FATIMA", "Fatima Fertilizer Company Limited"),
    ("FCCL", "Fauji Cement Company Limited"),
    ("FFC", "Fauji Fertilizer Company Limited"),
    ("FFL", "Fauji Foods Limited"),
    ("FHAM", "First Habib Modaraba"),
    ("GADT", "Gadoon Textile Mills Limited"),
    ("GAL", "Ghandhara Automobiles Limited"),
    ("GATM", "Gul Ahmed Textile Mills Limited"),
    ("GHGL", "Ghani Glass Limited"),
    ("GHNI", "Ghandhara Industries Limited"),
    ("GLAXO", "GlaxoSmithKline Pakistan Limited"),
    ("HALEON", "Haleon Pakistan Limited"),
    ("HBL", "Habib Bank Limited"),
    ("HCAR", "Honda Atlas Cars (Pakistan) Limited"),
    ("HGFA", "HBL Growth Fund"),
    ("HINOON", "Highnoon Laboratories Limited"),
