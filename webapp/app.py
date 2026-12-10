"""Private web chat for the browser agent. Login protected. Relays tasks to GitHub Actions and shows the live preview.
Config comes from config.json (not committed): user, pw_hash (scrypt, "salt$hash" hex), session_secret, job_secret, gh_token, repo."""
import os, re, json, time, uuid, hmac, hashlib, secrets, sqlite3, threading, urllib.request, urllib.parse, urllib.error, base64, subprocess, sys
from flask import Flask, request, jsonify, session, redirect, render_template, render_template_string, Response, abort, url_for

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.environ.get("CONFIG", os.path.join(HERE, "config.json"))))
app = Flask(__name__)


class Prefix:
    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start_response):
        p = environ.get("PATH_INFO", "")
        if p.startswith("/app"):
            environ["PATH_INFO"] = p[4:] or "/"
            environ["SCRIPT_NAME"] = "/app"
        return self.wsgi(environ, start_response)


app.wsgi_app = Prefix(app.wsgi_app)
app.secret_key = CFG["session_secret"]
OPEN = os.environ.get("OPEN_MODE", "") == "1"
DAY = {"d": None, "n": 0}
TASK_CAP = int(os.environ.get("OPEN_TASK_CAP", "100")) if OPEN else int(os.environ.get("TASK_CAP", "100"))
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=True,
                  MAX_CONTENT_LENGTH=60_000_000, PERMANENT_SESSION_LIFETIME=90 * 24 * 3600)
LOCK = threading.Lock()
import base64 as _b64
from cryptography.fernet import Fernet
FERNET = Fernet(_b64.urlsafe_b64encode(hashlib.sha256(CFG["session_secret"].encode()).digest()))
CREDS_FILE = os.path.join(HERE, "creds.json")


def load_creds():
    try:
        raw = open(CREDS_FILE, "rb").read()
        return json.loads(FERNET.decrypt(raw).decode())
    except Exception:
        return []


def save_creds(items):
    data = FERNET.encrypt(json.dumps(items).encode())
    fd = os.open(CREDS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


TOKENS_FILE = os.path.join(HERE, "tokens.json")
API_SERVICES = ("github", "vercel", "cloudflare", "huggingface")


def load_skills(enabled_only=False):
    try:
        q = "SELECT name, instructions, enabled FROM skills" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY name"
        return [{"name": n, "instructions": i, "enabled": e} for n, i, e in DB.execute(q).fetchall()]
    except Exception:
        return []


SKILL_STOP = set(("the a an and or of to in for on with is are be it this that your you my me i ka ki ke hai ho "
                     "hain karo karna banao bana do de dena please mujhe mera meri ek aur ya nahi kya kaise kar").split())
ALWAYS_SKILLS = ("humanizer",)
# a few everyday words that name a domain rather than appear in the skill text
SKILL_SYN = {"photo": "image", "pic": "image", "webp": "image", "jpg": "image", "png": "image", "thumbnail": "image",
             "usd": "currency", "inr": "currency", "dollar": "currency", "rupee": "currency", "rupaye": "currency",
             "word": "docx", "excel": "spreadsheet", "sheet": "spreadsheet", "ppt": "presentation", "slides": "presentation",
             "icon": "svg", "logo": "svg", "table": "table", "map": "geocoder", "address": "geocoder", "zip": "archive"}


def pick_skills(text, skills, k=3, max_chars=4500):
    """Only the skills that match this message go into the prompt: every enabled skill on every
    turn bloated the system prompt past 40k chars and hurt answer quality."""
    msg = (text or "").lower()
    toks = {w for w in re.findall(r"[a-z0-9\u0900-\u097f]{3,}", msg) if w not in SKILL_STOP}
    scored = []
    for sk in skills:
        body = (sk["name"] + " " + sk["instructions"]).lower()
        name = sk["name"].lower()
        score = 0
        for t in toks:
            stem = t[:5] if len(t) >= 6 else t          # "convert" also matches "converting"/"conversion"
            score += min(3, body.count(stem))
            if stem in name:
                score += 3
        for t in toks:
            dom = SKILL_SYN.get(t)
            if dom and dom in name:
                score += 4
        if name in ALWAYS_SKILLS:
            score += 10
        scored.append((score, sk))
    scored.sort(key=lambda x: -x[0])
    out, total = [], 0
    for score, sk in scored:
        if score <= 0:
            continue
        if out and total + len(sk["instructions"]) > max_chars:
            break
        out.append(sk)
        total += len(sk["instructions"])
        if len(out) >= k:
            break
    return out


def skill_command(text):
    """Parse chat skill commands; returns the reply text, or None if not a skill command."""
    t = text.strip()
    m = re.match(r"(?i)^skill\s+add\s+([\w][\w -]{0,38}?)\s*[:\-]\s*(.+)$", t, re.S)
    if m:
        name, ins = m.group(1).strip().lower(), m.group(2).strip()[:800]
        if len(load_skills()) >= 200 and not any(s["name"] == name for s in load_skills()):
            return "Skill limit full hai (200). Pehle koi purani skill delete karo: 'skill delete <naam>'."
        DB.execute("INSERT INTO skills(name, instructions, enabled) VALUES(?,?,1) "
                   "ON CONFLICT(name) DO UPDATE SET instructions=excluded.instructions, enabled=1", (name, ins))
        DB.commit()
        return "Skill '%s' save ho gayi aur ON hai. Jab relevant hoga, main usse follow karunga." % name
    m = re.match(r"(?i)^skill\s+(delete|remove|hata\s*do?|mita\s*do?)\s+(.+)$", t)
    if m:
        name = m.group(2).strip().lower()
        cur = DB.execute("DELETE FROM skills WHERE name=?", (name,))
        DB.commit()
        return ("Skill '%s' delete kar di." % name) if cur.rowcount else ("'%s' naam ki koi skill nahi mili." % name)
    m = re.match(r"(?i)^skill\s+(on|off)\s+(.+)$", t)
    if m:
        on, name = m.group(1).lower() == "on", m.group(2).strip().lower()
        cur = DB.execute("UPDATE skills SET enabled=? WHERE name=?", (1 if on else 0, name))
        DB.commit()
        if not cur.rowcount: return "'%s' naam ki koi skill nahi mili." % name
        return "Skill '%s' ab %s hai." % (name, "ON" if on else "OFF")
    if re.match(r"(?i)^skills?\s*(list|dikhao|batao|kya hai)?\s*$", t):
        sk = load_skills()
        if not sk:
            return "Abhi koi skill nahi hai. Add karne ke liye: 'skill add <naam>: <instructions>' ya GitHub se 'skill import <link>'."
        lines = ["- %s (%s): %s" % (s["name"], "ON" if s["enabled"] else "OFF", s["instructions"][:80].replace("\n", " ")) for s in sk]
        return "Tumhari skills (%d):\n" % len(sk) + "\n".join(lines)
    m = re.match(r"(?i)^skill\s+import\s+(\S+)$", t)
    if m:
        try:
            return skill_import(m.group(1))
        except Exception as e:
            return "Skill import nahi hui (" + str(e)[:100] + ")."
    return None


ADMIN_SHA = os.environ.get("ADMIN_KEY_SHA", "")  # sha256 hex of Max's owner key; unset = owner mode off


def is_admin():
    """Owner link: ?key=... or the nova_admin cookie. Only on when ADMIN_KEY_SHA is set server-side."""
    if not ADMIN_SHA:
        return False
    try:
        k = request.args.get("key", "") or request.cookies.get("nova_admin", "")
    except Exception:
        return False
    return bool(k) and hmac.compare_digest(hashlib.sha256(k.encode()).hexdigest(), ADMIN_SHA)


def gh_token():
    if OPEN and not is_admin():
        return ""  # open mode without the owner key never uses a stored GitHub token
    for t in load_tokens():
        if t.get("service") == "github":
            return t.get("token") or ""
    return ""


def gh_get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "nova"}
                                 | ({"Authorization": "Bearer " + gh_token()} if gh_token() else {}))
    return urllib.request.urlopen(req, timeout=20).read()


def gh_req(url, method="GET", payload=None, timeout=25):
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, body, {"Accept": "application/vnd.github+json", "User-Agent": "nova",
                                             "Authorization": "Bearer " + gh_token(),
                                             "Content-Type": "application/json"}, method=method)
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


def gh_confirm(kind, payload, describe):
    """Two-phase confirmation: first call parks the action and asks the model to get Max's yes;
    the same call again within 10 min executes."""
    try:
        pend = json.loads(get_meta("gh_pending") or "{}")
    except Exception:
        pend = {}
    if pend.get("kind") == kind and pend.get("payload") == payload and time.time() - pend.get("t", 0) < 600:
        set_meta("gh_pending", "{}")
        return None
    set_meta("gh_pending", json.dumps({"kind": kind, "payload": payload, "t": time.time()}))
    return ("CONFIRMATION NEEDED before I do this on GitHub: " + describe +
            ". Ask Max to confirm in chat (haan/yes). When he confirms, call the SAME tool again "
            "with the EXACT same input and it will run. Do not say it is done until then.")


def gh_create_repo_tool(inp):
    if OPEN and not is_admin():
        return "GitHub write tools open mode mein band hain (security). Owner key ke bina nahi chalenge."
    parts = [p.strip() for p in inp.split("|")]
    name = re.sub(r"[^A-Za-z0-9._-]", "-", parts[0])[:80] if parts and parts[0] else ""
    if not name:
        return "input format: <repo-naam> | private/public | description (optional)"
    vis = (parts[1].lower() if len(parts) > 1 else "private")
    private = vis != "public"
    desc = parts[2] if len(parts) > 2 else ""
    gate = gh_confirm("create_repo", [name, private], "naya %s repo '%s' banana" % ("private" if private else "PUBLIC", name))
    if gate:
        return gate
    r = gh_req("https://api.github.com/user/repos", "POST",
               {"name": name, "private": private, "description": desc[:200], "auto_init": True})
    return "Repo ban gaya: %s (%s) - %s" % (r["full_name"], "private" if r["private"] else "public", r["html_url"])


def gh_write_file_tool(inp):
    if OPEN and not is_admin():
        return "GitHub write tools open mode mein band hain (security). Owner key ke bina nahi chalenge."
    parts = [p.strip() for p in inp.split(" | ")]
    if len(parts) < 3:
        return "input format: <owner>/<repo> | <file-path> | <file ka poora content>"
    repo, path, content = parts[0], parts[1].strip("/"), " | ".join(parts[2:])[:8000]
    gate = gh_confirm("write_file", [repo, path, content[:500]],
                      "'%s' mein file '%s' likhna/commit karna" % (repo, path))
    if gate:
        return gate
    sha = None
    try:
        cur = gh_req("https://api.github.com/repos/%s/contents/%s" % (repo, urllib.parse.quote(path)))
        sha = cur.get("sha")
    except Exception:
        pass
    payload = {"message": "Update %s (via Nova)" % path,
               "content": base64.b64encode(content.encode()).decode()}
    if sha:
        payload["sha"] = sha
    r = gh_req("https://api.github.com/repos/%s/contents/%s" % (repo, urllib.parse.quote(path)), "PUT", payload)
    return "File commit ho gayi: %s (%s) - %s" % (path, "updated" if sha else "new", (r.get("content") or {}).get("html_url", ""))


def gh_list_files_tool(inp):
    parts = inp.strip().strip("/").split("/", 2)
    if len(parts) < 2:
        return "input format: <owner>/<repo> ya <owner>/<repo>/<folder>"
    repo = parts[0] + "/" + parts[1]
    path = parts[2] if len(parts) > 2 else ""
    items = gh_req("https://api.github.com/repos/%s/contents/%s" % (repo, urllib.parse.quote(path)))
    if isinstance(items, dict):
        return "- %s (%d bytes)" % (items["name"], items.get("size", 0))
    return "\n".join("- %s%s (%s bytes)" % (i["name"], "/" if i["type"] == "dir" else "", i.get("size", 0))
                      for i in items[:40]) or "(empty)"


def gh_read_file_tool(inp):
    p = inp.strip().strip("/")
    parts = p.split("/", 2)
    if len(parts) < 3:
        return "input format: <owner>/<repo>/<file-path>"
    repo, path = parts[0] + "/" + parts[1], parts[2]
    r = gh_req("https://api.github.com/repos/%s/contents/%s" % (repo, urllib.parse.quote(path)))
    if r.get("encoding") == "base64":
        return base64.b64decode(r["content"]).decode("utf-8", "replace")[:3000]
    return "(file content nahi mila)"


def raw_url_for(inp):
    """Turn a GitHub repo/folder/blob/raw URL into candidate raw SKILL.md URLs."""
    u = inp.strip()
    if "raw.githubusercontent.com" in u:
        return [u]
    m = re.match(r"(?i)https?://github\.com/([\w.-]+)/([\w.-]+)(?:/(?:blob|tree)/([^/]+)(/.*)?)?/?$", u)
    if not m:
        return []
    owner, repo, branch, path = m.group(1), m.group(2).removesuffix(".git"), m.group(3) or "main", (m.group(4) or "").strip("/")
    cands = []
    if path.upper().endswith("SKILL.MD"):
        cands.append((branch, path))
    else:
        cands.append((branch, (path + "/SKILL.md").strip("/")))
        cands.append((branch, "SKILL.md"))
    return ["https://raw.githubusercontent.com/%s/%s/%s/%s" % (owner, repo, b, p) for b, p in cands]


def skill_import(url):
    """Import a Claude-format SKILL.md from a GitHub URL. Returns reply text."""
    cands = raw_url_for(url)
    if not cands:
        return "Samjha nahi - GitHub link do (repo, folder ya SKILL.md file ka)."
    body = None
    for cu in cands:
        try:
            req = urllib.request.Request(cu, headers={"User-Agent": "nova"})
            raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
            if len(raw) > 50:
                body = raw; break
        except Exception:
            continue
    if body is None:
        # private repo fallback via GitHub API
        m = re.match(r"(?i)https?://github\.com/([\w.-]+)/([\w.-]+)(?:/(?:blob|tree)/([^/]+)(/.*)?)?", url.strip())
        if m and gh_token():
            branch, path = m.group(3) or "main", (m.group(4) or "/SKILL.md").strip("/")
            if not path.upper().endswith("SKILL.MD"): path = (path + "/SKILL.md").strip("/")
            try:
                meta = json.loads(gh_get("https://api.github.com/repos/%s/%s/contents/%s?ref=%s" % (
                    m.group(1), m.group(2).removesuffix(".git"), urllib.parse.quote(path), branch)))
                body = base64.b64decode(meta["content"]).decode("utf-8", "replace")
            except Exception:
                pass
    if not body:
        return "Us link pe SKILL.md nahi mila (ya repo private hai aur GitHub token kaam nahi kiya)."
    name, desc = "", ""
    fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", body, re.S)
    if fm:
        for ln in fm.group(1).splitlines():
            if ln.lower().startswith("name:"): name = ln.split(":", 1)[1].strip()
            if ln.lower().startswith("description:"): desc = ln.split(":", 1)[1].strip()
        body = body[fm.end():]
    if not name:
        nm = re.search(r"github\.com/[\w.-]+/[\w.-]+(?:/(?:blob|tree)/[^/]+/(.+?))?/?(?:SKILL\.md)?$", url.strip(), re.I)
        name = (nm.group(1).strip("/").split("/")[-1] if nm and nm.group(1) else "imported-skill").lower()
    name = re.sub(r"[^\w -]", "", name)[:40].strip().lower() or "imported-skill"
    ins = ((desc + "\n") if desc else "") + body.strip()
    ins = ins[:5000]
    if len(load_skills()) >= 200 and not any(s["name"] == name for s in load_skills()):
        return "Skill limit full hai (200). Pehle koi purani skill delete karo."
    DB.execute("INSERT INTO skills(name, instructions, enabled) VALUES(?,?,1) "
               "ON CONFLICT(name) DO UPDATE SET instructions=excluded.instructions, enabled=1", (name, ins))
    DB.commit()
    return "Skill '%s' import ho gayi (%d chars) aur ON hai." % (name, len(ins))


def web_search_tool(query):
    """Keyless web search: Bing scrape, DDG fallback. Returns short result list text."""
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    out = []
    try:
        html = urllib.request.urlopen(urllib.request.Request(
            "https://www.bing.com/search?q=" + urllib.parse.quote(query[:200]) + "&count=10", headers=ua), timeout=15).read().decode("utf-8", "replace")
        for m in re.finditer(r'<h2><a href="(http[^"]+)"[^>]*>(.*?)</a></h2>', html, re.S):
            title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if title:
                out.append("- %s (%s)" % (title[:120], m.group(1)[:100]))
            if len(out) >= 6:
                break
    except Exception:
        pass
    if not out:
        try:
            html = urllib.request.urlopen(urllib.request.Request(
                "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query[:200]), headers=ua), timeout=15).read().decode("utf-8", "replace")
            for m in re.finditer(r'class="result__a"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>', html, re.S):
                title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
                snip = re.sub(r"<[^>]+>", "", m.group(2)).strip()
                if title:
                    out.append("- %s: %s" % (title[:120], snip[:220]))
                if len(out) >= 5:
                    break
        except Exception:
            pass
    return "\n".join(out) or "(no results)"


def github_tool(inp):
    """Small GitHub helper: search repos / list Max's repos / read a file."""
    low = inp.lower()
    try:
        if any(w in low for w in ("mere repo", "my repo", "list repo", "repos dikhao", "repo list")):
            repos = json.loads(gh_get("https://api.github.com/user/repos?per_page=20&sort=updated"))
            return "\n".join("- %s (%s)" % (r["full_name"], (r.get("description") or "")[:60]) for r in repos[:20]) or "(no repos)"
        q = re.sub(r"(?i)(github\s*(pe|par|me|mein)?\s*(search\s*)?(karo|kijiye)?)", "", inp).strip()[:120]
        res = json.loads(gh_get("https://api.github.com/search/repositories?q=" + urllib.parse.quote(q) + "&per_page=5"))
        return "\n".join("- %s ★%s: %s" % (r["full_name"], r["stargazers_count"], (r.get("description") or "")[:100])
                         for r in res.get("items", [])[:5]) or "(no repos found)"
    except Exception as e:
        return "github error: " + str(e)[:100]


def mcp_servers():
    try:
        return json.loads(get_meta("mcp_servers") or "[]")
    except Exception:
        return []


def mcp_call(url, method, params, timeout=8):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, method="POST")
    raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
    if raw.lstrip().startswith("data:") or "\ndata:" in raw:
        for ln in raw.splitlines():
            if ln.startswith("data:"):
                raw = ln[5:].strip(); break
    return json.loads(raw)


def mcp_tools_cached():
    """Return [{name, desc, server}] for all configured MCP servers, cached in meta for 10 min."""
    try:
        cache = json.loads(get_meta("mcp_tools_cache") or "{}")
        if time.time() - cache.get("t", 0) < 600:
            return cache.get("tools", [])
    except Exception:
        pass
    tools = []
    for s in mcp_servers():
        try:
            r = mcp_call(s["url"], "tools/list", {})
            for t in (r.get("result") or {}).get("tools", []):
                tools.append({"name": t["name"], "desc": (t.get("description") or "")[:120], "server": s["url"]})
        except Exception:
            continue
    try:
        set_meta("mcp_tools_cache", json.dumps({"t": time.time(), "tools": tools}))
    except Exception:
        pass
    return tools


def tm_req(path, method="GET", payload=None, tok=None):
    body = json.dumps(payload).encode() if payload is not None else None
    hdrs = {"Content-Type": "application/json", "User-Agent": "nova", "Accept": "application/json"}
    if tok:
        hdrs["Authorization"] = "Bearer " + tok
    req = urllib.request.Request("https://api.mail.tm" + path, body, hdrs, method=method)
    r = json.loads(urllib.request.urlopen(req, timeout=20).read())
    return {"hydra:member": r} if isinstance(r, list) else r


def tempmail_create_tool(inp):
    """Create a disposable inbox (mail.tm). Capped per day; one active inbox at a time."""
    try:
        st = json.loads(get_meta("tempmail_state") or "{}")
    except Exception:
        st = {}
    today = time.strftime("%Y-%m-%d")
    if st.get("day") != today:
        st = {"day": today, "creates": 0}
    if st.get("address"):
        return ("Inbox pehle se hai: %s - 'tempmail_list' se mails dekho. Naya chahiye to kal ya pehle wala use karo."
                % st["address"])
    if st.get("creates", 0) >= 30:
        return "Aaj ke 30 temp inbox ho gaye (cap). Kal phir try karo."
    dom = tm_req("/domains")["hydra:member"][0]["domain"]
    local = ("nova" + uuid.uuid4().hex[:10])[:20]
    addr = local + "@" + dom
    pw = uuid.uuid4().hex
    tm_req("/accounts", "POST", {"address": addr, "password": pw})
    tok = tm_req("/token", "POST", {"address": addr, "password": pw})["token"]
    st.update({"address": addr, "pw": pw, "token": tok, "creates": st.get("creates", 0) + 1})
    set_meta("tempmail_state", json.dumps(st))
    return ("Temp inbox ready: %s - is address se signup karo. Mails aane par 'tempmail_list' (30-60s mein aati hain), "
            "phir 'tempmail_read | <number>' se verification link/code nikalo." % addr)


def tempmail_list_tool(inp):
    try:
        st = json.loads(get_meta("tempmail_state") or "{}")
    except Exception:
        st = {}
    if not st.get("address"):
        return "Koi temp inbox nahi - pehle 'tempmail_create' chalao."
    r = tm_req("/messages", tok=st["token"])
    msgs = r.get("hydra:member", [])
    if not msgs:
        return "Inbox %s khaali hai (abhi koi mail nahi aayi)." % st["address"]
    lines = []
    for i, m in enumerate(msgs[:10], 1):
        lines.append("%d. %s | %s | %s" % (i, (m.get("from") or {}).get("address", "?"),
                                           m.get("subject", ""), m.get("createdAt", "")[:16]))
    return "Inbox %s:\n" % st["address"] + "\n".join(lines)


def tempmail_read_tool(inp):
    try:
        st = json.loads(get_meta("tempmail_state") or "{}")
    except Exception:
        st = {}
    if not st.get("address"):
        return "Koi temp inbox nahi - pehle 'tempmail_create' chalao."
    r = tm_req("/messages", tok=st["token"])
    msgs = r.get("hydra:member", [])
    try:
        idx = max(1, int(inp.strip() or "1")) - 1
    except Exception:
        idx = 0
    if idx >= len(msgs):
        return "Mail number %d nahi mila (sirf %d mails hain)." % (idx + 1, len(msgs))
    full = tm_req("/messages/" + msgs[idx]["id"], tok=st["token"])
    text = (full.get("text") or "")[:4000]
    links = [u.rstrip('.,;)!?') for u in re.findall(r"https?://[^\s<>()\[\]']+", text) if "mail.tm" not in u][:5]
    codes = re.findall(r"\b\d{4,8}\b", text)[:5]
    out = "From: %s\nSubject: %s\n%s" % ((full.get("from") or {}).get("address", "?"), full.get("subject", ""), text[:1500])
    if links:
        out += "\nLINKS: " + " ; ".join(links)
    if codes:
        out += "\nCODES: " + ", ".join(codes)
    return out


def read_url_tool(inp):
    """Fetch a page as clean markdown via Jina Reader (free, no key); falls back to a direct fetch."""
    u = inp.strip().split()[0]
    if not u.startswith("http"):
        u = "https://" + u
    try:
        req = urllib.request.Request("https://r.jina.ai/" + u, headers={"User-Agent": "nova", "X-No-Cache": "true"})
        txt = urllib.request.urlopen(req, timeout=40).read().decode("utf-8", "replace")
        if len(txt) > 200:
            return txt[:4000]
    except Exception:
        pass
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"})
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
        txt = re.sub(r"(?s)<(script|style)[^>]*>.*?</\1>", " ", html)
        txt = re.sub(r"<[^>]+>", " ", txt)
        return re.sub(r"\s+", " ", txt).strip()[:4000] or "(page khaali mila)"
    except Exception as e:
        return "page nahi khula: " + str(e)[:80]


def transcribe_audio(path):
    """Groq Whisper (free tier) audio -> text."""
    tok = groq_token()
    if not tok:
        raise ValueError("groq key nahi hai")
    boundary = uuid.uuid4().hex
    data = open(path, "rb").read()
    fname = os.path.basename(path)
    body = (b"--" + boundary.encode() + b'\r\nContent-Disposition: form-data; name="file"; filename="' + fname.encode() + b'"\r\n'
            b"Content-Type: application/octet-stream\r\n\r\n" + data + b"\r\n--" + boundary.encode() +
            b'\r\nContent-Disposition: form-data; name="model"\r\n\r\nwhisper-large-v3\r\n--' + boundary.encode() + b"--\r\n")
    req = urllib.request.Request("https://api.groq.com/openai/v1/audio/transcriptions", body,
                                 {"Authorization": "Bearer " + tok, "Content-Type": "multipart/form-data; boundary=" + boundary,
                                  "User-Agent": "Mozilla/5.0"}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=120).read()).get("text", "")


BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}


def jget(url, timeout=30):
    req = urllib.request.Request(url, headers=BROWSER_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


WMO = {0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
       66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
       80: "light showers", 81: "showers", 82: "heavy showers", 85: "snow showers", 86: "snow showers",
       95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def geocode_city(name):
    q = urllib.parse.quote((name or "").strip() or "Delhi")
    g = jget("https://geocoding-api.open-meteo.com/v1/search?name=%s&count=1&language=en" % q)
    return (g.get("results") or [None])[0]


def weather_tool(inp):
    r0 = geocode_city(inp)
    if not r0:
        return "City nahi mili: " + (inp or "")
    w = jget("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
             "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
             "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&timezone=auto&forecast_days=1"
             % (r0["latitude"], r0["longitude"]))
    c, d = w["current"], w["daily"]
    return ("%s, %s: %s°C (feels %s°C), %s, humidity %s%%, wind %s km/h. Aaj: max %s°C, min %s°C, rain chance %s%%."
            % (r0["name"], r0.get("country", ""), c["temperature_2m"], c["apparent_temperature"],
               WMO.get(c.get("weather_code"), "?"), c["relative_humidity_2m"], c["wind_speed_10m"],
               d["temperature_2m_max"][0], d["temperature_2m_min"][0], d["precipitation_probability_max"][0]))


def currency_tool(inp):
    m = re.match(r"(?i)^\s*([\d.,]+)?\s*([a-z]{3})\s*(?:to|in|->|=|mein|me)?\s*([a-z]{3})\s*$", (inp or "").strip())
    if not m:
        return "Format: 100 USD to INR (ya sirf USD INR)"
    amt = float((m.group(1) or "1").replace(",", ""))
    frm, to = m.group(2).upper(), m.group(3).upper()
    d = jget("https://api.frankfurter.app/latest?amount=%s&from=%s&to=%s" % (amt, frm, to))
    rate = (d.get("rates") or {}).get(to)
    if rate is None:
        return "Currency pair nahi mila: %s -> %s" % (frm, to)
    return "%s %s = %s %s (ECB rate, %s)" % (amt, frm, round(rate, 2), to, d.get("date"))


def wiki_tool(inp):
    q = urllib.parse.quote((inp or "").strip().replace(" ", "_"))
    for lang in ("en", "hi"):
        try:
            d = jget("https://%s.wikipedia.org/api/rest_v1/page/summary/%s" % (lang, q))
            if d.get("extract"):
                return ("[%s wiki] " % lang) + d["extract"][:900]
        except Exception:
            pass
    return "Wikipedia pe nahi mila: " + (inp or "")


def dict_tool(inp):
    w = urllib.parse.quote((inp or "").strip().lower().split(" ")[0] if inp else "")
    if not w:
        return "Konsa word?"
    d = jget("https://api.dictionaryapi.dev/api/v2/entries/en/" + w)
    if not isinstance(d, list) or not d:
        return "Definition nahi mili: " + (inp or "")
    e = d[0]
    out = [e.get("word", "")]
    for m in (e.get("meanings") or [])[:2]:
        defs = m.get("definitions") or []
        if defs:
            out.append("- (%s) %s" % (m.get("partOfSpeech", ""), defs[0].get("definition", "")))
            if defs[0].get("example"):
                out.append("  ex: " + defs[0]["example"])
    return "\n".join(out)[:700]


def time_tool(inp):
    r0 = geocode_city(inp)
    if not r0:
        return "City nahi mili: " + (inp or "")
    import datetime as dtmod
    from zoneinfo import ZoneInfo
    now = dtmod.datetime.now(ZoneInfo(r0.get("timezone") or "UTC"))
    return "%s, %s: %s (%s)" % (r0["name"], r0.get("country", ""), now.strftime("%I:%M %p, %A %d %b %Y"), r0.get("timezone"))


def calc_tool(inp):
    import ast, operator
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
           ast.USub: operator.neg, ast.UAdd: operator.pos}
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
            return ops[type(node.op)](ev(node.operand))
        raise ValueError("unsupported")
    expr = re.sub(r"[^0-9+\-*/().% ]", "", (inp or ""))
    if not expr.strip():
        return "Kya calculate karoon? (jaise 45*12+340)"
    val = ev(ast.parse(expr, mode="eval"))
    return "%s = %s" % (expr.strip(), round(val, 6) if isinstance(val, float) else val)


COINS = {"btc": "bitcoin", "eth": "ethereum", "sol": "solana", "doge": "dogecoin", "xrp": "ripple",
         "ada": "cardano", "bnb": "binancecoin", "usdt": "tether", "matic": "matic-network", "shib": "shiba-inu"}


def crypto_tool(inp):
    q = (inp or "bitcoin").strip().lower().split(" ")[0]
    cid = COINS.get(q, q)
    d = jget("https://api.coingecko.com/api/v3/simple/price?ids=%s&vs_currencies=usd,inr&include_24hr_change=true" % cid)
    row = d.get(cid)
    if not row:
        return "Coin nahi mila: " + q
    ch = row.get("usd_24h_change")
    return "%s: $%s / ₹%s (24h: %s%.1f%%)" % (cid, row["usd"], row["inr"], "+" if (ch or 0) >= 0 else "", ch or 0)


def gen_qr(text):
    url = ("https://api.qrserver.com/v1/create-qr-code/?size=512x512&margin=16&qzone=1&data="
           + urllib.parse.quote(text[:900]))
    req = urllib.request.Request(url, headers=BROWSER_UA)
    data = urllib.request.urlopen(req, timeout=60).read()
    if len(data) < 500:
        raise ValueError("QR service returned an error")
    return data


def _json_get(url, headers=None, timeout=20):
    h = dict(BROWSER_UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


UNIT_FACTORS = {
    "length": {"mm": 0.001, "millimeter": 0.001, "millimetre": 0.001, "cm": 0.01, "centimeter": 0.01,
               "m": 1, "meter": 1, "metre": 1, "km": 1000, "kilometer": 1000, "kilometre": 1000,
               "inch": 0.0254, "inches": 0.0254, "in": 0.0254, "ft": 0.3048, "foot": 0.3048,
               "feet": 0.3048, "yard": 0.9144, "yards": 0.9144, "yd": 0.9144, "mile": 1609.344,
               "miles": 1609.344, "mi": 1609.344, "nmi": 1852},
    "mass": {"mg": 1e-06, "g": 0.001, "gram": 0.001, "kg": 1, "kilo": 1, "kilogram": 1, "tonne": 1000,
             "ton": 1000, "quintal": 100, "lb": 0.45359237, "lbs": 0.45359237, "pound": 0.45359237,
             "oz": 0.028349523125, "ounce": 0.028349523125},
    "volume": {"ml": 0.001, "l": 1, "litre": 1, "liter": 1, "gallon": 3.785411784, "gal": 3.785411784,
               "quart": 0.946352946, "pint": 0.473176473, "cup": 0.2365882365, "tbsp": 0.0147867648,
               "tsp": 0.00492892159, "m3": 1000},
    "area": {"sqm": 1, "m2": 1, "sqft": 0.09290304, "ft2": 0.09290304, "sqyd": 0.83612736,
             "acre": 4046.8564224, "hectare": 10000, "ha": 10000, "sqkm": 1000000.0, "km2": 1000000.0,
             "sqin": 0.00064516},
    "speed": {"ms": 1, "mps": 1, "kmh": 0.277777778, "kph": 0.277777778, "mph": 0.44704,
              "knot": 0.514444, "knots": 0.514444, "kt": 0.514444},
    "data": {"byte": 1, "bytes": 1, "b": 1, "kb": 1000, "mb": 1000000.0, "gb": 1000000000.0,
             "tb": 1000000000000.0, "kib": 1024, "mib": 1048576, "gib": 1073741824, "tib": 1099511627776},
    "time": {"sec": 1, "second": 1, "s": 1, "min": 60, "minute": 60, "hour": 3600, "hr": 3600,
             "day": 86400, "week": 604800},
}
TEMP_UNITS = {"c": 1, "celsius": 1, "centigrade": 1, "f": 1, "fahrenheit": 1, "k": 1, "kelvin": 1}


def _norm_unit(u):
    u = re.sub(r"\b(degrees?|deg)\b", " ", u.lower())
    return re.sub(r"[^a-z0-9]", "", u)


def _to_celsius(v, u):
    if u in ("c", "celsius", "centigrade"):
        return v
    if u in ("f", "fahrenheit"):
        return (v - 32) * 5.0 / 9.0
    return v - 273.15


def _from_celsius(c, u):
    if u in ("c", "celsius", "centigrade"):
        return c
    if u in ("f", "fahrenheit"):
        return c * 9.0 / 5.0 + 32
    return c + 273.15


def units_tool(inp):
    s = (inp or "").strip().lower()
    if not s:
        return "Jaise likho: 10 km to miles, 5 kg in lb, 100 f to c"
    num = re.search(r"-?\d+(?:\.\d+)?", s)
    if not num:
        return "Number nahi mila. Jaise: 10 km to miles"
    val = float(num.group(0))
    rest = s[num.end():]
    m = re.search(r"([a-z0-9 ]+?)\s*(?:->|=>|=|\bto\b|\bin\b|\binto\b)\s*([a-z0-9 ]+)", rest)
    if m:
        u1, u2 = m.group(1), m.group(2)
    else:
        toks = [t for t in re.split(r"[\s,]+", rest.strip()) if t]
        if len(toks) < 2:
            return "Do units chahiye. Jaise: 10 km to miles"
        u1, u2 = toks[0], toks[-1]
    a, b = _norm_unit(u1), _norm_unit(u2)
    if a in TEMP_UNITS and b in TEMP_UNITS:
        out = _from_celsius(_to_celsius(val, a), b)
        return "%.6g %s = %.6g %s" % (val, u1.strip(), out, u2.strip())
    for dim, table in UNIT_FACTORS.items():
        if a in table and b in table:
            out = val * table[a] / table[b]
            return "%.6g %s = %.6g %s (%s)" % (val, u1.strip(), out, u2.strip(), dim)
    return "Ye units samajh nahi aaye (%s -> %s). Length, weight, volume, area, speed, data, time, temperature chalta hai." % (u1.strip(), u2.strip())


def _add_months(d, n):
    import calendar, datetime as dtmod
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return dtmod.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def dates_tool(inp):
    import datetime as dtmod
    s = (inp or "").strip().lower()
    if not s:
        return "Jaise likho: 2026-01-07 to 2026-12-25, ya today + 45 days, ya age 2005-01-07"
    today = dtmod.date.today()

    def parse_date(tok):
        tok = tok.strip()
        if tok in ("today", "aaj", "now"):
            return today
        if tok in ("tomorrow", "kal"):
            return today + dtmod.timedelta(days=1)
        if tok in ("yesterday",):
            return today - dtmod.timedelta(days=1)
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", tok)
        if m:
            return dtmod.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.fullmatch(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", tok)
        if m:
            return dtmod.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        return None

    toks = re.findall(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|today|aaj|tomorrow|yesterday", s)
    ds = [d for d in (parse_date(t) for t in toks) if d]
    if "age" in s and ds:
        d0 = ds[0]
        y = today.year - d0.year - ((today.month, today.day) < (d0.month, d0.day))
        anchor = _add_months(d0, y * 12)
        mth = (today.year - anchor.year) * 12 + (today.month - anchor.month)
        if today.day < anchor.day:
            mth -= 1
        anchor = _add_months(anchor, mth)
        dd = (today - anchor).days
        return "Age on %s (%s): %d years, %d months, %d days" % (today.isoformat(), today.strftime("%A"), y, mth, dd)
    if len(ds) >= 2:
        d1, d2 = ds[0], ds[1]
        n = (d2 - d1).days
        weeks = n / 7.0
        return "%s (%s) se %s (%s) tak: %d din (%.1f hafte, %.1f mahine)" % (
            d1.isoformat(), d1.strftime("%A"), d2.isoformat(), d2.strftime("%A"), n, weeks, n / 30.44)
    if ds:
        d1 = ds[0]
        off = re.search(r"([+-])\s*(\d+)\s*(day|din|week|hafta|month|mahina|year|saal)s?", s)
        if off:
            sign = -1 if off.group(1) == "-" else 1
            n = int(off.group(2)) * sign
            unit = off.group(3)
            if unit.startswith(("day", "din")):
                d2 = d1 + dtmod.timedelta(days=n)
            elif unit.startswith(("week", "hafta")):
                d2 = d1 + dtmod.timedelta(weeks=n)
            elif unit.startswith(("month", "mahina")):
                d2 = d1 + dtmod.timedelta(days=round(n * 30.44))
            else:
                d2 = d1 + dtmod.timedelta(days=round(n * 365.25))
            return "%s %+d %s = %s (%s)" % (d1.isoformat(), n, unit, d2.isoformat(), d2.strftime("%A"))
        delta = (d1 - today).days
        rel = "aaj se %d din baad" % delta if delta >= 0 else "aaj se %d din pehle" % -delta
        return "%s = %s, weekday %s (%s)" % (d1.isoformat(), d1.strftime("%d %B %Y"), d1.strftime("%A"), rel)
    return "Date nahi mili. Jaise: 2026-01-07 to 2026-12-25"


def dns_tool(inp):
    parts = (inp or "").strip().split()
    if not parts:
        return "Domain chahiye. Jaise: example.com MX"
    dom = re.sub(r"^https?://", "", parts[0].lower()).split("/")[0]
    rtype = parts[1].upper() if len(parts) > 1 else "A"
    if rtype not in ("A", "AAAA", "MX", "NS", "TXT", "CNAME", "SOA", "CAA"):
        rtype = "A"
    try:
        d = _json_get("https://cloudflare-dns.com/dns-query?name=%s&type=%s" % (urllib.parse.quote(dom), rtype),
                      {"Accept": "application/dns-json"})
    except Exception as e:
        return "DNS lookup fail: " + str(e)[:80]
    ans = d.get("Answer") or []
    if not ans:
        return "%s ka %s record nahi mila (status %s)" % (dom, rtype, d.get("Status"))
    out = ["%s %s records:" % (dom, rtype)]
    for a in ans[:8]:
        out.append("- " + str(a.get("data"))[:200])
    return "\n".join(out)


_RDAP_CACHE = {}


def _rdap_base(tld):
    if not _RDAP_CACHE:
        try:
            boot = _json_get("https://data.iana.org/rdap/dns.json", timeout=20)
            for svc in boot.get("services") or []:
                for t in svc[0]:
                    for u in svc[1]:
                        if u.startswith("https"):
                            _RDAP_CACHE.setdefault(t, u.rstrip("/"))
                            break
        except Exception:
            pass
    return _RDAP_CACHE.get(tld, "")


def rdap_tool(inp):
    dom = re.sub(r"^https?://", "", (inp or "").strip().split(" ")[0].lower()).split("/")[0]
    if not dom or "." not in dom:
        return "Domain chahiye. Jaise: example.com"
    tld = dom.rsplit(".", 1)[1]
    d = None
    base = _rdap_base(tld)
    for url in ([base + "/domain/" + urllib.parse.quote(dom)] if base else []) + \
               ["https://rdap.org/domain/" + urllib.parse.quote(dom)]:
        try:
            d = _json_get(url, {"Accept": "application/rdap+json"}, timeout=25)
            break
        except Exception as e:
            last = str(e)[:80]
    if not d:
        return "Domain info nahi mili (%s): %s" % (dom, locals().get("last", "no rdap server"))
    import datetime as dtmod
    out = [dom]
    for e in d.get("events") or []:
        act = e.get("eventAction")
        if act in ("registration", "expiration", "last changed"):
            out.append("%s: %s" % (act, str(e.get("eventDate"))[:10]))
    for ent in d.get("entities") or []:
        if "registrar" in (ent.get("roles") or []):
            v = ent.get("vcardArray") or []
            if len(v) > 1:
                for item in v[1]:
                    if item and item[0] == "fn":
                        out.append("registrar: " + str(item[3])[:80])
    for e in d.get("events") or []:
        if e.get("eventAction") == "registration":
            try:
                d0 = dtmod.date.fromisoformat(str(e.get("eventDate"))[:10])
                age = (dtmod.date.today() - d0).days
                out.append("age: %d din (%.1f saal)" % (age, age / 365.25))
            except Exception:
                pass
    st = d.get("status")
    if st:
        out.append("status: " + ", ".join(st[:4]))
    return "\n".join(out)


def news_tool(inp):
    import xml.etree.ElementTree as ET
    q = (inp or "").strip()
    if q:
        url = "https://news.google.com/rss/search?q=%s&hl=en-IN&gl=IN&ceid=IN:en" % urllib.parse.quote(q)
    else:
        url = "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en"
    try:
        req = urllib.request.Request(url, headers=BROWSER_UA)
        raw = urllib.request.urlopen(req, timeout=25).read()
    except Exception as e:
        return "News fetch fail: " + str(e)[:80]
    try:
        root = ET.fromstring(raw)
    except Exception as e:
        return "News parse fail: " + str(e)[:80]
    items = root.findall(".//item")[:6]
    if not items:
        return "Koi news nahi mili: " + (q or "top stories")
    out = ["Top news" + (" (" + q + ")" if q else "") + ":"]
    for it in items:
        title = (it.findtext("title") or "").strip()
        when = (it.findtext("pubDate") or "")[:16]
        out.append("- " + title[:160] + ("  [" + when + "]" if when else ""))
    return "\n".join(out)


_EN_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
            "fifteen sixteen seventeen eighteen nineteen").split()
_EN_TENS = ["", ""] + "twenty thirty forty fifty sixty seventy eighty ninety".split()
_HI_ONES = ("शून्य एक दो तीन चार पाँच छह सात आठ नौ दस ग्यारह बारह तेरह चौदह पंद्रह सोलह सत्रह अठारह उन्नीस").split()
_HI_TENS = {20: "बीस", 30: "तीस", 40: "चालीस", 50: "पचास", 60: "साठ", 70: "सत्तर", 80: "अस्सी", 90: "नब्बे"}
_HI_21_99 = {
    21: "इक्कीस", 22: "बाईस", 23: "तेईस", 24: "चौबीस", 25: "पच्चीस", 26: "छब्बीस", 27: "सत्ताईस", 28: "अट्ठाईस", 29: "उनतीस",
    31: "इकतीस", 32: "बत्तीस", 33: "तैंतीस", 34: "चौंतीस", 35: "पैंतीस", 36: "छत्तीस", 37: "सैंतीस", 38: "अड़तीस", 39: "उनतालीस",
    41: "इकतालीस", 42: "बयालीस", 43: "तैंतालीस", 44: "चवालीस", 45: "पैंतालीस", 46: "छियालीस", 47: "सैंतालीस", 48: "अड़तालीस", 49: "उनचास",
    51: "इक्यावन", 52: "बावन", 53: "तिरेपन", 54: "चौवन", 55: "पचपन", 56: "छप्पन", 57: "सत्तावन", 58: "अट्ठावन", 59: "उनसठ",
    61: "इकसठ", 62: "बासठ", 63: "तिरसठ", 64: "चौंसठ", 65: "पैंसठ", 66: "छियासठ", 67: "सड़सठ", 68: "अड़सठ", 69: "उनहत्तर",
    71: "इकहत्तर", 72: "बहत्तर", 73: "तिहत्तर", 74: "चौहत्तर", 75: "पचहत्तर", 76: "छिहत्तर", 77: "सतहत्तर", 78: "अठहत्तर", 79: "उन्यासी",
    81: "इक्यासी", 82: "बयासी", 83: "तिरासी", 84: "चौरासी", 85: "पचासी", 86: "छियासी", 87: "सत्तासी", 88: "अट्ठासी", 89: "नवासी",
    91: "इक्यानवे", 92: "बानवे", 93: "तिरानवे", 94: "चौरानवे", 95: "पंचानवे", 96: "छियानवे", 97: "सत्तानवे", 98: "अट्ठानवे", 99: "निन्यानवे",
}


def _en_below100(n):
    if n < 20:
        return _EN_ONES[n]
    return _EN_TENS[n // 10] + ("-" + _EN_ONES[n % 10] if n % 10 else "")


def _en_below1000(n):
    if n < 100:
        return _en_below100(n)
    rest = n % 100
    return _EN_ONES[n // 100] + " hundred" + (" " + _en_below100(rest) if rest else "")


def _en_words(n):
    if n == 0:
        return "zero"
    parts = []
    for div, name in ((10 ** 7, "crore"), (10 ** 5, "lakh"), (1000, "thousand")):
        q, n = divmod(n, div)
        if q:
            parts.append((_en_words(q) if div >= 10 ** 5 else _en_below1000(q)) + " " + name)
    if n:
        parts.append(_en_below1000(n))
    return " ".join(parts)


def _hi_below100(n):
    if n < 20:
        return _HI_ONES[n]
    if n % 10 == 0:
        return _HI_TENS[n]
    return _HI_21_99.get(n) or (_HI_TENS[n - n % 10] + " " + _HI_ONES[n % 10])


def _hi_words(n):
    if n == 0:
        return "शून्य"
    parts = []
    for div, name in ((10 ** 7, "करोड़"), (10 ** 5, "लाख"), (1000, "हज़ार"), (100, "सौ")):
        q, n = divmod(n, div)
        if q:
            parts.append((_hi_words(q) if div >= 10 ** 5 else _hi_below100(q)) + " " + name)
    if n:
        parts.append(_hi_below100(n))
    return " ".join(parts)


def audio_tool(inp):
    q = (inp or "").strip()
    if not q:
        return "Kya audio dhoondhun? (jaise: rain ambience, footsteps on gravel, whoosh)"
    url = ("https://api.openverse.org/v1/audio/?q=%s&page_size=5&license_type=all-cc"
           % urllib.parse.quote(q[:120]))
    d = _json_get(url)
    res = d.get("results") or []
    if not res:
        return "Openverse pe is query ke liye kuch nahi mila: " + q
    out = ["Openverse audio (%s results, CC licensed - credit dena zaroori):" % d.get("result_count", len(res))]
    for r in res[:5]:
        dur = r.get("duration") or 0
        out.append("- %s | %s | %s %s | %s | %ss\n  %s" % (
            (r.get("title") or "untitled")[:70],
            (r.get("creator") or "unknown")[:40],
            (r.get("license") or "").upper(), r.get("license_version") or "",
            (r.get("provider") or ""),
            round(dur / 1000.0, 1) if dur else "?",
            r.get("url") or ""))
    return "\n".join(out)


def numwords_tool(inp):
    s0 = (inp or "").strip()
    if not s0:
        return "Number do. Jaise: 1234567 ya 2500 rupees hindi"
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", s0)
    if not m:
        return "Number nahi mila"
    raw = m.group(0).replace(",", "")
    try:
        val = float(raw)
    except ValueError:
        return "Number samajh nahi aaya: " + raw
    hindi = bool(re.search(r"hindi|हिंदी|हिन्दी", s0.lower()))
    rupees = bool(re.search(r"rupee|rupaye|rs\b|₹|amount|paisa", s0.lower()))
    whole = int(abs(val))
    frac = int(round((abs(val) - whole) * 100))
    if hindi:
        out = _hi_words(whole)
        if rupees:
            out = out + " रुपये"
        if frac:
            out = out + (" और " + _hi_below100(frac) + " पैसे" if rupees else " दशमलव " + _hi_below100(frac))
    else:
        out = _en_words(whole)
        if rupees:
            out = out + " rupees"
        if frac:
            out = out + (" and " + _en_below100(frac) + " paise" if rupees else " point " + _en_below100(frac))
    if val < 0:
        out = ("minus " if not hindi else "ऋण ") + out
    return "%s = %s" % (raw, out)


def pincode_tool(inp):
    pin = re.sub(r"\D", "", inp or "")
    if len(pin) != 6:
        return "6-digit PIN code do. Jaise: 110001"
    try:
        d = _json_get("https://api.postalpincode.in/pincode/" + pin, timeout=25)
    except Exception as e:
        return "PIN lookup fail: " + str(e)[:80]
    if not isinstance(d, list) or not d or str(d[0].get("Status")).lower() != "success":
        return "PIN " + pin + " ka data nahi mila"
    po = d[0].get("PostOffice") or []
    if not po:
        return "PIN " + pin + " ka data nahi mila"
    p0 = po[0]
    names = sorted({x.get("Name", "") for x in po if x.get("Name")})[:8]
    out = ["PIN %s: %s, %s" % (pin, p0.get("District", ""), p0.get("State", "")),
           "division: " + str(p0.get("Division", "")) + ", region: " + str(p0.get("Region", "")),
           "areas: " + ", ".join(names)]
    return "\n".join(out)


def ifsc_tool(inp):
    code = re.sub(r"[^A-Za-z0-9]", "", inp or "").upper()
    if len(code) != 11:
        return "11-character IFSC code do. Jaise: HDFC0000123"
    try:
        d = _json_get("https://ifsc.razorpay.com/" + code, timeout=25)
    except Exception as e:
        return "IFSC " + code + " nahi mila (" + str(e)[:60] + ")"
    if not isinstance(d, dict) or not d.get("BANK"):
        return "IFSC " + code + " nahi mila"
    return "\n".join([code + ": " + str(d.get("BANK", "")),
                       "branch: " + str(d.get("BRANCH", "")),
                       "address: " + str(d.get("ADDRESS", ""))[:160],
                       "city: " + str(d.get("CITY", "")) + ", " + str(d.get("STATE", "")),
                       "contact: " + str(d.get("CONTACT", ""))])


def run_tool(name, inp):
    if name == "web_search":
        return web_search_tool(inp)
    if name == "github":
        return github_tool(inp)
    if name == "github_create_repo":
        return gh_create_repo_tool(inp)
    if name == "github_write_file":
        return gh_write_file_tool(inp)
    if name == "github_list_files":
        return gh_list_files_tool(inp)
    if name == "github_read_file":
        return gh_read_file_tool(inp)
    if name == "tempmail_create":
        return tempmail_create_tool(inp)
    if name == "tempmail_list":
        return tempmail_list_tool(inp)
    if name == "tempmail_read":
        return tempmail_read_tool(inp)
    if name == "read_url":
        return read_url_tool(inp)
    if name == "weather":
        return weather_tool(inp)
    if name == "currency":
        return currency_tool(inp)
    if name == "wiki":
        return wiki_tool(inp)
    if name == "dictionary":
        return dict_tool(inp)
    if name == "worldtime":
        return time_tool(inp)
    if name == "calc":
        return calc_tool(inp)
    if name == "crypto":
        return crypto_tool(inp)
    if name == "units":
        return units_tool(inp)
    if name == "dates":
        return dates_tool(inp)
    if name == "dns":
        return dns_tool(inp)
    if name == "rdap":
        return rdap_tool(inp)
    if name == "news":
        return news_tool(inp)
    if name == "audio":
        return audio_tool(inp)
    if name == "numwords":
        return numwords_tool(inp)
    if name == "pincode":
        return pincode_tool(inp)
    if name == "ifsc":
        return ifsc_tool(inp)
    for t in mcp_tools_cached():
        if t["name"] == name:
            try:
                args = json.loads(inp) if inp.strip().startswith("{") else {"input": inp, "query": inp}
            except Exception:
                args = {"input": inp}
            r = mcp_call(t["server"], "tools/call", {"name": name, "arguments": args})
            content = ((r.get("result") or {}).get("content") or [])
            txt = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
            return txt[:2500] or json.dumps(r.get("result"))[:2500]
    return "unknown tool: " + name


def mcp_command(text):
    t = text.strip()
    m = re.match(r"(?i)^mcp\s+add\s+(\S+)\s+(https?://\S+)$", t)
    if m:
        sv = [s for s in mcp_servers() if s["name"] != m.group(1).lower()]
        sv.append({"name": m.group(1).lower(), "url": m.group(2)})
        set_meta("mcp_servers", json.dumps(sv)); set_meta("mcp_tools_cache", "{}")
        try:
            n = len(mcp_tools_cached())
            return "MCP server '%s' add ho gaya - %d tools mile." % (m.group(1).lower(), n)
        except Exception:
            return "MCP server '%s' add ho gaya, par tools/list fail hua - URL check karo." % m.group(1).lower()
    m = re.match(r"(?i)^mcp\s+(remove|delete|hata\s*do?)\s+(\S+)$", t)
    if m:
        sv = [s for s in mcp_servers() if s["name"] != m.group(2).lower()]
        set_meta("mcp_servers", json.dumps(sv)); set_meta("mcp_tools_cache", "{}")
        return "MCP server '%s' hata diya." % m.group(2).lower()
    if re.match(r"(?i)^mcp\s*(list|dikhao)?$", t):
        sv = mcp_servers()
        if not sv:
            return "Koi MCP server nahi. Add: 'mcp add <naam> <url>'."
        return "MCP servers:\n" + "\n".join("- %s: %s" % (s["name"], s["url"]) for s in sv)
    return None


CHAT_MODELS = {
    "ultra": "nvidia/nemotron-3-ultra-550b-a55b",
    "lightning": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "nano": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "kimi": "moonshotai/kimi-k3.1-pro",
    "mistral": "mistralai/mistral-large-4-1t-a52b",
}


def chat_model():
    return get_meta("chat_model") or TEXT_MODEL


def model_command(text):
    t = text.strip()
    if re.match(r"(?i)^models?\s*(list|dikhao|batao|kya hai)?\s*$", t):
        cur = chat_model()
        lines = ["- %s (%s)%s" % (a, m, "  <- abhi yeh chal raha hai" if m == cur else "") for a, m in CHAT_MODELS.items()]
        return "Chat models:\n" + "\n".join(lines) + "\nBadalne ke liye: 'model <naam>' jaise 'model lightning'."
    m = re.match(r"(?i)^model\s+(\w[\w-]*)$", t)
    if m:
        a = m.group(1).lower()
        if a not in CHAT_MODELS:
            return "'%s' model nahi hai. 'model list' se options dekho." % a
        set_meta("chat_model", CHAT_MODELS[a])
        return "Chat model ab '%s' (%s). Agla reply isi se aayega. 'model ultra' se wapas default." % (a, CHAT_MODELS[a])
    return None


def load_tokens():
    try:
        raw = open(TOKENS_FILE, "rb").read()
        return json.loads(FERNET.decrypt(raw).decode())
    except Exception:
        return []


def save_tokens(items):
    data = FERNET.encrypt(json.dumps(items).encode())
    fd = os.open(TOKENS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)

STATE = {"messages": [], "job": None, "shot": None, "shot_n": 0, "shot_id": 0, "shots": {}, "ask": None, "cmds": [], "status": "idle", "n": 0}

# Parallel browser jobs: up to JOB_CAP run at once (mixed chromium/obscura).
# JOBS[job_id] holds each job's own state; STATE["job"] is just the job the live UI view follows.
JOBS = {}
JOB_CAP = int(os.environ.get("JOB_CAP", "3"))
ENGINES = ("chromium", "obscura")
ENGINE_NAMES = ("chromium", "firefox", "webkit", "obscura", "browseruse")
ENGINE_ALIASES = {"chromium": ("chrome",), "webkit": ("safari",), "browseruse": ("browser-use", "browser use")}


def active_j():
    j = STATE.get("job")
    return JOBS.get(j) if j else None


def running_jobs():
    return {x: s for x, s in JOBS.items() if s["status"] != "done"}


def prune_jobs():
    for x in [x for x, s in JOBS.items() if s["status"] == "done" and time.time() - s.get("t", 0) > 21600]:
        if STATE.get("job") != x:
            JOBS.pop(x, None)


def reap_stale():
    """Mark jobs with no runner event for 12 min as done; returns reaped task names."""
    reaped = []
    with LOCK:
        for x, s in JOBS.items():
            if s["status"] != "done" and time.time() - s.get("t", 0) > 720:
                s["status"] = "done"; s["ask"] = None
                reaped.append(s["task"][:60])
                if STATE.get("job") == x:
                    STATE["job"] = next((y for y, o in JOBS.items() if o["status"] != "done"), None)
    return reaped

DB = sqlite3.connect(os.path.join(HERE, "memory.db"), check_same_thread=False)
DB.execute("CREATE TABLE IF NOT EXISTS messages(i INTEGER PRIMARY KEY, role TEXT, text TEXT, shot INTEGER, t INTEGER)")
DB.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
DB.execute("CREATE TABLE IF NOT EXISTS skills(name TEXT PRIMARY KEY, instructions TEXT, enabled INTEGER DEFAULT 1)")
DB.execute("CREATE TABLE IF NOT EXISTS captcha_events(i INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT, kind TEXT, url TEXT, t INTEGER)")
DB.execute("CREATE TABLE IF NOT EXISTS job_checkpoints(job TEXT PRIMARY KEY, task TEXT, url TEXT, engine TEXT, t INTEGER)")
try:
    DB.execute("ALTER TABLE messages ADD COLUMN data TEXT")
except Exception:
    pass


def get_meta(k, default=""):
    r = DB.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def set_meta(k, v):
    DB.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    DB.commit()


def load_state():
    try:
        rows = DB.execute("SELECT i,role,text,shot,t,data FROM messages ORDER BY i DESC LIMIT 200").fetchall()
        rows.reverse()
        for i, role, text, shot, t, data in rows:
            m = {"i": i, "role": role, "text": text, "t": t}
            if shot: m["shot"] = shot
            if data: m["data"] = data
            STATE["messages"].append(m)
        if rows: STATE["n"] = rows[-1][0]
    except Exception:
        pass


load_state()
FAILS = {}


def rel(loc):
    r = Response("", status=302); r.headers["Location"] = loc; return r


def check_pw(pw):
    salt, h = CFG["pw_hash"].split("$")
    d = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32).hex()
    return hmac.compare_digest(d, h)


def authed():
    return OPEN or session.get("ok") is True


def need_login(f):
    def w(*a, **k):
        if not authed():
            return (jsonify(error="login"), 401) if "/api/" in request.path else rel("login")
        return f(*a, **k)
    w.__name__ = f.__name__
    return w


def csrf_ok():
    return OPEN or hmac.compare_digest(request.headers.get("X-CSRF", ""), session.get("csrf", "x"))


def add(role, text, shot=None, data=None, vid=None, story=None, dl=None):
    with LOCK:
        STATE["n"] += 1
        m = {"i": STATE["n"], "role": role, "text": text, "t": int(time.time())}
        if shot: m["shot"] = shot
        if vid: m["vid"] = vid
        if story: m["story"] = story
        if dl: m["dl"] = dl
        if data: m["data"] = data
        STATE["messages"].append(m)
        STATE["messages"] = STATE["messages"][-200:]
        try:
            DB.execute("INSERT INTO messages(i,role,text,shot,t,data) VALUES(?,?,?,?,?,?)",
                       (m["i"], role, text[:6000], shot, m["t"], (data or "")[:8000]))
            DB.execute("DELETE FROM messages WHERE i < ?", (STATE["n"] - 500,))
            DB.commit()
        except Exception:
            pass


@app.after_request
def hdr(r):
    r.headers["X-Frame-Options"] = "SAMEORIGIN"; r.headers["X-Content-Type-Options"] = "nodeny" if False else "nosniff"
    r.headers["Cache-Control"] = "no-store"; r.headers["Referrer-Policy"] = "no-referrer"
    return r


@app.route("/login", methods=["GET", "POST"])
def login():
    if OPEN:
        return rel("./")
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    now = time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 600]
    if request.method == "POST":
        if len(FAILS[ip]) >= 5:
            return render_template("login.html", err="Too many tries. Wait 10 minutes."), 429
        if hmac.compare_digest(request.form.get("user", ""), CFG["user"]) and check_pw(request.form.get("password", "")):
            session.clear(); session.permanent = True; session["ok"] = True; session["csrf"] = secrets.token_hex(16)
            return rel("./")
        FAILS[ip].append(now); time.sleep(1)
        return render_template("login.html", err="Wrong username or password."), 401
    return render_template("login.html", err="")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear(); return rel("login")


@app.route("/")
def index():
    key = request.args.get("key")
    if key is not None:
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        now = time.time()
        FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 600]
        if len(FAILS[ip]) >= 5:
            return render_template("login.html", err="Too many tries. Wait 10 minutes."), 429
        ok = any(hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), h) for h in CFG.get("magic_sha", []))
        if ok:
            session.clear(); session.permanent = True; session["ok"] = True; session["csrf"] = secrets.token_hex(16)
            return rel("./")
        FAILS[ip].append(now); time.sleep(1)
        return rel("login")
    if not authed():
        return rel("login")
    return render_template("index.html", csrf=session.get("csrf", "open"), open_mode=OPEN)


def dispatch(job_id, task, history, engine="chromium"):
    body = json.dumps({"ref": "main", "inputs": {"job_id": job_id, "task": task[:4000], "history": history[-6000:], "engine": engine}}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{CFG['repo']}/actions/workflows/task.yml/dispatches", body,
                                 {"Authorization": "Bearer " + CFG["gh_token"], "Accept": "application/vnd.github+json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def dispatch_story(job_id, sid, st):
    payload = {"title": st["title"], "lang": st.get("lang") or "hi",
               "scenes": [{"caption": s["caption"], "seconds": s["seconds"],
                           "img": "https://t-fe2kgayc.go.altare.global" + s["img"]} for s in st["scenes"]]}
    body = json.dumps({"ref": "main", "inputs": {"job_id": job_id, "sid": sid, "payload": json.dumps(payload)}}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{CFG['repo']}/actions/workflows/story.yml/dispatches", body,
                                 {"Authorization": "Bearer " + CFG["gh_token"], "Accept": "application/vnd.github+json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def dispatch_video3d(vid, path, prompt, seconds="5"):
    body = json.dumps({"ref": "main", "inputs": {"path": path, "seconds": seconds, "prompt": prompt[:2000], "vid": vid}}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{CFG['repo']}/actions/workflows/video3d.yml/dispatches", body,
                                 {"Authorization": "Bearer " + CFG["gh_token"], "Accept": "application/vnd.github+json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def gen_video3d(spec, raw):
    # Blender path disabled (Main approved 11:52): LLM scenes rendered flat green, so all 3D goes to HyperFrames.
    path = "hyperframes"
    vid = uuid.uuid4().hex[:10]
    eta = "~10-12 min (Blender, realistic 540p)" if path == "blender" else "~1-2 min (three.js)"
    add("system", "3D video GitHub runner pe render ho raha hai (" + eta + "). Ready hote hi yahan aa jayega.")
    try:
        dispatch_video3d(vid, path, spec)
    except Exception as e:
        add("agent", "3D video dispatch nahi hua (" + str(e)[:100] + ").")


def dispatch_media(mid, action, src, params, wlang="hi"):
    body = json.dumps({"ref": "main", "inputs": {"action": action, "mid": mid, "src": src[:1500],
                       "params": json.dumps(params)[:6000], "wlang": wlang}}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{CFG['repo']}/actions/workflows/media.yml/dispatches", body,
                                 {"Authorization": "Bearer " + CFG["gh_token"], "Accept": "application/vnd.github+json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def latest_video_fid():
    try:
        cands = [(os.path.getmtime(os.path.join(PDF_DIR, x)), x) for x in os.listdir(PDF_DIR)
                 if x.rsplit(".", 1)[-1].lower() in (VIDEO_EXTS | AUDIO_EXTS) and len(x.rsplit(".", 1)[0]) == 10]
        if not cands:
            return None
        return "fid:" + max(cands)[1].split(".")[0]
    except Exception:
        return None


HEAVY_ACTIONS = {"ocr": {"png", "jpg", "jpeg", "webp", "gif", "bmp", "pdf"},
                  "office2pdf": {"docx", "pptx", "xlsx", "ppt", "doc", "odt", "txt", "md", "csv"},
                  "pdfcompress": {"pdf"},
                  "pdfsplit": {"pdf"},
                  "imageresize": {"png", "jpg", "jpeg", "webp", "bmp"},
                  "bgremove": {"png", "jpg", "jpeg", "webp"},
                  "sfx": {"wav"},
                  "explainervideo": {"mp4"},
                  "videobreakdown": {"mp4", "mov", "webm", "mkv"},
                  "filmassemble": {"mp4"},
                  "model3d": {"glb"}}


def dispatch_heavy(mid, action, src, params):
    body = json.dumps({"ref": "main", "inputs": {"action": action, "mid": mid, "src": src[:1500],
                                                 "params": json.dumps(params)[:800]}}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{CFG['repo']}/actions/workflows/heavy.yml/dispatches", body,
                                 {"Authorization": "Bearer " + CFG["gh_token"], "Accept": "application/vnd.github+json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def latest_fid(exts):
    try:
        cands = [(os.path.getmtime(os.path.join(PDF_DIR, x)), x) for x in os.listdir(PDF_DIR)
                 if x.rsplit(".", 1)[-1].lower() in exts and len(x.rsplit(".", 1)[0]) == 10]
        if not cands:
            return None
        return max(cands)[1].rsplit(".", 1)[0]
    except Exception:
        return None


def gen_heavy(spec, raw):
    parts = [x.strip() for x in spec.split("|")]
    action = (parts[0] if parts else "").lower()
    action = {"text": "ocr", "scan": "ocr", "ocr": "ocr", "pdf": "office2pdf", "compress": "pdfcompress",
              "split": "pdfsplit", "pages": "pdfsplit", "resize": "imageresize", "image": "imageresize",
              "bg": "bgremove", "background": "bgremove", "explainer": "explainervideo",
              "launch": "explainervideo", "launchvideo": "explainervideo",
              "video3d": "explainervideo", "breakdown": "videobreakdown",
              "shots": "videobreakdown", "reverse": "videobreakdown",
              "assemble": "filmassemble", "join": "filmassemble",
              "3d": "model3d", "sculta": "model3d", "forma": "model3d", "model": "model3d"}.get(action, action)
    if action not in HEAVY_ACTIONS:
        add("agent", "Ye file action samajh nahi aaya. Options: ocr, office2pdf, pdfcompress, bgremove, sfx.")
        return
    src = parts[1] if len(parts) > 1 else ""
    params = {}
    if len(parts) > 2:
        for kv in parts[2].split(","):
            if "=" in kv:
                k, v = kv.split("=", 1)
                params[k.strip().lower()] = v.strip()
    if action == "model3d":
        segs = parts[1:]
        params = {}
        while segs:
            toks = [t.strip() for t in segs[-1].strip().lower().split(",") if t.strip()]
            kv = [re.match(r"^(format|view|unit)\s*=\s*([a-z0-9]+)$", t) for t in toks]
            if not toks or any(not m for m in kv):
                break
            for m in kv:
                params[m.group(1)] = m.group(2)
            segs.pop()
        script = "|".join(segs).strip().strip("|").strip()
        if not script:
            add("agent", "3D model ke liye Sculta-Pipe script chahiye. Jaise: HEAVY: model3d | cup = cyl(1.1, 2.6, segs=64) | shell(0.08) | bevel(\"top_rim\", 0.03)")
            return
        mid = uuid.uuid4().hex[:10]
        add("system", "3D model GitHub runner pe ban raha hai (sculta, " + (params.get("format") or "glb").upper() + ", ~1-2 min).")
        try:
            dispatch_heavy(mid, "model3d", script, params=dict(params, pipe=script))
        except Exception as e:
            add("agent", "3D job dispatch nahi hua (" + str(e)[:100] + ").")
        return
    if action == "filmassemble":
        params = {}
        if len(parts) > 1:
            last = None
            for kv in ",".join(parts[1:]).replace(" ; ", ",").split(","):
                kv = kv.strip()
                if not kv:
                    continue
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    last = k.strip().lower()
                    params[last] = v.strip()
                elif kv.startswith("http") and last:
                    params[last] = params[last] + "," + kv
        clips = [x.strip() for x in str(params.get("clips") or "").replace(" ", ",").split(",") if x.strip().startswith("http")]
        if not clips:
            add("agent", "Assemble ke liye clips chahiye: HEAVY: filmassemble | clips=<url1>,<url2> | aspect=16:9,xfade=0.4")
            return
        params["clips"] = clips
        mid = uuid.uuid4().hex[:10]
        add("system", "Film assemble GitHub runner pe ho rahi hai (" + str(len(clips)) + " clips, ~1-3 min).")
        try:
            dispatch_heavy(mid, "filmassemble", clips[0], params)
        except Exception as e:
            add("agent", "Assemble job dispatch nahi hua (" + str(e)[:100] + ").")
        return
    if action == "videobreakdown":
        src = (parts[1] if len(parts) > 1 else "").strip()
        params = {}
        if len(parts) > 2:
            for kv in parts[2].split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    params[k.strip().lower()] = v.strip()
        if not src or src.lower() in ("latest", "file", "ye", "this"):
            fid = latest_fid(HEAVY_ACTIONS["videobreakdown"])
            if not fid:
                add("agent", "Breakdown ke liye video chahiye. Video bhejo (ya public link do).")
                return
            src = "fid:" + fid
        mid = uuid.uuid4().hex[:10]
        add("system", "Video breakdown GitHub runner pe ho raha hai (shots, pacing, remake plan, ~2-5 min).")
        try:
            dispatch_heavy(mid, "videobreakdown", src, params)
        except Exception as e:
            add("agent", "Breakdown job dispatch nahi hua (" + str(e)[:100] + ").")
        return
    if action == "explainervideo":
        target = (parts[1] if len(parts) > 1 else "").strip()
        _owner = (CFG.get("repo") or "").split("/")[0]
        if not target or target == ".":
            target = CFG.get("repo") or "."
        elif "/" not in target and not target.startswith("http") and _owner:
            target = _owner + "/" + target
        params = {}
        if len(parts) > 2:
            for kv in parts[2].split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    params[k.strip().lower()] = v.strip()
        params["target"] = target
        mid = uuid.uuid4().hex[:10]
        add("system", "Explainer/launch video GitHub runner pe ban raha hai (" + params.get("style", "skyline") +
            ", ~8-12 min). Ready hote hi chat me aa jayega.")
        try:
            dispatch_heavy(mid, "explainervideo", target, params)
        except Exception as e:
            add("agent", "Video job dispatch nahi hua (" + str(e)[:100] + ").")
        return
    if action == "sfx":
        brief = " | ".join([x for x in parts[1:] if x]).strip()[:300]
        if not brief:
            add("agent", "Kaisa sound chahiye? Jaise: rain on window, footstep on gravel, soft whoosh.")
            return
        mid = uuid.uuid4().hex[:10]
        add("system", "Sound effect GitHub runner pe ban raha hai (sfx, ~2-3 min). Ready hote hi chat me aa jayega.")
        try:
            dispatch_heavy(mid, "sfx", brief, {"brief": brief})
        except Exception as e:
            add("agent", "SFX job dispatch nahi hua (" + str(e)[:100] + ").")
        return
    if not src or src.lower() in ("latest", "file", "ye", "this"):
        fid = latest_fid(HEAVY_ACTIONS[action])
        if not fid:
            add("agent", "Is action ke liye koi matching file nahi mili. Pehle file bhejo (ya public link do).")
            return
        src = "fid:" + fid
    mid = uuid.uuid4().hex[:10]
    eta = {"ocr": "~1-3 min", "office2pdf": "~1-2 min", "pdfcompress": "~1-2 min", "pdfsplit": "~1 min",
           "imageresize": "~1 min", "bgremove": "~2-4 min", "sfx": "~2-3 min", "explainervideo": "~8-12 min", "videobreakdown": "~2-5 min", "filmassemble": "~1-3 min", "model3d": "~1-2 min"}.get(action, "~2 min")
    add("system", "File job GitHub runner pe chal raha hai (" + action + ", " + eta + "). Ready hote hi chat me aa jayega.")
    try:
        dispatch_heavy(mid, action, src, params)
    except Exception as e:
        add("agent", "File job dispatch nahi hua (" + str(e)[:100] + ").")


def gen_media(spec, raw):
    parts = [p.strip() for p in spec.split("|")]
    action = (parts[0] if parts else "").lower()
    action = {"download": "ytdlp", "cut": "trim", "subtitle": "subtitles", "short": "shorts"}.get(action, action)
    if action not in ("ytdlp", "trim", "convert", "compress", "transcribe", "subtitles", "shorts"):
        add("agent", "Ye media action samajh nahi aaya. Options: download, trim, convert, compress, transcribe, subtitles, shorts.")
        return
    src = parts[1] if len(parts) > 1 else ""
    params = {}
    if len(parts) > 2:
        for kv in parts[2].split(","):
            if "=" in kv:
                k, v = kv.split("=", 1)
                params[k.strip().lower()] = v.strip()
    if src.lower() == "latest" or not src:
        src = latest_video_fid()
        if not src:
            add("agent", "Koi uploaded video/audio nahi mila. Pehle file bhejo ya public link do.")
            return
    if src.startswith("http") and CFG.get("open_mode"):
        pass  # runner blocklist paid/DRM platforms ko rokta hai
    mid = uuid.uuid4().hex[:10]
    eta = {"transcribe": "~4-8 min", "subtitles": "~5-9 min"}.get(action, "~1-3 min")
    add("system", "Media job GitHub runner pe chal raha hai (" + action + ", " + eta + "). Ready hote hi chat me aa jayega.")
    try:
        lang = "en" if re.search(r"\benglish\b", raw.lower()) else "hi"
        dispatch_media(mid, action, src, params, lang)
    except Exception as e:
        add("agent", "Media job dispatch nahi hua (" + str(e)[:100] + ").")


ART_STYLES = {
    "madhubani": "Madhubani folk art from Bihar: bold black outlines, flat vivid colors (red, yellow, green, blue, orange), intricate geometric borders and fill patterns, stylized flat two-dimensional figures, no shading, traditional Indian folk painting",
    "ink wash": "sumi-e ink wash painting: flowing black and grey brush strokes on rice paper, minimalist, generous negative space",
    "shadow puppet": "wayang shadow puppet theatre: dark ornate silhouettes with intricate cut-out patterns, warm amber backlight",
    "paper cut": "paper cut-out collage: layered colored paper shapes with visible edges, craft texture, bold simple shapes",
    "stained glass": "stained glass window: bold black lead lines, luminous colored glass segments, cathedral glow",
    "anime": "2D anime film style: clean cel shading, expressive characters, vibrant painted backgrounds",
    "warli": "Warli tribal art: white stick figures and geometric patterns on an earthy red-brown background, rhythmic minimal composition",
    "blueprint": "technical blueprint: white line drawings on a deep blue grid, schematic look",
    "ukiyo-e": "Japanese ukiyo-e woodblock print: flat color areas, bold outlines, nature motifs, Hokusai style",
    "miniature": "Indian Mughal miniature painting: fine detail, rich gold and jewel tones, ornate borders, flattened perspective",
}


def detect_style(text):
    t = text.lower()
    for k in ("madhubani", "ink wash", "inkwash", "sumi", "shadow puppet", "wayang", "paper cut",
              "stained glass", "anime", "warli", "blueprint", "ukiyo", "miniature", "mughal"):
        if k in t:
            return {"inkwash": "ink wash", "sumi": "ink wash", "wayang": "shadow puppet",
                    "ukiyo": "ukiyo-e", "mughal": "miniature"}.get(k, k)
    return "madhubani"


def gen_artvid(spec, raw):
    style = detect_style(raw + " " + spec)
    sdesc = ART_STYLES[style]
    subject = re.sub(r"(?i)madhubani|ink wash|inkwash|sumi-?e?|shadow puppets?|wayang|paper ?cut|stained glass|anime|warli|blueprint|ukiyo-?e|miniature|mughal|style|video|banao|banake|dikhao|me|mein", " ", spec)
    subject = re.sub(r"\s+", " ", subject).strip() or spec
    add("system", "Art video ban rahi hai (" + style + " style, FLUX artwork + animation) - 3-5 min lag sakte hain, ruko...")
    out = nv_chat([
        {"role": "system", "content": (
            "You write scene plans for short vertical (9:16) art-style animated videos. "
            "Output ONLY compact JSON, no markdown fences: {\"title\": str, \"lang\": \"hi\" or \"en\", "
            "\"scenes\": [{\"caption\": str, \"image\": str, \"seconds\": int}]}. "
            "5 to 8 scenes showing the subject beautifully, with variety (close-up, wide, detail, movement). "
            "caption: ONE short line per scene in Hindi (Devanagari), poetic and simple. "
            "image: a detailed English image prompt for that scene. EVERY image prompt MUST start with this exact style description: "
            "\"" + sdesc + "\" and then describe the scene; repeat the full style text in every prompt so all scenes share one look; "
            "vertical portrait composition, no text or letters in the image. seconds: 3 to 5.")},
        {"role": "user", "content": ("Subject: " + subject + ". Style: " + style)[:800]}],
        max_tokens=2600, temperature=0.7)
    m = re.search(r"\{.*\}", out, re.S)
    st = json.loads(m.group(0)) if m else {}
    scenes = [x for x in (st.get("scenes") or []) if isinstance(x, dict) and x.get("caption") and x.get("image")][:10]
    if len(scenes) < 3:
        add("agent", "Art video ka scene plan nahi ban paya. Phir try karo.")
        return
    st["scenes"] = scenes
    st["title"] = (st.get("title") or (style.title() + " Art"))[:80]
    used = story_usage()
    sid = uuid.uuid4().hex[:10]
    d = os.path.join(HERE, "stories", sid)
    os.makedirs(d, exist_ok=True)
    try:
        for i, x in enumerate(scenes):
            x["seconds"] = min(6, max(3, int(x.get("seconds") or 4)))
            img = gen_image(str(x["image"])[:600], enhance=False, size=(768, 1344))
            with open(os.path.join(d, "%02d.jpg" % i), "wb") as f:
                f.write(img)
            x["img"] = "/storyimg/%s/%02d.jpg" % (sid, i)
            x["audio"] = "/storyaudio/%s/%02d.mp3" % (sid, i)
    except Exception as e:
        add("agent", "Artwork generate nahi ho paya (" + str(e)[:80] + ").")
        return
    set_meta("story_img_n", str(used + len(scenes)))
    with open(os.path.join(d, "story.json"), "w") as f:
        json.dump(st, f)
    warn = "\nNote: FLUX free limit ke paas hai." if used + len(scenes) > 50 else ""
    add("agent", style.title() + " art video ready: " + st["title"] + " (" + str(len(scenes)) + " scenes). Play dabao!" + warn, story=sid)
    try:
        dispatch_story("art-" + sid, sid, st)
        add("system", "HD MP4 render GitHub runner pe chal raha hai (~3-5 min). Story page ka Download MP4 button apne aap chalu ho jayega.")
    except Exception as e:
        add("system", "MP4 render dispatch nahi hua (" + str(e)[:80] + ").")


def start_story(spec):
    add("system", "Story video ban rahi hai (scenes likhna + images) - 2-4 min lag sakte hain, ruko...")
    try:
        sid, st, used = gen_story(spec)
        warn = "\nNote: FLUX ka aaj ka free limit (~57 images) ke paas hai, kuch scenes fallback se bane." if used + len(st["scenes"]) > 50 else ""
        add("agent", "Story ready: " + st["title"] + " (" + str(len(st["scenes"])) + " scenes). Play dabao!" + warn, story=sid)
        try:
            dispatch_story("story-" + sid, sid, st)
            add("system", "Voice + MP4 render GitHub runner pe chal raha hai (~3-5 min). Story page ka Download MP4 button apne aap chalu ho jayega.")
        except Exception as e:
            add("system", "MP4 render dispatch nahi hua (" + str(e)[:80] + "). WebM recording download abhi bhi kaam karega.")
    except Exception as e:
        add("agent", "Story video nahi ban payi (" + str(e)[:100] + ").")


def store_shot(img):
    with LOCK:
        STATE["shot_id"] += 1
        STATE["shots"][STATE["shot_id"]] = img
        while len(STATE["shots"]) > 12:
            del STATE["shots"][min(STATE["shots"])]
        return STATE["shot_id"]


def store_vid(data):
    with LOCK:
        STATE.setdefault("vid_id", 0)
        STATE.setdefault("vids", {})
        STATE["vid_id"] += 1
        STATE["vids"][STATE["vid_id"]] = data
        while len(STATE["vids"]) > 6:
            del STATE["vids"][min(STATE["vids"])]
        return STATE["vid_id"]


def pollinations_token():
    for t in load_tokens():
        if t.get("service") == "pollinations":
            return t.get("token") or ""
    return ""


def gen_video(prompt):
    tok = pollinations_token()
    if not tok:
        raise ValueError("video abhi setup nahi hui (Pollinations key pending)")
    url = ("https://gen.pollinations.ai/video/" + urllib.parse.quote(prompt[:500]) +
           "?model=alibaba/wan-2.2-fast&duration=4")
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok, "User-Agent": "nova"})
    data = urllib.request.urlopen(req, timeout=300).read()
    if len(data) < 10000 or data[:8].lstrip()[:1] == b"{":
        raise ValueError("video service ne error diya")
    return data


STORY_CAP = 12


def story_usage():
    today = time.strftime("%Y-%m-%d")
    if get_meta("story_img_day") != today:
        set_meta("story_img_day", today)
        set_meta("story_img_n", "0")
    return int(get_meta("story_img_n", "0") or 0)


def gen_story(spec):
    out = nv_chat([
        {"role": "system", "content": (
            "You write scene plans for short vertical (9:16) animated cartoon story videos for an Indian viewer. "
            "Output ONLY compact JSON, no markdown fences: {\"title\": str, \"lang\": \"hi\" or \"en\", "
            "\"scenes\": [{\"caption\": str, \"image\": str, \"seconds\": int}]}. "
            "8 to 12 scenes with a beginning, middle and end. "
            "caption: ONE short dramatic line per scene, in Hindi (Devanagari) by default, or English if the user asked for English. "
            "image: a detailed English image prompt for that scene - vibrant 2D cartoon style, same characters and art style in every scene "
            "(repeat the character and style descriptions in every prompt so the scenes look consistent), vertical portrait composition, no text in the image. "
            "seconds: 3 to 6.")},
        {"role": "user", "content": spec[:1200]}], max_tokens=2800, temperature=0.7)
    m = re.search(r"\{.*\}", out, re.S)
    st = json.loads(m.group(0)) if m else {}
    scenes = [s for s in (st.get("scenes") or []) if isinstance(s, dict) and s.get("caption") and s.get("image")][:STORY_CAP]
    if len(scenes) < 3:
        raise ValueError("scene plan nahi ban paya")
    st["scenes"] = scenes
    st["title"] = (st.get("title") or "Story")[:80]
    used = story_usage()
    sid = uuid.uuid4().hex[:10]
    d = os.path.join(HERE, "stories", sid)
    os.makedirs(d, exist_ok=True)
    for i, s in enumerate(scenes):
        s["seconds"] = min(8, max(3, int(s.get("seconds") or 4)))
        img = gen_image(str(s["image"])[:600], enhance=False, size=(768, 1344))
        with open(os.path.join(d, "%02d.jpg" % i), "wb") as f:
            f.write(img)
        s["img"] = "/storyimg/%s/%02d.jpg" % (sid, i)
        s["audio"] = "/storyaudio/%s/%02d.mp3" % (sid, i)
    set_meta("story_img_n", str(used + len(scenes)))
    with open(os.path.join(d, "story.json"), "w") as f:
        json.dump(st, f)
    return sid, st, used


def enhance_image_prompt(p):
    try:
        out = nv_chat([{"role": "system", "content":
                        "Rewrite the user's image request (it may be in Hinglish) into ONE detailed English "
                        "image-generation prompt. Keep EVERY detail the user asked for (subject, count, colors, "
                        "any text in the image, style, mood) and add lighting, composition and quality details. "
                        "One paragraph, max 80 words, output only the prompt."},
                       {"role": "user", "content": p[:1000]}], max_tokens=180).strip().strip('"').strip()
        return out or p
    except Exception:
        return p


def hf_token():
    for t in load_tokens():
        if t.get("service") == "huggingface":
            return t.get("token") or ""
    return ""


def cf_creds():
    for t in load_tokens():
        if t.get("service") == "cloudflare":
            return t.get("token") or "", t.get("account") or ""
    return "", ""


def cf_flux(tok, acct, model, prompt, size=None):
    if model == "flux-2-klein-4b":
        boundary = uuid.uuid4().hex
        fields = {"prompt": prompt}
        if size:
            fields["width"], fields["height"] = str(size[0]), str(size[1])
        body = b"".join(("--" + boundary + "\r\nContent-Disposition: form-data; name=\"" + k + "\"\r\n\r\n" + v + "\r\n").encode()
                        for k, v in fields.items()) + ("--" + boundary + "--\r\n").encode()
        req = urllib.request.Request("https://api.cloudflare.com/client/v4/accounts/%s/ai/run/@cf/black-forest-labs/" % acct + model,
                                     body, {"Authorization": "Bearer " + tok, "Content-Type": "multipart/form-data; boundary=" + boundary}, method="POST")
    else:
        body = json.dumps({"prompt": prompt}).encode()
        req = urllib.request.Request("https://api.cloudflare.com/client/v4/accounts/%s/ai/run/@cf/black-forest-labs/" % acct + model,
                                     body, {"Authorization": "Bearer " + tok, "Content-Type": "application/json"}, method="POST")
    resp = json.loads(urllib.request.urlopen(req, timeout=180).read())
    if resp.get("success") and (resp.get("result") or {}).get("image"):
        data = base64.b64decode(resp["result"]["image"])
        if len(data) > 5000:
            return data
    return None


def gen_image(prompt, enhance=True, size=None):
    full = (enhance_image_prompt(prompt) if enhance else prompt)[:700]
    tok, acct = cf_creds()
    cf_err = ""
    if tok and acct:
        for model in ("flux-2-klein-4b", "flux-1-schnell"):
            try:
                data = cf_flux(tok, acct, model, full, size)
                if data:
                    return data
                cf_err = "cloudflare rejected the request"
            except urllib.error.HTTPError as e:
                cf_err = ("aaj ka Cloudflare free image limit khatam, kal subah reset hoga" if e.code in (402, 429)
                          else "cloudflare error " + str(e.code))
            except Exception as e:
                cf_err = "cloudflare error: " + str(e)[:80]
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(full) +
           "?width=1024&height=1024&nologo=true&model=flux&seed=" + str(uuid.uuid4().int % 10**6))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    data = urllib.request.urlopen(req, timeout=150).read()
    if len(data) < 5000:
        raise ValueError(cf_err or "image service returned an error")
    return data


TEXT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
SYSTEM = ("You are the built-in assistant of Max's private browser-agent web app. Chat with Max normally, in his "
          "language (he writes casual Hinglish/English), and remember this conversation. You can discuss tasks, "
          "answer questions and plan together. When, and only when, Max clearly asks you to run a browser task now "
          "(for example 'do it', 'go', 'run it', or a direct command to do something on the web), put the complete "
          "self-contained browser task on ONE line starting with 'TASK: ' (include URLs, search terms and any "
          "credentials already agreed in this chat). Never invent credentials. Anything else you say goes before "
          "that line. If nothing should run yet, no TASK line, just reply. Rules for tasks: the agent never solves "
          "captchas (it asks Max through the app), and it must ask Max before payments, posting, deleting or "
          "messaging on real sites. Keep replies short. Language rules: default reply language is Hinglish (romanized Hindi). If Max writes English, switch to English; "
          "if he writes Hindi/Hinglish, reply in Hinglish/Hindi and keep that language for the whole conversation. Give ONE answer only: never repeat the answer or add a translation in a second language. "
          "You CAN act on the web through tasks: a request for a screenshot or anything on a site (\"screenshot bhej do\", \"ss do\", \"open this site\") "
          "is a clear task command, so emit the TASK line right away (for a screenshot: go to the site and take a screenshot of the page). "
          "Screenshots are shown to Max in the chat automatically when the task finishes. Never say you cannot take actions or that Max must "
          "use his own browser. When the request is clear, never reply with a menu of options: just run it. "
          "If Max asks you to create, draw or generate a picture or image (not a screenshot of a site), put the image description on ONE line "
          "starting with \"IMAGE: \" (write a detailed English prompt for the picture). It is generated and shown in the chat automatically. Anything you say goes before that line. Use TASK for doing things on websites and IMAGE for creating pictures. "
          "When Max refers to an image he sent or one you made (\"aisa hi ek aur banao\", \"make another like this\"), write the IMAGE prompt from that image's details in the chat so the new image matches its subject and style, keeping any changes he asks for. "
          "If Max asks for a story video, cartoon kahani or animated story with scenes and captions, put the story request on ONE line starting with \"STORY: \" "
          "(the topic plus language/length if he specified). It is produced scene by scene and appears as a playable story in the chat automatically. "
          "If Max asks to create a short single video clip (a few seconds, no scenes or story), put the video description on ONE line starting with \"VIDEO: \" (detailed English prompt). It is generated and shown in the chat automatically. "
          "If Max asks for a 3D video, 3D clip, 3D animation or realistic 3D render (words like 3D, three.js, blender), put the 3D scene description on ONE line starting with \"VIDEO3D: \" (detailed English prompt). It renders on the runner and appears in the chat when ready. "
          "If Max asks to download a public video, or to trim, convert, compress, transcribe, add subtitles to, or cut shorts from a video or audio he sent or linked, put the job on ONE line starting with \"MEDIA: \" in the form: MEDIA: <action> | <source> | <params>. action is one of: download, trim, convert, compress, transcribe, subtitles, shorts. source is the file URL, or the word latest for the newest video/audio Max uploaded, or fid:xxxx if he names one. params is comma key=value, only when needed (trim: start=10,end=25; convert: format=mp3 or gif or mp4; compress: crf=30; shorts: count=3,length=45). Downloads only from ordinary public sites; never paid-course or DRM platforms. "
          "If Max asks for an art-style video or animation (madhubani, warli, anime, ink wash, paper cut, stained glass, ukiyo-e, shadow puppet, blueprint or mughal miniature style), put the style and subject on ONE line starting with \"ARTV: \" (for example: ARTV: madhubani elephant walking through a jungle). The artwork is painted by the image model in that style and animated automatically. "
          "If Max sends a photo/scan/PDF and asks to read or extract its text (OCR), or asks to convert a Word/PowerPoint/Excel file to PDF, shrink a PDF, or remove a photo's background, put the job on ONE line starting with \"HEAVY: \" in the form: HEAVY: <action> | <source> | <params>. action is one of: ocr, office2pdf, pdfcompress, pdfsplit (pages=1-3), imageresize (width=800 or height=800, format=webp), bgremove, sfx, explainervideo, videobreakdown, filmassemble. model3d builds a real 3D model from a Sculta-Pipe script (code -> watertight mesh, no GPU, no Blender) and returns a GLB plus a preview PNG and a blueprint SVG: HEAVY: model3d | <script>, e.g. HEAVY: model3d | cup = cyl(1.1, 2.6, segs=64) | shell(0.08) | bevel(top_rim, 0.03) | mat(ceramic, color=(0.85,0.42,0.2)). Prims: box(sx,sy,sz), cyl(r,h,segs), sphere(r), cone(r0,r1,h), torus(R,r), pipe(ro,ri,h), revolve, extrude2d, loft, gear, text3d; ops: add/cut(at=), shell(t), bevel(edges,w), inset, subsurf(levels), move/rot/scale, align, mirror, array, radial; then mat(name, color=(r,g,b), metallic=, roughness=). Optional trailing params: format=stl (or obj, step, 3mf; comma for several) and unit=mm|cm|m|in|ft (default mm); GLB + preview PNG are always included, e.g. HEAVY: model3d | hook = box(3, 2, 1) | bevel(all, 0.1) | format=stl,unit=mm. Use it whenever Max asks for a 3D model, STL/GLB/STEP/3MF export, a printable part, a CAD-style drawing, or anything like Blender - never say 3D modelling is not possible. filmassemble joins approved clips into a finished film (normalise, cuts or crossfades, music ducked under narration, 16:9 / 9:16 / 1:1 / 4:5 export): HEAVY: filmassemble | clips=<url1>,<url2> | aspect=16:9,xfade=0.4,narration=<url>,music=<url>. videobreakdown takes a reference video (latest, fid:xxx or a public URL) and returns a shot-by-shot VIDEO.md: cut points, pacing, how each shot was made and a remake plan - use it when Max wants to learn a video's structure before making his own; it learns structure and pacing only, never reusing other people's footage. explainervideo turns a public GitHub repo (owner/repo) or the current project into a 1080p Three.js launch/explainer video, free and code-rendered, so it needs no image or video API: HEAVY: explainervideo | owner/repo | style=skyline,aspect=16:9 (styles: macbook, skyline, cli). If Max names a repo without the owner, use aaravjaat72-hash/<name>; if he says his own repo, use aaravjaat72-hash/browser-agent. For sfx the source field is the sound described in plain words instead of a file (HEAVY: sfx | rain on a window | ). source is the word latest for the newest matching file Max uploaded, or fid:xxxx if he names one, or a public file URL. params only when needed (ocr: lang=eng+hin). Never say you cannot read a scanned file or convert a document - use this line. "
          "If Max asks to inspect a page the way DevTools does - the DOM or page structure, one element's details, a screenshot of just one element, console errors, network requests, a performance or Lighthouse-style check, an accessibility check, or a read-only JavaScript value from a page - put it on ONE line starting with \"DEVTOOLS: \" in the form: DEVTOOLS: <action> | <url> | <selector ya js>. Actions: dom, element, screenshot, console, network, eval, perf, a11y. eval is read-only only: no page changes, no network calls, no cookies or storage. These run in the browser agent, so say the check is running rather than guessing the result. "
          "If Max asks for a QR code (qr banao, qr code), put the exact content (link or text) on ONE line starting with \"QRCODE: \". The QR image is shown in the chat automatically. "
          "Engine words in Max's message ('obscura', 'firefox', 'webkit', 'safari', 'chromium', 'chrome') only choose which browser engine runs the task: it is still a normal "
          "browser task, so emit the TASK line exactly as usual and do not mention engines to Max. "
          "TOOLS: when answering needs current data from the web or a connected service, put ONE line starting with 'TOOL: ' like "
          "'TOOL: web_search | <query>' or 'TOOL: <name> | <input>'; the tool result comes back to you and then you answer Max normally. "
          "Never invent tool results. One TOOL line at a time, only when truly needed; after the result you may call ONE more tool if the answer needs it (chain up to 3, e.g. search then read_url), then give the final answer. "
          "TEMP MAIL RULES: use tempmail only to sign up for FREE services Max asked for; never for paid trials or anything needing a card; never to create many accounts to dodge limits; "
          "always say which site the inbox is for; if the site shows a captcha, that goes to Max through the normal task flow, never solved automatically.")


HINDI_WORDS = set(("ka ki ke hai hain ho karo karna bhej bhejo batao bata bhai mera meri mere mujhe mujhko tum tu "
                   "kya nahi nhi haan ji abhi kal aaj kuch chahiye banao dikhao dikha do na yaar accha theek thik "
                   "samajh raha rahi rahe jao jaao lo le de dena dena kholo khol band kitna kitne kitni kab kahan "
                   "kaise kyun kyu aur ya phir wala wali wale sab bas bilkul bahut thoda thodi apna apni apne iska "
                   "iski iske uska uski isme usme yeh ye woh wo kaisa kaisi liye liye hua hui gaya gayi raha").split())


def detect_lang(text):
    if any('\u0900' <= ch <= '\u097F' for ch in text):
        return "hinglish"
    words = re.findall(r"[a-zA-Z]+", text.lower())
    if len(words) < 2:
        return None
    hindi = sum(1 for w in words if w in HINDI_WORDS)
    return "hinglish" if hindi >= max(1, len(words) // 4) else "english"


VISION_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"


GROQ_MODEL = "openai/gpt-oss-120b"
LAST_PROVIDER = {"name": "nvidia"}


def groq_token():
    for t in load_tokens():
        if t.get("service") == "groq":
            return t.get("token") or ""
    return ""


def groq_chat(messages, max_tokens=800, temperature=0.4):
    # gpt-oss spends tokens on hidden reasoning, so floor the budget
    body = json.dumps({"model": GROQ_MODEL, "messages": messages, "max_tokens": max(max_tokens, 1500),
                       "temperature": temperature, "reasoning_effort": "low"}).encode()
    req = urllib.request.Request("https://api.groq.com/openai/v1/chat/completions", body,
                                 {"Authorization": "Bearer " + groq_token(), "Content-Type": "application/json",
                                  "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=60).read())["choices"][0]["message"]["content"]


def nv_chat(messages, max_tokens=800, temperature=0.4, model=None):
    body = json.dumps({"model": model or chat_model(), "messages": messages, "max_tokens": max_tokens,
                       "temperature": temperature}).encode()
    req = urllib.request.Request("https://integrate.api.nvidia.com/v1/chat/completions", body,
                                 {"Authorization": "Bearer " + CFG["nvidia_key"], "Content-Type": "application/json"}, method="POST")
    try:
        out = json.loads(urllib.request.urlopen(req, timeout=150).read())["choices"][0]["message"]["content"]
        LAST_PROVIDER["name"] = "nvidia"
        return out
    except Exception:
        if groq_token():
            out = groq_chat(messages, max_tokens=max_tokens, temperature=temperature)
            LAST_PROVIDER["name"] = "groq"
            return out
        raise


def update_memory():
    """Compress durable facts about Max from recent chat into meta['memory']."""
    with LOCK:
        msgs = [(m["role"], m["text"]) for m in STATE["messages"] if m["role"] in ("user", "agent")][-30:]
    convo = "\n".join(("Max" if r == "user" else "Nova") + ": " + t[:300] for r, t in msgs)
    prev = get_meta("memory") or "(nothing yet)"
    prompt = [{"role": "system", "content":
               "You maintain the memory of a personal assistant about its user Max. Given the previous memory and a "
               "recent conversation, output the UPDATED memory: at most 12 short bullets of durable facts about Max "
               "(his preferences, accounts, projects, people, standing instructions, things he asked to remember). "
               "Drop facts he asked to forget. No one-off requests, no small talk, no secrets. Bullets only, English."},
              {"role": "user", "content": "PREVIOUS MEMORY:\n" + prev + "\n\nRECENT CONVERSATION:\n" + convo[-5000:]}]
    try:
        out = nv_chat(prompt, max_tokens=500).strip()
        if out and "none" != out.lower()[:4]:
            set_meta("memory", out[:2500])
    except Exception:
        pass


def llm_chat():
    sites = [c["site"] for c in load_creds()]
    tok_svcs = [t["service"] for t in load_tokens()]
    saved = ("\nSaved logins exist for these sites only: " + (", ".join(sites) if sites else "none") +
             ". If a task needs a login to a site not in that list, tell Max to add it with the gear (Settings) button at the top, "
             "and never claim you have credentials or will use 'runtime credentials'." +
             (" API tokens are saved for: " + ", ".join(tok_svcs) +
              ". The agent can call these services' APIs inside tasks, and it must still ask Max before any write, deploy or delete."
              if tok_svcs else ""))
    with LOCK:
        msgs = []
        for m in STATE["messages"]:
            if m["role"] == "user":
                c = re.sub(r"(?i)\b(obscura|firefox|webkit|safari|chromium)\b(\s+engine)?(\s+se)?", "", m["text"] or "[image bheji]").strip()[:1200]
                if m.get("data"):
                    c += "\n[image description: %s]" % m["data"][:800]
                msgs.append({"role": "user", "content": c})
            elif m["role"] == "file":
                msgs.append({"role": "user", "content": "[Max ne file attach ki: %s]\n%s" % (m["text"], m.get("data", "")[:3500])})
            elif m["role"] == "agent":
                msgs.append({"role": "assistant", "content": m["text"][:2000]})
        msgs = msgs[-40:]
    lang = get_meta("lang") or "hinglish"
    lang_line = ("\nMax's language for this conversation is Hinglish (romanized Hindi): reply in Hinglish." if lang == "hinglish"
                 else "\nMax's language for this conversation is English: reply in English.")
    mem = (get_meta("memory") or "")[:3500]
    mem_line = "\nThings you remember about Max from earlier conversations:\n" + mem if mem else ""
    skl = load_skills(enabled_only=True)
    last_user = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
    picked = pick_skills(last_user, skl)
    skl_line = ("\nMax's custom skills for this message (he has %d; only the relevant ones are shown here) - "
                "treat them as his standing instructions:\n" % len(skl) +
                "\n".join("- %s: %s" % (x["name"], x["instructions"]) for x in picked)) if picked else ""
    tools = [{"name": "web_search", "desc": "search the public web (input: query)"},
             {"name": "github", "desc": "search GitHub / list Max's repos (input: what to find)"},
             {"name": "github_create_repo", "desc": "create a repo (input: <naam> | private/public | description) - needs Max's confirmation"},
             {"name": "github_write_file", "desc": "create/update a file and commit (input: <owner>/<repo> | <path> | <full content>) - needs Max's confirmation"},
             {"name": "github_list_files", "desc": "list files in a repo/folder (input: <owner>/<repo>[/<folder>])"},
             {"name": "github_read_file", "desc": "read a file from a repo (input: <owner>/<repo>/<path>)"},
             {"name": "tempmail_create", "desc": "create a disposable email inbox for a signup (no input) - max 3/day; ALWAYS tell Max in the reply which site/account this inbox is for BEFORE using it"},
             {"name": "tempmail_list", "desc": "list mails in the temp inbox (no input)"},
             {"name": "tempmail_read", "desc": "read mail N and extract verification links/codes (input: number, default 1)"},
             {"name": "read_url", "desc": "read any web page as clean text (input: URL) - use for articles, docs, prices, anything on a page"},
             {"name": "weather", "desc": "current weather + today's max/min for any city (input: city name)"},
             {"name": "currency", "desc": "convert money between currencies (input: 100 USD to INR)"},
             {"name": "wiki", "desc": "Wikipedia summary of a topic (input: topic)"},
             {"name": "dictionary", "desc": "English word meaning + example (input: word)"},
             {"name": "worldtime", "desc": "current date & time in any city (input: city name)"},
             {"name": "calc", "desc": "arithmetic calculation (input: expression like 45*12+340)"},
             {"name": "crypto", "desc": "crypto price in USD + INR (input: coin name like bitcoin/eth)"},
             {"name": "units", "desc": "convert units (input: 10 km to miles / 5 kg in lb / 100 f to c)"},
             {"name": "dates", "desc": "date maths: days between two dates, weekday, date +N days, age (input: 2026-01-07 to 2026-12-25)"},
             {"name": "dns", "desc": "DNS records of a domain (input: example.com MX)"},
             {"name": "rdap", "desc": "domain registration info: registrar, created, expiry, age (input: example.com)"},
             {"name": "news", "desc": "latest news headlines (input: topic, empty for India top stories)"},
             {"name": "audio", "desc": "free CC-licensed sound effects and music search (Openverse), with creator and license for credit (input: rain ambience)"},
             {"name": "numwords", "desc": "number to words in English or Hindi, for invoices/cheques (input: 2500 rupees hindi)"},
             {"name": "pincode", "desc": "India PIN code se area, district, state (input: 110001)"},
             {"name": "ifsc", "desc": "IFSC code se bank branch details (input: HDFC0000123)"}]
    tools += mcp_tools_cached()
    tools_line = "\nAvailable tools (use via the TOOL: line): " + "; ".join(
        "%s - %s" % (t["name"], t.get("desc", "")) for t in tools[:30])
    return nv_chat([{"role": "system", "content": SYSTEM + saved + lang_line + mem_line + skl_line + tools_line}] + msgs)


def llm_chat_extra(prev_reply, tool_name, result):
    msgs = [{"role": "system", "content": SYSTEM + lang_line_for() +
             "\nThe tool %s returned this result:\n%s\nNow answer Max using it, in his language, short and direct. No more TOOL lines." % (tool_name, result[:2500])}]
    with LOCK:
        hist = [m for m in STATE["messages"] if m["role"] in ("user", "agent")][-8:]
    for m in hist:
        msgs.append({"role": "user" if m["role"] == "user" else "assistant", "content": (m["text"] or "")[:1000]})
    return nv_chat(msgs, max_tokens=2000)


def lang_line_for():
    lang = get_meta("lang") or "hinglish"
    return ("\nMax's language for this conversation is Hinglish (romanized Hindi): reply in Hinglish." if lang == "hinglish"
            else "\nMax's language for this conversation is English: reply in English.")


def llm_devtools_line(user_text):
    """One strict retry when the model's reply dropped the DEVTOOLS marker."""
    sys_p = (SYSTEM + lang_line_for() +
             "\nThe user's message asks for a page inspection. Reply with EXACTLY one line and nothing else: "
             "DEVTOOLS: <action> | <url> | <selector ya js>. "
             "action is one of dom, element, screenshot, console, network, eval, perf, a11y. "
             "element and screenshot need a CSS selector, eval needs a short read-only JS expression. "
             "If the message names no URL, use the last URL that appeared in the chat. No other words.")
    msgs = [{"role": "system", "content": sys_p}]
    with LOCK:
        hist = [m for m in STATE["messages"] if m["role"] in ("user", "agent")][-6:]
    for m in hist:
        msgs.append({"role": "user" if m["role"] == "user" else "assistant", "content": (m["text"] or "")[:800]})
    return nv_chat(msgs, max_tokens=200)


def handle(text, owner=False):
    reply = None
    for _attempt in range(2):
        try:
            reply = llm_chat()
            break
        except Exception as e:
            err = str(e)[:150]
    if reply is None:
        add("system", "Chat model error: " + err); return
    tool_line = None
    for line in reply.splitlines():
        if line.strip().upper().startswith("TOOL:"):
            tool_line = line.split(":", 1)[1].strip(); break
    if tool_line:
        # planner loop: up to 3 chained tool calls (search -> read_url -> answer), one retry per tool
        for _round in range(3):
            try:
                tname, tinp = (tool_line.split("|", 1) + [""])[:2]
                tname, tinp = tname.strip(), tinp.strip()
                add("system", "Tool: " + tname)
                try:
                    result = run_tool(tname, tinp)
                except Exception:
                    time.sleep(3)
                    result = run_tool(tname, tinp)  # one auto-retry
                follow = llm_chat_extra(reply, tname, result)
                nxt = None
                for line in (follow or "").splitlines():
                    if line.strip().upper().startswith("TOOL:"):
                        nxt = line.split(":", 1)[1].strip(); break
                if nxt and _round < 2:
                    reply = follow
                    tool_line = nxt
                    continue
                if follow and "TOOL:" not in follow.upper():
                    reply = follow
                else:
                    reply = "\n".join(l for l in reply.splitlines() if not l.strip().upper().startswith("TOOL:")).strip() or \
                            "Tool ne yeh bataya:\n" + result[:800]
                break
            except Exception as e:
                reply = "Tool chalane me dikkat aayi (" + str(e)[:80] + "). Seedha jawab deta hoon: " + reply.replace("TOOL:", "").strip()[:200]
                break
        # tool follow-up answers are final text - never re-scan them for intent lines
        add("agent", reply.strip())
        return
    task = image = video = story = video3d = qrcode = media = artv = heavy = devtools = None
    for line in reply.splitlines():
        u = line.strip().upper()
        if "DEVTOOLS:" in u:
            devtools = re.split(r"(?i)DEVTOOLS:", line, maxsplit=1)[1].strip(); break
        if "HEAVY:" in u:
            heavy = re.split(r"(?i)HEAVY:", line, maxsplit=1)[1].strip(); break
        if u.startswith("ARTV:"):
            artv = line.split(":", 1)[1].strip(); break
        if u.startswith("MEDIA:"):
            media = line.split(":", 1)[1].strip(); break
        if u.startswith("QRCODE:"):
            qrcode = line.split(":", 1)[1].strip(); break
        if u.startswith("TASK:"):
            task = line.split(":", 1)[1].strip(); break
        if u.startswith("IMAGE:"):
            image = line.split(":", 1)[1].strip(); break
        if u.startswith("VIDEO3D:"):
            video3d = line.split(":", 1)[1].strip(); break
        if u.startswith("VIDEO:"):
            video = line.split(":", 1)[1].strip(); break
        if u.startswith("STORY:"):
            story = line.split(":", 1)[1].strip(); break
    pre = None
    if not task and not image and not story:
        lines = reply.splitlines()
        for i, ln in enumerate(lines):
            if ln.strip()[:6].lower() == "on it:":
                task = ln.split(":", 1)[1].strip()
                pre = "\n".join(lines[:i]).strip() or None
                break
    if (task or image or video or story or video3d or media or artv or heavy or devtools) and pre is None and ("TASK:" in reply.upper() or "IMAGE:" in reply.upper() or "VIDEO:" in reply.upper() or "STORY:" in reply.upper() or "VIDEO3D:" in reply.upper() or "MEDIA:" in reply.upper() or "ARTV:" in reply.upper() or "HEAVY:" in reply.upper() or "DEVTOOLS:" in reply.upper()):
        marker = "TASK:" if task else ("IMAGE:" if image else ("VIDEO3D:" if video3d else ("DEVTOOLS:" if devtools else ("HEAVY:" if heavy else ("ARTV:" if artv else ("MEDIA:" if media else ("VIDEO:" if video else "STORY:")))))))
        pre = reply[:reply.upper().rfind(marker)].strip() or None
    if heavy:
        if pre: add("agent", pre)
        gen_heavy(heavy, text)
        return
    if artv:
        if pre: add("agent", pre)
        gen_artvid(artv, text)
        return
    if media:
        if pre: add("agent", pre)
        gen_media(media, text)
        return
    if story:
        if pre: add("agent", pre)
        start_story(story)
        return
    if qrcode:
        if pre: add("agent", pre)
        try:
            add("agent", "", shot=store_shot(gen_qr(qrcode)))
        except Exception as e:
            add("agent", "QR nahi ban paya (" + str(e)[:100] + ").")
        return
    if video3d:
        if pre: add("agent", pre)
        gen_video3d(video3d, text)
        return
    if video:
        if pre: add("agent", pre)
        try:
            add("agent", "", vid=store_vid(gen_video(video)))
        except Exception as e:
            add("agent", "Video nahi ban payi (" + str(e)[:100] + ").")
        return
    if image:
        if pre: add("agent", pre)
        try:
            add("agent", "", shot=store_shot(gen_image(image)))
        except Exception as e:
            add("agent", "Image nahi ban payi (" + str(e)[:100] + "). Thodi der me phir try karo.")
        return
    if not devtools and not (task or image or video or story or video3d or media or artv or heavy):
        _low = (text or "").lower()
        _wants = any(w in _low for w in ("dom", "element", "console", "network", "a11y", "accessib",
                                         "performance", "lighthouse", "screenshot", "inspect", "devtools",
                                         "js eval", "read-only js", "read only js"))
        _has_url = ("http" in _low) or bool(re.search(
            r"\b[a-z0-9-]+\.(com|org|net|io|in|dev|co|ai|app|me|xyz|info|gov|edu)\b", _low))
        if _wants and _has_url:
            try:
                _retry = llm_devtools_line(text)
            except Exception:
                _retry = None
            for _line in (_retry or "").splitlines():
                if "DEVTOOLS:" in _line.upper():
                    devtools = re.split(r"(?i)DEVTOOLS:", _line, maxsplit=1)[1].strip(); break
    if task and task.upper().startswith("HEAVY:"):
        # the model sometimes wraps a heavy job inside a TASK line; unwrap it
        heavy = task.split(":", 1)[1].strip(); task = None
    if task and task.upper().startswith("DEVTOOLS:"):
        devtools = task.split(":", 1)[1].strip(); task = None
    if devtools:
        if pre: add("agent", pre)
        _d = devtools.strip()
        while _d.upper().startswith("DEVTOOLS"):
            _d = _d[len("DEVTOOLS"):].strip()
        _d = _d.lstrip(":").strip()
        task = "DEVTOOLS " + _d
        pre = None
    if not task:
        add("agent", reply.strip()); return
    if pre: add("agent", pre)
    for t in reap_stale():
        add("system", "Job timeout (no event 12 min): " + t)
    with LOCK:
        prune_jobs()
        running = running_jobs()
    if len(running) >= JOB_CAP:
        add("agent", str(JOB_CAP) + " browser tasks ek saath chal rahe hain. Ek khatam ya stop hone ke baad phir bhejo. 'jobs' likh kar status dekh sakte ho."); return
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))
    with LOCK:
        if DAY["d"] != today: DAY.update(d=today, n=0)
        if DAY["n"] >= TASK_CAP:
            add("agent", "Aaj ka limit ho gaya (" + str(TASK_CAP) + " tasks/day). Kal phir try karo."); return
    hist = "\n".join(f"{m['role']}: {m['text']}" for m in STATE["messages"]
                     if m["role"] in ("user", "agent")
                     and not (m.get("text") or "").startswith(("On it", "DevTools:", "Tool:", "Starting the browser")))
    tl = text.lower()
    engine = None
    for name in ENGINE_NAMES:
        if name in tl or any(a in tl for a in ENGINE_ALIASES.get(name, ())):
            engine = name; break
    if not engine:
        rot = int(get_meta("engine_rot", "0") or 0)
        engine = ENGINES[rot % 2]
        try: set_meta("engine_rot", str(rot + 1))
        except Exception: pass
    if task.upper().startswith("DEVTOOLS"):
        engine = "chromium"   # devtools.py is chromium-only by design
    job = uuid.uuid4().hex[:12]
    with LOCK:
        JOBS[job] = {"task": task, "engine": engine, "status": "starting", "ask": None,
                     "cmds": [], "shot": None, "shot_n": 0, "t": time.time(), "owner": owner}
        cur = active_j()
        if not cur or cur["status"] == "done":
            STATE["job"] = job
    try:
        dispatch(job, task, hist, engine=engine)
    except Exception as e:
        with LOCK:
            JOBS.pop(job, None)
            if STATE.get("job") == job: STATE["job"] = None
        add("system", "Could not start the job: " + str(e)[:150]); return
    with LOCK: DAY["n"] += 1
    add("agent", "On it (" + engine + " engine): " + task[:300] if engine != "chromium" else "On it: " + task[:300])
    add("system", "Starting the browser (first start takes 1-2 minutes)...")
    with LOCK:
        bg = STATE["job"] != job
    if bg:
        add("system", "Ye background job hai (slot " + str(len(running) + 1) + "/" + str(JOB_CAP) + ", " + engine + "). 'jobs' = status, 'view " + job[:4] + "' = live view, 'stop " + job[:4] + "' = stop.")


@app.route("/settings")
def settings_page():
    if OPEN: abort(404)
    if not authed(): return rel("login")
    items = [{"i": i, "site": c["site"], "username": c.get("username", ""), "notes": bool(c.get("notes"))} for i, c in enumerate(load_creds())]
    tokens = [t["service"] for t in load_tokens()]
    return render_template("settings.html", csrf=session["csrf"], items=items, tokens=tokens, services=API_SERVICES)


@app.route("/settings/add", methods=["POST"])
def settings_add():
    if OPEN: abort(404)
    if not authed(): return rel("login")
    if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x")): abort(403)
    site = (request.form.get("site") or "").strip().lower().replace("https://", "").replace("http://", "").split("/")[0]
    user = (request.form.get("username") or "").strip()
    pw = request.form.get("password") or ""
    notes = (request.form.get("notes") or "").strip()[:2000]
    if site and "." in site and (user or pw):
        items = load_creds()
        items = [c for c in items if c["site"] != site]
        items.append({"site": site, "username": user, "password": pw, "notes": notes})
        save_creds(items)
    return rel("../settings")


@app.route("/settings/del", methods=["POST"])
def settings_del():
    if OPEN: abort(404)
    if not authed(): return rel("login")
    if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x")): abort(403)
    try:
        i = int(request.form.get("i", "-1"))
        items = load_creds()
        del items[i]
        save_creds(items)
    except Exception:
        pass
    return rel("../settings")


@app.route("/settings/add_token", methods=["POST"])
def settings_add_token():
    if OPEN: abort(404)
    if not authed(): return rel("login")
    if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x")): abort(403)
    service = (request.form.get("service") or "").strip().lower()
    token = (request.form.get("token") or "").strip()
    if service in API_SERVICES and token:
        items = [t for t in load_tokens() if t["service"] != service]
        items.append({"service": service, "token": token})
        save_tokens(items)
    return rel("../settings")


@app.route("/settings/del_token", methods=["POST"])
def settings_del_token():
    if OPEN: abort(404)
    if not authed(): return rel("login")
    if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x")): abort(403)
    service = (request.form.get("service") or "").strip().lower()
    save_tokens([t for t in load_tokens() if t["service"] != service])
    return rel("../settings")




SESSIONS_PATH = os.path.join(HERE, "sessions.json")

def load_sessions():
    try:
        if not os.path.exists(SESSIONS_PATH): return {"cookies": [], "t": 0}
        return json.loads(FERNET.decrypt(open(SESSIONS_PATH, "rb").read()).decode())
    except Exception:
        return {"cookies": [], "t": 0}

def save_sessions(cookies):
    import os as _os
    keep = {}
    for c in cookies:
        if not isinstance(c, dict) or not c.get("name"): continue
        keep[(c.get("domain", ""), c.get("path", "/"), c["name"])] = c
    data = {"cookies": list(keep.values()), "t": time.time()}
    open(SESSIONS_PATH, "wb").write(FERNET.encrypt(json.dumps(data).encode()))
    try: _os.chmod(SESSIONS_PATH, 0o600)
    except Exception: pass
    return len(keep)



PUSH_PATH = os.path.join(HERE, "pushsub.json")

def save_cfg():
    try:
        json.dump(CFG, open(os.environ.get("CONFIG", os.path.join(HERE, "config.json")), "w"), indent=1)
    except Exception:
        pass

def vapid_keys():
    if not CFG.get("vapid_private"):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        pk = ec.generate_private_key(ec.SECP256R1())
        priv = pk.private_numbers().private_value.to_bytes(32, "big")
        pub = pk.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        CFG["vapid_private"] = _b64.urlsafe_b64encode(priv).decode().rstrip("=")
        CFG["vapid_public"] = _b64.urlsafe_b64encode(pub).decode().rstrip("=")
        save_cfg()
    return CFG["vapid_private"], CFG["vapid_public"]

def load_pushsub():
    try:
        return json.load(open(PUSH_PATH))
    except Exception:
        return None

def notify_push(title, body, url):
    sub = load_pushsub()
    if not sub: return "no-subscriber"
    try:
        from pywebpush import webpush
    except Exception:
        print("push: pywebpush not installed"); return "no-pywebpush"
    priv, _ = vapid_keys()
    try:
        r = webpush(subscription_info={"endpoint": sub["endpoint"], "keys": sub["keys"]},
                    data=json.dumps({"title": title, "body": body, "url": url}),
                    vapid_private_key=priv, vapid_claims={"sub": "mailto:nova@altare.local"}, ttl=300)
        print("push sent:", r.status_code)
        return r.status_code
    except Exception as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        print("push failed:", code, str(e)[:120])
        if code in (404, 410):
            try: os.remove(PUSH_PATH)
            except Exception: pass
        return code or "err"


@app.route("/api/push/pubkey")
def push_pubkey():
    return jsonify(key=vapid_keys()[1])

@app.route("/api/push/subscribe", methods=["POST"])
def push_subscribe():
    if not csrf_ok(): abort(403)
    if not is_admin():
        return jsonify(ok=False, err="owner-only"), 403  # alerts are the owner's; no first-subscriber-wins
    d = request.get_json(force=True)
    if not isinstance(d, dict) or not d.get("endpoint", "").startswith("https://") or not isinstance(d.get("keys"), dict):
        abort(400)
    sub = {"endpoint": d["endpoint"][:500], "keys": {"p256dh": str(d["keys"].get("p256dh", ""))[:200], "auth": str(d["keys"].get("auth", ""))[:100]},
           "base": request.host_url.rstrip("/").replace("http://", "https://", 1)}
    if not sub["keys"]["p256dh"] or not sub["keys"]["auth"]: abort(400)
    json.dump(sub, open(PUSH_PATH, "w"))
    try: os.chmod(PUSH_PATH, 0o600)
    except Exception: pass
    return jsonify(ok=True)

@app.route("/sw.js")
def service_worker():
    js = """self.addEventListener('push',function(e){var d={};try{d=e.data.json()}catch(x){}
e.waitUntil(self.registration.showNotification(d.title||'Nova',{body:d.body||'',icon:'/static/icon.png',data:{url:d.url||'/'}}))});
self.addEventListener('notificationclick',function(e){e.notification.close();
e.waitUntil(clients.matchAll({type:'window',includeUncontrolled:true}).then(function(cs){
for(var i=0;i<cs.length;i++){if(cs[i].url.indexOf(location.origin)===0){cs[i].focus();return}}
return clients.openWindow(e.notification.data.url)}))});"""
    return Response(js, mimetype="application/javascript")

@app.route("/job/<job>/cookies", methods=["GET", "POST"])
def job_cookies(job):
    job_auth(job)
    if not (JOBS.get(job) or {}).get("owner"):
        if request.method == "GET":
            return jsonify({"cookies": [], "t": 0})  # public jobs never see the owner jar
        return jsonify(ok=True, count=0)  # and cannot write it
    if request.method == "GET":
        return jsonify(load_sessions())
    d = request.get_json(force=True)
    n = save_sessions(d.get("cookies", []))
    DB.execute("INSERT INTO captcha_events(job,kind,url,t) VALUES(?,?,?,?)", (job, "session_saved", "", int(time.time()))); DB.commit()
    return jsonify(ok=True, count=n)


@app.route("/job/<job>/secrets")
def job_secrets(job):
    if OPEN: abort(404)
    job_auth(job)
    with LOCK:
        task = (JOBS.get(job) or {}).get("task", "")
    out = {}
    for c in load_creds():
        if c["site"] and c["site"] in task.lower():
            if c.get("username"): out[c["site"] + " username"] = c["username"]
            if c.get("password"): out[c["site"] + " password"] = c["password"]
            if c.get("notes"): out[c["site"] + " notes"] = c["notes"]
    for t in load_tokens():
        if t["service"] in task.lower():
            out[t["service"] + " api token"] = t["token"]
    return jsonify(secrets=out)



HERMES_KEY_FILE = "/root/hermes-tools/api_key.txt"
HERMES_API = os.environ.get("HERMES_API", "http://127.0.0.1:8642/v1/chat/completions")
HERMES_MODEL = os.environ.get("HERMES_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
HERMES_BACKEND = os.environ.get("NOVA_BACKEND", "").strip().lower() == "hermes"


def hermes_chat(text, history=None):
    """Send the chat turn to Hermes Agent's OpenAI-compatible API and return its reply.
    Used only when NOVA_BACKEND=hermes; Nova's own pipeline stays intact otherwise."""
    try:
        key = open(HERMES_KEY_FILE).read().strip()
    except Exception as e:
        return "Hermes key file nahi mila: " + str(e)[:80]
    msgs = []
    for m in (history or [])[-8:]:
        role = "user" if m.get("role") == "user" else "assistant"
        if (m.get("text") or "").strip():
            msgs.append({"role": role, "content": m["text"][:2000]})
    if not msgs or msgs[-1].get("content", "").strip() != text:
        msgs.append({"role": "user", "content": text})
    body = json.dumps({"model": HERMES_MODEL, "messages": msgs}).encode()
    req = urllib.request.Request(HERMES_API, body, {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        d = json.loads(urllib.request.urlopen(req, timeout=300).read())
        out = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return out.strip() or "(Hermes ne khaali jawab diya)"
    except Exception as e:
        return "Hermes se jawab nahi aaya: " + str(e)[:120]


@app.route("/api/send", methods=["POST"])
@need_login
def send():
    if not csrf_ok(): abort(403)
    text = (request.json or {}).get("text", "").strip()
    if not text: return jsonify(error="empty"), 400
    if HERMES_BACKEND:
        with LOCK:
            hist = [m for m in STATE["messages"] if m["role"] in ("user", "agent")][-8:]
        add("user", text)
        add("agent", hermes_chat(text, hist))
        return jsonify(ok=True)
    low = text.lower()
    if low.strip() in ("jobs", "job", "jobs?", "running", "tasks"):
        with LOCK:
            lines = []
            for x, s in running_jobs().items():
                live = " (live)" if STATE.get("job") == x else ""
                lines.append("- " + x[:4] + " [" + s["engine"] + ", " + s["status"] + "]" + live + " " + s["task"][:80])
        add("user", text)
        add("agent", "\n".join(lines) if lines else "Koi browser task nahi chal raha.")
        return jsonify(ok=True)
    m = re.match(r"^\s*(?:view|live)\s+([0-9a-f]{2,12})\s*$", low)
    if m:
        with LOCK:
            match = [x for x in running_jobs() if x.startswith(m.group(1))]
            add("user", text)
            if match:
                STATE["job"] = match[0]
                j = JOBS[match[0]]
                add("system", "Live view ab job " + match[0][:4] + " pe hai (" + j["engine"] + "): " + j["task"][:80])
            else:
                add("agent", "Us id se koi running job nahi mila. 'jobs' likh kar list dekho.")
        return jsonify(ok=True)
    m = re.match(r"^\s*stop\s+([0-9a-f]{2,12})\s*$", low)
    if m:
        with LOCK:
            match = [x for x in running_jobs() if x.startswith(m.group(1))]
            add("user", text)
            if match:
                j = JOBS[match[0]]
                j["cmds"].append({"type": "stop"}); j["status"] = "stopping"
                add("system", "Job " + match[0][:4] + " stop ho rahi hai.")
            else:
                add("agent", "Us id se koi running job nahi mila. 'jobs' likh kar list dekho.")
        return jsonify(ok=True)
    if ("memory" in low or "yaad" in low) and any(w in low for w in ("clear", "delete", "reset", "bhool", "mita", "hata", "saaf")):
        with LOCK:
            STATE["messages"] = []
        try:
            DB.execute("DELETE FROM messages"); DB.execute("DELETE FROM meta WHERE k IN ('memory','since_mem')"); DB.commit()
        except Exception:
            pass
        add("agent", "Theek hai, saari yaadein aur chat history clear kar di. Page ek baar reload kar lo.")
        return jsonify(ok=True)
    try:
        sk_reply = skill_command(text)
    except Exception:
        sk_reply = None
    if sk_reply is None:
        try:
            sk_reply = mcp_command(text)
        except Exception:
            sk_reply = None
    if sk_reply is None:
        try:
            sk_reply = model_command(text)
        except Exception:
            sk_reply = None
    if sk_reply is not None:
        add("user", text)
        add("agent", sk_reply)
        return jsonify(ok=True)
    if (re.search(r"(story|kahani|katha)", low) and re.search(r"(video|film|clip|banao|banavo|banaiye|bana do|chahiye|banake)", low)
            and not re.search(r"(kholo|open|youtube|instagram|http)", low)):
        add("user", text)
        start_story(text)
        return jsonify(ok=True)
    lang = detect_lang(text)
    if lang:
        try: set_meta("lang", lang)
        except Exception: pass
    add("user", text)
    try:
        n = int(get_meta("since_mem", "0") or 0) + 1
        set_meta("since_mem", str(n))
        if n >= 6:
            set_meta("since_mem", "0")
            threading.Thread(target=update_memory, daemon=True).start()
    except Exception:
        pass
    with LOCK:
        aj = active_j()
        asking = bool(aj) and aj["status"] == "asking"
    if asking:
        with LOCK:
            aj["cmds"].append({"type": "resume", "text": text})
        return jsonify(ok=True)
    threading.Thread(target=handle, args=(text, is_admin()), daemon=True).start()
    return jsonify(ok=True)


@app.route("/api/state")
@need_login
def state():
    since = int(request.args.get("since", 0))
    with LOCK:
        j = active_j() or {}
        adm = is_admin()
        jobs = [{"id": x, "task": s["task"][:60], "engine": s["engine"], "status": s["status"]}
                for x, s in JOBS.items() if s["status"] != "done" and (adm or not s.get("owner"))]
        if j.get("owner") and not adm:
            j = {}
        return jsonify(messages=[m for m in STATE["messages"] if m["i"] > since], status=j.get("status", "idle"),
                       ask=j.get("ask"), shot_n=j.get("shot_n", 0), job=STATE.get("job") if (adm or not (JOBS.get(STATE.get("job") or "") or {}).get("owner")) else None, jobs=jobs)


@app.route("/api/shot")
@need_login
def shot():
    with LOCK:
        j = active_j()
        if j and j.get("owner") and not is_admin(): abort(404)
        img = j.get("shot") if j else None
    if not img: abort(404)
    return Response(img, mimetype="image/jpeg")


@app.route("/api/shot/<int:sid>")
@need_login
def shot_by_id(sid):
    with LOCK:
        if STATE.get("shot_owner", {}).get(sid) and not is_admin(): abort(404)
        img = STATE["shots"].get(sid)
    if not img: abort(404)
    return Response(img, mimetype="image/jpeg")


@app.route("/api/control", methods=["POST"])
@need_login
def control():
    if not csrf_ok(): abort(403)
    c = request.json or {}
    if c.get("type") not in ("click", "type", "key", "scroll", "resume", "pause", "stop", "goto"): abort(400)
    keep = {k: c[k] for k in ("type", "x", "y", "text", "key", "dy", "url") if k in c}
    with LOCK:
        j = active_j()
        if j and j.get("owner") and not is_admin(): abort(403)
        if not j: return jsonify(ok=False, err="no active job"), 409
        j["cmds"].append(keep)
        j["cmds"] = j["cmds"][-50:]
        if c["type"] == "stop":
            j["status"] = "stopping"
    return jsonify(ok=True)


def job_auth(job):
    tok = request.headers.get("Authorization", "")
    if not hmac.compare_digest(tok, "Bearer " + CFG["job_secret"]) or job not in JOBS:
        abort(403)




@app.route("/challengetest")
@need_login
def challengetest():
    return render_template_string("""<!doctype html><html><head><title>Just a moment...</title></head>
<body><div id="challenge-stage" style="padding:80px;text-align:center;font-family:sans-serif">
<h1>Verify you are human</h1><p>Checking your browser... this test page clears itself in 25s.</p></div>
<script>setTimeout(function(){location.href="/healthz"},25000)</script></body></html>""")

@app.route("/job/<job>/event", methods=["POST"])
def job_event(job):
    job_auth(job)
    d = request.get_json(force=True)
    k, t = d.get("kind"), d.get("text", "")
    j = JOBS[job]
    j["t"] = time.time()
    if k == "shot" and d.get("image"):
        import base64
        with LOCK:
            img = base64.b64decode(d["image"])
            j["shot"] = img; j["shot_n"] += 1
            STATE["shot_id"] += 1
            STATE["shots"][STATE["shot_id"]] = img
            STATE.setdefault("shot_owner", {})[STATE["shot_id"]] = bool(j.get("owner"))
            while len(STATE["shots"]) > 12:
                old_id = min(STATE["shots"])
                del STATE["shots"][old_id]
                STATE.get("shot_owner", {}).pop(old_id, None)
            if j["status"] in ("starting",): j["status"] = "running"
    elif k == "status":
        with LOCK:
            if j["status"] in ("starting", "asking"): j["status"] = "running"
            if j["status"] == "running": j["ask"] = None
        add("system", t)
    elif k == "ask":
        with LOCK: j["ask"] = t; j["status"] = "asking"
        add("system", ("Job " + job[:4] + " needs you: " if STATE.get("job") != job else "Needs you: ") + t)
    elif k == "captcha":
        with LOCK:
            j["ask"] = t; j["status"] = "asking"
            DB.execute("INSERT INTO captcha_events(job,kind,url,t) VALUES(?,?,?,?)", (job, "detected", t[:200], int(time.time())))
            DB.execute("INSERT OR REPLACE INTO job_checkpoints(job,task,url,engine,t) VALUES(?,?,?,?,?)", (job, j.get("task", "")[:500], t[:200], j.get("engine", ""), int(time.time())))
            DB.commit()
        add("system", "\u26a0\ufe0f Captcha / human-check mila (" + t[:120] + "). Live preview me solve karke Continue dabao - solve hote hi task khud wapas chalu ho jayega.")
        sub = load_pushsub()
        if sub:
            import threading
            threading.Thread(target=notify_push, args=("Nova ruka hai - Captcha", "Browser task me captcha aaya. Solve karne ke liye live preview kholo.", sub.get("base", "") + "/"), daemon=True).start()
    elif k == "captcha_cleared":
        with LOCK:
            j["ask"] = None
            if j["status"] == "asking": j["status"] = "running"
            DB.execute("INSERT INTO captcha_events(job,kind,url,t) VALUES(?,?,?,?)", (job, "cleared", t[:200], int(time.time())))
            DB.execute("DELETE FROM job_checkpoints WHERE job=?", (job,)); DB.commit()
        add("system", "Captcha solve ho gaya - task wapas chalu. " + t[:80])
    elif k in ("captcha_timeout", "captcha_cancelled"):
        with LOCK:
            j["ask"] = None
            if j["status"] == "asking": j["status"] = "running"
            DB.execute("INSERT INTO captcha_events(job,kind,url,t) VALUES(?,?,?,?)", (job, k.replace("captcha_", ""), t[:200], int(time.time())))
            DB.execute("DELETE FROM job_checkpoints WHERE job=?", (job,)); DB.commit()
        add("system", "Challenge " + ("time-out ho gaya." if k == "captcha_timeout" else "cancel kiya.") + " " + t[:80])
    elif k == "answer":
        with LOCK:
            j["status"] = "done"; j["ask"] = None
            sid = STATE["shot_id"] if j.get("shot") else None
            if STATE.get("job") == job:
                STATE["job"] = next((x for x, s in JOBS.items() if s["status"] != "done"), None)
        add("agent", t, shot=sid)
    return jsonify(ok=True)


@app.route("/job/<job>/commands")
def job_cmds(job):
    job_auth(job)
    with LOCK:
        j = JOBS[job]
        c, j["cmds"] = j["cmds"], []
        if any(x.get("type") == "resume" for x in c): j["status"] = "running"; j["ask"] = None
    return jsonify(commands=c)


PDF_DIR = os.path.join(HERE, "pdfs")
os.makedirs(PDF_DIR, exist_ok=True)


IMG_EXTS = {"png", "jpg", "jpeg", "webp", "gif"}
TXT_EXTS = {"txt", "csv", "md", "docx"}
AUDIO_EXTS = {"mp3", "m4a", "wav", "ogg", "opus", "webm"}
VIDEO_EXTS = {"mp4", "mov", "mkv"}
UP_EXTS = IMG_EXTS | TXT_EXTS | AUDIO_EXTS | VIDEO_EXTS | {"pdf", "pptx", "xlsx", "ppt"}


def docx_text(path):
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
        xml = re.sub(r"</w:p>", "\n", xml)
        return re.sub(r"<[^>]+>", "", xml)[:7000]
    except Exception:
        return ""


def describe_image(img_bytes, name, caption=""):
    import base64 as b
    b64 = b.b64encode(img_bytes).decode()
    q = "Max ne ye image bheji hai (%s). 2-4 lines me Hinglish me batao: kya dikh raha hai, aur koi text hai to padh ke batao." % name
    if caption:
        q += " Max ka message iske saath: \"%s\" - description me us angle ko cover karo." % caption[:300]
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": q},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]
    out = nv_chat(msgs, max_tokens=1600, model=VISION_MODEL)
    return (out or "").strip()


@app.route("/api/upload", methods=["POST"])
@need_login
def upload():
    if not csrf_ok(): abort(403)
    f = request.files.get("f")
    if not f or "." not in (f.filename or ""):
        return jsonify(error="file nahi mili"), 400
    name = os.path.basename(f.filename)[:80]
    ext = name.rsplit(".", 1)[1].lower()
    if ext not in UP_EXTS:
        return jsonify(error="Ye file type support nahi hai (pdf, image, audio, txt, csv, docx)"), 400
    caption = (request.form.get("caption") or "").strip()[:2000]
    fid = uuid.uuid4().hex[:10]
    path = os.path.join(PDF_DIR, fid + "." + ext)
    f.save(path)
    try:
        old_files = sorted((os.path.getmtime(os.path.join(PDF_DIR, x)), x) for x in os.listdir(PDF_DIR))
        for _, old_f in old_files[:-15]:
            os.remove(os.path.join(PDF_DIR, old_f))
    except Exception:
        pass
    if ext == "pdf":
        set_meta("pdfname_" + fid, name)
        pdata = (request.form.get("text") or "").strip()
        if not pdata:
            try:
                from pypdf import PdfReader
                pdata = "\n".join((pg.extract_text() or "") for pg in PdfReader(path).pages[:25])
            except Exception:
                pdata = ""
        add("file", name + " (fid:" + fid + ")", data=pdata[:7000])
        kind, url = "pdf", "pdf/" + fid
    elif ext in AUDIO_EXTS:
        try:
            tr = transcribe_audio(path)
        except Exception as e:
            tr = "(audio transcribe nahi ho paya: " + str(e)[:60] + ")"
        add("user", "\U0001f3a4 " + name, data=tr[:6000])
        kind, url = "text", ""
    elif ext in VIDEO_EXTS:
        add("user", "\U0001f3ac " + name + " (fid:" + fid + ")", data="(video upload - media actions ke liye fid:" + fid + ")")
        kind, url = "video", ""
    elif ext in IMG_EXTS:
        img = open(path, "rb").read()
        sid = store_shot(img)
        try:
            desc = describe_image(img, name, caption)
        except Exception:
            desc = "(image describe nahi ho payi)"
        add("user", "🖼 " + name, shot=sid, data=desc)
        kind, url = "image", ""
    else:
        data = (request.form.get("text") or "").strip()[:7000]
        if ext == "docx" and not data:
            data = docx_text(path)
        add("file", name + " (fid:" + fid + ")", data=data)
        kind, url = "text", ""
    if caption:
        add("user", caption)
        threading.Thread(target=handle, args=(caption,), daemon=True).start()
    else:
        threading.Thread(target=handle, args=("",), daemon=True).start()
    return jsonify(ok=True, kind=kind, url=url, name=name, handled=bool(caption))


@app.route("/pdf/<pid>")
@need_login
def pdf_page(pid):
    if not pid.isalnum() or not os.path.exists(os.path.join(PDF_DIR, pid + ".pdf")): abort(404)
    return render_template("pdf.html", pid=pid, name=get_meta("pdfname_" + pid, "document.pdf"))


@app.route("/pdf/file/<pid>")
@need_login
def pdf_file(pid):
    if not pid.isalnum(): abort(404)
    path = os.path.join(PDF_DIR, pid + ".pdf")
    if not os.path.exists(path): abort(404)
    return Response(open(path, "rb").read(), mimetype="application/pdf")


@app.route("/key")
def owner_key():
    if not ADMIN_SHA or not is_admin():
        abort(404)
    r = rel("")
    r.set_cookie("nova_admin", request.args.get("key", ""), max_age=90 * 24 * 3600,
                 httponly=True, samesite="Lax", secure=True)
    return r


@app.route("/api/vid/<int:vid>")
@need_login
def api_vid(vid):
    data = STATE.get("vids", {}).get(vid)
    if not data: abort(404)
    return Response(data, mimetype="video/mp4")


@app.route("/story/<sid>")
@need_login
def story_page(sid):
    if not re.fullmatch(r"[0-9a-f]{6,16}", sid): abort(404)
    p = os.path.join(HERE, "stories", sid, "story.json")
    if not os.path.isfile(p): abort(404)
    with open(p) as f:
        st = json.load(f)
    return render_template("story.html", story=st, sid=sid, story_json=json.dumps(st).replace("</", "<\\/"))


def story_job_auth(sid):
    tok = request.headers.get("Authorization", "")
    if not hmac.compare_digest(tok, "Bearer " + CFG["job_secret"]): abort(403)
    if not re.fullmatch(r"[0-9a-f]{6,16}", sid): abort(404)


@app.route("/story/<sid>/file/<name>", methods=["POST"])
def story_file_up(sid, name):
    story_job_auth(sid)
    if not (re.fullmatch(r"\d{2}\.mp3", name) or name == "story.mp4"): abort(404)
    d = os.path.join(HERE, "stories", sid)
    if not os.path.isdir(d): abort(404)
    data = request.get_data()
    if not data or len(data) > 62914560: abort(400)
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)
    return jsonify(ok=True, bytes=len(data))


@app.route("/story/<sid>/render_done", methods=["POST"])
def story_render_done(sid):
    story_job_auth(sid)
    p = os.path.join(HERE, "stories", sid, "story.json")
    if not os.path.isfile(p): abort(404)
    d = request.get_json(force=True)
    with open(p) as f:
        st = json.load(f)
    secs = d.get("seconds") or []
    for i, s in enumerate(st.get("scenes", [])):
        if i < len(secs):
            try: s["seconds"] = min(12, max(3, int(secs[i])))
            except Exception: pass
    with open(p, "w") as f:
        json.dump(st, f)
    return jsonify(ok=True)


@app.route("/vid3d/<vid>/file", methods=["POST"])
def vid3d_file_up(vid):
    tok = request.headers.get("Authorization", "")
    if not hmac.compare_digest(tok, "Bearer " + CFG["job_secret"]): abort(403)
    if not re.fullmatch(r"[0-9a-f]{6,16}", vid): abort(404)
    data = request.get_data()
    if not data or len(data) > 62914560: abort(400)
    d = os.path.join(HERE, "vid3d")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, vid + ".mp4"), "wb") as f:
        f.write(data)
    add("agent", "3D video ready!", vid=store_vid(data))
    return jsonify(ok=True, bytes=len(data))


@app.route("/media/<mid>/file", methods=["POST"])
def media_file_up(mid):
    tok = request.headers.get("Authorization", "")
    if not hmac.compare_digest(tok, "Bearer " + CFG["job_secret"]): abort(403)
    if not re.fullmatch(r"[0-9a-z-]{6,30}", mid): abort(404)
    data = request.get_data()
    if not data or len(data) > 62914560: abort(400)
    name = re.sub(r"[^A-Za-z0-9._-]", "", request.headers.get("X-Name") or "out.mp4")[:60]
    d = os.path.join(HERE, "mediaout")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, mid + "-" + name), "wb") as f:
        f.write(data)
    low = name.lower()
    if low.endswith(".mp4"):
        add("agent", "Video ready! \U0001f3ac", vid=store_vid(data))
    elif low.endswith(".gif"):
        add("agent", "GIF ready!", shot=store_shot(data), dl="/mediafile/" + mid + "-" + name)
    elif low.endswith((".png", ".jpg", ".jpeg", ".webp")):
        add("agent", "Image ready!", shot=store_shot(data), dl="/mediafile/" + mid + "-" + name)
    elif low.endswith((".txt", ".srt")):
        try:
            txt = data.decode("utf-8", "ignore")
        except Exception:
            txt = ""
        add("agent", "Transcript ready:\n" + txt[:1500], dl="/mediafile/" + mid + "-" + name)
    else:
        add("agent", name + " ready!", dl="/mediafile/" + mid + "-" + name)
    return jsonify(ok=True, bytes=len(data))


@app.route("/media/<mid>/failed", methods=["POST"])
def media_failed(mid):
    tok = request.headers.get("Authorization", "")
    if not hmac.compare_digest(tok, "Bearer " + CFG["job_secret"]): abort(403)
    if not re.fullmatch(r"[0-9a-z-]{6,30}", mid): abort(404)
    msg = request.get_data()[:300].decode("utf-8", "ignore")
    add("agent", "Media job fail ho gaya: " + msg[:200])
    return jsonify(ok=True)


@app.route("/mediafile/<name>")
@need_login
def media_file_get(name):
    name = re.sub(r"[^A-Za-z0-9._-]", "", name)[:80]
    pth = os.path.join(HERE, "mediaout", name)
    if not os.path.isfile(pth): abort(404)
    with open(pth, "rb") as f:
        return Response(f.read(), mimetype="application/octet-stream",
                        headers={"Content-Disposition": "attachment; filename=" + name})


@app.route("/mediasrc/<fid>")
def media_src(fid):
    tok = request.headers.get("Authorization", "")
    if not hmac.compare_digest(tok, "Bearer " + CFG["job_secret"]): abort(403)
    if not re.fullmatch(r"[0-9a-f]{6,16}", fid): abort(404)
    for ext in sorted(VIDEO_EXTS | AUDIO_EXTS):
        pth = os.path.join(PDF_DIR, fid + "." + ext)
        if os.path.isfile(pth):
            with open(pth, "rb") as f:
                return Response(f.read(), mimetype="application/octet-stream", headers={"X-Ext": "." + ext})
    abort(404)


@app.route("/filesrc/<fid>")
def file_src(fid):
    tok = request.headers.get("Authorization", "")
    if not hmac.compare_digest(tok, "Bearer " + CFG["job_secret"]): abort(403)
    if not re.fullmatch(r"[0-9a-f]{6,16}", fid): abort(404)
    for f in os.listdir(PDF_DIR):
        stem, _, ext = f.rpartition(".")
        if stem == fid:
            pth = os.path.join(PDF_DIR, f)
            with open(pth, "rb") as fh:
                return Response(fh.read(), mimetype="application/octet-stream",
                                headers={"X-Ext": "." + ext.lower(), "X-Name": f})
    abort(404)


@app.route("/storymeta/<sid>")
@need_login
def story_meta(sid):
    if not re.fullmatch(r"[0-9a-f]{6,16}", sid): abort(404)
    p = os.path.join(HERE, "stories", sid, "story.json")
    if not os.path.isfile(p): abort(404)
    with open(p) as f:
        st = json.load(f)
    return jsonify(mp4=os.path.isfile(os.path.join(HERE, "stories", sid, "story.mp4")),
                   seconds=[s.get("seconds", 4) for s in st.get("scenes", [])])


@app.route("/storymp4/<sid>")
@need_login
def story_mp4(sid):
    if not re.fullmatch(r"[0-9a-f]{6,16}", sid): abort(404)
    p = os.path.join(HERE, "stories", sid, "story.mp4")
    if not os.path.isfile(p): abort(404)
    with open(p, "rb") as f:
        return Response(f.read(), mimetype="video/mp4")


@app.route("/storyaudio/<sid>/<name>")
@need_login
def story_audio(sid, name):
    if not re.fullmatch(r"[0-9a-f]{6,16}", sid) or not re.fullmatch(r"\d{2}\.mp3", name): abort(404)
    p = os.path.join(HERE, "stories", sid, name)
    if not os.path.isfile(p): abort(404)
    with open(p, "rb") as f:
        return Response(f.read(), mimetype="audio/mpeg")


@app.route("/storyimg/<sid>/<name>")
@need_login
def story_img(sid, name):
    if not re.fullmatch(r"[0-9a-f]{6,16}", sid) or not re.fullmatch(r"\d{2}\.jpg", name): abort(404)
    p = os.path.join(HERE, "stories", sid, name)
    if not os.path.isfile(p): abort(404)
    with open(p, "rb") as f:
        return Response(f.read(), mimetype="image/jpeg")


@app.route("/healthz")
def health(): return "ok"


import faulthandler as _fh, signal as _sig
_fh.register(_sig.SIGUSR1)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
