"""thread_messages: the owner's typed messages in one T3 thread, for bin/card.

Why this exists: the thread card quotes the Operator's own words (mission, finish line,
holds) and keeps a review cursor over what they have typed. Both rest on telling
their messages apart from everything else T3 records as a user message: the
resume baton, /compact and wakes are harness sends (creationSource "server"),
and another agent's send arrives as "mcp". Checked against a live T3 server: what
the Operator types is role "user", createdBy "user", creationSource "web"; a delegated
task's result arrives as role "user" with createdBy "agent".

Rule: an owner message is role == "user" and createdBy == "user" with
creationSource not in ("server", "mcp"). "web" (the T3 web or desktop composer)
and "mobile" (the T3 phone app) are the Operator. Any other creationSource (or none) on a
createdBy "user" message is kept with origin_unknown True: shown, never
silently treated as the Operator.

The read: `bin/t3-api.sh thread-messages <id>` first, the messages part of
`thread` (JSON thread.messages[] and page {hasMoreHistory, historyCursor})
without the shell read `thread` adds for run state: the shell is the whole
thread list, and on a box with many threads it made `thread` take seconds
longer, past the 5 s the post-compaction print has. On T3 0.1.x that is the
server's bounded projection, the latest messages only (about a dozen on a long
thread, with hasMoreHistory true). When the caller needs more than that
window holds (load's since, need_first and need_id), `bin/t3-api.sh history`
pages back through the older history: to a time with --until when a time is
enough, else to the start, and at most its page cap (40). The two reads are
merged by message id. has_more becomes False only when the history read
reached the start. When it fails, times out or stops at the cap, the bounded
window is kept, has_more stays True and Window.history_error says why: what lies
before the read is reported, never guessed.

Quote comments: when the Operator selects part of an assistant reply and comments on
it, T3 stores the message text as one or more links
"[Assistant quote](t3-citation://v1/<env>/<thread>/<message>?text=..&start=..
&end=..&prefix=..&suffix=..[&comment=..])" (form-encoded, + for a space; T3's
packages/shared/src/assistantCitations.ts) followed by what they typed. The
quoted assistant text is not their words. readable() turns each link into
'On "<quote>": <comment>' for display; owner_segments() is what they wrote (the
plain text outside the links and each decoded comment) and is all quote_in()
matches against. A link that does not parse stays visible as raw text in the
readable form and is never their words. T3's other inline links (t3-context://
attachments, t3-thread:// mentions) are short labels and are left as they are.

Test seams: CARD_T3_FIXTURE=<file> reads that JSON file (the t3-api.sh thread
and thread-messages output shape) instead of calling T3; CARD_T3_HISTORY_FIXTURE=<file> reads that
JSON file (the t3-api.sh history output shape) and appends the arguments of
each request it stands in for to <file>.requests. With CARD_T3_FIXTURE set and
neither CARD_T3_HISTORY_FIXTURE nor CARD_T3_API set, a history read is refused
rather than reaching a real thread. CARD_T3_API=<path> names the t3-api.sh to
run (default: the one beside this library's bin directory). Standard library
only.
"""

import datetime
import json
import os
import re
import signal
import subprocess
import time
import unicodedata
import urllib.parse

HARNESS_SOURCES = ("server", "mcp")
OWNER_SOURCES = ("web", "mobile")
DEFAULT_TIMEOUT = 15
# A history read pages until it has what the caller needs. Measured through t3-api.sh on a
# long thread: one page about 1.3 s; the 40 page cap about 15 s; a hundred pages about 45 s.
HISTORY_TIMEOUT = 60
KILL_GRACE = 1.0
QUOTE_PREVIEW = 120

# T3's CITATION_LINK: the href has no whitespace and no ')' (the form encoding escapes both).
CITATION_LINK = re.compile(r"\[Assistant quote\]\((t3-citation://v1/[^\s)]+)\)")


class ReadError(Exception):
    """The thread could not be read or did not have the expected shape."""


def parse_time(value):
    """A timezone-aware datetime for an ISO stamp ("...Z" accepted), else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        d = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d


def normalize(text):
    """Whitespace-normalized, NFC text: the form quotes are matched in."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text or "")).strip()


# --- quote comments (t3-citation links) ----------------------------------------------

def parse_citation(href):
    """{"text", "comment" (or None)} for a t3-citation href T3 would accept, else None.

    Mirrors parseAssistantCitationHref: exactly three path parts, the five required
    keys once each, comment at most once and nothing else, start and end digits."""
    prefix = "t3-citation://v1/"
    if not href.startswith(prefix):
        return None
    path, sep, query = href[len(prefix):].partition("?")
    if not sep or "#" in query or len(path.split("/")) != 3:
        return None
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict")
    except (ValueError, UnicodeDecodeError):
        return None
    values = {}
    for key, value in pairs:
        values.setdefault(key, []).append(value)
    required = ("text", "start", "end", "prefix", "suffix")
    if set(values) - set(required) - {"comment"} or any(len(values.get(k, ())) != 1 for k in required):
        return None
    if len(values.get("comment", ())) > 1:
        return None
    if not all(re.match(r"^\d{1,16}$", values[k][0]) for k in ("start", "end")):
        return None
    return {"text": values["text"][0], "comment": values["comment"][0] if "comment" in values else None}


def _pieces(text):
    """The message text as [(kind, value)]: ("plain", str), ("cite", {text, comment}), ("raw", str)."""
    out, pos = [], 0
    text = text or ""
    for match in CITATION_LINK.finditer(text):
        if match.start() > pos:
            out.append(("plain", text[pos:match.start()]))
        cite = parse_citation(match.group(1))
        out.append(("cite", cite) if cite is not None else ("raw", match.group(0)))
        pos = match.end()
    if pos < len(text):
        out.append(("plain", text[pos:]))
    return out


def _preview(text, limit=QUOTE_PREVIEW):
    flat = normalize(text)
    return flat if len(flat) <= limit else flat[:limit].rstrip() + "..."


def readable(text):
    """The message as the Operator sees it: each quote comment as 'On "<quote>": <comment>', a quote
    without a comment as '[Assistant quote: "<quote>"]', an unparseable link as its raw
    text, and the plain text around them unchanged."""
    parts = []
    for kind, value in _pieces(text):
        if kind == "cite":
            quote = _preview(value["text"])
            if value["comment"] is None:
                parts.append('[Assistant quote: "%s"]' % quote)
            else:
                parts.append('On "%s": %s' % (quote, value["comment"]))
            parts.append("\n")
        else:
            parts.append(value)
    return "".join(parts).strip()


def owner_segments(text):
    """What the Operator wrote in TEXT, as separate pieces: the plain text outside quote links and
    each decoded comment. The quoted assistant text and any unparseable link are left out."""
    segs = []
    for kind, value in _pieces(text):
        if kind == "plain" and normalize(value):
            segs.append(value)
        elif kind == "cite" and value["comment"] is not None and normalize(value["comment"]):
            segs.append(value["comment"])
    return segs


def own_text(text):
    """the Operator's own words in TEXT joined into one string (for display and seeding)."""
    return "\n".join(owner_segments(text))


def quote_in(quote, text):
    """True when QUOTE (whitespace-normalized) occurs inside one piece of the Operator's own words
    in the raw message TEXT. Quoted assistant text never satisfies it."""
    q = normalize(quote)
    return bool(q) and any(q in normalize(seg) for seg in owner_segments(text))


# --- reads ---------------------------------------------------------------------------

def _api_path():
    override = os.environ.get("CARD_T3_API")
    if override:
        return override
    here = os.path.dirname(os.path.realpath(__file__))
    return os.path.join(os.path.dirname(here), "t3-api.sh")


def _run_api(args, timeout, label):
    """stdout of `bash t3-api.sh ARGS`, or ReadError. On a timeout the whole process group
    gets SIGTERM (bash runs t3-api.sh's EXIT trap, which removes its token config) and
    SIGKILL after KILL_GRACE seconds."""
    api = _api_path()
    if not os.path.isfile(api):
        raise ReadError("t3-api.sh not found at %s" % api)
    if timeout <= 0:
        raise ReadError("no time was left for t3-api.sh %s" % label)
    try:
        proc = subprocess.Popen(["bash", api] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True, start_new_session=True)
    except OSError as exc:
        raise ReadError("cannot run t3-api.sh: %s" % (exc.strerror or exc))
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_group(proc)
        raise ReadError("t3-api.sh %s did not finish within %ss" % (label, _secs(timeout)))
    if proc.returncode != 0:
        detail = (err or "").strip().splitlines()
        raise ReadError("t3-api.sh %s exited %d%s" % (label, proc.returncode,
                                                     (": " + detail[-1][:200]) if detail else ""))
    return out


def _stop_group(proc):
    for sig, wait in ((signal.SIGTERM, KILL_GRACE), (signal.SIGKILL, KILL_GRACE)):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
        try:
            proc.communicate(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _secs(value):
    return ("%.1f" % value).rstrip("0").rstrip(".")


def _json_object(text, what):
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise ReadError("the %s is not JSON: %s" % (what, exc))
    if not isinstance(doc, dict):
        raise ReadError("the %s is not a JSON object" % what)
    return doc


def read_raw(thread_id, timeout=DEFAULT_TIMEOUT):
    """The t3-api.sh thread-messages JSON for THREAD_ID (or the fixture). Raises ReadError."""
    fixture = os.environ.get("CARD_T3_FIXTURE")
    if fixture:
        try:
            with open(fixture, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            raise ReadError("cannot read the T3 fixture %s: %s" % (fixture, exc.strerror or exc))
    else:
        text = _run_api(["thread-messages", thread_id], timeout, "thread-messages")
    return _json_object(text, "thread read")


def read_history(thread_id, until=None, timeout=HISTORY_TIMEOUT):
    """The t3-api.sh history JSON for THREAD_ID (or the history fixture). Raises ReadError."""
    args = ["history", thread_id] + (["--until", until] if until else [])
    fixture = os.environ.get("CARD_T3_HISTORY_FIXTURE")
    if fixture:
        try:
            with open(fixture + ".requests", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(args) + "\n")
            with open(fixture, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            raise ReadError("cannot read the T3 history fixture %s: %s" % (fixture, exc.strerror or exc))
    elif os.environ.get("CARD_T3_FIXTURE") and not os.environ.get("CARD_T3_API"):
        raise ReadError("the T3 fixture is set without a history fixture, so the older history was not read")
    else:
        text = _run_api(args, timeout, "history")
    doc = _json_object(text, "history read")
    if doc.get("threadId") != thread_id:
        raise ReadError("the history read is for another thread (%r)" % (doc.get("threadId"),))
    if not isinstance(doc.get("messages"), list) or not all(isinstance(m, dict) for m in doc["messages"]):
        raise ReadError("the history read has no list of message objects")
    if not isinstance(doc.get("reachedStart"), bool):
        raise ReadError("the history read does not say whether it reached the start")
    return doc


# --- the window ----------------------------------------------------------------------

class Message(dict):
    """One owner message: id, at (the createdAt string), text (raw, as T3 stores it),
    readable (quote links rendered), source, origin_unknown."""


def owner_message(m):
    """A Message for an owner message in the owner sense above, or None for anything else. Raises
    ReadError for a user message without an id."""
    if m.get("role") != "user" or m.get("createdBy") != "user":
        return None
    source = m.get("creationSource")
    if source in HARNESS_SOURCES:
        return None
    if not isinstance(m.get("id"), str) or not m["id"]:
        raise ReadError("a user message has no id")
    text = m.get("text") if isinstance(m.get("text"), str) else ""
    return Message(id=m["id"], at=m.get("createdAt"), text=text, readable=readable(text), source=source,
                   origin_unknown=source not in OWNER_SOURCES)


class Window:
    """What the reads returned.

    owner          owner messages, oldest first, origin_unknown flagged
    has_more       older history exists that was not read
    cursor         page.historyCursor of the bounded read (opaque; t3-api.sh history follows it)
    earliest_at    the time of the oldest item of ANY kind read, or None for an empty read:
                   the start of what was seen
    total          messages of any role in the bounded read plus user messages from history
    ids            every message id read (any role), so a caller can tell "not the Operator's" from
                   "not read"
    history_pages  pages the history read took (0 when it did not run)
    history_error  one clause on why older history is still missing (failed, timed out, page
                   cap), or None
    history_failed the older read failed instead of stopping at its page cap
    """

    def __init__(self, owner, has_more, cursor, earliest_at, total, ids=()):
        self.owner = owner
        self.has_more = has_more
        self.cursor = cursor
        self.earliest_at = earliest_at
        self.total = total
        self.ids = set(ids)
        self.history_pages = 0
        self.history_error = None
        self.history_failed = False

    def gap_reason(self):
        """One clause on why the read does not reach the thread's start."""
        return self.history_error or "T3 returned only the latest messages and the older history was not read"

    def find(self, message_id):
        for m in self.owner:
            if m["id"] == message_id:
                return m
        return None

    def first(self):
        """The thread's first owner message, or (None, reason) when it cannot be
        known from this read. Returns (message, None) on success."""
        if self.has_more:
            return None, "the thread's first message is not readable: %s" % self.gap_reason()
        if not self.owner:
            return None, "the thread has no message from the Operator yet"
        m = self.owner[0]
        if m.get("origin_unknown"):
            return None, "the earliest user message has an unknown origin (creationSource %r)" % m.get("source")
        return m, None

    def covers(self, stamp):
        """True when every message created after STAMP is in this read: the read is
        the whole thread, or STAMP is at or after the oldest message read."""
        if not self.has_more:
            return True
        when = parse_time(stamp)
        start = parse_time(self.earliest_at)
        return when is not None and start is not None and when >= start

    def after(self, stamp):
        """Owner messages created strictly after STAMP (all of them when STAMP is empty)."""
        when = parse_time(stamp)
        if when is None:
            return list(self.owner)
        return [m for m in self.owner if parse_time(m["at"]) > when]

    def merge_history(self, doc):
        """Fold one t3-api.sh history answer in: owner messages by id without duplicates,
        the earliest time, and has_more False only when the read reached the start."""
        known = {m["id"] for m in self.owner}
        added = 0
        for m in doc["messages"]:
            if parse_time(m.get("createdAt")) is None:
                raise ReadError("a history message has no readable createdAt (%r)" % (m.get("id"),))
            if isinstance(m.get("id"), str):
                self.ids.add(m["id"])
            added += 1
            item = owner_message(dict(m, role="user"))
            if item is not None and item["id"] not in known:
                known.add(item["id"])
                self.owner.append(item)
        self.owner.sort(key=lambda x: parse_time(x["at"]))
        self.total += added
        early = doc.get("earliestAt")
        if parse_time(early) is not None and (self.earliest_at is None or
                                              parse_time(early) < parse_time(self.earliest_at)):
            self.earliest_at = early
        pages = doc.get("pages")
        self.history_pages = pages if isinstance(pages, int) else 0
        if doc["reachedStart"]:
            self.has_more = False
            self.history_error = None
        elif doc.get("stopped") == "max-pages":
            self.history_error = "the older history read stopped at its cap of %s pages, short of the thread's start" \
                % pages
        elif doc.get("stopped") != "until":
            self.history_error = "the older history read stopped short of the thread's start (%s)" % doc.get("stopped")


def window_from(doc, thread_id):
    thread = doc.get("thread")
    if not isinstance(thread, dict):
        raise ReadError("the thread read has no thread object")
    tid = thread.get("id")
    if tid is not None and tid != thread_id:
        raise ReadError("the thread read is for another thread (%s)" % tid)
    messages = thread.get("messages")
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        raise ReadError("thread.messages is not a list of objects")
    page = doc.get("page") if isinstance(doc.get("page"), dict) else {}
    has_more = page.get("hasMoreHistory") is True
    owner = []
    earliest = None
    ids = []
    for m in messages:
        at = m.get("createdAt")
        when = parse_time(at)
        if when is None:
            raise ReadError("a message has no readable createdAt (%r)" % (m.get("id"),))
        if earliest is None or when < parse_time(earliest):
            earliest = at
        if isinstance(m.get("id"), str):
            ids.append(m["id"])
        item = owner_message(m)
        if item is not None:
            owner.append(item)
    owner.sort(key=lambda x: parse_time(x["at"]))
    return Window(owner, has_more, page.get("historyCursor"), earliest, len(messages), ids)


def _history_until(window, since, need_first, need_id):
    """(read it, the --until time or None). None means: page to the start."""
    if not window.has_more:
        return False, None
    if need_first:
        return True, None
    if need_id is not None and need_id not in window.ids:
        return True, None
    if since is not None:
        if since and window.covers(since):
            return False, None
        return True, (since or None)
    return False, None


def load(thread_id, timeout=DEFAULT_TIMEOUT, since=None, need_first=False, need_id=None, budget=None):
    """The Window for THREAD_ID, paged back as far as the caller needs. Raises ReadError
    only when the bounded read fails; a failed history read is carried in history_error.

    since       the caller needs every owner message after this time ("" means all of them)
    need_first  the caller needs the thread's first message
    need_id     the caller needs the message with this id (paging stops at the start or the cap)
    budget      seconds for both reads together (the post-compaction print); without it the
                bounded read gets TIMEOUT and the history read HISTORY_TIMEOUT
    """
    start = time.monotonic()
    window = window_from(read_raw(thread_id, budget if budget is not None else timeout), thread_id)
    wanted, until = _history_until(window, since, need_first, need_id)
    if not wanted:
        return window
    left = HISTORY_TIMEOUT if budget is None else budget - (time.monotonic() - start)
    try:
        window.merge_history(read_history(thread_id, until, left))
    except ReadError as exc:
        window.history_error = "the older history could not be read (%s)" % exc
        window.history_failed = True
    return window
