"""
The `pdatum` command.

Built on pkanban's model (typer, rich, `--json` everywhere, errors on stderr),
with the fixes pkanban needed: Click's Windows expansion of `~` and wildcards
is off, `--json` and `--api-key` are only taken from where they can be ours
(never from another option's value, never after `--`), and long text never
has to pass through a shell.

Streams -- `jobs pull`, `jobs changes`, `employers pull`, `companies pull`,
`warn pull`, `warn changes`, `franchises pull`, `franchises changes`, `raises
pull`, `raises changes`, `plans pull`, `plans changes`, `osha pull`, `osha
changes` -- write JSON lines to stdout and progress to stderr, in either mode,
so they can be piped straight into a file or another tool.
"""

import json
import os
import sys
from typing import List, Optional

import typer
from rich.table import Table

from pdatum import __version__, config, timespec
from pdatum.client import Client, PdatumError
from pdatum.output import (
    configure_streams,
    console,
    emit,
    emit_error,
    esc,
    line,
    progress,
    run_quietly,
    set_json_output,
)

app = typer.Typer(
    help="Job postings and the employers behind them, for scripts and agents. "
    "Start with: pdatum skill",
    no_args_is_help=True,
    add_completion=False,
)
jobs_app = typer.Typer(help="Job postings.", no_args_is_help=True)
employers_app = typer.Typer(help="Employer records, with facts and their sources.", no_args_is_help=True)
key_app = typer.Typer(help="Store or forget your API key.", no_args_is_help=True)
bdc_app = typer.Typer(
    help="BDC books: what a lender reports lending, read from its SEC filings, by ticker.",
    no_args_is_help=True,
)
companies_app = typer.Typer(
    help="The registry: every private company a BDC we read holds, under every name it is filed as.",
    no_args_is_help=True,
)
warn_app = typer.Typer(
    help="State WARN notices: layoffs and closures, every one from the states we read.",
    no_args_is_help=True,
)
franchises_app = typer.Typer(
    help="Franchise filings: franchisors' registrations and exemption notices, every one "
    "from the states we read.",
    no_args_is_help=True,
)
raises_app = typer.Typer(
    help="Private capital raises: every Form D an operating company has filed with the SEC "
    "since 2008.",
    no_args_is_help=True,
)
plans_app = typer.Typer(
    help="Benefit plans: every employer plan's yearly Form 5500 since 2019, and how many "
    "people it covers.",
    no_args_is_help=True,
)
osha_app = typer.Typer(
    help="OSHA inspections: every workplace inspection opened since 2019, and why OSHA went.",
    no_args_is_help=True,
)
app.add_typer(jobs_app, name="jobs")
app.add_typer(employers_app, name="employers")
app.add_typer(bdc_app, name="bdc")
app.add_typer(companies_app, name="companies")
app.add_typer(warn_app, name="warn")
app.add_typer(franchises_app, name="franchises")
app.add_typer(raises_app, name="raises")
app.add_typer(plans_app, name="plans")
app.add_typer(osha_app, name="osha")
app.add_typer(key_app, name="key")


def _version(value: bool):
    if value:
        emit({"version": __version__}, lambda: console.print(f"pdatum {__version__}"))
        raise typer.Exit()


@app.callback()
def root(
    json_out: bool = typer.Option(
        False, "--json", help="Print results as JSON. Or set PDATUM_OUTPUT=json."
    ),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", "-k", help="Use this key for this command only."
    ),
    version: bool = typer.Option(
        False, "--version", "-V", callback=_version, is_eager=True, help="Show the version."
    ),
):
    """pdatum"""
    # main() usually takes these off argv before typer sees them, so they work
    # after the subcommand too; declaring them here puts them in --help.
    if json_out:
        set_json_output(True)
    if api_key:
        config.set_runtime_key(api_key)


def client(need_key=True):
    key, _ = config.api_key()
    if need_key and not key:
        raise PdatumError(
            "No API key. Set PDATUM_API_KEY, pass --api-key, or run: pdatum key save <key>",
            code="missing_key",
        )
    return Client(config.base_url(), key)


def when(value, name):
    """A --posted-since style option, parsed, or a usage error that says why."""
    if value is None:
        return None
    try:
        return timespec.parse(value)
    except ValueError as e:
        raise typer.BadParameter(str(e), param_hint=name)


# -- shared options -------------------------------------------------------------

BRAND = typer.Option(None, "--brand", help="jobwolverine or rxraven. Both if omitted.")
EMPLOYER = typer.Option(None, "--employer", help="An employer slug (see: pdatum employers list).")
QUERY = typer.Option(None, "--q", "-q", help="Text in the position or company.")
LOCATION = typer.Option(None, "--location", help="Text in the location.")
REMOTE = typer.Option(None, "--remote/--not-remote", help="Only remote jobs, or only not.")
SINCE = typer.Option(None, "--posted-since", help="2026-09-01, 7d, or epoch seconds.")
BEFORE = typer.Option(None, "--posted-before", help="2026-09-01, 7d, or epoch seconds.")


def job_filters(brand, employer, q, location, remote, posted_since, posted_before):
    return dict(
        brand=brand,
        employer=employer,
        q=q,
        location=location,
        remote=remote,
        posted_since=when(posted_since, "--posted-since"),
        posted_before=when(posted_before, "--posted-before"),
    )


def fraction(shown, total):
    """Coverage first, the way #430 asks: '20 of 1,234'."""
    return f"{shown:,} of {total:,}" if total is not None else f"{shown:,}"


# -- jobs -----------------------------------------------------------------------


@jobs_app.command("count")
def jobs_count(
    brand: Optional[str] = BRAND, employer: Optional[str] = EMPLOYER,
    q: Optional[str] = QUERY, location: Optional[str] = LOCATION,
    remote: Optional[bool] = REMOTE, posted_since: Optional[str] = SINCE,
    posted_before: Optional[str] = BEFORE,
):
    """How many open jobs match. Cheap: size a query before pulling it."""
    body = client().get(
        "/jobs/count", **job_filters(brand, employer, q, location, remote, posted_since, posted_before)
    )
    emit(body["data"], lambda: console.print(f"{body['data']['count']:,}"))


def fact_value(value):
    """A fact's value for a person: text as it is, anything structured as JSON.

    str() of a list or dict is a Python repr (single quotes, True, None), which
    is neither what the API returned nor something to paste into jq.
    """
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def job_table(jobs):
    table = Table(show_edge=False, pad_edge=False)
    for column in ("id", "posted", "company", "position", "location"):
        table.add_column(column, overflow="fold")
    for j in jobs:
        table.add_row(
            str(j["id"]),
            timespec.show(j["posted_at"] or j["first_seen_at"])[:10],
            esc(j["company"] or ""), esc(j["position"] or ""),
            esc((j["location"] or "") + (" (remote)" if j["remote"] else "")),
        )
    return table


@jobs_app.command("search")
def jobs_search(
    brand: Optional[str] = BRAND, employer: Optional[str] = EMPLOYER,
    q: Optional[str] = QUERY, location: Optional[str] = LOCATION,
    remote: Optional[bool] = REMOTE, posted_since: Optional[str] = SINCE,
    posted_before: Optional[str] = BEFORE,
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500, help="How many to show."),
):
    """The newest open jobs that match: one page. For all of them, use pull."""
    body = client().get(
        "/jobs", limit=limit,
        **job_filters(brand, employer, q, location, remote, posted_since, posted_before),
    )

    def render():
        console.print(job_table(body["data"]))
        more = " -- pdatum jobs pull for all of them" if body["next_cursor"] else ""
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}{more}[/dim]")

    emit(body, render)


@jobs_app.command("get")
def jobs_get(job_id: int = typer.Argument(..., help="The job's id.")):
    """One job, open or closed, with its full description."""
    job = client().get(f"/jobs/{job_id}")["data"]

    def render():
        state = "open" if job["open"] else "[red]closed[/red]"
        console.print(f"[bold]{esc(job['position'])}[/bold] -- {esc(job['company'] or '?')} ({state})")
        console.print(
            f"{esc(job['location'] or 'no location')}{' - remote' if job['remote'] else ''}  |  "
            f"posted {timespec.show(job['posted_at'])}  |  "
            f"first seen {timespec.show(job['first_seen_at'])}"
        )
        if job["salary_min"] or job["salary_max"]:
            console.print(f"salary {job['salary_min'] or '?'}-{job['salary_max'] or '?'} "
                          f"{esc(job['salary_currency'])}")
        console.print(f"apply: {esc(job['application_url'])}")
        console.print()
        console.print(job["description"], markup=False)

    emit(job, render)


def pull_progress(noun):
    def report(received, total):
        progress(f"pulled {fraction(received, total)} {noun}")
    return report


@jobs_app.command("pull")
def jobs_pull(
    brand: Optional[str] = BRAND, employer: Optional[str] = EMPLOYER,
    q: Optional[str] = QUERY, location: Optional[str] = LOCATION,
    remote: Optional[bool] = REMOTE, posted_since: Optional[str] = SINCE,
    posted_before: Optional[str] = BEFORE,
    full: bool = typer.Option(False, "--full", help="Whole descriptions, not excerpts."),
    max_records: Optional[int] = typer.Option(None, "--max", min=1, help="Stop after this many."),
):
    """Every open job that matches, as JSON lines on stdout."""
    filters = job_filters(brand, employer, q, location, remote, posted_since, posted_before)
    written = 0
    for job in client().pages(
        "/jobs", on_page=pull_progress("jobs"),
        detail="full" if full else "summary", limit=100 if full else 500, **filters,
    ):
        line(job)
        written += 1
        if max_records and written >= max_records:
            break


@jobs_app.command("changes")
def jobs_changes(
    since: str = typer.Option(..., "--since", help="2026-09-01, 7d, or epoch seconds."),
    brand: Optional[str] = BRAND,
    full: bool = typer.Option(False, "--full", help="Whole descriptions, not excerpts."),
):
    """
    Every job added, closed or reopened since then, as JSON lines. Upsert by
    id; closed jobs arrive with "open": false. The last line on stderr says
    what --since to use next time.
    """
    start = when(since, "--since")
    latest = None
    for job in client().pages(
        "/jobs/changes", on_page=pull_progress("changes"),
        since=start, brand=brand, detail="full" if full else "summary",
        limit=100 if full else 500,
    ):
        line(job)
        latest = job["changed_at"]
    # Minus one: times are whole seconds, so re-reading the last second is
    # what guarantees nothing that landed in it is missed. See the API docs.
    resume = (latest - 1) if latest is not None else start
    progress(f"next time: pdatum jobs changes --since {resume}")


# -- employers --------------------------------------------------------------------


EMPLOYER_Q = typer.Option(None, "--q", "-q", help="Text in the name.")
DOMAIN = typer.Option(None, "--domain", help="An exact domain, e.g. pfizer.com.")
EMPLOYER_BRAND = typer.Option(None, "--brand", help="Only employers with open jobs there.")


def hiring_word(value):
    return {True: "yes", False: "no", None: "unknown"}[value]


@employers_app.command("list")
def employers_list(
    q: Optional[str] = EMPLOYER_Q, domain: Optional[str] = DOMAIN,
    brand: Optional[str] = EMPLOYER_BRAND,
    limit: int = typer.Option(50, "--limit", "-n", min=1, max=500),
):
    """Employer records: one page. For all of them, use pull."""
    body = client().get("/employers", q=q, domain=domain, brand=brand, limit=limit)

    def render():
        table = Table(show_edge=False, pad_edge=False)
        for column in ("slug", "name", "domain", "open jobs", "hiring"):
            table.add_column(column, overflow="fold")
        for e in body["data"]:
            table.add_row(
                esc(e["slug"]), esc(e["name"]), esc(e["domain"] or ""),
                str(sum(e["open_postings"].values())), hiring_word(e["hiring"]),
            )
        console.print(table)
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}[/dim]")

    emit(body, render)


@employers_app.command("pull")
def employers_pull(
    q: Optional[str] = EMPLOYER_Q, domain: Optional[str] = DOMAIN,
    brand: Optional[str] = EMPLOYER_BRAND,
):
    """Every employer record that matches, as JSON lines on stdout."""
    for employer in client().pages(
        "/employers", on_page=pull_progress("employers"),
        q=q, domain=domain, brand=brand, limit=500,
    ):
        line(employer)


@employers_app.command("get")
def employers_get(slug: str = typer.Argument(..., help="The employer's slug.")):
    """One employer: open jobs per brand, every fact with its source, and history."""
    e = client().get(f"/employers/{slug}")["data"]

    def render():
        console.print(f"[bold]{esc(e['name'])}[/bold] ({esc(e['slug'])})  {esc(e['domain'] or '')}")
        postings = ", ".join(f"{b} {n}" for b, n in e["open_postings"].items())
        console.print(f"open jobs: {esc(postings)}  |  hiring: {hiring_word(e['hiring'])}")
        if e["facts"]:
            table = Table(show_edge=False, pad_edge=False, title="facts")
            for column in ("key", "value", "source", "observed"):
                table.add_column(column, overflow="fold")
            for f in e["facts"]:
                table.add_row(esc(f["key"]), esc(fact_value(f["value"])), esc(f["source"]),
                              timespec.show(f["observed_at"]))
            console.print(table)
        else:
            console.print("[dim]no facts recorded[/dim]")

    emit(e, render)


# -- federal awards ------------------------------------------------------------------

AWARD_TYPES = (("contracts", "contracts"), ("idvs", "IDVs"), ("grants", "grants"))


def day(epoch):
    """An epoch as a UTC date; '-' for none."""
    return timespec.show(epoch)[:10] if epoch is not None else "-"


def money(amount):
    # An IDV has no amount of its own: null, shown as a dash, never $0.
    return "-" if amount is None else f"${amount:,.0f}"


@app.command("awards")
def awards(
    names: Optional[List[str]] = typer.Argument(
        None, help="The company's name. More than one for other names it goes by, up to 5."),
    employer: Optional[str] = EMPLOYER,
):
    """Federal contracts, IDVs and grants to a company, from USAspending.gov."""
    if not names and not employer:
        raise typer.BadParameter("give a company name, or --employer SLUG", param_hint="NAME")
    data = client().get("/awards", name=list(names) if names else None, employer=employer)["data"]

    def render():
        if not data["found"]:
            console.print(f"no federal awards to a recipient named {esc(' / '.join(data['names']))}")
        for r in data["recipients"]:
            flag = "  [yellow]one-word name: confirm it is this company[/yellow]" if r["one_word_name"] else ""
            console.print(f"[bold]{esc(r['name'])}[/bold]{flag}")
            table = Table(show_edge=False, pad_edge=False)
            for column in ("type", "awards", "obligated", "latest end", "agencies"):
                table.add_column(column, overflow="fold")
            for key, label in AWARD_TYPES:
                g = r.get(key)
                if g:
                    table.add_row(label, f"{g['count']:,}" + ("+" if g["capped"] else ""),
                                  money(g["amount"]), day(g["latest_period_end"]),
                                  esc(", ".join(g["agencies"])))
            console.print(table)
            if any(r.get(k, {}).get("capped") for k, _ in AWARD_TYPES):
                console.print("[dim]+ more awards than were read: counts and amounts are the largest only[/dim]")
        if data["loans_only"]:
            console.print(f"[dim]loans only, not counted: {esc(', '.join(data['loans_only']))}[/dim]")
        console.print(f"[dim]{esc(data['source'])}, fetched {timespec.show(data['observed_at'])} UTC[/dim]")

    emit(data, render)


# -- BDC books ----------------------------------------------------------------------

TICKER = typer.Argument(..., help="The lender's ticker, e.g. WHF, or its CIK.")


def book_path(ticker, table=None):
    from urllib.parse import quote

    path = "/bdc/books/" + quote(ticker.strip().upper(), safe="")
    return path + "/" + table if table else path


def book(c, ticker, **params):
    """
    A book's manifest, or what its read is doing (a 202): asking for a lender
    never read starts its read. A 404 says why there is nothing to read -- not
    a BDC, or a read that failed -- and gets how to read it again from here.

    A server from before that answered a lender never read with a 404 naming
    the API's POST; that one gets the command instead.
    """
    try:
        return c.get(book_path(ticker), pending_ok=True, **params)["data"]
    except PdatumError as e:
        if e.status != 404:
            raise
        t = ticker.strip().upper()
        if "POST " in e.message:
            message = f"No book for {t}: nobody has asked for it. Ask with: pdatum bdc request {t}"
        elif params.get("recorded_at") is not None:
            message = e.message
        else:
            message = f"{e.message} To read it again now: pdatum bdc request {t}"
        raise PdatumError(message, code=e.code, status=e.status)


@bdc_app.command("request")
def bdc_request(ticker: str = TICKER):
    """
    Read a lender now: again, for what it has filed since, or after a read that
    failed. pdatum bdc book starts a lender's first read by itself.
    """
    data = client().post("/bdc/books", {"ticker": ticker})["data"]
    emit(data, lambda: console.print(
        f"{esc(data['ticker'])}: {esc(data['status'])}. "
        f"Follow it with: pdatum bdc book {esc(data['ticker'])}"
    ))


def show_book(data):
    if "version" not in data:
        console.print(f"{esc(data['ticker'])}: {esc(data['status'])}, not read yet")
        console.print(f"[dim]A first read takes a while. Ask again later: "
                      f"pdatum bdc book {esc(data['ticker'])}[/dim]", soft_wrap=True)
        return
    as_of = timespec.show(data["as_of"])[:10] if data["as_of"] else "-"
    console.print(f"[bold]{esc(data['name'])}[/bold] ({esc(data['ticker'])})  "
                  f"{esc(data['status'])}  version {esc(data['version'])}")
    console.print(f"{data['quarters']} quarters to {as_of}; "
                  f"recorded {timespec.show(data['recorded_at'])}")
    table = Table(show_edge=False, pad_edge=False)
    for column in ("table", "rows"):
        table.add_column(column)
    for name, meta in data["tables"].items():
        table.add_row(esc(name), f"{meta['rows']:,}")
    console.print(table)
    for caveat in data.get("caveats", []):
        console.print(f"- {esc(caveat)}", soft_wrap=True)
    if data.get("request"):
        console.print(f"[dim]a newer read is {esc(data['request']['status'])}[/dim]")


@bdc_app.command("book")
def bdc_book(
    ticker: str = TICKER,
    recorded_at: Optional[str] = typer.Option(
        None, "--recorded-at", help="The book as we held it then: 2026-09-01, 7d, or epoch seconds."),
):
    """A lender's book: its status, version, tables, and the caveats to read first."""
    data = book(client(), ticker, recorded_at=when(recorded_at, "--recorded-at"))
    emit(data, lambda: show_book(data))


@bdc_app.command("pull")
def bdc_pull(
    ticker: str = TICKER,
    out: Optional[str] = typer.Option(
        None, "--out", "-o", help="The folder to write to; TICKER-VERSION if omitted."),
    version: Optional[str] = typer.Option(
        None, "--book-version", help="Refuse unless the book is at this version (from: pdatum bdc book)."),
):
    """
    Write a lender's whole book to a folder: manifest.json and one JSON-lines
    file per table, each checked against the manifest. Progress goes to stderr.
    """
    c = client()
    data = book(c, ticker)
    if "version" not in data:
        raise PdatumError(f"{data['ticker']} has no book yet: it is {data['status']}. "
                          f"Follow it with: pdatum bdc book {data['ticker']}")
    if version and version != data["version"]:
        raise PdatumError(f"{data['ticker']}'s book is at version {data['version']}, not {version}. "
                          "Pull it without --book-version for the current one.")
    folder = out or f"{data['ticker'].lower()}-{data['version']}"
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
    written = {}
    for name, meta in data["tables"].items():
        digest, rows, _ = c.download(book_path(data["ticker"], name),
                                     os.path.join(folder, name + ".jsonl"),
                                     version=data["version"])
        if digest != meta["sha256"]:
            raise PdatumError(f"{name} arrived different from what the manifest promises "
                              f"(sha256 {digest[:12]}, expected {meta['sha256'][:12]}). Pull again.")
        written[name] = rows
        progress(f"{name}: {rows:,} rows")
    result = {"folder": folder, "ticker": data["ticker"], "version": data["version"],
              "tables": written}
    emit(result, lambda: console.print(folder, markup=False, soft_wrap=True))


# -- companies: the registry ----------------------------------------------------------

COMPANY_Q = typer.Option(None, "--q", "-q", help="Text in any of its current names.")
LENDER = typer.Option(None, "--lender", help="Only companies this lender holds: its slug or ticker.")
COMPANY_DOMAIN = typer.Option(None, "--domain", help="An exact domain.")
NAME = typer.Argument(..., help='The company\'s name, as you have it. Quote it: "Acme Buyer, Inc."')


def company_path(slug):
    from urllib.parse import quote

    return "/companies/" + quote(slug.strip(), safe="")


def name_of(words):
    """A name typed as several words, unquoted, is still one name."""
    return " ".join(words)


@companies_app.command("list")
def companies_list(
    q: Optional[str] = COMPANY_Q, lender: Optional[str] = LENDER,
    domain: Optional[str] = COMPANY_DOMAIN,
    limit: int = typer.Option(50, "--limit", "-n", min=1, max=500),
):
    """Companies in the registry: one page. For all of them, use pull."""
    body = client().get("/companies", q=q, lender=lender, domain=domain, limit=limit)

    def render():
        table = Table(show_edge=False, pad_edge=False)
        for column in ("slug", "name", "names", "lenders"):
            table.add_column(column, overflow="fold")
        for c in body["data"]:
            table.add_row(esc(c["slug"]), esc(c["name"]), str(len(c["names"])),
                          esc(", ".join(c["lenders"])))
        console.print(table)
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}[/dim]")

    emit(body, render)


@companies_app.command("pull")
def companies_pull(
    q: Optional[str] = COMPANY_Q, lender: Optional[str] = LENDER,
    domain: Optional[str] = COMPANY_DOMAIN,
):
    """Every company that matches, as JSON lines on stdout."""
    for company in client().pages(
        "/companies", on_page=pull_progress("companies"),
        q=q, lender=lender, domain=domain, limit=500,
    ):
        line(company)


@companies_app.command("get")
def companies_get(slug: str = typer.Argument(..., help="The company's slug.")):
    """
    One company: every name it is filed under, and each lender that holds it.
    A slug merged into another company says which.
    """
    c = client().get(company_path(slug))["data"]

    def render():
        if c.get("merged_into"):
            console.print(f"{esc(c['slug'])} was merged into {esc(c['merged_into'])} on "
                          f"{day(c['merged_at'])}. Follow it with: "
                          f"pdatum companies get {esc(c['merged_into'])}", soft_wrap=True)
            return
        console.print(f"[bold]{esc(c['name'])}[/bold] ({esc(c['slug'])})  {esc(c['domain'] or '')}")
        if c.get("employer"):
            console.print(f"employer: {esc(c['employer'])}")
        table = Table(show_edge=False, pad_edge=False, title="names")
        for column in ("name", "kind", "source", "recorded"):
            table.add_column(column, overflow="fold")
        for n in c["names"]:
            table.add_row(esc(n["name"]), esc(n["kind"]), esc(n["source"]), day(n["recorded_at"]))
        for n in c.get("retired_names") or []:
            table.add_row(f"[dim]{esc(n['name'])}[/dim]", "retired", esc(n["source"]),
                          day(n["retired_at"]))
        console.print(table)
        held = Table(show_edge=False, pad_edge=False, title="held by")
        for column in ("lender", "ticker", "book", "first as of", "last as of"):
            held.add_column(column)
        for h in c.get("held_by") or []:
            held.add_row(esc(h["lender"]), esc(h["ticker"] or ""), esc(h["book"]),
                         day(h["first_as_of"]), day(h["last_as_of"]))
        console.print(held)

    emit(c, render)


def show_answer(data):
    """What the registry said a name is, and how a search for it stands."""
    name = data["name"]
    if data["status"] == "matched":
        console.print(f"{esc(name)}: [bold]{esc(data['company'])}[/bold]")
    elif data["status"] == "ambiguous":
        console.print(f"{esc(name)} is more than one company; none is chosen:")
        for c in data["candidates"]:
            console.print(f"  {esc(c['company'])}  {esc(c['name'])}")
    else:
        console.print(f"no company we hold is named {esc(name)}")
        if data.get("similar"):
            console.print("[dim]similar, and none of them a match:[/dim]")
            for s in data["similar"]:
                console.print(f"  {esc(s['company'])}  {esc(s['name'])}  [dim]({esc(s['how'])})[/dim]")
    req = data.get("request")
    if req:
        console.print(f"search: {esc(req['status'])}, asked {timespec.show(req['requested_at'])}")
        for lender in req.get("lenders") or []:
            console.print(f"  {esc(lender['name'] or lender['cik'])} ({esc(lender['cik'])}): "
                          f"{esc(lender['status'] or '')}")
        if req.get("message"):
            console.print(f"[dim]{esc(req['message'])}[/dim]", soft_wrap=True)
        if req["status"] in ("queued", "searching", "reading"):
            console.print(f"[dim]Follow it with: pdatum companies resolve {esc(json.dumps(name))}[/dim]",
                          soft_wrap=True)
    elif data["status"] == "unknown":
        console.print(f"[dim]To search EDGAR for it: pdatum companies request {esc(json.dumps(name))}[/dim]",
                      soft_wrap=True)


@companies_app.command("resolve")
def companies_resolve(name: List[str] = NAME):
    """What a name is, from what the registry holds: matched, ambiguous or unknown. Starts nothing."""
    data = client().get("/companies/resolve", name=name_of(name))["data"]
    emit(data, lambda: show_answer(data))


@companies_app.command("request")
def companies_request(name: List[str] = NAME):
    """
    The same answer, for any name. One we do not hold is searched for on EDGAR,
    and the BDCs that name it are read; that takes a while. Follow it with: pdatum
    companies resolve.
    """
    data = client().post("/companies/resolve", {"name": name_of(name)})["data"]
    emit(data, lambda: show_answer(data))


# -- WARN notices -----------------------------------------------------------------

STATE = typer.Option(None, "--state", "-s", help="A two-letter state code. Repeat it for more.")
WARN_COMPANY = typer.Option(None, "--company", help="A company slug (see: pdatum companies list).")
WARN_EMPLOYER = typer.Option(None, "--employer", help="An employer slug (see: pdatum employers list).")
WARN_Q = typer.Option(None, "--q", "-q", help="Text in the employer's name, as the state wrote it.")
NOTICE_SINCE = typer.Option(None, "--notice-since", help="2026-09-01, 7d, or epoch seconds.")
NOTICE_BEFORE = typer.Option(None, "--notice-before", help="2026-09-01, 7d, or epoch seconds.")


def warn_filters(state, company, employer, q, notice_since, notice_before):
    return dict(
        state=[s.strip().lower() for s in state] if state else None,
        company=company, employer=employer, q=q,
        notice_since=when(notice_since, "--notice-since"),
        notice_before=when(notice_before, "--notice-before"),
    )


def note_unread(body, states_command="pdatum warn states"):
    """
    The states the server left out of this answer, on stderr, where a count
    piped into a script never meets it: a state not read yet has no records
    here, which is not the same as having none.
    """
    if body.get("unread"):
        progress("not in this answer, not read yet: %s. Which and why: %s"
                 % (", ".join(s.upper() for s in body["unread"]), states_command))


def warn_table(notices):
    table = Table(show_edge=False, pad_edge=False)
    for column in ("id", "notice", "state", "employer", "workers", "location", "ours"):
        table.add_column(column, overflow="fold")
    for n in notices:
        ours = ", ".join(x for x in (n["company"], n["employer_slug"]) if x)
        table.add_row(
            str(n["id"]), day(n["notice_at"]), esc(n["state"].upper()), esc(n["employer"]),
            "-" if n["workers"] is None else f"{n['workers']:,}",
            esc(n["location"] or ""), esc(ours),
        )
    return table


@warn_app.command("list")
def warn_list(
    state: Optional[List[str]] = STATE, company: Optional[str] = WARN_COMPANY,
    employer: Optional[str] = WARN_EMPLOYER, q: Optional[str] = WARN_Q,
    notice_since: Optional[str] = NOTICE_SINCE, notice_before: Optional[str] = NOTICE_BEFORE,
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500, help="How many to show."),
):
    """
    The newest notices that match: one page. For all of them, use pull. "ours"
    is the company and employer record the employer's name is, when it is one.
    """
    body = client().get(
        "/warn", limit=limit,
        **warn_filters(state, company, employer, q, notice_since, notice_before),
    )
    note_unread(body)

    def render():
        console.print(warn_table(body["data"]))
        more = " -- pdatum warn pull for all of them" if body["next_cursor"] else ""
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}{more}. "
                      f"Which states are read: pdatum warn states[/dim]", soft_wrap=True)

    emit(body, render)


@warn_app.command("count")
def warn_count(
    state: Optional[List[str]] = STATE, company: Optional[str] = WARN_COMPANY,
    employer: Optional[str] = WARN_EMPLOYER, q: Optional[str] = WARN_Q,
    notice_since: Optional[str] = NOTICE_SINCE, notice_before: Optional[str] = NOTICE_BEFORE,
):
    """How many notices match."""
    body = client().get(
        "/warn/count", **warn_filters(state, company, employer, q, notice_since, notice_before))
    note_unread(body)
    data = dict(body["data"], **({"unread": body["unread"]} if "unread" in body else {}))
    emit(data, lambda: console.print(f"{data['count']:,}"))


@warn_app.command("pull")
def warn_pull(
    state: Optional[List[str]] = STATE, company: Optional[str] = WARN_COMPANY,
    employer: Optional[str] = WARN_EMPLOYER, q: Optional[str] = WARN_Q,
    notice_since: Optional[str] = NOTICE_SINCE, notice_before: Optional[str] = NOTICE_BEFORE,
    max_records: Optional[int] = typer.Option(None, "--max", min=1, help="Stop after this many."),
):
    """Every notice that matches, as JSON lines on stdout."""
    filters = warn_filters(state, company, employer, q, notice_since, notice_before)
    written = 0
    for notice in client().pages("/warn", on_page=pull_progress("notices"), on_first=note_unread,
                                 limit=500, **filters):
        line(notice)
        written += 1
        if max_records and written >= max_records:
            break


@warn_app.command("changes")
def warn_changes(
    since: str = typer.Option(..., "--since", help="2026-09-01, 7d, or epoch seconds."),
    state: Optional[List[str]] = STATE,
):
    """
    Every notice read for the first time, or newly linked to a company or
    employer record, since then, as JSON lines. Upsert by id. The last line on
    stderr says what --since to use next time.
    """
    start = when(since, "--since")
    latest = None
    for notice in client().pages(
        "/warn/changes", on_page=pull_progress("changes"), on_first=note_unread,
        since=start, limit=500, state=[s.strip().lower() for s in state] if state else None,
    ):
        line(notice)
        latest = notice["changed_at"]
    resume = (latest - 1) if latest is not None else start
    progress(f"next time: pdatum warn changes --since {resume}")


@warn_app.command("states")
def warn_states():
    """
    Every state, whether we read it or not, and why not. Read this before
    counting anything by state: a state we don't read isn't one with no layoffs.
    """
    data = client().get("/warn/states")["data"]

    def render():
        table = Table(show_edge=False, pad_edge=False)
        for column in ("state", "last read", "notices", "newest", "not read because"):
            table.add_column(column, overflow="fold")
        for s in data:
            if s["read"]:
                table.add_row(esc(s["state"].upper()), day(s["last_read_at"]),
                              f"{s['notices']:,}", day(s["last_notice_at"]),
                              "" if s["last_read_at"] else "[dim]waiting for its first read[/dim]")
            else:
                table.add_row(f"[dim]{esc(s['state'].upper())}[/dim]", "",
                              f"{s['notices']:,}" if s["notices"] else "", "",
                              f"[dim]{esc(s['unread_because'] or '')}[/dim]")
        console.print(table)
        read = sum(1 for s in data if s["read"])
        console.print(f"[dim]{read} of {len(data)} read[/dim]")

    emit(data, render)


# -- franchise filings -------------------------------------------------------------

FRANCHISE_COMPANY = typer.Option(None, "--company", help="A company slug (see: pdatum companies list).")
FRANCHISE_EMPLOYER = typer.Option(None, "--employer", help="An employer slug (see: pdatum employers list).")
FRANCHISE_Q = typer.Option(None, "--q", "-q", help="Text in the franchisor's names, as the state wrote them.")
FRANCHISE_STATUS = typer.Option(None, "--status", help="registered, exempt, expired or terminated.")
FILED_SINCE = typer.Option(None, "--filed-since", help="2026-09-01, 7d, or epoch seconds.")
FILED_BEFORE = typer.Option(None, "--filed-before", help="2026-09-01, 7d, or epoch seconds.")
FRANCHISE_STATES = "pdatum franchises states"


def franchise_filters(state, company, employer, q, status, filed_since, filed_before):
    return dict(
        state=[s.strip().lower() for s in state] if state else None,
        company=company, employer=employer, q=q, status=status,
        filed_since=when(filed_since, "--filed-since"),
        filed_before=when(filed_before, "--filed-before"),
    )


def note_unread_franchises(body):
    note_unread(body, FRANCHISE_STATES)


def franchise_table(filings):
    """
    One row a filing: the franchisor, with its brands on a dim line beneath, so
    the names keep the width. The address is in --json.
    """
    table = Table(show_edge=False, pad_edge=False)
    for column in ("id", "filed", "state", "status"):
        table.add_column(column, no_wrap=True)
    table.add_column("franchisor", overflow="fold", ratio=3)
    table.add_column("ours", overflow="fold", ratio=2)
    for f in filings:
        brands = ", ".join(n["name"] for n in f["names"] if n["kind"] == "trade")
        franchisor = esc(f["name"]) + (f"\n[dim]{esc(brands)}[/dim]" if brands else "")
        company = f["company"] and (f["company"] + (" (reviewed)" if f["evidence"] else ""))
        ours = ", ".join(x for x in (company, f["employer_slug"]) if x)
        table.add_row(str(f["id"]), day(f["filed_at"]), esc(f["state"].upper()),
                      esc(f["status"] or ""), franchisor, esc(ours))
    return table


@franchises_app.command("list")
def franchises_list(
    state: Optional[List[str]] = STATE, company: Optional[str] = FRANCHISE_COMPANY,
    employer: Optional[str] = FRANCHISE_EMPLOYER, q: Optional[str] = FRANCHISE_Q,
    status: Optional[str] = FRANCHISE_STATUS,
    filed_since: Optional[str] = FILED_SINCE, filed_before: Optional[str] = FILED_BEFORE,
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500, help="How many to show."),
):
    """
    The newest filings that match: one page. For all of them, use pull. "ours"
    is the company a filing links to -- by name, or "(reviewed)" when a person
    recorded why -- and the employer record its name is.
    """
    body = client().get(
        "/franchises", limit=limit,
        **franchise_filters(state, company, employer, q, status, filed_since, filed_before),
    )
    note_unread_franchises(body)

    def render():
        console.print(franchise_table(body["data"]))
        more = " -- pdatum franchises pull for all of them" if body["next_cursor"] else ""
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}{more}. "
                      f"Which states are read: {FRANCHISE_STATES}[/dim]", soft_wrap=True)

    emit(body, render)


@franchises_app.command("count")
def franchises_count(
    state: Optional[List[str]] = STATE, company: Optional[str] = FRANCHISE_COMPANY,
    employer: Optional[str] = FRANCHISE_EMPLOYER, q: Optional[str] = FRANCHISE_Q,
    status: Optional[str] = FRANCHISE_STATUS,
    filed_since: Optional[str] = FILED_SINCE, filed_before: Optional[str] = FILED_BEFORE,
):
    """How many filings match."""
    body = client().get(
        "/franchises/count",
        **franchise_filters(state, company, employer, q, status, filed_since, filed_before))
    note_unread_franchises(body)
    data = dict(body["data"], **({"unread": body["unread"]} if "unread" in body else {}))
    emit(data, lambda: console.print(f"{data['count']:,}"))


@franchises_app.command("pull")
def franchises_pull(
    state: Optional[List[str]] = STATE, company: Optional[str] = FRANCHISE_COMPANY,
    employer: Optional[str] = FRANCHISE_EMPLOYER, q: Optional[str] = FRANCHISE_Q,
    status: Optional[str] = FRANCHISE_STATUS,
    filed_since: Optional[str] = FILED_SINCE, filed_before: Optional[str] = FILED_BEFORE,
    max_records: Optional[int] = typer.Option(None, "--max", min=1, help="Stop after this many."),
):
    """Every filing that matches, as JSON lines on stdout."""
    filters = franchise_filters(state, company, employer, q, status, filed_since, filed_before)
    written = 0
    for filing in client().pages("/franchises", on_page=pull_progress("filings"),
                                 on_first=note_unread_franchises, limit=500, **filters):
        line(filing)
        written += 1
        if max_records and written >= max_records:
            break


@franchises_app.command("changes")
def franchises_changes(
    since: str = typer.Option(..., "--since", help="2026-09-01, 7d, or epoch seconds."),
    state: Optional[List[str]] = STATE,
):
    """
    Every filing read for the first time, changed by its state (a termination,
    a brand added), or newly linked to a company or employer record since then,
    as JSON lines. Upsert by id. The last line on stderr says what --since to
    use next time.
    """
    start = when(since, "--since")
    latest = None
    for filing in client().pages(
        "/franchises/changes", on_page=pull_progress("changes"), on_first=note_unread_franchises,
        since=start, limit=500, state=[s.strip().lower() for s in state] if state else None,
    ):
        line(filing)
        latest = filing["changed_at"]
    resume = (latest - 1) if latest is not None else start
    progress(f"next time: pdatum franchises changes --since {resume}")


@franchises_app.command("states")
def franchises_states():
    """
    Every state, whether we read it or not, and why not. Read this before
    counting anything by state: a state we don't read isn't one with no
    franchisors.
    """
    data = client().get("/franchises/states")["data"]

    def render():
        table = Table(show_edge=False, pad_edge=False)
        for column in ("state", "last read", "filings", "newest", "not read because"):
            table.add_column(column, overflow="fold")
        for s in data:
            if s["read"]:
                table.add_row(esc(s["state"].upper()), day(s["last_read_at"]),
                              f"{s['filings']:,}", day(s["last_filed_at"]),
                              "" if s["last_read_at"] else "[dim]waiting for its first read[/dim]")
            else:
                table.add_row(f"[dim]{esc(s['state'].upper())}[/dim]", "",
                              f"{s['filings']:,}" if s["filings"] else "", "",
                              f"[dim]{esc(s['unread_because'] or '')}[/dim]")
        console.print(table)
        read = sum(1 for s in data if s["read"])
        console.print(f"[dim]{read} of {len(data)} read[/dim]")

    emit(data, render)


# -- private capital raises ----------------------------------------------------------

RAISE_COMPANY = typer.Option(None, "--company", help="A company slug (see: pdatum companies list).")
RAISE_EMPLOYER = typer.Option(None, "--employer", help="An employer slug (see: pdatum employers list).")
RAISE_CIK = typer.Option(None, "--cik", min=1, help="The issuer's SEC CIK.")
RAISE_Q = typer.Option(None, "--q", "-q", help="Text in the issuer's name.")
RAISE_INDUSTRY = typer.Option(
    None, "--industry", help="One of the SEC's industry groups, like Biotechnology or Restaurants.")
RAISE_REGION = typer.Option(None, "--region", help="A US state's two letters, like CA.")
RAISE_MIN_SOLD = typer.Option(None, "--min-sold", min=0, help="Only raises reporting at least this many dollars sold.")


def raise_filters(company, employer, cik, q, industry, region, min_sold, filed_since, filed_before):
    return dict(
        company=company, employer=employer, cik=cik, q=q, industry=industry,
        region=region.strip().upper() if region else None, min_sold=min_sold,
        filed_since=when(filed_since, "--filed-since"),
        filed_before=when(filed_before, "--filed-before"),
    )


def raise_table(raises):
    """
    One row a filing: the issuer, with where it is on a dim line beneath, and
    how much it has sold, with to how many beneath, so the names keep the
    width. An amendment says so under its date. Everything else is in --json.
    """
    table = Table(show_edge=False, pad_edge=False)
    for column in ("id", "filed"):
        table.add_column(column, no_wrap=True)
    table.add_column("issuer", overflow="fold", ratio=3)
    table.add_column("sold", no_wrap=True, justify="right")
    table.add_column("ours", overflow="fold", ratio=2)
    for r in raises:
        filed = day(r["filed_at"]) + ("\n[dim]amendment[/dim]" if r["form"] == "D/A" else "")
        where = ", ".join(x for x in (r["city"], r["region"] or r["country"]) if x)
        issuer = esc(r["name"]) + (f"\n[dim]{esc(where)}[/dim]" if where else "")
        sold = money(r["sold"]) + (f"\n[dim]{r['investors']:,} investors[/dim]"
                                   if r["investors"] is not None else "")
        ours = ", ".join(x for x in (r["company"], r["employer_slug"]) if x)
        table.add_row(str(r["id"]), filed, issuer, sold, esc(ours))
    return table


@raises_app.command("list")
def raises_list(
    company: Optional[str] = RAISE_COMPANY, employer: Optional[str] = RAISE_EMPLOYER,
    cik: Optional[int] = RAISE_CIK, q: Optional[str] = RAISE_Q,
    industry: Optional[str] = RAISE_INDUSTRY, region: Optional[str] = RAISE_REGION,
    min_sold: Optional[int] = RAISE_MIN_SOLD,
    filed_since: Optional[str] = FILED_SINCE, filed_before: Optional[str] = FILED_BEFORE,
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500, help="How many to show."),
):
    """
    The newest raises that match: one page. For all of them, use pull. "ours"
    is the company and employer record the issuer's name is, when it is one.
    """
    body = client().get(
        "/raises", limit=limit,
        **raise_filters(company, employer, cik, q, industry, region, min_sold,
                        filed_since, filed_before),
    )

    def render():
        console.print(raise_table(body["data"]))
        more = " -- pdatum raises pull for all of them" if body["next_cursor"] else ""
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}{more}. "
                      f"Filings read through {day(body.get('read_through'))}[/dim]", soft_wrap=True)

    emit(body, render)


@raises_app.command("count")
def raises_count(
    company: Optional[str] = RAISE_COMPANY, employer: Optional[str] = RAISE_EMPLOYER,
    cik: Optional[int] = RAISE_CIK, q: Optional[str] = RAISE_Q,
    industry: Optional[str] = RAISE_INDUSTRY, region: Optional[str] = RAISE_REGION,
    min_sold: Optional[int] = RAISE_MIN_SOLD,
    filed_since: Optional[str] = FILED_SINCE, filed_before: Optional[str] = FILED_BEFORE,
):
    """How many raises match."""
    body = client().get(
        "/raises/count",
        **raise_filters(company, employer, cik, q, industry, region, min_sold,
                        filed_since, filed_before))
    data = dict(body["data"], read_through=body.get("read_through"))
    emit(data, lambda: console.print(f"{data['count']:,}"))


@raises_app.command("pull")
def raises_pull(
    company: Optional[str] = RAISE_COMPANY, employer: Optional[str] = RAISE_EMPLOYER,
    cik: Optional[int] = RAISE_CIK, q: Optional[str] = RAISE_Q,
    industry: Optional[str] = RAISE_INDUSTRY, region: Optional[str] = RAISE_REGION,
    min_sold: Optional[int] = RAISE_MIN_SOLD,
    filed_since: Optional[str] = FILED_SINCE, filed_before: Optional[str] = FILED_BEFORE,
    max_records: Optional[int] = typer.Option(None, "--max", min=1, help="Stop after this many."),
):
    """Every raise that matches, as JSON lines on stdout."""
    filters = raise_filters(company, employer, cik, q, industry, region, min_sold,
                            filed_since, filed_before)
    written = 0
    for record in client().pages("/raises", on_page=pull_progress("raises"), limit=500, **filters):
        line(record)
        written += 1
        if max_records and written >= max_records:
            break


@raises_app.command("changes")
def raises_changes(
    since: str = typer.Option(..., "--since", help="2026-09-01, 7d, or epoch seconds."),
):
    """
    Every raise read for the first time, changed in the SEC's record, or newly
    linked to a company or employer record since then, as JSON lines. Upsert by
    id. The last line on stderr says what --since to use next time.
    """
    start = when(since, "--since")
    latest = None
    for record in client().pages("/raises/changes", on_page=pull_progress("changes"),
                                 since=start, limit=500):
        line(record)
        latest = record["changed_at"]
    resume = (latest - 1) if latest is not None else start
    progress(f"next time: pdatum raises changes --since {resume}")


# -- benefit plans -----------------------------------------------------------------------

PLAN_COMPANY = typer.Option(None, "--company", help="A company slug (see: pdatum companies list).")
PLAN_EMPLOYER = typer.Option(None, "--employer", help="An employer slug (see: pdatum employers list).")
PLAN_EIN = typer.Option(None, "--ein", help="The sponsor's EIN: nine digits, with or without the dash.")
PLAN_Q = typer.Option(None, "--q", "-q", help="Text in the sponsor's name or DBA.")
PLAN_REGION = typer.Option(None, "--region", help="A US state's two letters, like CA.")
PLAN_NAICS = typer.Option(None, "--naics", help="The start of the sponsor's NAICS code, like 62 or 621111.")
PLAN_YEAR = typer.Option(None, "--year", min=2008, help="Only plan years that began in this year.")
PLAN_KIND = typer.Option(None, "--kind", help="pension or welfare.")
PLAN_MIN_ACTIVE = typer.Option(None, "--min-active", min=0,
                               help="Only plan years with at least this many active participants.")


def plan_filters(company, employer, ein, q, region, naics, year, kind, min_active):
    return dict(
        company=company, employer=employer, ein=ein, q=q,
        region=region.strip().upper() if region else None, naics=naics, year=year,
        kind=kind.strip().lower() if kind else None, min_active=min_active,
    )


def count(n):
    return "-" if n is None else f"{n:,}"


def plan_table(plans):
    """
    One row a plan year: the sponsor, with where it is on a dim line beneath;
    the plan, with what kind; and its active participants, with the plan's
    total beneath, so the names keep the width. Everything else is in --json.
    """
    table = Table(show_edge=False, pad_edge=False)
    for column in ("id", "plan year"):
        table.add_column(column, no_wrap=True)
    table.add_column("sponsor", overflow="fold", ratio=3)
    table.add_column("plan", no_wrap=True)
    table.add_column("active", no_wrap=True, justify="right")
    table.add_column("ours", overflow="fold", ratio=2)
    for p in plans:
        where = ", ".join(x for x in (p["city"], p["region"] or p["country"]) if x)
        sponsor = esc(p["name"]) + (f"\n[dim]{esc(where)}[/dim]" if where else "")
        notes = [n for n, on in (("final", p["final"]), ("amended", p["amended"])) if on]
        plan = esc(f"{p['kind'] or 'plan'} {p['plan_number']}") + (
            f"\n[dim]{', '.join(notes)}[/dim]" if notes else "")
        active = count(p["active"]) + (f"\n[dim]of {count(p['participants'])}[/dim]"
                                       if p["participants"] is not None else "")
        ours = ", ".join(x for x in (p["company"], p["employer_slug"]) if x)
        table.add_row(str(p["id"]), day(p["plan_year_begin"]), sponsor, plan, active, esc(ours))
    return table


@plans_app.command("list")
def plans_list(
    company: Optional[str] = PLAN_COMPANY, employer: Optional[str] = PLAN_EMPLOYER,
    ein: Optional[str] = PLAN_EIN, q: Optional[str] = PLAN_Q, region: Optional[str] = PLAN_REGION,
    naics: Optional[str] = PLAN_NAICS, year: Optional[int] = PLAN_YEAR,
    kind: Optional[str] = PLAN_KIND, min_active: Optional[int] = PLAN_MIN_ACTIVE,
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500, help="How many to show."),
):
    """
    The newest plan years that match: one page. For all of them, use pull.
    "active" is the plan's active participants at the end of its plan year,
    with its total beneath; "ours" is the company and employer record the
    sponsor's name is, when it is one.
    """
    body = client().get(
        "/plans", limit=limit,
        **plan_filters(company, employer, ein, q, region, naics, year, kind, min_active),
    )

    def render():
        console.print(plan_table(body["data"]))
        more = " -- pdatum plans pull for all of them" if body["next_cursor"] else ""
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}{more}. "
                      f"Read {day(body.get('read_at'))}[/dim]", soft_wrap=True)

    emit(body, render)


@plans_app.command("count")
def plans_count(
    company: Optional[str] = PLAN_COMPANY, employer: Optional[str] = PLAN_EMPLOYER,
    ein: Optional[str] = PLAN_EIN, q: Optional[str] = PLAN_Q, region: Optional[str] = PLAN_REGION,
    naics: Optional[str] = PLAN_NAICS, year: Optional[int] = PLAN_YEAR,
    kind: Optional[str] = PLAN_KIND, min_active: Optional[int] = PLAN_MIN_ACTIVE,
):
    """How many plan years match."""
    body = client().get(
        "/plans/count",
        **plan_filters(company, employer, ein, q, region, naics, year, kind, min_active))
    data = dict(body["data"], read_at=body.get("read_at"))
    emit(data, lambda: console.print(f"{data['count']:,}"))


@plans_app.command("pull")
def plans_pull(
    company: Optional[str] = PLAN_COMPANY, employer: Optional[str] = PLAN_EMPLOYER,
    ein: Optional[str] = PLAN_EIN, q: Optional[str] = PLAN_Q, region: Optional[str] = PLAN_REGION,
    naics: Optional[str] = PLAN_NAICS, year: Optional[int] = PLAN_YEAR,
    kind: Optional[str] = PLAN_KIND, min_active: Optional[int] = PLAN_MIN_ACTIVE,
    max_records: Optional[int] = typer.Option(None, "--max", min=1, help="Stop after this many."),
):
    """Every plan year that matches, as JSON lines on stdout."""
    filters = plan_filters(company, employer, ein, q, region, naics, year, kind, min_active)
    written = 0
    for record in client().pages("/plans", on_page=pull_progress("plan years"), limit=500,
                                 **filters):
        line(record)
        written += 1
        if max_records and written >= max_records:
            break


@plans_app.command("changes")
def plans_changes(
    since: str = typer.Option(..., "--since", help="2026-09-01, 7d, or epoch seconds."),
):
    """
    Every plan year read for the first time, replaced by an amendment, or
    newly linked to a company or employer record since then, as JSON lines.
    Upsert by id. The last line on stderr says what --since to use next time.
    """
    start = when(since, "--since")
    latest = None
    for record in client().pages("/plans/changes", on_page=pull_progress("changes"),
                                 since=start, limit=500):
        line(record)
        latest = record["changed_at"]
    resume = (latest - 1) if latest is not None else start
    progress(f"next time: pdatum plans changes --since {resume}")


@plans_app.command("years")
def plans_years():
    """
    Each year of Form 5500 filings we hold: when the Department of Labor last
    published it, when we read it, and how many plan years it held. A year
    keeps filling for about two years after it ends.
    """
    body = client().get("/plans/years")
    data = body["data"]

    def render():
        table = Table(show_edge=False, pad_edge=False)
        for column in ("year", "published", "read", "plan years", "new", "updated"):
            table.add_column(column, no_wrap=True,
                             justify="right" if column in ("plan years", "new", "updated") else "left")
        for y in data:
            table.add_row(str(y["year"]), day(y["published_at"]), day(y["read_at"]),
                          count(y["plan_years"]), count(y["new"]), count(y["updated"]))
        console.print(table)
        read = f"{len(data)} year" + ("" if len(data) == 1 else "s")
        console.print(f"[dim]{read} read, from {body.get('first_year')}[/dim]")

    emit(data, render)


# -- OSHA inspections --------------------------------------------------------------------

OSHA_COMPANY = typer.Option(None, "--company", help="A company slug (see: pdatum companies list).")
OSHA_EMPLOYER = typer.Option(None, "--employer", help="An employer slug (see: pdatum employers list).")
OSHA_Q = typer.Option(None, "--q", "-q", help="Text in the establishment's name.")
OSHA_REGION = typer.Option(None, "--region", help="A US state's two letters, like CA.")
OSHA_NAICS = typer.Option(None, "--naics", help="The start of a NAICS code, like 23 or 238160.")
OSHA_TYPE = typer.Option(
    None, "--type",
    help="Why OSHA went: complaint, referral, accident, fatality_catastrophe, planned, "
    "follow_up, and others (pdatum guide lists them).")
OSHA_OWNER = typer.Option(None, "--owner", help="private, local, state or federal.")
OPENED_SINCE = typer.Option(None, "--opened-since", help="2026-09-01, 7d, or epoch seconds.")
OPENED_BEFORE = typer.Option(None, "--opened-before", help="2026-09-01, 7d, or epoch seconds.")


def osha_filters(company, employer, q, region, naics, kind, owner, opened_since, opened_before):
    return dict(
        company=company, employer=employer, q=q,
        region=region.strip().upper() if region else None, naics=naics,
        # "follow-up" and "Fatality Catastrophe" mean what the server spells with underscores.
        type="_".join(kind.strip().lower().replace("-", " ").split()) if kind else None,
        owner=owner.strip().lower() if owner else None,
        opened_since=when(opened_since, "--opened-since"),
        opened_before=when(opened_before, "--opened-before"),
    )


def osha_table(inspections):
    """
    One row an inspection: the establishment, with where it is on a dim line
    beneath; why OSHA went, with whether the case is still open; and how many
    work there. Everything else is in --json.
    """
    table = Table(show_edge=False, pad_edge=False)
    for column in ("id", "opened"):
        table.add_column(column, no_wrap=True)
    table.add_column("establishment", overflow="fold", ratio=3)
    table.add_column("why", ratio=1, min_width=9)
    table.add_column("employees", no_wrap=True, justify="right")
    table.add_column("ours", overflow="fold", ratio=2)
    for i in inspections:
        where = ", ".join(x for x in (i["city"], i["region"]) if x)
        place = esc(i["name"]) + (f"\n[dim]{esc(where)}[/dim]" if where else "")
        state = f"closed {day(i['closed_at'])}" if i["closed_at"] is not None else "open"
        why = esc((i["type"] or "inspection").replace("_", " ")) + f"\n[dim]{state}[/dim]"
        ours = ", ".join(x for x in (i["company"], i["employer_slug"]) if x)
        table.add_row(str(i["id"]), day(i["opened_at"]), place, why, count(i["employees"]),
                      esc(ours))
    return table


@osha_app.command("list")
def osha_list(
    company: Optional[str] = OSHA_COMPANY, employer: Optional[str] = OSHA_EMPLOYER,
    q: Optional[str] = OSHA_Q, region: Optional[str] = OSHA_REGION,
    naics: Optional[str] = OSHA_NAICS, kind: Optional[str] = OSHA_TYPE,
    owner: Optional[str] = OSHA_OWNER,
    opened_since: Optional[str] = OPENED_SINCE, opened_before: Optional[str] = OPENED_BEFORE,
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500, help="How many to show."),
):
    """
    The most recently opened inspections that match: one page. For all of
    them, use pull. "why" is the kind of inspection, and whether the case is
    still open; "ours" is the company and employer record the establishment's
    name is, when it is one.
    """
    body = client().get(
        "/osha", limit=limit,
        **osha_filters(company, employer, q, region, naics, kind, owner, opened_since,
                       opened_before),
    )

    def render():
        console.print(osha_table(body["data"]))
        more = " -- pdatum osha pull for all of them" if body["next_cursor"] else ""
        console.print(f"[dim]{fraction(len(body['data']), body['total'])}{more}. "
                      f"Read {day(body.get('read_at'))}[/dim]", soft_wrap=True)

    emit(body, render)


@osha_app.command("count")
def osha_count(
    company: Optional[str] = OSHA_COMPANY, employer: Optional[str] = OSHA_EMPLOYER,
    q: Optional[str] = OSHA_Q, region: Optional[str] = OSHA_REGION,
    naics: Optional[str] = OSHA_NAICS, kind: Optional[str] = OSHA_TYPE,
    owner: Optional[str] = OSHA_OWNER,
    opened_since: Optional[str] = OPENED_SINCE, opened_before: Optional[str] = OPENED_BEFORE,
):
    """How many inspections match."""
    body = client().get(
        "/osha/count",
        **osha_filters(company, employer, q, region, naics, kind, owner, opened_since,
                       opened_before))
    data = dict(body["data"], read_at=body.get("read_at"))
    emit(data, lambda: console.print(f"{data['count']:,}"))


@osha_app.command("pull")
def osha_pull(
    company: Optional[str] = OSHA_COMPANY, employer: Optional[str] = OSHA_EMPLOYER,
    q: Optional[str] = OSHA_Q, region: Optional[str] = OSHA_REGION,
    naics: Optional[str] = OSHA_NAICS, kind: Optional[str] = OSHA_TYPE,
    owner: Optional[str] = OSHA_OWNER,
    opened_since: Optional[str] = OPENED_SINCE, opened_before: Optional[str] = OPENED_BEFORE,
    max_records: Optional[int] = typer.Option(None, "--max", min=1, help="Stop after this many."),
):
    """Every inspection that matches, as JSON lines on stdout."""
    filters = osha_filters(company, employer, q, region, naics, kind, owner, opened_since,
                           opened_before)
    written = 0
    for record in client().pages("/osha", on_page=pull_progress("inspections"), limit=500,
                                 **filters):
        line(record)
        written += 1
        if max_records and written >= max_records:
            break


@osha_app.command("changes")
def osha_changes(
    since: str = typer.Option(..., "--since", help="2026-09-01, 7d, or epoch seconds."),
):
    """
    Every inspection read for the first time, changed by OSHA (a case
    closing, most often), or newly linked to a company or employer record
    since then, as JSON lines. Upsert by id. The last line on stderr says
    what --since to use next time.
    """
    start = when(since, "--since")
    latest = None
    for record in client().pages("/osha/changes", on_page=pull_progress("changes"),
                                 since=start, limit=500):
        line(record)
        latest = record["changed_at"]
    resume = (latest - 1) if latest is not None else start
    progress(f"next time: pdatum osha changes --since {resume}")


# -- the key, the server, and you ------------------------------------------------


@app.command("me")
def me():
    """The key you are using, its scopes, and what it has used."""
    data = client().get("/me")["data"]

    def render():
        _, source = config.api_key()
        console.print(f"[bold]{esc(data['name'])}[/bold] -- {esc(data['holder'])}")
        console.print(f"key {esc(data['prefix'])}... from {esc(source)}; scopes: {esc(' '.join(data['scopes']))}")
        console.print(f"expires {timespec.show(data['expires_at'])}")
        for period, used in data["usage"].items():
            console.print(f"{period.replace('_', ' ')}: {used['requests']:,} requests, "
                          f"{used['records']:,} records")

    emit(data, render)


@key_app.command("save")
def key_save(key: str = typer.Argument(..., help="The key you were issued.")):
    """Check a key against the server, then save it to the config file."""
    data = Client(config.base_url(), key).get("/me")["data"]
    config.save_key(key)
    emit(
        {"saved": str(config.config_path()), "key": data},
        lambda: console.print(
            f"Saved {esc(data['prefix'])}... ({esc(data['name'])}) to {esc(config.config_path())}"
        ),
    )


@key_app.command("clear")
def key_clear():
    """Forget the saved key. It still works until it is revoked."""
    had = config.clear_key()
    emit({"cleared": had}, lambda: console.print(
        f"Cleared the key from {esc(config.config_path())}" if had else "No key was saved."
    ))


@app.command("config")
def cmd_config(
    url: Optional[str] = typer.Option(None, "--url", help="Point at another server."),
):
    """Show, or set, which server this talks to and where the key comes from."""
    if url:
        config.set_base_url(url)
    key, source = config.api_key()
    data = {
        "url": config.base_url(),
        "config": str(config.config_path()),
        "key": config.display_key(key),
        "key_from": source,
    }
    emit(data, lambda: [console.print(f"{k}: {esc(v)}") for k, v in data.items()])


SKILL = """\
pdatum -- job postings and the employers behind them, for agents.

Auth: the key comes from PDATUM_API_KEY. Do not write it into files.
Check it: pdatum me

Size a query before pulling it (cheap, returns only a number):
  pdatum jobs count --q "data engineer" --brand jobwolverine --posted-since 30d

Look at a page:
  pdatum jobs search --q nurse --remote --json

Pull everything that matches, as JSON lines (progress goes to stderr):
  pdatum jobs pull --q nurse --brand rxraven > jobs.jsonl

One job in full:          pdatum jobs get 48213 --json
Employers and their facts: pdatum employers list --q salesforce --json
                           pdatum employers get salesforce --json
Every fact names its source. hiring is true, false, or null (unknown).

Stay in sync: pdatum jobs changes --since 2026-09-01 > delta.jsonl
  Upsert each line by id; "open": false means the job closed.
  The last stderr line gives the --since to use next time.

Federal awards -- contracts, IDVs and grants, from USAspending, for any company by name:
  pdatum awards "Acme Corp" --json       more names for one company: pdatum awards "Acme" "Acme Corp"
  pdatum awards --employer salesforce    an employer's name and aliases
  found false means USAspending has none; a one_word_name match needs confirming.
  Loans are left out (loans_only lists recipients that hold only loans).

BDC books -- what a lender reports lending, from its SEC filings, by ticker:
  pdatum bdc book WHF            status, version, tables, and caveats: read those first
  pdatum bdc pull WHF --out whf  manifest.json + one JSON-lines file per table
  pdatum bdc book SCM            a lender never read: this starts its read; ask again later
  pdatum bdc request WHF         read a lender again now, for what it has filed since
Quote the figures table (key, value, unit, definition) rather than doing
arithmetic on positions. The same version is the same data; cache on it.

Companies -- the private borrowers those lenders hold, under every name they are filed as:
  pdatum companies resolve "Clean Solutions Group" --json
      matched, ambiguous or unknown; starts nothing
  pdatum companies request "Acme Buyer, Inc."
      any name: an unknown one is searched for on EDGAR and its lenders read (takes a while)
  pdatum companies get clean-solutions-buyer-inc --json
      names, and each lender that holds it
  pdatum companies pull --lender WHF > companies.jsonl
Matching is exact but for case and spacing; "similar" is never a match.
A slug is the company in every book table. One merged away answers merged_into.

WARN notices -- layoffs and closures states publish, every one from the states we read:
  pdatum warn states --json                   which states are read, when, and why not the rest
  pdatum warn list --state tx --notice-since 90d
  pdatum warn pull --state ca --state ny > warn.jsonl   or --employer SLUG, --company SLUG, --q TEXT
  pdatum warn changes --since 2026-09-01      new notices and new links; upsert by id
A state we don't read is not a state with no layoffs: check warn states first.
A state waiting for its first read answers "Not read yet" (exit 1), never a zero,
and an answer that leaves states out names them on stderr.
company and employer_slug link a notice to our records when the names are equal,
which is not proof that it is the same business.

Franchise filings -- franchisors' registrations and exemption notices with the states:
  pdatum franchises states --json             which states are read, when, and why not the rest
  pdatum franchises list -q "snap fitness"    or --company SLUG, --status terminated, --state tx
  pdatum franchises pull --filed-since 90d > franchises.jsonl
  pdatum franchises changes --since 2026-10-01   new filings, state changes and new links; upsert by id
names splits the franchisor's legal name from its brands (trade) and former names.
A franchisor usually files under a company named for its brand, not the company a
lender holds: company links by name, or by a review whose evidence says why.
The same rules as warn: check states first, "Not read yet" is never a zero.

Private capital raises -- every Form D an operating company has filed with the SEC since 2008:
  pdatum raises list -q "acme"                or --company SLUG, --cik N, --region CA
  pdatum raises pull --industry biotechnology --filed-since 365d --min-sold 50000000
  pdatum raises changes --since 2026-10-01    new raises, SEC updates and new links; upsert by id
sold, offered and investors are the filer's own; an amendment (form D/A) updates
them, and every filing of one offering shares its offering number.
read_through says how far the filings run. Funds and the people named are left out.
company and employer_slug link by name, as warn does: a lead, not proof.

Benefit plans -- every employer plan's yearly Form 5500 to the Department of Labor since 2019:
  pdatum plans list --company SLUG            or --employer SLUG, --ein N, -q "acme"
  pdatum plans pull --company SLUG > plans.jsonl   every plan year; follow ein + plan_number
  pdatum plans pull --naics 62 --region tx --year 2024 --min-active 500
  pdatum plans years --json                   each year read, and when DOL last published it
  pdatum plans changes --since 2026-11-01     new plan years, amendments and new links; upsert by id
active is the plan's active participants at the end of its plan year: the nearest
public number to a private company's headcount, but not a headcount. A 401(k)
counts who is eligible, a health plan (kind welfare) who is covered. Compare a plan
with itself across years, and say which plan a number is from. Plans under 100
participants file a short form that isn't included. company and employer_slug
link the sponsor by name, as warn does; the sponsor is often the operating company,
not the holding company a lender holds.

OSHA inspections -- every workplace inspection OSHA and the state plans opened since 2019:
  pdatum osha list --company SLUG             or --employer SLUG, -q "acme", --region tx
  pdatum osha pull --type fatality_catastrophe --opened-since 365d > fatal.jsonl
  pdatum osha pull --naics 23 --region ca --type complaint
  pdatum osha changes --since 2026-11-01      new inspections, cases closing, new links; upsert by id
An inspection says OSHA went and why (type: complaint, referral, accident,
fatality_catastrophe, planned...), not that it found anything; violations and
penalties aren't served. Say which kind it was. closed_at is null while the case
is open. employees counts that site, not the company. company and employer_slug
link the establishment by its whole name, as warn does: a lead, not proof.

Times take 2026-09-01, 7d / 12h / 30m, or epoch seconds.
Every command takes --json; errors go to stderr, exit code non-zero.
The full API reference: pdatum guide
"""


@app.command("skill")
def skill():
    """Short instructions for an AI agent. Save them where your agent reads them."""
    emit({"skill": SKILL}, lambda: print(SKILL, end=""))


@app.command("guide")
def guide():
    """The full API reference, fetched from the server so it is never stale."""
    text = client(need_key=False).text("/docs")
    emit({"guide": text}, lambda: print(text))


# -- entry point ----------------------------------------------------------------

# Options that take no value, so a flag right after one is still ours. These
# are the global ones; every command's own flags are read off the command tree
# by _valueless(). A hand-kept list is how pkanban 0.7.0 shipped with
# `login --no-wait --json` failing "No such option: --json": the new flag
# wasn't on it, so --json was taken for its value (pkanban PR #98).
VALUELESS = frozenset({"--json", "--version", "-V", "--help"})

_valueless_cache = None


def _valueless():
    global _valueless_cache
    if _valueless_cache is None:
        from typer.main import get_command

        # Duck-typed, not isinstance(click.Option): newer typer builds on its
        # own vendored copy of click, which the click package doesn't know.
        flags = set(VALUELESS)
        pending = [get_command(app)]
        while pending:
            command = pending.pop()
            for param in command.params:
                if getattr(param, "is_flag", False) or getattr(param, "count", False):
                    flags.update(param.opts)
                    flags.update(param.secondary_opts)
            pending.extend(getattr(command, "commands", {}).values())
        _valueless_cache = frozenset(flags)
    return _valueless_cache


def _is_ours(argv, i):
    previous = argv[i - 1]
    return not (previous.startswith("-") and previous not in _valueless())


def _options_end(argv):
    return argv.index("--") if "--" in argv else len(argv)


def extract_json_flag(argv):
    """
    Take --json off argv wherever it can be ours, so it works after the
    subcommand too. Not when it is another option's value (`--q --json`),
    and nothing after `--`.
    """
    found = False
    for i in range(_options_end(argv) - 1, 0, -1):
        if argv[i] == "--json" and _is_ours(argv, i):
            argv.pop(i)
            found = True
    return found


def extract_api_key(argv):
    """Take --api-key KEY / -k KEY / --api-key=KEY off argv, by the same rules."""
    for i in range(1, _options_end(argv)):
        token = argv[i]
        if token.startswith("--api-key=") and _is_ours(argv, i):
            argv.pop(i)
            return token.split("=", 1)[1]
        if token in ("--api-key", "-k") and _is_ours(argv, i):
            if i + 1 >= len(argv):
                emit_error(f"{token} needs a value.")
                raise SystemExit(2)
            argv.pop(i)
            return argv.pop(i)
    return None


def main(argv=None):
    configure_streams()
    argv = sys.argv if argv is None else argv

    if extract_json_flag(argv):
        set_json_output(True)
    key = extract_api_key(argv)
    if key is not None:
        config.set_runtime_key(key)

    status = run_quietly(lambda: _run(argv))
    if status:
        raise SystemExit(status)


def _run(argv):
    """Run the command line, turning the CLI's own failures into an exit status."""
    try:
        # Click expands ~ and wildcards in every argument on Windows, standing
        # in for a shell that does not: "~4,100" becomes a home directory and
        # "*.py" a list of files. Nothing here is a path pattern.
        app(args=argv[1:], prog_name="pdatum", windows_expand_args=False)
    except PdatumError as e:
        extra = {k: v for k, v in (("code", e.code), ("status", e.status)) if v is not None}
        emit_error(e.message, **extra)
        raise SystemExit(1)
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
