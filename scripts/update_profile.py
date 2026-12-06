#!/usr/bin/env python3
"""Regenerate the dynamic parts of the profile README.

Reads the GitHub API (GraphQL + REST) and rewrites:
  * README.md sections between <!-- NAME:START --> / <!-- NAME:END --> markers
  * assets/stats-month.svg, assets/stats-alltime.svg, assets/pin-*.svg

Standard library only. Needs GITHUB_TOKEN in the environment. Every number
counts public repositories only, whichever token is used.
"""

from __future__ import annotations

import base64
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
ASSETS = ROOT / "assets"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
USER = os.environ.get("PROFILE_USER", "vrlegacy")
NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
API = "https://api.github.com"

# Languages that are build/template noise rather than something written.
NOISE_LANGS = {"Mako", "Procfile", "Batchfile", "Makefile", "CMake", "Dockerfile", "PowerShell"}


# --------------------------------------------------------------------------- API

def _request(url: str, body: dict | None = None) -> dict | list:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET")
    req.add_header("Authorization", f"Bearer {TOKEN}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "profile-readme-updater")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504) or (e.code == 403 and "rate" in e.reason.lower()):
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"giving up on {url}")


def gql(query: str, **variables) -> dict:
    out = _request(f"{API}/graphql", {"query": query, "variables": variables})
    if out.get("errors"):
        raise RuntimeError(json.dumps(out["errors"], indent=2))
    return out["data"]


def rest(path: str):
    return _request(f"{API}{path}")


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ data: repos

REPO_FIELDS = """
  name nameWithOwner url description isPrivate isFork isArchived pushedAt
  stargazerCount forkCount
  primaryLanguage { name color }
  languages(first: 20, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name color } } }
  defaultBranchRef { name }
"""


def fetch_user() -> dict:
    q = """query($login: String!) { user(login: $login) {
      id login name createdAt
      pinnedItems(first: 6, types: REPOSITORY) { nodes { ... on Repository { %s } } }
      contributionsCollection { contributionYears }
    } }""" % REPO_FIELDS
    return gql(q, login=USER)["user"]


def fetch_owned_repos() -> list[dict]:
    q = """query($login: String!, $after: String) { user(login: $login) {
      repositories(first: 100, after: $after, ownerAffiliations: OWNER, isFork: false,
                   orderBy: {field: PUSHED_AT, direction: DESC}) {
        pageInfo { hasNextPage endCursor }
        nodes { %s }
      } } }""" % REPO_FIELDS
    repos, after = [], None
    while True:
        page = gql(q, login=USER, after=after)["user"]["repositories"]
        repos += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return repos
        after = page["pageInfo"]["endCursor"]


# ---------------------------------------------------------- data: contributions

def _contrib_query(extra: str) -> str:
    return """query($login: String!, $from: DateTime!, $to: DateTime!, $after: String) { user(login: $login) {
      contributionsCollection(from: $from, to: $to) { %s } } }""" % extra


def _paged(field: str, node: str, start: dt.datetime, end: dt.datetime) -> list[dict]:
    q = _contrib_query("%s(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { %s } }"
                       % (field, node))
    out, after = [], None
    while True:
        conn = gql(q, login=USER, after=after, **{"from": iso(start), "to": iso(end)})[
            "user"]["contributionsCollection"][field]
        out += conn["nodes"]
        if not conn["pageInfo"]["hasNextPage"]:
            return out
        after = conn["pageInfo"]["endCursor"]


def fetch_period(start: dt.datetime, end: dt.datetime) -> dict:
    """Public-only activity between start and end (at most one year apart).

    The contribution calendar mixes in private contributions when the profile
    shows them, so everything here is rebuilt from individual contributions in
    public repositories instead.
    """
    by_repo_q = _contrib_query("""commitContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner name owner { login } isPrivate url
          languages(first: 20, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name color } } } }
        contributions(first: 100, after: $after) { totalCount pageInfo { hasNextPage endCursor }
          nodes { occurredAt commitCount } } }""")
    span = {"from": iso(start), "to": iso(end)}
    first = gql(by_repo_q, login=USER, after=None, **span)["user"]["contributionsCollection"][
        "commitContributionsByRepository"]
    days: Counter = Counter()
    repos, commits = [], 0
    for i, item in enumerate(first):
        if item["repository"]["isPrivate"]:
            continue
        repos.append(item)
        conn = item["contributions"]
        while True:
            for n in conn["nodes"]:
                days[n["occurredAt"][:10]] += n["commitCount"]
                commits += n["commitCount"]
            if not conn["pageInfo"]["hasNextPage"]:
                break
            conn = gql(by_repo_q, login=USER, after=conn["pageInfo"]["endCursor"], **span)[
                "user"]["contributionsCollection"]["commitContributionsByRepository"][i]["contributions"]

    counts = {}
    for field, node in [
        ("pullRequestContributions", "occurredAt pullRequest { repository { isPrivate } }"),
        ("issueContributions", "occurredAt issue { repository { isPrivate } }"),
        ("pullRequestReviewContributions", "occurredAt pullRequestReview { repository { isPrivate } }"),
        ("repositoryContributions", "occurredAt repository { isPrivate }"),
    ]:
        public = []
        for n in _paged(field, node, start, end):
            target = n.get("repository") or next(v for k, v in n.items() if k != "occurredAt")["repository"]
            if not target["isPrivate"]:
                public.append(n)
                days[n["occurredAt"][:10]] += 1
        counts[field] = len(public)
    return {
        "commits": commits, "prs": counts["pullRequestContributions"],
        "issues": counts["issueContributions"], "reviews": counts["pullRequestReviewContributions"],
        "contributions": sum(days.values()), "days": days, "by_repo": repos,
    }


def line_changes(owner: str, name: str, since: dt.datetime, author_id: str) -> tuple[int, int, int]:
    """(additions, deletions, commits) on the default branch since `since`, merges excluded."""
    q = """query($owner: String!, $name: String!, $since: GitTimestamp!, $author: ID!, $after: String) {
      repository(owner: $owner, name: $name) { defaultBranchRef { target { ... on Commit {
        history(first: 100, after: $after, since: $since, author: {id: $author}) {
          pageInfo { hasNextPage endCursor }
          nodes { additions deletions parents { totalCount } }
        } } } } } }"""
    adds = dels = n = 0
    after = None
    while True:
        repo = gql(q, owner=owner, name=name, since=iso(since), author=author_id, after=after)["repository"]
        ref = (repo or {}).get("defaultBranchRef")
        if not ref:
            return adds, dels, n
        hist = ref["target"]["history"]
        for c in hist["nodes"]:
            if c["parents"]["totalCount"] > 1:
                continue
            adds += c["additions"]
            dels += c["deletions"]
            n += 1
        if not hist["pageInfo"]["hasNextPage"]:
            return adds, dels, n
        after = hist["pageInfo"]["endCursor"]


# ------------------------------------------------------- framework detection

# dependency name (or prefix ending in "/") -> canonical tech key
DEP_MAP = {
    # JavaScript / TypeScript
    "react": "React", "next": "Next.js", "vite": "Vite", "tailwindcss": "Tailwind CSS",
    "@mui/material": "MUI", "@radix-ui/": "Radix UI", "framer-motion": "Framer Motion",
    "motion": "Framer Motion", "gsap": "GSAP", "three": "Three.js",
    "@tanstack/react-query": "TanStack Query", "react-router": "React Router",
    "react-router-dom": "React Router", "leaflet": "Leaflet", "recharts": "Recharts",
    "express": "Express", "mongoose": "MongoDB", "mongodb": "MongoDB",
    "@livekit/": "LiveKit", "livekit-client": "LiveKit", "@auth0/": "Auth0",
    "vitest": "Vitest", "jest": "Jest", "eslint": "ESLint", "socket.io": "Socket.IO",
    "@supabase/supabase-js": "Supabase", "firebase": "Firebase", "prisma": "Prisma",
    "redux": "Redux", "@reduxjs/toolkit": "Redux", "vue": "Vue.js", "svelte": "Svelte",
    "electron": "Electron", "openai": "OpenAI", "@anthropic-ai/sdk": "Claude API",
    "@google/generative-ai": "Gemini", "@google/genai": "Gemini",
    # Python
    "fastapi": "FastAPI", "flask": "Flask", "django": "Django", "sqlalchemy": "SQLAlchemy",
    "psycopg": "PostgreSQL", "psycopg2": "PostgreSQL", "psycopg2-binary": "PostgreSQL",
    "asyncpg": "PostgreSQL", "redis": "Redis", "pydantic": "Pydantic", "pytest": "Pytest",
    "torch": "PyTorch", "tensorflow": "TensorFlow", "keras": "TensorFlow",
    "opencv-python": "OpenCV", "opencv-python-headless": "OpenCV", "numpy": "NumPy",
    "pandas": "pandas", "scikit-learn": "scikit-learn", "google-generativeai": "Gemini",
    "google-genai": "Gemini", "anthropic": "Claude API", "livekit-agents": "LiveKit",
    "livekit-api": "LiveKit", "python-telegram-bot": "Telegram Bots", "sentry-sdk": "Sentry",
    "ruff": "Ruff", "streamlit": "Streamlit", "langchain": "LangChain",
}

# tech key -> (group, simple-icons slug or "", badge colour)
TECH = {
    "React": ("Frontend", "react", "149ECA"), "Next.js": ("Frontend", "nextdotjs", "000000"),
    "Vite": ("Frontend", "vite", "646CFF"), "Tailwind CSS": ("Frontend", "tailwindcss", "06B6D4"),
    "MUI": ("Frontend", "mui", "007FFF"), "Radix UI": ("Frontend", "radixui", "161618"),
    "Framer Motion": ("Frontend", "framer", "0055FF"), "GSAP": ("Frontend", "greensock", "0AE448"),
    "Three.js": ("Frontend", "threedotjs", "000000"), "TanStack Query": ("Frontend", "reactquery", "FF4154"),
    "React Router": ("Frontend", "reactrouter", "CA4245"), "Leaflet": ("Frontend", "leaflet", "199900"),
    "Recharts": ("Frontend", "", "22B5BF"), "Redux": ("Frontend", "redux", "764ABC"),
    "Vue.js": ("Frontend", "vuedotjs", "4FC08D"), "Svelte": ("Frontend", "svelte", "FF3E00"),
    "Express": ("Backend", "express", "000000"), "FastAPI": ("Backend", "fastapi", "009688"),
    "Flask": ("Backend", "flask", "000000"), "Django": ("Backend", "django", "092E20"),
    "Pydantic": ("Backend", "pydantic", "E92063"), "Socket.IO": ("Backend", "socketdotio", "010101"),
    "LiveKit": ("Backend", "", "1F1F1F"), "Auth0": ("Backend", "auth0", "EB5424"),
    "Telegram Bots": ("Backend", "telegram", "26A5E4"),
    "PostgreSQL": ("Data", "postgresql", "4169E1"), "MongoDB": ("Data", "mongodb", "47A248"),
    "Redis": ("Data", "redis", "FF4438"), "SQLAlchemy": ("Data", "sqlalchemy", "D71F00"),
    "Supabase": ("Data", "supabase", "3FCF8E"), "Firebase": ("Data", "firebase", "DD2C00"),
    "Prisma": ("Data", "prisma", "2D3748"),
    "PyTorch": ("AI / ML", "pytorch", "EE4C2C"), "TensorFlow": ("AI / ML", "tensorflow", "FF6F00"),
    "OpenCV": ("AI / ML", "opencv", "5C3EE8"), "NumPy": ("AI / ML", "numpy", "013243"),
    "pandas": ("AI / ML", "pandas", "150458"), "scikit-learn": ("AI / ML", "scikitlearn", "F7931E"),
    "Gemini": ("AI / ML", "googlegemini", "8E75B2"), "Claude API": ("AI / ML", "claude", "D97757"),
    "OpenAI": ("AI / ML", "", "412991"), "LangChain": ("AI / ML", "langchain", "1C3C3C"),
    "Streamlit": ("AI / ML", "streamlit", "FF4B4B"), "Jupyter": ("AI / ML", "jupyter", "F37626"),
    "Android": ("Mobile & desktop", "android", "34A853"),
    "Jetpack Compose": ("Mobile & desktop", "jetpackcompose", "4285F4"),
    "SwiftUI": ("Mobile & desktop", "swift", "F05138"), "Electron": ("Mobile & desktop", "electron", "47848F"),
    "Docker": ("Tooling", "docker", "2496ED"), "GitHub Actions": ("Tooling", "githubactions", "2088FF"),
    "Vercel": ("Tooling", "vercel", "000000"), "Vitest": ("Tooling", "vitest", "6E9F18"),
    "Jest": ("Tooling", "jest", "C21325"), "ESLint": ("Tooling", "eslint", "4B32C3"),
    "Sentry": ("Tooling", "sentry", "362D59"), "Ruff": ("Tooling", "ruff", "261230"),
}
GROUP_ORDER = ["Frontend", "Backend", "Data", "AI / ML", "Mobile & desktop", "Tooling"]

LANG_BADGE = {
    "Kotlin": ("kotlin", "7F52FF"), "TypeScript": ("typescript", "3178C6"),
    "JavaScript": ("javascript", "F7DF1E"), "Python": ("python", "3776AB"),
    "Swift": ("swift", "F05138"), "C": ("c", "A8B9CC"), "C++": ("cplusplus", "00599C"),
    "Java": ("openjdk", "ED8B00"), "Go": ("go", "00ADD8"), "Rust": ("rust", "000000"),
    "HTML": ("html5", "E34F26"), "CSS": ("css", "663399"), "Shell": ("gnubash", "4EAA25"),
    "Jupyter Notebook": ("jupyter", "F37626"), "Dart": ("dart", "0175C2"), "SQL": ("", "336791"),
}

MANIFEST_RE = re.compile(
    r"(^|/)(package\.json|requirements[^/]*\.txt|pyproject\.toml|build\.gradle(\.kts)?|"
    r"Dockerfile|vercel\.json|index\.html)$"
)
SKIP_DIR_RE = re.compile(r"(^|/)(node_modules|\.venv|venv|env|dist|build|vendor|site-packages)/")


def _file(nwo: str, branch: str, path: str) -> str:
    try:
        meta = rest(f"/repos/{nwo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(branch)}")
        return base64.b64decode(meta.get("content", "")).decode("utf-8", "replace")
    except Exception:
        return ""


def _match_dep(dep: str) -> str | None:
    dep = dep.strip().lower()
    if dep in DEP_MAP:
        return DEP_MAP[dep]
    for key, tech in DEP_MAP.items():
        if key.endswith("/") and dep.startswith(key):
            return tech
    return None


def detect_tech(repo: dict) -> set[str]:
    branch = (repo.get("defaultBranchRef") or {}).get("name")
    if not branch:
        return set()
    nwo = repo["nameWithOwner"]
    try:
        tree = rest(f"/repos/{nwo}/git/trees/{urllib.parse.quote(branch)}?recursive=1").get("tree", [])
    except Exception:
        return set()
    paths = [t["path"] for t in tree if t.get("type") == "blob" and not SKIP_DIR_RE.search(t["path"])]
    found: set[str] = set()
    if any(p.startswith(".github/workflows/") for p in paths):
        found.add("GitHub Actions")
    manifests = [p for p in paths if MANIFEST_RE.search(p) and p.count("/") <= 2]
    for p in manifests[:15]:
        base = p.rsplit("/", 1)[-1]
        if base == "Dockerfile":
            found.add("Docker")
            continue
        if base == "vercel.json":
            found.add("Vercel")
            continue
        text = _file(nwo, branch, p)
        if base == "package.json":
            try:
                d = json.loads(text)
                deps = {**d.get("dependencies", {}), **d.get("devDependencies", {})}
            except Exception:
                deps = {}
            found |= {t for t in map(_match_dep, deps) if t}
        elif base.startswith("requirements") or base == "pyproject.toml":
            for line in text.splitlines():
                m = re.match(r'\s*"?([A-Za-z0-9_.\-]+)', line.split("#", 1)[0])
                if m and (t := _match_dep(m.group(1))):
                    found.add(t)
        elif base.startswith("build.gradle"):
            if "com.android" in text:
                found.add("Android")
            if "compose" in text:
                found.add("Jetpack Compose")
        elif base == "index.html":
            if re.search(r"three(@|\.module|/build|\.min)", text):
                found.add("Three.js")
    swift = [p for p in paths if p.endswith(".swift")][:6]
    if any("import SwiftUI" in _file(nwo, branch, p) for p in swift):
        found.add("SwiftUI")
    return found


# ------------------------------------------------------------------ helpers

def lang_shares(lang_edges: list[dict]) -> dict[str, float]:
    edges = [e for e in lang_edges if e["node"]["name"] not in NOISE_LANGS]
    total = sum(e["size"] for e in edges)
    return {e["node"]["name"]: e["size"] / total for e in edges} if total else {}


def streaks(days: dict[str, int]) -> dict:
    active = sorted(k for k, v in days.items() if v > 0)
    ordered = []
    if active:
        d, last = dt.date.fromisoformat(active[0]), dt.date.fromisoformat(active[-1])
        while d <= last:
            ordered.append((d.isoformat(), days.get(d.isoformat(), 0)))
            d += dt.timedelta(days=1)
    longest = (0, None, None)
    run, run_start = 0, None
    for date, count in ordered:
        if count > 0:
            run_start = run_start or date
            run += 1
            if run > longest[0]:
                longest = (run, run_start, date)
        else:
            run, run_start = 0, None
    today = NOW.date()
    cur, d = 0, today
    if days.get(d.isoformat(), 0) == 0:
        d -= dt.timedelta(days=1)  # today isn't over yet
    cur_end = d
    while days.get(d.isoformat(), 0) > 0:
        cur += 1
        d -= dt.timedelta(days=1)
    return {
        "current": cur, "current_start": (d + dt.timedelta(days=1)).isoformat() if cur else None,
        "current_end": cur_end.isoformat() if cur else None,
        "longest": longest[0], "longest_start": longest[1], "longest_end": longest[2],
    }


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def fmt(n: int) -> str:
    return f"{n:,}"


def fdate(s: str | None, year: bool = True) -> str:
    if not s:
        return ""
    d = dt.date.fromisoformat(s[:10])
    return d.strftime("%b %-d, %Y") if year else d.strftime("%b %-d")


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def text_width(s: str, size: float) -> float:
    return len(s) * size * 0.56


# --------------------------------------------------------------------- SVGs

SVG_STYLE = """<style>
  .bg { fill: #ffffff; stroke: #d0d7de; }
  .t { fill: #1f2328; font: 600 15px -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif; }
  .v { fill: #1f2328; font: 600 21px -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif; }
  .l { fill: #59636e; font: 400 11.5px -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif; }
  .s { fill: #59636e; font: 400 12px -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif; }
  .n { fill: #0969da; font: 600 14px -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif; }
  .add { fill: #1a7f37; } .del { fill: #cf222e; } .track { fill: #eff2f5; }
  @media (prefers-color-scheme: dark) {
    .bg { fill: #0d1117; stroke: #30363d; }
    .t, .v { fill: #e6edf3; } .l, .s { fill: #9198a1; } .n { fill: #4493f8; }
    .add { fill: #3fb950; } .del { fill: #f85149; } .track { fill: #21262d; }
  }
</style>"""


def svg_open(w: int, h: int, title: str) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
        f'role="img" aria-label="{esc(title)}">',
        f"<title>{esc(title)}</title>", SVG_STYLE,
        f'<rect class="bg" x="0.5" y="0.5" rx="8" width="{w - 1}" height="{h - 1}"/>',
    ]


def stat_row(y: int, items: list[tuple[str, str, str]], w: int) -> list[str]:
    out, col = [], (w - 50) / len(items)
    for i, (value, label, cls) in enumerate(items):
        x = 25 + i * col
        out.append(f'<text x="{x:.0f}" y="{y}" class="v{" " + cls if cls else ""}">{esc(value)}</text>')
        out.append(f'<text x="{x:.0f}" y="{y + 18}" class="l">{esc(label)}</text>')
    return out


def lang_bar(y: int, shares: list[tuple[str, float, str]], w: int) -> list[str]:
    out = [f'<rect class="track" x="25" y="{y}" width="{w - 50}" height="8" rx="4"/>',
           f'<clipPath id="bar{y}"><rect x="25" y="{y}" width="{w - 50}" height="8" rx="4"/></clipPath>',
           f'<g clip-path="url(#bar{y})">']
    x = 25.0
    for name, share, color in shares:
        width = (w - 50) * share
        out.append(f'<rect x="{x:.1f}" y="{y}" width="{width:.1f}" height="8" fill="{color}"/>')
        x += width
    out.append("</g>")
    lx, ly = 25.0, y + 27
    for name, share, color in shares:
        label = f"{name} {share * 100:.1f}%"
        span = 16 + text_width(label, 12) + 14
        if lx + span > w - 20:
            lx, ly = 25.0, ly + 20
        out.append(f'<circle cx="{lx + 5:.1f}" cy="{ly - 4}" r="5" fill="{color}"/>')
        out.append(f'<text x="{lx + 15:.1f}" y="{ly}" class="s">{esc(label)}</text>')
        lx += span
    return out, ly


def top_shares(weights: dict[str, float], colors: dict[str, str], n: int) -> list[tuple[str, float, str]]:
    total = sum(weights.values())
    if not total:
        return []
    ranked = sorted(weights.items(), key=lambda kv: -kv[1])
    top = [(k, v / total, colors.get(k) or "#8b949e") for k, v in ranked[:n]]
    rest_share = sum(v for _, v in ranked[n:]) / total
    if rest_share >= 0.005:
        top.append(("Other", rest_share, "#8b949e"))
    return top


def month_svg(m: dict) -> str:
    w = 495
    title = f"Last 30 days: {fmt(m['commits'])} commits, +{fmt(m['adds'])} / -{fmt(m['dels'])} lines"
    body = [f'<text x="25" y="35" class="t">Last 30 days</text>',
            f'<text x="{w - 25}" y="35" class="s" text-anchor="end">'
            f'{esc(fdate(m["from"], False))} – {esc(fdate(m["to"]))}</text>']
    body += stat_row(72, [(fmt(m["commits"]), "commits", ""), ("+" + fmt(m["adds"]), "lines added", "add"),
                          ("−" + fmt(m["dels"]), "lines removed", "del"),
                          (f"{m['active_days']}/30", "active days", "")], w)
    body.append(f'<text x="25" y="122" class="s">{fmt(m["contributions"])} contributions · '
                f'{plural(m["repos"], "repo")} · {plural(m["prs"], "pull request")} · {plural(m["issues"], "issue")}</text>')
    bar, ly = lang_bar(140, m["langs"], w)
    body += bar
    y = ly + 26
    if m["tech"]:
        line = "Frameworks: " + " · ".join(m["tech"])
        while text_width(line, 12) > w - 50 and " · " in line:
            line = line.rsplit(" · ", 1)[0]
        body.append(f'<text x="25" y="{y}" class="s">{esc(line)}</text>')
        y += 10
    h = y + 18
    return "\n".join(svg_open(w, h, title) + body + ["</svg>"]) + "\n"


def alltime_svg(a: dict) -> str:
    w = 495
    title = (f"All-time: {fmt(a['commits'])} commits, {fmt(a['contributions'])} contributions, "
             f"current streak {a['streak']['current']} days, longest {a['streak']['longest']} days")
    s = a["streak"]
    body = [f'<text x="25" y="35" class="t">All-time</text>',
            f'<text x="{w - 25}" y="35" class="s" text-anchor="end">since {esc(fdate(a["since"]))}</text>']
    body += stat_row(72, [(fmt(a["commits"]), "commits", ""), (fmt(a["contributions"]), "contributions", ""),
                          (f"{s['current']}d", "current streak", ""), (f"{s['longest']}d", "longest streak", "")], w)
    longest = (f"Longest streak: {fdate(s['longest_start'], False)} – {fdate(s['longest_end'])}"
               if s["longest"] else "")
    body.append(f'<text x="25" y="122" class="s">{plural(a["repos"], "public repo")} · {plural(a["stars"], "star")} · '
                f'{plural(a["prs"], "pull request")} · {plural(a["issues"], "issue")}</text>')
    if longest:
        body.append(f'<text x="25" y="141" class="s">{esc(longest)}</text>')
    bar, ly = lang_bar(158, a["langs"], w)
    body += bar
    h = ly + 20
    return "\n".join(svg_open(w, h, title) + body + ["</svg>"]) + "\n"


def wrap(text: str, size: float, width: float, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for word in words:
        trial = f"{cur} {word}".strip()
        if text_width(trial, size) <= width:
            cur = trial
            continue
        lines.append(cur)
        cur = word
        if len(lines) == max_lines:
            break
    else:
        lines.append(cur)
        return [l for l in lines if l]
    lines[-1] = lines[-1].rstrip(".,") + "…"
    return lines[:max_lines]


def pin_svg(r: dict) -> str:
    w, h = 400, 120
    owner, name = r["nameWithOwner"].split("/")
    label = name if owner == USER else r["nameWithOwner"]
    desc = r.get("description") or "No description yet."
    out = svg_open(w, h, f"{r['nameWithOwner']}: {desc}")
    out.append('<g transform="translate(20 20)"><path fill="#8b949e" d="M2 2.5A2.5 2.5 0 0 1 4.5 0h8.75a.75.75 0 0 1 '
               '.75.75v12.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1 0-1.5h1.75v-2h-8a1 1 0 0 0-.714 1.7.75.75 0 1 1-'
               '1.072 1.05A2.495 2.495 0 0 1 2 11.5Zm10.5-1h-8a1 1 0 0 0-1 1v6.708A2.486 2.486 0 0 1 4.5 9h8ZM5 '
               '12.25a.25.25 0 0 1 .25-.25h3.5a.25.25 0 0 1 .25.25v3.25a.25.25 0 0 1-.4.2l-1.45-1.087a.249.249 0 0 '
               '0-.3 0L5.4 15.7a.25.25 0 0 1-.4-.2Z"/></g>')
    out.append(f'<text x="44" y="33" class="n">{esc(label)}</text>')
    for i, line in enumerate(wrap(desc, 12, w - 44, 2)):
        out.append(f'<text x="20" y="{60 + i * 17}" class="s">{esc(line)}</text>')
    x = 20
    lang = r.get("primaryLanguage")
    if lang:
        out.append(f'<circle cx="{x + 6}" cy="98" r="6" fill="{lang["color"] or "#8b949e"}"/>')
        out.append(f'<text x="{x + 17}" y="102" class="s">{esc(lang["name"])}</text>')
        x += 17 + text_width(lang["name"], 12) + 18
    out.append(f'<text x="{x:.0f}" y="102" class="s">★ {fmt(r["stargazerCount"])}</text>')
    x += 18 + text_width(fmt(r["stargazerCount"]), 12) + 18
    out.append(f'<text x="{x:.0f}" y="102" class="s">⑂ {fmt(r["forkCount"])}</text>')
    out.append("</svg>")
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------- markdown

def badge(label: str, logo: str, color: str, title: str) -> str:
    text = urllib.parse.quote(label.replace("-", "--").replace("_", "__"))
    light = color.upper() in {"F7DF1E", "A8B9CC", "61DAFB"}
    logo_part = f"&logo={logo}&logoColor={'black' if light else 'white'}" if logo else ""
    return f'<img src="https://img.shields.io/badge/{text}-{color}?style=flat-square{logo_part}" alt="{esc(label)}" title="{esc(title)}">'


def skills_md(lang_repo_count: Counter, lang_bytes: Counter, tech_count: Counter) -> str:
    rows = []
    langs = [l for l, _ in lang_bytes.most_common() if l in LANG_BADGE][:10]
    if langs:
        rows.append(("Languages", " ".join(
            badge(l, *LANG_BADGE[l], f"{l}: used in {plural(lang_repo_count[l], 'repo')}") for l in langs)))
    for group in GROUP_ORDER:
        techs = sorted((t for t in tech_count if TECH.get(t, ("",))[0] == group),
                       key=lambda t: (-tech_count[t], t))
        if techs:
            rows.append((group, " ".join(
                badge(t, TECH[t][1], TECH[t][2], f"{t}: used in {plural(tech_count[t], 'repo')}") for t in techs)))
    lines = ["<table>"]
    for group, badges in rows:
        lines.append(f"  <tr><td><b>{esc(group)}</b></td><td>{badges}</td></tr>")
    lines.append("</table>")
    lines.append("")
    lines.append("<sub>Detected from the languages and dependency manifests in my repos; "
                 "hover a badge to see how many repos use it.</sub>")
    return "\n".join(lines)


def pinned_md(pins: list[dict]) -> str:
    if not pins:
        return "_Nothing pinned right now._"
    cells = [f'<a href="{r["url"]}"><img src="assets/{pin_file(r)}" width="49%" alt="{esc(r["nameWithOwner"])}"></a>'
             for r in pins]
    return '<p align="center">\n' + "\n".join(cells) + "\n</p>"


def pin_file(r: dict) -> str:
    return "pin-" + re.sub(r"[^A-Za-z0-9_.-]", "-", r["nameWithOwner"].replace("/", "--")) + ".svg"


def recent_md(repos: list[dict]) -> str:
    lines = ["| Repository | About | Language | Last push |", "| --- | --- | --- | --- |"]
    for r in repos:
        desc = (r.get("description") or "").replace("|", "\\|").strip() or "—"
        lang = (r.get("primaryLanguage") or {}).get("name", "—")
        lines.append(f"| [{r['name']}]({r['url']}) | {desc} | {lang} | {fdate(r['pushedAt'])} |")
    return "\n".join(lines)


def replace_section(text: str, name: str, content: str) -> str:
    pattern = re.compile(rf"(<!-- {name}:START -->)(.*?)(<!-- {name}:END -->)", re.S)
    if not pattern.search(text):
        raise SystemExit(f"README is missing the {name} markers")
    return pattern.sub(lambda m: f"{m.group(1)}\n{content}\n{m.group(3)}", text)


# --------------------------------------------------------------------- main

def main() -> None:
    if not TOKEN:
        sys.exit("GITHUB_TOKEN is not set")
    user = fetch_user()
    repos = fetch_owned_repos()
    public = [r for r in repos if not r["isPrivate"]]
    profile_repo = f"{USER}/{USER}".lower()

    # Everything below counts public repositories only.
    # All-time numbers, one calendar year per query (the API caps a range at a year).
    created = dt.datetime.fromisoformat(user["createdAt"].replace("Z", "+00:00"))
    days: Counter = Counter()
    totals = Counter()
    for year in sorted(user["contributionsCollection"]["contributionYears"]):
        start = max(dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc), created)
        end = min(dt.datetime(year, 12, 31, 23, 59, 59, tzinfo=dt.timezone.utc), NOW)
        if start > end:
            continue
        c = fetch_period(start, end)
        for key in ("commits", "prs", "issues", "contributions"):
            totals[key] += c[key]
        days.update(c["days"])

    lang_bytes, lang_repo_count, lang_colors = Counter(), Counter(), {}
    for r in public:
        for e in r["languages"]["edges"]:
            name = e["node"]["name"]
            if name in NOISE_LANGS:
                continue
            lang_bytes[name] += e["size"]
            lang_repo_count[name] += 1
            lang_colors[name] = e["node"]["color"]

    alltime = {
        "since": user["createdAt"], "commits": totals["commits"], "contributions": totals["contributions"],
        "prs": totals["prs"], "issues": totals["issues"], "streak": streaks(days),
        "repos": len([r for r in public if r["nameWithOwner"].lower() != profile_repo]),
        "stars": sum(r["stargazerCount"] for r in public),
        "langs": top_shares(dict(lang_bytes), lang_colors, 6),
    }

    # Frameworks per public repo (also used for the monthly breakdown).
    tech_by_repo: dict[str, set[str]] = {}
    for r in public:
        if r["isArchived"]:
            continue
        tech_by_repo[r["nameWithOwner"]] = detect_tech(r)
    tech_count = Counter(t for techs in tech_by_repo.values() for t in techs)

    # Last 30 days.
    since = NOW - dt.timedelta(days=30)
    c = fetch_period(since, NOW)
    adds = dels = 0
    month_lang, month_tech = defaultdict(float), defaultdict(float)
    for item in c["by_repo"]:
        repo = item["repository"]
        a, d, n = line_changes(repo["owner"]["login"], repo["name"], since, user["id"])
        adds, dels = adds + a, dels + d
        weight = (a + d) or item["contributions"]["totalCount"]
        for e in repo["languages"]["edges"]:
            lang_colors.setdefault(e["node"]["name"], e["node"]["color"])
        for lang, share in lang_shares(repo["languages"]["edges"]).items():
            month_lang[lang] += weight * share
        for t in tech_by_repo.get(repo["nameWithOwner"], ()):
            month_tech[t] += weight
    month = {
        "from": iso(since), "to": iso(NOW), "commits": c["commits"], "contributions": c["contributions"],
        "prs": c["prs"], "issues": c["issues"], "repos": len(c["by_repo"]), "adds": adds, "dels": dels,
        "active_days": sum(1 for v in c["days"].values() if v > 0),
        "langs": top_shares(month_lang, lang_colors, 5),
        "tech": [t for t, _ in sorted(month_tech.items(), key=lambda kv: -kv[1])
                 if TECH.get(t, ("",))[0] != "Tooling"][:8],
    }

    # Pinned + recent repos (public only).
    pins = [p for p in user["pinnedItems"]["nodes"] if p and not p["isPrivate"]]
    recent = [r for r in public if not r["isArchived"] and r["nameWithOwner"].lower() != profile_repo][:6]

    # Write everything.
    ASSETS.mkdir(exist_ok=True)
    for old in ASSETS.glob("pin-*.svg"):
        old.unlink()
    for p in pins:
        (ASSETS / pin_file(p)).write_text(pin_svg(p))
    (ASSETS / "stats-month.svg").write_text(month_svg(month))
    (ASSETS / "stats-alltime.svg").write_text(alltime_svg(alltime))

    readme = README.read_text()
    readme = replace_section(readme, "PINNED", pinned_md(pins))
    readme = replace_section(readme, "RECENT", recent_md(recent))
    readme = replace_section(readme, "SKILLS", skills_md(lang_repo_count, lang_bytes, tech_count))
    readme = replace_section(readme, "MONTH", (
        f'<img src="assets/stats-month.svg" alt="Last 30 days: '
        f'{fmt(month["commits"])} commits, {fmt(month["adds"])} lines added, {fmt(month["dels"])} removed">'))
    readme = replace_section(readme, "ALLTIME", (
        f'<img src="assets/stats-alltime.svg" alt="All-time: {fmt(alltime["commits"])} commits, '
        f'{fmt(alltime["contributions"])} contributions, longest streak {alltime["streak"]["longest"]} days">'))
    readme = replace_section(readme, "UPDATED", f"<sub>Stats regenerated daily by a GitHub Action · "
                                                f"last run {NOW.strftime('%b %-d, %Y %H:%M')} UTC</sub>")
    README.write_text(readme)
    print(json.dumps({"month": {k: v for k, v in month.items() if k != "langs"},
                      "alltime": {k: v for k, v in alltime.items() if k != "langs"},
                      "tech": tech_count.most_common()}, indent=1, default=str))


if __name__ == "__main__":
    main()
