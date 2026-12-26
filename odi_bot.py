"""
Odi askıda yemek takip botu — Hacettepe çevresi.

GitHub Actions bu betiği gün içinde başlatır; betik açık kalıp
11:00–21:00 (Türkiye saati) arasında HER DAKİKA getodi.com'u kontrol eder.

Askıya yemek gelince:
  • Bot sahibine (TELEGRAM_CHAT_ID) "🍽️ Ayırt" butonlu mesaj gider.
    Butona BASARSAN bot senin hesabınla o yemeği askıdan almayı dener ve
    sonucu yazar. Butona basmazsan hiçbir şey ayırtılmaz.
  • Onayladığın abonelere sadece bilgi mesajı gider (buton yok).
"Yok" durumunda mesaj atmaz.

Telegram komutları:
  Herkes   : /katil (abonelik iste), /ayril, /kontrol, /yardim
  Sahip    : /aboneler (listele / çıkar) — abonelik isteklerini butonla onaylar

Sadece Python standart kütüphanesi kullanır.
Secrets   : ODI_EMAIL, ODI_PASSWORD, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
Variables : RESTAURANTS (";" ile), CITY_ID (Ankara=6), START_HOUR / END_HOUR,
            INTERVAL_SECONDS, EXTRA_CHAT_IDS (kalıcı aboneler, "," ile)

Repo herkese açık olduğu için kayıtlara (log) chat id, isim, Odi sayfa içeriği
YAZILMAZ; sadece restoran durumları yazılır.
"""

import base64
import hashlib
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

BASE = os.environ.get("ODI_BASE", "https://getodi.com").rstrip("/")
STATE_FILE = os.environ.get("STATE_FILE", ".state/last.json")
TZ = ZoneInfo("Europe/Istanbul")
DEFAULT_RESTAURANTS = "Sinyor Chef (Hacettepe);Pilavita City;Queen's Burger (Hacettepe BAM)"
UA = "Mozilla/5.0 (askida-takip-botu)"
MAX_RUN_MINUTES = 350          # GitHub bir işi en fazla 6 saat çalıştırır
BUTTON_MAX_AGE_MIN = 45        # Bundan eski bildirimlerin "Ayırt" butonu çalışmaz
NO_ACTIVE_TEXT = "Aktif bir Odi rezervasyonun yok"


def env(name, default=""):
    v = os.environ.get(name, "").strip()
    return v if v else default


def now_tr():
    return datetime.now(TZ)


# ======================= Sayfa çözümleme =======================

def parse_menus(page):
    """Ana menü listesindeki her menü için sözlük döndürür:
    name, available, take_path (aktif 'Askıdan al' butonunun açtığı adres), menu_id."""
    start = page.find('class="menu-list"')
    if start == -1:
        raise ValueError("Menü listesi bulunamadı (giriş başarısız olmuş olabilir).")
    results = []
    for box in re.split(r'<div class="menu-box"', page[start:])[1:]:
        m = re.search(r'class="menu-title">(.*?)</div>', box, re.S)
        if not m:
            continue
        name = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        mid = re.search(r"/student/get/menu-info/\?id=(\d+)", box)
        item = {"name": name, "available": False, "take_path": None,
                "menu_id": mid.group(1) if mid else None}
        idx = box.find("Askıdan al")
        if idx != -1:
            ts = box.rfind('<div class="menu-btn-take', 0, idx)
            tag = box[ts: box.find(">", ts) + 1] if ts != -1 else ""
            if tag and "disabled" not in tag:
                item["available"] = True
                onclick = html.unescape(re.search(r'onclick="([^"]*)"', tag).group(1)) \
                    if 'onclick="' in tag else ""
                p = re.search(r"['\"](/student/[^'\"]+)['\"]", onclick)
                if p:
                    item["take_path"] = p.group(1)
                    pid = re.search(r"[?&]id=(\d+)", p.group(1))
                    if pid:
                        item["menu_id"] = pid.group(1)
        results.append(item)
    return results


def remaining_rights(page):
    m = re.search(r"Kalan Odi hakk\S*\s*:?\s*(?:<[^>]+>\s*)*(\d+)", page)
    return int(m.group(1)) if m else None


class FormScanner(HTMLParser):
    """Bir modal içindeki formları, alanları ve tıklanınca adres açan öğeleri toplar."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.links = [], []
        self._form, self._select, self._textarea = None, None, None

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        oc = a.get("onclick", "")
        for p in re.findall(r"['\"](/student/[^'\"]+)['\"]", oc):
            self.links.append(p)
        if tag == "a" and a.get("href", "").startswith("/student/"):
            self.links.append(a["href"])
        if tag == "form":
            self._form = {"action": a.get("action", ""), "method": a.get("method", "get").lower(),
                          "fields": []}
            self.forms.append(self._form)
        if self._form is None:
            return
        if tag == "input":
            self._form["fields"].append({"tag": "input", "type": a.get("type", "text").lower(),
                                         "name": a.get("name", ""), "value": a.get("value", ""),
                                         "checked": "checked" in a, "required": "required" in a})
        elif tag == "button":
            self._form["fields"].append({"tag": "button", "type": a.get("type", "submit").lower(),
                                         "name": a.get("name", ""), "value": a.get("value", "")})
        elif tag == "select":
            self._select = {"tag": "select", "name": a.get("name", ""), "options": [],
                            "required": "required" in a}
            self._form["fields"].append(self._select)
        elif tag == "option" and self._select is not None:
            self._select["options"].append({"value": a.get("value"), "selected": "selected" in a})
        elif tag == "textarea":
            self._textarea = {"tag": "textarea", "name": a.get("name", ""), "value": "",
                              "required": "required" in a}
            self._form["fields"].append(self._textarea)

    def handle_data(self, data):
        if self._textarea is not None:
            self._textarea["value"] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "select":
            self._select = None
        elif tag == "textarea":
            self._textarea = None


def build_submission(form):
    """Formu kullanıcının yapacağı gibi doldurur. Bir seçim/onay gerekiyorsa
    (boş zorunlu alan, işaretsiz onay kutusu, seçilmemiş radyo) None + sebep döner."""
    data, radios = [], {}
    for f in form["fields"]:
        name = f.get("name")
        if f["tag"] == "input":
            t = f["type"]
            if t in ("submit", "button", "image", "reset", "file"):
                if t == "submit" and name:
                    data.append((name, f["value"]))
                continue
            if t == "radio":
                radios.setdefault(name, None)
                if f["checked"]:
                    radios[name] = f["value"]
                continue
            if t == "checkbox":
                if f["checked"] and name:
                    data.append((name, f["value"] or "on"))
                elif f["required"]:
                    return None, "Formda işaretlemen gereken bir onay kutusu var."
                continue
            if t != "hidden" and not f["value"] and f["required"]:
                return None, "Formda doldurman gereken bir alan var."
            if name:
                data.append((name, f["value"]))
        elif f["tag"] == "select":
            opts = f["options"]
            chosen = next((o for o in opts if o["selected"]), opts[0] if opts else None)
            if chosen is None or chosen["value"] in (None, ""):
                if f["required"] or len(opts) > 1:
                    return None, "Formda bir seçim yapman gerekiyor."
                continue
            data.append((name, chosen["value"]))
        elif f["tag"] == "textarea":
            if f["required"] and not f["value"].strip():
                return None, "Formda doldurman gereken bir alan var."
            if name:
                data.append((name, f["value"]))
        elif f["tag"] == "button" and f["type"] == "submit" and name:
            data.append((name, f["value"]))
    for name, val in radios.items():
        if val is None:
            return None, "Formda bir seçim yapman gerekiyor."
        data.append((name, val))
    return data, None


def skeleton(modal):
    """Teşhis için modalın İÇERİKSİZ iskeleti (alan adları/tipleri, adres kalıpları)."""
    s = FormScanner()
    try:
        s.feed(modal)
    except Exception:
        pass
    out = []
    for fm in s.forms:
        fields = ", ".join(f"{f.get('name') or '-'}:{f.get('type', f['tag'])}" for f in fm["fields"])
        out.append(f"form {fm['method']} {re.sub(r'[0-9]+', 'N', fm['action'] or '(boş)')} [{fields}]")
    for p in dict.fromkeys(re.sub(r"[0-9]+", "N", x) for x in s.links):
        out.append(f"link {p}")
    return "\n".join(out) or "(form ya da bağlantı bulunamadı)"


# ======================= Odi oturumu =======================

class Odi:
    """Oturum sadece bellekte tutulur, diske yazılmaz."""

    def __init__(self):
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.opener.addheaders = [("User-Agent", UA)]
        self.logged_in = False

    def open(self, path, data=None, referer=None):
        url = path if path.startswith("http") else BASE + path
        req = urllib.request.Request(url, data=data)
        if referer:
            req.add_header("Referer", referer)
        if data is not None:
            req.add_header("X-Requested-With", "XMLHttpRequest")
        with self.opener.open(req, timeout=25) as r:
            return r.read().decode("utf-8", errors="replace")

    def login(self):
        email, pw = env("ODI_EMAIL"), env("ODI_PASSWORD")
        if not email or not pw:
            raise RuntimeError("ODI_EMAIL / ODI_PASSWORD ayarlı değil.")
        self.open("/sign-in/", urllib.parse.urlencode({"username": email, "password": pw}).encode())
        self.logged_in = True

    def student_page(self):
        if env("TEST_HTML_FILE"):
            return open(env("TEST_HTML_FILE"), encoding="utf-8").read()
        path = f"/student/?city={env('CITY_ID', '6')}"
        if self.logged_in:
            page = self.open(path)
            if 'class="menu-list"' in page:
                return page
        self.login()
        page = self.open(path)
        if 'class="menu-list"' not in page:
            self.logged_in = False
            raise RuntimeError("Giriş yapılamadı — e-posta/şifreyi kontrol et.")
        return page


def reservation_made(page, rights_before):
    """Ayırtma gerçekleşti mi? Hak sayısı azaldıysa ya da 'aktif rezervasyon yok' yazısı kalktıysa."""
    r = remaining_rights(page)
    if rights_before is not None and r is not None and r < rights_before:
        return True
    return NO_ACTIVE_TEXT not in page


def reserve(odi, menu_id):
    """Kullanıcı butona bastığında çağrılır. (başarılı_mı, mesaj, teşhis) döner."""
    page = odi.student_page()
    menus = parse_menus(page)
    item = next((m for m in menus if m["menu_id"] == menu_id), None)
    if not item:
        return False, "Bu menü şu an Odi'de listelenmiyor.", None
    if not item["available"]:
        return False, f"Geç kalındı, {item['name']} askısındaki yemek alınmış. 😕", None
    if NO_ACTIVE_TEXT not in page:
        return False, "Zaten aktif bir Odi rezervasyonun görünüyor.", None
    rights = remaining_rights(page)
    if rights == 0:
        return False, "Bu hafta Odi hakkın kalmamış.", None
    if not item["take_path"]:
        return False, "Askıdan al butonunun adresini okuyamadım.", None

    referer = f"{BASE}/student/?city={env('CITY_ID', '6')}"
    path, last_modal = item["take_path"], ""
    for _step in range(3):  # modal → (onay modalı) → gönderim; en fazla 3 adım
        modal = odi.open(path, referer=referer)
        last_modal = modal
        page = odi.student_page()
        if reservation_made(page, rights):
            return True, f"✅ {item['name']} senin için ayırtıldı! Odi uygulamasından kodunu görebilirsin.", None
        scan = FormScanner()
        scan.feed(modal)
        if scan.forms:
            form = scan.forms[0]
            data, reason = build_submission(form)
            if data is None:
                return False, reason + " Uygulamadan tamamla.", skeleton(modal)
            action = urllib.parse.urljoin(BASE + path, form["action"] or path)
            body = urllib.parse.urlencode(data).encode()
            if form["method"] == "post":
                odi.open(action, body, referer=BASE + path)
            else:
                sep = "&" if "?" in action else "?"
                odi.open(action + (sep + body.decode() if data else ""), referer=BASE + path)
            page = odi.student_page()
            if reservation_made(page, rights):
                return True, f"✅ {item['name']} senin için ayırtıldı! Odi uygulamasından kodunu görebilirsin.", None
            return False, "Formu gönderdim ama ayırtma görünmüyor.", skeleton(modal)
        nxt = [p for p in scan.links if p != path]
        if not nxt:
            break
        path = nxt[0]
    return False, "Ayırtma adımını bulamadım.", skeleton(last_modal)


# ======================= Telegram =======================

def tg(method, params, timeout=20):
    token = env("TELEGRAM_TOKEN")
    if not token:
        return None
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}",
                                data=data, timeout=timeout + 10) as r:
        return json.loads(r.read().decode())


def send(chat_id, text, buttons=None):
    """buttons: [[(yazı, callback_data), ...], ...]"""
    if env("DRY_RUN") == "1":
        extra = f"  [butonlar: {buttons}]" if buttons else ""
        print("[DRY_RUN] Telegram:", text.replace("\n", " | ") + extra)
        return None
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    if buttons:
        params["reply_markup"] = json.dumps({"inline_keyboard": [
            [{"text": t, "callback_data": d} for t, d in row] for row in buttons]})
    try:
        return tg("sendMessage", params)
    except Exception as e:
        print("Telegram mesajı gönderilemedi:", type(e).__name__)
        return None


def tg_quiet(method, params):
    try:
        tg(method, params, timeout=10)
    except Exception:
        pass


# ======================= Durum =======================

def _keystream(key, nonce, n):
    out, i = b"", 0
    while len(out) < n:
        out += hashlib.sha256(key + nonce + i.to_bytes(8, "big")).digest()
        i += 1
    return out[:n]


def _state_key():
    # Anahtar gizli Telegram token'ından türetilir; önbelleği okuyan biri
    # (ör. herkese açık repoda) abonelerin chat id / isimlerini göremez.
    return hashlib.sha256(b"odi-state:" + env("TELEGRAM_TOKEN", "yerel").encode()).digest()


def load_state():
    try:
        raw = open(STATE_FILE, "rb").read()
    except FileNotFoundError:
        return {}
    try:
        blob = base64.b64decode(raw)
        nonce, body, tag = blob[:16], blob[16:-32], blob[-32:]
        key = _state_key()
        if hashlib.sha256(key + nonce + body).digest() != tag:
            raise ValueError("anahtar uyuşmuyor")
        plain = bytes(a ^ b for a, b in zip(body, _keystream(key, nonce, len(body))))
        return json.loads(plain.decode())
    except Exception:
        try:
            return json.loads(raw.decode())  # eski, şifresiz durum dosyası
        except Exception:
            return {}


def save_state(state):
    # Odi oturumu ve şifre burada SAKLANMAZ; geri kalanı şifreli yazılır.
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    keep = {k: state.get(k) for k in ("available", "tg_offset", "subscribers", "pending")}
    plain = json.dumps(keep).encode()
    key, nonce = _state_key(), os.urandom(16)
    body = bytes(a ^ b for a, b in zip(plain, _keystream(key, nonce, len(plain))))
    tag = hashlib.sha256(key + nonce + body).digest()
    with open(STATE_FILE, "wb") as f:
        f.write(base64.b64encode(nonce + body + tag))


RUN_STARTED = datetime.now(TZ)


def wait_for_start():
    """GitHub işi erken başlattıysa (en çok 60 dk önce) START_HOUR'a kadar bekler."""
    if env("FORCE") == "1" or env("DRY_RUN") == "1":
        return
    n = now_tr()
    start = n.replace(hour=int(env("START_HOUR", "11")), minute=0, second=0, microsecond=0)
    wait = (start - n).total_seconds()
    if 0 < wait <= 60 * 60:
        print(f"{start.strftime('%H:%M')} bekleniyor ({int(wait)} sn)...")
        time.sleep(wait)


def day_end():
    n = now_tr()
    return n.replace(hour=int(env("END_HOUR", "21")), minute=0, second=0, microsecond=0)


def window_end():
    """Çalışma saatleri içindeysek gün sonuna (ya da 6 saat sınırına) kadar çalışır.
    Saat dışında elle başlatıldıysa (test) 10 dakika çalışır."""
    n = now_tr()
    start_h, end_h = int(env("START_HOUR", "11")), int(env("END_HOUR", "21"))
    if start_h <= n.hour < end_h:
        return min(day_end(), RUN_STARTED + timedelta(minutes=MAX_RUN_MINUTES))
    if env("FORCE") == "1":
        return n + timedelta(minutes=int(env("FORCE_MINUTES", "10")))
    return None


def request_continuation():
    """6 saat sınırı yüzünden gün bitmeden duruyorsak, workflow'a yenisini başlatmasını söyler."""
    out = os.environ.get("GITHUB_OUTPUT")
    if (day_end() - now_tr()).total_seconds() > 120 and out:
        with open(out, "a") as f:
            f.write("continue=true\n")
        print("Gün bitmedi, yerime yeni çalıştırma başlatılacak.")


# ======================= Bot =======================

HELP_OWNER = ("Komutlar:\n/kontrol — şu anki askıda durumu\n/aboneler — aboneleri listele/çıkar\n\n"
              "Askıya yemek gelince sana '🍽️ Ayırt' butonlu mesaj atarım. Butona basarsan "
              "senin hesabınla ayırtmayı denerim; basmazsan hiçbir şey yapmam.")
HELP_SUB = ("Komutlar:\n/kontrol — şu anki askıda durumu\n/ayril — bildirimleri durdur\n\n"
            "Hacettepe çevresindeki takip edilen restoranlarda askıya yemek gelince haber veririm.")
HELP_STRANGER = "Merhaba! Askıda yemek bildirimleri almak için /katil yaz, bot sahibi onaylasın."


class Bot:
    def __init__(self, state, targets):
        self.state = state
        self.targets = targets
        self.owner = env("TELEGRAM_CHAT_ID")
        self.odi = Odi()
        state.setdefault("subscribers", {})
        state.setdefault("pending", {})
        state.setdefault("available", {})

    # ---- aboneler ----
    def subscriber_ids(self):
        ids = set(self.state["subscribers"].keys())
        ids |= {x.strip() for x in env("EXTRA_CHAT_IDS").split(",") if x.strip()}
        ids.discard(self.owner)
        return sorted(ids)

    # ---- kontrol ----
    def check(self, reply_to=None):
        page = self.odi.student_page()
        menus = parse_menus(page)
        rights = remaining_rights(page)
        prev = self.state.get("available") or {}
        current, newly, lines = {}, [], []
        for target in self.targets:
            matches = [m for m in menus if target.lower() in m["name"].lower()]
            if not matches:
                lines.append(f"💤 {target}: şu an Odi'de listelenmiyor")
                continue
            hit = next((m for m in matches if m["available"]), None)
            current[target] = bool(hit)
            lines.append(f"{'✅' if hit else '❌'} {matches[0]['name']}")
            if hit and not prev.get(target):
                newly.append(hit)
        self.state["available"] = current
        stamp = now_tr().strftime("%H:%M")
        print(f"{stamp}  " + "  ".join(lines))

        link = f"{BASE}/student/?city={env('CITY_ID', '6')}"
        if newly:
            names = "\n".join(f"• {m['name']}" for m in newly)
            hak = f"\nKalan Odi hakkın: {rights}" if rights is not None else ""
            buttons = [[(f"🍽️ Ayırt: {m['name'][:40]}", f"al:{m['menu_id']}")]
                       for m in newly if m["menu_id"]]
            send(self.owner, f"🍽️ Askıda yemek var!\n{names}\nSaat {stamp}{hak}\n\n"
                             "Ayırtmamı istersen butona bas.", buttons or None)
            for cid in self.subscriber_ids():
                send(cid, f"🍽️ Askıda yemek var!\n{names}\nSaat {stamp}\n{link}")
                time.sleep(0.05)
        elif reply_to:
            hak = f"\nKalan Odi hakkın: {rights}" if (rights is not None and reply_to == self.owner) else ""
            send(reply_to, f"Durum ({stamp}):\n" + "\n".join(lines) + hak)

    # ---- Telegram olayları ----
    def handle_message(self, msg):
        chat = msg.get("chat", {})
        cid = str(chat.get("id"))
        if chat.get("type") != "private":
            return None
        text = (msg.get("text") or "").strip().lower()
        cmd = text.split()[0].split("@")[0] if text else ""
        is_owner = cid == self.owner
        is_sub = cid in self.subscriber_ids()

        if cmd in ("/kontrol", "/durum") and (is_owner or is_sub):
            return cid
        if is_owner:
            if cmd == "/aboneler":
                subs = self.state["subscribers"]
                if not subs and not self.subscriber_ids():
                    send(cid, "Henüz abone yok.")
                else:
                    rows = [[(f"❌ Çıkar: {n[:30]}", f"rm:{i}")] for i, n in subs.items()]
                    fixed = len(self.subscriber_ids()) - len([i for i in subs if i != self.owner])
                    note = f"\n(+{fixed} kişi EXTRA_CHAT_IDS ile kalıcı ekli)" if fixed > 0 else ""
                    send(cid, f"Aboneler: {len(subs)}{note}", rows or None)
            elif cmd:
                send(cid, HELP_OWNER)
            return None
        if is_sub:
            if cmd == "/ayril":
                who = self.state["subscribers"].pop(cid, None) or "Bir abone"
                send(cid, "Bildirimler durduruldu. Tekrar için /katil yaz.")
                send(self.owner, f"ℹ️ {who} ayrıldı.")
            elif cmd:
                send(cid, HELP_SUB)
            return None
        # tanımadığımız kişi
        if cmd in ("/katil", "/katıl"):
            if cid in self.state["pending"]:
                send(cid, "İsteğin zaten iletildi, onay bekleniyor.")
                return None
            if len(self.state["pending"]) >= 20:
                send(cid, "Şu an çok fazla bekleyen istek var, sonra tekrar dene.")
                return None
            who = " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or "İsimsiz"
            if chat.get("username"):
                who += f" (@{chat['username']})"
            self.state["pending"][cid] = who[:60]
            send(cid, "İsteğin bot sahibine iletildi. Onaylanınca haber vereceğim.")
            send(self.owner, f"👤 {who[:60]} askıda bildirimlerine katılmak istiyor.",
                 [[("✅ Onayla", f"ok:{cid}"), ("❌ Reddet", f"no:{cid}")]])
        elif cmd:
            send(cid, HELP_STRANGER)
        return None

    def handle_callback(self, cq):
        uid = str(cq.get("from", {}).get("id"))
        data = cq.get("data") or ""
        msg = cq.get("message") or {}
        tg_quiet("answerCallbackQuery", {"callback_query_id": cq["id"],
                                         "text": "Ayırtıyorum..." if data.startswith("al:") else ""})
        if uid != self.owner:
            return  # butonlar sadece sahibin
        kind, _, arg = data.partition(":")
        if kind in ("ok", "no"):
            who = self.state["pending"].pop(arg, None)
            if who is None:
                send(uid, "Bu istek zaten sonuçlanmış.")
                return
            if kind == "ok":
                self.state["subscribers"][arg] = who
                send(arg, "✅ Onaylandı! Askıya yemek gelince haber vereceğim. Komutlar için /yardim.")
                send(uid, f"{who} eklendi.")
            else:
                send(uid, f"{who} reddedildi.")
            self.remove_buttons(msg)
        elif kind == "rm":
            who = self.state["subscribers"].pop(arg, None)
            if who:
                send(arg, "Bot sahibi seni bildirim listesinden çıkardı.")
                send(uid, f"{who} çıkarıldı.")
        elif kind == "al":
            age_min = (time.time() - msg.get("date", 0)) / 60
            if age_min > BUTTON_MAX_AGE_MIN:
                send(uid, "Bu bildirim eski, butonun süresi doldu. Güncel durum için /kontrol yaz.")
                self.remove_buttons(msg)
                return
            print("Ayırtma isteği alındı, deneniyor...")
            try:
                ok, text, diag = reserve(self.odi, arg)
            except Exception as e:
                ok, text, diag = False, f"Hata oluştu ({type(e).__name__}).", None
            print("Ayırtma sonucu:", "başarılı" if ok else "başarısız")
            link = f"{BASE}/student/?city={env('CITY_ID', '6')}"
            send(uid, text if ok else f"⚠️ Ayırtamadım: {text}\nHemen uygulamadan dene:\n{link}")
            if diag:  # sadece sahibine, kayıtlara değil
                send(uid, "🔧 Teşhis (botu düzeltmek için, kişisel bilgi içermez):\n" + diag[:3000])
            if ok:
                self.remove_buttons(msg)

    def remove_buttons(self, msg):
        if msg.get("message_id") and env("DRY_RUN") != "1":
            tg_quiet("editMessageReplyMarkup", {"chat_id": msg["chat"]["id"],
                                                "message_id": msg["message_id"],
                                                "reply_markup": json.dumps({"inline_keyboard": []})})

    def listen(self, seconds):
        """`seconds` boyunca Telegram'ı dinler. /kontrol isteyenlerin listesini döner."""
        deadline = time.time() + seconds
        if env("DRY_RUN") == "1" or not env("TELEGRAM_TOKEN"):
            time.sleep(max(0, seconds))
            return []
        wanted = []
        while time.time() < deadline and not wanted:
            t = int(max(1, min(50, deadline - time.time())))
            try:
                res = tg("getUpdates", {"offset": self.state.get("tg_offset", 0), "timeout": t,
                                        "allowed_updates": '["message","callback_query"]'}, timeout=t)
            except Exception as e:
                print("Telegram dinlenemedi:", type(e).__name__)
                time.sleep(min(10, max(0, deadline - time.time())))
                continue
            for u in (res or {}).get("result", []):
                self.state["tg_offset"] = u["update_id"] + 1
                try:
                    if "callback_query" in u:
                        self.handle_callback(u["callback_query"])
                    elif "message" in u:
                        who = self.handle_message(u["message"])
                        if who and who not in wanted:
                            wanted.append(who)
                except Exception as e:
                    print("Telegram olayı işlenemedi:", type(e).__name__)
                save_state(self.state)
        return wanted


def main():
    wait_for_start()
    end = window_end()
    if end is None:
        print("Çalışma saatleri dışında, çıkılıyor.")
        return 0

    targets = [t.strip() for t in env("RESTAURANTS", DEFAULT_RESTAURANTS).split(";") if t.strip()]
    interval = int(env("INTERVAL_SECONDS", "60"))
    max_loops = int(env("MAX_LOOPS", "0"))  # test için
    bot = Bot(load_state(), targets)
    error_notified = False
    reply_to, loops = [], 0
    print(f"Başladı, {end.strftime('%H:%M')}'e kadar her {interval} sn kontrol edecek. "
          f"Abone sayısı: {len(bot.subscriber_ids())}")

    while now_tr() < end:
        started = time.time()
        try:
            bot.check()
            for cid in reply_to:
                bot.check(reply_to=cid)
            if error_notified:
                send(bot.owner, "✅ Odi botu tekrar çalışıyor.")
            error_notified = False
        except Exception as e:
            print("Kontrol başarısız:", e)
            bot.odi.logged_in = False
            for cid in reply_to:
                send(cid, "⚠️ Şu an kontrol edemedim, biraz sonra tekrar dene.")
            if not error_notified:
                send(bot.owner, f"⚠️ Odi botu kontrol yapamadı: {e}\nHer dakika tekrar deneyeceğim.")
                error_notified = True
        save_state(bot.state)
        loops += 1
        if max_loops and loops >= max_loops:
            break
        remaining = min(interval - (time.time() - started), (end - now_tr()).total_seconds())
        reply_to = bot.listen(max(0, remaining))

    save_state(bot.state)
    if not max_loops:
        request_continuation()
    print("Bitti.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
