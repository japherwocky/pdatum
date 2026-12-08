# pdatum

Job postings, the employers behind them, federal awards to any company, BDC
lenders' books and the private companies they hold, state WARN layoff notices,
franchisors' filings with the states, every private capital raise
companies have reported to the SEC since 2008, every employer benefit plan's
yearly report to the Department of Labor since 2019, and every OSHA workplace
inspection since 2019, from the command line. Built for scripts and AI
agents: everything prints JSON on request, errors go to stderr, and large
pulls stream JSON lines.

pdatum is the data jobwolverine.com and rxraven.com are built on.

## Install

macOS, Linux, WSL:

```bash
curl -fsSL https://pdatum.pearachute.com/install.sh | sh
```

Windows PowerShell:

```powershell
irm https://pdatum.pearachute.com/install.ps1 | iex
```

Windows CMD:

```bat
curl -fsSL https://pdatum.pearachute.com/install.cmd -o install.cmd && install.cmd && del install.cmd
```

The installer uses uv or pipx if you have one, and installs uv (which brings
its own Python) if you don't, then puts `pdatum` on your PATH for new
terminals. `PDATUM_NO_MODIFY_PATH=1` leaves your PATH alone. Already have
Python? `pip install pdatum` works too.

## Use

```bash
pdatum key save pdatum_...    # keys are issued by hand for now

pdatum jobs count --q "data engineer" --posted-since 30d
pdatum jobs search --q nurse --remote
pdatum jobs pull --brand rxraven > jobs.jsonl
pdatum employers get salesforce --json
pdatum awards "Acme Corp"
```

## Commands

| Command | |
|---|---|
| `pdatum jobs count [filters]` | Returns how many open jobs match, and nothing else. It's cheap, so run it first. |
| `pdatum jobs search [filters] [-n N]` | Shows the newest matches: one page. |
| `pdatum jobs pull [filters] [--full] [--max N]` | Streams every match to stdout as JSON lines. Progress goes to stderr. |
| `pdatum jobs get ID` | Returns one job, open or closed, with its full text. |
| `pdatum jobs changes --since T` | Streams every job added, closed or reopened since `T`. |
| `pdatum employers list / pull / get SLUG` | Employer records. Each fact names its source. |
| `pdatum awards NAME... [--employer SLUG]` | Federal contracts, IDVs and grants to a company, from USAspending.gov: counts, amounts, agencies, and when the work ends. Any company, by its whole name. Loans are left out. |
| `pdatum bdc book TICKER` | A business development company's book: its status, version, tables, and the caveats to read first. Asking for one we've never read starts its first read, which takes a while. |
| `pdatum bdc pull TICKER [--out DIR]` | Writes the whole book to a folder: `manifest.json` and one JSON-lines file per table, each checked against the manifest. |
| `pdatum bdc request TICKER` | Reads a lender again now, to take in what it has filed since, or after a read that failed. |
| `pdatum companies resolve NAME` | Looks up which company a name belongs to: `matched`, `ambiguous` or `unknown`. Starts nothing. |
| `pdatum companies request NAME` | Gives the same answer for any name. For a name we don't hold, it searches EDGAR for the BDCs that name it and reads them. That takes a while. |
| `pdatum companies list / pull / get SLUG` | The registry: each company's names, and the lenders that hold it. |
| `pdatum warn states` | Lists every state, whether we read it or not: when it was last read, how many notices we hold, and why we don't read the rest. |
| `pdatum warn list / count / pull [filters]` | State WARN notices of layoffs and closures, newest notice first. |
| `pdatum warn changes --since T` | Streams every notice read for the first time, or newly linked to one of our records, since `T`. |
| `pdatum franchises states` | Lists every state, whether we read its franchise filings or not, and why not. |
| `pdatum franchises list / count / pull [filters]` | Franchisors' registrations and exemption notices with the states, newest first. |
| `pdatum franchises changes --since T` | Streams every filing read for the first time, changed by its state, or newly linked to one of our records, since `T`. |
| `pdatum raises list / count / pull [filters]` | Private capital raises from SEC Form D, every one an operating company has filed since 2008, newest first. |
| `pdatum raises changes --since T` | Streams every raise read for the first time, changed in the SEC's record, or newly linked to one of our records, since `T`. |
| `pdatum plans list / count / pull [filters]` | Employer benefit plans from Form 5500, one record per plan per year since 2019, with how many people each covers. Newest plan year first. |
| `pdatum plans changes --since T` | Streams every plan year read for the first time, replaced by an amendment, or newly linked to one of our records, since `T`. |
| `pdatum plans years` | Lists each year of filings we hold: when the Department of Labor last published it and when we read it. |
| `pdatum osha list / count / pull [filters]` | OSHA workplace inspections, every one opened since 2019: where, why OSHA went, and when the case closed. Most recently opened first. |
| `pdatum osha changes --since T` | Streams every inspection read for the first time, changed by OSHA (a case closing, most often), or newly linked to one of our records, since `T`. |
| `pdatum me` | Shows your key, its scopes, and what it has used. |
| `pdatum skill` | Prints short instructions for an AI agent to save. |
| `pdatum guide` | Prints the full API reference, from the server. |

The job filters are `--brand`, `--employer`, `-q`, `--location`,
`--remote/--not-remote`, `--posted-since` and `--posted-before`. A time can be
`2026-09-01`, an age like `7d`, `12h` or `30m`, or epoch seconds.

## BDC books

A book is what one business development company reports lending, read from
its SEC filings: its positions quarter by quarter, the companies behind them
under every name they are filed as, how every other lender we read marks the
same loans, what changed between filings, the lender's own reported totals,
and every figure a report would quote, already computed.

```bash
pdatum bdc book WHF                 # read the caveats before any number
pdatum bdc pull WHF --out whf/      # manifest.json + positions.jsonl, figures.jsonl, ...
```

The same version is the same data, so a harness can cache on it. Quote the
`figures` table rather than doing arithmetic on positions.

Asking for a lender we've never read starts its first read. `pdatum bdc book
FSK` says it's queued; ask again later, because a first read takes a while. A
book is only rebuilt when asked: `pdatum bdc request WHF` reads what the lender
has filed since. A ticker that isn't a business development company says so.

## Companies

A private borrower has no ticker. It's a line in its lenders' schedules,
spelled a little differently by each one. The registry joins those lines into
one company with one slug, and that slug is the `company` field in every book
table.

```bash
pdatum companies resolve "Clean Solutions Group"  # which company a name belongs to
pdatum companies request "Zeta Holdings, LLC"    # not held yet: search EDGAR and read its lenders
pdatum companies get clean-solutions-buyer-inc   # every name, and each lender that holds it
```

Matching ignores case and spacing, and nothing else. An unknown name comes
back with `similar` names, and none of them is a match until you decide it is.
Slugs stay valid: when two companies merge, the old slug answers with
`merged_into`, pointing at the company it became.

## WARN notices

An employer with 100 or more staff has to give 60 days' notice of a mass
layoff or a closure, and each state publishes the notices in its own format.
pdatum serves every notice from every state we read, in one shape.

```bash
pdatum warn states                            # read this first
pdatum warn list --state tx --notice-since 90d
pdatum warn pull --state ca --state ny > warn.jsonl
```

Not every state is read, and a state we don't read isn't a state with no
layoffs. `pdatum warn states` says which states are read, when each was last
read, and why we don't read the rest. So no command answers a state it holds
nothing from with a zero. Asking only about states that haven't had their
first read yet says "Not read yet" and exits 1. Asking only about states we
don't read is an error that says why. An answer that leaves some states out
lists them on stderr.

A notice links to a company and to an employer record when the employer's
name is theirs. That's a match on the name, not proof that it's the same
business.

The filters are `--state` (repeat it for more than one), `--company`,
`--employer`, `-q`, `--notice-since` and `--notice-before`.

## Franchise filings

Before a franchisor sells franchises in some states, it files there: a
registration, or a notice that it's exempt. pdatum serves every filing from
every state we read, in one shape: every Texas filing back to 1985, and every
franchisor Florida lists, current or lapsed within the year.

```bash
pdatum franchises states                      # read this first
pdatum franchises list -q "snap fitness"
pdatum franchises pull --status terminated --filed-since 365d > ended.jsonl
```

A filing gives the franchisor's legal name, its brands and any names it gave
up, in `names`. A franchisor usually files under a company named for its
brand, not the company a lender holds: Lift Brands files as Snap Fitness, Inc.
So a filing links to a company in two ways. One is by name, which is a match
on the name, not proof. The other is a link someone reviewed, whose
`evidence` says what it rests on; the table marks those "(reviewed)".

States work as they do for WARN notices: check `pdatum franchises states`
first, a state waiting for its first read says "Not read yet", and an answer
that leaves states out lists them on stderr.

The filters are `--state`, `--company`, `--employer`, `-q`, `--status`
(`registered`, `exempt`, `expired` or `terminated`), `--filed-since` and
`--filed-before`. `expired` is a filing the state renews every year that
wasn't renewed. With `--json` or `pull`, a Florida filing also carries
`state_status`, the state's own word for where it stands (such as
`Closed - Out of Business`), and `expires_at`.

## Private capital raises

A company that sells shares or notes privately files a Form D with the SEC
within 15 days of its first sale: how much it's offering, how much it has
sold, and to how many investors. pdatum serves every Form D an operating
company has filed since 2008, about 360,000 of them, with a few hundred more
every business day.

```bash
pdatum raises list -q "harvey ai"
pdatum raises pull --industry biotechnology --filed-since 365d --min-sold 50000000 > biotech.jsonl
pdatum raises pull --company harvey-ai-corporation
```

Each raise names the issuer, with its SEC CIK and address, and gives the
amounts the filer reported. A `D/A` amends an earlier filing, usually to
report more sold, and every filing of one offering shares its `offering`
number. A raise links to a company or an employer record when the issuer's
name is theirs: a match on the name, not proof. Every answer's
`read_through` says how far the filings run. Investment funds file Form Ds
too, and are left out.

The filters are `--company`, `--employer`, `--cik`, `-q`, `--industry` (the
SEC's industry groups, such as `Biotechnology`), `--region` (a US state),
`--min-sold`, `--filed-since` and `--filed-before`.

## Benefit plans

Every employee benefit plan with 100 or more participants, such as a 401(k),
a pension or a health plan, files a Form 5500 with the Department of Labor
each year. The form says who sponsors the plan and how many people it covers.
A private company keeps filing after a buyout, so this is the nearest thing
to its headcount that's public, and it goes back years. pdatum serves every
plan year filed on the full form since 2019, about 217,000 for plan year 2024
alone.

```bash
pdatum plans list --company zep
pdatum plans pull --company zep > zep-plans.jsonl
pdatum plans pull --naics 62 --region tx --year 2024 --min-active 500 > tx-health.jsonl
pdatum plans years
```

A plan is its sponsor's `ein` and its `plan_number`, so follow those two
across years for the trend. A company with a 401(k) and a health plan has two
records a year. `active` is the plan's active participants at the end of its
plan year. **That's not a headcount**: a 401(k) counts the people eligible
for it, and a health plan (`kind` `welfare`) counts the people it covers.
`previous_sponsor` shows when the sponsor's name or EIN changed, which often
follows an acquisition. A plan year links to a company or an employer record
when the sponsor's name or DBA is theirs: a match on the name, not proof. The
sponsor is often the operating company, not the holding company a lender
holds. A plan year keeps filling for about two years after it ends, as late
filings arrive, and `pdatum plans years` shows when each year was last read.
Plans under 100 participants file a short form, which isn't included.

The filters are `--company`, `--employer`, `--ein`, `-q` (the sponsor's name
or DBA), `--region` (a US state), `--naics` (the start of a NAICS code, like
`62`), `--year` (when the plan year began), `--kind` (`pension` or
`welfare`) and `--min-active`.

## OSHA inspections

OSHA and the states that run their own plans inspect about 70,000
workplaces a year: after a complaint, a referral, an accident or a death at
work, or as a planned inspection of an industry with high hazards. Each one
is a dated record of a regulator looking at a business. pdatum serves every
inspection opened since 2019, about 550,000, with the establishment, the
kind of inspection, and when the case opened and closed.

```bash
pdatum osha list --company acme-robotics
pdatum osha pull --type fatality_catastrophe --opened-since 365d > fatal.jsonl
pdatum osha pull --naics 23 --region ca --type complaint > ca-construction.jsonl
pdatum osha changes --since 2026-11-01 > delta.jsonl
```

`type` says why OSHA went: `complaint`, `referral`, `accident`,
`fatality_catastrophe`, `planned`, `follow_up` and a few more, all listed in
`pdatum guide`. An inspection says OSHA went, not what it found: violations
and penalties aren't served yet, so say which kind an inspection was.
`closed_at` is empty while the case is open, and cases often stay open for
months. `employees` is how many people work at that site, not at the whole
company. An inspection links to a company or an employer record when the
establishment's name is theirs: a match on the name, not proof.

The filters are `--company`, `--employer`, `-q` (the establishment's name),
`--region` (a US state), `--naics` (the start of a NAICS code, like `23`),
`--type`, `--owner` (`private`, `local`, `state` or `federal`),
`--opened-since` and `--opened-before`.

## Keeping a copy in sync

```bash
pdatum jobs pull > jobs.jsonl                       # once
pdatum jobs changes --since 2026-09-01 > delta.jsonl
```

Upsert each line of `delta.jsonl` by `id`. A line with `"open": false` means
that job has closed. The last line on stderr gives the `--since` to use next
time. A change can arrive twice, but never not at all.

## AI apps (MCP)

AI apps that call tools rather than run commands can use pdatum as an MCP
server, at:

```
https://pdatum.pearachute.com/mcp
```

In Claude, open **Settings › Connectors**, choose **Add custom connector**,
name it `pdatum` and paste the address. **Connect** opens a pdatum page that
asks for your key; paste it and choose **Allow**. ChatGPT connects the same
way in Developer mode, with OAuth chosen and the client ID and secret left
empty.

Apps you configure yourself can send the key as a header instead. In Claude
Code:

```bash
claude mcp add --transport http pdatum https://pdatum.pearachute.com/mcp --header "Authorization: Bearer pdatum_..."
```

In Cursor, in `~/.cursor/mcp.json`:

```json
{"mcpServers": {"pdatum": {"url": "https://pdatum.pearachute.com/mcp",
                           "headers": {"Authorization": "Bearer pdatum_..."}}}}
```

Its tools search and fetch everything above: jobs, employers, awards, BDC
books and their tables, the registry, WARN notices, franchise filings,
raises, benefit plans and OSHA inspections. Each is one call to the API with
your key. For a whole feed, or to keep a copy in sync, use the CLI. The tools are listed in
[the API reference](https://pdatum.pearachute.com/api/v1/docs).

## Keys and configuration

The key is taken from `--api-key`, then `PDATUM_API_KEY`, then the config
file, which `pdatum key save <key>` writes after checking the key with the
server. The config file is `~/.pdatum.json`; `PDATUM_CONFIG_PATH` moves it.
`PDATUM_URL` or `pdatum config --url` points the CLI at another server.

Every command takes `--json`, or set `PDATUM_OUTPUT=json`. Errors go to
stderr, and the exit code is non-zero: 1 for a failure, 2 for a usage error.

## Development

```bash
pip install -e .
python -m unittest discover -s tests
```

The tests never reach a server. The API this talks to is documented at
https://pdatum.pearachute.com/api/v1/docs, and `pdatum guide` prints the same
reference from whichever server you point it at. MIT licensed.
