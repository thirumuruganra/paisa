# Paisa

<div align="center">

```text
 888888ba   .d888888  dP .d88888b   .d888888
 88    `8b d8'    88  88 88.    "' d8'    88
a88aaaa8P' 88aaaaa88a 88 `Y88888b. 88aaaaa88a
 88        88     88  88       `8b 88     88
 88        88     88  88 d8'   .8P 88     88
 dP        88     88  dP  Y88888P  88     88
```

</div>

Paisa is a local-first personal finance app for HDFC and ICICI bank statements, from PDFs or pasted from Excel.

## Setup

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Optional semantic categorization boost will also need:

```bash
python -m pip install -e ".[ai]"
```

Create a `.env` file when Ollama is not running on the default local address:

```bash
cat <<'EOF' > .env
OLLAMA_BASE_URL=http://172.26.48.1:11434
OLLAMA_MODEL=gemma4:e4b-it-qat
EOF
```

`OLLAMA_MODEL` is any model that `ollama list` shows; without it Paisa asks for `llama3.2:3b`.

Paisa loads `.env` from the current working directory at startup.

## How To Use

### 1. Prepare input files

Place statement PDFs in:

```text
statements/
```

Files in `statements/` are gitignored by default.

### 2. Initialize local database

```bash
paisa init-db
```

This creates the local SQLite database and seeds starter categories like `Food`, `Travel`, `Income`, and `Misc`.

### 3. Import bank statements

```bash
paisa import
```

Import behavior:

- Reads every `*.pdf` from `statements/`
- Detects HDFC or ICICI format
- Prompts for PDF password when needed
- Stores passwords in secure keyring when available
- Skips already imported files by hashing file contents
- Skips transactions already imported from an overlapping statement
- Normalizes merchant names
- Categorizes transactions before saving
- Leaves a merchant in `Misc` unless the match is strong: you categorized it before, a very similar name, or a known brand

Useful flags:

```bash
paisa import --no-prompt
paisa import --debug-pdf
```

### 4. Or paste rows from Excel

Open the bank's `.xls` statement, copy the rows from the first column to the last `Balance` cell, and paste on the `Month` screen. `v`, or “Paste statement” in the `Ctrl+K` palette, opens the same window. Headers may be included.

- ICICI: `S No.` to `Balance(INR)`, 8 columns
- HDFC: `Date` to `Closing Balance`, 7 columns

Paisa shows the dates, totals and whether the balances add up before it saves anything. Rows you already have, pasted or from a PDF, are skipped, so you can paste the whole month again whenever it grows.

### 5. Teach Paisa your payees

```bash
paisa learn
```

Goes through the payees still in `Misc`, most frequent first, 12 at a time. Your local Ollama model guesses a category for each from the name, the UPI ID, the note and the amounts; you press `enter` to save the screen or correct it first:

- `2=Food, 5=Auto rides` changes payees 2 and 5; a new category is added after you confirm it
- `3=?` leaves payee 3 uncategorized
- `q` stops; screens you already saved are kept

A saved payee sorts all its `Misc` transactions now and is recognised on every later import, without a model. The payees you confirm are also shown to the model as examples for the next guesses. Drivers are usually new people each time, so run `paisa learn` after an import. A UPI note such as “auto” makes the guess much better.

### 6. Launch app

```bash
paisa
```

Running `paisa` without subcommands also initializes the database before opening the TUI.

## App Navigation

Main shortcuts:

- `1` Month
- `2` Overview
- `3` Expenses
- `4` Ledger
- `5` Categories
- `6` Ask AI
- `Ctrl+K` command palette, with “Import statements” (PDFs) and “Paste statement” (Excel rows)
- `t` toggle dark/light theme
- `q` quit

Per screen: `v` paste a statement, `p`/`n` previous or next month, `s` summary or transactions, `u` next uncategorized in Month; `/` search and `r` AI recategorize in Ledger; `m` period, `b` bank, `g` grouping in Expenses; `Ctrl+J` send in Ask AI.

What each screen does:

- `Month`: one month as a sheet. Give every transaction a category (`enter`, then pick or type a new one) until `Gap` is 0
- `Overview`: current balance, income, expenses and net for this month, rolling 30-day balance chart, recent transactions
- `Expenses`: expense breakdown by category or bank, timeframe filters, investment totals by month
- `Ledger`: search transactions, edit merchant/category, run AI recategorization on visible debit rows with `r`
- `Categories`: add, rename, delete unused categories
- `Ask AI`: ask local finance questions; app generates read-only SQL and answers from your local database. Follow-ups such as “and in October?” work; more than 5 rows are shown as a table

How the Month numbers work:

- `Total spend` is every withdrawal; `Net spent` is opening minus closing balance
- Each category shows withdrawals minus deposits, so refunds and friends paying you back reduce it
- `Uncategorized` counts everything in `Misc`; use another category, such as `Other`, for things you have checked
- `Gap` is net spend that no category explains yet
- `Balance check` says `mismatch` when the transactions do not add up to the balances the bank printed
- A category you pick is remembered for that merchant on later imports

## AI Features

Three features use Ollama:

- `paisa learn` guesses for payees without a category
- `Ledger` AI recategorization for uncertain debit transactions
- `Ask AI` natural-language finance queries

Ollama must be reachable at `OLLAMA_BASE_URL` or default `http://127.0.0.1:11434`.

## Data Location

- Statement source folder: `./statements`
- Default database: platform data directory under `paisa/paisa.db`
- PDF passwords: secure keyring plus local encryption key when secure backend exists
