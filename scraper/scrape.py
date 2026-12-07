"""প্রতিদিন সব অফিসের কর্মকর্তা-কর্মচারীর তালিকা সংগ্রহ ও আপডেট (প্রতিজনের 'দেখুন' পেজসহ)।"""
import os, io, re, csv, time, threading, hashlib, datetime, requests, urllib3
try:
    from curl_cffi import requests as cffi_requests   # আসল Chrome-এর TLS পরিচয় নকল করতে পারে
except Exception:                                      # ইনস্টল না থাকলে আগের মতোই চলবে
    cffi_requests = None
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse, quote
from bs4 import BeautifulSoup
try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None

urllib3.disable_warnings()
URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_KEY"]
PATH = os.environ.get("OFFICERS_PATH", "/pages/officers?page=1&page_size=250")
STAFF_PATH = os.environ.get("STAFF_PATH", "/pages/staff-profiles?page={page}&page_size=100")   # কর্মচারীর তালিকা (সারণি; {page} বদলে যায়)
STAFF_ON = os.environ.get("SCRAPE_STAFF", "1") != "0"        # কর্মচারীর তালিকাও আনা (বন্ধ করতে SCRAPE_STAFF=0)
STAFF_DETAIL = os.environ.get("STAFF_DETAIL") == "1"          # কর্মচারীর 'দেখুন' পেজও আনা (ধীর; সাধারণত দরকার নেই)
FULL_PHOTOS = os.environ.get("FULL_PHOTOS") == "1"
REFETCH = os.environ.get("REFETCH_DETAIL") == "1"      # সব 'দেখুন' পেজ জোর করে আবার আনতে
DISCOVER = os.environ.get("DISCOVER_OFFICES", "1") != "0"  # জেলা-উপজেলা অফিস খুঁজে যোগ করা
GEO_URL = os.environ.get("GEO_URL", "https://raw.githubusercontent.com/nuhil/bangladesh-geocode/master")
H = {"apikey": KEY}
if KEY.startswith("eyJ"): H["Authorization"] = f"Bearer {KEY}"
UA = {"User-Agent": "DoF-Directory-Bot/1.0 (official staff directory)"}
PHONE = re.compile(r"(?:\+?880|\+৮৮০|0|০)[\d০-৯\-\s]{8,}")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
FIELDS = ("name", "name_en", "designation", "phone", "email", "photo_url",
          "join_date", "cadre_id", "bcs_batch", "extra", "branch")
PHOTO_PX = int(os.environ.get("PHOTO_PX", "160"))   # ছবির সর্বোচ্চ দৈর্ঘ্য/প্রস্থ (পিক্সেল)
CARD = re.compile(r"officer|member|staff|profile|card", re.I)
NOW = datetime.datetime.now(datetime.timezone.utc)
WEEK_AGO = (NOW - datetime.timedelta(days=7)).isoformat()[:19]
DEBUG_LEFT = [3]   # প্রথম ৩টি 'দেখুন' পেজের লেবেল লগে ছাপা হবে
DSTAT = Counter(); NOBCS_LEFT = [12]   # দেখুন পেজ আনার হিসাব; ক্যাডার আইডি আছে অথচ ব্যাচ নেই এমন প্রথম ১২ জনের পেজের লেবেল লগে ছাপা হবে
UNKNOWN_LABELS = Counter()   # 'দেখুন' পেজের যেসব লেবেল চেনা যায়নি (শেষে লগে ছাপা হয়)

BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
              "Accept-Language": "bn,en;q=0.8"}
def get(url, **kw):
    """সরকারি সাইটের অসম্পূর্ণ SSL সনদ থাকলে যাচাই ছাড়া আবার চেষ্টা করে; ৪০৩ এলে সাধারণ ব্রাউজার পরিচয়ে আবার চেষ্টা করে।
    সংযোগ-টাইমআউট/বিচ্ছিন্ন হলে (সরকারি সাইট প্রায়ই সাময়িক সাড়া দেয় না) ৩ বার চেষ্টা করে; সংযোগের অপেক্ষা ১২ সেকেন্ড।"""
    if isinstance(kw.get("timeout"), (int, float)): kw["timeout"] = (12, kw["timeout"])
    def one(h, **k):
        try:
            return requests.get(url, headers=h, **k)
        except requests.exceptions.SSLError:
            return requests.get(url, headers=h, verify=False, **k)
    for attempt in range(3):
        try:
            r = one(UA, **kw); break
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            if attempt == 2: raise
            time.sleep(2 * (attempt + 1))
    if r.status_code in (403, 406): r = one(BROWSER_UA, **kw)
    if r.status_code in (403, 406, 429) and cffi_requests:
        # 'বট শনাক্ত' ঠেকানো সাইটের জন্য: আসল Chrome ব্রাউজারের মতো পরিচয়ে আবার চেষ্টা
        try:
            r2 = cffi_requests.get(url, impersonate="chrome", timeout=45)
            if r2.status_code < 400: return r2
        except Exception: pass
    return r

def api(method, path, **kw):
    h = {**H, "Content-Type": "application/json", **kw.pop("headers", {})}
    r = requests.request(method, f"{URL}/rest/v1/{path}", headers=h, timeout=60, **kw)
    if not r.ok: print("API ERROR", r.status_code, r.text[:300])
    r.raise_for_status()
    return r.json() if r.text else None

def clean(t): return re.sub(r"\s+", " ", t or "").strip()

BCS_MIN, BCS_MAX = 12, 50      # মৎস্য ক্যাডারে কর্মরত কর্মকর্তাদের বাস্তবসম্মত ব্যাচ; এর বাইরের মান (যেমন ১, ২, ১০০) সাইটের ভুল/ডিফল্ট ধরে বাদ
BADBATCH = Counter()

def clean_batch(v):
    """'১৭তম', '১৭ তম ব্যাচ' ইত্যাদি থেকে শুধু সংখ্যা রাখে।
    'NaN', '০', '-' বা সংখ্যাহীন লেখা এবং ১২–৫০ এর বাইরের মান আসল ব্যাচ নয় — এগুলো ফাঁকা (None) ধরা হয়।"""
    v = clean(v)
    if not v or v.lower() in ("nan", "null", "none", "n/a", "na", "-", "—"): return None
    m = re.search(r"[০-৯0-9]+", v)
    if not m or len(v) > 25: return None
    n = int(m.group().translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")))
    if n == 0: return None
    if not (BCS_MIN <= n <= BCS_MAX):
        BADBATCH[m.group()] += 1; return None
    return m.group().translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))   # সব ব্যাচ বাংলা অঙ্কে, একই ধাঁচে

def label_of(tr):
    c = tr.find(["th", "td"])
    return clean(c.get_text(" ")).rstrip(":：").strip() if c else ""

def field_of(l):
    """পেজের লেবেল থেকে ডেটাবেসের ঘর ঠিক করে; অচেনা লেবেল 'x:' দিয়ে শুরু হয়ে extra-তে যায়।"""
    low = l.lower()
    n = re.sub(r"[\s.\-\u200c\u200d]", "", l)   # 'বি.সি.এস', 'বি সি এস' ইত্যাদিও ধরার জন্য
    if "ইংরেজি" in l or low.startswith("name"): return "name_en"
    if l == "নাম" or l.startswith("নাম (বাংলা") or l.startswith("নাম(বাংলা"): return "name"
    if "পদবি" in l or "পদবী" in l: return "designation"
    if "ইমেইল" in l or "ই-মেইল" in l or "ই মেইল" in l or "email" in low: return "email"
    if "মোবাইল" in l: return "phone"
    if "যোগদান" in l: return "join_date"
    if "ব্যাচ" in n or "batch" in low: return "bcs_batch"
    if ("বিসিএস" in n or "bcs" in low) and "ক্যাডার" not in n: return "bcs_batch"
    if "ক্যাডার" in n or "cadre" in low or "পরিচিতি" in n: return "cadre_id"
    if "বিসিএস" in n or "bcs" in low: return "bcs_batch"
    if "কক্ষ" in l: return "room"
    if "ওয়েব" in l: return "web"
    if "ইন্টারকম" in l: return "intercom"
    if "ফ্যাক্স" in l: return "fax"
    if "ফোন" in l: return "office_phone"
    if l == "অফিস": return "office"
    return "x:" + l

def blank(name, photo):
    return {"name": name, "name_en": None, "designation": None, "phone": None, "email": None,
            "photo_url": photo, "join_date": None, "cadre_id": None, "bcs_batch": None,
            "extra": {}, "branch": None, "_url": None}

def parse_labeled(s, base):
    """"লেবেল | মান" সারির কাঠামো: 'নাম' সারি এলে নতুন কর্মকর্তা শুরু হয়; 'দেখুন' লিংকও ধরা হয়।"""
    out, cur, last_img, branch, started = [], None, None, None, False
    def src(img):
        return urljoin(base + "/", img["src"]) if img is not None and img.get("src") else None
    for el in s.find_all(["img", "tr", "a", "h2", "h3", "h4", "h5"]):
        if el.name in ("h2", "h3", "h4", "h5"):
            t = clean(el.get_text(" "))
            if t == "কর্মকর্তাবৃন্দ" or "কর্মচারী" in t: started = True
            elif started and t and not t.startswith("(") and len(t) <= 80: branch = t
            continue
        if el.name == "img":
            last_img = el; continue
        if el.name == "a":
            href = el.get("href") or ""
            if cur is not None and not cur["_url"] and not href.startswith(("mailto:", "tel:", "#")) \
               and (re.search(r"/(?:officers|staff-profiles)/[^?#/]+", href) or "দেখুন" in el.get_text()):
                cur["_url"] = urljoin(base + "/", href)
            continue
        cells = el.find_all(["th", "td"], recursive=False)
        if len(cells) < 2: continue
        label = label_of(el)
        if not label: continue
        f = field_of(label)
        val = clean(cells[1].get_text(" "))
        if f == "name":
            own = el.find("img")
            tbl = el.find_parent("table")
            if own is None and tbl is not None:
                if sum(1 for t in tbl.find_all("tr") if label_of(t) == "নাম") <= 1:
                    own = tbl.find("img")
                if own is None and tbl.parent is not None and len(tbl.parent.find_all("table")) == 1:
                    own = tbl.parent.find("img")
            cur = blank(val, src(own if own is not None else last_img)); cur["branch"] = branch
            out.append(cur); last_img = None
        elif cur is not None and val:
            if f == "email": cur["email"] = val.replace(" ", "")
            elif f == "bcs_batch": cur[f] = clean_batch(val)
            elif f in ("designation", "phone", "name_en", "join_date", "cadre_id"): cur[f] = val
            elif f == "office": pass
            elif f.startswith("x:"):
                if len(label) <= 40: cur["extra"][f[2:]] = val
            else: cur["extra"][f] = val
    for o in out:
        o["extra"] = o["extra"] or None
    return [o for o in out if o["name"]]

def parse(html, base):
    s = BeautifulSoup(html, "html.parser")
    out = parse_labeled(s, base)
    if out: return out
    blocks = []
    for tr in s.select("table tr"):
        if len(tr.find_all("td")) >= 2:
            blocks.append((tr, [clean(td.get_text(" ")) for td in tr.find_all("td")]))
    if not blocks:
        for el in s.find_all(True, class_=CARD):
            if el.find("img") and not el.find(True, class_=CARD):
                blocks.append((el, [clean(x) for x in el.get_text("\n").split("\n")]))
    for el, cells in blocks:
        cells = [c for c in cells if c]
        text = " ".join(cells)
        pm, em = PHONE.search(text), EMAIL.search(text)
        rest = [c for c in cells if not EMAIL.search(c) and not PHONE.fullmatch(c)
                and not re.fullmatch(r"[\d০-৯\.]+", c)]
        if not rest: continue
        img = el.find("img")
        o = blank(rest[0], urljoin(base + "/", img["src"]) if img and img.get("src") else None)
        o["designation"] = rest[1] if len(rest) > 1 else None
        o["phone"] = clean(pm.group()) if pm else None
        o["email"] = em.group() if em else None
        o["extra"] = None
        a = el.find("a", href=re.compile(r"/(?:officers|staff-profiles)/[^?#/]+"))
        if a: o["_url"] = urljoin(base + "/", a["href"])
        out.append(o)
    return out

def detail_pairs(s):
    """'দেখুন' পেজ থেকে (লেবেল, মান) জোড়া: টেবিল, dt/dd, দুই-অংশের ব্লক ও 'লেবেল: মান' লাইন।"""
    pairs = []
    for tr in s.find_all("tr"):
        c = tr.find_all(["th", "td"], recursive=False)
        if len(c) >= 2: pairs.append((clean(c[0].get_text(" ")).rstrip(":：").strip(), clean(c[1].get_text(" "))))
    for dt in s.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd: pairs.append((clean(dt.get_text(" ")).rstrip(":：").strip(), clean(dd.get_text(" "))))
    for el in s.find_all(["div", "li", "p", "section"]):
        kids = [k for k in el.find_all(True, recursive=False)]
        if len(kids) == 2 and not any(k.find(True) and len(k.find_all(True)) > 3 for k in kids):
            a, b = clean(kids[0].get_text(" ")).rstrip(":：").strip(), clean(kids[1].get_text(" "))
            if a and b and len(a) <= 40 and not field_of(a).startswith("x:"): pairs.append((a, b))
    for line in s.get_text("\n").split("\n"):
        line = clean(line)
        for sep in (":", "："):
            if sep in line:
                a, b = [x.strip() for x in line.split(sep, 1)]
                if a and b and len(a) <= 40 and not field_of(a).startswith("x:"): pairs.append((a, b))
                break
    return pairs

def parse_detail(html):
    s = BeautifulSoup(html, "html.parser")
    for t in s(["script", "style", "noscript"]): t.decompose()
    res = {"extra": {}}
    labels = []
    for label, val in detail_pairs(s):
        if not label or not val: continue
        labels.append(label)
        f = field_of(label)
        if f == "bcs_batch":
            b = clean_batch(val)
            if b and not res.get("bcs_batch"): res["bcs_batch"] = b
        elif f in ("name", "designation", "phone", "name_en", "join_date", "cadre_id"):
            res.setdefault(f, val)
        elif f == "email": res.setdefault("email", val.replace(" ", ""))
        elif f == "office": pass
        elif f.startswith("x:"):   # অচেনা লেবেল (যেমন জন্মতারিখ, ঠিকানা) নিরাপত্তার জন্য সংরক্ষণ করা হয় না
            if len(label) <= 40: UNKNOWN_LABELS[label] += 1
        else: res["extra"].setdefault(f, val)
    res["_labels"] = labels[:40]
    return res

def fill_detail(row):
    """প্রতিজনের 'দেখুন' পেজ থেকে ক্যাডার আইডি, বিসিএস ব্যাচ, যোগদানের তারিখ ইত্যাদি আনে।"""
    try:
        r = get(row["_url"], timeout=45); r.raise_for_status()
        d = parse_detail(r.text)
        if DEBUG_LEFT[0] > 0:
            DEBUG_LEFT[0] -= 1
            print("DETAIL নমুনা:", row["name"], "->", {k: v for k, v in d.items() if k != "extra"}, "extra:", d["extra"])
        if d.get("name") and clean(d["name"]) != clean(row["name"]):
            print("সতর্কতা: নাম মেলেনি", row["name"], "|", d["name"]); return
        for f in ("cadre_id", "bcs_batch", "join_date"):
            if d.get(f): row[f] = d[f]
        DSTAT["পেজ আনা"] += 1
        if d.get("bcs_batch") or row.get("bcs_batch"): DSTAT["ব্যাচ আছে"] += 1
        elif d.get("cadre_id") or row.get("cadre_id"):
            DSTAT["ক্যাডার আইডি আছে, ব্যাচ নেই"] += 1
            if NOBCS_LEFT[0] > 0:
                NOBCS_LEFT[0] -= 1; print("ব্যাচ পাওয়া যায়নি:", row["name"], row.get("_url"), "| পেজের লেবেল:", d.get("_labels"))
        for f in ("designation", "phone", "email", "name_en"):
            if not row[f] and d.get(f): row[f] = d[f]
        if d["extra"]: row["extra"] = {**(row["extra"] or {}), **d["extra"]}
        row["detail_at"] = NOW.isoformat()
    except Exception as e:
        print("দেখুন পেজ ব্যর্থ", row.get("_url"), str(e)[:100])

def key_of(name, desig, category="officer"):
    """কর্মকর্তার কী আগের মতোই; কর্মচারীর কী-তে '|staff' যোগ হয় যাতে একই নাম-পদবির কর্মকর্তার সঙ্গে না মেশে।"""
    return hashlib.sha1(clean(f"{name}|{desig or ''}" + ("|staff" if category == "staff" else "")).encode()).hexdigest()[:16]

def shrink(raw):
    """ছবি ছোট করে JPEG (কোয়ালিটি ~70) বানায়; সাধারণত ৫-১৫ কেবি হয়। ব্যর্থ হলে None।"""
    if Image is None: return None
    try:
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA"); bg = Image.new("RGB", im.size, "white"); bg.paste(im, mask=im.split()[-1]); im = bg
        else: im = im.convert("RGB")
        im.thumbnail((PHOTO_PX, PHOTO_PX))
        out = io.BytesIO(); im.save(out, "JPEG", quality=70, optimize=True, progressive=True)
        return out.getvalue()
    except Exception as e:
        print("ছবি কম্প্রেস ব্যর্থ", str(e)[:80]); return None

def upload_photo(office_id, key, url):
    try:
        r = get(url, timeout=40); r.raise_for_status()
        small = shrink(r.content)
        body, ctype = (small, "image/jpeg") if small else (r.content, r.headers.get("content-type", "image/jpeg"))
        path = f"{office_id}/{key}.{'jpg' if small else ('png' if 'png' in ctype else 'jpg')}"
        u = requests.post(f"{URL}/storage/v1/object/photos/{path}", data=body, timeout=60,
                          headers={**H, "Content-Type": ctype, "x-upsert": "true", "cache-control": "max-age=2592000"})
        u.raise_for_status(); return path
    except Exception as e:
        print("ছবি ব্যর্থ", url, e); return None

_HON = {"মোঃ", "মো", "মোহাঃ", "মোহাম্মদ", "মুহাম্মদ", "জনাব", "বেগম", "ড", "ডঃ", "md", "dr", "মোছাঃ", "মোসাঃ", "মোছা", "মোসা", "সৈয়দ"}
def name_tokens(n):
    t = {w for w in re.split(r"[\s.,:;()\-]+", (n or "").lower()) if len(w) >= 2 and w not in _HON}
    return {re.sub("[ীি]", "ি", re.sub("[ূু]", "ু", re.sub("[শষ]", "স", re.sub("ণ", "ন", w)))) for w in t}

def sync_rows(o, rows, category):
    """একটি অফিসের একটি তালিকা (কর্মকর্তা বা কর্মচারী) ডাটাবেসে মেলায়। change_log-এর নতুন সারির তালিকা ফেরত দেয়।"""
    old = {x["key"]: x for x in api("GET", f"officers?office_id=eq.{o['id']}&category=eq.{category}&select=*&limit=2000")}
    todo, log = [], []
    def bind(row, ex):
        row["_ex"] = ex; row["detail_at"] = ex.get("detail_at") if ex else None
        if ex:   # বিস্তারিত না আনলে আগের মান ধরে রাখা
            for f in ("cadre_id", "bcs_batch", "join_date"): row[f] = ex.get(f)
            row["extra"] = {**(ex.get("extra") or {}), **(row["extra"] or {})} or None
    for i, row in enumerate(rows, 1):
        row["pos"] = i; row["_k"] = key_of(row["name"], row["designation"], category); bind(row, old.get(row["_k"]))
    # একই পদে ঠিক একজন নতুন + ঠিক একজন বাদ পড়লে = সেই পদে ব্যক্তি/নাম বদলেছে: ৩ দিন দুজনকে না দেখিয়ে সঙ্গে সঙ্গে মেলানো
    seen0 = {r["_k"] for r in rows}
    new0 = [r for r in rows if r["_ex"] is None]
    gone0 = [x for k, x in old.items() if k not in seen0 and x["active"] and not x["locked"]]
    for r in new0:
        d = clean(r["designation"] or "")
        if not d: continue
        same_new = [n for n in new0 if clean(n["designation"] or "") == d]
        same_gone = [g for g in gone0 if clean(g.get("designation") or "") == d]
        if len(same_new) != 1 or len(same_gone) != 1: continue
        x = same_gone[0]
        if name_tokens(r["name"]) & name_tokens(x["name"]):          # একই ব্যক্তির নামের বানান/অংশ বদল → জায়গাতেই হালনাগাদ (আইডি, ছবি থাকে)
            api("PATCH", f"officers?id=eq.{x['id']}", json={"key": r["_k"]})
            old.pop(x["key"], None); x["key"] = r["_k"]; old[r["_k"]] = x; bind(r, x)
        else:                                                          # ভিন্ন ব্যক্তি এসেছেন → পুরোনোজন এই অফিস থেকে বাদ (ব্যক্তিগত আইডি/ছবি নতুনজনে যায় না)
            api("PATCH", f"officers?id=eq.{x['id']}", json={"active": False, "missed_runs": 3})
            old.pop(x["key"], None)
            log.append({"office_id": o["id"], "officer_key": x["key"], "action": "deactivate",
                        "detail": {"name": x["name"], "replaced_by": r["name"], **({"category": "staff"} if category == "staff" else {})}})
    for row in rows:
        ex = row["_ex"]
        stale = REFETCH or (not ex) or (not ex.get("detail_at")) or ex["detail_at"][:19] < WEEK_AGO or (category == "officer" and ex.get("cadre_id") and not ex.get("bcs_batch"))
        if row["_url"] and not (ex and ex["locked"]) and stale and (category == "officer" or STAFF_DETAIL): todo.append(row)
    if todo:
        with ThreadPoolExecutor(3) as tp: list(tp.map(fill_detail, todo))
    seen, upserts = set(), []
    for row in rows:
        k, ex = row["_k"], row["_ex"]; seen.add(k)
        if ex and ex["locked"]: continue
        changed = (not ex) or (not ex["active"]) or any(ex.get(f) != row[f] for f in FIELDS)
        moved = bool(ex) and ex.get("pos") != row["pos"]
        fetched = row in todo and row["detail_at"] != (ex or {}).get("detail_at")
        if not changed and not moved and not fetched and not (FULL_PHOTOS and row["photo_url"]): continue
        photo_path = ex["photo_path"] if ex else None
        if row["photo_url"] and (not ex or ex["photo_url"] != row["photo_url"] or not photo_path or FULL_PHOTOS):
            photo_path = upload_photo(o["id"], k, row["photo_url"]) or photo_path
        upserts.append({**{f: row[f] for f in FIELDS}, "detail_at": row["detail_at"],
                        "office_id": o["id"], "key": k, "photo_path": photo_path, "pos": row["pos"],
                        "category": category, "active": True, "missed_runs": 0})
        if changed:
            log.append({"office_id": o["id"], "officer_key": k, "action": "update" if ex else "add",
                        "detail": {**{f: row[f] for f in FIELDS}, **({"category": "staff"} if category == "staff" else {})}})
    upserts = list({u["key"]: u for u in upserts}.values())
    if upserts:
        api("POST", "officers?on_conflict=office_id,key", json=upserts,
            headers={"Prefer": "resolution=merge-duplicates"})
    # বাদ পড়া: টানা ৩ দিন না পেলে নিষ্ক্রিয়; অর্ধেকের বেশি একসাথে হারালে কিছুই করা হয় না
    gone = [x for k, x in old.items() if k not in seen and x["active"] and not x["locked"]]
    if len(gone) <= max(2, len(old) // 2):
        for x in gone:
            m = x["missed_runs"] + 1
            api("PATCH", f"officers?id=eq.{x['id']}", json={"missed_runs": m, "active": m < 3})
            if m >= 3: log.append({"office_id": o["id"], "officer_key": x["key"], "action": "deactivate",
                                   "detail": {"name": x["name"], **({"category": "staff"} if category == "staff" else {})}})
    return log

def parse_table(html, base):
    """কর্মচারী পেজের সারণি (নং | নাম | পদবি | শাখা | ইমেইল | মোবাইল | ছবি | কার্যকলাপ) থেকে সারি পড়ে।
    কলাম চেনা হয় শিরোনাম (th) দেখে, তাই ক্রম বদলালেও চলে।"""
    s = BeautifulSoup(html, "html.parser")
    out = []
    for tbl in s.find_all("table"):
        ths = [clean(c.get_text(" ")) for c in tbl.find_all("th")]
        idx = {}
        for i, t in enumerate(ths):
            if t == "নাম" or t.startswith("নাম (বাংলা") or t.startswith("নাম(বাংলা"): idx["name"] = i
            elif "ইংরেজি" in t: idx["name_en"] = i
            elif "পদবি" in t or "পদবী" in t: idx["designation"] = i
            elif "ইমেইল" in t or "ই-মেইল" in t: idx["email"] = i
            elif "মোবাইল" in t: idx["phone"] = i
            elif "ছবি" in t: idx["photo"] = i
            elif "কার্যকলাপ" in t or "বিস্তারিত" in t: idx["act"] = i
        if len(ths) < 3 or "name" not in idx or ("designation" not in idx and "phone" not in idx): continue   # কার্ড-কাঠামোর পেজ ধরা হবে না
        need = max(idx.values())
        for tr in tbl.find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) <= need: continue
            name = clean(tds[idx["name"]].get_text(" "))
            if not name: continue
            img = tds[idx["photo"]].find("img") if "photo" in idx else None
            row = blank(name, urljoin(base + "/", img["src"]) if img is not None and img.get("src") else None)
            for f in ("designation", "phone", "name_en"):
                if f in idx: row[f] = clean(tds[idx[f]].get_text(" ")) or None
            if "email" in idx: row["email"] = clean(tds[idx["email"]].get_text(" ")).replace(" ", "") or None
            if "act" in idx:
                a = tds[idx["act"]].find("a", href=True)
                if a: row["_url"] = urljoin(base + "/", a["href"])
            row["extra"] = None
            out.append(row)
    return out

def staff_rows(o, base, officer_rows):
    """কর্মচারীর পূর্ণ তালিকা (একাধিক পৃষ্ঠা হলে সব)। পেজ না থাকলে/ফাঁকা হলে খালি তালিকা — অফিস ব্যর্থ ধরা হয় না।
    কর্মকর্তার তালিকার হুবহু একই নাম-পদবি বাদ যায় (পেজ না থাকলে কর্মকর্তার তালিকায় ঘুরে এলে কর্মচারী হিসেবে ঢুকবে না)।"""
    rows, seen = [], set()
    try:
        for page in range(1, 31):
            r = get(base + STAFF_PATH.replace("{page}", str(page)), timeout=45)
            if not r.ok: break
            got = parse_table(r.text, base)
            new = []
            for x in got:
                sig = (x["name"], x["designation"], x["phone"])
                if sig not in seen: seen.add(sig); new.append(x)
            rows += new
            m = re.search(r"মোট\s*([০-৯0-9]+)\s*এন্ট্রি", r.text)
            total = int(re.sub(r"[০-৯]", lambda d: "০১২৩৪৫৬৭৮৯".index(d.group()).__str__(), m.group(1))) if m else None
            if not new or (total is not None and len(rows) >= total): break
    except Exception as e:
        print("কর্মচারী পেজ ব্যর্থ", o["name"], str(e)[:80])
    off = {key_of(x["name"], x["designation"]) for x in officer_rows}
    return [x for x in rows if key_of(x["name"], x["designation"]) not in off]

BLOCKED = threading.Event(); _fails = {"n": 0}; _lock = threading.Lock()
def is_conn_err(e): return isinstance(e, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)) or "timed out" in str(e) or "Max retries" in str(e)

def run_office(o):
    if BLOCKED.is_set(): return o["name"], False, "SKIPPED: সংযোগ আটকানো, পরে আবার চেষ্টা হবে"
    try:
        base = o["base_url"].rstrip("/")
        r = get(base + PATH, timeout=45)
        r.raise_for_status()
        rows = parse(r.text, base)
        if not rows: raise ValueError("কোনো কর্মকর্তা পাওয়া যায়নি (পেজ কাঠামো আলাদা হতে পারে)")
        log = sync_rows(o, rows, "officer")
        n_staff = 0
        if STAFF_ON:
            srows = staff_rows(o, base, rows)
            if srows:
                log += sync_rows(o, srows, "staff"); n_staff = len(srows)
        if log: api("POST", "change_log", json=log)
        api("PATCH", f"offices?id=eq.{o['id']}", json={"last_ok": "now()", "last_error": None})
        with _lock: _fails["n"] = 0
        return o["name"], True, len(rows) + n_staff
    except Exception as e:
        if is_conn_err(e):
            with _lock:
                _fails["n"] += 1
                if _fails["n"] >= 40: BLOCKED.set()      # টানা ৪০টি অফিসে সংযোগ হয়নি = সার্ভারের আইপি সাময়িক আটকানো; সময় নষ্ট না করে থামি
        try: api("PATCH", f"offices?id=eq.{o['id']}", json={"last_error": str(e)[:300]})
        except Exception: pass
        return o["name"], False, ("CONN: " if is_conn_err(e) else "") + str(e)[:120]

def sync_sites():
    with open(os.path.join(os.path.dirname(__file__), "sites.csv"), encoding="utf-8") as f:
        rows = [{k: (v or None) for k, v in r.items()} for r in csv.DictReader(f)]
    if rows: api("POST", "offices?on_conflict=base_url", json=rows,
                 headers={"Prefer": "resolution=merge-duplicates"})

# ---------- জেলা-উপজেলা অফিস আবিষ্কার ----------
# সরকারি পোর্টালের ঠিকানার ছাঁচ: জেলা  https://fisheries.<জেলা>.gov.bd
#                              উপজেলা https://fisheries.<উপজেলা>.<জেলা>.gov.bd
# জেলা-উপজেলার তালিকা ও পোর্টাল-নাম আসে খোলা ডেটাসেট (nuhil/bangladesh-geocode) থেকে।

def geo_table(name):
    r = requests.get(f"{GEO_URL}/{name}/{name}.json", timeout=60); r.raise_for_status()
    for t in r.json():
        if t.get("type") == "table": return t["data"]
    return []

def portal_slug(u):
    u = re.sub(r"^https?://", "", (u or "").strip().lower()).split("/")[0]
    u = re.sub(r"^www\.", "", u)
    return u[:-len(".gov.bd")] if u.endswith(".gov.bd") else ""

def load_geo():
    """[(স্তর, বিভাগ, জেলা, উপজেলা, পোর্টাল-নাম)] তালিকা।"""
    div = {x["id"]: x["bn_name"] for x in geo_table("divisions")}
    dis = {x["id"]: x for x in geo_table("districts")}
    out = []
    for d in dis.values():
        s = portal_slug(d.get("url"))
        if s and "." not in s: out.append(("জেলা", div.get(d["division_id"]), d["bn_name"], None, s))
    for u in geo_table("upazilas"):
        d = dis.get(u["district_id"]); s = portal_slug(u.get("url"))
        if d and s: out.append(("উপজেলা", div.get(d["division_id"]), d["bn_name"], u["bn_name"], s))
    return out

def site_exists(host):
    """সাইট সত্যিই ওই ঠিকানায় আছে কিনা (অন্য ঠিকানায় রিডাইরেক্ট হলে নেই ধরা হয়)।"""
    try:
        r = get(f"https://{host}/", timeout=20)
    except Exception:
        return False
    final = (urlparse(r.url).hostname or "").lower().removeprefix("www.")
    return r.status_code < 400 and final == host

def discover_offices():
    """তালিকায় নেই এমন জেলা-উপজেলা অফিসের সাইট খুঁজে offices টেবিলে যোগ করে। ব্যর্থ হলে বাকি কাজ থামে না।"""
    try:
        geo = load_geo()
        known = {(x["base_url"] or "").rstrip("/").lower()
                 for x in api("GET", "offices?select=base_url&limit=5000")}
        todo = [g for g in geo if f"https://fisheries.{g[4]}.gov.bd" not in known]
        def chk(g): return g, site_exists(f"fisheries.{g[4]}.gov.bd")
        with ThreadPoolExecutor(16) as tp: res = list(tp.map(chk, todo))
        rows, miss = [], []
        for (lvl, div, dist, upa, s), ok in res:
            if not ok:
                miss.append(f"{upa + ', ' if upa else ''}{dist}"); continue
            name = (f"জেলা মৎস্য কর্মকর্তার কার্যালয়, {dist}" if lvl == "জেলা"
                    else f"উপজেলা মৎস্য কর্মকর্তার কার্যালয়, {upa}, {dist}")
            rows.append({"name": name, "type": "জেলা-উপজেলা ও খামার দপ্তরসমূহ", "division": div, "district": dist,
                         "upazila": upa, "base_url": f"https://fisheries.{s}.gov.bd"})
        for i in range(0, len(rows), 200):
            api("POST", "offices?on_conflict=base_url", json=rows[i:i+200],
                headers={"Prefer": "resolution=merge-duplicates"})
        print(f"অফিস আবিষ্কার: নতুন যোগ {len(rows)}, সাইট পাওয়া যায়নি {len(miss)}, আগে থেকেই ছিল {len(geo)-len(todo)}")
        if miss: print("সাইট পাওয়া যায়নি (প্রথম ৪০):", " | ".join(miss[:40]))
    except Exception as e:
        print("অফিস আবিষ্কার ব্যর্থ (বিদ্যমান অফিস নিয়েই চলছে):", str(e)[:200])

# ---------- ঠিকানা ফাঁকা দপ্তরের ওয়েবসাইট খুঁজে বসানো ----------
DIV = {"ঢাকা": ["dhaka"], "চট্টগ্রাম": ["chittagong", "chattogram", "comilla"], "রাজশাহী": ["rajshahi"],
       "খুলনা": ["khulna"], "বরিশাল": ["barisal"], "সিলেট": ["sylhet"], "রংপুর": ["rangpur"], "ময়মনসিংহ": ["mymensingh"]}
def candidates(o):
    n, c = o["name"], (o.get("district") or "")
    if n.startswith("উপপরিচালকের কার্যালয়, মৎস্য,"):
        return [f"https://fisheries.{x}div.gov.bd" for x in DIV.get(c, [])]
    if "এফআইকিউসি" in n:
        sl = {"ঢাকা": ["dhaka"], "খুলনা": ["khulna"], "চট্টগ্রাম": ["chittagong", "chattogram", "ctg"]}.get(c, [])
        return [f"{sc}://fiqc{x}.fisheries.gov.bd" for x in sl for sc in ("https", "http")]
    return []

def resolve_urls():
    try:
        for o in api("GET", "offices?base_url=is.null&select=id,name,district&limit=500"):
            for u in candidates(o):
                try:
                    r = get(u + "/pages/officers", timeout=25)
                    if r.status_code < 400 and "কর্মকর্তা" in r.text:
                        api("PATCH", f"offices?id=eq.{o['id']}", json={"base_url": u}); print("ঠিকানা মিলেছে:", o["name"], u); break
                except Exception: pass
            else: print("ঠিকানা পাওয়া যায়নি:", o["name"])
    except Exception as e:
        print("ঠিকানা খোঁজা ব্যর্থ:", str(e)[:200])

# ---------- সদর দপ্তরের হোমপেজের মেনু থেকে সব দপ্তরের ঠিকানা সংগ্রহ ----------
MENU_URLS = ["https://fisheries.gov.bd/", "https://fisheries.portal.gov.bd/"]
def norm(t):
    t = re.sub(r"[\s,।.()\-\u200c\u200d]", "", t or "")
    return t.replace("ট্র", "ট্ট").replace("চট্টগ্রাম", "চট্টগ্রাম")
TOKENS = {   # ডাটাবেসের দপ্তর -> মেনুর লেখায় যেসব শব্দ থাকতে হবে
    "মৎস্য প্রশিক্ষণ একাডেমি, সাভার": ["প্রশিক্ষণ একাডেমি"],
    "মৎস্য ডিপ্লোমা ইনস্টিটিউট, চাঁদপুর": ["ডিপ্লোমা", "চাঁদপুর"],
    "মৎস্য ডিপ্লোমা ইনস্টিটিউট, সিরাজগঞ্জ": ["ডিপ্লোমা", "সিরাজগঞ্জ"],
    "মৎস্য ডিপ্লোমা ইনস্টিটিউট, গোপালগঞ্জ": ["ডিপ্লোমা", "গোপালগঞ্জ"],
    "মৎস্য ডিপ্লোমা ইনস্টিটিউট, কিশোরগঞ্জ": ["ডিপ্লোমা", "কিশোরগঞ্জ"],
    "মৎস্য প্রশিক্ষণ ইনস্টিটিউট, চাঁদপুর": ["প্রশিক্ষণ", "ইনস্টিটিউট", "চাঁদপুর"],
    "মৎস্য প্রশিক্ষণ কেন্দ্র, কোটচাঁদপুর, ঝিনাইদহ": ["কোটচাঁদপুর"],
    "মৎস্য প্রজনন ও প্রশিক্ষণ কেন্দ্র, রায়পুর, লক্ষ্মীপুর": ["রায়পুর"],
    "মৎস্য প্রশিক্ষণ ও সম্প্রসারণ কেন্দ্র, ফরিদপুর": ["সম্প্রসারণ", "ফরিদপুর"],
    "সামুদ্রিক মৎস্য দপ্তর, চট্টগ্রাম": ["সামুদ্রিক মৎস্য দপ্তর"],
    "সামুদ্রিক মৎস্য জরিপ ব্যবস্থাপনা ইউনিট, চট্টগ্রাম": ["জরিপ"],
}
for c in ["ঢাকা", "চট্টগ্রাম", "খুলনা"]:
    TOKENS[f"কোয়ালিটি অ্যাসুরেন্স ম্যানেজারের কার্যালয়, {c}"] = ["অ্যাসুরেন্স", c]
    TOKENS[f"ফিশ ইন্সপেকশন এন্ড কোয়ালিটি কন্ট্রোল (এফআইকিউসি), {c}"] = ["এফআইকিউসি", c]
for c in DIV: TOKENS[f"উপপরিচালকের কার্যালয়, মৎস্য, {c} বিভাগ"] = [c, "বিভাগ"]

def menu_links():
    out = {}
    for mu in MENU_URLS:
        try:
            r = get(mu, timeout=40); soup = BeautifulSoup(r.text, "html.parser")
            for a in soup.find_all("a", href=True):
                t = clean(a.get_text(" ")); h = urljoin(mu, a["href"])
                u = urlparse(h)
                if t and u.hostname and u.hostname.endswith(".gov.bd") and u.hostname not in ("fisheries.gov.bd", "www.fisheries.gov.bd", "fisheries.portal.gov.bd"):
                    out.setdefault(t, f"{u.scheme}://{u.hostname}")
        except Exception as e:
            print("মেনু পড়া ব্যর্থ", mu, str(e)[:100])
    return out

def resolve_from_menu():
    try:
        links = menu_links(); print("মেনু থেকে পাওয়া লিংক:", len(links))
        nl = [(norm(t), u, t) for t, u in links.items()]
        for o in api("GET", "offices?base_url=is.null&select=id,name&limit=500"):
            tok = [norm(x) for x in TOKENS.get(o["name"], [])]
            hit = [(u, t) for n, u, t in nl if tok and all(x in n for x in tok)]
            if hit:
                api("PATCH", f"offices?id=eq.{o['id']}", json={"base_url": hit[0][0]}); print("মেনু থেকে মিলেছে:", o["name"], hit[0][0], "<-", hit[0][1])
        # খামার: মেনুর যেসব লিংকের লেখায় 'খামার' বা 'হ্যাচারি' আছে
        known = {(x["base_url"] or "").rstrip("/").lower() for x in api("GET", "offices?select=base_url&limit=5000")}
        farms = [{"name": t, "type": "মৎস্য খামার সমূহ", "district": (t.split(",")[-1].strip() if "," in t else None), "base_url": u}
                 for t, u in links.items() if ("খামার" in t or "হ্যাচারি" in t) and u.lower() not in known]
        for i in range(0, len(farms), 200):
            api("POST", "offices?on_conflict=base_url", json=farms[i:i+200], headers={"Prefer": "resolution=merge-duplicates"})
        print("খামার যোগ:", len(farms))
    except Exception as e:
        print("মেনু থেকে ঠিকানা সংগ্রহ ব্যর্থ:", str(e)[:200])

def _list_photos(prefix=""):
    """photos bucket-এর সব ফাইল (সাবফোল্ডারসহ) ফেরত দেয়: [(পথ, তৈরি/আপডেটের সময়)]"""
    out, off = [], 0
    while True:
        r = requests.post(f"{URL}/storage/v1/object/list/photos", timeout=60,
                          headers={**H, "Content-Type": "application/json"},
                          json={"prefix": prefix, "limit": 1000, "offset": off,
                                "sortBy": {"column": "name", "order": "asc"}})
        r.raise_for_status(); items = r.json()
        for it in items:
            if it.get("id") is None:      # ফোল্ডার
                out += _list_photos(f"{prefix}{it['name']}/")
            else:
                out.append((f"{prefix}{it['name']}", it.get("updated_at") or it.get("created_at") or "", int((it.get("metadata") or {}).get("size") or 0)))
        if len(items) < 1000: return out
        off += 1000

BIG_PHOTO = int(os.environ.get("BIG_PHOTO_BYTES", "30000"))   # এর চেয়ে বড় ছবি ছোট করা হবে (বাইট)

def reshrink(path):
    """bucket-এর বড় ছবি নামিয়ে ছোট করে একই পথে আবার তোলে (ব্যান্ডউইথ কমাতে)। ফেরত দেয় কত বাইট বাঁচল।"""
    try:
        r = requests.get(f"{URL}/storage/v1/object/public/photos/{quote(path)}", timeout=60); r.raise_for_status()
        small = shrink(r.content)
        if not small or len(small) >= len(r.content): return 0
        u = requests.post(f"{URL}/storage/v1/object/photos/{quote(path)}", data=small, timeout=60,
                          headers={**H, "Content-Type": "image/jpeg", "x-upsert": "true", "cache-control": "max-age=2592000"})
        u.raise_for_status(); return len(r.content) - len(small)
    except Exception as e:
        print("ছবি ছোট করা ব্যর্থ", path, str(e)[:80]); return 0

def shrink_big_photos(files, used):
    big = [p for p, _, sz in files if p in used and sz > BIG_PHOTO][:int(os.environ.get("RESHRINK_MAX", "700"))]
    if not big: return
    with ThreadPoolExecutor(4) as ex: saved = sum(ex.map(reshrink, big))
    print(f"বড় ছবি ছোট করা: {len(big)}টি, প্রায় {saved // 1024} KB সাশ্রয়")

def cleanup_photos():
    """কোনো কর্মকর্তার সঙ্গে যুক্ত নয় এমন (ডুপ্লিকেট/পুরোনো) ছবি bucket থেকে মুছে ফেলে।
    নিরাপত্তা: ২ ঘণ্টার কম পুরোনো ফাইল ছোঁয়া হয় না; কর্মকর্তার তালিকা আনতে ব্যর্থ হলে বা ৮০%-এর বেশি মুছতে হলে কিছুই করা হয় না।"""
    if os.environ.get("CLEANUP_PHOTOS", "1") == "0": return
    try:
        used, off = set(), 0
        while True:   # সক্রিয়-নিষ্ক্রিয় সব কর্মকর্তার ব্যবহৃত ছবি
            rows = api("GET", f"officers?select=photo_path&photo_path=not.is.null&order=id&limit=1000&offset={off}")
            used.update(r["photo_path"] for r in rows)
            if len(rows) < 1000: break
            off += 1000
        files = _list_photos()
        if not used or not files: print("ছবি পরিষ্কার: তালিকা খালি, বাদ"); return
        limit = (NOW - datetime.timedelta(hours=2)).isoformat()[:19]
        extra = [p for p, t, _ in files if p not in used and (t[:19] < limit if t else False)]
        if len(extra) > 0.8 * len(files): print(f"ছবি পরিষ্কার: {len(extra)}/{len(files)} মুছতে হচ্ছে — অস্বাভাবিক, বাদ"); return
        done = 0
        for i in range(0, len(extra), 100):
            r = requests.delete(f"{URL}/storage/v1/object/photos", timeout=120,
                                headers={**H, "Content-Type": "application/json"}, json={"prefixes": extra[i:i+100]})
            if r.ok: done += len(extra[i:i+100])
            else: print("ছবি মোছা ব্যর্থ", r.status_code, r.text[:200])
        print(f"ছবি পরিষ্কার: bucket-এ {len(files)}, ব্যবহৃত {len(used)}, অপ্রয়োজনীয় মোছা হলো {done}")
        shrink_big_photos(files, used)
    except Exception as e:
        print("ছবি পরিষ্কার ব্যর্থ:", str(e)[:200])

def scrape_all(offices, threads):
    with ThreadPoolExecutor(threads) as ex: return list(ex.map(run_office, offices))

if __name__ == "__main__":
    sync_sites()
    if DISCOVER: discover_offices()
    resolve_from_menu()
    resolve_urls()
    offices = api("GET", "offices?active=eq.true&base_url=not.is.null&select=id,name,base_url,last_ok,last_error&limit=5000")
    if os.environ.get("STALE_ONLY") == "1":   # দ্বিতীয় (হালকা) রান: শুধু যাদের তথ্য ১২ ঘণ্টার বেশি পুরোনো বা সর্বশেষ চেষ্টা ব্যর্থ
        cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=12)).isoformat()[:19]
        offices = [o for o in offices if o.get("last_error") or not o.get("last_ok") or o["last_ok"][:19] < cut]
        print(f"শুধু পুরোনো/ব্যর্থ অফিস: {len(offices)}টি")
    res = scrape_all(offices, 8)
    failed = [o for o, r in zip(offices, res) if not r[1] and (r[2].startswith(("CONN:", "SKIPPED")))]
    wait = int(os.environ.get("RETRY_WAIT", "600"))
    for n in (1, 2):                              # সংযোগ-ব্যর্থ অফিসগুলো কিছুক্ষণ পর আবার চেষ্টা (সর্বোচ্চ ২ বার)
        if not failed or wait <= 0: break
        print(f"সংযোগ ব্যর্থ {len(failed)}টি — {wait * n // 60} মিনিট পর আবার চেষ্টা (চেষ্টা {n})")
        time.sleep(wait * n); BLOCKED.clear(); _fails["n"] = 0
        again = scrape_all(failed, 4)
        for o, r in zip(failed, again):
            res[offices.index(o)] = r
        failed = [o for o, r in zip(failed, again) if not r[1] and r[2].startswith(("CONN:", "SKIPPED"))]
    bad = [r for r in res if not r[1]]
    print(f"মোট {len(res)}, সফল {len(res)-len(bad)}, ব্যর্থ {len(bad)}")
    for n, _, e in bad[:50]: print("ব্যর্থ:", n, "-", e)
    cleanup_photos()
    if UNKNOWN_LABELS: print("'দেখুন' পেজের অচেনা লেবেল (শীর্ষ ৪০):", UNKNOWN_LABELS.most_common(40))
    if DSTAT: print("'দেখুন' পেজের হিসাব:", dict(DSTAT))
    if BADBATCH: print("অবাস্তব বিসিএস ব্যাচ (বাদ দেওয়া হয়েছে):", dict(BADBATCH))
