#!/usr/bin/env python3
"""Extract model data from the Next.js RSC payload in `providers` and write data.js.

The payload holds ~500 model×host entries. Benchmark scores live on the nested
"model" object; pricing and speed live on the host entry. Each entry names
only its release, so variants are told apart via the release pages. Speed is
aggregated across a model's hosts using the median; pricing is taken from its
cheapest host (see `price_rank`).
"""
import csv
import glob
import io
import json
import os
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from statistics import median

from scipy.optimize import minimize_scalar
from scipy.special import expit

PROVIDERS_URL = "https://artificialanalysis.ai/leaderboards/providers"
RELEASE_PAGE_URL = "https://artificialanalysis.ai/models/{slug}"
# The site nav's JSON: its `releases` array is AA's full release roster.
NAV_URL = "https://artificialanalysis.ai/api/nav"
# Not `model_pages/`: that older cache holds one page per model variant from
# before AA grouped variants into releases, and nothing in a page's text tells
# the two formats apart, so a variant page cached under a slug that is also a
# release slug would pass for a release page that lacks its sibling variants.
RELEASE_PAGE_CACHE_DIR = "release_pages"
RELEASE_PAGE_FETCH_DELAY = 5.0  # seconds to wait after each live page fetch

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
              " (KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def _fetch(url, headers=None):
    """GET a URL as text with a browser User-Agent."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req) as resp:
        return resp.read().decode()


def _fetch_rsc(url):
    """GET a Next.js RSC flight payload (the raw data a page hydrates from)."""
    # The RSC header makes Next.js return that raw payload instead of the HTML
    # shell, which is what the rest of this script parses.
    return _fetch(url, {"RSC": "1"})


def fetch_source(path, fetch_fn):
    """Fetch an external data source, caching the text to `path`.

    `--cached` reuses the cache without a network call (like `fetch_providers`);
    a failed fetch also falls back to the cache so one flaky site doesn't lose
    its fields from data.js. Returns None only when there is no data at all.
    """
    if "--cached" in sys.argv and os.path.exists(path):
        return open(path).read()
    try:
        text = fetch_fn()
    except Exception as e:
        cached = " (using cached copy)" if os.path.exists(path) else ""
        print(f"  ! fetch for {path} failed: {e}{cached}", file=sys.stderr)
        return open(path).read() if os.path.exists(path) else None
    with open(path, "w") as f:
        f.write(text)
    return text


def fetch_providers(path="providers"):
    """Download the RSC flight payload and cache it in `path`.

    Pass --cached to reuse the existing file instead of re-downloading.
    """
    if "--cached" in sys.argv:
        try:
            return open(path).read()
        except FileNotFoundError:
            pass
    text = _fetch_rsc(PROVIDERS_URL)
    with open(path, "w") as f:
        f.write(text)
    return text


def index_version(text):
    """The Intelligence Index version ("5.0") a payload was rendered with, or None.

    Every page names the index's evaluation entry with its version; pages
    cached before AA started doing that (pre-v4.3.2) have none.
    """
    m = re.search(r'"name":"Artificial Analysis Intelligence Index v(\d+(?:\.\d+)*)"', text)
    return m.group(1) if m else None


def fetch_release_page(release_slug, current_index_version=None):
    """Return a release's page payload, fetching once and caching after.

    The bulk `providers` listing names only each model's release ("claude-
    sonnet-5-5"), not which effort variant of it a host serves ("claude-
    sonnet-5-5-high"); the release page lists every variant with its slug
    and display name, and also carries fields the bulk listing has dropped
    (Coding/Agentic Index, parameter count, legacy price ratios, per-prompt-
    type breakdowns...). Pages are cached in `release_pages/<release-slug>`
    and reused without a network call.

    A new Intelligence Index version re-scores every model and changes the
    per-index cost/token fields, so a cached page rendered under a different
    version than `current_index_version` is refetched. None skips that check.
    Returns None if a needed fetch fails.
    """
    os.makedirs(RELEASE_PAGE_CACHE_DIR, exist_ok=True)
    path = os.path.join(RELEASE_PAGE_CACHE_DIR, release_slug)
    if os.path.exists(path):
        text = open(path).read()
        if current_index_version is None or index_version(text) == current_index_version:
            return text
    try:
        text = _fetch_rsc(RELEASE_PAGE_URL.format(slug=release_slug))
    except Exception as e:
        print(f"  ! couldn't fetch release page for {release_slug}: {e}", file=sys.stderr)
        return None
    if current_index_version is not None and index_version(text) != current_index_version:
        # Otherwise this page would look stale and be refetched on every run.
        print(f"  ! fresh page for {release_slug} reports Intelligence Index"
              f" v{index_version(text)}, listing says v{current_index_version};"
              " update `index_version`", file=sys.stderr)
    with open(path, "w") as f:
        f.write(text)
    time.sleep(RELEASE_PAGE_FETCH_DELAY)
    return text


s = fetch_providers()
INDEX_VERSION = index_version(s)
if INDEX_VERSION is None:
    print("  ! couldn't find the Intelligence Index version in `providers`;"
          " cached model pages won't be checked for staleness", file=sys.stderr)


def _drop_undefined(pairs):
    """Drop keys the RSC payload encodes as the string "$undefined".

    Next.js flight serialises a JS `undefined` value as "$undefined" rather than
    omitting the key, so a missing sub-object arrives as a string where the rest
    of this script expects a dict (upstream now does this for `performance` on
    hosts that report no speed data). Dropping the key at decode time keeps that
    wire detail out of the extraction code, which already handles absent keys.
    """
    return {k: v for k, v in pairs if v != "$undefined"}


decoder = json.JSONDecoder(object_pairs_hook=_drop_undefined)


# --- EQBench 3 results (eqbench3_chartdata.js) ---------------------------------
# The chart file is `const chartData = { <model-id>: {...} };`. Each entry's
# `absoluteRadar` holds the per-dimension scores we surface as `eqbench3_*`.
def load_eqbench(path="eqbench3_chartdata.js"):
    try:
        text = open(path).read()
    except FileNotFoundError:
        return {}
    obj = text[text.index("{"): text.rstrip().rstrip(";").rindex("}") + 1]
    chart = json.loads(obj)
    out = {}
    for key, entry in chart.items():
        ar = (entry or {}).get("absoluteRadar") or {}
        labels, values = ar.get("labels"), ar.get("values")
        if not labels or not values or len(labels) != len(values):
            continue
        out[key] = {f"eqbench3_{lab}": v for lab, v in zip(labels, values)
                    if isinstance(v, (int, float)) and not isinstance(v, bool)}
    return out


EQBENCH = load_eqbench()

# EQBench model ids use a different naming convention than Artificial Analysis,
# so match on a normalized form. DROP removes serving/format descriptors that
# only one side carries; size tokens (e.g. "120b") are kept so variants don't
# collide. ALIASES cover genuine renames / reorderings the normalizer can't see.
_EQ_DROP = {"instruct", "it", "beta", "preview", "latest", "chat", "free",
            "base", "hf", "reasoning", "thinking", "exp", "turbo"}


def _eq_norm(x):
    if not x:
        return ""
    x = x.split("/")[-1].lower()
    x = re.sub(r"\(.*?\)", "", x)            # parenthetical effort/variant notes
    x = re.sub(r"\d{4}-\d{2}-\d{2}", "", x)  # ISO dates
    x = re.sub(r"\d{8}", "", x)              # yyyymmdd dates
    return "".join(p for p in re.split(r"[^a-z0-9]+", x) if p and p not in _EQ_DROP)


EQ_ALIASES = {
    "llama4scout": "meta-llama/Llama-4-Scout-17B-16E-Instruct",
    "llama4maverick": "meta-llama/Llama-4-Maverick-17B-128E-Instruct",
    "llamanemotronultra": "nvidia/llama-3.1-nemotron-ultra-253b-v1:free",
    "gpt4o": "chatgpt-4o-latest-2025-04-25",
    "gpt5": "gpt-5-chat-latest-2025-08-07",
    "claude45sonnet": "claude-sonnet-4.5", "claudesonnet45": "claude-sonnet-4.5",
    "claude4sonnet": "claude-sonnet-4", "claudesonnet4": "claude-sonnet-4",
    "claude4opus": "claude-opus-4", "claudeopus4": "claude-opus-4",
    "mistrallarge2": "mistralai/Mistral-Large-Instruct-2411",
    "mistralsmall3": "mistralai/Mistral-Small-24B-Instruct-2501",
    "mistralsmall31": "mistralai/Mistral-Small-3.1-24B-Instruct-2503",
    "mistralsmall32": "mistralai/Mistral-Small-3.2-24B-Instruct-2506",
    "grok420": "grok-4.20-beta", "grok4200309": "grok-4.20-beta",
}
_EQ_BY_NORM = {_eq_norm(k): k for k in EQBENCH}


def eqbench_for(model):
    """Return the eqbench3_* dict for an AA model dict, or {} if no match."""
    for attr in ("slug", "name", "short_name"):
        n = _eq_norm(model.get(attr))
        if not n:
            continue
        key = EQ_ALIASES.get(n) or _EQ_BY_NORM.get(n)
        if key and key in EQBENCH:
            return EQBENCH[key]
    return {}


# --- LiveBench results (table_<date>.csv) -------------------------------------
# livebench.ai is a JS app whose bundle hard-codes the list of release dates and
# fetches `table_<date>.csv` / `categories_<date>.json` for the newest one; do
# the same discovery here. Releases are immutable, so a dated file already on
# disk is reused without a network call (like `release_pages/`), and loading
# globs for the newest local pair so `--cached` / offline runs keep working.
LIVEBENCH_URL = "https://livebench.ai/"


def fetch_livebench_release():
    shell = _fetch(LIVEBENCH_URL)
    bundle_path = re.search(r'src="\./(static/js/main\.[^"]*\.js)"', shell).group(1)
    bundle = _fetch(LIVEBENCH_URL + bundle_path)
    dates = json.loads(re.search(
        r'\[\s*"20\d\d-\d\d-\d\d"(?:,"20\d\d-\d\d-\d\d")+\]', bundle).group(0))
    return max(dates).replace("-", "_")


def fetch_livebench_files():
    if "--cached" in sys.argv:
        return
    try:
        release = fetch_livebench_release()
    except Exception as e:
        print(f"  ! couldn't discover latest LiveBench release: {e}"
              " (using newest local files)", file=sys.stderr)
        return
    for name in (f"table_{release}.csv", f"categories_{release}.json"):
        if not os.path.exists(name):
            fetch_source(name, lambda: _fetch(LIVEBENCH_URL + name))


fetch_livebench_files()


def _newest(pattern):
    """Newest local file for a `<prefix>_<yyyy_mm_dd>.<ext>` glob, or None."""
    return max(glob.glob(pattern), default=None)


def load_livebench_categories():
    """Map category name -> member column list, for aggregate scores."""
    path = _newest("categories_*.json")
    if not path:
        return {}
    with open(path) as f:
        return json.load(f)


LB_CATEGORIES = load_livebench_categories()


def load_livebench():
    # The CSV is one row per LiveBench model id with a column per benchmark
    # task. Each numeric cell is surfaced as a `livebench_<task>` field.
    path = _newest("table_*.csv")
    if not path:
        return {}
    out = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            mid = r.get("model")
            if not mid:
                continue
            scores = {}
            for col, val in r.items():
                if col == "model":
                    continue
                try:
                    scores[f"livebench_{col}"] = float(val)
                except (TypeError, ValueError):
                    continue
            # Aggregate category scores: average the member columns present.
            for cat, members in LB_CATEGORIES.items():
                vals = [scores[f"livebench_{m}"] for m in members
                        if f"livebench_{m}" in scores]
                if vals:
                    cid = "livebench_" + re.sub(r"\W+", "_", cat.strip().lower())
                    scores[cid] = sum(vals) / len(vals)
            if scores:
                out[mid] = scores
    return out


LIVEBENCH = load_livebench()

# Benchmark-site model ids drop reasoning/effort/serving descriptors and order
# size tokens differently from AA, so match on a normalized form (cf.
# `_eq_norm`); this matcher is shared by LiveBench, CursorBench, DeepSWE and
# SimpleBench. Per-source ALIASES cover reorderings (AA writes "4.5 Haiku",
# LiveBench "haiku-4-5") and stray release dates the date regexes don't catch.
# Only genuine descriptors belong here: a token that names a distinct model
# ("GPT-5.5 Instant" is its own model, not a serving mode of GPT-5.5) must be
# kept, or that model silently inherits its namesake's scores.
_LB_DROP = {"base", "thinking", "reasoning", "nonreasoning", "nothinking",
            "high", "low", "medium", "xhigh", "max", "effort", "highthinking",
            "lowthinking", "preview", "exp", "auto", "unknown",
            "instruct", "it", "chat", "latest", "beta", "free", "hf",
            "minimal", "non"}


def _lb_drop(token):
    # `\d+k` context-length tokens (32k, 12k...) are serving descriptors too;
    # parameter-count tokens like "120b" are kept so model variants don't collide.
    return token in _LB_DROP or re.fullmatch(r"\d{1,3}k", token)


def _lb_norm(x, is_slug=False):
    if not x:
        return ""
    x = x.split("/")[-1].lower().split(",")[0]
    if is_slug and "_" in x:           # AA slugs are "<provider>_<model>"
        x = x.split("_", 1)[1]
    x = re.sub(r"\(.*?\)", "", x)
    x = re.sub(r"\d{4}-\d{2}-\d{2}", "", x)      # ISO date
    x = re.sub(r"\d{2}-\d{4}", "", x)            # mm-yyyy
    x = re.sub(r"(?<!\d)\d{2}-\d{2}(?!\d)", "", x)  # mm-dd
    x = re.sub(r"\d{8}", "", x)                  # yyyymmdd
    return "".join(p for p in re.split(r"[^a-z0-9]+", x) if p and not _lb_drop(p))


# `_lb_norm` drops effort descriptors (xhigh/medium/...), so distinct LiveBench
# rows like "gpt-5.5-xhigh" and "gpt-5.5-medium" collapse to one norm and an AA
# model would match an arbitrary effort variant. `_lb_effort` recovers the effort
# level (kept even when in parens, e.g. AA's "GPT-5.5 (xhigh)") so scores only
# attach to the variant actually benchmarked. "none" marks non-reasoning
# variants, which must never inherit a reasoning run's score (AA writes
# "(Non-reasoning, high)": that "high" is not a thinking level).
_LB_EFFORTS = ("xhigh", "xlow", "high", "medium", "low", "minimal", "max")


def _lb_effort(x):
    if not x:
        return ""
    toks = set(re.split(r"[^a-z0-9]+", x.lower()))
    if "nonreasoning" in toks or "nothinking" in toks or {"non", "reasoning"} <= toks:
        return "none"
    for e in _LB_EFFORTS:
        if e in toks:
            return e
    if "med" in toks:                  # SimpleBench writes "(med)" for medium
        return "medium"
    # A "thinking" run with no stated level ("Kimi K2 Thinking"). The
    # normalizer drops the token, so without this pseudo-level the model
    # collapses onto its non-thinking sibling and inherits its score.
    if "thinking" in toks:
        return "thinking"
    return ""


def _model_effort(model):
    """The effort level of an AA model, from whichever attr carries one.

    The slug often lacks the level the display name has ("gpt-5-5" is
    "GPT-5.5 (xhigh)"), and a non-reasoning marker on any attr overrides a
    level found on another.
    """
    effs = [e for e in (_lb_effort(model.get(a))
                        for a in ("slug", "short_name", "name")) if e]
    if "none" in effs:
        return "none"
    return effs[0] if effs else ""


def _model_norms(model):
    """Every non-empty `_lb_norm` of an AA model's slug / short_name / name."""
    for attr, is_slug in (("slug", True), ("short_name", False), ("name", False)):
        if n := _lb_norm(model.get(attr), is_slug=is_slug):
            yield n


# Effort levels from highest to lowest. "" (unqualified) ranks highest: a run
# that doesn't state its thinking level is assumed to be at the highest level
# available, never a lower one. "thinking" (reasoning on, level unstated) sits
# just below it. "none" (non-reasoning) ranks below everything.
_EFFORT_PREF = ("", "thinking", "max", "xhigh", "high", "medium", "low", "xlow",
                "minimal", "none")
_EFFORT_RANK = {e: i for i, e in enumerate(_EFFORT_PREF)}

# Highest effort rank each AA norm group reaches across its variants. Filled
# in once the payload is parsed below; the matchers only run after that, in
# the row loop.
AA_TOP_EFFORT = {}


def make_matcher(scores, aliases={}):
    """Build an AA-model -> `scores`-entry matcher on `_lb_norm`/`_lb_effort`.

    `scores` maps source-side model ids to field dicts; `aliases` maps the
    AA-side normalized form to the source-side one for names the normalizer
    can't reconcile.

    An AA model matches the source row at its exact effort level, else the
    nearest *lower* level (a max variant takes the xhigh row when there is no
    max row, high takes medium, ...) — never a higher one, since a higher
    level's score would overstate the variant. Unqualified sides are assumed
    to mean the highest available level: a source row with no stated level
    (e.g. all of CursorBench) attaches only to the AA group's highest-effort
    variant, and an AA model with no stated level takes the source's
    unqualified row, else its highest-effort row.
    """
    by_norm_effort = {}
    # Iterate lowest effort first so on (norm, effort) collisions the id
    # sorted() ranks higher wins deterministically.
    for k in sorted(scores, key=lambda k: -_EFFORT_RANK[_lb_effort(k)]):
        by_norm_effort[(_lb_norm(k), _lb_effort(k))] = k

    def match(model):
        """Return the source's field dict for an AA model dict, or {}."""
        eff = _model_effort(model)
        norms = list(_model_norms(model))

        def row(e):
            # Most specific (longest) norm first: a display name may carry a
            # version tag the slug lacks ("deepseek-r1" slug vs "DeepSeek R1
            # 0528" name), and the tagged form must beat the bare one, which
            # belongs to a different release.
            for n in sorted(norms, key=len, reverse=True):
                if key := by_norm_effort.get((aliases.get(n, n), e)):
                    return scores[key]

        if r := row(eff):
            return r
        # The unqualified row, only for the variant at the top of its AA
        # group; lower variants get an explicit lower level or nothing.
        # "thinking" counts as unqualified here: AA tags ordinary reasoning
        # serving duplicates with bare "-thinking" slugs (e.g. Vertex hosts),
        # and those must share their unqualified sibling's row. A genuine
        # thinking/non-thinking split is still routed by the exact-effort
        # lookup above before this gate is reached.
        gate = _EFFORT_RANK["" if eff == "thinking" else eff]
        if all(AA_TOP_EFFORT.get(n, gate) >= gate for n in norms):
            if r := row(""):
                return r
        # Walk down the levels below the model's own. "none" (non-reasoning)
        # is not a lower thinking level, so it is never a fallback target.
        for e in _EFFORT_PREF[_EFFORT_RANK[eff] + 1:]:
            if e == "none":
                break
            if r := row(e):
                return r
        return {}

    return match


# AA orders the older Claude names version-first ("Claude 4.5 Haiku") where the
# benchmark sites write them model-first ("claude-haiku-4-5"); the normalizer
# can't reorder tokens, so alias the AA-side form for any source using it. AA
# switched to model-first at Opus 4.5, so nothing newer needs an entry.
CLAUDE_ORDER_ALIASES = {"claude4opus": "claudeopus4",
                        "claude41opus": "claudeopus41",
                        "claude4sonnet": "claudesonnet4",
                        "claude45haiku": "claudehaiku45",
                        "claude45sonnet": "claudesonnet45"}

# keyed by the AA-side normalized form, value is the LiveBench-side form
LB_ALIASES = {**CLAUDE_ORDER_ALIASES,
              "grok4": "grok40709", "grokcode1": "grokcode10825"}
livebench_for = make_matcher(LIVEBENCH, LB_ALIASES)


# --- EQ-Bench 4 (eqbench.com) --------------------------------------------------
# The leaderboard hydrates from `const EQBENCH4_DATA = {...};`. It is a separate
# run from EQ-Bench 3 above with its own dimensions, so both are surfaced. Per
# model we take the headline Elo, the eight descriptive `dims` traits and the
# six ability scores. Abilities come from the "absolute" mode (per-dimension,
# min-max normalized 1-10 across the board) rather than the site's default
# "neighbour" mode, whose signed margins are only meaningful against a model's
# own Elo neighbours and so can't be compared across the leaderboard.
def load_eqbench4():
    text = fetch_source(
        "eqbench4_data.js",
        lambda: _fetch("https://eqbench.com/eqbench4/eqbench4_data.js"))
    if not text:
        return {}
    obj = text[text.index("{"): text.rstrip().rstrip(";").rindex("}") + 1]
    out = {}
    for m in json.loads(obj).get("models", []):
        abilities = ((m.get("ability_modes") or {}).get("absolute") or {}).get("values") or {}
        vals = {"elo": m.get("elo"), **(m.get("dims") or {}), **abilities}
        scores = {f"eqbench4_{k}": v for k, v in vals.items()
                  if isinstance(v, (int, float)) and not isinstance(v, bool)}
        if scores and m.get("model"):
            out[m["model"]] = scores
    return out


eqbench4_for = make_matcher(load_eqbench4(), CLAUDE_ORDER_ALIASES)


# --- CursorBench (benchlm.ai) --------------------------------------------------
# BenchLM's page embeds the leaderboard in the standard Next.js `__NEXT_DATA__`
# blob. `score` is the CursorBench result itself; `overallScore`/`displayScore`
# are BenchLM's own composite ratings, which we don't surface.
def load_cursorbench():
    text = fetch_source(
        "cursorbench.html",
        lambda: _fetch("https://benchlm.ai/benchmarks/cursorBench"))
    if not text:
        return {}
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                  text, re.S)
    leaderboard = json.loads(m.group(1))["props"]["pageProps"]["leaderboard"]
    return {e["sourceModelId"] or e["slug"]: {"cursorbench": e["score"]}
            for e in leaderboard
            if isinstance(e.get("score"), (int, float))}


cursorbench_for = make_matcher(load_cursorbench())


# --- DeepSWE (deepswe.datacurve.ai) --------------------------------------------
# The site hydrates from a JSON artifact with one row per model x reasoning
# effort (all rows currently use the mini-swe-agent harness). pass@1 is the
# attempt pass rate, pass@4 is tasks with any passing rollout; both are
# fractions, scaled to percentages to match the other benchmark fields.
def load_deepswe():
    text = fetch_source(
        "deepswe.json",
        lambda: _fetch("https://deepswe.datacurve.ai/artifacts/v1.1/leaderboard-live.json"))
    if not text:
        return {}
    out = {}
    for r in json.loads(text)["rows"]:
        key = r["model"] + (f"-{r['reasoning_effort']}" if r.get("reasoning_effort") else "")
        fields = {"deepswe_pass_at_1": r["pass_at_1"] * 100,
                  "deepswe_pass_at_4": r["pass_at_4"] * 100}
        if isinstance(r.get("mean_cost_usd"), (int, float)):
            fields["deepswe_cost_per_task"] = r["mean_cost_usd"]
        out[key] = fields
    return out


deepswe_for = make_matcher(load_deepswe())


# --- SimpleBench (simple-bench.com) --------------------------------------------
# The site hydrates its table from a plain JS array in leaderboard-data.js.
# That file is the source of truth: Epoch's CSV mirror (previously used here)
# lags behind it, missing models and carrying since-revised scores. The file
# also holds an `openEndedData` table for a different benchmark, so only the
# `leaderboardData` array is parsed.
def load_simplebench():
    text = fetch_source(
        "simplebench.js",
        lambda: _fetch("https://simple-bench.com/static/js/leaderboard-data.js"))
    if not text:
        return {}
    table = re.search(r"const leaderboardData = \[(.*?)\];", text, re.S).group(1)
    out = {}
    seen = set()
    for name, score in re.findall(
            r'model:\s*"([^"]+)"\s*,\s*score:\s*"([\d.]+)%"', table):
        if "Human" in name:            # the two human-baseline rows
            continue
        # "+" is eaten by the normalizer but AA slugs spell it "plus"
        # (Command R+ / command-r-plus).
        key = name.replace("+", " plus")
        # Bare mm-dd version tags ("DeepSeek V3 03-24", "DeepSeek R1 05/28")
        # would otherwise collide with the undated base model: the normalizer
        # strips dashed dates and treats "/" as a path separator, keeping only
        # what follows it. Fuse them into version tokens the way AA writes
        # them ("V3 0324", "R1 0528"). The lookarounds leave full ISO dates
        # ("o1-2024-12-17") intact for the normalizer to strip whole.
        key = re.sub(r"(?<![\d-])(\d{2})[-/](\d{2})(?![\d-])", r"\1\2", key)
        # Parenthesized tags vanish from norms, so revisions like "Gemini 2.5
        # Pro (06-05)" vs "(03-25)" still collide; rows come in rank order, so
        # keep the first (higher-scoring, in practice newer) one.
        sig = (_lb_norm(key), _lb_effort(key))
        if sig in seen:
            continue
        seen.add(sig)
        out[key] = {"simplebench": float(score)}
    return out


# keyed by the AA-side normalized form, value is the SimpleBench-side form
SB_ALIASES = {
    "claudefable5": "claudefable",     # site omits the version number
    "mistrallarge2": "mistrallargev2",
    # the site only benchmarked the 08-06 snapshot; AA's May/Nov refreshes
    # carried this score under the old Epoch source too
    "gpt4o": "gpt4o0806",
}
simplebench_for = make_matcher(load_simplebench(), SB_ALIASES)


# --- Epoch AI (epoch.ai) -------------------------------------------------------
# Epoch's explorers hydrate from a handful of published data files, all of which
# key models by a plain, effort-free name ("GPT-5.4", not "GPT-5.4 (xhigh)").
# Keying the source rows that way is what puts these scores on the highest
# thinking level only: `make_matcher` attaches an unqualified row to the top
# variant of an AA group and to nothing below it.
def load_epoch(name):
    """Fetch one of Epoch's published data files, cached as `epoch_<name>`."""
    return fetch_source(f"epoch_{name}",
                        lambda: _fetch(f"https://epoch.ai/data/{name}"))


def _epoch_rows(text):
    # Epoch's CSVs carry model abstracts with embedded newlines, so they have to
    # be read through a file object rather than line by line.
    return csv.DictReader(io.StringIO(text, newline=""))


def _bench_key(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


# --- Epoch ECI (epoch.ai/eci) --------------------------------------------------
# The ECI places models on a single capability scale by fitting a logistic item-
# response model: benchmark b has a difficulty (`edi`) and a slope, model m has a
# capability, and the predicted score is sigmoid(slope_b * (cap_m - edi_b)).
# The general/combined score is fit against every benchmark and published
# directly as the `eci` column. Domain subsets (e.g. "Software engineering")
# aren't published though: the site refits each model's capability in the
# browser against just the chosen domain's benchmarks, so that refit is
# reproduced here (least squares on the published `edi`/slope, same clamps,
# bounds and 2-benchmark floor as the site).
# Verified against the rendered leaderboard: every model it lists agrees with
# this refit to the 0.1 decimal place it displays.
SWE_ECI_DOMAIN = "Software engineering"
SWE_ECI_MIN_BENCHMARKS = 2      # the explorer's default "Min. benchmarks"
_ECI_BOUNDS = (-100.0, 300.0)   # the scale's plausible-capability range


def _refit_eci(points):
    """The capability whose predicted scores best fit `(perf, edi, slope)`."""
    def loss(capability):
        return sum((perf - expit(slope * (capability - edi))) ** 2
                   for perf, edi, slope in points)

    return float(minimize_scalar(loss, bounds=_ECI_BOUNDS, method="bounded",
                                 options={"xatol": 1e-8}).x)


def load_eci():
    meta, edi_text, perf_text, eci_text = (
        load_epoch(n) for n in ("benchmarks.json", "edi_scores.csv",
                                "eci_benchmarks.csv", "eci_scores.csv"))
    if not all((meta, edi_text, perf_text, eci_text)):
        return {}
    # Which benchmarks count as software engineering is metadata on the
    # benchmark registry, which keys entries by id where the fit keys them by
    # title (and vice versa), so both spellings are indexed.
    domains = {_bench_key(k): b.get("domains") or []
               for b in json.loads(meta).values()
               for k in (b.get("id"), b.get("title")) if k}
    edi = {r["benchmark_name"]: (float(r["edi"]), float(r["estimated_slope_scaled"]))
           for r in _epoch_rows(edi_text)}
    subset = [b for b in edi if SWE_ECI_DOMAIN in domains.get(_bench_key(b), ())]

    # A model runs a benchmark at several thinking levels; the ECI scores it on
    # its best run, so the subset refit sees one score per benchmark.
    perf = defaultdict(dict)
    for r in _epoch_rows(perf_text):
        try:
            score = float(r["performance"])
        except ValueError:
            continue
        best = perf[r["Model"]]
        best[r["benchmark"]] = max(score, best.get(r["benchmark"], score))

    out = {}
    seen = set()
    for r in _epoch_rows(eci_text):
        # Epoch dates its reruns where AA tags them with a version or nothing at
        # all ("DeepSeek-V3.2-Exp" / "DeepSeek V3.2", "o1-preview" / "o1"), and
        # the normalizer drops both the dates and the tags, so those rows all
        # collapse onto one key. Rows come in descending ECI order, so keeping
        # the first hands AA's model its best-scoring release rather than an
        # arbitrary one.
        sig = (_lb_norm(r["Model"]), _lb_effort(r["Model"]))
        if sig in seen:
            continue
        seen.add(sig)
        row = {}
        try:
            row["eci"] = float(r["eci"])
        except (KeyError, ValueError):
            pass
        scores = perf.get(r["Model"], {})
        # Scores are clamped off 0 and 1, where the logistic's inverse diverges.
        points = [(min(max(scores[b], 0.001), 0.999), *edi[b])
                  for b in subset if b in scores]
        if len(points) >= SWE_ECI_MIN_BENCHMARKS:
            row["swe_eci"] = _refit_eci(points)
        if row:
            out[r["Model"]] = row
    return out


eci_for = make_matcher(load_eci(), CLAUDE_ORDER_ALIASES)


# --- FrontierMath Tier 4 v2 (epoch.ai/frontiermath) ----------------------------
# Epoch's whole benchmarking hub ships as one CSV of eval runs, one row per
# model version (model x thinking level) per task. Tier 4 is the 48-problem
# expansion set of research-level problems; the hub reports the private split.
FRONTIERMATH_TASK = "FrontierMath-Tier-4-v2-Private"


def load_frontiermath():
    text = load_epoch("benchmarks.csv")
    if not text:
        return {}
    best = {}
    for r in _epoch_rows(text):
        if r["task"] != FRONTIERMATH_TASK or r["Status"] != "Success":
            continue
        # Rank by thinking level first so a model keyed by its plain name keeps
        # the highest level Epoch ran. Score breaks ties between runs at the
        # same level that aren't thinking levels at all: GPT-5.6 Sol is listed
        # twice at max, once through its Pro serving mode.
        score = float(r["mean_score"]) * 100
        rank = (_EFFORT_RANK[_lb_effort(r["Unique display name"] or r["Display name"])],
                -score)
        if r["Model"] not in best or rank < best[r["Model"]][0]:
            best[r["Model"]] = (rank, score)
    return {model: {"frontiermath_tier4_v2": score} for model, (_, score) in best.items()}


frontiermath_for = make_matcher(load_frontiermath(), CLAUDE_ORDER_ALIASES)


def enclosing_object(text, i):
    """Parse the JSON object whose body contains position i in text."""
    depth = 0
    j = i
    while j > 0:
        c = text[j]
        if c == "}":
            depth += 1
        elif c == "{":
            if depth == 0:
                break
            depth -= 1
        j -= 1
    try:
        return decoder.raw_decode(text, j)[0]
    except ValueError:
        return None


# The payload holds one entry per model×host. Each entry has a nested `model`
# (benchmark scores, naming only its `release`), plus `pricing`, `performance`
# and `features` sub-objects that vary by host. Entries are resolved to a model
# variant via the release page, and hosts aggregated per variant slug.
def snake(k):
    """camelCase leaf key -> snake_case (lowercased, digits kept attached)."""
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", k).lower()


# Renames for fields whose plain snake form would misfire the direction/scale
# heuristics (which key off substrings like "tokens") or read awkwardly.
# `*_seconds` suffixes are stripped generically below.
# Order matters: `price1m_` is normalised before the blended field is shortened.
FIELD_RENAME = {
    "output_tokens_per_second": "output_speed",   # a speed (max), not a price
    "time_to_first_token": "time_to_first_chunk",
    "price1m_": "price_1m_",
    "price_1m_blended7_to2_to1": "price_1m_blended",
    # The bulk `providers` listing and a model's own page spell these
    # identically-valued fields differently; collapse onto the providers name
    # so `row.setdefault` treats them as the same field instead of two.
    "it_bench_sre": "itbench_sre",
    "harvey_lab_all_pass": "harvey_lab",
    "automation_bench_partial_score": "automation_bench",
    # Model pages later lowercased some benchmark names; map them back onto
    # the names already in use so shared URLs keep working.
    "frontiercode": "frontier_code",
    "automationbench_partial_score": "automation_bench",
    "personalitybench_": "personality_bench_",
}


def field_name(dotted):
    """Snake-case a flattened dotted path and apply the renames above."""
    name = "_".join(snake(part) for part in dotted.split("."))
    name = re.sub(r"_seconds$", "", name)
    for a, b in FIELD_RENAME.items():
        name = name.replace(a, b)
    return name


def flatten(obj, prefix=""):
    """Flatten numeric leaves to snake_case field names via `field_name`."""
    out = {}
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[field_name(key)] = v
        elif isinstance(v, dict):
            out.update(flatten(v, f"{key}."))
    return out


# These nested objects on a model page duplicate `performanceByPromptType`'s
# "long" bucket value-for-value (verified across every enriched model so far),
# so skip them rather than add redundant fields for the same numbers.
MODEL_PAGE_DUPLICATE_KEYS = {"timescaleData", "endToEndResponseTime", "timeToFirstAnswerToken"}


def release_variants(release_slug, text):
    """A release page's model variants: variant slug -> its richest object.

    Each variant object names its release (`"release":{"slug":...}`), which
    sets it apart from the release's own `{"slug","name"}` object; the max-
    effort variant usually shares the release's slug. A variant also recurs
    in shallow stubs (chart entries, related-model links), so keep whichever
    copy has the most keys.
    """
    variants = {}
    for m in re.finditer(rf'"release":\{{"slug":"{re.escape(release_slug)}"', text):
        o = enclosing_object(text, m.start())
        if not (isinstance(o, dict) and o.get("slug") and o.get("shortName")):
            continue
        if len(o) > len(variants.get(o["slug"], ())):
            variants[o["slug"]] = o
    return variants


def model_page_fields(variant):
    """A release-page variant object's numeric leaves, flattened."""
    trimmed = {k: v for k, v in variant.items() if k not in MODEL_PAGE_DUPLICATE_KEYS}
    return flatten(trimmed)


def load_release_list(path="nav.json"):
    """AA's full release roster from the site nav: slug -> {name, creator, ...}.

    This is broader than the host entries below — it also carries releases
    no host currently reports pricing/performance for (e.g. brand-new
    releases AA hasn't wired into a provider comparison yet). Their variants
    still get rows, sourced entirely from their release page.
    """
    text = fetch_source(path, lambda: _fetch(NAV_URL))
    releases = json.loads(text).get("releases") if text else None
    if not releases:
        print(f"  ! no `releases` roster in `{path}`; models without hosts"
              " will be missing", file=sys.stderr)
        return {}
    return {r["slug"]: r for r in releases if isinstance(r, dict) and r.get("slug")}


def load_host_entries(text):
    """The listing's model×host entries (its table's `"initialRows":[...]`)."""
    i = text.find('"initialRows":[')
    if i == -1:
        sys.exit("no `\"initialRows\":[` host entries in `providers`;"
                 " data.js left unchanged")
    return decoder.raw_decode(text, i + len('"initialRows":'))[0]


# Since Intelligence Index v5 the bulk listing nests benchmark scores under
# `model.scores`, keyed by AA's evaluation slugs, instead of flat camelCase keys
# on `model`. Map each slug back to the key the listing used before, or, for
# benchmarks new to the listing, the key the model page uses (matched value for
# value against a live page). That keeps existing field names (and so shared
# URLs) stable, and lands the bulk and model-page copies of a score on the same
# field instead of two. Note `gdpval-aa-normalized` is the Elo the page calls
# `gdpval`, not the 0-1 fraction the old `gdpvalNormalized` key held.
SCORE_KEYS = {
    "aa-3d": "aa3dElo",
    "aa-analyst-agent": "analystAgent",
    "aa-briefcase": "briefcaseBreakdown.overall.elo",
    "aa-calendarbench": "calendarbench",
    "aa-inboxbench": "inboxbench",
    "aime-2025": "aime25",
    "apex-agents-aa": "apexAgents",
    "atlas-finance-aa": "atlasFinance",
    "artificial-analysis-long-context-reasoning": "lcr",
    "automationbench-aa": "automationBench",
    "code2video-aa": "code2videoElo",
    "critpt": "critpt",
    "critpt-v2-hard": "critptAgenticHard",
    "deeprsi": "deeprsiElo",
    "enterprise-ops-gym-aa": "enterpriseOpsGym",
    "frontiercode": "frontierCode",
    "frontiercode-2-0": "frontierCode20",
    "frontierphysics": "frontierphysics",
    "gdp-pdf": "gdpPdfAllPass",
    "gdpval-aa-normalized": "gdpval",
    "gpqa-diamond": "gpqa",
    "harvey-lab-aa": "harveyLab",
    "healthbench": "healthbench",
    "healthbench-professional": "healthbenchProfessional",
    "hle-diamond": "hleDiamond",
    "humanitys-last-exam": "hle",
    "ifbench": "ifbench",
    "itbench-aa": "itbenchSre",
    "livecodebench": "livecodebench",
    "mka": "mkaClimbWsr",
    "mlcr-aa": "mlcrOverall",
    "mmmu-pro": "mmmuPro",
    "omniscience-accuracy": "omniscienceAccuracy",
    "omniscience-non-hallucination": "omniscienceNonHallucination",
    "scicode": "scicode",
    "tau2-bench": "tau2",
    "tau3-banking": "tauBanking",
    "terminal-bench-science": "terminalBenchScience",
    "terminalbench-2-1": "terminalBench21",
    "terminalbench-4-0": "terminalBench40",
    "terminalbench-4-1": "terminalBench41",
    "terminalbench-hard": "terminalbenchHard",
    # A percentage here but a fraction as the model page's `tinkerbench`,
    # which covers every model this does, so drop it (None) rather than mix
    # units in one field.
    "tinkerbench-aa": None,
    "vials-aa": "vials",
}
unmapped_scores = set()


def hoist_scores(model):
    """`model` with its `scores` object flattened back onto it under SCORE_KEYS.

    Slugs SCORE_KEYS maps to None are dropped. Slugs missing from SCORE_KEYS still come through (snake-cased) so a new
    benchmark isn't lost, and are reported once at the end of the parse.
    """
    scores = model.get("scores") or {}
    hoisted = {}
    for k, v in scores.items():
        if k not in SCORE_KEYS:
            unmapped_scores.add(k)
        if (key := SCORE_KEYS.get(k, k.replace("-", "_"))) is not None:
            hoisted[key] = v
    # `flatten` turns dotted keys ("briefcaseBreakdown.overall.elo") into the same field name a
    # nested object would have produced.
    return {**{k: v for k, v in model.items() if k != "scores"}, **hoisted}


# Benchmark scores live on `model` and are identical across a model's hosts.
# Per-host `performance`/`features` are aggregated by median; `pricing` is kept
# whole per host and resolved to the cheapest one below.
HOST_SECTIONS = ("performance", "features")

# Each host entry's `model` names only its release, shared by all of that
# release's effort variants (Claude Sonnet 5.5 medium/high/xhigh/max), so
# group entries by release and resolve variants from the release pages.
release_entries = defaultdict(list)   # release slug -> its host entries
for o in load_host_entries(s):
    if release := ((o.get("model") or {}).get("release") or {}).get("slug"):
        release_entries[release].append(o)

# Releases AA lists but no host currently reports pricing/performance for:
# ones too new to have a provider comparison wired up yet, and deprecated
# ones (legacy and superseded models), which are kept for comparison since
# their pages still carry benchmark scores and last-known prices. Their
# variants get rows sourced entirely from the release page.
hostless_releases = [r for r in load_release_list() if r not in release_entries]

variants_by_release = {}   # release slug -> {variant slug -> variant object}
for release in [*release_entries, *hostless_releases]:
    text = fetch_release_page(release, INDEX_VERSION)
    if text is None:
        # Without its page a release's variants can't be told apart. Stop
        # rather than retry or hammer on (`fetch_release_page` printed the
        # error); pages fetched so far are cached, so a rerun resumes.
        sys.exit(f"stopping: fetch failed for {release}; data.js left unchanged")
    variants_by_release[release] = release_variants(release, text)


def display_names(variants):
    """Variant slug -> the name to show: its shortName, unless another shares it.

    AA gives some distinct models the same shortName ("Qwen3 VL 8B" for both
    the Instruct and the reasoning model, which are separate releases); those
    fall back to the full `name` ("Qwen3 VL 8B Instruct"), which stays
    distinct. The grapher keys rows by name, so names must be unique.
    """
    counts = Counter(v["shortName"] for v in variants.values())
    return {slug: v["shortName"] if counts[v["shortName"]] == 1 else v["name"]
            for slug, v in variants.items()}


display_name = display_names({slug: v for variants in variants_by_release.values()
                              for slug, v in variants.items()})


def match_variant(entry, variants):
    """The variant a host entry serves, or None if no variant fits.

    A host's `label` is the variant's `shortName`, sometimes followed by a
    host-specific tag ("Qwen3.5 122B A10B (non-reasoning) (FP4)"), so take
    the longest shortName the label starts with. The reasoning flag must
    agree too: it separates siblings that share a shortName, and stops a
    label whose own variant is missing from the page falling back to a
    sibling ("... (non-reasoning)" onto the reasoning one). A tie that
    neither settles is ambiguous, so it matches nothing rather than guess.
    """
    label = entry.get("label") or ""
    reasoning = entry["model"].get("reasoningModel")
    fits = [v for v in variants.values()
            if v.get("isReasoning") == reasoning
            and (label == v["shortName"] or label.startswith(v["shortName"] + " "))]
    longest = max((len(v["shortName"]) for v in fits), default=None)
    best = [v for v in fits if len(v["shortName"]) == longest]
    return best[0] if len(best) == 1 else None


models = {}          # slug -> model dict (with `name` injected for matching)
release_of = {}      # variant slug -> release slug
hosts = defaultdict(set)   # slug -> set of host slugs
host_pricing = defaultdict(list)   # slug -> one flattened `pricing` per host
host_data = defaultdict(lambda: defaultdict(list))
unmatched_labels = []
for release, o in [(r, o) for r, entries in release_entries.items() for o in entries]:
    variant = match_variant(o, variants_by_release[release])
    if variant is None:
        unmatched_labels.append(o.get("label"))
        continue
    slug = variant["slug"]
    release_of[slug] = release
    # eqbench/livebench matchers look at slug/name/short_name.
    model = {**hoist_scores(o["model"]), "slug": slug,
             "name": display_name[slug], "short_name": variant["shortName"]}
    if slug not in models or len(model) > len(models[slug]):
        models[slug] = model
    # Hosts are counted by `host.slug`. A host can list one model more than
    # once — a dated snapshot beside its alias, a "-turbo" endpoint beside the
    # standard one — and that is still one host, hence a set.
    if host_slug := (o.get("host") or {}).get("slug"):
        hosts[slug].add(host_slug)
    if pricing := flatten(o.get("pricing") or {}):
        host_pricing[slug].append(pricing)
    for section in HOST_SECTIONS:
        for f, v in flatten(o.get(section) or {}).items():
            host_data[slug][f].append(v)
if unmapped_scores:
    print(f"  ! no SCORE_KEYS entry for {sorted(unmapped_scores)}; using the"
          " slug as the field name", file=sys.stderr)
if unmatched_labels:
    print(f"  ! {len(unmatched_labels)} host entries match no variant on their"
          f" release page, skipped: {sorted(set(unmatched_labels))}", file=sys.stderr)

# Variants no host serves: every variant of a hostless release, plus any
# sibling of a hosted variant that has no host of its own. These get no
# host-derived fields; enrichment below fills them from the release page.
for release, variants in variants_by_release.items():
    for slug, v in variants.items():
        if slug in models:
            continue
        release_of[slug] = release
        models[slug] = {"slug": slug, "name": display_name[slug], "short_name": v["shortName"],
                        "creator": v.get("creator"), "isOpenWeights": v.get("isOpenWeights")}

for m in models.values():
    eff_rank = _EFFORT_RANK[_model_effort(m)]
    for n in _model_norms(m):
        AA_TOP_EFFORT[n] = min(AA_TOP_EFFORT.get(n, eff_rank), eff_rank)


def price_rank(pricing):
    """Sort key selecting a model's cheapest host, on a 3:1 input/output blend.

    Every host entry carries both token prices, unlike `costPerTask` (44% of
    entries) and the cache prices, so this is the only key that ranks the whole
    set. The blend is what makes it a ranking rather than a guess: cheapest-by-
    input alone picks a different host for 17 of the 218 multi-host models.
    """
    return (3 * pricing["price_1m_input_tokens"]
            + pricing["price_1m_output_tokens"]) / 4


def blended_price(pricing):
    """AA's headline blended price: 7 cache-hit : 2 input : 1 output tokens.

    Since Intelligence Index v5.0.1 the listing no longer carries
    `price1mBlended7To2To1`, only its parts; this reproduces the model pages'
    figure exactly. A host with no cache pricing bills cache hits at the full
    input rate, as AA does.
    """
    i = pricing["price_1m_input_tokens"]
    return (7 * pricing.get("cache_hit_price", i) + 2 * i
            + pricing["price_1m_output_tokens"]) / 10


rows = []
row_slugs = []
for slug, m in models.items():
    row = flatten(m)
    for f, vals in host_data[slug].items():
        row[f] = median(vals)
    # Pricing is one host's whole quote, not a per-field median across hosts.
    # A median mixes hosts — cheap input from one, dear output from another —
    # into a quote nobody actually offers, and a single reseller that hasn't
    # passed on a price cut drags the model up: Amazon Bedrock still lists
    # GPT-5.6 Luna at the pre-cut $1.10/$6.60 against OpenAI's $0.20/$1.20,
    # which medianed to a fictional $0.65/$3.90.
    if quotes := host_pricing[slug]:
        cheapest = min(quotes, key=price_rank)
        row.update(cheapest)
        row.setdefault("price_1m_blended", blended_price(cheapest))
    row["num_hosts"] = len(hosts[slug])
    row.update(eqbench_for(m))
    row.update(eqbench4_for(m))
    row.update(livebench_for(m))
    row.update(cursorbench_for(m))
    row.update(deepswe_for(m))
    row.update(simplebench_for(m))
    row.update(eci_for(m))
    row.update(frontiermath_for(m))
    row["name"] = m["name"] or slug
    row["creator"] = (m.get("creator") or {}).get("name", "")
    row["open_weights"] = bool(m.get("isOpenWeights"))
    rows.append(row)
    row_slugs.append(slug)


# --- Enrich every model from its release page ---------------------------------
# Release pages carry fields the bulk listing has dropped. Fields already set
# from the bulk listing win on overlap since they're aggregated across all of
# a model's hosts.
for slug, row in zip(row_slugs, rows):
    variant = variants_by_release[release_of[slug]][slug]
    for k, v in model_page_fields(variant).items():
        row.setdefault(k, v)
print(f"enriched {len(rows)} models from {len(variants_by_release)} release pages")

counts = Counter(k for r in rows for k in r if k not in ("name", "creator", "open_weights"))
fields = sorted(counts)
field_id = {k: f"f{i}" for i, k in enumerate(fields)}


def default_direction(field):
    """'min' if people usually want to minimize this metric, else 'max'."""
    if field == "context_window_tokens" or "non_hallucination" in field:
        return "max"
    if re.search(r"price|cost|time|latency|hallucination|tokens|num_incorrect|num_not_attempted", field):
        return "min"
    return "max"


def default_scale(field):
    """'log' for wide-range ratio quantities; 'linear' for bounded scores."""
    if re.search(r"price|cost|time|latency|tokens|num_hosts", field):
        return "log"
    return "linear"


PRETTY_PREFIX = {"eqbench3_": "EQB3", "eqbench4_": "EQB4",
                 "livebench_": "LiveBench", "deepswe_": "DeepSWE"}
PRETTY_EXACT = {"cursorbench": "CursorBench", "simplebench": "SimpleBench",
                "eci": "ECI (Epoch)",
                "swe_eci": "SWE-ECI (Epoch)",
                "frontiermath_tier4_v2": "FrontierMath Tier 4 (v2)"}


def pretty_name(field):
    """Convert snake_case / dot.separated field names to Title Case words."""
    if field in PRETTY_EXACT:
        return PRETTY_EXACT[field]
    for prefix, label in PRETTY_PREFIX.items():
        if field.startswith(prefix):
            return f"{label} " + pretty_name(field[len(prefix):])
    return " ".join(w.upper() if w in ("elo", "aime", "aq", "ttfc", "ci", "p25", "p50", "p75", "p95", "p5")
                   else w.capitalize()
                   for w in re.split(r"[_.]", field))


def sig4(v):
    """Round float to 4 significant figures; leave ints unchanged."""
    if not isinstance(v, float):
        return v
    rounded = float(f"{v:.4g}")
    return int(rounded) if rounded == int(rounded) else rounded


field_objects = [
    {"id": field_id[k], "name": k, "pretty_name": pretty_name(k),
     "direction": default_direction(k), "scale": default_scale(k)}
    for k in fields
]

# Rekey DATA rows: long field names → short ids, floats → 4 sig figs
short_rows = []
for r in rows:
    sr = {"name": r["name"], "creator": r["creator"], "open_weights": r["open_weights"]}
    for k, fid in field_id.items():
        if k in r:
            sr[fid] = sig4(r[k])
    short_rows.append(sr)

# An empty DATA renders a blank grapher; keep the last good data.js instead
# (this is how an upstream payload change shows up).
if not rows:
    sys.exit("no models parsed from `providers`; data.js left unchanged")

with open("data.js", "w") as f:
    f.write("const FIELDS = " + json.dumps(field_objects, indent=1) + ";\n")
    f.write("const DATA = " + json.dumps(short_rows) + ";\n")

print(f"{len(rows)} models, {len(fields)} numeric fields")
