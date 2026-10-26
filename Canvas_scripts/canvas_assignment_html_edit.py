#!/usr/bin/env python3
"""
canvas_assignment_html_edit.py

Find-and-replace inside the HTML body (description) of every assignment whose
title contains a keyword, across every course you teach.

Per course:
  1. List assignments whose name contains ASSIGNMENT_KEYWORD.
  2. Run FIND_HTML -> REPLACE_HTML against each one's description.
  3. Back up the original HTML to JSON.
  4. PUT the new HTML back.

Dry run is the default and prints a unified diff of every change it would make.

WHITESPACE
----------
Canvas's rich content editor reformats HTML on save, so the stored markup
rarely matches hand-indented HTML character-for-character. MATCH_MODE defaults
to "loose", which treats any run of whitespace (and &nbsp;) in FIND_HTML as
"one or more whitespace characters", and allows zero-or-more between adjacent
tags. That matches the same markup whether Canvas stored it on one line or
twelve.

  loose   - whitespace-tolerant literal match (default, recommended)
  literal - exact substring match, no tolerance
  regex   - FIND_HTML is treated as a regular expression

If nothing matches, run with --dump to print the real stored HTML for a few
assignments and paste that into FIND_HTML.

QUOTES
------
FIND_HTML and REPLACE_HTML are triple-quoted raw strings, so single quotes,
double quotes, backslashes and & entities inside the HTML need no escaping.
The only sequence you cannot include literally is a run of three double quotes.

Run modes:
  python canvas_assignment_html_edit.py --dump              # show stored HTML, change nothing
  python canvas_assignment_html_edit.py                     # dry run + diffs
  python canvas_assignment_html_edit.py --apply             # execute
  python canvas_assignment_html_edit.py --courses 771 772   # limit to specific courses
  python canvas_assignment_html_edit.py --keyword "Notebook Check"
  python canvas_assignment_html_edit.py --restore FILE --apply   # put the old HTML back

Run --apply against ONE course first and check it in the Canvas UI.
"""

import argparse
import difflib
import json
import os
import re
import sys
import traceback
from datetime import datetime, timezone

import requests

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------

CANVAS_URL = "https://pathwaychristian.instructure.com"

# Prefer an env var so the token stays out of the file:
#   Windows:   set CANVAS_API_TOKEN=.....
#   mac/linux: export CANVAS_API_TOKEN="....."
API_TOKEN = os.environ.get("CANVAS_API_TOKEN", "PASTE_TOKEN_HERE")

# Empty list = every course you teach (see list_courses below).
# Fill it in, or pass --courses, to narrow the run.
COURSE_IDS = []

# Which courses --all-courses picks up.
COURSE_ENROLLMENT_TYPE = "teacher"      # teacher | ta | designer | observer | student
COURSE_STATES = ["available", "unpublished"]   # add "completed" for concluded terms

# Assignments whose title contains this get edited.
ASSIGNMENT_KEYWORD = "Notebook Check"
KEYWORD_CASE_SENSITIVE = False

MATCH_MODE = "loose"          # loose | literal | regex
REPLACE_ALL_OCCURRENCES = True

# If the description already contains this string, the assignment is skipped.
# Keeps the script idempotent -- re-running won't insert the link twice.
# Set to None to disable the guard.
SKIP_IF_CONTAINS = "1IjoRooIgA2VQVPefZLkFQdVnp0yTAFqw6hX_ODjB5Yw"

# --------------------------------------------------------------------------
# THE EDIT
# --------------------------------------------------------------------------
# Raw triple-quoted strings: paste HTML in as-is, quotes and all.

FIND_HTML = r"""
        <p>Submit a minimum of one page from your notebook. The photo of your notebook should demonstrate completeness, neatness and understanding. See the rubric for more details.</p>
"""

REPLACE_HTML = r"""
        <p>Submit a minimum of one page from your notebook. The photo of your notebook should demonstrate completeness, neatness and understanding. See the rubric for more details.</p>
        <p><a class="inline_disabled" href="https://docs.google.com/presentation/d/1IjoRooIgA2VQVPefZLkFQdVnp0yTAFqw6hX_ODjB5Yw/edit?usp=sharing" target="_blank" rel="noopener">Example</a>&nbsp;</p>
"""

# Leading/trailing blank lines above are stripped before use, so the block can
# be laid out readably here.
STRIP_EDGES = True

BACKUP_DIR = "canvas_assignment_backups"

HEADERS = {
    "Authorization": f"Bearer {API_TOKEN}",
    "Accept": "application/json",
}


# --------------------------------------------------------------------------
# LOW-LEVEL HTTP HELPERS
# --------------------------------------------------------------------------

def _check(resp):
    if not resp.ok:
        raise RuntimeError(
            f"Canvas API error {resp.status_code} for {resp.request.method} "
            f"{resp.request.url}\nBody: {resp.text[:1000]}"
        )
    return resp


def canvas_get_paginated(path, params=None):
    """GET with Canvas Link-header pagination. Returns list of all items."""
    url = CANVAS_URL + path
    params = dict(params or {})
    params.setdefault("per_page", 100)
    items = []
    while url:
        resp = _check(requests.get(url, headers=HEADERS, params=params))
        data = resp.json()
        if isinstance(data, list):
            items.extend(data)
        else:
            items.append(data)
        url = None
        params = None
        link = resp.headers.get("Link", "")
        for part in link.split(","):
            part = part.strip()
            m = re.match(r"<([^>]+)>;\s*rel=\"next\"", part)
            if m:
                url = m.group(1)
                break
    return items


def canvas_get(path, params=None):
    resp = _check(requests.get(CANVAS_URL + path, headers=HEADERS, params=params or {}))
    return resp.json()


def canvas_put(path, data):
    resp = _check(requests.put(CANVAS_URL + path, headers=HEADERS, data=data))
    return resp.json()


# --------------------------------------------------------------------------
# COURSE / ASSIGNMENT LOOKUP
# --------------------------------------------------------------------------

def list_courses():
    params = {"enrollment_type": COURSE_ENROLLMENT_TYPE}
    courses = canvas_get_paginated("/api/v1/courses", params=params)
    out = []
    for c in courses:
        if c.get("id") is None:
            continue
        state = c.get("workflow_state")
        if COURSE_STATES and state not in COURSE_STATES:
            continue
        out.append(c)
    return out


def get_all_assignments(course_id):
    return canvas_get_paginated(f"/api/v1/courses/{course_id}/assignments")


def matching_assignments(assignments, keyword):
    needle = keyword if KEYWORD_CASE_SENSITIVE else keyword.lower()
    out = []
    for a in assignments:
        name = a.get("name") or ""
        hay = name if KEYWORD_CASE_SENSITIVE else name.lower()
        if needle in hay:
            out.append(a)
    return out


# --------------------------------------------------------------------------
# MATCHING / REPLACEMENT
# --------------------------------------------------------------------------

# Whitespace in Canvas HTML can be a real space, a newline, or &nbsp;.
_WS = r"(?:\s|&nbsp;|&#160;)"


def build_loose_pattern(find_html):
    """Turn literal HTML into a regex tolerant of Canvas's reformatting.

    Runs of whitespace between two text tokens become "one or more", but
    whitespace sitting between a '>' and a '<' becomes "zero or more", since
    Canvas freely collapses or inserts newlines between tags.
    """
    tokens = re.split(r"\s+", find_html.strip())
    tokens = [t for t in tokens if t]
    if not tokens:
        raise RuntimeError("FIND_HTML is empty.")

    parts = [re.escape(tokens[0])]
    for prev, tok in zip(tokens, tokens[1:]):
        between_tags = prev.endswith(">") and tok.startswith("<")
        parts.append(f"{_WS}*" if between_tags else f"{_WS}+")
        parts.append(re.escape(tok))
    return re.compile("".join(parts))


def build_pattern(find_html, mode):
    if mode == "loose":
        return build_loose_pattern(find_html)
    if mode == "literal":
        return re.compile(re.escape(find_html))
    if mode == "regex":
        return re.compile(find_html, re.DOTALL)
    raise RuntimeError(f"Unknown match mode '{mode}'.")


def apply_edit(html, pattern, replacement, replace_all):
    """Returns (new_html, n_replacements). The replacement is emitted
    literally -- backslashes and \\g in the HTML are not interpreted."""
    count = 0 if replace_all else 1
    new_html, n = pattern.subn(lambda m: replacement, html, count=count)
    return new_html, n


def diff_text(old, new, name):
    return "\n".join(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"{name} (current)", tofile=f"{name} (proposed)",
        lineterm="", n=2,
    ))


# --------------------------------------------------------------------------
# BACKUP / RESTORE
# --------------------------------------------------------------------------

def backup_path(keyword):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", keyword)
    return os.path.join(BACKUP_DIR, f"assignments_{safe}_{ts}.json")


def write_backup(path, payload):
    with open(path, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"\nBackup written: {path}")


def restore_from_backup(path, apply_changes):
    with open(path) as f:
        payload = json.load(f)

    edits = payload.get("edits", [])
    print(f"\n=== RESTORE from {path} ===")
    print(f"  {len(edits)} assignment(s) would be reverted to their original HTML.")
    for e in edits:
        print(f"    [{e['course_id']}/{e['assignment_id']}] {e['name']}")

    if not apply_changes:
        print("  (dry run - pass --apply together with --restore to execute)")
        return

    failures = 0
    for e in edits:
        try:
            canvas_put(
                f"/api/v1/courses/{e['course_id']}/assignments/{e['assignment_id']}",
                {"assignment[description]": e["original_html"]},
            )
            print(f"    Reverted [{e['assignment_id']}] {e['name']}")
        except Exception as ex:
            print(f"    FAILED [{e['assignment_id']}] {e['name']}: {ex}")
            failures += 1
    print(f"  Done. {len(edits) - failures} reverted, {failures} failed.")


# --------------------------------------------------------------------------
# MAIN WORKFLOW
# --------------------------------------------------------------------------

def dump_course(course, keyword):
    cid = course["id"]
    try:
        targets = matching_assignments(get_all_assignments(cid), keyword)
    except Exception as e:
        print(f"\n=== [{cid}] {course.get('name')} -- ERROR: {e}")
        return
    if not targets:
        return
    print(f"\n=== [{cid}] {course.get('name')} ===")
    for a in targets:
        print(f"\n--- [{a['id']}] {a['name']} ---")
        desc = a.get("description")
        if desc is None:
            print("(no description set)")
        else:
            print(desc)


def process_course(course, keyword, pattern, replacement, args, collected):
    cid = course["id"]
    cname = course.get("name") or ""

    assignments = get_all_assignments(cid)
    targets = matching_assignments(assignments, keyword)
    if not targets:
        return

    print(f"\n=== [{cid}] {cname} ===")
    print(f"  {len(targets)} assignment(s) titled like '{keyword}'")

    for a in targets:
        aid = a["id"]
        name = a.get("name") or ""
        html = a.get("description")

        if html is None or not html.strip():
            print(f"    [{aid}] {name}: empty description, skipped.")
            continue

        if SKIP_IF_CONTAINS and SKIP_IF_CONTAINS in html:
            print(f"    [{aid}] {name}: already contains the guard string, skipped.")
            continue

        new_html, n = apply_edit(html, pattern, replacement, REPLACE_ALL_OCCURRENCES)
        if n == 0:
            print(f"    [{aid}] {name}: FIND_HTML not found, skipped.")
            continue
        if new_html == html:
            print(f"    [{aid}] {name}: match found but result is identical, skipped.")
            continue

        print(f"    [{aid}] {name}: {n} replacement(s)")
        if args.show_diff:
            d = diff_text(html, new_html, name)
            print("\n".join("        " + line for line in d.splitlines()))

        record = {
            "course_id": cid,
            "course_name": cname,
            "assignment_id": aid,
            "name": name,
            "replacements": n,
            "original_html": html,
            "new_html": new_html,
        }

        if not args.apply:
            collected.append(record)
            continue

        try:
            canvas_put(f"/api/v1/courses/{cid}/assignments/{aid}",
                       {"assignment[description]": new_html})
            record["status"] = "updated"
            print(f"      Updated.")
        except Exception as e:
            record["status"] = f"FAILED: {e}"
            print(f"      FAILED: {e}")
        collected.append(record)


def main():
    global ASSIGNMENT_KEYWORD, MATCH_MODE

    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="Actually write changes (default is dry run).")
    ap.add_argument("--courses", nargs="+", type=int, default=None,
                    help="Course ids to process. Default: every course you teach.")
    ap.add_argument("--keyword", default=ASSIGNMENT_KEYWORD,
                    help="Edit assignments whose title contains this.")
    ap.add_argument("--mode", default=MATCH_MODE, choices=("loose", "literal", "regex"),
                    help="How FIND_HTML is matched (default: loose).")
    ap.add_argument("--dump", action="store_true",
                    help="Print the stored HTML of matching assignments and exit. "
                         "Use this to craft FIND_HTML.")
    ap.add_argument("--no-diff", dest="show_diff", action="store_false",
                    help="Suppress the per-assignment unified diff.")
    ap.add_argument("--restore", metavar="BACKUP_JSON",
                    help="Revert assignments to the HTML stored in a backup file.")
    args = ap.parse_args()

    ASSIGNMENT_KEYWORD = args.keyword
    MATCH_MODE = args.mode

    if not API_TOKEN or API_TOKEN == "PASTE_TOKEN_HERE" or API_TOKEN.startswith("["):
        sys.exit("Set CANVAS_API_TOKEN in your environment (or edit API_TOKEN) before running.")

    if args.restore:
        restore_from_backup(args.restore, args.apply)
        return

    # Which courses?
    if args.courses:
        courses = [{"id": cid, "name": f"course {cid}"} for cid in args.courses]
    elif COURSE_IDS:
        courses = [{"id": cid, "name": f"course {cid}"} for cid in COURSE_IDS]
    else:
        print("Listing courses...")
        courses = list_courses()
        print(f"  {len(courses)} course(s) found.")

    if args.dump:
        print(f"\nStored HTML for assignments titled like '{ASSIGNMENT_KEYWORD}':")
        for c in courses:
            dump_course(c, ASSIGNMENT_KEYWORD)
        return

    find_html = FIND_HTML.strip("\r\n") if STRIP_EDGES else FIND_HTML
    replacement = REPLACE_HTML.strip("\r\n") if STRIP_EDGES else REPLACE_HTML
    if STRIP_EDGES and MATCH_MODE != "regex":
        find_html = find_html.strip()
        replacement = replacement.strip()

    if not find_html:
        sys.exit("FIND_HTML is empty.")
    if find_html == replacement:
        sys.exit("FIND_HTML and REPLACE_HTML are identical; nothing to do.")

    try:
        pattern = build_pattern(find_html, MATCH_MODE)
    except re.error as e:
        sys.exit(f"Bad pattern in {MATCH_MODE} mode: {e}")

    print(f"Keyword:    '{ASSIGNMENT_KEYWORD}'")
    print(f"Match mode: {MATCH_MODE}")
    print(f"Find:       {len(find_html)} chars, {find_html.count(chr(10)) + 1} line(s)")
    print(f"Replace:    {len(replacement)} chars, {replacement.count(chr(10)) + 1} line(s)")
    if SKIP_IF_CONTAINS:
        print(f"Skip guard: assignments already containing '{SKIP_IF_CONTAINS[:40]}'")

    if not args.apply:
        print("\n*** DRY RUN MODE (no changes will be made). Pass --apply to execute. ***")

    collected = []
    for c in courses:
        try:
            process_course(c, ASSIGNMENT_KEYWORD, pattern, replacement, args, collected)
        except Exception as e:
            print(f"  ERROR in course {c['id']}: {e}")
            traceback.print_exc()

    changed = [r for r in collected if r.get("status") != "skipped"]
    failed = [r for r in collected if str(r.get("status", "")).startswith("FAILED")]

    print(f"\n{'=' * 60}")
    if args.apply:
        print(f"Updated {len(changed) - len(failed)} assignment(s); {len(failed)} failed.")
    else:
        print(f"Would update {len(changed)} assignment(s) across "
              f"{len({r['course_id'] for r in collected})} course(s).")
        print("Re-run with --apply to execute.")

    if collected:
        write_backup(backup_path(ASSIGNMENT_KEYWORD), {
            "canvas_url": CANVAS_URL,
            "keyword": ASSIGNMENT_KEYWORD,
            "match_mode": MATCH_MODE,
            "find_html": find_html,
            "replace_html": replacement,
            "applied": bool(args.apply),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "edits": collected,
        })
        if not args.apply:
            print("(Dry-run backup records the proposed HTML; it is not a rollback point "
                  "until you run with --apply.)")


if __name__ == "__main__":
    main()
