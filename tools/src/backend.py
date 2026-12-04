

# ============================================================== Gala: a gala audited while it runs
# Files arrive during the gala in an inbox folder (the scanner, the Gen7 computer, or the browser save there).
# The portal sorts each one into its session: data/sessions/S<n>/{meet,gen7,scans,ocr,reports}. From each session's
# Meet Manager entries export it knows the events and heats to expect; when an event's lane sheet pack and all its
# heats' Gen7 race PDFs are in, it asks gala-claude (a question on the board) to transcribe and audit that event.
SESSION_DIRS = [
    ("meet", "Meet Manager files", "Entries, merge results and final exports (.zip / .hy3), Meet Manager prints"),
    ("gen7", "Gen7 race PDFs", "One PDF per race, as Gen7 prints them"),
    ("scans", "Scans", "Lane sheet packs (one per event), DQ slips, the ETD programme"),
    ("ocr", "OCR (Claude)", "One JSON per lane sheet, DQ slip or ETD page, and dq-codes.json"),
    ("reports", "Reports (Claude)", "Event and session audit reports, merge results .hy3, final audit"),
]
SESSION_KEYS = [d[0] for d in SESSION_DIRS]
SKIP_NAME = re.compile(r"^[.~]|\.(part|partial|tmp|crdownload|download|lock)$|^(thumbs\.db|desktop\.ini)$", re.I)
SESSION_RX = re.compile(r"(?i)(?:\bsession|\bsess|\bses)\s*[-_#.]?\s*(\d{1,2})(?!\d)|(?<![a-z0-9])s(\d{1,2})(?![0-9])")
EVENT_RX = re.compile(r"(?i)(?:\bevent|\bevt|\bev|(?<![a-z0-9])e)\s*[-_#.]?\s*(\d{1,3})(?!\d)")
GEN7_RX = re.compile(r"Event:\s*(\d+)\s+Heat:\s*(\d+)\s+Race\s*#\s*(\d+)")   # \s also matches line breaks
GEN7_TIME = re.compile(r"(?<![\d:.])(?:\d{1,2}:)?\d{2}\.\d{2}(?![\d.])")   # a swim time on a Gen7 race
GEN7_SESSION = re.compile(r"Session:\s*(\d+)")
OCR_LANE = re.compile(r"-event0*(\d+)[PFS]?-lane(\d+)-p\d+\.json$", re.I)   # 306S: a swim-off's sheets (gala-ocr 1.7.0)
OCR_SLIP = re.compile(r"-event0*(\d+)[PFS]?-heat\d+-lane\d+-p\d+\.json$", re.I)
OCR_PAGE = re.compile(r"-p(\d{3,4})\.json$", re.I)
MEET_EXT = (".zip", ".hy3", ".cl2", ".ev3", ".hyv")
CLAUDE_WHO = "gala-claude"
# Merge results files carry the date and time they were written in their name; the questions tell Claude so.
STAMP = "<YYYY-MM-DD_HHMM>"
STAMP_NOTE = ("Put the date and time you write it in the file name in place of `%s` (e.g. `2026-11-08_1532`, from "
              "`date +%%Y-%%m-%%d_%%H%%M`), and use that same file name below." % STAMP)
SETTLE = 6   # seconds a new file's size and time must stay the same before it is taken (it may still be copying)


def _meet_events(path):
    """Meet Manager's meet events export (.zip with an .ev3/.hyv, or either file): {event: {round, relay, sex, groups,
    session, day}}. The same reading as gala-ocr's hy3.meet_events: one row per sub-event (101A 14-15, 101B 16-109),
    whose ages are the event's groups; an open top (109 in the .ev3, 0 in the .hyv) is 200."""
    import zipfile
    try:
        if path.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                names = sorted((x for x in z.namelist() if x.lower().endswith((".ev3", ".hyv"))),
                               key=lambda x: not x.lower().endswith(".ev3"))
                if not names:
                    return {}
                name, text = names[0], z.read(names[0]).decode("latin-1")
        else:
            name, text = path, open(path, encoding="latin-1").read()
    except Exception:
        return {}
    ev3 = name.lower().endswith(".ev3")
    out = {}
    for ln in text.splitlines()[1:]:
        f = [x.strip() for x in ln.split(";")]
        try:
            if ev3 and len(f) >= 26:
                e, rnd, relay, sex, lo, hi = int(f[0]), f[2], f[4] == "R", f[5], int(f[6] or 0), int(f[7] or 0)
                sess, day = int(f[21] or 0), int(f[23] or 0)
            elif not ev3 and len(f) >= 8:
                m = re.fullmatch(r"(\d+)[A-Za-z]?", f[0])
                e, rnd, sex, relay, lo, hi = int(m[1]), f[1], {"F": "W"}.get(f[2], f[2]), f[3] == "R", int(f[4] or 0), int(f[5] or 0)
                sess, day = 0, 0
            else:
                continue
        except (ValueError, TypeError):
            continue
        hi = 200 if hi == 0 or hi >= 99 else hi
        ev = out.setdefault(e, {"round": rnd, "relay": relay, "sex": sex, "groups": [], "session": sess, "day": day})
        if [lo, hi] not in ev["groups"]:
            ev["groups"].append([lo, hi])
    for ev in out.values():
        ev["groups"].sort()
    return out


def round_of(desc):
    """The round in a Meet Manager or Gen7 event title or session report row: "P" (Prelims, Heats), "S" (Swim-off),
    "F" (Finals), or ""."""
    d = (desc or "").strip().lower()
    return "P" if re.search(r"\b(prelims?|heats)$|^(prelims?|heats)\b", d) else \
        "S" if re.search(r"swim[ -]?offs?", d) else "F" if re.search(r"\bfinals?$|^finals?\b", d) else ""


ROUND_WORD = {"P": "Prelims", "F": "Final", "S": "Swim-off", "": ""}


def _first(m):
    return int(next(g for g in m.groups() if g)) if m else None


def merge_changes(old, new):
    """The swims whose result differs between two merge results files (by swimmer ID and event): heat, lane, time,
    status and DQ code; and entries in only one of them. One line each, for people to check."""
    def read(path):
        out, d1, key = {}, "", None
        try:
            with open(path, encoding="latin-1", newline="") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return out
        for ln in lines:
            if ln.startswith("D1"):
                d1 = ln
            elif ln.startswith("E1"):
                key = (ln[2:8].strip(), int(ln[38:42] or 0))
                out[key] = {"name": "%s, %s" % (d1[8:28].strip(), d1[28:48].strip()), "res": None}
            elif ln.startswith("E2") and key in out:
                heat, lane = ln[20:23].strip(), ln[23:26].strip()
                out[key]["res"] = (int(heat) if heat.isdigit() else 0, int(lane) if lane.isdigit() else 0,
                                   ln[3:11].strip(), ln[12:15].strip())
        return out

    def show(r):
        if not r or not r[0]:
            return "no result"
        return "H%d L%d %s%s" % (r[0], r[1], r[2] if r[2] not in ("", "0,00") else "no time",
                                  {"R": " N/S", "": ""}.get(r[3], " " + r[3]))
    a, b = read(old), read(new)
    out = []
    for k in sorted(set(a) | set(b), key=lambda k: (k[1], (b.get(k) or a.get(k))["name"])):
        name = (b.get(k) or a.get(k))["name"]
        if k not in b:
            out.append("%s (ID %s): in the previous file only (%s)" % (name, k[0], show(a[k]["res"])))
        elif k not in a:
            out.append("%s (ID %s): new in this file (%s)" % (name, k[0], show(b[k]["res"])))
        elif a[k]["res"] != b[k]["res"]:
            out.append("%s (ID %s): %s -> %s" % (name, k[0], show(a[k]["res"]), show(b[k]["res"])))
    return out


def _ls(folder):
    out = []
    try:
        names = sorted(os.listdir(folder), key=str.lower)
    except OSError:
        return out
    for n in names:
        if n.startswith("."):
            continue
        p = os.path.join(folder, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({"name": n, "dir": os.path.isdir(p), "size": st.st_size, "mtime": st.st_mtime})
    return out


def _unique(folder, name):
    base, ext = os.path.splitext(name)
    cand, i = name, 2
    while os.path.exists(os.path.join(folder, cand)):
        cand = "%s (%d)%s" % (base, i, ext)
        i += 1
    return cand


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _read_fixes(path):
    """The Quick Fix list audit_report.py --quick-fixes writes as JSON: [{event, heat, lane, inFile, checks, scans}]."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for x in d if isinstance(d, list) else []:
        if isinstance(x, dict):
            out.append({"heat": x.get("heat"), "lane": x.get("lane"), "inFile": str(x.get("inFile") or ""),
                        "checks": [str(c) for c in x.get("checks") or []][:12],
                        "scans": [{"label": str(sc.get("label") or ""), "scan": str(sc.get("scan") or ""),
                                   "page": sc.get("page")} for sc in x.get("scans") or [] if isinstance(sc, dict)][:4],
                        "times": x.get("times") if isinstance(x.get("times"), dict) else None})
    return out


def _read_times(path):
    """audit_report.py --times: [{event, heat, lane, tp, pb, sw, median, final, ...}] -> {"heat.lane": times}."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return {"%s.%s" % (x.get("heat"), x.get("lane")): x for x in d if isinstance(x, dict)} if isinstance(d, list) else {}


def _same_file(a, b):
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                x, y = fa.read(1 << 20), fb.read(1 << 20)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False



# Confirmations: each swim with a time, by how its TP, PB and SW median agree (within CONFIRM_TOL hundredths).
# (key, title, what it holds, options to pick from (the first needs no reason), the value shown when there's no choice)
CONFIRM_TOL = 30
CONFIRM_SECTIONS = [
    ("allmatch", "All Match", "TP, PB and the SW median agree within 0.30 s: TP", ["tp", "sw", "pb"], "tp"),
    ("nopb", "All Match NO PB", "No PB; TP and the SW median agree within 0.30 s: TP", ["tp", "sw"], "tp"),
    ("notp", "All Match NO TP", "No TP; PB and the SW median agree within 0.30 s: the SW median", [], "sw"),
    ("notppb", "SW Median - No TP or BP - all SW within 0.3s of Median", "No TP and no PB; every SW time within 0.30 s of "
               "the SW median: the SW median", [], "sw"),
    ("notppbx", "SW Median - No TP or BP - not all SW within 0.3s of Median", "No TP and no PB; an SW time more than "
                "0.30 s from the SW median, or only one SW time: confirm the SW median, or override it with a time and "
                "a reason", ["sw"], None),
    ("overlap", "Overlap", "Two of the three pairs (TP-PB, TP-SW median, PB-SW median) agree within 0.30 s, the third "
                "doesn't", ["tp", "sw", "pb"], None),
    ("badtp", "Bad TP - Rest Match", "PB and the SW median agree within 0.30 s, TP doesn't", ["sw", "tp", "pb"], None),
    ("badsw", "Bad SW Median - TP/BP Match", "TP and PB agree within 0.30 s, the SW median doesn't", ["tp", "sw", "pb"], None),
    ("badpb", "Bad PB - TP/SW Median Match", "TP and the SW median agree within 0.30 s, PB doesn't", ["tp", "sw", "pb"], None),
    ("notpmis", "NO TP - SW Median - BP Mismatch", "No TP; PB and the SW median don't agree within 0.30 s", ["sw", "pb"], None),
    ("nomatch", "No Match", "No two of TP, PB and the SW median agree within 0.30 s", ["sw", "tp", "pb"], None),
]
PICK_NAME = {"tp": "TP", "pb": "PB", "sw": "SW median", "time": "Override"}
# Sections whose swims can be given a time typed in (pick "time", with a reason) in place of TP, PB or the SW median.
OVERRIDE = {"notppbx"}
# Sections whose swims start confirmed with the first option; another pick (with a reason) can be made per swim.
AUTO_CONFIRM = {"allmatch", "nopb"}


def _hund(t):
    """'1:05.32' or '32.10' -> hundredths (None if it isn't a time)."""
    m = re.fullmatch(r"\s*(?:(\d{1,2}):)?(\d{1,2})\.(\d{2})\d*\s*", str(t or ""))
    return (int(m.group(1) or 0) * 60 + int(m.group(2))) * 100 + int(m.group(3)) if m else None


def _hstr(h):
    """Hundredths -> '1:05.32' or '35.10'."""
    m, rest = divmod(int(h), 6000)
    return ("%d:%02d.%02d" % (m, rest // 100, rest % 100)) if m else "%d.%02d" % (rest // 100, rest % 100)


def sw_median(times):
    """The SW median of times in hundredths, as the final time takes it: the middle one, or for an even count the
    mean of the middle two with the thousandths dropped."""
    v = sorted(times)
    if not v:
        return None
    k = len(v) // 2
    return v[k] if len(v) % 2 else (v[k - 1] + v[k]) // 2


def confirm_category(tp, pb, med, tol=CONFIRM_TOL, sw=None):
    """The confirmation section of a swim from its TP, PB and SW median (hundredths or None), and its SW times."""
    ok = lambda a, b: a is not None and b is not None and abs(a - b) <= tol  # noqa: E731
    if tp is not None and pb is not None and med is not None:
        pairs = ok(tp, pb) + ok(tp, med) + ok(pb, med)
        return ("allmatch" if pairs == 3 else "overlap" if pairs == 2 else "badsw" if ok(tp, pb)
                else "badtp" if ok(pb, med) else "badpb" if ok(tp, med) else "nomatch")
    if tp is not None and med is not None:
        return "nopb" if ok(tp, med) else "nomatch"
    if pb is not None and med is not None:
        return "notp" if ok(pb, med) else "notpmis"
    if med is not None:   # the SW median alone: is every watch within the tolerance of their median?
        sw = [x for x in sw or [] if x is not None]
        return "notppb" if len(sw) >= 2 and all(abs(x - med) <= tol for x in sw) else "notppbx"
    if tp is not None or pb is not None:   # TP and/or PB with no SW times
        return "nomatch"
    return None


class Gala:
    def __init__(self, root, inbox, store):
        self.root = os.path.abspath(root)
        self.inbox = os.path.abspath(inbox or os.path.join(self.root, "inbox"))
        self.store = store
        self.lock = threading.RLock()
        self.cache = {}
        self.tlock = threading.Lock()
        self.tcache, self.tdirty = None, False
        self.tcache_file = os.path.join(self.root, ".portal-cache.json")
        # what the portal is reading, for the page's log box: {active, started, finished, done, total, lines}
        self._warm = False
        self.step, self.step_detail, self.step_since, self.loop_at, self.ov_since = None, "", None, None, None
        self._totals, self._totals_at = None, 0
        self.plock, self.probes = threading.Lock(), {}   # linked inbox folders: path -> {ok, at, pending, since, why}
        self.reading = {"active": False, "started": None, "finished": None, "done": 0, "total": 0, "lines": [],
                        "files": []}
        # inbox file -> ((size, mtime), when this computer first saw it like that), to wait until it is fully
        # written. Timed by this computer's clock, not the file's mtime, which on a Windows share comes from
        # another computer's clock and may be ahead or behind.
        self.seen = {}
        for d in (self.root, self.inbox, os.path.join(self.root, "sessions"), os.path.join(self.root, "unsorted")):
            os.makedirs(d, exist_ok=True)
        self.state_file = os.path.join(self.root, "state.json")
        try:
            with open(self.state_file, encoding="utf-8") as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("auto", True)
        self.state.setdefault("log", [])
        self.state.setdefault("asked", {})
        self.state.setdefault("ticks", {})
        self.rechecks = {}
        self.jobs = {}

    # ---------------------------------------------------------------- state
    def save(self):
        with self.lock:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=1)
            os.replace(tmp, self.state_file)

    def log(self, text, **kw):
        with self.lock:
            self.state["log"] = (self.state["log"] + [dict(kw, ts=time.time(), text=text)])[-300:]
            self.save()

    # ---------------------------------------------------------------- reading files (cached by size and mtime)
    def _cached(self, kind, path, fn):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (kind, path)
        hit = self.cache.get(key)
        if hit and hit[0] == (st.st_mtime, st.st_size):
            return hit[1]
        val = fn(path)
        self.cache[key] = ((st.st_mtime, st.st_size), val)
        return val

    # pdfinfo / pdftotext output, kept in data/.portal-cache.json too, so a restart doesn't read every PDF again
    # (hundreds of Gen7 races and scans: minutes on a slow computer, while the page waits)
    def _tool(self, args, path, timeout):
        try:
            st = os.stat(path)
        except OSError:
            raise OSError("gone")
        key = " ".join(args) + "\0" + path
        sig = [st.st_mtime, st.st_size]
        with self.tlock:
            if self.tcache is None:
                try:
                    with open(self.tcache_file, encoding="utf-8") as f:
                        self.tcache = json.load(f)
                except (OSError, ValueError):
                    self.tcache = {}
            hit = self.tcache.get(key)
        if hit and hit[0] == sig:
            return hit[1]
        rel = self._rel(path)
        what = {"pdfinfo": "page count", "pdftotext": "text"}.get(args[0], args[0])
        t0 = time.time()
        try:
            out = subprocess.run(list(args) + [path, "-"] if args[0] == "pdftotext" else list(args) + [path],
                                 capture_output=True, text=True, timeout=timeout).stdout
        except (OSError, subprocess.SubprocessError) as e:
            self.rlog("Couldn't read %s (%s): %s" % (rel, what, e), bad=True)
            raise
        took = time.time() - t0
        self.rlog("Read %s (%s%s)" % (rel, what, ", %.1fs" % took if took >= 1 else ""), path=path)
        with self.tlock:
            self.tcache[key] = [sig, out]
            self.tdirty = True
        return out

    def _rel(self, path):
        try:
            r = os.path.relpath(path, self.root)
            return path if r.startswith("..") else r
        except ValueError:
            return path

    def rlog(self, text, path=None, bad=False):
        """A line for the page's reading log (the last 300 are kept)."""
        r = self.reading
        line = {"ts": time.time(), "text": text}
        if bad:
            line["bad"] = True
        r["lines"] = (r["lines"] + [line])[-300:]
        if path and r["active"] and path not in r["files"]:
            r["files"].append(path)
            r["done"] = len(r["files"])

    def _fresh(self, path):
        """Whether pdfinfo/pdftotext output for this file is in the saved cache and up to date."""
        try:
            st = os.stat(path)
        except OSError:
            return True
        sig = [st.st_mtime, st.st_size]
        with self.tlock:
            if self.tcache is None:
                try:
                    with open(self.tcache_file, encoding="utf-8") as f:
                        self.tcache = json.load(f)
                except (OSError, ValueError):
                    self.tcache = {}
            fresh = getattr(self, "_freshset", None)
            if fresh is None or fresh[0] is not self.tcache or fresh[1] != len(self.tcache):
                fresh = (self.tcache, len(self.tcache), {k.split("\0", 1)[1]: v[0] for k, v in self.tcache.items()})
                self._freshset = fresh
        return fresh[2].get(path) == sig

    def warm(self):
        """Read the whole data folder once (after a start, an update or a restore), logging what it does."""
        r = self.reading
        r.update(active=True, started=time.time(), finished=None, done=0, total=0, files=[])
        t0 = time.time()
        self.rlog("Reading the data folder %s" % self.root)
        try:
            ns = self.sessions()
            self.rlog("Looking in sessions/: %d session%s (%s)" % (len(ns), "" if len(ns) == 1 else "s",
                                                                  ", ".join("S%d" % n for n in ns) or "none yet"))
            todo = 0
            for n in ns:
                for sub in ("meet", "gen7", "scans"):
                    d = os.path.join(self.root, "sessions", "S%d" % n, sub)
                    pdfs = [os.path.join(d, f["name"]) for f in _ls(d) if not f["dir"] and f["name"].lower().endswith(".pdf")]
                    others = len([f for f in _ls(d) if not f["dir"]]) - len(pdfs)
                    need = [p for p in pdfs if not self._fresh(p)]
                    todo += len(need)
                    if not pdfs and not others:
                        self.rlog("Looking in S%d/%s: empty" % (n, sub))
                        continue
                    self.rlog("Looking in S%d/%s: %d PDF%s%s; %s" % (
                        n, sub, len(pdfs), "" if len(pdfs) == 1 else "s",
                        " and %d other file%s" % (others, "" if others == 1 else "s") if others else "",
                        "%d to read" % len(need) if need else "all already read"))
            r["total"] = todo
            self.rlog("%d PDF%s to read" % (todo, "" if todo == 1 else "s") if todo else
                      "Nothing new to read: working out the sessions from the saved readings")
            for n in ns:
                self.rlog("Session %d: working out its events, heats and races" % n)
                s = self.session(n)
                self.rlog("Session %d: %d event%s, %d Gen7 race%s, %d scan%s" % (
                    n, len(s.get("events") or []), "" if len(s.get("events") or []) == 1 else "s",
                    s.get("races") or 0, "" if s.get("races") == 1 else "s",
                    len(s.get("scans") or []), "" if len(s.get("scans") or []) == 1 else "s"))
            self.save_tool_cache()
            self.rlog("Done in %.0fs: read %d PDF%s" % (time.time() - t0, r["done"], "" if r["done"] == 1 else "s"))
        except Exception as e:
            self.rlog("Stopped: %r" % (e,), bad=True)
            raise
        finally:
            r.update(active=False, finished=time.time())
            self._warm = True

    def save_tool_cache(self):
        with self.tlock:
            if not self.tdirty or self.tcache is None:
                return
            live = {k: v for k, v in self.tcache.items() if os.path.exists(k.split("\0", 1)[1])}
            self.tcache, self.tdirty = live, False
            try:
                tmp = self.tcache_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(live, f)
                os.replace(tmp, self.tcache_file)
            except OSError:
                pass

    def pdf_pages(self, path):
        def run(p):
            try:
                out = self._tool(["pdfinfo"], p, 30)
                m = re.search(r"^Pages:\s+(\d+)", out, re.M)
                return int(m.group(1)) if m else None
            except (OSError, subprocess.SubprocessError):
                return None
        return self._cached("pages", path, run)

    def pdf_text(self, path):
        def run(p):
            try:
                return self._tool(["pdftotext", "-l", "6"], p, 60)
            except (OSError, subprocess.SubprocessError):
                return ""
        return self._cached("text", path, run) or ""

    def lane_print(self, path):
        """Meet Manager's printed (not scanned) lane sheets: {events: [...], sheets: N}; no events if it isn't one."""
        def run(p):
            try:
                txt = self._tool(["pdftotext", "-layout"], p, 120)
            except (OSError, subprocess.SubprocessError):
                return {"events": [], "sheets": 0, "heats": {}, "lanes": {}}
            sheets, heats, lanes = 0, {}, {}
            for page in txt.split("\f"):
                ev = re.search(r"(?m)^\s*Event (\d+) ", page)
                rows = re.findall(r"(?m)^\s*Lane (\d+)\s+Heat (\d+)", page)
                if ev and rows:
                    e = int(ev.group(1))
                    sheets += 1
                    heats[e] = max([heats.get(e, 0)] + [int(h) for _, h in rows])
                    lanes.setdefault(e, set()).update(int(ln) for ln, _ in rows)
            return {"events": sorted(heats), "sheets": sheets, "heats": heats,
                    "lanes": {e: sorted(v) for e, v in lanes.items()}}
        return self._cached("lanesprint", path, run) or {"events": [], "sheets": 0, "heats": {}, "lanes": {}}

    def session_report(self, path):
        """Meet Manager's Session Report: {sessions: [{n, name, day, events: [in swim order], heats: {e: n},
        rounds: {e: "P"|"F"|"S"}}]}; no sessions if the PDF isn't one. A gala with prelims and finals prints one for
        its prelims sessions first and one for each finals session once it is seeded; session_plan() joins them."""
        def run(p):
            try:
                txt = self._tool(["pdftotext", "-layout"], p, 60)
            except (OSError, subprocess.SubprocessError):
                return {"sessions": []}
            if not re.search(r"(?i)\bSession Report\b", txt):
                return {"sessions": []}
            out, cur = [], None
            for ln in txt.splitlines():
                m = re.match(r"\s*Session:\s*(\d{1,2})\s*(.*?)\s*$", ln)
                if m:
                    cur = {"n": int(m.group(1)), "name": m.group(2), "events": [], "heats": {}, "rounds": {}, "day": None}
                    out.append(cur)
                    continue
                m = re.match(r"\s*Day of Meet:\s*(\d+)", ln)
                if m and cur is not None:
                    cur["day"] = int(m.group(1))
                    continue
                # "Prelims  101 Women 14 & Over 50 Freestyle   58   8   05:00 PM"; a relay has a flag after its heats
                # ("5   1 u   07:38 PM"); a swim-off's event has an S ("306S").
                m = re.match(r"\s*([A-Za-z][A-Za-z -]*?)\s+(\d{1,4})S?\s+\S.*?\s{2,}(\d+)\s+(\d+)(?:\s+[a-z])?\s+\d{1,2}:\d\d\s*[AP]M", ln)
                if m and cur is not None:
                    e = int(m.group(2))
                    if e not in cur["events"]:
                        cur["events"].append(e)
                        cur["heats"][e] = int(m.group(4))
                        cur["rounds"][e] = round_of(m.group(1))
            return {"sessions": [s for s in out if s["events"]]}
        return self._cached("sessreport2", path, run) or {"sessions": []}

    def results_pdf_session(self, path):
        """The session of Meet Manager's printed Results ("Results - Session 1 - Friday"), or 0 if it isn't one."""
        m = re.search(r"Results\s*-\s*Session\s+(\d{1,2})\b", self.pdf_text(path) or "")
        return int(m.group(1)) if m and "Finals Time" in (self.pdf_text(path) or "") else 0

    def session_file(self):
        """The gala's session report: (session it is in, file), the newest anywhere, or (None, None)."""
        best = (None, None)
        for m in self.sessions():
            f = self.meet_files(m)["sessions"]
            if f and (best[1] is None or f[-1]["mtime"] > best[1]["mtime"]):
                best = (m, f[-1])
        return best

    def session_plan(self):
        """{session: [events in swim order]} from the session reports, or {} when there is none."""
        return {s["n"]: s["events"] for s in self._plan_details()}

    def _memo(self, key, fn, ttl=3.0):
        """fn(), kept for a few seconds (the checklist asks for the plan and rounds many times per page)."""
        now = time.time()
        hit = getattr(self, "_memos", {}).get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = fn()
        self.__dict__.setdefault("_memos", {})[key] = (now, val)
        return val

    def _plan_details(self):
        return self._memo("plan", self._plan_details_now)

    def _plan_details_now(self):
        """Every session in the gala's session reports. A gala with prelims and finals has more than one report (the
        prelims sessions', then each finals session's once it is seeded): each session is taken from the newest
        report that has it."""
        found = []
        for m in self.sessions():
            for f in self.meet_files(m)["sessions"]:
                found.append((f["mtime"], os.path.join(self.sdir(m, "meet"), f["name"])))
        best = {}
        for _, path in sorted(found):
            for s in self.session_report(path)["sessions"]:
                best[s["n"]] = s
        return [best[n] for n in sorted(best)]

    def pf_events(self):
        return self._memo("pf", self._pf_events_now)

    def _pf_events_now(self):
        """Events swum as prelims and a final: a Prelims row in a session report, or prelims seeding (E2P) in the
        entries export."""
        out = {e for s in self._plan_details() for e, r in s.get("rounds", {}).items() if r == "P"}
        out |= {e for e, v in self.meet_events().items() if v["round"] == "P"}   # the meet events export's
        for m in self.sessions():
            f = self.meet_files(m)["entries"]
            if f:
                out |= {e for e, v in self.hy3(os.path.join(self.sdir(m, "meet"), f[-1]["name"])).items()
                        if v.get("byRound", {}).get("P")}
        return out

    def round_in(self, n, e, pf=None):
        """The round of event e in session n: "P" its prelims, "F" the final of a prelims/finals event, "" a timed
        final. From the session report, else the session's Gen7 races ("... Prelims")."""
        pf = self.pf_events() if pf is None else pf
        if e not in pf:
            return ""
        r = next((s.get("rounds", {}).get(e) for s in self._plan_details() if s["n"] == n and e in s["events"]), None)
        if r is None:
            rs = {round_of(x["desc"]) for x in self.gen7_races(n) if x["event"] == e and x["desc"]}
            r = "P" if "P" in rs else "F" if "F" in rs else ""
        return "P" if r in ("P", "S") else "F" if r == "F" else ""

    def session_round(self, n):
        """The round of the session's prelims/finals events, for the scripts' --round ("P", "F" or None)."""
        pf = self.pf_events()
        rs = {self.round_in(n, e, pf) for e in set(self.session_plan().get(n, [])) | {r["event"] for r in self.gen7_races(n)}} - {""}
        return rs.pop() if len(rs) == 1 else None

    def plan_session(self, races):
        """The session the session report gives every event of these Gen7 races, or None. It wins over Gen7's own
        "Session:" line, which restarts at 1 when Gen7 is set up as a new meet for a later day. A prelims/finals event
        is in two sessions: the race's round ("... Prelims" / "... Finals") picks the one."""
        details = self._plan_details()
        pf = self.pf_events()
        found = set()
        for r in races:
            rr = round_of(r.get("desc", ""))
            cand = [x for x in details if r["event"] in x["events"]]
            if r["event"] in pf and rr:   # only a session with the race's round (none yet: Gen7's own session)
                cand = [x for x in cand if ({"S": "P"}.get(x.get("rounds", {}).get(r["event"], ""),
                                                           x.get("rounds", {}).get(r["event"], "")) or "F") == rr]
            if not cand:
                return None
            found |= {x["n"] for x in cand}
        return found.pop() if len(found) == 1 else None

    def refile_gen7(self):
        """Gen7 race PDFs in a session whose events the session report puts in another session are moved there
        (not ones moved into a session by hand)."""
        kept = self.state.get("keptGen7", [])
        for n in self.sessions():
            d = self.sdir(n, "gen7")
            for f in _ls(d):
                p = os.path.join(d, f["name"])
                if f["dir"] or not f["name"].lower().endswith(".pdf") or "S%d/%s" % (n, f["name"]) in kept:
                    continue
                races = self.gen7(p)["races"]
                m = self.plan_session(races) if races else None
                if not m or m == n:
                    continue
                g = self.sdir(m, "gen7")
                dest = os.path.join(g, f["name"])
                if os.path.exists(dest):
                    if _same_file(p, dest):
                        os.unlink(p)
                        continue
                    dest = os.path.join(g, _unique(g, f["name"]))
                shutil.move(p, dest)
                self.log("%s → S%d/gen7 (the session report has event %s in session %d)"
                         % (f["name"], m, ", ".join(str(e) for e in sorted({r["event"] for r in races})), m),
                         name=f["name"], to="S%d/gen7" % m, kind="gen7")

    def ensure_plan_sessions(self):
        """Every session in the session report has its folders (a new session appears on the checklist)."""
        have = set(self.sessions())
        for n in self.session_plan():
            if n not in have:
                self.sdir(n)
                self.log("Session %d created from the session report" % n, to="S%d" % n)

    def all_prints(self):
        """Every printed lane sheet PDF in any session: [(session, name, info)]. A print can cover several sessions."""
        out = []
        for n in self.sessions():
            for f in self.meet_files(n)["lanesprint"]:
                out.append((n, f["name"], self.lane_print(os.path.join(self.sdir(n, "meet"), f["name"]))))
        return out

    @staticmethod
    def by_hundreds(events):
        """True when events are numbered by session in hundreds (101-1xx session 1, 201-2xx session 2, ...)."""
        return len({e // 100 for e in events if e >= 100}) >= 2 and all(e >= 100 for e in events)

    def gen7(self, path):
        """The Gen7 races in a PDF: {session, races: [{race, event, heat, desc}]} (empty races: not a Gen7 PDF)."""
        def run(p):
            try:
                txt = self._tool(["pdftotext"], p, 60)
            except (OSError, subprocess.SubprocessError):
                txt = ""
            races = []
            # pdftotext may put "Event: 7", "Heat: 2" and "Race # 44" on lines of their own, so search the whole
            # text; the event title is the last line before "Event:". "timed": the race has a time on it (a race
            # with none is a false start or a technical problem, and is passed over).
            found = list(GEN7_RX.finditer(txt))
            for i, m in enumerate(found):
                before = [ln.strip() for ln in txt[:m.start()].splitlines() if ln.strip()]
                desc = before[-1] if before else ""
                seg = txt[m.end():found[i + 1].start() if i + 1 < len(found) else len(txt)]
                races.append({"event": int(m.group(1)), "heat": int(m.group(2)), "race": int(m.group(3)),
                              "desc": "" if GEN7_SESSION.search(desc) or "Event:" in desc else desc[:80],
                              "timed": bool(GEN7_TIME.search(seg))})
            s = GEN7_SESSION.search(txt)
            return {"session": int(s.group(1)) if s else None, "races": races}
        return self._cached("gen7", path, run) or {"session": None, "races": []}

    def hy3(self, path):
        """Events in a Meet Manager .hy3 (or the .hy3 in a .zip): {event: {heats, lanes, entries}}."""
        def run(p):
            data = b""
            try:
                if p.lower().endswith(".zip"):
                    import zipfile
                    with zipfile.ZipFile(p) as z:
                        names = [n for n in z.namelist() if n.lower().endswith(".hy3")]
                        names.sort(key=lambda n: (not os.path.basename(n).lower().startswith("hfile"), n))
                        if names:
                            data = z.read(names[0])
                else:
                    with open(p, "rb") as f:
                        data = f.read()
            except Exception:
                return {}
            ev, cur = {}, None
            for ln in data.decode("latin-1").replace("\r\n", "\n").split("\n"):
                # Relay teams (F1/F2) count like entries; a swim-off ("306S") is timed as extra prelims heats, so
                # it isn't an event of its own here.
                if ln.startswith(("E1", "F1")) and len(ln) >= 42:
                    cur = int(ln[38:42]) if ln[38:42].strip().isdigit() else None
                    if cur is not None:
                        e = ev.setdefault(cur, {"heats": 0, "lanes": set(), "entries": 0, "byRound": {}})
                        e["entries"] += 1
                elif ln.startswith(("E2", "F2")) and cur is not None and len(ln) >= 26:
                    h, l = ln[20:23].strip(), ln[23:26].strip()
                    r = ev[cur]["byRound"].setdefault(ln[2:3], {"heats": 0, "lanes": set()})
                    if h.isdigit() and int(h) > 0:
                        ev[cur]["heats"] = max(ev[cur]["heats"], int(h))
                        r["heats"] = max(r["heats"], int(h))
                    if l.isdigit() and int(l) > 0:
                        ev[cur]["lanes"].add(int(l))
                        r["lanes"].add(int(l))
            return {k: {"heats": v["heats"], "lanes": sorted(v["lanes"]), "entries": v["entries"],
                        "byRound": {r: {"heats": x["heats"], "lanes": sorted(x["lanes"])} for r, x in v["byRound"].items()
                                    if x["heats"]}} for k, v in ev.items()}
        return self._cached("hy3", path, run) or {}

    def ocr_info(self, path):
        def run(p):
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                return {"bad": True}
            if not isinstance(d, dict):
                return {"bad": True}
            txt = json.dumps(d)
            return {"back": d.get("backPage") if isinstance(d.get("backPage"), int) else None,
                    "review": bool(re.search(r'"(needsReview|unsure|uncertain)"\s*:\s*(true|\[[^\]])', txt))}
        return self._cached("ocr", path, run) or {}

    # ---------------------------------------------------------------- sessions
    def sessions(self):
        out = []
        for f in _ls(os.path.join(self.root, "sessions")):
            m = re.fullmatch(r"S(\d{1,2})", f["name"])
            if f["dir"] and m:
                out.append(int(m.group(1)))
        return sorted(out)

    def sdir(self, n, sub=None):
        d = os.path.join(self.root, "sessions", "S%d" % n)
        for k in SESSION_KEYS:
            os.makedirs(os.path.join(d, k), exist_ok=True)
        return os.path.join(d, sub) if sub else d

    def meet_files(self, n):
        """The session's Meet Manager files by kind: entries, results, final, codes, print."""
        out = {"entries": [], "results": [], "final": [], "codes": [], "lanesprint": [], "print": [], "sessions": [],
               "resultspdf": [], "events": []}
        for f in _ls(self.sdir(n, "meet")):
            if f["dir"]:
                continue
            out[self.meet_kind(os.path.join(self.sdir(n, "meet"), f["name"]))].append(f)
        for v in out.values():
            v.sort(key=lambda f: f["mtime"])
        return out

    def meet_wide(self, n, kind):
        """The newest file of a kind in session n's meet folder, else in any session's: (session, file) or
        (None, None). A meet-wide entries export can serve every session."""
        own = self.meet_files(n)[kind]
        if own and kind != "results":   # the empty results export: always the gala's newest, wherever it is
            return n, own[-1]
        best = (None, None)
        for m in self.sessions():
            f = self.meet_files(m)[kind] if m != n or kind == "results" else []
            if f and (best[1] is None or f[-1]["mtime"] > best[1]["mtime"]):
                best = (m, f[-1])
        return best

    def meet_path(self, n, kind):
        m, f = self.meet_wide(n, kind)
        return os.path.join(self.sdir(m, "meet"), f["name"]) if f else None

    def meet_kind(self, path):
        name = os.path.basename(path).lower()
        ext = os.path.splitext(name)[1]
        if ext in (".txt", ".csv"):
            return "codes"
        if ext == ".pdf":
            if self.session_report(path)["sessions"]:
                return "sessions"
            if self.results_pdf_session(path):
                return "resultspdf"
            return "lanesprint" if self.lane_print(path)["events"] else "print"
        # Meet Manager's meet events export ("Meet Events-<meet>.zip", its .ev3 or .hyv): each event's round type and
        # age groups. Before the entries check: it isn't an entries export.
        if ext in (".ev3", ".hyv") or "meet events" in name:
            return "events"
        if ext == ".zip":
            try:
                import zipfile
                with zipfile.ZipFile(path) as z:
                    inner = [x.lower() for x in z.namelist()]
                if any(x.endswith((".ev3", ".hyv")) for x in inner) and not any(x.endswith(".hy3") for x in inner):
                    return "events"
            except Exception:
                pass
        # A finals entries export ("Meet Entries-... finals", the final seeded) is an entries export, not the final
        # merge results export.
        if ("entr" in name or name.startswith("hfile")) and "result" not in name:
            return "entries"
        if "final" in name:
            return "final"
        if "result" in name:
            return "results"
        if ext == ".zip":
            try:
                import zipfile
                with zipfile.ZipFile(path) as z:
                    inner = " ".join(os.path.basename(n).lower() for n in z.namelist())
                if "result" in inner:
                    return "results"
            except Exception:
                pass
        return "entries"

    def entries(self, n):
        """Events expected in the session (from its newest entries export): {event: {heats, lanes, entries}}."""
        files = self.meet_files(n)["entries"]
        own = self.hy3(os.path.join(self.sdir(n, "meet"), files[-1]["name"])) if files else {}
        base = own
        if not base:   # an entries export for the whole meet, put in another session: the newest, as for the merge
            p = self.meet_path(n, "entries")
            base = self.hy3(p) if p else {}
        plan = self.session_plan()
        if base and plan:   # the session report says which events each session has, from one entries export
            # (a finals session with no session report yet: the events of its Gen7 races)
            evs = plan.get(n) or sorted({r["event"] for r in self.gen7_races(n)})
            out = {e: base[e] for e in evs if e in base}
            pf = self.pf_events()
            heats = next((s["heats"] for s in self._plan_details() if s["n"] == n), {})
            for e in list(out):
                if e in pf:   # a prelims/finals event: this session's round only (a final's seeding isn't in the
                    r = self.round_in(n, e, pf)   # entries export: its heats come from the session report)
                    x = out[e].get("byRound", {}).get(r) or {"heats": 0, "lanes": []}
                    out[e] = dict(out[e], heats=x["heats"] or heats.get(e, 0), lanes=x["lanes"] or out[e]["lanes"])
            return out
        if base and self.by_hundreds(base):
            mine = {e: v for e, v in base.items() if e // 100 == n}
            return mine if mine or not own else own
        return own

    def scan_kind(self, name):
        low = name.lower()
        if re.search(r"dq|disq", low):
            return "dq"
        if re.search(r"etd|programme|program", low):
            return "etd"
        return "lanes"

    # ---------------------------------------------------------------- sorting the inbox
    def classify(self, path):
        """(kind, folder, session or None, event or None) for a new file."""
        name = os.path.basename(path)
        low = name.lower()
        ext = os.path.splitext(low)[1]
        sess = _first(SESSION_RX.search(name))
        event = _first(EVENT_RX.search(name))
        if ext in MEET_EXT or ext in (".txt", ".csv"):
            return self.meet_kind(path), "meet", sess, None
        if ext == ".pdf":
            g = self.gen7(path)
            if g["races"]:
                return "gen7", "gen7", self.plan_session(g["races"]) or g["session"] or sess, g["races"][0]["event"]
            txt = self.pdf_text(path)
            if len(re.sub(r"\s+", "", txt)) > 300:      # a generated PDF (e.g. a Meet Manager print), not a scan
                return self.meet_kind(path), "meet", sess, event
            return self.scan_kind(name), "scans", sess, event
        return "unknown", None, sess, event

    def pick_session(self, kind, path, sess, event):
        have = self.sessions()
        if sess:
            return sess
        if kind == "entries":
            info = self.hy3(path)
            # A finals entries export (made once a prelims/finals gala's finalists and relays are confirmed and the
            # final seeded) goes to the session of the finals seeded in it.
            pf = self.pf_events() | {e for e, v in info.items() if v.get("byRound", {}).get("P")}
            seeded = {e for e, v in info.items() if e in pf and v.get("byRound", {}).get("F")}
            if seeded:
                fs = {m for m in have for e in seeded if self.round_in(m, e, pf) == "F"}
                if len(fs) == 1:
                    return fs.pop()
            evs = set(info)
            best = max(have, key=lambda n: len(evs & {r["event"] for r in self.gen7_races(n)}), default=None)
            if best and evs & {r["event"] for r in self.gen7_races(best)}:
                return best
            free = [n for n in have if not self.meet_files(n)["entries"]]
            return free[0] if free else (max(have) + 1 if have else 1)
        if kind == "resultspdf":   # the printed results say their session
            return self.results_pdf_session(path) or (max(have) if have else 1)
        if kind == "sessions":   # one per gala: where the earlier one is, else the first session
            there = [n for n in have if self.meet_files(n)["sessions"]]
            return there[0] if there else (min(have) if have else 1)
        if event is not None and kind in ("lanes", "dq", "etd"):
            for n, evs in self.session_plan().items():
                if event in evs:
                    return n
        if kind == "results":   # one per gala: next to the one there is, else the first session
            there = [n for n in have if self.meet_files(n)["results"]]
            return there[0] if there else (min(have) if have else 1)
        if kind in ("results", "final"):
            evs = set(self.hy3(path))
            known = lambda n: set(self.entries(n)) | {r["event"] for r in self.gen7_races(n)}  # noqa: E731
            best = max(have, key=lambda n: len(evs & known(n)), default=None)
            if best and evs & known(best):
                return best
            lacking = [n for n in have if self.meet_files(n)["entries"] and not self.meet_files(n)[kind]]
            return lacking[0] if lacking else (max(have) if have else 1)
        if kind == "lanesprint":
            evs = set(self.lane_print(path)["events"])
            known = lambda n: set(self.entries(n)) | {r["event"] for r in self.gen7_races(n)}  # noqa: E731
            best = max(have, key=lambda n: len(evs & known(n)), default=None)
            if best and evs & known(best):
                return best
            return max(have) if have else 1
        if event is not None:
            known = set()
            for n in have:
                f = self.meet_files(n)["entries"]
                if f:
                    known |= set(self.hy3(os.path.join(self.sdir(n, "meet"), f[-1]["name"])))
            if event >= 100 and known and self.by_hundreds(known):
                return event // 100
            for n in reversed(have):
                if event in self.entries(n) or event in {r["event"] for r in self.gen7_races(n)}:
                    return n
        return max(have) if have else 1

    def _scan(self, walk, inbox_real, found, linked, visited, detail=True):
        """Note the files under one part of the inbox: found[path] = (size, mtime); linked: files to copy, not move."""
        for dirpath, dirs, files in walk:
            real = os.path.realpath(dirpath)
            if real in visited:          # a link loop
                dirs[:] = []
                continue
            visited.add(real)
            if detail:
                self.step_detail = "looking in %s" % (os.path.relpath(dirpath, self.root) if real.startswith(
                    os.path.realpath(self.root) + os.sep) else dirpath)
            outside = not (real == inbox_real or real.startswith(inbox_real + os.sep))
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for n in files:
                if SKIP_NAME.search(n):
                    continue
                p = os.path.join(dirpath, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if outside or os.path.islink(p):
                    done = self.state.setdefault("copied", {}).get(os.path.realpath(p))
                    if done == [st.st_size, st.st_mtime]:
                        continue
                    linked.add(p)
                found[p] = (st.st_size, st.st_mtime)

    def sort_inbox(self):
        """Move every finished file in the inbox to its session. A file is finished once its size and time haven't
        changed for one look and it is a few seconds old.
        A folder in the inbox that is a symbolic link (e.g. to the folder the Gen7 computer saves into) is watched
        too, but its files are copied, not moved, so that folder is left as it is; each file is copied once (again
        only if it changes)."""
        now = time.time()
        found, linked = {}, set()
        inbox_real = os.path.realpath(self.inbox)
        visited = set()
        top, local, shares = self._inbox_split()
        self._scan([(self.inbox, [], top)], inbox_real, found, linked, visited)
        for d in local:
            self._scan(os.walk(d, followlinks=True), inbox_real, found, linked, visited)
        stalled = False
        for d in shares:
            # a share can go offline while it is being looked at: look in a thread of its own, wait at most 20s
            f2, l2, box = {}, set(), {}

            def look(d=d, f2=f2, l2=l2, box=box):
                try:
                    self._scan(os.walk(d, followlinks=True), inbox_real, f2, l2, set(visited), detail=False)
                    box["ok"] = True
                except Exception as e:
                    box["err"] = e
                with self.plock:
                    if self.probes.get(d, {}).get("pending") and box.get("late"):
                        self._probed(d, True, None)   # it answered in the end

            if not stalled:
                self.step_detail = "looking in inbox/%s" % os.path.basename(d)
            t = threading.Thread(target=look, daemon=True, name="look " + d)
            t.start()
            t.join(20)
            if t.is_alive():
                box["late"] = True
                stalled = True
                self.step_detail = "inbox/%s stopped answering" % os.path.basename(d)
                with self.plock:
                    self.probes.setdefault(d, {})
                    self._probed(d, False, "not answering", pending=True)
                continue
            found.update(f2)
            linked |= l2
        seen = {p: (sig, self.seen[p][1] if p in self.seen and self.seen[p][0] == sig else now)
                for p, sig in found.items()}
        ready = [p for p, (sig, since) in seen.items() if sig[0] > 0 and now - since >= SETTLE]
        self.seen = seen
        for p in sorted(ready, key=lambda p: found[p][1]):
            try:
                if p in linked:
                    self.file_one(p, copy=True)
                    with self.lock:
                        self.state["copied"][os.path.realpath(p)] = list(found[p])
                        self.save()
                    continue
                self.file_one(p)
            except Exception as e:  # never let one bad file stop the rest
                sys.stderr.write("inbox: %s: %s\n" % (p, e))
                try:
                    dest = os.path.join(self.root, "unsorted", _unique(os.path.join(self.root, "unsorted"),
                                                                       os.path.basename(p)))
                    if p in linked:
                        shutil.copy2(p, dest)
                        with self.lock:
                            self.state["copied"][os.path.realpath(p)] = list(found[p])
                    else:
                        shutil.move(p, dest)
                    self.log("Couldn't sort %s (%s): put in unsorted" % (os.path.basename(p), e),
                             name=os.path.basename(p), to="unsorted")
                except OSError:
                    pass

    def entry_events(self):
        """Every event in the meet's entries exports (all sessions); empty until an entries export is in."""
        out = set()
        for n in self.sessions():
            f = self.meet_files(n)["entries"]
            if f:
                out |= set(self.hy3(os.path.join(self.sdir(n, "meet"), f[-1]["name"])))
        return out

    def stray_gen7(self, path):
        """The events of a Gen7 PDF whose races are all for events not in the entries (a test or warm-up race,
        e.g. Gen7's own "Event 1 100 Meter"), or None if it belongs to the meet (or there are no entries yet)."""
        races = self.gen7(path)["races"]
        known = self.entry_events()
        evs = sorted({r["event"] for r in races})
        return evs if races and known and not set(evs) & known else None

    def ignore(self, path, evs, copy=False):
        d = os.path.join(self.root, "ignored")
        os.makedirs(d, exist_ok=True)
        name = os.path.basename(path)
        dest = os.path.join(d, name)
        if os.path.exists(dest) and _same_file(path, dest):
            if not copy:
                os.unlink(path)
            return "ignored"
        dest = os.path.join(d, _unique(d, name))
        (shutil.copy2 if copy else shutil.move)(path, dest)
        self.log("%s ignored: event %s isn't in the meet entries (a test race?). It's under Ignored on the Gala tab."
                 % (name, ", ".join(map(str, evs))), name=name, to="ignored", kind="gen7")
        return "ignored"

    def ignore_strays(self):
        """Gen7 races already filed for events not in the entries (e.g. filed before the entries came in) are moved to
        ignored/, unless someone moved them back into a session by hand."""
        kept = self.state.get("keptGen7", [])
        for n in self.sessions():
            d = self.sdir(n, "gen7")
            for f in _ls(d):
                p = os.path.join(d, f["name"])
                if f["dir"] or not f["name"].lower().endswith(".pdf") or "S%d/%s" % (n, f["name"]) in kept:
                    continue
                evs = self.stray_gen7(p)
                if evs:
                    self.ignore(p, evs)

    def file_one(self, path, force_session=None, force_folder=None, copy=False):
        name = os.path.basename(path)
        kind, folder, sess, event = self.classify(path)
        if kind == "gen7" and not force_session and not force_folder:
            evs = self.stray_gen7(path)
            if evs:
                return self.ignore(path, evs, copy)
        if force_folder:
            folder = force_folder
        if not folder:
            dest_dir = os.path.join(self.root, "unsorted")
            label = "unsorted (unknown type)"
        else:
            n = force_session or self.pick_session(kind, path, sess, event)
            dest_dir = self.sdir(n, folder)
            label = "S%d/%s" % (n, folder)
        dest = os.path.join(dest_dir, name)
        note = ""
        # The same file uploaded again under another name ("Event 204 Lane Sheets (2).pdf", a re-sent DQ batch) is set
        # aside in .replaced/ rather than filed as a new pack, which would be read and merged twice (#93).
        if folder and not os.path.exists(dest):
            try:
                size = os.path.getsize(path)
            except OSError:
                size = -1
            twin = next((f["name"] for f in _ls(dest_dir) if not f["dir"] and f["size"] == size
                         and _same_file(path, os.path.join(dest_dir, f["name"]))), None)
            if twin:
                old = os.path.join(dest_dir, ".replaced")
                os.makedirs(old, exist_ok=True)
                kept = os.path.join(old, _unique(old, "%s duplicate %s" % (time.strftime("%Y%m%d-%H%M%S"), name)))
                (shutil.copy2 if copy else shutil.move)(path, kept)
                self.log("%s is the same file as %s, already in %s: set aside in .replaced, not filed again"
                         % (name, twin, label), name=name, to=label, kind=kind)
                return label
        if os.path.exists(dest):
            if _same_file(path, dest):
                if not copy:
                    os.unlink(path)
                self.log("%s was already in %s" % (name, label), name=name, to=label, kind=kind)
                return label
            # A file with the same name is a rescan or a reprint: it replaces the old one, which is kept in
            # .replaced/. For a scan, the OCR of the old scan is set aside too, so its pages are read again.
            stamp = time.strftime("%Y%m%d-%H%M%S")
            old = os.path.join(dest_dir, ".replaced")
            os.makedirs(old, exist_ok=True)
            shutil.move(dest, os.path.join(old, "%s %s" % (stamp, name)))
            note = " (replaces the earlier copy, kept in .replaced"
            if folder == "scans" and name.lower().endswith(".pdf"):
                ocr = os.path.dirname(dest_dir) + os.sep + "ocr"
                stem = name[:-4] + "-"
                moved = 0
                for f in _ls(ocr):
                    if f["name"].startswith(stem) and f["name"].lower().endswith(".json"):
                        os.makedirs(os.path.join(ocr, ".replaced", stamp), exist_ok=True)
                        shutil.move(os.path.join(ocr, f["name"]), os.path.join(ocr, ".replaced", stamp, f["name"]))
                        moved += 1
                if moved:
                    note += "; its %d OCR files were set aside to be read again" % moved
            note += ")"
        if copy:
            shutil.copy2(path, dest)
        else:
            shutil.move(path, dest)
        # A new entries export replaces the session's earlier one(s): they are kept in meet/.replaced, and every
        # event is worked out again from the new one (its merge results are compared with the previous ones).
        if folder == "meet" and self.meet_kind(dest) == "entries":
            old_dir = os.path.join(dest_dir, ".replaced")
            backed = []
            for f in _ls(dest_dir):
                p = os.path.join(dest_dir, f["name"])
                if f["dir"] or p == dest or self.meet_kind(p) != "entries":
                    continue
                os.makedirs(old_dir, exist_ok=True)
                shutil.move(p, os.path.join(old_dir, "%s %s" % (time.strftime("%Y%m%d-%H%M%S"), f["name"])))
                backed.append(f["name"])
            if backed:
                note += " (replaces the entries export %s, kept in meet/.replaced)" % ", ".join(backed)
        if folder == "meet" and self.meet_kind(dest) == "sessions":   # one per gala: the earlier ones are kept aside
            backed = []
            for m in self.sessions():
                d = self.sdir(m, "meet")
                for f in self.meet_files(m)["sessions"]:
                    p = os.path.join(d, f["name"])
                    if p == dest:
                        continue
                    os.makedirs(os.path.join(d, ".replaced"), exist_ok=True)
                    shutil.move(p, os.path.join(d, ".replaced", "%s %s" % (time.strftime("%Y%m%d-%H%M%S"), f["name"])))
                    backed.append(f["name"])
            if backed:
                note += " (replaces the session report %s, kept in meet/.replaced)" % ", ".join(backed)
        self.log("%s → %s%s" % (name, label, note + (" (copied)" if copy else "")), name=name, to=label, kind=kind)
        return label

    def move(self, rel, session, folder):
        """Move a file from unsorted/ (or anywhere under sessions/) to S<session>/<folder>."""
        src = gala_path(self.root, rel)
        if not src or folder not in SESSION_KEYS:
            raise ValueError("no such file, or unknown folder")
        dest_dir = self.sdir(int(session), folder)
        dest = os.path.join(dest_dir, _unique(dest_dir, os.path.basename(src)))
        shutil.move(src, dest)
        if folder == "gen7":
            with self.lock:
                kept = self.state.setdefault("keptGen7", [])
                kept.append("S%d/%s" % (int(session), os.path.basename(dest)))
                self.save()
        self.log("%s → S%d/%s (by hand)" % (os.path.basename(src), int(session), folder),
                 name=os.path.basename(dest), to="S%d/%s" % (int(session), folder))

    # ---------------------------------------------------------------- what each session has
    def gen7_races(self, n):
        out = []
        d = self.sdir(n, "gen7")
        for f in _ls(d):
            if not f["dir"] and f["name"].lower().endswith(".pdf"):
                for r in self.gen7(os.path.join(d, f["name"]))["races"]:
                    out.append(dict(r, file=f["name"], mtime=f["mtime"]))
        return out

    # ---- scans split into single pages: scans/pages/<pack>/<pack> - Lane 7.pdf (or - p07.pdf until Claude has read
    # the page). The packs stay the working copy (Claude, the OCR names, the audit report); the pages are for people.
    def pages_dir(self, n, stem):
        return os.path.join(self.sdir(n, "scans"), "pages", stem)

    def _page_names(self, n, stem, count):
        """The file name for each page of a pack: the lane from Claude's transcription when it has one."""
        lanes = {}
        if self.scan_kind(stem + ".pdf") == "lanes":
            for o in _ls(self.sdir(n, "ocr")):
                nm = o["name"]
                if not nm.startswith(stem + "-"):
                    continue
                mp, ml = OCR_PAGE.search(nm), OCR_LANE.search(nm)
                if mp and ml and not OCR_SLIP.search(nm):
                    lanes.setdefault(int(ml.group(2)), set()).add(int(mp.group(1)))
        by_page = {}
        for lane, ps in lanes.items():
            for p in ps:
                by_page[p] = "Lane %d" % lane if len(ps) == 1 else "Lane %d p%02d" % (lane, p)
        return {p: "%s - %s.pdf" % (stem, by_page.get(p) or "p%02d" % p) for p in range(1, count + 1)}

    def _manifest(self, n, stem):
        try:
            with open(os.path.join(self.pages_dir(n, stem), ".manifest.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def split_scan(self, n, name, who=None):
        """Split one pack into single pages (again: the old pages are replaced)."""
        src = os.path.join(self.sdir(n, "scans"), name)
        stem = name[:-4]
        if not (name.lower().endswith(".pdf") and os.path.isfile(src)):
            raise ValueError("no such scan: %s" % name)
        tool = shutil.which("pdfseparate")
        if not tool:
            raise ValueError("pdfseparate isn't installed (install poppler-utils)")
        st = os.stat(src)
        count = self.pdf_pages(src) or 0
        d = self.pages_dir(n, stem)
        tmp = d + ".new"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        r = subprocess.run([tool, src, os.path.join(tmp, ".page-%d.pdf")], capture_output=True, text=True, timeout=300)
        made = sorted(int(m.group(1)) for m in (re.fullmatch(r"\.page-(\d+)\.pdf", f) for f in os.listdir(tmp)) if m)
        if r.returncode != 0 or not made:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ValueError("couldn't split %s: %s" % (name, (r.stderr or "no pages").strip()[:200]))
        count = max(count, made[-1])
        names = self._page_names(n, stem, count)
        for p in made:
            os.replace(os.path.join(tmp, ".page-%d.pdf" % p), os.path.join(tmp, names[p]))
        with open(os.path.join(tmp, ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"sig": [st.st_mtime, st.st_size], "pages": {str(p): names[p] for p in made}}, f)
        shutil.rmtree(d, ignore_errors=True)
        os.replace(tmp, d)
        with self.lock:
            self.state.setdefault("splitSeen", {})[src] = [st.st_mtime, st.st_size]
            self.save()
        self.rlog("Split S%d/scans/%s into %d page%s" % (n, name, len(made), "" if len(made) == 1 else "s"))
        if who:
            self.log("%s split into %d pages by %s" % (name, len(made), who), name=name)
        return len(made)

    def split_session(self, n, who):
        """The Scans folder's "Split into pages" button: every pack in the session, in a thread."""
        names = [f["name"] for f in _ls(self.sdir(n, "scans")) if not f["dir"] and f["name"].lower().endswith(".pdf")]
        if not names:
            raise ValueError("no scans in session %d" % n)

        def go():
            done = 0
            for nm in names:
                try:
                    self.split_scan(n, nm)
                    done += 1
                except Exception as e:
                    self.rlog("Couldn't split S%d/scans/%s: %s" % (n, nm, e), bad=True)
            self.log("Session %d: %d of %d scans split into pages by %s" % (n, done, len(names), who))

        threading.Thread(target=go, daemon=True, name="split S%d" % n).start()
        return len(names)

    def split_new(self):
        """In the loop: split scans that arrive (or are rescanned) into pages; keep the page names up to date as Claude
        reads the pages; remove pages of packs that are gone. Packs there before this existed wait for the button."""
        with self.lock:
            seen = self.state.setdefault("splitSeen", {})
            first = not self.state.get("splitInit")
        for n in self.sessions():
            d = self.sdir(n, "scans")
            packs = {f["name"]: f for f in _ls(d) if not f["dir"] and f["name"].lower().endswith(".pdf")}
            for name, f in packs.items():
                src = os.path.join(d, name)
                sig = [f["mtime"], f["size"]]
                if first:
                    seen.setdefault(src, sig)
                    continue
                if seen.get(src) != sig and time.time() - f["mtime"] > 5:
                    try:
                        self.split_scan(n, name)
                    except Exception as e:
                        seen[src] = sig   # don't try again and again
                        self.rlog("Couldn't split S%d/scans/%s: %s" % (n, name, e), bad=True)
                    continue
                man = self._manifest(n, name[:-4])
                if man:   # rename pages Claude has read since
                    want = self._page_names(n, name[:-4], max(int(p) for p in man["pages"]) if man["pages"] else 0)
                    pd = self.pages_dir(n, name[:-4])
                    changed = False
                    for p, old in list(man["pages"].items()):
                        new = want.get(int(p))
                        if new and new != old and os.path.exists(os.path.join(pd, old)) \
                                and not os.path.exists(os.path.join(pd, new)):
                            os.replace(os.path.join(pd, old), os.path.join(pd, new))
                            man["pages"][p] = new
                            changed = True
                    if changed:
                        with open(os.path.join(pd, ".manifest.json"), "w", encoding="utf-8") as fh:
                            json.dump(man, fh)
            pdir = os.path.join(d, "pages")
            for f in _ls(pdir):
                if f["dir"] and f["name"] + ".pdf" not in packs and not f["name"].endswith(".new"):
                    shutil.rmtree(os.path.join(pdir, f["name"]), ignore_errors=True)
        if first:
            with self.lock:
                self.state["splitInit"] = time.time()
                self.save()

    def page_image(self, rel, page):
        """A page of a scan as a JPEG (for the quick fixes), drawn once with pdftoppm and kept in data/.portal-pages/."""
        src = gala_path(self.root, rel)
        if not src or not src.lower().endswith(".pdf"):
            raise ValueError("no such scan")
        st = os.stat(src)
        key = hashlib.sha1(("%s|%s|%s|%d" % (src, st.st_mtime, st.st_size, page)).encode()).hexdigest()[:20]
        cdir = os.path.join(self.root, ".portal-pages")
        out = os.path.join(cdir, key + ".jpg")
        if not os.path.exists(out):
            os.makedirs(cdir, exist_ok=True)
            r = subprocess.run(["pdftoppm", "-jpeg", "-jpegopt", "quality=75", "-r", "110", "-f", str(page),
                                "-l", str(page), "-singlefile", src, os.path.join(cdir, key + ".tmp")],
                               capture_output=True, text=True, timeout=120)
            if r.returncode != 0 or not os.path.exists(os.path.join(cdir, key + ".tmp.jpg")):
                raise ValueError("couldn't draw page %d: %s" % (page, (r.stderr or "").strip()[:200]))
            os.replace(os.path.join(cdir, key + ".tmp.jpg"), out)
        return out

    def scans(self, n):
        d, ocr = self.sdir(n, "scans"), self.sdir(n, "ocr")
        ocr_files = [f["name"] for f in _ls(ocr) if f["name"].lower().endswith(".json")]
        out = []
        for f in _ls(d):
            if f["dir"] or not f["name"].lower().endswith(".pdf"):
                continue
            stem = f["name"][:-4]
            pages = self.pdf_pages(os.path.join(d, f["name"]))
            done, review, bad, files, events = set(), 0, 0, 0, set()
            for o in ocr_files:
                if not o.startswith(stem + "-"):
                    continue
                m = OCR_PAGE.search(o)
                if not m:
                    continue
                files += 1
                done.add(int(m.group(1)))
                me = OCR_LANE.search(o) or OCR_SLIP.search(o)
                if me:
                    events.add(int(me.group(1)))
                info = self.ocr_info(os.path.join(ocr, o))
                bad += 1 if info.get("bad") else 0
                review += 1 if info.get("review") else 0
                if info.get("back"):
                    done.add(info["back"])
            ev = _first(EVENT_RX.search(stem))
            missing = [p for p in range(1, (pages or 0) + 1) if p not in done]
            out.append({"name": f["name"], "kind": self.scan_kind(f["name"]), "event": ev,
                        "events": sorted(events), "pages": pages, "mtime": f["mtime"], "size": f["size"],
                        "done": len([p for p in done if not pages or p <= pages]), "files": files, "review": review,
                        "bad": bad, "missing": missing[:40], "missingCount": len(missing),
                        "split": [[int(p), nm] for p, nm in sorted(((int(p), nm) for p, nm in
                                  ((self._manifest(n, stem) or {}).get("pages") or {}).items()))]})
        return out

    def session(self, n):
        meet = self.meet_files(n)
        expected = self.entries(n)
        races = self.gen7_races(n)
        scans = self.scans(n)
        ocr = [f["name"] for f in _ls(self.sdir(n, "ocr"))]
        reports = [f for f in _ls(self.sdir(n, "reports")) if not f["dir"]]
        lanes_done, slips_done = {}, {}
        for o in ocr:
            m = OCR_LANE.search(o)
            if m:
                lanes_done.setdefault(int(m.group(1)), set()).add(int(m.group(2)))
            m = OCR_SLIP.search(o)
            if m:
                slips_done.setdefault(int(m.group(1)), []).append(o)
        gen7_by_event, desc, timed = {}, {}, {}
        for r in races:
            gen7_by_event.setdefault(r["event"], {}).setdefault(r["heat"], r)
            if r.get("timed", True):   # two or more races with times for one heat: the lane sheets decide
                timed.setdefault(r["event"], {}).setdefault(r["heat"], set()).add(r["race"])
            if r["desc"]:
                desc.setdefault(r["event"], r["desc"])
        hand = self.fixes(n)
        # Which Gen7 race each heat is, by race number, where Gen7's own heat label may be wrong (an operator's heat
        # count that jumped): a race chosen in the portal ({"E-H": {"race": N}}), else the ETD programme's number.
        by_race = {r["race"]: r for r in races}
        race_for = {}
        for o in ocr:
            if re.search(r"-p\d{3}\.json$", o) and not OCR_LANE.search(o) and not OCR_SLIP.search(o):
                pg = self._cached("etdpage", os.path.join(self.sdir(n, "ocr"), o), _read_json) or {}
                for h_ in pg.get("heats") or [] if isinstance(pg, dict) else []:
                    try:
                        if h_.get("raceNumber"):
                            race_for.setdefault((int(h_["eventNumber"]), int(h_["heat"])), int(h_["raceNumber"]))
                    except (TypeError, ValueError, AttributeError):
                        pass
        for k_, f_ in hand.items():
            m_ = re.fullmatch(r"(\d+)-(\d+)", k_)
            if m_ and str((f_ or {}).get("race") or "").isdigit():
                race_for[(int(m_.group(1)), int(m_.group(2)))] = int(f_["race"])
        printed, prints, print_heats, print_lanes = {}, [], {}, {}
        mine = set(expected) | {r["event"] for r in races}
        for m, name, info in self.all_prints():
            evs = [e for e in info["events"] if e in mine] if mine else info["events"]
            if m != n and not evs:
                continue
            path = "sessions/S%d/meet/%s" % (m, name)
            prints.append({"name": name, "path": path, "events": evs or info["events"], "sheets": info["sheets"]})
            for e in info["events"]:
                printed.setdefault(e, []).append(path)
                print_heats[e] = max(print_heats.get(e, 0), info["heats"].get(e, 0))
                print_lanes.setdefault(e, set()).update(info["lanes"].get(e, []))
        packs = {}
        for s in scans:
            if s["kind"] == "lanes":
                for e in ([s["event"]] if s["event"] is not None else s["events"]):
                    packs.setdefault(e, []).append(s)
        asked = self.state["asked"]
        events = []
        order = {e: i for i, e in enumerate(self.session_plan().get(n, []))}   # the session report's swim order
        plan_heats = next((x["heats"] for x in self._plan_details() if x["n"] == n), {})
        pf = self.pf_events()
        for e in sorted(set(expected) | set(gen7_by_event) | set(packs) | set(lanes_done),
                        key=lambda e: (order.get(e, len(order)), e)):
            x = expected.get(e, {})
            heats = x.get("heats") or print_heats.get(e) or plan_heats.get(e) or max(gen7_by_event.get(e, {0: 0}))
            rnd = self.round_in(n, e, pf)
            have = sorted(gen7_by_event.get(e, {}))
            pk = packs.get(e, [])
            report = next((f for f in reports if f["name"].lower().endswith(".html")
                           and re.search(r"(?i)\bevent\s*0*%d\b" % e, f["name"])), None)
            inputs = [(p["name"], p["mtime"]) for p in pk] + [(r["file"], r["mtime"]) for r in races if r["event"] == e]
            # The merge results need the session's entries export (only that, from gala-ocr 1.6.10);
            # when they arrive after the event was done, the event is asked again (they are part of its inputs).
            seeded = (x.get("heats") or 0) > 0
            merge_inputs = []
            for kind_ in ("entries", "results"):   # a pre-gala entries export works too; the empty results export is per gala
                f_ = self.meet_wide(n, kind_)[1]
                if f_:
                    merge_inputs.append((f_["name"], f_["mtime"]))
            can_merge = bool(self.meet_wide(n, "entries")[1])   # the entries export is enough (merge_results 1.6.10+)
            if can_merge:
                inputs = inputs + merge_inputs
            ev_rx = re.compile(r"(?i)\bevent\s*0*%d\b" % e)
            merge_f = max((f for f in reports if f["name"].lower().endswith(".hy3") and ev_rx.search(f["name"])),
                          key=lambda f: f["mtime"], default=None)   # the newest: each one is named with its time
            merge_file = merge_f["name"] if merge_f else None
            qf_file = next((f for f in reports if f["name"].lower().endswith(".json") and "quick" in f["name"].lower()
                            and ev_rx.search(f["name"])), None)
            fixes, fixes_settled = None, 0
            if qf_file:
                fixes = self._cached("qf", os.path.join(self.sdir(n, "reports"), qf_file["name"]), _read_fixes)
                tf = os.path.join(self.sdir(n, "reports"), "Event %02d times.json" % e)
                tmap = self._cached("times", tf, _read_times) if os.path.exists(tf) else None
                # Only what is flagged now: a check the re-check or a regenerate settled (or that is no longer a Quick
                # OCR fix) leaves the list, ticked or not. The history is still kept in state.json.
                hist = self.qf_history(n, e, fixes or [])
                fixes_settled = sum(1 for f in hist if f.get("cleared"))
                fixes = [dict(f, row=self.sheet_row(n, e, f["heat"], f["lane"], ocr),
                              times=(tmap or {}).get("%s.%s" % (f["heat"], f["lane"])) or f.get("times"))
                         for f in hist if not f.get("cleared")]
                # Times for every swim (TP, PB...) come from a check run by the portal: run one if there are none yet.
                if tmap is None and fixes and (n, e) not in self.rechecks and self.plugin_script("audit_report.py") \
                        and lanes_done.get(e):
                    try:
                        self.recheck(n, e, "portal")
                    except ValueError:
                        pass
            ns = self.state.get("notSwum", {}).get("S%d:e%d" % (n, e)) or {}
            not_swum = [h for h in ns.get("heats", []) if h not in have]
            hand_t = self.state["ticks"].get("S%d:e%d:handtimes" % (n, e))   # timed by hand only: no Gen7 race needed
            for k_, f_ in hand.items():   # a heat swum in another event's heat ("timedIn"): that heat's race counts
                m_ = re.fullmatch(r"%d-(\d+)-\d+" % e, k_)
                t_ = re.fullmatch(r"(\d+)-(\d+)", str((f_ or {}).get("timedIn") or ""))
                if m_ and t_ and int(t_.group(2)) in gen7_by_event.get(int(t_.group(1)), {}):
                    gen7_by_event.setdefault(e, {}).setdefault(int(m_.group(1)), gen7_by_event[int(t_.group(1))][int(t_.group(2))])
            relabelled = {}
            for (e_, h_), rn_ in race_for.items():   # a heat whose race Gen7 labelled as another heat
                r_ = by_race.get(rn_)
                if e_ == e and r_ and r_["event"] == e and r_["heat"] != h_ and h_ not in gen7_by_event.get(e, {}):
                    gen7_by_event.setdefault(e, {})[h_] = r_
                    relabelled[str(h_)] = {"race": rn_, "gen7Heat": r_["heat"]}
            have = sorted(gen7_by_event.get(e, {}))
            if hand_t:
                not_swum = sorted(set(not_swum) | {h for h in range(1, heats + 1) if h not in have})
                inputs = inputs + [("hand times only", hand_t.get("at", 0))]
            if not_swum:   # confirmed on the checklist: part of what the event is audited from
                inputs = inputs + [("not swum %s" % ",".join(map(str, not_swum)), ns.get("at", 0))]
            sig = hashlib.sha1(json.dumps(sorted(inputs)).encode()).hexdigest()[:12]
            newest = max([t for _, t in inputs] or [0])
            ready = bool(pk)   # Claude can read the pack as soon as it is in; the rest waits for the portal
            read = bool(pk) and all(p["pages"] and p["done"] >= p["pages"] and not p["bad"] for p in pk)
            pack_sig = hashlib.sha1(json.dumps(sorted([p["name"], p["mtime"]] for p in pk)).encode()).hexdigest()[:12]
            a = asked.get("S%d:e%d" % (n, e))
            job = self.jobs.get("S%d:e%d:run" % (n, e)) or {}
            if job.get("state") == "running":
                status = "computing"
            elif pk and not read:   # the pack (or a rescan of it) still being read
                status = "asked" if a and a.get("sig") == pack_sig else "ready"
            elif report and report["mtime"] >= newest:
                status = "audited"
            elif report:
                status = "changed"
            elif read:
                status = "transcribed"
            else:
                status = "waiting"
            confirm = self.confirmations(n, e, fixes or []) if read else None
            if confirm and not confirm["complete"] and status in ("audited", "changed", "transcribed"):
                status = "confirm"
            events.append({"event": e, "desc": desc.get(e, ""), "heats": heats, "gen7": have,
                           "round": rnd, "roundLabel": ROUND_WORD.get(rnd, ""),
                           "gen7Missing": [h for h in range(1, heats + 1) if h not in have and h not in not_swum],
                           "notSwum": [] if hand_t else not_swum, "notSwumBy": ns.get("by") if not_swum and not hand_t else None,
                           "handTimes": bool(hand_t),
                           "relabelled": relabelled,
                           "multiRaces": {str(h): sorted(v) for h, v in sorted(timed.get(e, {}).items()) if len(v) > 1},
                           "expected": bool(x), "lanes": len(x.get("lanes", [])) or len(print_lanes.get(e, ())) or None,
                           "packs": [p["name"] for p in pk], "printed": printed.get(e, []), "ocrLanes": len(lanes_done.get(e, ())),
                           "report": report["name"] if report else None, "ready": ready, "sig": sig,
                           "status": status, "asked": a, "read": read, "packSig": pack_sig, "run": job or None,
                           "computed": self.state.get("computed", {}).get("S%d:e%d:run" % (n, e)), "merge": merge_file, "mergeAt": merge_f["mtime"] if merge_f else None,
                           "canMerge": can_merge,
                           "seeded": seeded, "fixes": fixes, "fixesSettled": fixes_settled, "confirm": confirm, "recheck": self.rechecks.get((n, e)), "dqSlips": len(slips_done.get(e, [])),
                           "fixesFile": qf_file["name"][:-5] + ".html" if qf_file else None,
                           "handFixes": {k.split("-", 1)[1].replace("-", "."): v for k, v in hand.items()
                                         if k.startswith("%d-" % e) and k.count("-") == 2},
                           "racePicks": {k.split("-")[1]: v.get("race") for k, v in hand.items()
                                         if k.startswith("%d-" % e) and k.count("-") == 1}})
        merged = [f["name"] for f in sorted(reports, key=lambda f: f["mtime"])
                  if f["name"].lower().endswith(".hy3") and not re.search(r"(?i)\bevent\b", f["name"])]
        finals = [f["name"] for f in reports if f["name"].lower().endswith(".html") and "final" in f["name"].lower()]
        sess_report = next((f["name"] for f in reports if f["name"].lower().endswith(".html")
                            and re.search(r"(?i)session", f["name"]) and "final" not in f["name"].lower()), None)
        tm, tf = self.meet_wide(n, "results")
        em, ef = self.meet_wide(n, "entries")
        return {"n": n, "meet": {k: [f["name"] for f in v] for k, v in meet.items()}, "lanePrints": prints,
                "template": "sessions/S%d/meet/%s" % (tm, tf["name"]) if tf else None,
                "templateName": tf["name"] if tf else None, "templateSession": tm,
                "entriesFile": "sessions/S%d/meet/%s" % (em, ef["name"]) if ef else None,
                "entriesName": ef["name"] if ef else None, "entriesSession": em,
                "sessionsFile": ("sessions/S%d/meet/%s" % (self.session_file()[0], self.session_file()[1]["name"])) if self.session_file()[1] else None,
                "sessionsName": self.session_file()[1]["name"] if self.session_file()[1] else None,
                "sessionsSession": self.session_file()[0],
                "sessionName": next((x["name"] for x in self._plan_details() if x["n"] == n), ""),
                "jobs": {k: self.jobs.get("S%d:%s" % (n, k)) for k in ("merge", "final", "etd") if self.jobs.get("S%d:%s" % (n, k))},
                "expected": {"events": len(expected), "heats": sum(e["heats"] for e in events if e["expected"])},
                "races": len(races), "scans": scans, "events": events, "merged": merged, "finalReports": finals,
                "sessionReport": sess_report, "dqCodes": "dq-codes.json" in ocr,
                "folders": {k: _ls(self.sdir(n, k)) if k != "ocr" else
                            sorted(_ls(self.sdir(n, k)), key=lambda f: -f["mtime"])[:12] for k in SESSION_KEYS},
                "ocrCount": len(ocr), "handFixCount": len(hand),
                "round": self.session_round(n), "ageGroups": self.age_groups(), "prelimsFinals": bool(pf),
                "meetEventsFile": os.path.relpath(self.meet_events_file(), self.root) if self.meet_events_file() else None,
                "meetEventsCount": len(self.meet_events()),
                "eventGroups": {str(e): self.event_groups(e) for e in self.meet_events()}}

    def reading_view(self):
        r = self.reading
        return {"active": r["active"], "started": r["started"], "finished": r["finished"], "done": r["done"],
                "total": r["total"], "lines": r["lines"][-200:]}

    def overview(self):
        inbox_in_root = os.path.realpath(self.inbox).startswith(os.path.realpath(self.root) + os.sep)
        if not self._warm:
            # still reading the data folder: answer straight away with the reading log, not after every PDF
            return {"root": self.root, "inbox": self.inbox, "warming": True, "reading": self.reading_view(),
                    "auto": self.state.get("auto"), "log": self.state["log"][-40:][::-1], "waiting": [],
                    "tools": {t: bool(shutil.which(t)) for t in ("pdfinfo", "pdftoppm", "pdftotext")}}
        self.ov_since = self.ov_since or time.time()
        try:
            return self._overview(inbox_in_root)
        finally:
            self.ov_since = None

    def _overview(self, inbox_in_root):
        totals = self._totals or (None, None)
        with self.lock:
            return {"reading": self.reading_view(),
                    "root": self.root, "inbox": self.inbox, "inboxRel": os.path.relpath(self.inbox, self.root)
                    if inbox_in_root else None, "auto": self.state["auto"],
                    "log": self.state["log"][-40:][::-1],
                    "waiting": [os.path.relpath(p, self.inbox) for p in self.seen],
                    "unsorted": _ls(os.path.join(self.root, "unsorted")),
                    "ignored": _ls(os.path.join(self.root, "ignored")),
                    "sessions": [self.session(n) for n in self.sessions()],
                    "ticks": self.state["ticks"],
                    "tools": {t: bool(shutil.which(t)) for t in ("pdfinfo", "pdftoppm", "pdftotext")},
                    "summary": totals[0], "archives": totals[1]}

    # ---------------------------------------------------------------- asking Claude
    def P(self, n, sub, name=""):
        return "data/sessions/S%d/%s%s" % (n, sub, ("/" + name) if name else "")

    FINA_CODES = "plugins/gala-ocr/skills/gala-audit/data/dqcodesFINA.txt"

    def question(self, key, n):
        """(title, body) for a piece of work, or None if it doesn't apply (yet). Every audit_report, merge_results
        and final_audit command uses the standard DQ code list, the full FINA list in the plugin (raymond, #70: one
        list for every gala; a .txt in meet/ is no longer used)."""
        q = self._question(key, n)
        if not q:
            return q
        q = (q[0], q[1].replace("{STAMPNOTE}", STAMP_NOTE))
        q = (q[0], re.sub(r"(`audit_report\.py [^`]*--events (\d+) [^`]*)`",
                          lambda m: '%s --times "data/sessions/S%d/reports/Event %02d times.json"`'
                          % (m.group(1), n, int(m.group(2))), q[1]))
        if os.path.exists(self.fixes_file(n)) and self.fixes(n):
            fx = "data/sessions/S%d/fixes.json" % n
            body = re.sub(r"(`(?:merge_results|audit_report)\.py [^`]*)`", lambda m: '%s --fixes "%s"`' % (m.group(1), fx), q[1])
            q = (q[0], body + ("\n\nFixes made in the portal: `%s` (%d swims). It is passed to merge_results.py and "
                               "audit_report.py as `--fixes` (plugin 1.6.3+): result fixes, watches accepted or captured "
                               "by hand, swimmers chosen for written-in names. Don't edit it." % (fx, len(self.fixes(n)))))
        body = q[1]
        note = ("\n\nDQ codes: the standard list, the full FINA list in the plugin, `%s` (the gala-audit skill's "
                "`data/` folder; the scripts use it by default)." % self.FINA_CODES)
        if re.search(r"(?i)\bDQ\b", body):
            body += note
        return q[0], body

    def _question(self, key, n):
        s = self.session(n)
        ocr, gen7, scans, rep = self.P(n, "ocr"), self.P(n, "gen7"), self.P(n, "scans"), self.P(n, "reports")
        kind = key.split(":")[1]
        if kind.startswith("e") and kind[1:].isdigit():
            e = int(kind[1:])
            ev = next((x for x in s["events"] if x["event"] == e), None)
            if not ev:
                return None
            packs = ", ".join("`%s`" % self.P(n, "scans", p) for p in ev["packs"]) or "(no lane sheet pack yet)"
            redo = bool(ev["report"]) or bool(ev["asked"] and ev["asked"].get("sig") != ev["packSig"])
            title = "Session %d · Event %d%s%s: %s" % (n, e, (" " + ev["roundLabel"]) if ev.get("roundLabel") else "",
                                                       (" " + ev["desc"]) if ev["desc"] else "",
                                                     "rescanned, read it again" if redo else "transcribe the lane sheets")
            if ev["printed"]:
                orig = ("Take the printed fields (names, ages, teams, seed times) from Meet Manager's printed lane sheets "
                        "%s with the skill's `original_sheets.py` (pass the PDF and the event)."
                        % ", ".join("`data/%s`" % f for f in ev["printed"]))
            else:
                orig = ("There are no printed lane sheets for this event yet, so read the printed fields from the scan "
                        "(and say so in your answer).")
            missing = ""
            if ev.get("round"):   # a prelims/finals gala (gala-ocr 1.7.0+)
                missing += ("\n\nThis session swims event %d's **%s**: give every file `\"round\": \"%s\"` (from the "
                            "printed title). A swim-off pack (event %dS, \"Swim-off\") is part of the prelims: its files "
                            "are named `-event%dS-lane…` with `\"round\": \"S\"` and its heats from 1."
                            % (e, "prelims" if ev["round"] == "P" else "final", ev["round"], e, e))
                if ev["round"] == "F":
                    missing += (" The final is swum as one heat per age group (and a multiclass heat for impaired swimmers); "
                                "the seed times printed are the prelim times.")
            if ev.get("notSwum"):
                missing += ("\n\nHeat%s %s %s **not swum** (confirmed on the checklist by %s): there is no Gen7 race "
                            "for %s. Don't treat %s as missing; if the lane sheets have swims in %s, say so."
                            % ("s" if len(ev["notSwum"]) > 1 else "", ", ".join(map(str, ev["notSwum"])),
                               "were" if len(ev["notSwum"]) > 1 else "was", ev.get("notSwumBy") or "an official",
                               "them" if len(ev["notSwum"]) > 1 else "it", "them" if len(ev["notSwum"]) > 1 else "it",
                               "them" if len(ev["notSwum"]) > 1 else "it"))
            body = (("Event %d's lane sheets are in: %s.%s\n\n"
                     "1. **Transcribe** them with the **gala-ocr** skill into `%s/` (skip pages already done%s). %s\n"
                     "2. **Answer** briefly: the pages read, and anything you couldn't read or are unsure of (which sheet "
                     "and page), sheets not signed, names written in.\n\n"
                     "**That's all.** Don't run merge_results.py or audit_report.py: as soon as every page is "
                     "transcribed (and the Gen7 races are in) the portal writes the event's merge results, audit, "
                     "quick fixes and the session report itself, and checks your files with validate_cache.py.")
                    % (e, packs, missing, ocr,
                       "; a rescanned pack replaced the old one and its old OCR was set aside, so read its pages again"
                       if redo and any(x["name"] in ev["packs"] and x["pages"] and x["done"] < x["pages"] for x in s["scans"])
                       else "", orig))
            return title, body
        if kind == "scan":
            name = key.split(":", 2)[2]
            sc = next((x for x in s["scans"] if x["name"] == name), None)
            if not sc:
                return None
            if sc["kind"] == "dq":
                return ("Session %d: read the DQ slips in %s" % (n, name),
                        "New DQ slips: `%s`.\n\n1. Read them with the **gala-ocr** skill into `%s/` (skip slips already done).\n"
                        "2. Give each slip its DQ code in `%s/dq-codes.json` (**gala-audit** skill, from the DQ code list below); ask the referee here "
                        "about any code you're unsure of.\n"
                        "3. Answer with the DQs and their codes, and any slip you couldn't read.\n\n"
                        "Don't run the audit scripts: the portal rewrites the events' merge results, audits and the session "
                        "report itself once the slips are read and coded."
                        % (self.P(n, "scans", name), ocr, ocr))
            if sc["kind"] == "etd":
                return ("Session %d: read the ETD programme %s" % (n, name),
                        "The ETD programme is in: `%s`.\n\n1. Read the race numbers with the **gala-ocr** skill into `%s/`.\n"
                        "2. Answer briefly: the pages read and anything you couldn't read.\n\n"
                        "Don't run check_etd.py or the audit: the portal checks the race numbers against Gen7 and updates "
                        "the session report itself once every page is read."
                        % (self.P(n, "scans", name), ocr))
            return None
        if kind == "merge":
            if not s["entriesFile"]:
                return None
            ent, res = "data/" + s["entriesFile"], "-"
            return ("Session %d: write the whole session's merge results for Meet Manager" % n,
                    "Every event of session %d is audited. Write one merge results file for the whole session from "
                    "RESULTS `%s` (no merge results export: the entries export alone) and the entries `%s`.\n\n"
                    "1. Check every event of the session has been transcribed and audited and every DQ slip has a code "
                    "(`%s/dq-codes.json`); list anything missing.\n"
                    "2. Write the merge results with the **gala-audit** skill (unzip the entries' Hfile*.hy3 into a temp "
                    "folder if it's a zip). {STAMPNOTE}\n   `merge_results.py %s %s <entries>.hy3 %s \"%s/Merge Meet Results-S%d-audit <YYYY-MM-DD_HHMM>.hy3\"`\n"
                    "3. Run the session audit again with `--merge` and `--quick-fixes \"%s/Session %d quick fixes.html\"`.\n"
                    "4. Answer with what was written, the Quick Fix list and anything you were unsure of."
                    % (n, res, ent, ocr, ocr, gen7, res, rep, n, rep, n))
        if kind == "final":
            if not s["meet"]["final"] or not s["merged"]:
                return None
            fin = self.P(n, "meet", s["meet"]["final"][-1])
            ours = self.P(n, "reports", s["merged"][-1])
            return ("Session %d: final audit" % n,
                    "Meet Manager's final merge results for session %d are in: `%s`.\n\nRun the **gala-audit** final audit:\n"
                    "   `final_audit.py %s %s \"%s/Session %d final audit.html\" --quick-fixes \"%s/Session %d quick fixes.json\"`\n"
                    "and answer with every manual change and the Quick Fix swims left as they were." % (n, fin, ours, fin, rep, n, rep, n))
        if kind == "remerge":
            e = int(key.split(":")[2])
            ev = next((x for x in s["events"] if x["event"] == e), None)
            if not ev or not ev["canMerge"] or not ev["ocrLanes"]:
                return None
            ent, tpl = "data/" + s["entriesFile"], "-"
            mfile = "%s/Event %02d merge results %s.hy3" % (rep, e, STAMP)
            unread = [x["name"] for x in s["scans"] if x["kind"] == "dq" and x["pages"] and x["done"] < x["pages"]]
            codes = "%s/dq-codes.json" % ocr
            return ("Session %d · Event %d: regenerate the merge results" % (n, e),
                    ("Regenerate event %d's merge results from what is **already transcribed**. **Don't read any scans "
                     "again**: no gala-ocr, no rendering pages. The lane sheets and DQ slips are only read when their "
                     "scans arrive.\n\n"
                     "Event %d has %d DQ slip%s transcribed in `%s/`.%s\n\n"
                     "1. **DQ codes:** every DQ slip of event %d in `%s/` must have a code in `%s`. Give any slip "
                     "without one its code from the transcribed infraction and the DQ code list below. "
                     "Don't change codes already given.\n"
                     "2. **Write the merge results** with the **gala-audit** skill (unzip the `Hfile*.hy3` from `%s` "
                     "into a temp folder if it's a zip), as a new file (the older ones stay). {STAMPNOTE}\n"
                     "   `merge_results.py %s %s <entries>.hy3 \"%s\" \"%s\" --events %d`\n"
                     "3. **Refresh the audit and quick fixes:**\n"
                     "   `audit_report.py %s %s \"%s/Event %02d audit.html\" --events %d --scans %s --merge \"%s\" "
                     "--quick-fixes \"%s/Event %02d quick fixes.html\"`\n"
                     "4. **Answer** with what changed in the merge file (DQs added, times changed) and the quick fixes "
                     "left.")
                    % (e, e, ev["dqSlips"], "" if ev["dqSlips"] == 1 else "s", ocr,
                       (" DQ scans not fully transcribed yet (they'll be read on their own, not here; say so): %s."
                        % ", ".join("`%s`" % u for u in unread)) if unread else "",
                       e, ocr, codes, ent, ocr, gen7, tpl, mfile, e,
                       ocr, gen7, rep, e, e, scans, mfile, rep, e))
        if kind == "codes":
            e = int(key.split(":")[2])
            inp = self.event_inputs(n, e, s) or {}
            slips = inp.get("uncoded") or []
            if not slips:
                return None
            return ("Session %d · Event %d: DQ codes for %d slip%s" % (n, e, len(slips), "" if len(slips) == 1 else "s"),
                    "These DQ slips of event %d are transcribed but have no code in `%s/dq-codes.json`:\n\n%s\n\n"
                    "Give each its code from the transcribed infraction and the DQ code list below (**gala-audit** "
                    "skill); don't change codes already given, and ask the referee here about any you're unsure of. "
                    "**Don't read any scans and don't run the scripts**: the portal regenerates the event's merge results "
                    "as soon as the codes are in. Answer with the codes given."
                    % (e, ocr, "\n".join("- `%s/%s`" % (ocr, x) for x in slips)))
        if kind == "fixocr":
            e = int(key.split(":")[2])
            probs = (getattr(self, "_ocr_problems", {}) or {}).get((n, e)) or []
            if not probs:
                return None
            return ("Session %d · Event %d: fix the transcription files" % (n, e),
                    "validate_cache.py (gala-ocr skill) found problems in event %d's transcription files in `%s/`:\n\n"
                    "```\n%s\n```\n\nFix the files (re-read only the pages concerned if you need to), then answer "
                    "briefly. The portal carries on with the event once they pass." % (e, ocr, "\n".join(probs[:40])))
        if kind == "check":
            return ("Session %d: check the files" % n,
                    "Look through `data/sessions/S%d/` and the portal's Checklist for session %d: which events and "
                    "heats are expected (the entries export), which lane sheet packs and Gen7 races are in, what is "
                    "transcribed and audited, and what is missing. Don't start transcribing; just report." % (n, n))
        return None

    def ask(self, key, by=None, force=False):
        """Post the question for a piece of work to gala-claude (once per key and input files, unless forced)."""
        n = int(key.split(":")[0][1:])
        q = self.question(key, n)
        if not q:
            return None
        with self.lock:
            sig = None
            if re.fullmatch(r"S\d+:e\d+", key):
                ev = next((x for x in self.session(n)["events"] if "S%d:e%d" % (n, x["event"]) == key), None)
                sig = ev and ev["packSig"]
            prev = self.state["asked"].get(key)
            if prev and not force and prev.get("sig") == sig:
                return None
            row = self.store.post(q[0], q[1], by or "portal", CLAUDE_WHO)
            self.state["asked"][key] = {"ts": time.time(), "qid": row["id"], "sig": sig, "by": by or "portal"}
            self.save()
            self.log("Asked Claude: %s (question %d)" % (q[0], row["id"]), qid=row["id"])
            return row

    def refile(self):
        """Move Gen7 race PDFs that were filed as Meet Manager files (portal 0.3.3 and earlier didn't recognise
        Gen7's own layout) to the session's gen7 folder."""
        for n in self.sessions():
            d = self.sdir(n, "meet")
            for f in _ls(d):
                p = os.path.join(d, f["name"])
                if not f["dir"] and f["name"].lower().endswith(".pdf") and self.gen7(p)["races"]:
                    g = self.sdir(n, "gen7")
                    dest = os.path.join(g, f["name"])
                    if os.path.exists(dest):
                        if _same_file(p, dest):
                            os.unlink(p)
                            continue
                        dest = os.path.join(g, _unique(g, f["name"]))
                    shutil.move(p, dest)
                    self.log("%s → S%d/gen7 (it is a Gen7 race, not a Meet Manager file)" % (f["name"], n),
                             name=f["name"], to="S%d/gen7" % n, kind="gen7")

    # ---------------------------------------------------------------- work the portal does itself (no Claude)
    # Claude is only asked to READ scans (lane sheet handwriting, DQ slips, the ETD programme) and to code DQ slips.
    # Everything computed from what it has read - the merge results, the audits, the quick fixes, the session report,
    # the session merge results, the final audit, the ETD check - the portal runs with the plugin's scripts, in the
    # background, as soon as its inputs are complete (and again when they change). Jobs: self.jobs[key];
    # the inputs each was last run on: state["computed"][key]["sig"].
    STABLE = 15   # seconds the newest transcription file must be old before a pack counts as fully read

    @staticmethod
    def find_script(name):
        """The newest installed copy of one of the gala-ocr plugin's scripts (any of its skills), or None."""
        import glob
        found = glob.glob(os.path.expanduser("~/.claude/plugins/**/skills/*/scripts/%s" % name), recursive=True)
        return max(found, key=os.path.getmtime) if found else None

    def _script_opts(self, n, codes=True, fixes=True):
        out = []
        if fixes and os.path.exists(self.fixes_file(n)) and self.fixes(n):
            out += ["--fixes", self.fixes_file(n)]
        hand = sorted(int(m.group(1)) for k in self.state["ticks"]
                      for m in [re.fullmatch(r"S%d:e(\d+):handtimes" % n, k)] if m)
        if hand:   # events timed by hand only (gala-ocr 1.6.10+)
            out += ["--hand-times", ",".join(map(str, hand))]
        mev = self.meet_events_file()
        if mev and self.meet_events():   # each event's own age groups and round type (gala-ocr 1.7.2+)
            out += ["--meet-events", mev]
        rnd = self.session_round(n)
        if rnd:   # a session of a prelims/finals gala (gala-ocr 1.7.0+): its round, the finals' age groups, and for a
            out += ["--round", rnd]   # final the merge results of the event's prelims
            ag = self.age_groups()
            if ag:
                out += ["--age-groups", ag]
            if rnd == "F":
                for e in sorted(self.pf_events()):
                    p = self.prelims_merge(e, n)
                    if p:
                        out += ["--prelims", p]
        if "S%d:watchrule" % n in self.state["ticks"]:
            # A session whose results were published with the rule before gala-ocr 1.6.13: the SW median overrides
            # TP when TP and PB agree with each other but not with the watches. Set by ticking S<n>:watchrule.
            out += ["--watches-over-pad"]
        return out

    def meet_events_file(self):
        """The gala's newest meet events export (Meet Manager's "Meet Events-<meet>.zip", .ev3 or .hyv), whichever
        session it was filed in: its path, or None."""
        return self._memo("meetevents", self._meet_events_file_now)

    def _meet_events_file_now(self):
        best = None
        for m in self.sessions():
            f = self.meet_files(m)["events"]
            if f and (best is None or f[-1]["mtime"] > best[1]["mtime"]):
                best = (m, f[-1])
        return os.path.join(self.sdir(best[0], "meet"), best[1]["name"]) if best else None

    def meet_events(self):
        """{event: {round, relay, sex, groups: [(lo, hi)], session, day}} from the meet events export (the same reading
        as gala-ocr's hy3.meet_events), or {} without one. round "P" is prelims and a final, "F" a timed final; an
        open top age is 200."""
        path = self.meet_events_file()
        return (self._cached("meetevents", path, _meet_events) or {}) if path else {}

    def event_groups(self, e):
        """Event e's own age groups as text ("14-15, 16 & over") from the meet events export, or ""."""
        g = (self.meet_events().get(e) or {}).get("groups") or []
        return ", ".join("open" if lo <= 0 and hi >= 200 else "%d & over" % lo if hi >= 200 else "%d & under" % hi
                         if lo <= 0 else str(lo) if lo == hi else "%d-%d" % (lo, hi) for lo, hi in g)

    def age_groups(self):
        """The finals' age groups set for the gala (e.g. "14-15,16O"), from the checklist (a tick S<n>:agegroups=...)."""
        for k in self.state["ticks"]:
            m = re.fullmatch(r"S\d{1,2}:agegroups=([\d \-+OU]{1,60})", k)
            if m:
                return ",".join(m.group(1).split())
        return ""

    def prelims_merge(self, e, final_session):
        """The newest merge results written for event e's prelims (in the session where it is "P"), or None."""
        pf = self.pf_events()
        for m in self.sessions():
            if m == final_session or self.round_in(m, e, pf) != "P":
                continue
            rx = re.compile(r"(?i)\bevent\s*0*%d\b.*merge results.*\.hy3$" % e)
            got = max((f for f in _ls(self.sdir(m, "reports")) if rx.search(f["name"])), key=lambda f: f["mtime"], default=None)
            if got:
                return os.path.join(self.sdir(m, "reports"), got["name"])
        return None

    @staticmethod
    def _run_script(cmd, timeout=600):
        try:
            r = subprocess.run([sys.executable, "-I"] + cmd, capture_output=True, text=True, timeout=timeout)
            return r.returncode == 0, (r.stdout + "\n" + r.stderr).strip()
        except (OSError, subprocess.SubprocessError) as ex:
            return False, str(ex)

    def _entries_hy3(self, n, tmp):
        """The session's entries export as a .hy3 file (taken out of the zip into tmp if need be)."""
        p = self.meet_path(n, "entries")
        if not p:
            return None
        if not p.lower().endswith(".zip"):
            return p
        import zipfile
        with zipfile.ZipFile(p) as z:
            names = sorted((x for x in z.namelist() if x.lower().endswith(".hy3")),
                           key=lambda x: (not os.path.basename(x).lower().startswith("hfile"), x))
            if not names:
                return None
            out = os.path.join(tmp, "entries.hy3")
            with open(out, "wb") as fh:
                fh.write(z.read(names[0]))
            return out

    def _job(self, key):
        return self.jobs.get(key) or {}

    def _start(self, key, fn, args, who, why, sig):
        """Run fn(*args) -> (ok, message) in the background. sig (the inputs) is recorded whatever the outcome, so a
        failed job isn't retried until its inputs change (or someone runs it again by hand)."""
        if self._job(key).get("state") == "running":
            return False
        self.jobs[key] = {"state": "running", "at": time.time(), "by": who, "why": why}
        threading.Thread(target=self._job_thread, args=(key, fn, args, who, sig), daemon=True).start()
        return True

    def _job_thread(self, key, fn, args, who, sig):
        try:
            ok, msg = fn(*args)
        except Exception as ex:   # never leave a job "running"
            ok, msg = False, "%s: %s" % (type(ex).__name__, ex)
        self.jobs[key] = {"state": "done" if ok else "failed", "at": time.time(), "by": who, "msg": msg[-400:]}
        with self.lock:
            done = self.state.setdefault("computed", {})
            done[key] = {"sig": sig, "at": time.time(), "ok": ok, "msg": msg[-300:]}
            self.save()
        self.log(msg if ok else "Not finished: %s" % msg[-300:])

    def event_inputs(self, n, e, s=None):
        """What the portal needs to compute event e: {complete, missing, sig, slips_uncoded, ocr}."""
        s = s or self.session(n)
        ev = next((x for x in s["events"] if x["event"] == e), None)
        ocr_dir = self.sdir(n, "ocr")
        if not ev:
            return None
        packs = [x for x in s["scans"] if x["name"] in ev["packs"]]
        now = time.time()
        lanes = [f for f in _ls(ocr_dir) if OCR_LANE.search(f["name"]) and not OCR_SLIP.search(f["name"])
                 and int(OCR_LANE.search(f["name"]).group(1)) == e]
        slips = [f for f in _ls(ocr_dir) if OCR_SLIP.search(f["name"]) and int(OCR_SLIP.search(f["name"]).group(1)) == e]
        newest = max([f["mtime"] for f in lanes] or [0])
        read = bool(packs) and all(p["pages"] and p["done"] >= p["pages"] and not p["bad"] for p in packs) \
            and now - newest >= self.STABLE
        missing = []
        if not packs:
            missing.append("its lane sheet pack")
        elif not read:
            missing.append("the transcription of its lane sheets")
        if ev["gen7Missing"] or not ev["heats"]:
            missing.append("Gen7 heat%s %s" % ("s" if len(ev["gen7Missing"]) != 1 else "",
                                                ", ".join(map(str, ev["gen7Missing"])) or "?"))
        prelims = None
        if ev.get("round") == "F":   # a final's merge results carry every swimmer's prelims result too
            prelims = self.prelims_merge(e, n)
            if not prelims:
                missing.append("the merge results of its prelims")
        codes = {}
        cf = os.path.join(ocr_dir, "dq-codes.json")
        if slips and os.path.exists(cf):
            try:
                with open(cf, encoding="utf-8") as fh:
                    codes = json.load(fh)
            except (OSError, ValueError):
                codes = {}
        uncoded = [f["name"] for f in slips if not (codes.get(f["name"]) or {}).get("code")]
        races = [r for r in self.gen7_races(n) if r["event"] == e]
        meet = self.meet_files(n)
        parts = [[f["name"], f["mtime"]] for f in lanes] + [[r["file"], r["mtime"]] for r in races] \
            + [[f["name"], f["mtime"]] for f in slips] + [["codes", sorted((k, str(v)) for k, v in codes.items()
                                                           if k in {f["name"] for f in slips})]] \
            + [[k, [[f["name"], f["mtime"]] for f in [self.meet_wide(n, k)[1]] if f]] for k in ("entries", "results")] \
            + [["codes", []]] \
            + [["notSwum", ev.get("notSwum") or []]] + [["confirmed", self.confirm_digest(n, e)]] \
            + [["prelims", [prelims, os.path.getmtime(prelims)] if prelims else None], ["ageGroups", self.age_groups()]] \
            + ([["meetEvents", self.event_groups(e), (self.meet_events().get(e) or {}).get("round")]]
               if self.meet_events().get(e) else [])
        return {"complete": not missing, "missing": missing, "read": read, "uncoded": uncoded, "ev": ev,
                "sig": hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]}

    def compute_event(self, n, e, who="portal", why=""):
        """Write event e's merge results, audit, quick fixes and times, and the session report, from what is
        transcribed (no scans are read). Returns a message, or raises ValueError if it can't be done yet."""
        key = "S%d:e%d:run" % (n, e)
        inp = self.event_inputs(n, e)
        if not inp:
            raise ValueError("no event %d in session %d" % (e, n))
        if not inp["read"]:
            raise ValueError("event %d isn't fully transcribed yet" % e)
        if not self.find_script("audit_report.py"):
            raise ValueError("the gala-ocr plugin isn't installed for this user")
        if self._job(key).get("state") == "running":
            return "already running"
        self._start(key, self._compute_event, (n, e, inp), who, why, inp["sig"])
        return "started"

    def _compute_event(self, n, e, inp):
        ev = inp["ev"]
        rep, ocr, gen7, scans = self.sdir(n, "reports"), self.sdir(n, "ocr"), self.sdir(n, "gen7"), self.sdir(n, "scans")
        audit, merge = self.find_script("audit_report.py"), self.find_script("merge_results.py")
        tmp = tempfile.mkdtemp(prefix="gala-run-")
        notes = []
        try:
            vc = self.find_script("validate_cache.py")
            if vc:
                files = [os.path.join(ocr, f["name"]) for f in _ls(ocr)
                         if (OCR_LANE.search(f["name"]) or OCR_SLIP.search(f["name"]))
                         and int((OCR_SLIP.search(f["name"]) or OCR_LANE.search(f["name"])).group(1)) == e]
                ok, out = self._run_script([vc] + files, 120)
                if not ok:
                    bad = [ln for ln in out.splitlines() if ln.strip() and "files checked" not in ln]
                    self.ask_fix_transcription(n, e, bad)
                    return False, "Event %d: %d problem%s in the transcription files; Claude was asked to fix them" % (
                        e, len(bad), "" if len(bad) == 1 else "s")
            mfile = None
            ev_rx = re.compile(r"(?i)\bevent\s*0*%d\b" % e)
            prev = max((f for f in _ls(rep) if f["name"].lower().endswith(".hy3") and "merge results" in f["name"].lower()
                        and ev_rx.search(f["name"])), key=lambda f: f["mtime"], default=None)
            cf = self.confirmations(n, e)
            final = bool(cf and cf["complete"])   # confirmed: the merge results and audit are written
            out_dir = rep if final else tmp
            ent = None
            if ev["canMerge"] and merge:
                ent = self._entries_hy3(n, tmp)
                tpl = "-"   # entries export only: an empty merge results export is no longer used
                mfile = os.path.join(out_dir, "Event %02d merge results %s.hy3" % (e, time.strftime("%Y-%m-%d_%H%M")))
                ok, out = self._run_script([merge, ocr, gen7, ent, tpl, mfile, "--events", str(e), "--not-entered",
                                            os.path.join(rep, "Event %02d not entered.json" % e)] + self._script_opts(n))
                if not ok:
                    return False, "event %d merge results: %s" % (e, out.splitlines()[-1] if out else "failed")
                if final:
                    notes.append("merge results %s" % os.path.basename(mfile))
                if final and prev and prev["name"] != os.path.basename(mfile):
                    changes = merge_changes(os.path.join(rep, prev["name"]), mfile)
                    if changes:
                        rpt = os.path.join(rep, "Event %02d merge changes %s.txt" % (e, time.strftime("%Y-%m-%d_%H%M")))
                        with open(rpt, "w", encoding="utf-8") as fh:
                            fh.write("Event %d: %s compared with %s\n\n%s\n" % (e, os.path.basename(mfile), prev["name"],
                                                                               "\n".join(changes)))
                        notes.append("%d result%s differ from the previous merge results (see %s)" % (
                            len(changes), "" if len(changes) == 1 else "s", os.path.basename(rpt)))
                    else:
                        notes.append("no results changed from the previous merge results")
            else:
                notes.append("no merge results yet (needs the entries export)")
            cfj = os.path.join(tmp, "confirmations.json")
            with open(cfj, "w", encoding="utf-8") as fh:
                json.dump([self.confirm_report(n, e)], fh)
            cmd = [audit, ocr, gen7, os.path.join(out_dir, "Event %02d audit.html" % e), "--events", str(e),
                   "--scans", scans if final else tmp, "--confirmations", cfj,
                   "--quick-fixes", os.path.join(rep, "Event %02d quick fixes.html" % e),
                   "--times", os.path.join(rep, "Event %02d times.json" % e),
                   "--dqs", os.path.join(rep, "Event %02d dqs.json" % e), "--ocr-fixes",
                   "--checks", os.path.join(rep, "Event %02d checks.json" % e)] + (["--merge", mfile] if mfile else []) \
                + (["--entries", ent] if ev["canMerge"] and merge and ent else [])   # finalists and relay teams (1.7.0+)
            ok, out = self._run_script(cmd + self._script_opts(n))
            if not ok:
                return False, "event %d audit: %s" % (e, out.splitlines()[-1] if out else "failed")
            m = re.search(r"(\d+) swims? in Quick Fix", out)
            qf = int(m.group(1)) if m else None
            notes.append("%s quick OCR fix%s" % (qf, "" if qf == 1 else "es") if qf is not None else "quick fixes written")
            if not final:
                notes.append("the merge results and audit are written once its times and DQs are confirmed")
            self.rechecks.pop((n, e), None)
            self.ask_race(n, e)
            self.compute_session_report(n)
            if inp["uncoded"]:
                notes.append("%d DQ slip%s without a code (Claude was asked)" % (len(inp["uncoded"]), "" if len(inp["uncoded"]) == 1 else "s"))
                self.ask_codes(n, e, inp["uncoded"])
            return True, "Event %d done by the portal: %s" % (e, "; ".join(notes))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def compute_session_report(self, n):
        """The session audit report, for every event transcribed so far (synchronous; called from jobs)."""
        audit = self.find_script("audit_report.py")
        if not audit:
            return False
        s = self.session(n)
        done = ",".join(str(x["event"]) for x in s["events"] if x["ocrLanes"])
        if not done:
            return False
        out = os.path.join(self.sdir(n, "reports"), "Session %d audit.html" % n)
        tmp = tempfile.mkdtemp(prefix="gala-session-")
        try:
            cfj = os.path.join(tmp, "confirmations.json")
            with open(cfj, "w", encoding="utf-8") as fh:
                json.dump([self.confirm_report(n, int(x)) for x in done.split(",")], fh)
            ok, msg = self._run_script([audit, self.sdir(n, "ocr"), self.sdir(n, "gen7"), out, "--events", done,
                                        "--scans", self.sdir(n, "scans"), "--confirmations", cfj, "--ocr-fixes"]
                                       + self._script_opts(n))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if not ok:
            self.log("Session %d report: %s" % (n, msg.splitlines()[-1] if msg else "failed"))
        return ok

    def compute_session(self, n, who="portal", why=""):
        """The session's merge results (every event) and the session audit with its Quick Fix list."""
        s = self.session(n)
        if not s["entriesFile"]:
            raise ValueError("needs the entries export")
        self._start("S%d:merge" % n, self._compute_session, (n,), who, why, self._session_sig(n, s))

    def _session_sig(self, n, s):
        parts = [[k, v.get("sig"), v.get("at")] for k, v in sorted(self.state.get("computed", {}).items())
                 if k.startswith("S%d:e" % n)]   # any event worked out again (a regenerate too)
        parts += [[f["name"], f["mtime"]] for k in ("results", "entries") for f in [self.meet_wide(n, k)[1]] if f]
        return hashlib.sha1(json.dumps(parts, default=str).encode()).hexdigest()[:16]

    def _compute_session(self, n):
        rep, ocr, gen7 = self.sdir(n, "reports"), self.sdir(n, "ocr"), self.sdir(n, "gen7")
        tmp = tempfile.mkdtemp(prefix="gala-run-")
        try:
            ent = self._entries_hy3(n, tmp)
            tpl = "-"   # entries export only: an empty merge results export is no longer used
            out = os.path.join(rep, "Merge Meet Results-S%d-audit %s.hy3" % (n, time.strftime("%Y-%m-%d_%H%M")))
            ok, msg = self._run_script([self.find_script("merge_results.py"), ocr, gen7, ent, tpl, out] + self._script_opts(n))
            if not ok:
                return False, "session %d merge results: %s" % (n, msg.splitlines()[-1] if msg else "failed")
            s = self.session(n)
            done = ",".join(str(x["event"]) for x in s["events"] if x["ocrLanes"])
            ok, msg = self._run_script([self.find_script("audit_report.py"), ocr, gen7, os.path.join(rep, "Session %d audit.html" % n),
                                        "--events", done, "--scans", self.sdir(n, "scans"), "--merge", out, "--entries", ent,
                                        "--quick-fixes", os.path.join(rep, "Session %d quick fixes.html" % n)] + self._script_opts(n))
            m = re.search(r"(\d+) swims? in Quick Fix", msg)
            return ok, ("Session %d merge results written by the portal: %s%s" % (
                n, os.path.basename(out), "; %s quick fixes for the session" % m.group(1) if m else "")
                if ok else "session %d audit: %s" % (n, msg.splitlines()[-1] if msg else "failed"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def compute_final(self, n, who="portal", why=""):
        s = self.session(n)
        if not s["meet"]["final"] or not s["merged"]:
            raise ValueError("needs Meet Manager's final export and the session's merge results")
        sig = self._final_sig(s)
        self._start("S%d:final" % n, self._compute_final, (n,), who, why, sig)

    @staticmethod
    def _final_sig(s):
        return hashlib.sha1(json.dumps([s["meet"]["final"][-1], s["merged"][-1]]
                                       + s["meet"].get("resultspdf", [])[-1:]).encode()).hexdigest()[:16]

    def _compute_final(self, n):
        s = self.session(n)
        rep = self.sdir(n, "reports")
        fin = os.path.join(self.sdir(n, "meet"), s["meet"]["final"][-1])
        cmd = [self.find_script("final_audit.py"), os.path.join(rep, s["merged"][-1]), fin,
               os.path.join(rep, "Session %d final audit.html" % n)]
        if os.path.exists(os.path.join(rep, "Session %d quick fixes.json" % n)):
            cmd += ["--quick-fixes", os.path.join(rep, "Session %d quick fixes.json" % n)]
        if s["meet"].get("resultspdf"):   # Meet Manager's printed results: the Results exceptions section
            cmd += ["--results", os.path.join(self.sdir(n, "meet"), s["meet"]["resultspdf"][-1])]
        ok, msg = self._run_script(cmd + self._script_opts(n, fixes=False))
        last = next((ln for ln in reversed(msg.splitlines()) if ln.strip() and not ln.startswith("Wrote")), "") if msg else ""
        return ok, ("Session %d final audit written by the portal (Session %d final audit.html)%s" % (n, n, ": " + last if last else "")
                    if ok else "session %d final audit: %s" % (n, last or "failed"))

    def compute_etd(self, n, sig, who="portal"):
        self._start("S%d:etd" % n, self._compute_etd, (n,), who, "ETD programme read", sig)

    def _compute_etd(self, n):
        script = self.find_script("check_etd.py")
        if not script:
            return False, "no check_etd.py in the plugin"
        ok, msg = self._run_script([script, self.sdir(n, "ocr"), self.sdir(n, "gen7")], 300)
        out = os.path.join(self.sdir(n, "reports"), "Session %d ETD check.txt" % n)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(msg + "\n")
        self.compute_session_report(n)
        problems = [ln for ln in msg.splitlines() if ln.strip()]
        return True, ("Session %d ETD programme checked by the portal: %s (Session %d ETD check.txt)" % (
            n, "no problems" if ok else "%d line%s to look at" % (len(problems), "" if len(problems) == 1 else "s"), n))

    def scan_read(self, n, sc):
        """A scan whose every page is transcribed, the newest transcription a little while ago."""
        if not sc["pages"] or sc["done"] < sc["pages"] or sc["bad"]:
            return False
        stem = sc["name"][:-4] + "-"
        newest = max([f["mtime"] for f in _ls(self.sdir(n, "ocr")) if f["name"].startswith(stem)] or [0])
        return time.time() - newest >= self.STABLE

    def ask_codes(self, n, e, slips):
        key = "S%d:codes:%d" % (n, e)
        sig = hashlib.sha1(json.dumps(sorted(slips)).encode()).hexdigest()[:12]
        prev = self.state["asked"].get(key)
        if prev and prev.get("sig") == sig:
            return
        if self.ask(key, force=True):
            self.state["asked"][key]["sig"] = sig
            self.save()

    def ask_race(self, n, e):
        """Heats of the event with two or more Gen7 races with times that the lane sheets couldn't settle (the audit
        put them in Quick Fix, "Several Gen7 races ..."): ask on the board which race each one is, once per set of
        heats and races. The question is gala-claude's (so it hears the reply and records the race as a fix
        "<event>-<heat>": {"race": N}), to anyone."""
        heats = {}
        for name in ("Event %02d quick fixes.json" % e, "Event %02d checks.json" % e):   # checks.json: gala-ocr 1.6.15+
            qf = os.path.join(self.sdir(n, "reports"), name)
            if not os.path.exists(qf):
                continue
            try:
                for r in json.load(open(qf, encoding="utf-8")):
                    for c in r.get("checks", []):
                        if c.startswith("Several Gen7 races"):
                            heats.setdefault(str(r["heat"]), c)
            except (OSError, ValueError, TypeError, KeyError):
                return
        key = "S%d:races:%d" % (n, e)
        prev = self.state["asked"].get(key)
        if not heats:
            return
        sig = hashlib.sha1(json.dumps(heats, sort_keys=True).encode()).hexdigest()[:12]
        if prev and prev.get("sig") == sig:
            return
        lines = ["- **Heat %s:** %s" % (h, c.split(": ", 1)[1] if ": " in c else c) for h, c in sorted(heats.items(), key=lambda x: int(x[0]))]
        body = ("Gen7 has more than one race **with times** for %s of event %d, and the lane sheets don't show which race is "
                "the heat:\n\n%s\n\nUntil it is settled the latest race is used, and every lane of %s is in "
                "**Other checks** in the confirmations of event %d (Session %d Checklist).%.0s\n\n"
                "**Which race is each heat?** Reply with the race number (or say how the heat was swum, e.g. a re-swim of "
                "some lanes). gala-claude records it and the event is worked out again."
                % ("heat " + next(iter(heats)) if len(heats) == 1 else "heats " + ", ".join(sorted(heats, key=int)), e,
                   "\n".join(lines), "that heat" if len(heats) == 1 else "those heats", e, n, e))
        title = "Session %d · Event %d: which Gen7 race is %s?" % (
            n, e, "heat " + next(iter(heats)) if len(heats) == 1 else "heats " + ", ".join(sorted(heats, key=int)))
        with self.lock:
            row = self.store.post(title, body, CLAUDE_WHO, "anyone")
            self.state["asked"][key] = {"ts": time.time(), "qid": row["id"], "sig": sig, "by": "portal"}
            self.save()
        self.log("Asked on the board: %s (question %d)" % (title, row["id"]), qid=row["id"])

    def ask_fix_transcription(self, n, e, problems):
        key = "S%d:fixocr:%d" % (n, e)
        sig = hashlib.sha1(json.dumps(sorted(problems)).encode()).hexdigest()[:12]
        prev = self.state["asked"].get(key)
        if prev and prev.get("sig") == sig:
            return
        self._ocr_problems = getattr(self, "_ocr_problems", {})
        self._ocr_problems[(n, e)] = problems
        if self.ask(key, force=True):
            self.state["asked"][key]["sig"] = sig
            self.save()

    def check_report(self, n):
        """What is in and what is missing for the session, per event (what Claude was asked to check by hand)."""
        s = self.session(n)
        lines = []
        if not s["entriesFile"]:
            lines.append("No entries export yet.")
        if not s["lanePrints"]:
            lines.append("No printed lane sheets yet.")
        for ev in s["events"]:
            inp = self.event_inputs(n, ev["event"], s) or {}
            st = {"audited": "done", "changed": "done, inputs changed since"}.get(ev["status"])
            if st:
                lines.append("Event %d: %s." % (ev["event"], st))
            else:
                lines.append("Event %d: waiting for %s." % (ev["event"], ", ".join(inp.get("missing") or ["nothing"])))
        dq = [x for x in s["scans"] if x["kind"] == "dq"]
        unread = [x["name"] for x in dq if x["pages"] and x["done"] < x["pages"]]
        lines.append("DQ slips: %d batch%s%s." % (len(dq), "" if len(dq) == 1 else "es",
                                                 ", not fully read: " + ", ".join(unread) if unread else ""))
        if not s["meet"]["final"]:
            lines.append("No final export yet.")
        return "\n".join(lines)

    def auto_compute(self):
        """Run what the portal can work out itself, when its inputs are complete and have changed."""
        if not self.state["auto"]:
            return
        done = self.state.setdefault("computed", {})
        for n in self.sessions():
            s = self.session(n)
            for ev in s["events"]:
                key = "S%d:e%d:run" % (n, ev["event"])
                inp = self.event_inputs(n, ev["event"], s)
                if inp and inp["complete"] and (done.get(key) or {}).get("sig") != inp["sig"] \
                        and self._job(key).get("state") != "running":
                    try:
                        self.compute_event(n, ev["event"], "portal", "inputs complete")
                    except ValueError:
                        pass
            for sc in s["scans"]:
                if sc["kind"] == "etd" and self.scan_read(n, sc):
                    sig = "%s:%s:%s" % (sc["name"], sc["mtime"], sc["done"])
                    if (done.get("S%d:etd" % n) or {}).get("sig") != sig and self._job("S%d:etd" % n).get("state") != "running":
                        self.compute_etd(n, sig)
                if sc["kind"] == "dq" and self.scan_read(n, sc):   # the events with slips rerun via their own inputs
                    sig = "%s:%s:%s" % (sc["name"], sc["mtime"], sc["done"])
                    k = "S%d:dq:%s" % (n, sc["name"])
                    if (done.get(k) or {}).get("sig") != sig:
                        done[k] = {"sig": sig, "at": time.time(), "ok": True}
                        self.save()
                        threading.Thread(target=self.compute_session_report, args=(n,), daemon=True).start()
            all_done = s["events"] and all(e["status"] == "audited" and (done.get("S%d:e%d:run" % (n, e["event"])) or {}).get("ok")
                                           for e in s["events"])
            if all_done and s["entriesFile"]:
                k = "S%d:merge" % n
                if (done.get(k) or {}).get("sig") != self._session_sig(n, s) and self._job(k).get("state") != "running":
                    self.compute_session(n, "portal", "every event done")
            if s["meet"]["final"] and s["merged"]:
                k = "S%d:final" % n
                sig = self._final_sig(s)
                if (done.get(k) or {}).get("sig") != sig and self._job(k).get("state") != "running":
                    self.compute_final(n, "portal", "final export in")

    def auto_ask(self):
        """Ask Claude to READ what has arrived: an event's lane sheet pack (until it is fully transcribed), DQ slips
        and the ETD programme. Everything worked out from what it read, the portal does itself (auto_compute)."""
        if not self.state["auto"]:
            return
        for n in self.sessions():
            s = self.session(n)
            for ev in s["events"]:
                key = "S%d:e%d" % (n, ev["event"])
                prev = self.state["asked"].get(key)
                if ev["packs"] and not ev["read"] and (not prev or prev.get("sig") != ev["packSig"]):
                    self.ask(key)
            for sc in s["scans"]:
                if sc["kind"] in ("dq", "etd") and not (sc["pages"] and sc["done"] >= sc["pages"]):
                    key = "S%d:scan:%s" % (n, sc["name"])
                    if key not in self.state["asked"]:
                        self.ask(key)

    def act(self, key, who):
        """A button on the checklist: work the portal does itself, or a question for Claude."""
        m = re.fullmatch(r"S(\d{1,2}):(remerge|merge|final|check|etd)(?::(\d{1,4}))?", key or "")
        if m:
            n, kind = int(m.group(1)), m.group(2)
            if kind == "remerge":
                return {"job": self.compute_event(n, int(m.group(3) or 0), who, "regenerate")}
            if kind == "merge":
                self.compute_session(n, who, "asked")
                return {"job": "started"}
            if kind == "final":
                self.compute_final(n, who, "asked")
                return {"job": "started"}
            if kind == "etd":
                self.compute_etd(n, "manual %s" % time.time(), who)
                return {"job": "started"}
            return {"report": self.check_report(n)}
        row = self.ask(key, who, force=True)
        if not row:
            raise ValueError("nothing to ask yet for that (its files aren't in)")
        return {"question": row["id"]}

    def _step(self, name, fn, *a):
        """Run one step of the loop, noting what it is doing for the page (and in the reading log if it's slow)."""
        self.step, self.step_detail, self.step_since = name, "", time.time()
        try:
            return fn(*a)
        finally:
            took = time.time() - self.step_since
            if took >= 10:
                self.rlog("%s took %.0fs%s" % (name[:1].upper() + name[1:], took,
                                              " (last: %s)" % self.step_detail if self.step_detail else ""))
                sys.stderr.write("gala: %s took %.0fs %s\n" % (name, took, self.step_detail))
            self.step, self.step_detail, self.step_since = None, "", None

    def run(self, every=4):
        while True:
            try:
                if not self._warm:   # read every PDF once now, not while a page waits
                    t0 = time.time()
                    self._step("reading the data folder", self.warm)
                    sys.stderr.write("gala: data folder read in %.1fs (%d PDFs)\n" % (time.time() - t0,
                                                                                    self.reading["done"]))
                self._step("sorting the inbox", self.sort_inbox)
                if not getattr(self, "_refiled", False):
                    self._step("checking files are in the right folders", self.refile)
                    self._refiled = True
                self._step("making the sessions in the session report", self.ensure_plan_sessions)
                self._step("moving Gen7 races to the session the session report gives", self.refile_gen7)
                self._step("setting aside Gen7 races not in the entries", self.ignore_strays)
                self._step("deciding what to ask Claude", self.auto_ask)
                self._step("starting the merge results and audits", self.auto_compute)
                if shutil.which("pdfseparate"):
                    self._step("splitting new scans into pages", self.split_new)
                if time.time() - self._totals_at > 30:
                    self._step("adding up the folder sizes", self.update_totals)
                if time.time() - getattr(self, "_tsaved", 0) > 30:
                    self._tsaved = time.time()
                    self._step("saving the PDF readings", self.save_tool_cache)
            except Exception as e:
                sys.stderr.write("gala loop: %r\n" % (e,))
                self.rlog("Problem: %r" % (e,), bad=True)
            self.loop_at = time.time()
            time.sleep(every)

    def update_totals(self):
        """The data folder's totals for the Restart tab (walking every file: done here, not while a page waits)."""
        self._totals = (self.summary(), self.archives())
        self._totals_at = time.time()

    def status(self):
        """What the portal is doing now, without touching the data folder or waiting for a lock: for the page."""
        now = time.time()
        return {"reading": self.reading_view(), "warming": not self._warm,
                "step": self.step, "detail": self.step_detail,
                "stepFor": round(now - self.step_since) if self.step_since else 0,
                "loopAgo": round(now - self.loop_at) if self.loop_at else None,
                "overviewFor": round(now - self.ov_since) if self.ov_since else 0, "offline": self.offline()}

    # ---------------------------------------------------------------- quick fixes done in the portal
    def sheet_row(self, n, e, h, ln, ocr_names):
        """The transcribed lane sheet row of a swim, for the quick-fix forms: name, notes, the watch readings."""
        rx = re.compile(r"-event0*%d-lane%d-p\d+\.json$" % (int(e), int(ln)), re.I)
        name = next((o for o in ocr_names if rx.search(o) and not OCR_SLIP.search(o)), None)
        if not name or not h:
            return None

        def run(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                return None
        d = self._cached("sheet", os.path.join(self.sdir(n, "ocr"), name), run)
        rows = (d or {}).get("rows") or []
        if int(h) > len(rows):
            return None
        r = rows[int(h) - 1]
        notes = str(r.get("notes") or "")
        return {"name": r.get("swimmerName") or "", "notes": notes, "status": r.get("status") or "",
                "writtenIn": bool(re.search(r"\bname\b.*crossed out.*\bwritten\b|\bname written in\b", notes)),
                "watches": [{"column": t.get("column"), "written": t.get("written") or "", "normalized":
                             t.get("normalized") or "", "confidence": t.get("confidence") or "",
                             "corrected": bool(t.get("corrected"))} for t in r.get("handTimes") or []]}

    def swimmers(self, n):
        """Every swimmer in the session's entries export (or the meet-wide one): id, name, age, team, events."""
        files = self.meet_files(n)["entries"]
        path = os.path.join(self.sdir(n, "meet"), files[-1]["name"]) if files else None
        if not path:
            for m in self.sessions():
                f = self.meet_files(m)["entries"]
                if f:
                    path = os.path.join(self.sdir(m, "meet"), f[-1]["name"])
                    break
        if not path:
            return []

        def run(p):
            data = b""
            try:
                if p.lower().endswith(".zip"):
                    import zipfile
                    with zipfile.ZipFile(p) as z:
                        names = sorted((x for x in z.namelist() if x.lower().endswith(".hy3")),
                                       key=lambda x: (not os.path.basename(x).lower().startswith("hfile"), x))
                        data = z.read(names[0]) if names else b""
                else:
                    with open(p, "rb") as f:
                        data = f.read()
            except Exception:
                return []
            out, team = {}, ""
            for ln in data.decode("latin-1").replace("\r\n", "\n").split("\n"):
                tag = ln[:2]
                if tag == "C1":
                    team = ln[2:7].strip()
                elif tag == "D1" and len(ln) > 48:
                    sid = ln[2:8].strip()
                    age = ln[96:99].strip() if len(ln) > 99 else ""
                    out.setdefault(sid, {"id": sid, "surname": ln[8:28].strip(), "first": ln[28:48].strip(),
                                         "preferred": ln[48:68].strip(),
                                               "sex": ln[2:3], "age": age, "team": team, "events": []})
                elif tag == "E1" and len(ln) > 42 and ln[38:42].strip().isdigit():
                    s = out.get(ln[2:8].strip())
                    if s is not None:
                        s["events"].append(int(ln[38:42]))
            return list(out.values())
        return self._cached("swimmers", path, run) or []

    def find_swimmers(self, n, q, event=None, limit=6):
        import difflib
        norm = lambda x: re.sub(r"[^a-z ]", "", x.lower().replace(",", " ")).split()  # noqa: E731
        words = norm(q or "")
        out = []
        for s in self.swimmers(n):
            full = norm(s["surname"] + " " + s["first"] + " " + s.get("preferred", ""))
            if words:
                q2 = " ".join(words)
                score = max(difflib.SequenceMatcher(None, q2, " ".join(norm(s["surname"] + " " + x))).ratio()
                            for x in (s["first"], s.get("preferred") or s["first"]))
                score += 0.25 * sum(1 for w in words if any(f.startswith(w) or w.startswith(f) for f in full)) / len(words)
            else:
                score = 0
            entered = bool(event) and int(event) in s["events"]
            name_score = score
            score += 0.3 if entered else 0
            if (words and name_score >= 0.5) or (not words and entered):
                # The preferred name, when the entries have one, is the name used (a nickname rather than the legal first name).
                out.append((score, dict(s, entered=entered,
                                        name="%s, %s" % (s["surname"], s.get("preferred") or s["first"]))))
        out.sort(key=lambda x: -x[0])
        return [dict(x, score=round(sc, 2)) for sc, x in out[:limit]]

    def qf_history(self, n, e, current):
        """Every quick fix the event has ever had, so none is lost when a re-check or regenerate settles it: the
        current ones, and the ones no longer listed ("cleared": True, with when). Kept in state.json."""
        hist = self.state.setdefault("qf", {}).setdefault("S%d:e%d" % (n, e), {})
        before = json.dumps(hist, sort_keys=True)
        now = time.time()
        # Quick fixes ticked before this history was kept: known only by their tick (heat and lane).
        for tk, tv in self.state["ticks"].items():
            m = re.fullmatch(r"S%d:e%d:qf:(\d+)\.(\d+)" % (n, e), tk)
            if m and "%s.%s" % m.groups() not in hist:
                hist["%s.%s" % m.groups()] = {"event": e, "heat": int(m.group(1)), "lane": int(m.group(2)),
                                              "inFile": "", "checks": ["(what it said wasn't kept: it was ticked before "
                                                                       "the portal kept a history of quick fixes)"],
                                              "scans": [], "times": None, "cleared": True,
                                              "clearedAt": tv.get("at"), "seen": tv.get("at")}
        keys = set()
        for f in current:
            k = "%s.%s" % (f["heat"], f["lane"])
            keys.add(k)
            old = hist.get(k) or {}
            hist[k] = dict(f, cleared=False, seen=old.get("seen") or now)
        for k, f in hist.items():
            if k not in keys and not f.get("cleared"):
                f["cleared"], f["clearedAt"] = True, now
        if json.dumps(hist, sort_keys=True) != before:
            self.save()
        return sorted(hist.values(), key=lambda f: (int(f["lane"]), int(f["heat"])))   # by lane, then heat

    def fixes_file(self, n):
        return os.path.join(self.sdir(n), "fixes.json")

    def fixes(self, n):
        """Fixes made in the portal: {"E-H-L": {time, status, code, note, by, at}}, passed to merge_results --fixes."""
        try:
            with open(self.fixes_file(n), encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def set_fix(self, n, e, h, ln, fix, who):
        if n not in self.sessions():
            raise ValueError("no such session")
        if not ln and "race" in fix:   # the Gen7 race chosen for a whole heat: {"<event>-<heat>": {"race": N}}
            race = str(fix.get("race") or "").strip()
            if race and not race.isdigit():
                raise ValueError("the race must be a Gen7 race number")
            key = "%d-%d" % (int(e), int(h))
            with self.lock:
                d = self.fixes(n)
                if race:
                    d[key] = {"race": int(race), "note": str(fix.get("note") or "").strip()[:300],
                              "by": str(who or "someone")[:60], "at": time.time()}
                else:
                    d.pop(key, None)
                tmp = self.fixes_file(n) + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, indent=1, sort_keys=True)
                os.replace(tmp, self.fixes_file(n))
            self.log("Session %d event %d heat %d: %s" % (n, int(e), int(h), "Gen7 race %s chosen" % race if race
                                                          else "the race chosen for it cleared"))
            return
        status = str(fix.get("status") or "").upper()
        t = str(fix.get("time") or "").strip()
        code = str(fix.get("code") or "").strip()[:6]
        note = str(fix.get("note") or "").strip()[:300]
        if status not in ("", "OK", "NS", "DQ"):
            raise ValueError("result must be OK, NS or DQ")
        if t and not re.fullmatch(r"(?:\d{1,2}:)?\d{1,2}\.\d{2}", t):
            raise ValueError("time must look like 1:05.32 or 32.10")
        if status == "DQ" and not code:
            raise ValueError("a DQ needs its code")
        watches = {}
        for col, w in (fix.get("watches") or {}).items():
            if not str(col).isdigit() or not isinstance(w, dict):
                continue
            wt = str(w.get("time") or "").strip()
            if wt:
                if not re.fullmatch(r"(?:\d{1,2}:)?\d{1,2}\.\d{2}", wt):
                    raise ValueError("timer %s: the time must look like 1:05.32 or 32.10" % col)
                watches[str(col)] = {"time": wt}
            elif w.get("accepted"):
                watches[str(col)] = {"accepted": True}
        sw = fix.get("swimmer") if isinstance(fix.get("swimmer"), dict) else None
        swimmer = ({"id": str(sw.get("id") or "")[:12], "name": str(sw.get("name") or "")[:80]}
                   if sw and sw.get("name") else None)
        add = bool(fix.get("add")) and bool(swimmer)
        timed_in = re.sub(r"\s+", "", str(fix.get("timedIn") or ""))
        if timed_in and not re.fullmatch(r"\d{1,4}-\d{1,3}", timed_in):
            raise ValueError("'timed in' must be an event and heat, like 8-1")
        swims_event = str(fix.get("swimsEvent") or "").strip()
        if swims_event and (not swims_event.isdigit() or int(swims_event) == int(e)):
            raise ValueError("'counts for event' must be another event's number")
        key = "%d-%d-%d" % (int(e), int(h), int(ln))
        with self.lock:
            d = self.fixes(n)
            if not (status or t or note or watches or swimmer or swims_event or timed_in):
                d.pop(key, None)
                text = "cleared"
            else:
                d[key] = {"status": status, "time": t, "code": code if status == "DQ" else "", "note": note,
                          "by": str(who or "someone")[:60], "at": time.time()}
                if watches:
                    d[key]["watches"] = watches
                if swimmer:
                    d[key]["swimmer"] = swimmer
                if add:
                    d[key]["add"] = True   # put the swim in the merge file for this swimmer (plugin 1.6.4+)
                if swims_event:
                    d[key]["swimsEvent"] = int(swims_event)   # the swim counts for the swimmer's entry in that event
                if timed_in:
                    d[key]["timedIn"] = timed_in   # timed in that event-heat's Gen7 race
                text = ", ".join(x for x in (status and {"OK": "swam", "NS": "no-show", "DQ": "DQ " + code}[status],
                                             t, ", ".join("timer %s %s" % (c, w.get("time") or "accepted")
                                                          for c, w in watches.items()),
                                             swimmer and "swimmer " + swimmer["name"],
                                             swims_event and "counts for event " + swims_event,
                                             timed_in and "timed in " + timed_in, note and "note") if x)
            tmp = self.fixes_file(n) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=1, sort_keys=True)
            os.replace(tmp, self.fixes_file(n))
            # A fix doesn't tick the quick fix: a person ticks it once it is checked (and done in Meet Manager).
        self.log("Session %d event %d heat %d lane %d fixed in the portal: %s" % (n, int(e), int(h), int(ln), text))

    # ---------------------------------------------------------------- re-running an event's check in the portal
    @staticmethod
    def plugin_script(name):
        """The newest installed copy of one of the gala-audit skill's scripts, or None."""
        import glob
        found = glob.glob(os.path.expanduser("~/.claude/plugins/**/gala-audit/scripts/%s" % name), recursive=True)
        return max(found, key=os.path.getmtime) if found else None

    def recheck(self, n, e, who=None):
        """Re-run the event's audit from what is already transcribed, with the fixes made in the portal, and write
        its Quick Fix list again (no scans are read; the event's audit report is rewritten on its next regenerate).
        Runs in the background; its state is in self.rechecks[(n, e)]."""
        script = self.plugin_script("audit_report.py")
        if not script:
            raise ValueError("the gala-ocr plugin isn't installed for this user (no gala-audit/scripts/audit_report.py)")
        if n not in self.sessions():
            raise ValueError("no such session")
        key = (n, int(e))
        if self.rechecks.get(key, {}).get("state") == "running":
            return
        prev = self.rechecks.get(key)
        self.rechecks[key] = {"state": "running", "at": time.time(), "by": who}   # before session(): it may ask again
        s = self.session(n)
        ev = next((x for x in s["events"] if x["event"] == int(e)), None)
        if not ev or not ev["ocrLanes"]:
            if prev:
                self.rechecks[key] = prev
            else:
                self.rechecks.pop(key, None)
            raise ValueError("event %s has no transcribed lane sheets" % e)
        threading.Thread(target=self._recheck, args=(n, int(e), ev, script, who), daemon=True).start()

    def _recheck(self, n, e, ev, script, who):
        key = (n, e)
        rep = self.sdir(n, "reports")
        qf = os.path.join(rep, ev["fixesFile"]) if ev.get("fixesFile") else os.path.join(rep, "Event %02d quick fixes.html" % e)
        tmp = tempfile.mkdtemp(prefix="gala-recheck-")
        cmd = [sys.executable, "-I", script, self.sdir(n, "ocr"), self.sdir(n, "gen7"), os.path.join(tmp, "audit.html"),
               "--events", str(e), "--scans", tmp, "--quick-fixes", qf,
               "--times", os.path.join(rep, "Event %02d times.json" % e),
               "--dqs", os.path.join(rep, "Event %02d dqs.json" % e), "--ocr-fixes",
               "--checks", os.path.join(rep, "Event %02d checks.json" % e)]
        if ev.get("merge"):
            cmd += ["--merge", os.path.join(rep, ev["merge"])]
        cmd += self._script_opts(n)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            ok = r.returncode == 0
            out = (r.stdout + r.stderr).strip().splitlines()
            m = re.search(r"(\d+) swims? in Quick Fix", "\n".join(out))
            msg = ("%s still flagged" % m.group(1)) if m else (out[-1] if out else "")
        except (OSError, subprocess.SubprocessError) as ex:
            ok, msg = False, str(ex)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.rechecks[key] = {"state": "done" if ok else "failed", "at": time.time(), "by": who, "msg": msg[-300:]}
        if ok:
            self.ask_race(n, e)
        self.log("Session %d event %d re-checked%s: %s" % (n, e, " by " + who if who else "", msg[-200:] if msg else
                                                          ("done" if ok else "failed")))

    def code_list(self, n):
        """The DQ codes to choose from: the standard list, the plugin's FINA list (one list for every gala)."""
        import glob
        found = glob.glob(os.path.expanduser("~/.claude/plugins/**/gala-audit/data/dqcodesFINA.txt"), recursive=True)
        path = max(found, key=os.path.getmtime) if found else None
        if not path:
            return {"source": None, "codes": []}

        def run(p):
            import csv
            out = []
            try:
                with open(p, encoding="utf-8", errors="replace", newline="") as f:
                    for row in csv.reader(f):
                        if len(row) >= 2 and row[0].strip():
                            out.append([row[0].strip(), row[1].strip(), row[2].strip() if len(row) > 2 else ""])
            except OSError:
                pass
            return out
        return {"source": os.path.basename(path), "codes": self._cached("codes", path, run) or []}

    # ---------------------------------------------------------------- restarting: clear the gala out
    def _size(self, path):
        if os.path.islink(path):
            return 0, 0
        if os.path.isfile(path):
            return 1, os.path.getsize(path)
        files = size = 0
        for dp, dirs, fs in os.walk(path):
            for f in fs:
                try:
                    size += os.path.getsize(os.path.join(dp, f))
                    files += 1
                except OSError:
                    pass
        return files, size

    # ---- linked folders in the inbox (shares on other computers). A share that is offline can make anything that
    # looks at it wait for good, so they are only looked at after a probe in a thread of its own says they answer.
    def _inbox_entries(self):
        """The inbox's own entries, without looking through links or into shares: [(name, path, linked)]."""
        out = []
        try:
            with os.scandir(self.inbox) as it:
                ents = list(it)
        except OSError:
            return out
        mounts = self._mounts()
        for e in sorted(ents, key=lambda e: e.name.lower()):
            if e.name.startswith("."):
                continue
            try:
                linked = e.is_symlink() or (e.is_dir(follow_symlinks=False) and e.path in mounts)
            except OSError:
                continue
            out.append((e.name, e.path, linked))
        return out

    def _mounts(self):
        try:
            with open("/proc/self/mounts", encoding="utf-8", errors="replace") as f:
                return {l.split()[1].replace("\\040", " ") for l in f if len(l.split()) > 1}
        except OSError:
            return set()

    def _inbox_split(self):
        """The inbox's files, its own folders, and the linked folders (shares) that answer just now."""
        top, local, shares = [], [], []
        for name, p, linked in self._inbox_entries():
            if linked:
                if self.reachable(p):   # (whether it is a folder comes from the probe: asking again could hang)
                    shares.append(p) if self.probes.get(p, {}).get("dir") else top.append(name)
                continue
            try:
                (local if os.path.isdir(p) else top).append(p if os.path.isdir(p) else name)
            except OSError:
                continue
        return top, local, shares

    def reachable(self, path, wait=2.0):
        """Whether a linked folder answers. Asked in a thread of its own, waiting at most `wait` seconds; one that
        doesn't answer is skipped (and asked again every 30s) and shown on the page as offline."""
        now = time.time()
        with self.plock:
            c = self.probes.get(path)
            if c and (c.get("pending") or now - c["at"] < 30):
                return c["ok"]
            done = threading.Event()
            c = self.probes[path] = dict(c or {}, pending=True, ok=bool(c and c.get("ok")), at=now)

        def probe():
            ok, why, isdir = True, "", False
            try:
                os.stat(path)
                isdir = os.path.isdir(path)
                if isdir:
                    os.listdir(path)
            except OSError as e:
                ok, why = False, e.strerror or str(e)
            with self.plock:
                self.probes[path]["dir"] = isdir
                self._probed(path, ok, why or None)
            done.set()

        threading.Thread(target=probe, daemon=True, name="probe " + path).start()
        if not done.wait(wait):
            with self.plock:
                if self.probes[path].get("pending"):
                    self._probed(path, False, "not answering", pending=True)
        return self.probes[path]["ok"]

    def _probed(self, path, ok, why, pending=False):
        c = self.probes[path]
        c.update(ok=ok, why=why, at=time.time(), pending=pending)
        name = "inbox/" + os.path.basename(path)
        try:
            target = os.readlink(path)
        except OSError:
            target = path
        if not ok and "since" not in c:
            c["since"] = time.time()
            self.rlog("Linked folder %s (%s) %s: skipped until it is back" % (
                name, target, "isn't answering" if why == "not answering" else "can't be reached (%s)" % why), bad=True)
        elif ok and "since" in c:
            c.pop("since")
            self.rlog("Linked folder %s (%s) is back" % (name, target))

    def offline(self):
        out = []
        for p, c in list(self.probes.items()):
            if not c.get("ok") and c.get("since"):
                try:
                    target = os.readlink(p)
                except OSError:
                    target = ""
                out.append({"name": os.path.basename(p), "target": target, "since": c["since"],
                            "why": c.get("why") or ""})
        return out

    def _inbox_own(self):
        """What is in the inbox itself: files and folders, but not linked folders (those belong to other computers)."""
        return [p for name, p, linked in self._inbox_entries() if not linked]

    def _linked(self, path):
        """A folder that belongs to another computer: a symbolic link, or a share mounted straight into the inbox."""
        return os.path.islink(path) or path in self._mounts()

    def summary(self):
        files, size = 0, 0
        for p in [os.path.join(self.root, d) for d in ("sessions", "unsorted", "ignored")] + self._inbox_own():
            if os.path.exists(p):
                f, b = self._size(p)
                files, size = files + f, size + b
        return {"sessions": len(self.sessions()), "files": files, "bytes": size,
                "questions": self.store.db.execute("SELECT COUNT(*) FROM questions").fetchone()[0],
                "documents": self.store.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
                "linked": [name for name, p, linked in self._inbox_entries() if linked]}

    def archives(self):
        out = []
        for f in _ls(os.path.join(self.root, "archive")):
            if f["dir"]:
                a = os.path.join(self.root, "archive", f["name"])
                n, b = self._size(a)
                ss = os.path.join(a, "sessions")
                out.append({"name": f["name"], "files": n, "bytes": b, "mtime": f["mtime"],
                            "sessions": len([x for x in os.listdir(ss) if re.fullmatch(r"S\d+", x)]) if os.path.isdir(ss) else 0,
                            "questions": os.path.exists(os.path.join(a, "portal-questions.db"))})
        return sorted(out, key=lambda a: a["name"], reverse=True)

    def restart(self, mode, questions, reimport, label, who):
        """Clear the gala out: its sessions, unsorted files, what is waiting in the inbox (not linked folders) and the
        portal's state (ticks, history, log). mode "archive" moves it all to data/archive/<date time label>/;
        "delete" deletes it for good. questions: also clear the Questions, answers, documents and deployments.
        reimport: forget which files were copied from linked inbox folders, so they are copied in again."""
        if mode not in ("archive", "delete"):
            raise ValueError("mode must be archive or delete")
        with self.lock:
            stamp = time.strftime("%Y-%m-%d_%H%M%S")
            name = stamp + ("_" + re.sub(r"[^\w -]", "", label or "").strip()[:40] if (label or "").strip() else "")
            dest = os.path.join(self.root, "archive", name)
            moving = [os.path.join(self.root, "sessions"), os.path.join(self.root, "unsorted"), os.path.join(self.root, "ignored"),
                      self.state_file] + self._inbox_own()
            for p in moving:
                if not os.path.exists(p):
                    continue
                if mode == "archive":
                    rel = "inbox/" + os.path.basename(p) if os.path.dirname(p) == self.inbox else os.path.relpath(p, self.root)
                    os.makedirs(os.path.dirname(os.path.join(dest, rel)), exist_ok=True)
                    shutil.move(p, os.path.join(dest, rel))
                elif os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.unlink(p)
            if questions:
                st = self.store
                with st.lock:
                    if mode == "archive":
                        os.makedirs(dest, exist_ok=True)
                        st.db.commit()
                        bk = sqlite3.connect(os.path.join(dest, "portal-questions.db"))
                        st.db.backup(bk)
                        bk.close()
                        if os.path.isdir(st.docdir):
                            shutil.copytree(st.docdir, os.path.join(dest, "documents"), dirs_exist_ok=True)
                    for t in ("answers", "questions", "document_versions", "documents", "deployments"):
                        st.db.execute("DELETE FROM %s" % t)
                    st.db.commit()
                    st.attention = None
                    if os.path.isdir(st.docdir):
                        for f in os.listdir(st.docdir):
                            if f == ".tmp":   # the store's upload area: keep it
                                continue
                            p = os.path.join(st.docdir, f)
                            shutil.rmtree(p) if os.path.isdir(p) else os.unlink(p)
            copied = {} if reimport else self.state.get("copied", {})
            self.state = {"auto": self.state.get("auto", True), "log": [], "asked": {}, "ticks": {}, "qf": {},
                          "copied": copied}
            self.rechecks, self.cache, self.seen = {}, {}, {}
            self._warm = False   # the loop reads the (new) data folder again, with the log on the page
            self._totals_at = 0
            for d in (self.inbox, os.path.join(self.root, "sessions"), os.path.join(self.root, "unsorted")):
                os.makedirs(d, exist_ok=True)
            self.save()
        what = ("archived to data/archive/%s" % name) if mode == "archive" else "deleted"
        self.log("Restarted by %s: the gala's files and the portal's state %s%s" % (
            who or "someone", what, "; questions and documents cleared" if questions else ""))
        return {"archive": name if mode == "archive" else None}

    def restore_archive(self, name, questions, who):
        """Bring an archived gala back: its sessions, unsorted and inbox files and the portal's state (ticks, quick-fix
        history, log), and with questions its Questions, answers, documents and deployments. Whatever is in the portal
        now is archived first (nothing is deleted), so a restore can itself be undone the same way."""
        src = os.path.join(self.root, "archive", name or "")
        if not re.fullmatch(r"[\w -]{1,80}", name or "") or not os.path.isdir(src):
            raise ValueError("no such archive")
        qdb = os.path.join(src, "portal-questions.db")
        questions = bool(questions) and os.path.exists(qdb)
        with self.lock:
            # 1. set aside what is here now
            now = self.summary()
            saved = None
            if now["sessions"] or now["files"] or (questions and (now["questions"] or now["documents"])):
                saved = self.restart("archive", questions, False, "before a restore", who)["archive"]
            elif questions:
                self.restart("delete", True, False, "", who)   # nothing here but empty tables: just clear them
            copied = self.state.get("copied", {})
            # 2. the files
            for d in ("sessions", "unsorted", "ignored"):
                dst = os.path.join(self.root, d)
                if os.path.isdir(os.path.join(src, d)):
                    if os.path.isdir(dst) and not os.listdir(dst):
                        os.rmdir(dst)
                    shutil.move(os.path.join(src, d), dst)
            inbox_src = os.path.join(src, "inbox")
            if os.path.isdir(inbox_src):
                for f in os.listdir(inbox_src):
                    dst = os.path.join(self.inbox, f)
                    if os.path.lexists(dst):   # e.g. a linked folder of the same name: keep it, park the file
                        dst = os.path.join(self.root, "unsorted", f)
                    shutil.move(os.path.join(inbox_src, f), dst)
                shutil.rmtree(inbox_src, ignore_errors=True)
            # 3. the state
            try:
                with open(os.path.join(src, "state.json"), encoding="utf-8") as f:
                    st = json.load(f)
            except (OSError, ValueError):
                st = {}
            for k, v in (("auto", True), ("log", []), ("asked", {}), ("ticks", {}), ("qf", {}), ("copied", {})):
                st.setdefault(k, v)
            st["copied"] = dict(st["copied"], **copied)   # files already copied from linked folders stay copied
            self.state = st
            self.rechecks, self.cache, self.seen = {}, {}, {}
            self._warm = False   # the loop reads the (new) data folder again, with the log on the page
            self._totals_at = 0
            for d in (self.inbox, os.path.join(self.root, "sessions"), os.path.join(self.root, "unsorted")):
                os.makedirs(d, exist_ok=True)
            self.save()
            # 4. the questions, answers and documents
            if questions:
                stq = self.store
                with stq.lock:
                    stq.db.execute("ATTACH DATABASE ? AS arc", (qdb,))
                    try:
                        for t in ("questions", "answers", "documents", "document_versions", "deployments"):
                            have = [r[1] for r in stq.db.execute("PRAGMA arc.table_info(%s)" % t)]
                            cols = [c for c in (r[1] for r in stq.db.execute("PRAGMA main.table_info(%s)" % t)) if c in have]
                            if cols:
                                stq.db.execute("INSERT OR REPLACE INTO main.%s(%s) SELECT %s FROM arc.%s"
                                               % (t, ",".join(cols), ",".join(cols), t))
                        stq.db.commit()
                    finally:
                        stq.db.execute("DETACH DATABASE arc")
                    docs = os.path.join(src, "documents")
                    if os.path.isdir(docs):
                        shutil.copytree(docs, stq.docdir, dirs_exist_ok=True)
            shutil.rmtree(src)   # it is back in the portal now
        self.log("Archive %s restored by %s%s%s" % (name, who or "someone", " with its questions and documents" if questions else "",
                                                     "; what was here is in data/archive/%s" % saved if saved else ""))
        return {"restored": name, "archive": saved}

    def delete_archive(self, name):
        p = os.path.join(self.root, "archive", name)
        if not re.fullmatch(r"[\w -]{1,80}", name or "") or not os.path.isdir(p):
            raise ValueError("no such archive")
        shutil.rmtree(p)
        self._totals_at = 0
        self.log("Archive %s deleted for good" % name)

    # ---- backup: the whole gala (or an archive) as one zip, with a manifest another system can import from
    BACKUP_FORMAT = "cga-gala-audit-backup"
    BACKUP_VERSION = 1

    def backup_name(self, archive=None):
        """The zip's file name: 'CGA Gala Audit backup - <meet> - <date time>.zip'."""
        root = self._backup_root(archive)
        meet = (self._backup_meet(root).get("name") or "gala").strip()
        safe = re.sub(r"[^\w .,()&+-]", "", meet)[:60].strip() or "gala"
        return "CGA Gala Audit backup - %s - %s.zip" % (safe, time.strftime("%Y-%m-%d_%H%M"))

    def _backup_root(self, archive):
        if not archive:
            return self.root
        p = os.path.join(self.root, "archive", archive)
        if not re.fullmatch(r"[\w -]{1,80}", archive) or not os.path.isdir(p):
            raise ValueError("no such archive")
        return p

    @staticmethod
    def _backup_hy3_lines(path):
        try:
            if path.lower().endswith(".zip"):
                import zipfile
                with zipfile.ZipFile(path) as z:
                    names = sorted((n for n in z.namelist() if n.lower().endswith(".hy3")),
                                   key=lambda n: (not os.path.basename(n).lower().startswith("hfile"), n))
                    data = z.read(names[0]) if names else b""
            else:
                with open(path, "rb") as f:
                    data = f.read()
        except Exception:
            return []
        return data.decode("latin-1").replace("\r\n", "\n").split("\n")

    def _backup_entries_file(self, root):
        """The newest Meet Manager entries export in any session of root."""
        import glob
        best = None
        for d in sorted(glob.glob(os.path.join(root, "sessions", "S*", "meet"))):
            for f in _ls(d):
                p = os.path.join(d, f["name"])
                low = f["name"].lower()
                if f["dir"] or "result" in low or "final" in low or not low.endswith((".zip", ".hy3")):
                    continue
                if ("entr" in low or low.startswith("hfile")) and (best is None or f["mtime"] > best[0]):
                    best = (f["mtime"], p)
        return best[1] if best else None

    def _backup_meet(self, root):
        """Meet name, facility and dates from the entries export's B1 line."""
        p = self._backup_entries_file(root)
        for ln in self._backup_hy3_lines(p) if p else []:
            if ln.startswith("B1"):
                d = lambda s: "%s-%s-%s" % (s[4:8], s[0:2], s[2:4]) if re.fullmatch(r"\d{8}", s) else None  # noqa: E731
                return {"name": ln[2:47].strip(), "facility": ln[47:92].strip(), "startDate": d(ln[92:100]),
                        "endDate": d(ln[100:108]), "entriesFile": os.path.relpath(p, root)}
        return {}

    def _backup_swimmers(self, root):
        """Swimmers and their entries from the entries export: ({mmId: swimmer}, {(event, heat, lane): mmId})."""
        p = self._backup_entries_file(root)
        swimmers, seats, team, cur = {}, {}, None, None
        for ln in self._backup_hy3_lines(p) if p else []:
            if ln.startswith("C1"):
                team = {"team": ln[2:7].strip(), "teamName": ln[7:37].strip()}
            elif ln.startswith("D1") and len(ln) > 99:
                mm = ln[3:8].strip()
                dob = ln[88:96]
                swimmers[mm] = dict(team or {}, mmId=int(mm) if mm.isdigit() else mm, sex=ln[2],
                                    lastName=ln[8:28].strip(), firstName=ln[28:48].strip(),
                                    preferredName=ln[48:68].strip(), middleInitial=ln[68].strip(),
                                    registrationId=ln[69:83].strip(),
                                    dob="%s-%s-%s" % (dob[4:8], dob[0:2], dob[2:4]) if dob.isdigit() else None,
                                    age=int(ln[97:99]) if ln[97:99].strip().isdigit() else None)
            elif ln.startswith("E1") and len(ln) >= 42 and ln[38:42].strip().isdigit():
                cur = (int(ln[38:42]), ln[3:8].strip())
            elif ln.startswith("E2") and cur and len(ln) >= 26:
                h, l = ln[20:23].strip(), ln[23:26].strip()
                if h.isdigit() and l.isdigit() and int(h) > 0:
                    seats[(cur[0], int(h), int(l))] = cur[1]
                cur = None
        return swimmers, seats

    def _backup_seats(self, path, swimmers):
        """{(event, heat, lane): Meet Manager swimmer id} from a merge results .hy3; swimmers not in the entries
        export (added in Meet Manager later) are added to swimmers from its D1 lines."""
        seats, cur, team = {}, None, None
        lines = self._backup_hy3_lines(path)
        # A prelims/finals event's file has an E2F and an E2P line per entry: the final's file has heats on its
        # E2F lines, the prelims' file only on its E2P lines; the seats are that round's.
        rnd = "F" if any(ln.startswith("E2F") and ln[20:23].strip().isdigit() and int(ln[20:23]) > 0 for ln in lines) else "P"
        seats["_round"] = rnd if any(ln.startswith("E2P") for ln in lines) else ""
        for ln in lines:
            if ln.startswith("C1"):
                team = {"team": ln[2:7].strip(), "teamName": ln[7:37].strip()}
            elif ln.startswith("D1") and len(ln) > 99:
                mm = ln[3:8].strip()
                if mm and mm not in swimmers:
                    dob = ln[88:96]
                    swimmers[mm] = dict(team or {}, mmId=int(mm) if mm.isdigit() else mm, sex=ln[2],
                                        lastName=ln[8:28].strip(), firstName=ln[28:48].strip(),
                                        preferredName=ln[48:68].strip(), middleInitial=ln[68].strip(),
                                        registrationId=ln[69:83].strip(),
                                        dob="%s-%s-%s" % (dob[4:8], dob[0:2], dob[2:4]) if dob.isdigit() else None,
                                        age=int(ln[97:99]) if ln[97:99].strip().isdigit() else None)
            elif ln.startswith("E1") and len(ln) >= 42 and ln[38:42].strip().isdigit():
                cur = (int(ln[38:42]), ln[3:8].strip())
            elif ln.startswith("E2") and cur and len(ln) >= 26 and ln[2:3] == rnd:
                h, l = ln[20:23].strip(), ln[23:26].strip()
                if h.isdigit() and l.isdigit() and int(h) > 0:
                    seats[(cur[0], int(h), int(l))] = cur[1]
                cur = None
        return seats

    @staticmethod
    def _backup_event_info(desc):
        """'Girls 9-10 200 LC Meter IM' -> sex, ages, distance, course, stroke (what can be read from it)."""
        out = {"description": desc}
        low = (desc or "").lower()
        m = re.search(r"\b(girls|women|female|ladies|boys|men|male|mixed)\b", low)
        if m:
            out["sex"] = "X" if m.group(1) == "mixed" else "F" if m.group(1) in ("girls", "women", "female", "ladies") else "M"
        m = re.search(r"\b(\d{1,2})\s*-\s*(\d{1,2})\b", low)
        if m:
            out["ageMin"], out["ageMax"] = int(m.group(1)), int(m.group(2))
        else:
            m = re.search(r"\b(\d{1,2})\s*&\s*(under|over|older|younger)\b", low)
            if m:
                k = "ageMax" if m.group(2) in ("under", "younger") else "ageMin"
                out[k] = int(m.group(1))
        m = re.search(r"\b(\d{2,4})\s+(lc|sc)\s+(meter|metre|yard)", low) or re.search(r"\b(\d{2,4})\s*m\b", low)
        if m:
            out["distance"] = int(m.group(1))
            if m.lastindex and m.lastindex >= 3:
                out["course"] = "SCY" if m.group(3) == "yard" else ("LCM" if m.group(2) == "lc" else "SCM")
        for k, v in (("individual medley", "IM"), (" im", "IM"), ("medley", "Medley"), ("free", "Free"),
                     ("back", "Back"), ("breast", "Breast"), ("butterfly", "Fly"), ("fly", "Fly")):
            if k in " " + low:
                out["stroke"] = v
                break
        out["relay"] = "relay" in low
        return out

    def _backup_events(self, root, n):
        """Event number -> description, from the session's lane sheet transcriptions."""
        import glob
        out = {}
        for p in glob.glob(os.path.join(root, "sessions", "S%d" % n, "ocr", "*-event*-lane*-p*.json")):
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d.get("eventNumber"), int) and d.get("eventDescription"):
                    out.setdefault(d["eventNumber"], d["eventDescription"])
            except (OSError, ValueError, AttributeError):
                pass
        return out

    @staticmethod
    def _backup_kind(rel):
        """What a file in the zip is (rel is its path under data/)."""
        parts = rel.split("/")
        name = parts[-1].lower()
        if ".replaced" in parts:
            return "replaced"
        if parts[0] == "sessions" and len(parts) >= 3:
            sub = parts[2]
            if sub == "fixes.json":
                return "fixes"
            if sub == "meet":
                if "final" in name:
                    return "meet-final-results"
                if "result" in name and name.endswith(".pdf"):
                    return "meet-results-pdf"
                if "result" in name:
                    return "meet-results-export"
                if name.endswith((".zip", ".hy3")):
                    return "meet-entries"
                return "meet-print"
            if sub == "gen7":
                return "gen7-race"
            if sub == "scans":
                return "scan-dq" if re.search(r"dq|disq", name) else "scan-etd" if re.search(r"etd|programme|program", name) else "scan-lane-sheets"
            if sub == "ocr":
                return "ocr-dq-codes" if name == "dq-codes.json" else "ocr"
            if sub == "reports":
                for rx, k in ((r"^event \d+ audit\.html$", "event-audit"), (r"^event \d+ times\.json$", "event-times"),
                              (r"^event \d+ dqs\.json$", "event-dqs"), (r"^event \d+ checks\.json$", "event-checks"),
                              (r"^event \d+ not entered\.json$", "event-not-entered"),
                              (r"^event \d+ quick fixes\.json$", "event-quick-fixes"),
                              (r"^event \d+ quick fixes\.html$", "event-quick-fixes-html"),
                              (r"^event \d+ merge results.*\.hy3$", "event-merge-results"),
                              (r"^event \d+ merge changes.*\.txt$", "event-merge-changes"),
                              (r"^session \d+ final audit\.html$", "session-final-audit"),
                              (r"^session \d+ audit\.html$", "session-audit"),
                              (r"^session \d+ quick fixes\.json$", "session-quick-fixes"),
                              (r"^session \d+ quick fixes\.html$", "session-quick-fixes-html"),
                              (r"^session \d+ etd check\.txt$", "session-etd-check"),
                              (r"\.hy3$", "session-merge-results")):
                    if re.search(rx, name):
                        return k
                return "report-other"
            return "session-other"
        if rel == "state.json":
            return "portal-state"
        if parts[0] in ("unsorted", "ignored", "inbox"):
            return parts[0]
        return "other"

    def backup_write(self, out, archive=None, who=""):
        """Write the backup zip to out (a file object; need not be seekable): every file of the gala (or of the
        archive) under data/, the board's questions and documents under board/, and at the top manifest.json
        (what everything is, with a SHA-256 per file), swims.json (one row per swim, linked to the entries'
        swimmers), swimmers.json and, for the gala now, confirmations.json."""
        import zipfile
        import hashlib
        import glob
        root = self._backup_root(archive)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        files, events_files = [], {}
        packed = (".pdf", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".db")
        zf = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=True)

        def add_file(src, arc, kind, extra=None):
            h, size = hashlib.sha256(), 0
            zi = zipfile.ZipInfo(arc, time.localtime(os.path.getmtime(src))[:6])
            zi.compress_type = zipfile.ZIP_STORED if arc.lower().endswith(packed) else zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            with open(src, "rb") as f, zf.open(zi, "w", force_zip64=True) as w:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
                    size += len(chunk)
                    w.write(chunk)
            rec = dict({"path": arc, "kind": kind, "bytes": size, "sha256": h.hexdigest(),
                        "modified": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(os.path.getmtime(src)))},
                       **(extra or {}))
            files.append(rec)
            return rec

        def add_json(arc, obj):
            zf.writestr(zipfile.ZipInfo(arc, time.localtime()[:6]), json.dumps(obj, indent=1, ensure_ascii=False),
                        zipfile.ZIP_DEFLATED)

        # 1. the gala's files
        tops = ["sessions", "unsorted", "ignored", "state.json"] + (["inbox"] if archive else [])
        for top in tops:
            base = os.path.join(root, top)
            if os.path.isfile(base):
                add_file(base, "data/" + top, self._backup_kind(top))
                continue
            for dp, dirs, fs in os.walk(base):
                dirs[:] = sorted(d for d in dirs if not (d == "pages" and os.path.basename(dp) == "scans"))
                for f in sorted(fs):
                    src = os.path.join(dp, f)
                    if f.startswith(".") or os.path.islink(src):
                        continue
                    rel = os.path.relpath(src, root).replace(os.sep, "/")
                    m = re.match(r"sessions/S(\d+)/", rel)
                    extra = {"session": int(m.group(1))} if m else {}
                    e = re.search(r"\bevent\s*0*(\d+)", f.lower())
                    if m and e:
                        extra["event"] = int(e.group(1))
                    rec = add_file(src, "data/" + rel, self._backup_kind(rel), extra)
                    if m:
                        events_files.setdefault(int(m.group(1)), []).append(rec)
        # 2. the board: questions, answers and documents
        if archive:
            if os.path.exists(os.path.join(root, "portal-questions.db")):
                add_file(os.path.join(root, "portal-questions.db"), "board/portal-questions.db", "board-database")
            docs = os.path.join(root, "documents")
        else:
            import sqlite3
            st = self.store
            fd, tmp = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            try:
                with st.lock:
                    st.db.commit()
                    bk = sqlite3.connect(tmp)
                    st.db.backup(bk)
                    bk.close()
                add_file(tmp, "board/portal-questions.db", "board-database")
            finally:
                os.unlink(tmp)
            docs = st.docdir
        for dp, dirs, fs in os.walk(docs) if os.path.isdir(docs) else []:
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for f in sorted(fs):
                src = os.path.join(dp, f)
                if not os.path.islink(src):
                    add_file(src, "board/documents/" + os.path.relpath(src, docs).replace(os.sep, "/"), "board-document")
        # 3. what it all is
        meet = self._backup_meet(root)
        swimmers, _ = self._backup_swimmers(root)
        seats = {}   # {(session, event, heat, lane): swimmer}
        # the heats and lanes swum: from each event's newest merge results (the entries export has no seeding)
        newest = {}
        for r in files:
            if r["kind"] == "event-merge-results" and r.get("event") is not None:
                k = (r.get("session"), r["event"])
                newest[k] = max(newest.get(k, ""), r["path"])
        rounds = {}   # (session, event): "P" / "F" for a prelims/finals event's round, "" a timed final
        for (n, e), arc in newest.items():
            got = self._backup_seats(os.path.join(root, arc[len("data/"):]), swimmers)
            rounds[(n, e)] = got.pop("_round", "")
            seats.update({(n,) + k: v for k, v in got.items()})
        by_name = {}
        for s in swimmers.values():
            by_name.setdefault(s["lastName"].lower(), []).append(s)
        swims, sessions, confirms = [], [], []
        for sd in sorted(glob.glob(os.path.join(root, "sessions", "S*")), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
            if not re.fullmatch(r"S\d+", os.path.basename(sd)):
                continue
            n = int(os.path.basename(sd)[1:])
            recs = events_files.get(n, [])
            latest = lambda kind, ev=None: max((r for r in recs if r["kind"] == kind and r.get("event") == ev),  # noqa: E731
                                               key=lambda r: r["path"], default=None)
            descs = self._backup_events(root, n)
            evnos = sorted({r["event"] for r in recs if r.get("event") is not None and r["kind"].startswith("event-")} | set(descs))
            evs = []
            for e in evnos:
                rep = {k: (latest(kind, e) or {}).get("path") for k, kind in (
                    ("audit", "event-audit"), ("times", "event-times"), ("dqs", "event-dqs"), ("checks", "event-checks"),
                    ("notEntered", "event-not-entered"), ("quickFixes", "event-quick-fixes"),
                    ("mergeResults", "event-merge-results"), ("mergeChanges", "event-merge-changes"))}
                for r in recs:
                    if r["kind"] == "event-merge-results" and r.get("event") == e:
                        r["latest"] = r["path"] == rep["mergeResults"]
                ev = dict(self._backup_event_info(descs.get(e, "")), eventNo=e,
                          scans=[r["path"] for r in recs if r.get("event") == e and r["kind"] == "scan-lane-sheets"],
                          reports={k: v for k, v in rep.items() if v})
                if not archive:
                    try:
                        cr = self.confirm_report(n, e)
                        ev["confirmed"] = bool(cr.get("complete"))
                        confirms.append(dict(cr, session=n))
                    except Exception:
                        pass
                evs.append(ev)
                # the swims, from the event's times.json, with the DQ slips and the swimmers they belong to
                tj = os.path.join(sd, "reports", "Event %02d times.json" % e)
                dj = os.path.join(sd, "reports", "Event %02d dqs.json" % e)
                try:
                    with open(tj, encoding="utf-8") as f:
                        rows = json.load(f)
                except (OSError, ValueError):
                    rows = []
                try:
                    with open(dj, encoding="utf-8") as f:
                        dqs = {(d.get("heat"), d.get("lane")): d for d in json.load(f) if isinstance(d, dict)}
                except (OSError, ValueError):
                    dqs = {}
                for r in rows if isinstance(rows, list) else []:
                    if not isinstance(r, dict):
                        continue
                    h, l, name = r.get("heat"), r.get("lane"), r.get("name") or ""
                    last = name.split(",")[0].strip().lower()
                    sw = swimmers.get(seats.get((n, e, h, l)) or "")
                    match = "heat-lane" if sw and (not last or sw["lastName"].lower() == last) else None
                    if match and not name:   # older times.json files have no names
                        name = "%s, %s" % (sw["lastName"], sw.get("preferredName") or sw["firstName"])
                    if not match and last:
                        cands = [s for s in by_name.get(last, [])
                                 if any(k[1] == e and v == str(s["mmId"]) for k, v in seats.items())] or by_name.get(last, [])
                        sw, match = (cands[0], "name") if len(cands) == 1 else (None, None)
                    elif not match:
                        sw = None
                    dq = dqs.get((h, l)) or {}
                    status = "NS" if r.get("ns") else "DQ" if r.get("dq") else "ok" if _hund(r.get("final")) else "none"
                    swims.append({
                        "session": n, "eventNo": e, "round": rounds.get((n, e), ""), "heat": h, "lane": l, "name": name,
                        "mmId": sw["mmId"] if sw else None, "team": sw.get("team") if sw else None, "match": match,
                        "status": status, "final": _hund(r.get("final")), "official": _hund(r.get("official")),
                        "tp": _hund(r.get("tp")), "pb": _hund(r.get("pb")), "swMedian": _hund(r.get("median")),
                        "sw": [_hund(w.get("time")) for w in r.get("sw") or [] if isinstance(w, dict)],
                        "doubt": bool(r.get("doubt")),
                        "dq": {k: dq.get(k) for k in ("code", "codeText", "infraction", "source")} if dq else None})
            srep = {k: (latest(kind) or {}).get("path") for k, kind in (
                ("audit", "session-audit"), ("finalAudit", "session-final-audit"), ("quickFixes", "session-quick-fixes"),
                ("etdCheck", "session-etd-check"), ("mergeResults", "session-merge-results"))}
            for r in recs:
                if r["kind"] == "session-merge-results":
                    r["latest"] = r["path"] == srep["mergeResults"]
            sessions.append({"session": n, "events": evs, "reports": {k: v for k, v in srep.items() if v},
                             "meetFiles": [r["path"] for r in recs if r["kind"].startswith("meet-")]})
        add_json("swimmers.json", sorted(swimmers.values(), key=lambda s: (s.get("team") or "", s["lastName"], s["firstName"])))
        add_json("swims.json", swims)
        if confirms:
            add_json("confirmations.json", confirms)
        courses = {ev.get("course") for s in sessions for ev in s["events"] if ev.get("course")}
        slug = lambda t: re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", t.lower())).strip("-")  # noqa: E731
        name = meet.get("name") or ""
        cands = []
        for nm in (name, re.sub(r"\s*-\s*\d{4}\s*$", "", name)):
            for d in (meet.get("startDate"), meet.get("endDate")):
                if nm and d and "%s-%s" % (d, slug(nm)) not in cands:
                    cands.append("%s-%s" % (d, slug(nm)))
        manifest = {
            "format": self.BACKUP_FORMAT, "formatVersion": self.BACKUP_VERSION, "createdAt": stamp,
            "createdBy": who or "", "portal": "CGA Gala Audit",
            "source": {"kind": "archive", "archive": archive} if archive else {"kind": "live"},
            "gala": dict(meet, course=courses.pop() if len(courses) == 1 else None, galaIdCandidates=cands),
            "times": "whole hundredths of a second",
            "sessions": sessions,
            "counts": {"files": len(files), "bytes": sum(f["bytes"] for f in files), "swimmers": len(swimmers),
                       "swims": len(swims), "swimsMatched": sum(1 for s in swims if s["mmId"] is not None),
                       "events": sum(len(s["events"]) for s in sessions)},
            "extraFiles": ["swimmers.json", "swims.json"] + (["confirmations.json"] if confirms else []),
            "files": files}
        add_json("manifest.json", manifest)
        zf.close()
        self.log("Backup downloaded by %s%s: %d files" % (who or "someone", " (archive %s)" % archive if archive else "",
                                                          len(files)))
        return manifest["counts"]

    # ---- updates from GitHub (the portal folder is a git clone; update.sh does the work)
    def project_dir(self):
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # portal/portal.py -> the project

    def update_status(self, fetch=False):
        d = self.project_dir()
        out = {"git": os.path.isdir(os.path.join(d, ".git")) and bool(shutil.which("git")), "version": VERSION}
        if not out["git"]:
            return out

        def git(*a, timeout=10):
            r = subprocess.run(["git", "-C", d] + list(a), capture_output=True, text=True, timeout=timeout)
            return r.stdout.strip() if r.returncode == 0 else None
        try:
            branch = git("rev-parse", "--abbrev-ref", "HEAD") or "main"
            branch = "main" if branch == "HEAD" else branch
            cached = getattr(self, "_upd", None)
            if fetch or not cached or time.time() - cached > 600:
                out["fetched"] = git("fetch", "-q", "origin", branch, timeout=30) is not None
                self._upd = time.time() if out["fetched"] else None
            out["checkedAt"] = getattr(self, "_upd", None)
            out["current"] = git("log", "-1", "--format=%h|%cd|%s", "--date=format:%Y-%m-%d %H:%M")
            log = git("log", "--format=%h|%cd|%s", "--date=format:%Y-%m-%d", "HEAD..origin/" + branch) or ""
            out["behind"] = [dict(zip(("sha", "date", "subject"), x.split("|", 2))) for x in log.splitlines() if x]
            out["ahead"] = int(git("rev-list", "--count", "origin/%s..HEAD" % branch) or 0)
            out["changed"] = [x[3:] for x in (git("status", "--porcelain", "--untracked-files=no") or "").splitlines()
                              if x[3:] != ".claude/settings.json"]   # start-portal.sh rewrites it; update.sh puts it back
        except (OSError, subprocess.SubprocessError) as e:
            out["error"] = str(e)
        lf = os.path.join(d, ".portal", "update.log")
        if os.path.exists(lf):
            with open(lf, encoding="utf-8", errors="replace") as f:
                out["log"] = f.read()[-3000:]
        return out

    def start_update(self, who, claude=False):
        """Runs update.sh --restart on its own (it stops this portal, updates and starts it again)."""
        d = self.project_dir()
        st = self.update_status()
        if not st.get("git"):
            raise ValueError("this copy isn't a git clone, so it can't update itself")
        if st.get("changed"):
            raise ValueError("files were changed on this computer: %s" % ", ".join(st["changed"][:6]))
        if st.get("ahead"):
            raise ValueError("this copy has changes of its own that aren't on GitHub")
        os.makedirs(os.path.join(d, ".portal"), exist_ok=True)
        log = open(os.path.join(d, ".portal", "update.log"), "a", encoding="utf-8")
        log.write("\n---- update asked for by %s\n" % who)
        log.flush()
        subprocess.Popen(["bash", os.path.join(d, "update.sh"), "--restart"] + (["--restart-claude"] if claude else []), cwd=d, stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True)
        self.log("Update started by %s; the portal restarts in a minute" % who)

    # ---------------------------------------------------------------- confirmations (after the Quick OCR Fixes)
    # Once an event's Quick OCR Fixes are all ticked, its DQs and its times are confirmed before its merge results and
    # audit are written. Every swim with a time falls in one of CONFIRM_SECTIONS by how TP, PB and the SW median agree
    # (within CONFIRM_TOL). In a section with options each swim is confirmed on its own: the value picked is its final
    # time (a reason is needed for any but the first option); a pick that differs from the audit's final time is put in
    # fixes.json as the swim's time. A section is ticked once all its swims are confirmed. DQs are confirmed (the code
    # can be changed) or withdrawn with a reason. Kept in state.json: confirm["S<n>:e<e>"] = {"lines": {"H.L": {pick,
    # reason, value, snap, by, at}}, "dq": {"H.L": {action, code, reason, orig, by, at}}, "digest": {section: digest}};
    # the section ticks are ordinary checklist ticks, S<n>:e<e>:cf:<section>.
    def _confirm_rows(self, n, e):
        rep = self.sdir(n, "reports")
        tf, df = os.path.join(rep, "Event %02d times.json" % e), os.path.join(rep, "Event %02d dqs.json" % e)

        def lst(p):
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                return [x for x in d if isinstance(x, dict)] if isinstance(d, list) else []
            except (OSError, ValueError):
                return []
        times = self._cached("cf-times", tf, lst) if os.path.exists(tf) else None
        dqs = self._cached("cf-dqs", df, lst) if os.path.exists(df) else None
        cf = os.path.join(rep, "Event %02d checks.json" % e)
        checks = self._cached("cf-checks", cf, lst) if os.path.exists(cf) else []
        nf = os.path.join(rep, "Event %02d not entered.json" % e)   # merge_results --not-entered (gala-ocr 1.6.15+)
        checks = checks + [dict(x, notEntered=True) for x in (self._cached("cf-notentered", nf, lst) if os.path.exists(nf) else [])]
        return times, dqs, checks

    def confirmations(self, n, e, qf=None):
        """Event e's confirmations for the Checklist: {ready, complete, sections: [...], dq: {...}}, or None before the
        portal has worked the event out (no times file yet). qf: the event's quick fixes (qf_history) if known."""
        times, dqs, checks = self._confirm_rows(n, e)
        not_entered = [x for x in checks if x.get("notEntered")]
        checks = [x for x in checks if not x.get("notEntered")]
        if times is None:
            return None
        if qf is None:
            qp = os.path.join(self.sdir(n, "reports"), "Event %02d quick fixes.json" % e)
            qf = self.qf_history(n, e, self._cached("qf", qp, _read_fixes) or []) if os.path.exists(qp) else []
        ticks = self.state["ticks"]
        ready = all(f.get("cleared") or ("S%d:e%d:qf:%s.%s" % (n, e, f["heat"], f["lane"])) in ticks for f in qf)
        st = self.state.get("confirm", {}).get("S%d:e%d" % (n, e), {})
        lines, decided, digests = st.get("lines", {}), st.get("dq", {}), st.get("digest", {})
        watch = "S%d:watchrule" % n in ticks
        by_sec = {k: [] for k, *_ in CONFIRM_SECTIONS}
        no_swim = {k for k, v in (st.get("entries") or {}).items() if v.get("action") == "noswim"}
        for r in times:
            if r.get("ns") or "%s.%s" % (r.get("heat"), r.get("lane")) in no_swim:   # a no-show, or marked as no swim
                continue
            tp, pb, med = _hund(r.get("tp")), _hund(r.get("pb")), _hund(r.get("median"))
            cat = confirm_category(tp, pb, med, sw=[_hund(w.get("time")) for w in r.get("sw") or []])
            if not cat:
                continue
            k = "%s.%s" % (r.get("heat"), r.get("lane"))
            # the SW median to hundredths, as the final time takes it (an even count's thousandths dropped)
            vals = {"tp": r.get("tp") or "", "pb": r.get("pb") or "",
                    "sw": re.sub(r"(\.\d\d)\d+$", r"\1", str(r.get("median") or ""))}
            sec = next(x for x in CONFIRM_SECTIONS if x[0] == cat)
            opts = [o for o in sec[3] if vals[o]]
            default = opts[0] if opts else sec[4]
            snap = "%s|%s|%s|%s" % (vals["tp"], vals["pb"], vals["sw"], cat)
            ln = lines.get(k) or {}
            row = {"h": r.get("heat"), "l": r.get("lane"), "name": r.get("name") or "", "tp": vals["tp"],
                   "pb": vals["pb"], "med": vals["sw"], "final": r.get("final") or "", "dq": bool(r.get("dq")),
                   "doubt": bool(r.get("doubt")),
                   "sw": [[w.get("column"), w.get("time") or "", w.get("written") or "", w.get("confidence") or ""]
                          for w in r.get("sw") or []],
                   "opts": opts, "default": default, "override": cat in OVERRIDE}
            if opts and ln:
                row.update(pick=ln.get("pick"), reason=ln.get("reason") or "", by=ln.get("by"), at=ln.get("at"),
                           stale=ln.get("snap") != snap, all=bool(ln.get("all")),
                           value=ln.get("value") or "", watches=ln.get("watches"))
            elif opts and cat in AUTO_CONFIRM:   # confirmed with the default until another pick is made
                row.update(pick=default, auto=True)
            by_sec[cat].append(row)
        sections = []
        complete = ready
        for key, title, what, options, show in CONFIRM_SECTIONS:
            rows = sorted(by_sec[key], key=lambda x: (int(x["l"] or 0), int(x["h"] or 0)))   # by lane, then heat
            digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["tp"], x["pb"], x["med"]] for x in rows]).encode()).hexdigest()[:12]
            confirmed = sum(1 for x in rows if x.get("pick") and not x.get("stale")) if options else len(rows)
            can = bool(rows) and confirmed == len(rows)
            tick = ticks.get("S%d:e%d:cf:%s" % (n, e, key))
            done = not rows or bool(tick and can and digests.get(key) == digest)
            complete = complete and done
            sections.append({"key": key, "title": title, "what": what, "options": options, "show": show,
                             "count": len(rows), "confirmed": confirmed, "rows": rows, "tick": tick, "can": can,
                             "done": done, "changed": bool(tick and not done)})
        dq_rows = []
        for d in dqs or []:
            k = "%s.%s" % (d.get("heat"), d.get("lane"))
            dc = decided.get(k) or {}
            stale = bool(dc) and dc.get("orig", "") != (d.get("code") or "")
            dq_rows.append({"h": d.get("heat"), "l": d.get("lane"), "name": d.get("name") or "",
                            "infraction": d.get("infraction") or "", "back": d.get("back") or "",
                            "code": d.get("code") or "", "codeText": d.get("codeText") or "", "codeNote": d.get("codeNote") or "",
                            "source": d.get("source") or "", "scan": d.get("scan") or "", "page": d.get("page"),
                            "findings": d.get("findings") or [], "action": dc.get("action") if dc and not stale else None,
                            "newCode": dc.get("code") or "", "reason": dc.get("reason") or "", "by": dc.get("by"),
                            "at": dc.get("at"), "stale": stale})
        dq_rows.sort(key=lambda x: (int(x["h"] or 0), int(x["l"] or 0)))   # by heat, then lane
        digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["code"]] for x in dq_rows]).encode()).hexdigest()[:12]
        decided_n = sum(1 for x in dq_rows if x["action"])
        dq_tick = ticks.get("S%d:e%d:cf:dq" % (n, e))
        can = bool(dq_rows) and decided_n == len(dq_rows)
        dq_done = not dq_rows or bool(dq_tick and can and digests.get("dq") == digest)
        complete = complete and dq_done
        # Other checks: what isn't about the reading (a scratch that swam, several Gen7 races for a heat, the lane
        # sheet and Gen7 disagreeing on a lane): kept as it is, or the result changed with a reason.
        others = st.get("other", {})
        ck_rows = []
        for x in checks:
            k = "%s.%s" % (x.get("heat"), x.get("lane"))
            dc = others.get(k) or {}
            snap = " | ".join(str(c) for c in x.get("checks") or [])
            stale = bool(dc) and dc.get("snap") != snap
            t = x.get("times") or {}
            ck_rows.append({"h": x.get("heat"), "l": x.get("lane"), "name": x.get("name") or "", "checks": x.get("checks") or [],
                            "inFile": x.get("inFile") or "", "tp": t.get("tp") or "", "pb": t.get("pb") or "",
                            "med": re.sub(r"(\.\d\d)\d+$", r"\1", str(t.get("median") or "")), "final": t.get("final") or "",
                            "scans": x.get("scans") or [],
                            "action": dc.get("action") if dc and not stale else None, "status": dc.get("status") or "",
                            "time": dc.get("time") or "", "code": dc.get("code") or "", "reason": dc.get("reason") or "",
                            "by": dc.get("by"), "at": dc.get("at"), "stale": stale})
        ck_rows.sort(key=lambda x: (int(x["h"] or 0), int(x["l"] or 0)))
        ck_digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["checks"]] for x in ck_rows]).encode()).hexdigest()[:12]
        ck_n = sum(1 for x in ck_rows if x["action"])
        ck_tick = ticks.get("S%d:e%d:cf:checks" % (n, e))
        ck_can = bool(ck_rows) and ck_n == len(ck_rows)
        ck_done = not ck_rows or bool(ck_tick and ck_can and digests.get("checks") == ck_digest)
        complete = complete and ck_done
        # Swims not entered: a swimmer swimming a race they aren't entered in (a scratch that swam, an entry added for
        # a confirmed swim): the referee approves it (with a reason), or it is marked as no swim.
        tmap = {"%s.%s" % (r.get("heat"), r.get("lane")): r for r in times}
        decided_ne = st.get("entries", {})
        ne_rows = []
        for x in not_entered:
            k = "%s.%s" % (x.get("heat"), x.get("lane"))
            dc = decided_ne.get(k) or {}
            stale = bool(dc) and dc.get("kind") != x.get("kind")
            t = tmap.get(k) or {}
            ne_rows.append({"h": x.get("heat"), "l": x.get("lane"), "name": x.get("name") or "", "kind": x.get("kind") or "",
                            "text": x.get("text") or "", "noSwim": bool(x.get("noSwim")), "tp": t.get("tp") or "",
                            "pb": t.get("pb") or "", "med": re.sub(r"(\.\d\d)\d+$", r"\1", str(t.get("median") or "")),
                            "final": t.get("final") or "",
                            "action": dc.get("action") if dc and not stale else None, "reason": dc.get("reason") or "",
                            "by": dc.get("by"), "at": dc.get("at"), "stale": stale})
        ne_rows.sort(key=lambda x: (int(x["h"] or 0), int(x["l"] or 0)))
        ne_digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["kind"]] for x in ne_rows]).encode()).hexdigest()[:12]
        ne_n = sum(1 for x in ne_rows if x["action"])
        ne_tick = ticks.get("S%d:e%d:cf:entries" % (n, e))
        ne_can = bool(ne_rows) and ne_n == len(ne_rows)
        ne_done = not ne_rows or bool(ne_tick and ne_can and digests.get("entries") == ne_digest)
        complete = complete and ne_done
        return {"ready": ready, "complete": complete, "sections": sections,
                "entries": {"count": len(ne_rows), "decided": ne_n, "rows": ne_rows, "tick": ne_tick, "can": ne_can,
                            "done": ne_done, "changed": bool(ne_tick and not ne_done)},
                "checks": {"count": len(ck_rows), "decided": ck_n, "rows": ck_rows, "tick": ck_tick, "can": ck_can,
                           "done": ck_done, "changed": bool(ck_tick and not ck_done)},
                "dq": {"count": len(dq_rows), "decided": decided_n, "rows": dq_rows, "tick": dq_tick, "can": can,
                       "done": dq_done, "changed": bool(dq_tick and not dq_done), "known": dqs is not None},
                "digest": digest, "watchrule": watch}

    def confirm_digest(self, n, e):
        """What the merge results depend on from the confirmations: 'open' until the event is fully confirmed, then
        a hash of every pick and DQ decision (so a change made after that writes them again)."""
        c = self.confirmations(n, e)
        if not c or not c["complete"]:
            return "open"
        st = self.state.get("confirm", {}).get("S%d:e%d" % (n, e), {})
        return hashlib.sha1(json.dumps([st.get("lines", {}), st.get("dq", {}), st.get("other", {}), st.get("entries", {})],
                                       sort_keys=True, default=str)
                            .encode()).hexdigest()[:12]

    def confirm_report(self, n, e):
        """Event e's Quick OCR fixes and confirmations as the audit report shows them (audit_report.py
        --confirmations, gala-ocr 1.6.16+): what was flagged and done, and every confirmation with who made it."""
        rep = self.sdir(n, "reports")
        qp = os.path.join(rep, "Event %02d quick fixes.json" % e)
        qf = self.qf_history(n, e, self._cached("qf", qp, _read_fixes) or []) if os.path.exists(qp) else []
        c = self.confirmations(n, e, qf)
        ticks, fixes = self.state["ticks"], self.fixes(n)
        tk = lambda k: ({"by": ticks[k].get("by"), "at": ticks[k].get("at")} if ticks.get(k) else None)  # noqa: E731
        quick = []
        for f in qf:
            if f.get("cleared"):   # no longer flagged: not a Quick OCR fix now
                continue
            fx = fixes.get("%d-%s-%s" % (e, f["heat"], f["lane"])) or {}
            fx = {k: v for k, v in fx.items() if k != "confirmed" and v not in ("", None, [], {})}
            quick.append({"heat": f["heat"], "lane": f["lane"], "inFile": f.get("inFile") or "",
                          "checks": f.get("checks") or [], "tick": tk("S%d:e%d:qf:%s.%s" % (n, e, f["heat"], f["lane"])),
                          "fix": fx})
        out = {"event": e, "quickFixes": quick, "ready": bool(c and c["ready"]), "complete": bool(c and c["complete"]),
               "sections": [], "dq": None, "entries": None, "checks": None}
        if not c:
            return out
        for name in ("dq", "entries", "checks"):
            b = c[name]
            out[name] = {"count": b["count"], "decided": b["decided"], "done": b["done"],
                         "tick": tk("S%d:e%d:cf:%s" % (n, e, name)), "rows": b["rows"]}
        for sec in c["sections"]:
            out["sections"].append({"key": sec["key"], "title": sec["title"], "what": sec["what"],
                                    "options": sec["options"], "show": sec["show"], "count": sec["count"],
                                    "confirmed": sec["confirmed"], "done": sec["done"],
                                    "tick": tk("S%d:e%d:cf:%s" % (n, e, sec["key"])), "rows": sec["rows"]})
        return out

    def _confirm_fix(self, n, e, h, ln, who, **want):
        """Put (a value) or take back (empty) the result fields a confirmation sets in fixes.json (time, status,
        code), leaving everything else in the swim's fix alone. What a confirmation set is kept in its "confirmed"."""
        key = "%d-%d-%d" % (int(e), int(h), int(ln))
        with self.lock:
            d = self.fixes(n)
            f = dict(d.get(key) or {})
            mine = dict(f.get("confirmed") or {})
            for k, v in want.items():
                if k == "reason":
                    continue
                if v:
                    f[k] = mine[k] = v
                elif k in mine:
                    if f.get(k) == mine[k]:
                        f.pop(k, None)
                    mine.pop(k)
            if mine:
                mine["reason"] = want.get("reason") or ""
                f["confirmed"] = mine
                f["by"], f["at"] = str(who or "someone")[:60], time.time()
            else:
                f.pop("confirmed", None)
            if f.get("status") != "DQ":
                f.pop("code", None)
            if any(f.get(k) for k in ("status", "time", "note", "watches", "swimmer", "swimsEvent", "timedIn", "add")):
                f.setdefault("status", "")
                f.setdefault("time", "")
                f.setdefault("note", "")
                f.setdefault("by", str(who or "someone")[:60])
                f.setdefault("at", time.time())
                d[key] = f
            else:
                d.pop(key, None)
            tmp = self.fixes_file(n) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1, sort_keys=True)
            os.replace(tmp, self.fixes_file(n))

    def set_confirm(self, n, e, d, who):
        """A confirmation from the Checklist: {kind: "line", heat, lane, pick, reason} (pick "" takes it back);
        {kind: "dq", heat, lane, action: confirm|withdraw|"", code, reason}; {kind: "section", key, checked}."""
        if n not in self.sessions():
            raise ValueError("no such session")
        e = int(e)
        kind = str(d.get("kind") or "")
        if kind == "section":
            return self.tick("S%d:e%d:cf:%s" % (n, e, str(d.get("key") or "")), bool(d.get("checked")), who)
        c = self.confirmations(n, e)
        if not c:
            raise ValueError("event %d hasn't been worked out yet" % e)
        if not c["ready"] and not (kind == "line" and d.get("preset")):   # preset: a pick given ahead (e.g. by Claude)
            raise ValueError("tick off event %d's Quick OCR fixes first" % e)
        h, ln = int(d.get("heat") or 0), int(d.get("lane") or 0)
        k = "%d.%d" % (h, ln)
        reason = re.sub(r"\s+", " ", str(d.get("reason") or "")).strip()[:300]
        who = str(who or "someone")[:60]
        ev_state = lambda: self.state.setdefault("confirm", {}).setdefault("S%d:e%d" % (n, e), {})  # noqa: E731
        if kind == "all":   # Confirm all: every swim in a section not confirmed yet, with its suggested value
            sec = next((s for s in c["sections"] if s["key"] == str(d.get("key") or "")), None)
            if not sec or not sec["options"]:
                raise ValueError("that section has nothing to confirm swim by swim")
            todo = [r for r in sec["rows"] if r["opts"] and not r.get("auto") and not (r.get("pick") and not r.get("stale"))
                    and not (r.get("stale") and r.get("pick") != r["default"])]   # a changed pick stays for a person
            now, changed = time.time(), []
            with self.lock:
                lines = ev_state().setdefault("lines", {})
                for r in todo:
                    value = {"tp": r["tp"], "pb": r["pb"], "sw": r["med"]}[r["default"]]
                    lines["%s.%s" % (r["h"], r["l"])] = {
                        "pick": r["default"], "reason": "", "value": value, "by": who, "at": now, "all": True,
                        "snap": "%s|%s|%s|%s" % (r["tp"], r["pb"], r["med"], sec["key"])}
                    changed.append((r, value if _hund(value) != _hund(r["final"]) else ""))
                self.save()
            for r, value in changed:   # a time that differs from the audit's goes into the fixes; else none is kept
                self._confirm_fix(n, e, int(r["h"]), int(r["l"]), who, time=value, reason="")
            changed = [(r, v) for r, v in changed if v]
            self.log("Session %d event %d: %s: %d swim%s confirmed with the suggested value (Confirm all)%s" % (
                n, e, sec["title"], len(todo), "" if len(todo) == 1 else "s",
                "; the final time changes for %s" % ", ".join("heat %s lane %s" % (r["h"], r["l"]) for r, _ in changed)
                if changed else ""))
            return {"confirmed": len(todo), "changed": len(changed)}
        if kind == "line":
            row = next((r for s in c["sections"] for r in s["rows"] if "%s.%s" % (r["h"], r["l"]) == k), None)
            sec = next((s for s in c["sections"] for r in s["rows"] if "%s.%s" % (r["h"], r["l"]) == k), None)
            if not row or not row["opts"]:
                raise ValueError("heat %d lane %d has nothing to confirm" % (h, ln))
            pick = str(d.get("pick") or "")
            typed, watches = str(d.get("time") or "").strip(), None
            if pick == "time":   # an override: the SW times edited or deleted (the SW median of what is left), with a reason
                if not row.get("override"):
                    raise ValueError("heat %d lane %d's time can't be overridden here" % (h, ln))
                ok_t = lambda t: _hund(t) is not None and re.fullmatch(r"(\d{1,2}:)?\d{1,2}\.\d{2}", t)  # noqa: E731
                if isinstance(d.get("watches"), dict):
                    watches = {}
                    for col in ("1", "2", "3"):
                        t = str(d["watches"].get(col) or "").strip()
                        if t and not ok_t(t):
                            raise ValueError("SW%s: type the time like 1:05.32 or 35.10, or clear it to delete it" % col)
                        watches[col] = t
                    left = [_hund(t) for t in watches.values() if t]
                    if not left:
                        raise ValueError("keep at least one SW time")
                    was = {str(w[0]): re.sub(r"(\.\d\d)\d+$", r"\1", w[1] or "") for w in row["sw"]}
                    if all(_hund(watches[c]) == _hund(was.get(c, "")) for c in watches):
                        raise ValueError("no SW time was changed: confirm the SW median instead")
                    typed = _hstr(sw_median(left))
                elif not ok_t(typed):
                    raise ValueError("type the time like 1:05.32 or 35.10")
                if not reason:
                    raise ValueError("give the reason for overriding the time")
            elif pick and pick not in row["opts"]:
                raise ValueError("pick one of %s" % ", ".join(PICK_NAME[o] for o in row["opts"]))
            if pick and pick != row["default"] and not reason:
                raise ValueError("give a reason for %s (not %s)" % (PICK_NAME[pick], PICK_NAME[row["default"]]))
            if sec["key"] in AUTO_CONFIRM and pick == row["default"]:
                pick = ""   # back to the default these sections start with: nothing to keep
            value = typed if pick == "time" else {"tp": row["tp"], "pb": row["pb"], "sw": row["med"]}.get(pick, "")
            with self.lock:
                lines = ev_state().setdefault("lines", {})
                if pick:
                    lines[k] = {"pick": pick, "reason": reason, "value": value, "by": who, "at": time.time(),
                                "snap": "%s|%s|%s|%s" % (row["tp"], row["pb"], row["med"], sec["key"])}
                    if watches is not None:
                        lines[k]["watches"] = watches
                    if d.get("preset"):
                        lines[k]["preset"] = True
                else:
                    lines.pop(k, None)
                self.save()
            differs = bool(pick) and _hund(value) != _hund(row["final"])
            self._confirm_fix(n, e, h, ln, who, time=value if differs else "", reason=reason)
            self.log("Session %d event %d heat %d lane %d: %s" % (
                n, e, h, ln, "%s %s confirmed%s%s" % (PICK_NAME[pick], value, " (the final time changes from %s)" % row["final"]
                                                      if differs else "", ": " + reason if reason else "")
                if pick else "time confirmation taken back"))
            return
        if kind == "dq":
            row = next((r for r in c["dq"]["rows"] if "%s.%s" % (r["h"], r["l"]) == k), None)
            if not row:
                raise ValueError("no DQ in heat %d lane %d" % (h, ln))
            action = str(d.get("action") or "")
            code = str(d.get("code") or "").strip()[:6]
            if action not in ("", "confirm", "withdraw"):
                raise ValueError("confirm or withdraw the DQ")
            if action == "confirm" and not code:
                raise ValueError("a DQ needs its code")
            if action == "withdraw" and not reason:
                raise ValueError("give the reason the DQ is withdrawn")
            with self.lock:
                dq = ev_state().setdefault("dq", {})
                if action:
                    dq[k] = {"action": action, "code": code if action == "confirm" else "", "reason": reason,
                             "orig": row["code"], "by": who, "at": time.time()}
                else:
                    dq.pop(k, None)
                self.save()
            if action == "confirm" and (code != row["code"] or row["source"] != "slip"):
                self._confirm_fix(n, e, h, ln, who, status="DQ", code=code, reason=reason)
            elif action == "withdraw":
                self._confirm_fix(n, e, h, ln, who, status="OK", code="", reason=reason)
            else:
                self._confirm_fix(n, e, h, ln, who, status="", code="")
            self.log("Session %d event %d heat %d lane %d: %s" % (
                n, e, h, ln, {"confirm": "DQ %s confirmed" % code, "withdraw": "DQ withdrawn: %s" % reason}.get(action, "DQ decision taken back")))
            return
        if kind == "entry":
            row = next((r for r in c["entries"]["rows"] if "%s.%s" % (r["h"], r["l"]) == k), None)
            if not row:
                raise ValueError("no swim by a swimmer not entered in heat %d lane %d" % (h, ln))
            action = str(d.get("action") or "")
            if action not in ("", "approve", "noswim"):
                raise ValueError("the referee approves it, or it is marked as no swim")
            if action == "approve" and not reason:
                raise ValueError("give the referee's reason for approving it")
            with self.lock:
                ent = ev_state().setdefault("entries", {})
                if action:
                    ent[k] = {"action": action, "reason": reason, "kind": row["kind"], "by": who, "at": time.time()}
                else:
                    ent.pop(k, None)
                self.save()
            self._confirm_fix(n, e, h, ln, who, status="NS" if action == "noswim" else "", reason=reason)
            self.log("Session %d event %d heat %d lane %d: %s" % (
                n, e, h, ln, {"approve": "swim not entered approved by the referee: %s" % reason,
                              "noswim": "swim not entered marked as no swim" + (": " + reason if reason else "")
                              }.get(action, "not-entered decision taken back")))
            return
        if kind == "check":
            row = next((r for r in c["checks"]["rows"] if "%s.%s" % (r["h"], r["l"]) == k), None)
            if not row:
                raise ValueError("no other check for heat %d lane %d" % (h, ln))
            action = str(d.get("action") or "")
            status = str(d.get("status") or "").upper()
            t = str(d.get("time") or "").strip()
            code = str(d.get("code") or "").strip()[:6]
            if action not in ("", "keep", "change"):
                raise ValueError("keep the result or change it")
            if action == "change":
                if status not in ("OK", "NS", "DQ"):
                    raise ValueError("the result must be swam, no-show or DQ")
                if status == "OK" and not _hund(t):
                    raise ValueError("a swim needs its time, like 1:05.32")
                if t and not re.fullmatch(r"(?:\d{1,2}:)?\d{1,2}\.\d{2}", t):
                    raise ValueError("time must look like 1:05.32 or 32.10")
                if status == "DQ" and not code:
                    raise ValueError("a DQ needs its code")
                if not reason:
                    raise ValueError("give the reason the result is changed")
            with self.lock:
                oth = ev_state().setdefault("other", {})
                if action:
                    oth[k] = {"action": action, "status": status if action == "change" else "",
                              "time": t if action == "change" and status != "NS" else "",
                              "code": code if action == "change" and status == "DQ" else "", "reason": reason,
                              "snap": " | ".join(row["checks"]), "by": who, "at": time.time()}
                else:
                    oth.pop(k, None)
                self.save()
            if action == "change":
                self._confirm_fix(n, e, h, ln, who, status=status, time=t if status != "NS" else "",
                                  code=code if status == "DQ" else "", reason=reason)
            else:
                self._confirm_fix(n, e, h, ln, who, status="", time="", code="")
            self.log("Session %d event %d heat %d lane %d: %s" % (
                n, e, h, ln, {"keep": "result kept as it is (%s)" % row["inFile"],
                              "change": "result changed to %s: %s" % (
                                  {"OK": "swam " + t, "NS": "no-show", "DQ": "DQ %s %s" % (code, t)}.get(status, status), reason)
                              }.get(action, "other check taken back")))
            return
        raise ValueError("unknown confirmation")

    def confirm_section(self, n, e, key, checked, who):
        """Tick or untick a confirmation section (S<n>:e<e>:cf:<key>): only when every swim in it is confirmed."""
        c = self.confirmations(n, e)
        if not c:
            raise ValueError("event %d hasn't been worked out yet" % e)
        if key == "dq":
            sec, rows = c["dq"], c["dq"]["rows"]
            digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["code"]] for x in rows]).encode()).hexdigest()[:12]
        elif key == "checks":
            sec, rows = c["checks"], c["checks"]["rows"]
            digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["checks"]] for x in rows]).encode()).hexdigest()[:12]
        elif key == "entries":
            sec, rows = c["entries"], c["entries"]["rows"]
            digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["kind"]] for x in rows]).encode()).hexdigest()[:12]
        else:
            sec = next((s for s in c["sections"] if s["key"] == key), None)
            if not sec:
                raise ValueError("no confirmation section %r" % key)
            rows = sec["rows"]
            digest = hashlib.sha1(json.dumps([[x["h"], x["l"], x["tp"], x["pb"], x["med"]] for x in rows]).encode()).hexdigest()[:12]
        if checked and not c["ready"]:
            raise ValueError("tick off event %d's Quick OCR fixes first" % e)
        if checked and not sec["can"]:
            raise ValueError("confirm every swim in it first" if rows else "nothing to confirm")
        with self.lock:
            dg = self.state.setdefault("confirm", {}).setdefault("S%d:e%d" % (n, e), {}).setdefault("digest", {})
            if checked:
                dg[key] = digest
                self.state["ticks"]["S%d:e%d:cf:%s" % (n, e, key)] = {"by": str(who or "someone")[:60], "at": time.time()}
            else:
                dg.pop(key, None)
                self.state["ticks"].pop("S%d:e%d:cf:%s" % (n, e, key), None)
            self.save()
        title = {"dq": "DQs", "checks": "Other checks", "entries": "Swims not entered"}.get(key) or sec["title"]
        self.log("Session %d event %d: %s %s by %s" % (n, e, title, "confirmed" if checked else "unconfirmed", who or "someone"))

    def tick(self, key, checked, who, not_swum=None):
        """Tick a checklist item. For an event (S1:e105) ticked complete while heats have no Gen7 race, not_swum is the
        list of those heats, confirmed as not swum: the event then counts as having all its races."""
        if not re.fullmatch(r"S\d{1,2}:[\w.:=() \-]{1,200}", key or ""):
            raise ValueError("bad checklist key")
        m = re.fullmatch(r"S(\d{1,2}):e(\d{1,4}):cf:(\w+)", key)
        if m:   # a confirmation section: only once every swim in it is confirmed
            return self.confirm_section(int(m.group(1)), int(m.group(2)), m.group(3), checked, who)
        with self.lock:
            ns = self.state.setdefault("notSwum", {})
            if checked:
                self.state["ticks"][key] = {"by": str(who or "someone")[:60], "at": time.time()}
                heats = sorted({int(h) for h in (not_swum or []) if str(h).isdigit() and 0 < int(h) < 100})
                if heats and re.fullmatch(r"S\d{1,2}:e\d{1,4}", key):
                    ns[key] = {"heats": heats, "by": str(who or "someone")[:60], "at": time.time()}
            else:
                self.state["ticks"].pop(key, None)
                ns.pop(key, None)
            self.save()
        if checked and not_swum and key in self.state.get("notSwum", {}):
            self.log("Event %s ticked complete by %s: heat%s %s confirmed not swum" % (
                key.split(":e")[1], who or "someone", "s" if len(ns[key]["heats"]) > 1 else "",
                ", ".join(map(str, ns[key]["heats"]))))

    def set_auto(self, on):
        with self.lock:
            self.state["auto"] = bool(on)
            self.save()
            self.log("Asking Claude automatically: %s" % ("on" if on else "off"))


def gala_path(root, rel):
    """The real path of rel inside root, or None if it escapes the data folder or doesn't exist."""
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel or any(part in ("", ".", "..") for part in rel.split("/")) or "\x00" in rel:
        return None
    p = os.path.realpath(os.path.join(root, rel))
    r = os.path.realpath(root)
    if not (p == r or p.startswith(r + os.sep)) or not os.path.isfile(p):
        return None
    return p
