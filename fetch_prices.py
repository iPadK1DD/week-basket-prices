#!/usr/bin/env python3
"""
Week Basket - real Israeli supermarket prices + deals (price transparency law).

Runs with plain Python 3.9+ (no pip installs).
    python fetch_prices.py

What it does:
  1. Downloads today's PriceFull + PromoFull file of ONE branch per chain.
  2. Keeps ~300-500 common products (found by Hebrew keywords, same barcode in all chains).
  3. Writes prices.json (today) and changes.json (today vs yesterday).
  4. Saves a copy in history/prices-YYYY-MM-DD.json so tomorrow can compare.

Why one branch per chain: prices can differ a little between branches.
We use one big, normal branch so the comparison is fair and stable.
"""
import gzip
import http.cookiejar
import io
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime
from html import unescape
from pathlib import Path

HERE = Path(__file__).parent
HISTORY = HERE / "history"
UA = {"User-Agent": "Mozilla/5.0 (WeekBasket price reader)"}

# Hebrew keyword -> English category.  Edit this list to change which products we keep.
KEYWORDS = {
    "ביצים": "eggs", "חלב": "milk", "גבינה לבנה": "cottage/white cheese", "קוטג": "cottage cheese",
    "יוגורט": "yogurt", "שמנת": "cream", "חמאה": "butter", "גבינה צהובה": "yellow cheese",
    "לחם": "bread", "פיתה": "pita", "חלה": "challah", "אורז": "rice", "פסטה": "pasta",
    "ספגטי": "spaghetti", "קמח": "flour", "סוכר": "sugar", "מלח": "salt", "שמן זית": "olive oil",
    "שמן קנולה": "canola oil", "עגבניות": "tomatoes", "מלפפון": "cucumber", "בצל": "onion",
    "תפוחי אדמה": "potatoes", "גזר": "carrots", "פלפל": "pepper", "חסה": "lettuce",
    "בננה": "banana", "תפוח": "apple", "תפוז": "orange", "לימון": "lemon", "אבוקדו": "avocado",
    "עוף": "chicken", "חזה עוף": "chicken breast", "שניצל": "schnitzel", "בקר טחון": "ground beef",
    "דג": "fish", "סלמון": "salmon", "טונה": "tuna", "חומוס": "hummus", "טחינה": "tahini",
    "קורנפלקס": "cornflakes", "שוקולד": "chocolate", "במבה": "bamba", "ביסלי": "bisli",
    "קפה": "coffee", "תה": "tea", "מים מינרליים": "water", "קולה": "cola", "מיץ": "juice",
    "עדשים": "lentils", "שימורי תירס": "canned corn", "רסק עגבניות": "tomato paste",
    "קטשופ": "ketchup", "מיונז": "mayonnaise", "נקניקיות": "hot dogs", "שקדים": "almonds",
    "אבקת כביסה": "laundry powder", "נייר טואלט": "toilet paper", "שמפו": "shampoo",
}
PER_KEYWORD = 8          # max products per keyword (so we get ~300-450 total)
MIN_NAME_LEN = 4


# ---------- small helpers ----------
def opener():
    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))


def get(op, url, data=None, tries=2, timeout=25):
    # Fast-fail: 25 seconds, 2 tries. A dead site must not freeze the whole run.
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=UA)
            return op.open(req, timeout=timeout).read()
        except Exception as e:  # network hiccup: try again
            last = e
    raise RuntimeError(f"download failed: {url[:80]} ({last})")


def unpack(blob):
    """Files come as .gz, .zip or plain xml. Return xml bytes."""
    if blob[:2] == b"\x1f\x8b":
        return gzip.decompress(blob)
    if blob[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(blob))
        return z.read(z.namelist()[0])
    return blob


def txt(el, *names):
    for n in names:
        found = el.find(n)
        if found is not None and found.text and found.text.strip():
            return found.text.strip()
    return ""


def num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_items(xml):
    root = ET.fromstring(xml)
    out = {}
    for it in root.iter("Item"):
        code = txt(it, "ItemCode")
        name = txt(it, "ItemName", "ItemNm")
        price = num(txt(it, "ItemPrice"))
        if not code or not name or price is None or price <= 0:
            continue
        out[code] = {
            "name": name,
            "price": price,
            "unit_price": num(txt(it, "UnitOfMeasurePrice")),
            "unit": txt(it, "UnitOfMeasure", "UnitQty"),
            "brand": txt(it, "ManufacturerName", "ManufacturerItemDescription"),
        }
    return out


def parse_promos(xml, base_prices):
    """Return {barcode: best deal}. A deal = text + promo price (+ min quantity)."""
    root = ET.fromstring(xml)
    today = date.today()
    deals = {}

    def d_of(s):
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d").date()
        except ValueError:
            return None

    for p in root.iter("Promotion"):
        end = d_of(txt(p, "PromotionEndDateTime", "PromotionEndDate"))
        start = d_of(txt(p, "PromotionStartDateTime", "PromotionStartDate"))
        if (end and end < today) or (start and start > today):
            continue  # finished or not started
        desc = txt(p, "PromotionDescription")
        club = txt(p, "ClubID")
        club_only = bool(club) and not club.startswith("0")
        for it in list(p.iter("PromotionItem")) + list(p.iter("Item")):
            code = txt(it, "ItemCode")
            price = num(txt(it, "DiscountedPrice"))
            minq = num(txt(it, "MinQty")) or 1
            if not code:
                continue
            if not price:  # 0 or missing = gift / coupon, not a real shelf price
                price = num(txt(p, "DiscountedPrice"))
                minq = num(txt(p, "MinQty")) or minq
            if not price or price / minq >= (base_prices.get(code) or 1e9) - 0.005:
                continue  # not cheaper than the shelf price = fake deal (e.g. free-gift offers)
            # "buy 3 for 12" -> DiscountedPrice is the price for the whole bundle
            deal = {"text": desc, "promo_price": price, "min_qty": minq, "club_only": club_only}
            old = deals.get(code)
            if old is None or price / minq < old["promo_price"] / old["min_qty"]:
                deals[code] = deal
    return deals


# ---------- chains ----------
def shufersal():
    """prices.shufersal.co.il: open website, files hang on a blob store."""
    op = opener()
    base = "https://prices.shufersal.co.il/FileObject/UpdateCategory"
    pat = r'href="(https://[^"]+?/((?:Price|Promo)Full\d+-(\d+-\d+)-(\d{8})-\d+)\.gz[^"]*)"'

    def listing(cat, store=0, sort="Time", page=1):
        html = get(op, f"{base}?catID={cat}&storeId={store}&sort={sort}&sortdir=DESC&page={page}").decode("utf-8", "replace")
        return [(unescape(u), name, st, dt) for u, name, st, dt in re.findall(pat, html)]

    def size_of(url):  # file size without downloading it
        try:
            req = urllib.request.Request(url, method="HEAD", headers=UA)
            return int(urllib.request.urlopen(req, timeout=25).headers.get("Content-Length", 0))
        except Exception:
            return 0

    full = [f for pg in (1, 2, 3) for f in listing(2, page=pg)]   # newest files first
    if not full:
        raise RuntimeError("Shufersal: no PriceFull files found")
    newest = max(f[3] for f in full)
    todays = [f for f in full if f[3] == newest]
    # a big branch has the widest range of products -> compare sizes, pick the biggest
    url, name, store, _ = max(todays, key=lambda f: size_of(f[0]))
    items = parse_items(unpack(get(op, url)))
    deals = {}
    promo = listing(4, store.split("-")[1], "Time")   # 4 = PromoFull for the same store
    if promo:
        deals = parse_promos(unpack(get(op, promo[0][0])), {c: i["price"] for c, i in items.items()})
    return {"chain": "shufersal", "chain_he": "שופרסל", "branch": f"store {store}", "file": name,
            "items": items, "deals": deals}


def cerberus(user, chain_id, chain_he, password=""):
    """url.publishedprices.co.il: public login (username = chain name, empty password)."""
    op = opener()
    root = "https://url.publishedprices.co.il"
    page = get(op, root + "/login").decode("utf-8", "replace")
    token = re.search(r'name="csrftoken" content="([^"]+)"', page).group(1)
    get(op, root + "/login/user", urllib.parse.urlencode(
        {"username": user, "password": password, "csrftoken": token, "r": ""}).encode())
    page = get(op, root + "/file").decode("utf-8", "replace")
    token = re.search(r'name="csrftoken" content="([^"]+)"', page).group(1)
    body = urllib.parse.urlencode({"sEcho": 1, "iDisplayStart": 0, "iDisplayLength": 100000,
                                   "cd": "", "csrftoken": token}).encode()
    files = json.loads(get(op, root + "/file/json/dir", body))["aaData"]
    full = sorted((f for f in files if f["fname"].startswith("PriceFull")), key=lambda f: -f["size"])
    promos = {f["fname"].split("-")[1]: f for f in files if f["fname"].startswith("PromoFull")}
    if not full:
        raise RuntimeError(f"{user}: no PriceFull files (login may have failed)")
    pick = next((f for f in full if f["fname"].split("-")[1] in promos), full[0])
    store = pick["fname"].split("-")[1]
    items = parse_items(unpack(get(op, f"{root}/file/d/{urllib.parse.quote(pick['fname'])}")))
    deals = {}
    if store in promos:
        deals = parse_promos(unpack(get(op, f"{root}/file/d/{urllib.parse.quote(promos[store]['fname'])}")),
                             {c: i["price"] for c, i in items.items()})
    return {"chain": user.lower(), "chain_he": chain_he, "branch": f"store {store}", "file": pick["fname"],
            "items": items, "deals": deals}


def laib(chain, edi, chain_he):
    """laibcatalog.co.il: open JSON site used by Victory (and a few other chains)."""
    op = opener()
    root = "https://laibcatalog.co.il/webapi"
    files = json.loads(get(op, f"{root}/api/getfiles?edi={edi}"))

    def size_of(f):
        try:
            n, u = f["fileSize"].split()
            return float(n) * {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}[u.upper()]
        except Exception:
            return 0

    full = [f for f in files if f.get("fileType") == "pricefull"]
    if not full:
        raise RuntimeError(f"{chain}: no PriceFull files")
    newest = max(f["fileDate"][:10] for f in full)
    full = [f for f in full if f["fileDate"][:10] == newest]
    promos = {f["branchNumber"]: f for f in files if f.get("fileType") == "promofull"}
    # biggest branch that also has a PromoFull file
    pick = max(full, key=lambda f: (f["branchNumber"] in promos, size_of(f)))
    items = parse_items(unpack(get(op, f"{root}/{edi}/{pick['fileName']}")))
    deals = {}
    pr = promos.get(pick["branchNumber"])
    if pr:
        deals = parse_promos(unpack(get(op, f"{root}/{edi}/{pr['fileName']}")),
                             {c: i["price"] for c, i in items.items()})
    return {"chain": chain, "chain_he": chain_he, "branch": f"store {pick['branchNumber']}",
            "file": pick["fileName"], "items": items, "deals": deals}


CHAINS = [
    ("shufersal", shufersal),
    ("victory", lambda: laib("victory", "7290696200003", "ויקטורי")),
    ("ramilevi", lambda: cerberus("RamiLevi", "7290058140886", "רמי לוי")),
    # More chains = add a line, e.g.:
    # ("victory", lambda: cerberus("victory", "", "ויקטורי")),
    # ("yohananof", lambda: cerberus("yohananof", "", "יוחננוף")),
]


# ---------- build outputs ----------
def real_barcode(code):
    return code.isdigit() and len(code) in (8, 12, 13)


def build(results):
    names = [r["chain"] for r in results]
    # barcodes sold in ALL chains we managed to read
    common = set.intersection(*[{c for c in r["items"] if real_barcode(c)} for r in results])
    products, used = [], set()
    for kw, en in KEYWORDS.items():
        cands = []
        for code in common:
            if code in used:
                continue
            nm = results[0]["items"][code]["name"]
            if re.match(re.escape(kw) + r"(?!\w)", nm) and len(nm) >= MIN_NAME_LEN:   # starts-with avoids "egg noodles" for eggs
                cands.append(code)
        # prefer items that have a deal in some chain, then cheaper names (stable order)
        cands.sort(key=lambda c: (-sum(c in r["deals"] for r in results), results[0]["items"][c]["name"]))
        for code in cands[:PER_KEYWORD]:
            used.add(code)
            prices = {}
            for r in results:
                it, d = r["items"][code], r["deals"].get(code)
                prices[r["chain"]] = {
                    "price": round(it["price"], 2),
                    "name": it["name"],
                    "deal": ({"text": d["text"], "promo_price": d["promo_price"], "min_qty": d["min_qty"], "club_only": d["club_only"]} if d else None),
                }
            products.append({"barcode": code, "name_he": results[0]["items"][code]["name"],
                             "category": en, "prices": prices})
    return {
        "date": date.today().isoformat(),
        "generated": datetime.now().isoformat(timespec="seconds"),
        "chains": [{"id": r["chain"], "name_he": r["chain_he"], "branch": r["branch"], "file": r["file"]} for r in results],
        "note": "Prices from one branch per chain (price transparency files). Branch prices can differ; always check at the shelf.",
        "count": len(products),
        "products": products,
    }


def effective(p):
    """Price a shopper pays for ONE item (uses a deal only when it needs 1 item)."""
    if p["deal"] and p["deal"]["promo_price"] and p["deal"]["min_qty"] <= 1:
        return min(p["price"], p["deal"]["promo_price"])
    return p["price"]


def diff(today, yesterday):
    out = {"date": today["date"], "compared_to": yesterday["date"] if yesterday else None, "changes": []}
    if not yesterday:
        out["note"] = "First run: nothing to compare yet. Changes appear tomorrow."
        return out
    old = {p["barcode"]: p for p in yesterday["products"]}
    for p in today["products"]:
        o = old.get(p["barcode"])
        if not o:
            continue
        for chain, now in p["prices"].items():
            before = o["prices"].get(chain)
            if not before:
                continue
            a, b = effective(before), effective(now)
            if abs(a - b) >= 0.01:
                out["changes"].append({
                    "barcode": p["barcode"], "name_he": p["name_he"], "category": p["category"], "chain": chain,
                    "was": round(a, 2), "now": round(b, 2), "diff": round(b - a, 2),
                    "kind": "cheaper" if b < a else "pricier",
                    "alert": f"{p['category']} ₪{abs(b - a):.2f} {'cheaper' if b < a else 'more expensive'} than yesterday at {chain}",
                })
    out["changes"].sort(key=lambda c: c["diff"])
    return out


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    results, failed = [], []
    for name, fn in CHAINS:
        try:
            r = fn()
            print(f"OK   {name}: {len(r['items'])} items, {len(r['deals'])} deals ({r['file']})")
            results.append(r)
        except Exception as e:
            print(f"FAIL {name}: {e}", file=sys.stderr)
            failed.append({"id": name, "error": str(e)[:200]})
    if len(results) < 1:
        sys.exit("No chain worked. Stopping (old files stay).")

    today = build(results)
    today["chains_failed"] = failed   # chains we could not read today
    HISTORY.mkdir(exist_ok=True)
    prev = sorted(p for p in HISTORY.glob("prices-*.json") if p.stem != f"prices-{today['date']}")
    yesterday = json.loads(prev[-1].read_text(encoding="utf-8")) if prev else None
    # Keep old data for a failed chain (marked stale) so the app still shows something.
    if yesterday and failed:
        by_code = {p["barcode"]: p for p in today["products"]}
        for f in failed:
            old_chain = next((c for c in yesterday["chains"] if c["id"] == f["id"]), None)
            if not old_chain:
                continue
            today["chains"].append({**old_chain, "stale": True, "stale_since": yesterday["date"]})
            for op_ in yesterday["products"]:
                cur, was = by_code.get(op_["barcode"]), op_["prices"].get(f["id"])
                if cur and was:
                    cur["prices"][f["id"]] = {**was, "stale": True}

    (HERE / "prices.json").write_text(json.dumps(today, ensure_ascii=False, indent=1), encoding="utf-8")
    (HISTORY / f"prices-{today['date']}.json").write_text(json.dumps(today, ensure_ascii=False), encoding="utf-8")
    ch = diff(today, yesterday)
    (HERE / "changes.json").write_text(json.dumps(ch, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nSaved {today['count']} products -> prices.json; {len(ch['changes'])} changes -> changes.json")

    # sample print
    ids = [c["id"] for c in today["chains"]]
    print("\nSAMPLE (price, * = deal):")
    shown = 0
    for p in today["products"]:
        if any(p["prices"].get(c, {}).get("deal") for c in ids) and shown < 10:
            cells = []
            for c in ids:
                x = p["prices"].get(c)
                if not x:
                    continue
                d = x["deal"]
                cells.append(f"{c}: {x['price']:.2f}" + (f" *{d['text'][:30]} {d['promo_price']}" if d else ""))
            print(f"  {p['category']:<14} {p['name_he'][:28]:<28} | " + " | ".join(cells))
            shown += 1


if __name__ == "__main__":
    main()
