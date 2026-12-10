"""
Christmas Tea reservations watch (Nollaig na mBan, Saints & Scholars, Sun 3 Jan 2027).

Reads ONE page, about every 15 minutes, and decides whether Brien needs an email.
It only reads. It never books, clicks, follows links or fills anything in.
Text on the page is treated as information only.

How it remembers things between runs: a small JSON "state" file that the
workflow keeps on its own branch (tea-watch-state), so it never touches main
and can never collide with the Premier League job's daily push.

Usage (the workflow calls these):
  python tea_watch/watch.py decide  STATE_FILE MODE      # MODE: schedule | check | dry-run
  python tea_watch/watch.py sent    STATE_FILE KIND      # after an email really went
  python tea_watch/watch.py test    STATE_FILE           # writes a test email only
  python tea_watch/watch.py heartbeat STATE_FILE         # daily "still watching" email

Outputs (via $GITHUB_OUTPUT): alert=true/false, kind=..., stop=true/false
Email text goes to tea_watch/out_subject.txt and tea_watch/out_body.txt.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser

PAGE = "https://www.saintsandscholars.com/events/christmastea27"
EVENT_DAY = dt.date(2027, 1, 3)          # stop for good after this day
MIN_GAP = dt.timedelta(minutes=10)      # scheduled runs: at most one check per 10 minutes
PACIFIC = dt.timezone(dt.timedelta(hours=-8))   # Dec-Jan is all standard time (PST)
FINAL_KINDS = {"open", "sold_out", "cancelled"}  # after one of these, the job stops
OUT_DIR = os.path.dirname(os.path.abspath(__file__))

SUBJECTS = {
    "open":      "Christmas Tea: reservations are open",
    "changed":   "Christmas Tea: the reservations notice has changed - check the page",
    "sold_out":  "Christmas Tea: sold out",
    "cancelled": "Christmas Tea: cancelled",
    "date":      "Christmas Tea: date changed",
    "broken":    "Christmas Tea: watch can't reach the page",
}

# --------------------------------------------------------------------------
# Reading the page
# --------------------------------------------------------------------------

class PageReader(HTMLParser):
    """Collects visible text lines, links, forms and buttons. Nothing is run."""
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "header", "footer", "tr", "td", "th",
             "time", "span", "a", "button", "option", "label", "dt", "dd"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.parts = []
        self.links = []          # (href, text)
        self._link = None
        self.forms = 0
        self.buttons = []
        self.embeds = []         # src of iframes/scripts (booking widgets)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("iframe", "script", "embed") and a.get("src"):
            self.embeds.append(a["src"].strip())
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a" and a.get("href"):
            self._link = [a["href"].strip(), ""]
        if tag == "form":
            self.forms += 1
        if tag == "button" or (tag == "input" and a.get("type") in ("submit", "button")):
            self.buttons.append((a.get("value") or a.get("aria-label") or "").strip())

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if tag == "a" and self._link:
            self.links.append((self._link[0], " ".join(self._link[1].split())))
            self._link = None
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skip_depth:
            return
        self.parts.append(data)
        if self._link is not None:
            self._link[1] += " " + data

    def lines(self):
        out = []
        for ln in "".join(self.parts).split("\n"):
            ln = " ".join(ln.split())
            if ln and (not out or out[-1] != ln):
                out.append(ln)
        return out


def fetch(url, tries=3):
    """Return (html_text, None) or (None, reason). Read-only GET, no redirects to other sites followed by us."""
    head = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    last = "unknown error"
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=head), timeout=45) as r:
                return r.read(3_000_000).decode("utf-8", "replace"), None
        except urllib.error.HTTPError as e:
            last = "HTTP %s %s" % (e.code, e.reason)
        except Exception as e:  # network, timeout, TLS ...
            last = "%s: %s" % (type(e).__name__, e)
        if i < tries - 1:
            time.sleep(20 * (i + 1))
    return None, last


def norm(s):
    s = html.unescape(s).replace("’", "'").replace("‘", "'").replace("\xa0", " ")
    return " ".join(s.lower().split())


# --------------------------------------------------------------------------
# Deciding what the page says
# --------------------------------------------------------------------------

EVENT_WORDS = re.compile(r"nollaig|women'?s christmas|christmas tea|afternoon tea")
SOON = re.compile(r"reservations? (will )?open soon")
OPEN_WORDS = re.compile(
    r"reservations? (are |is )?(now )?(open|available)\b"
    r"(?!\s*(soon|on\b|at\b|in\b|from\b|starting|beginning|mon|tue|wed|thu|fri|sat|sun"
    r"|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|\d))"
    r"|now (taking|accepting) reservations"
    r"|book (now|here|online|your|a (seat|table|spot))"
    r"|reserve (now|here|online|your|a (seat|table|spot))"
    r"|(buy|get|purchase) (your )?tickets"
    r"|tickets (are )?(now )?(available|on sale)"
    r"|add to cart")
BOOKING_LINK = re.compile(
    r"book|reserv|ticket|rsvp|eventbrite|opentable|resy\.com|exploretock|tock\.com"
    r"|sevenrooms|yelp\.com/reservations|tables\.toasttab|toasttab\.com/.*(event|reserv|ticket)"
    r"|checkout|cart|purchase")
BOOKING_WIDGET = re.compile(
    r"exploretock|tock\.com|opentable|resy\.com|sevenrooms|eventbrite|tables\.toasttab"
    r"|toasttab\.com/.*(event|reserv|ticket)|yelp\.com/reservations|tockify|ticketleap|ticketspice")
SOLD_OUT = re.compile(r"sold out|fully (booked|reserved)|at capacity|no (more )?(seats|tables|spots|space) (left|available|remaining)")
CANCEL = re.compile(r"\b(cancell?ed|postponed|called off)\b")
CANCEL_NOT = re.compile(r"polic|refund|notice|hours|fee|charge|if you|cancell?ation")
CANCEL_HARD = re.compile(r"(event|tea|this|it) (has been |is |was |is being )?(cancell?ed|postponed|called off)")
RESCHEDULE = re.compile(r"reschedul|new date|moved to|has been moved|date change")
JAN3 = re.compile(r"(january|jan\.?)\s+3(rd)?\b,?\s*2027|sunday,?\s+(january|jan\.?)\s+3(rd)?\b|20270103|2027-01-03|0?1/0?3/2027")
PRICE = re.compile(r"\$\s?\d{1,3}(?:,\d{3})*(?:\.\d\d)?")


def read_page(page_html):
    p = PageReader()
    p.feed(page_html)
    lines = p.lines()
    return {
        "lines": lines,
        "text": norm(" \n ".join(lines)),
        "links": [(h, t) for h, t in p.links],
        "forms": p.forms,
        "buttons": [b for b in p.buttons if b],
        "hrefs": norm(" ".join(h for h, _ in p.links)),
        "embeds": sorted(set(p.embeds)),
    }


THIS_EVENT = "/events/christmastea27"


def is_elsewhere(href, count):
    """Links that are about OTHER things on the site: other events (the
    Previous / Next block) and the site menu, which repeats on every page.
    Their wording must never trigger an alert about the tea."""
    h = href.lower().replace("https://www.saintsandscholars.com", "").replace("http://www.saintsandscholars.com", "")
    if h.startswith("/events/") and not h.startswith(THIS_EVENT):
        return True
    internal = h.startswith("/") or h.startswith("#")
    return internal and count >= 2 and not h.startswith(THIS_EVENT)


def analyse(pg, base):
    """Compare today's page with the baseline. Returns a list of (kind, detail lines)."""
    base_lines = set(base.get("lines", []))
    base_links = set(base.get("links", []))
    counts = {}
    for h, _ in pg["links"]:
        counts[h] = counts.get(h, 0) + 1
    ignore_text = [norm(t) for h, t in pg["links"] if t and is_elsewhere(h, counts[h])]
    def ignored(line):
        n = norm(line)
        return any(n in t for t in ignore_text)
    new_lines = [l for l in pg["lines"] if norm(l) not in base_lines and not ignored(l)]
    seen = set()
    new_links = []
    for h, t in pg["links"]:
        if h in base_links or h in seen or is_elsewhere(h, counts[h]):
            continue
        seen.add(h)
        new_links.append((h, t))
    new_text = norm(" \n ".join(new_lines))
    text = pg["text"]

    found = []

    # Sold out / cancelled / date: only on wording that was not already there.
    so = [l for l in new_lines if SOLD_OUT.search(norm(l))]
    if so:
        found.append(("sold_out", so))

    ca = [l for l in new_lines if CANCEL.search(norm(l))
          and (not CANCEL_NOT.search(norm(l)) or CANCEL_HARD.search(norm(l)))]
    if ca:
        found.append(("cancelled", ca))

    jan3_now = bool(JAN3.search(text) or JAN3.search(pg["hrefs"]))
    rs = [l for l in new_lines if RESCHEDULE.search(norm(l))]
    if (base.get("jan3") and not jan3_now) or rs:
        det = rs or ["Sunday, January 3, 2027 no longer appears on the page."]
        found.append(("date", det))

    # Open: a way to book appears, or the "open soon" notice is replaced.
    booking_links = [(h, t) for h, t in new_links if BOOKING_LINK.search(norm(h + " " + t))]
    open_lines = [l for l in new_lines if OPEN_WORDS.search(norm(l))]
    new_forms = pg["forms"] > base.get("forms", 0)
    new_buttons = [b for b in pg["buttons"] if b not in set(base.get("buttons", []))
                   and BOOKING_LINK.search(norm(b))]
    soon_now = bool(SOON.search(text))
    base_embeds = set(base.get("embeds", []))
    widgets = [e for e in pg.get("embeds", []) if e not in base_embeds and BOOKING_WIDGET.search(e.lower())]

    if booking_links or open_lines or new_buttons or widgets or (new_forms and not soon_now):
        det = open_lines[:]
        det += ["Booking link: %s  (%s)" % (h, t or "no text") for h, t in booking_links]
        det += ["New button: %s" % b for b in new_buttons]
        det += ["Booking widget now built into the page: %s" % w for w in widgets]
        if new_forms:
            det.append("A new form has appeared on the page.")
        found.append(("open", det))
    elif base.get("soon") and not soon_now and EVENT_WORDS.search(text):
        found.append(("changed", ['"Reservations will open soon!" is no longer on the page.']
                      + new_lines[:15]))

    return found, new_lines, new_links


def body_for(kind, det, pg, new_lines, new_links, when):
    out = [SUBJECTS[kind], "", "Checked: %s (Pacific)" % when.strftime("%a %d %b %Y, %I:%M %p"), ""]
    out.append("What changed:")
    out += ["  - " + d for d in det] or ["  - (see the page)"]
    prices = sorted(set(m.group(0) for m in PRICE.finditer(" ".join(pg["lines"]))))
    if prices:
        out += ["", "Prices on the page now: " + ", ".join(prices)]
    others = [l for l in new_lines if l not in det][:25]
    if others:
        out += ["", "Other new wording on the page:"] + ["  " + l for l in others]
    if new_links and kind != "open":
        out += ["", "New links on the page:"] + ["  %s  (%s)" % (h, t) for h, t in new_links[:10]]
    out += ["", "Page: " + PAGE, "",
            "Event: Nollaig na mBan, Women's Christmas Afternoon Tea, Saints & Scholars,",
            "Snoqualmie. Sunday Jan 3, 2027, 12-4 PM. Reservation only.",
            "Call the pub: tel:+14252929525  (425) 292-9525",
            "Email the pub: mailto:cheers@saintsandscholars.com", "",
            "This watch only reads the page. It has not booked anything."]
    if kind in FINAL_KINDS:
        out += ["", "The watch has now switched itself off."]
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
# Plumbing
# --------------------------------------------------------------------------

def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save(path, st):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)


def output(**kw):
    p = os.environ.get("GITHUB_OUTPUT")
    for k, v in kw.items():
        print("output: %s=%s" % (k, v))
        if p:
            with open(p, "a") as f:
                f.write("%s=%s\n" % (k, v))


def write_email(subject, body):
    with open(os.path.join(OUT_DIR, "out_subject.txt"), "w", encoding="utf-8") as f:
        f.write(subject)
    with open(os.path.join(OUT_DIR, "out_body.txt"), "w", encoding="utf-8") as f:
        f.write(body)


def now_pacific():
    fake = os.environ.get("TEA_FAKE_NOW")      # for tests only, e.g. 2026-12-10T11:00
    if fake:
        return dt.datetime.fromisoformat(fake).replace(tzinfo=PACIFIC)
    return dt.datetime.now(dt.timezone.utc).astimezone(PACIFIC)


def decide(state_path, mode, page_html=None):
    st = load(state_path)
    st.setdefault("sent", [])
    now = now_pacific()
    today = now.date().isoformat()
    output_default = dict(alert="false", kind="none", stop="false")

    if st.get("done"):
        print("The watch already finished (%s). Nothing to do." % st.get("done"))
        output(**dict(output_default, stop="true"))
        return

    # An email that was decided on but did not go out last time: send it now.
    if st.get("pending") and mode != "dry-run":
        pk = st["pending"]
        print("Resending the %s email that did not go out last time." % pk["kind"])
        write_email(pk["subject"], pk["body"])
        output(alert="true", kind=pk["kind"], stop="false")
        return

    if now.date() > EVENT_DAY:
        print("The tea was on %s. Switching the watch off." % EVENT_DAY)
        st["done"] = "past the event day"
        save(state_path, st)
        output(**dict(output_default, stop="true"))
        return

    if mode == "schedule" and st.get("last_ok"):
        # Scheduled every 15 minutes. If GitHub fires two runs close together
        # (it bunches them up after delays), skip the second one.
        last = dt.datetime.fromisoformat(st["last_ok"])
        if now - last < MIN_GAP:
            print("Checked %d minutes ago. Nothing to do." % ((now - last).seconds // 60))
            output(**output_default)
            return

    if page_html is None:
        page_html, err = fetch(PAGE)
    else:
        err = None
    pg = read_page(page_html) if page_html else None
    if pg is not None and not (EVENT_WORDS.search(pg["text"]) or CANCEL.search(pg["text"])):
        err = "the page loaded but the tea is not on it (it may have been replaced)"
        pg = None

    if pg is None:
        print("Could not read the page: %s" % err)
        if mode == "dry-run":
            output(**output_default)
            return
        fails = sorted(set(st.get("fail_days", []) + [today]))
        st["fail_days"] = fails
        st["last_error"] = err
        out = dict(output_default)
        if len(fails) >= 3 and "broken" not in st["sent"]:
            body = "\n".join([
                SUBJECTS["broken"], "",
                "The watch could not read the page on %d days in a row: %s." % (len(fails), ", ".join(fails)),
                "Last error: %s" % err, "",
                "Please open the page yourself: " + PAGE,
                "If reservations are open, book directly. The watch keeps trying daily.", ""])
            write_email(SUBJECTS["broken"], body)
            st["pending"] = {"kind": "broken", "subject": SUBJECTS["broken"], "body": body}
            out.update(alert="true", kind="broken")
        save(state_path, st)
        output(**out)
        return

    print("Read the page OK: %d lines, %d links, %d forms." % (len(pg["lines"]), len(pg["links"]), pg["forms"]))
    soon_now = bool(SOON.search(pg["text"]))
    jan3_now = bool(JAN3.search(pg["text"]) or JAN3.search(pg["hrefs"]))
    print('"Reservations will open soon" on the page: %s.  Jan 3, 2027 on the page: %s.' % (soon_now, jan3_now))

    base = st.get("baseline")
    if not base:
        base = {"lines": sorted(set(norm(l) for l in pg["lines"])),
                "links": sorted(set(h for h, _ in pg["links"])),
                "forms": pg["forms"], "buttons": pg["buttons"],
                "embeds": pg["embeds"], "soon": soon_now, "jan3": jan3_now,
                "taken": now.isoformat(timespec="minutes")}
        if not soon_now:
            # If the notice is already gone at the first look, don't treat
            # today's page as "normal": compare with an empty baseline instead.
            print("First look and the 'open soon' notice is already gone - checking everything.")
            base = {"lines": [], "links": [], "forms": 0, "buttons": [], "embeds": [], "soon": True, "jan3": True,
                    "taken": "empty"}
        else:
            print("First look: saved today's page as the normal state to compare against.")
        if mode != "dry-run":
            st["baseline"] = base

    if "embeds" not in base:
        base["embeds"] = [e for e in pg["embeds"] if not BOOKING_WIDGET.search(e.lower())]
        if mode != "dry-run":
            st["baseline"] = base

    found, new_lines, new_links = analyse(pg, base)

    if mode == "dry-run":
        print("\n---- what the watch sees (dry run: nothing saved, nothing emailed) ----")
        for l in pg["lines"]:
            print("  |", l)
        print("\n---- links ----")
        for h, t in pg["links"]:
            print("  ->", h, " (", t, ")")
        print("\nForms:", pg["forms"], " Buttons:", pg["buttons"])
        print("\nVerdict against the baseline:", found or "nothing new - no email would be sent")
        output(**output_default)
        return

    st["last_checked"] = today
    st["last_ok"] = now.isoformat(timespec="minutes")
    cbd = st.setdefault("checks_by_day", {})
    cbd[today] = cbd.get(today, 0) + 1
    for d in sorted(cbd)[:-4]:
        del cbd[d]
    st["fail_days"] = []
    st.pop("last_error", None)

    # One email per run at most; most important first. Each kind goes once only.
    order = ["cancelled", "sold_out", "open", "date", "changed"]
    todo = [(k, d) for k, d in sorted(found, key=lambda x: order.index(x[0])) if k not in st["sent"]]
    if not todo:
        print("Nothing new on the page. No email today.")
        save(state_path, st)
        output(**output_default)
        return

    kind, det = todo[0]
    if len(todo) > 1:
        for k, d in todo[1:]:
            det = det + ["Also: " + SUBJECTS[k].split(": ", 1)[1]] + d[:3]
    body = body_for(kind, det, pg, new_lines, new_links, now)
    write_email(SUBJECTS[kind], body)
    st["pending"] = {"kind": kind, "subject": SUBJECTS[kind], "body": body,
                     "also": [k for k, _ in todo[1:]]}
    save(state_path, st)
    print("Email to send: %s" % SUBJECTS[kind])
    output(alert="true", kind=kind, stop="false")


def mark_sent(state_path, kind):
    st = load(state_path)
    st.setdefault("sent", [])
    pend = st.pop("pending", None) or {}
    for k in [kind] + pend.get("also", []):
        if k not in st["sent"]:
            st["sent"].append(k)
    stop = any(k in FINAL_KINDS for k in st["sent"])
    if stop:
        st["done"] = "sent the %s email" % kind
    save(state_path, st)
    print("Recorded: %s email sent." % kind)
    output(stop="true" if stop else "false")


HEARTBEAT_AFTER = dt.time(8, 0)        # the daily "still watching" email, from 8 AM Pacific
STALE = dt.timedelta(hours=3)          # no good check for this long = problem


def heartbeat(state_path):
    """Once a day, say the watch is alive. If this email stops coming, the
    watch itself has stopped (GitHub not running it, or email broken), so
    check the page by hand. Runs even if today's page check crashed."""
    st = load(state_path)
    now = now_pacific()
    today = now.date().isoformat()
    if st.get("done") or now.date() > EVENT_DAY:
        output(beat="false"); return
    if st.get("heartbeat_date") == today or now.time() < HEARTBEAT_AFTER:
        output(beat="false"); return
    last_ok = st.get("last_ok")
    yday = (now.date() - dt.timedelta(days=1)).isoformat()
    n_y = st.get("checks_by_day", {}).get(yday, 0)
    n_t = st.get("checks_by_day", {}).get(today, 0)
    age = now - dt.datetime.fromisoformat(last_ok) if last_ok else None
    when = dt.datetime.fromisoformat(last_ok).strftime("%a %d %b, %I:%M %p") if last_ok else "never"
    if age is None or age > STALE:
        subject = "PROBLEM - Christmas Tea watch has not read the page since %s" % when
        top = ["The watch is running but has NOT been able to read the page since %s." % when,
               "Last error: %s" % st.get("last_error", "none recorded (the check may be crashing)"), "",
               "Until this is fixed, please check the page yourself:"]
    else:
        subject = "Christmas Tea watch: still watching (reservations not open yet)"
        top = ["Still watching. Reservations are not open yet; nothing has changed.",
               "Last successful check: %s (Pacific)." % when,
               "Checks yesterday: %d.  Checks so far today: %d." % (n_y, n_t), "",
               "The page:"]
    body = "\n".join([subject, ""] + top + ["  " + PAGE, "",
        "IF THIS DAILY EMAIL STOPS ARRIVING, the watch itself has stopped (GitHub",
        "not running it, or the email login broken). Check the page by hand and",
        "call the pub if needed: tel:+14252929525  (425) 292-9525.", "",
        "This email comes once a day, after 8 AM, until the watch finishes.", ""])
    write_email(subject, body)
    st["heartbeat_pending"] = today
    save(state_path, st)
    output(beat="true")


def heartbeat_sent(state_path):
    st = load(state_path)
    st["heartbeat_date"] = st.pop("heartbeat_pending", now_pacific().date().isoformat())
    save(state_path, st)


# --------------------------------------------------------------------------
# The pub's daily "Yuletide Calendar" posts (the ones the daily texts link to)
# --------------------------------------------------------------------------
# The texts from the pub link to posts in a blog section of its own site.
# That section has an RSS feed with each post's full text. The tea may be
# announced there before the event page changes, so each run also reads the
# feed and looks for the tea in any post it has not seen before.

FEED = "https://www.saintsandscholars.com/yuletide26?format=rss"
# Not bare "nollaig": in Dec 2026 the calendar's story has a GNOME called Nollaig.
TEA = re.compile(r"nollaig na m\W?ban|women'?s christmas|christmas tea|afternoon tea|christmastea27|tea on (sun|jan)")
BOOKING_SIGNAL = re.compile(OPEN_WORDS.pattern + r"|" + SOLD_OUT.pattern + r"|" + BOOKING_WIDGET.pattern)


def read_feed(xml_text):
    """Return [(title, link, date, text_lines, hrefs)] from the RSS feed."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml_text)
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        date = (it.findtext("pubDate") or "").strip()
        body = it.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or it.findtext("description") or ""
        p = PageReader()
        p.feed(body)
        out.append((title, link, date, p.lines(), [h for h, _ in p.links] + p.embeds))
    return out


def tea_lines(lines, hrefs):
    """Lines of a post that are about the tea, plus a line before and after."""
    hits = []
    for i, l in enumerate(lines):
        if TEA.search(norm(l)):
            for j in range(max(0, i - 1), min(len(lines), i + 2)):
                if lines[j] not in hits:
                    hits.append(lines[j])
    for h in hrefs:
        if "christmastea27" in h.lower() or BOOKING_WIDGET.search(h.lower()):
            hits.append("Link in the post: " + h)
    return hits


def feed_check(state_path, mode, feed_xml=None):
    st = load(state_path)
    st.setdefault("sent", [])
    now = now_pacific()
    off = dict(alert="false", kind="none")
    if st.get("done") or now.date() > EVENT_DAY:
        output(**off); return
    if st.get("pending_feed") and mode != "dry-run":
        pf = st["pending_feed"]
        print("Resending the Yuletide email that did not go out last time.")
        write_email(pf["subject"], pf["body"])
        output(alert="true", kind=pf["kind"]); return
    if feed_xml is None:
        feed_xml, err = fetch(FEED, tries=2)
        if feed_xml is None:
            print("Could not read the Yuletide feed (%s). The event page check is unaffected." % err)
            output(**off); return
    try:
        items = read_feed(feed_xml)
    except Exception as e:
        print("Could not understand the Yuletide feed (%s). The event page check is unaffected." % e)
        output(**off); return
    print("Yuletide feed: %d posts." % len(items))
    seen = st.get("feed_seen")
    first_look = seen is None
    seen = set(seen or [])
    new = [it for it in items if it[1] and it[1] not in seen]
    found = []
    for title, link, date, lines, hrefs in new:
        hits = tea_lines(lines, hrefs)
        print("  %s %s | tea mentioned: %s" % ("NEW " if not first_look else "", title, bool(hits)))
        if hits:
            found.append((title, link, date, hits))
    if mode == "dry-run":
        output(**off); return
    if first_look:
        # Posts already up before the watch started: remember them, don't email.
        st["feed_seen"] = sorted(seen | set(it[1] for it in items if it[1]))
        print("First look at the feed: %d existing posts remembered." % len(st["feed_seen"]))
        save(state_path, st); output(**off); return

    # Posts without the tea: mark seen now. Posts with it: mark seen after the email goes.
    hit_links = set(f[1] for f in found)
    st["feed_seen"] = sorted(seen | set(it[1] for it in new if it[1] not in hit_links))

    # First mention of the tea: always email. After that, only when a post
    # also has a booking signal (open now, book, tickets, sold out, booking link),
    # so a tea listed every day in "upcoming events" doesn't email daily.
    to_send = []
    for f in found:
        signal = any(BOOKING_SIGNAL.search(norm(h)) for h in f[3])
        if "yuletide" not in st["sent"] and "yuletide" not in [k for k, _ in to_send]:
            to_send.append(("yuletide", f))
        elif signal and "yuletide_booking" not in st["sent"]:
            to_send.append(("yuletide_booking", f))
    if not to_send:
        st["feed_seen"] = sorted(set(st["feed_seen"]) | hit_links)
        save(state_path, st); output(**off); return

    kind = to_send[-1][0] if any(k == "yuletide_booking" for k, _ in to_send) else to_send[0][0]
    subject = ("Christmas Tea: booking news in the pub's Yuletide calendar" if kind == "yuletide_booking"
               else "Christmas Tea: mentioned in the pub's Yuletide calendar")
    body = [subject, "", "Checked: %s (Pacific)" % now.strftime("%a %d %b %Y, %I:%M %p"), ""]
    for k, (title, link, date, hits) in to_send:
        body += ["%s  (posted %s)" % (title, date), "What it says about the tea:"]
        body += ["  - " + h for h in hits[:15]]
        body += ["Read the post: " + link.split("?")[0], ""]
    body += ["The tea's own page: " + PAGE,
             "Call the pub: tel:+14252929525  (425) 292-9525", "",
             "This watch only reads the pub's website. It has not booked anything.",
             "The event-page watch keeps running; this does not switch it off.", ""]
    body = "\n".join(body)
    write_email(subject, body)
    st["pending_feed"] = {"kind": kind, "subject": subject, "body": body,
                          "kinds": sorted(set(k for k, _ in to_send)), "links": sorted(hit_links)}
    save(state_path, st)
    print("Email to send: " + subject)
    output(alert="true", kind=kind)


def feed_sent(state_path):
    st = load(state_path)
    pf = st.pop("pending_feed", None) or {}
    st.setdefault("sent", [])
    for k in pf.get("kinds", []):
        if k not in st["sent"]:
            st["sent"].append(k)
    st["feed_seen"] = sorted(set(st.get("feed_seen", [])) | set(pf.get("links", [])))
    save(state_path, st)
    print("Recorded: Yuletide email sent.")


def test_email():
    now = now_pacific()
    body = "\n".join([
        "*** TEST ONLY - reservations are NOT open yet ***", "",
        "This is what a real alert looks like. When reservations open, the",
        "subject will be \"Christmas Tea: reservations are open\" and this part",
        "will list what changed and any booking link found on the page.", "",
        "Tap to check the links work:", "",
        "  The tea page:  " + PAGE,
        "  Call the pub:  tel:+14252929525   (425) 292-9525",
        "  Email the pub: mailto:cheers@saintsandscholars.com", "",
        "Event: Nollaig na mBan, Women's Christmas Afternoon Tea, Saints & Scholars,",
        "Snoqualmie. Sunday Jan 3, 2027, 12-4 PM. Reservation only.", "",
        "Sent %s (Pacific). The watch checks the page about every 15 minutes." % now.strftime("%a %d %b %Y, %I:%M %p"),
        "This watch only reads the page. It never books anything.", ""])
    write_email("TEST - Christmas Tea watch (reservations are not open yet)", body)
    output(alert="true", kind="test", stop="false")


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "decide":
        decide(sys.argv[2], sys.argv[3])
    elif cmd == "sent":
        mark_sent(sys.argv[2], sys.argv[3])
    elif cmd == "feed":
        feed_check(sys.argv[2], sys.argv[3])
    elif cmd == "feed-sent":
        feed_sent(sys.argv[2])
    elif cmd == "heartbeat":
        heartbeat(sys.argv[2])
    elif cmd == "heartbeat-sent":
        heartbeat_sent(sys.argv[2])
    elif cmd == "test":
        test_email()
    else:
        raise SystemExit("unknown command " + cmd)
