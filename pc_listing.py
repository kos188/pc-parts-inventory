"""Read a part's specs from text copied off a store listing (Amazon, Newegg, eBay, ...).

The app never fetches the page itself: stores like Amazon block automated requests and forbid scraping.
Instead you copy the listing in your own browser and paste it:
  - Ctrl+A, Ctrl+C on the whole page (the spec tables are found among everything else), or
  - just the title and the spec table, or
  - the "Copy Specs" bookmark (COPY_SPECS_BOOKMARKLET), which copies only the title, spec tables and the
    page's structured product data as "Label: value" lines.

parse_listing(text, url) returns a part in the same shape as a scanned part (see pc_scan), so it goes through
the same review window. Specs that don't match a field come back unticked in "other": [label, value, False].
"""

import re

import pc_scan

# Label on the listing (lower case, no colon) -> what it fills in.
LABELS = {}
for target, names in {
    "name": ["title", "product title", "product name", "item name", "name"],
    "manufacturer": ["brand", "brand name", "manufacturer", "make"],
    "model": ["item model number", "model number", "mpn", "manufacturer part number", "part number", "model",
              "mfr part number", "manufacturer part #", "mfr. part #", "part #", "mfr model #", "model #"],
    "capacity": ["computer memory size", "ram size", "memory size", "memory capacity", "capacity", "total capacity",
                 "hard disk size", "digital storage capacity", "memory storage capacity", "storage capacity",
                 "hard drive size", "ssd capacity", "flash memory size"],
    "vram": ["graphics card ram size", "graphics ram size", "graphics card ram", "video memory", "vram",
             "gpu memory size", "graphics memory size", "memory size (gpu)", "effective memory"],
    "ram_type": ["ram memory technology", "computer memory type", "memory type", "ram type", "memory technology",
                 "type (memory)", "ram memory type"],
    "speed": ["memory speed", "speed", "memory clock speed", "ram speed", "data rate"],
    "socket": ["cpu socket", "socket", "processor socket", "socket type", "cpu socket type"],
    "cores": ["number of cores", "cpu cores", "core count", "# of cpu cores", "# of cores", "cores",
              "processor count", "number of cpu cores"],
    "threads": ["number of threads", "# of threads", "thread count", "threads"],
    "base_clock": ["processor speed", "cpu speed", "base clock", "base clock speed", "base frequency",
                   "cpu base clock", "clock speed", "processor base frequency", "operating frequency"],
    "boost_clock": ["max boost clock", "boost clock", "max turbo frequency", "boost clock speed",
                    "max boost clock speed", "turbo clock speed", "max turbo speed"],
    "chipset": ["graphics coprocessor", "gpu", "chipset", "gpu chipset", "graphics processor", "chipset model",
                "graphics chipset"],
    "wattage": ["wattage", "output wattage", "maximum power", "max power", "power supply wattage",
                "maximum power output", "output power"],
    "form_factor": ["form factor", "motherboard form factor", "hard disk form factor", "memory form factor",
                    "case type", "psu form factor"],
    "interface": ["hard disk interface", "interface", "hardware interface", "drive interface", "storage interface"],
    "drive": ["hard disk description", "hard drive type", "drive type", "storage type", "hard disk type",
              "ssd type"],
    "cooler": ["cooling method", "cooler type", "cooling type"],
    "price": ["price", "list price", "sale price", "our price"],
}.items():
    for n in names:
        LABELS[n] = target

# Rows that are about the listing or the seller, not the part.
JUNK_LABEL = re.compile(r"review|rank|rating|return|ships from|sold by|deliver|coupon|question|feedback|seller|"
                        r"shipping|subscribe|add to|gift|payment|protection plan|quantity|in stock|ask|answers|"
                        r"customer|frequently|sponsored|discount|save|offer|cart|^page|^sign|^account|^hello", re.I)

# (category, pattern), checked in this order against the title.
CATEGORY_HINTS = [
    ("CPU Cooler", r"cpu cooler|\baio\b|liquid cooler|water cooler|heatsink|tower cooler|air cooler|radiator"),
    ("Motherboard", r"motherboard|mainboard"),
    ("GPU", r"graphics card|video card|geforce|radeon rx|\brtx ?\d{4}|\bgtx ?\d{3,4}|\barc [ab]\d{3}"),
    ("Case Fan", r"case fans?\b|\bpwm fans?\b|\bfans? \d+ ?mm|\d+ ?mm (pwm |argb |rgb )?fans?\b"),
    ("RAM", r"\bddr[345]\b|desktop memory|laptop memory|computer memory|memory kit|\bram\b|\b(so-?)?dimm\b"),
    ("Storage", r"\bssd\b|\bnvme\b|hard drive|\bhdd\b|solid state|hard disk"),
    ("PSU", r"power supply|\bpsu\b|80 ?\+|80 plus"),
    ("CPU", r"processor|\bcpu\b|\bryzen\b|core i[3579]|core ultra|\bxeon\b|threadripper"),
    ("Case", r"\bcase\b|chassis|mid[- ]tower|full[- ]tower|\bmicro[- ]?atx tower"),
    ("Monitor", r"monitor|\bdisplay\b"),
    ("Cable/Adapter", r"cable|adapter|riser|extension"),
    ("Peripheral", r"keyboard|mouse|headset|webcam|controller|speaker|microphone"),
]

FORM_FACTORS = {  # category -> (field key, [(pattern, option)])
    "RAM": ("ram_module", [(r"so-?dimm", "SODIMM"), (r"camm", "CAMM2"), (r"\bdimm|\bdesktop", "DIMM")]),
    "Storage": ("storage_form_factor", [(r"m\.2.*2230|\b2230\b", "M.2 2230"), (r"m\.2.*2242|\b2242\b", "M.2 2242"),
                                        (r"m\.2|\b2280\b", "M.2 2280"), (r'2\.5', '2.5"'), (r'3\.5', '3.5"'),
                                        (r"\bu\.2\b", "U.2"), (r"msata", "mSATA")]),
    "Motherboard": ("board_form_factor", [(r"e-?atx|extended atx", "E-ATX"), (r"micro[- ]?atx|\bm-?atx", "Micro-ATX"),
                                          (r"mini[- ]?itx", "Mini-ITX"), (r"mini[- ]?dtx", "Mini-DTX"), (r"\batx", "ATX")]),
    "Case": ("board_form_factor", [(r"e-?atx|extended atx|full[- ]tower", "E-ATX"), (r"mini[- ]?itx", "Mini-ITX"),
                                   (r"micro[- ]?atx|\bm-?atx", "Micro-ATX"), (r"\batx|mid[- ]tower", "ATX")]),
    "PSU": ("psu_form_factor", [(r"sfx-?l", "SFX-L"), (r"\bsfx", "SFX"), (r"\btfx", "TFX"), (r"flex", "Flex ATX"),
                                (r"\batx", "ATX")]),
}

# Characters Amazon puts around values (left-to-right marks and friends).
_MARKS = re.compile(r"[​-‏‪-‮⁠﻿]")


def _tidy(text):
    return re.sub(r"[ \t]+", " ", _MARKS.sub("", str(text or "")).replace("\xa0", " ")).strip(" :\t-|•·")


def _label_key(label):
    return re.sub(r"\s+", " ", _tidy(label).lower()).strip(" :.")


def find_pairs(text):
    """Every 'label → value' row in pasted text: tab-separated table rows, 'Label: value' lines, and a known
    label on its own line followed by its value (how some browsers copy Amazon's spec tables)."""
    lines = [_MARKS.sub("", line.replace("\xa0", " ")).rstrip() for line in str(text or "").splitlines()]
    pairs, i = [], 0
    while i < len(lines):
        raw = lines[i]
        line = raw.strip()
        i += 1
        if not line:
            continue
        label = value = None
        cells = [c.strip() for c in raw.split("\t") if c.strip()]
        if len(cells) == 2:
            label, value = cells
        elif len(cells) == 1 and re.match(r"^[^:]{1,45}\s*:\s*\S", line):
            label, value = line.split(":", 1)
        elif len(cells) == 1 and _label_key(line) in LABELS:
            j = i
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and _label_key(lines[j]) not in LABELS and len(lines[j].strip()) <= 120:
                label, value, i = line, lines[j], j + 1
        if label is None:
            continue
        label, value = _tidy(label), _tidy(value)
        if (label and value and len(label) <= 45 and len(label.split()) <= 7 and len(value) <= 250
                and not JUNK_LABEL.search(label)):
            pairs.append((label, value))
    return pairs


def guess_title(text, pairs, brand):
    for label, value in pairs:
        if LABELS.get(_label_key(label)) == "name" and len(value) > 8:
            return value
    lines = [_tidy(x) for x in str(text or "").splitlines()]
    lines = [x for x in lines if x]
    for i, line in enumerate(lines):  # Amazon: the title sits right above "Visit the Corsair Store" / "Brand: Corsair"
        if i and re.match(r"^(visit the .+ store|brand: )", line, re.I) and len(lines[i - 1]) >= 15:
            return lines[i - 1]
    looks_like_title = [x for x in lines[:80] if len(x) >= 25 and len(x.split()) >= 4 and "\t" not in x
                        and not re.match(r"^[^:]{1,45}:", x)]
    if brand:
        for x in looks_like_title:
            if x.lower().startswith(brand.lower()) or brand.lower() in x.lower()[:40]:
                return x
    return looks_like_title[0] if looks_like_title else (lines[0] if lines else "")


def short_name(title, brand):
    """Store titles are long; keep the part before the first ' - ', ',' or '|' (the full title is kept too)."""
    name = pc_scan.strip_brand(_tidy(title), brand)
    cut = re.split(r"\s+[-–|]\s+|,\s+|\s+\|\s*", name, maxsplit=1)[0]
    return cut if len(cut) >= 12 else name


def guess_category(title, pairs):
    for label, value in pairs:
        if _label_key(label) in ("category", "item type", "product type", "component type"):
            for cat, pattern in CATEGORY_HINTS:
                if re.search(pattern, value, re.I):
                    return cat
    for cat, pattern in CATEGORY_HINTS:
        if re.search(pattern, title, re.I):
            return cat
    return "Other"


def _size(text):
    m = re.search(r"(\d+(?:\.\d+)?)\s*([MGT])i?B\b", text, re.I)
    return f"{float(m.group(1)):g} {m.group(2).upper()}B" if m else ""


def _number(text):
    m = re.search(r"\d+(?:[.,]\d+)?", text.replace(",", ""))
    return float(m.group()) if m else None


def _ghz(text):
    n = _number(text)
    if n is None:
        return ""
    if re.search(r"mhz", text, re.I) or n > 100:
        n /= 1000
    return f"{round(n, 2):g}"


def ram_kit(text):
    """'32GB (2x16GB)' / '2 x 16 GB' -> (2, '16 GB'); None if it isn't a kit."""
    m = re.search(r"\b(\d)\s*[x×]\s*(\d+)\s*GB\b", text, re.I)
    if m and int(m.group(1)) > 1:
        return int(m.group(1)), f"{int(m.group(2))} GB"
    return None


def parse_listing(text, url=""):
    """A part from pasted listing text. Raises ValueError if there's nothing useful in it."""
    pairs = find_pairs(text)
    found = {}
    for label, value in pairs:
        found.setdefault(LABELS.get(_label_key(label)), (label, value))

    brand = pc_scan.vendor(found["manufacturer"][1]) if "manufacturer" in found else ""
    if not brand:
        m = re.search(r"^\s*visit the (.+?) store\s*$", str(text or ""), re.I | re.M)
        brand = pc_scan.vendor(m.group(1)) if m else ""
    title = guess_title(text, pairs, brand)
    if not title and not pairs:
        raise ValueError("Couldn't find a title or any specs in the pasted text.")
    category = guess_category(title, pairs)
    everything = " ".join([title, *(v for _, v in pairs)])

    model = found["model"][1] if "model" in found else ""
    if not model:  # many titles end with the part number in brackets: '... - Black (CMK32GX4M2E3200C16)'
        m = re.search(r"\(([A-Z0-9][A-Z0-9-]{5,})\)\s*$", title)
        model = m.group(1) if m and re.search(r"\d", m.group(1)) and re.search(r"[A-Z]", m.group(1)) else ""

    extra, quantity, used = {}, 1, set()

    def take(target):
        if target in found:
            used.add(found[target][0])
            return found[target][1]
        return ""

    if category == "RAM":
        kit = ram_kit(title) or ram_kit(take("capacity"))
        cap_text = take("capacity")
        if kit:
            quantity, extra["capacity"] = kit
        elif _size(cap_text):
            extra["capacity"] = _size(cap_text)
        m = re.search(r"\b(LP)?DDR([345])(X)?\b", take("ram_type") or everything, re.I)
        if m:
            extra["ram_type"] = f"{'LP' if m.group(1) else ''}DDR{m.group(2)}{'X' if m.group(3) else ''}"
        speed = _number(take("speed")) if "speed" in found else None
        if not speed:
            m = re.search(r"\b(\d{4})\s*(MHz|MT/s)\b|DDR\d-(\d{4})", title, re.I)
            speed = float(m.group(1) or m.group(3)) if m else None
        if speed:
            extra["ram_speed"] = int(speed)
    elif category == "Storage":
        cap = _size(take("capacity")) or _size(title)
        if cap:
            extra["capacity"] = cap
        kind_text = " ".join([take("interface"), take("drive"), title]).lower()
        if "nvme" in kind_text or "pcie" in kind_text:
            extra["storage_type"] = "NVMe SSD"
        elif re.search(r"\bssd\b|solid state", kind_text):
            extra["storage_type"] = "SATA SSD"
        elif re.search(r"hard (disk|drive)|\bhdd\b|\brpm\b", kind_text):
            extra["storage_type"] = "HDD"
        elif "usb" in kind_text or "external" in kind_text:
            extra["storage_type"] = "USB / External"
    elif category == "GPU":
        chip = take("chipset")
        m = re.search(r"((?:GeForce )?(?:RTX|GTX) ?\d{3,4}(?: ?(?:Ti|SUPER|Ti SUPER))*|Radeon (?:RX )?\d{3,4} ?(?:XTX|XT|GRE)?|"
                      r"Arc [AB]\d{3})", chip or title, re.I)
        if m:
            extra["chipset"] = re.sub(r"\s+", " ", m.group(1)).strip()
        elif chip:
            extra["chipset"] = pc_scan.strip_brand(chip, "NVIDIA").strip()
        vram = _size(take("vram")) or _size(re.search(r"\d+\s*GB\s*G?DDR\d", title, re.I).group()
                                            if re.search(r"\d+\s*GB\s*G?DDR\d", title, re.I) else "")
        if vram:
            extra["vram"] = vram
        extra["gpu_form_factor"] = "PCIe"
    elif category == "CPU":
        for key in ("cores", "threads"):
            n = _number(take(key))
            if n:
                extra[key] = int(n)
        if "cores" not in extra:
            m = re.search(r"\b(\d{1,3})[- ]core", everything, re.I)
            if m:
                extra["cores"] = int(m.group(1))
        if "threads" not in extra:
            m = re.search(r"\b(\d{1,3})[- ]thread", everything, re.I)
            if m:
                extra["threads"] = int(m.group(1))
        for key in ("base_clock", "boost_clock"):
            if take(key):
                extra[key] = _ghz(take(key))
        if "base_clock" not in extra and "speed" in found:
            extra["base_clock"] = _ghz(take("speed"))
    elif category == "PSU":
        m = re.search(r"\b(\d{3,4})\s*W(atts?)?\b", take("wattage") or title, re.I)
        if m:
            extra["wattage"] = int(m.group(1))
    elif category == "CPU Cooler":
        kind = (take("cooler") + " " + title).lower()
        if re.search(r"liquid|aio|water", kind):
            extra["cooler_type"] = "AIO liquid"
        elif "low profile" in kind or "low-profile" in kind:
            extra["cooler_type"] = "Low profile"
        elif "air" in kind or "heatsink" in kind or "tower" in kind:
            extra["cooler_type"] = "Air"

    if category in ("CPU", "Motherboard", "CPU Cooler"):
        sockets = re.findall(r"\b(AM[2-5]\+?|LGA ?\d{4}|sTR5|SP[3-6])\b", take("socket") or everything, re.I)
        if sockets and category != "CPU Cooler":  # coolers list many sockets: leave those in the text
            extra["socket"] = sockets[0].upper().replace(" ", "").replace("STR5", "sTR5")
    if category == "Motherboard":
        chip = re.search(r"\b([ABHXZ]\d{3}[EM]?)\b", take("chipset") or title)
        if chip:
            extra["chipset"] = chip.group(1)
        m = re.search(r"\bDDR([345])\b", everything, re.I)
        if m:
            extra["ram_type"] = f"DDR{m.group(1)}"
    if category in FORM_FACTORS:
        key, options = FORM_FACTORS[category]
        source = take("form_factor") + " " + title
        for pattern, option in options:
            if re.search(pattern, source, re.I):
                extra[key] = option
                break

    other = []
    if title:
        other.append(["Listing title", title, False])
    if url:
        other.append(["Listing", url.strip(), True])
        asin = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", url)
        if asin:
            other.append(["ASIN", asin.group(1), False])
    skip = {found[t][0] for t in ("name", "manufacturer", "model") if t in found} | used
    seen = {_label_key(o[0]) for o in other}
    for label, value in pairs:
        key = _label_key(label)
        if label in skip or key in seen or LABELS.get(key) in ("name", "price", "manufacturer", "model"):
            continue
        seen.add(key)
        other.append([label, value, False])

    price = ""
    if "price" in found:
        m = re.search(r"\d[\d,]*(?:\.\d{2})?", found["price"][1])
        price = m.group().replace(",", "") if m else ""

    part = pc_scan.part(category, short_name(title, brand) if title else model, brand, model=model,
                        quantity=quantity, fields=extra, source="pasted listing")
    part["other"] = other
    part["price"] = price
    return part


# Click it on a listing page: copies the title, spec tables and structured product data as "Label: value" lines.
COPY_SPECS_JS = r"""(()=>{
const t=s=>(s||'').replace(/[​-‏‪-‮﻿]/g,'').replace(/\s+/g,' ').trim();
const out=[],seen=new Set();
const add=(k,v)=>{k=t(k).replace(/:$/,'');v=t(v);if(k&&v&&k.length<=45&&v.length<=250&&!seen.has(k.toLowerCase())){seen.add(k.toLowerCase());out.push(k+': '+v);}};
const h=document.querySelector('#productTitle,h1');if(h)add('Title',h.innerText);
document.querySelectorAll('script[type="application/ld+json"]').forEach(s=>{try{[].concat(JSON.parse(s.textContent)).forEach(d=>{
 [].concat(d['@graph']||d).forEach(p=>{if(p&&/Product/.test(p['@type'])){add('Title',p.name);add('Brand',p.brand&&(p.brand.name||p.brand));
 add('MPN',p.mpn);add('Model',p.model&&(p.model.name||p.model));const o=[].concat(p.offers||[])[0];if(o)add('Price',o.price||o.lowPrice);}});});}catch(e){}});
document.querySelectorAll('tr').forEach(r=>{const c=r.querySelectorAll('th,td');if(c.length===2)add(c[0].innerText,c[1].innerText);});
document.querySelectorAll('#detailBullets_feature_div li,.ux-labels-values,dl div').forEach(li=>{
 const x=t(li.innerText);const i=x.indexOf(':');if(i>0)add(x.slice(0,i),x.slice(i+1));});
const text=out.join('\n');
const done=()=>alert('Copied '+out.length+' specs. In PC Parts Inventory: Parts → Add from Listing… and paste.');
const fallback=()=>{const a=document.createElement('textarea');a.value=text;document.body.appendChild(a);a.select();document.execCommand('copy');a.remove();done();};
if(navigator.clipboard)navigator.clipboard.writeText(text).then(done,fallback);else fallback();
})()"""
COPY_SPECS_BOOKMARKLET = "javascript:" + re.sub(r"\n", "", COPY_SPECS_JS)
