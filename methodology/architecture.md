# Paisa Architecture

## Purpose

Paisa is a local-first personal finance workflow for bank-statement ingestion, transaction categorization, dashboard analytics, and local AI Q&A. Core input is HDFC and ICICI PDF statements. Core storage is SQLite. Optional AI runs through local Ollama.

## Operating Model

- User keeps PDFs in local `statements/`
- CLI imports statements into local SQLite
- TUI reads same SQLite database for dashboards and editing
- Categorization learns from past corrections
- Ask AI never writes data; only validated `SELECT` queries run, on a read-only connection
- No cloud dependency in normal flow; Ollama stays local (default `127.0.0.1:11434`, override with `OLLAMA_BASE_URL`); `sentence-transformers` downloads its model on first use

## End-To-End Flow

### 1. Startup

- `paisa` loads `.env` from current working directory
- Settings resolve statement folder and database path
- Database initialization creates tables and starter categories

### 2. Statement import

- `paisa import` scans `statements/*.pdf`; the command palette's manual import runs the same pipeline without password prompts
- Each file gets hashed
- Duplicate hashes skip immediately through `parsed_files`
- Importer tries plain open, session passwords, stored passwords, then prompt password (no prompt with `--no-prompt` or in the TUI)
- Passwords can persist through secure keyring, encrypted with a local Fernet key
- A file that fails is reported and the remaining files still import

### 3. PDF parsing

- `pdfplumber` extracts text and tables
- Bank detection checks statement text
- HDFC parser reads table rows, dates, debit/credit columns, balances, narration continuations
- ICICI parser prefers tables, then falls back to text-line parsing with balance-based credit/debit inference
- Merchant cleaner strips payment noise like UPI refs, txn ids, IMPS/NEFT markers

### 4. Categorization

- Transactions already saved from an overlapping statement are dropped first, matched on bank, date, type, amount and running balance (narration when there is no balance)
- Each remaining transaction is categorized before insert
- Exact learned merchant rule checked first; a match is final and writes no new feedback
- If no exact rule, service ranks categories from learned examples, category names, starter keyword hints, and local embedding similarity when `sentence-transformers` is installed
- If confidence >= `0.9`, suggestion auto-accepts
- During import, anything weaker stays in `Misc` for the user to pick; no model is asked
- During Ledger recategorization, if confidence is at least `0.45` but below `0.9`, Ollama may accept one of the candidates or request review
- If confidence is below `0.45`, Ollama requests review, is unavailable, or replies with something invalid, the transaction needs review
- The review modal opens only from `Ledger` AI recategorization. `paisa import` and manual import have no reviewer, so these transactions become `Misc`
- Skipping the review also gives `Misc`
- Auto-accepted, Ollama-accepted and human-confirmed outcomes write feedback into `merchant_category_rules` and `categorization_examples`

### 5. Database write

- Import records file metadata in `parsed_files`
- Transactions insert into `transactions`
- Categories live in `categories`
- Import is transactional; file record and transactions commit together (learned feedback commits separately, during categorization)

### 6. TUI analytics

- `Month` also accepts rows pasted from the ICICI or HDFC `.xls`; they share duplicate checks, categorization and storage with PDF imports
- `Month` reconciles one month: net spend per category against the printed opening and closing balances; `Misc` counts as uncategorized
- `Overview` shows balance, monthly income, monthly expenses, recent activity, rolling 30-day balance
- `Expenses` filters debit spend by timeframe and bank; excludes categories whose name starts with `Invest`
- `Ledger` supports local search, transaction edits, AI recategorization of visible debit rows
- `Categories` manages category names and blocks deleting used categories or renaming/deleting `Misc`

### 7. Ask AI

- User asks question in TUI
- `ChatService` asks Ollama for SQL only, at temperature 0, with today's date, the last 12 months and the previous question with its SQL (for follow-ups)
- The model queries temporary views (`ASK_AI_VIEWS` in `db/queries.py`), not the tables: `ledger` marks each row as spending, investment or income; `current_balance` and `balances` hold bank balances. They share the app's own definitions
- SQL guard strips fences, labels and prose, and rejects non-`SELECT`, comments, multi-statement, and mutation keywords; quoted text is ignored
- SQLite query runs on a read-only connection with a row cap (50)
- Up to 5 rows go back to Ollama for a concise natural-language answer; longer results are shown as a table, without the model
- Screen shows the answer, with the executed SQL in a collapsed section below it

## Data Model

Main tables:

- `categories`: user and default categories
- `transactions`: imported ledger rows with bank, date, narration, merchant, amount, type, running balance, category
- `parsed_files`: file-hash dedupe registry
- `merchant_category_rules`: latest learned merchant-to-category mapping
- `categorization_examples`: historical examples for semantic matching

Derived behaviors:

- Current balance prefers latest per-bank running balance; falls back to signed transaction totals
- Monthly expenses exclude investment-like categories
- Expense charts group by category or bank
- Recent transactions sort by date, then creation time

## User Workflow

### Normal path

1. Drop PDFs into `statements/`
2. Run `paisa import`
3. Run `paisa`
4. Inspect `Overview` and `Expenses`
5. Fix merchants/categories in `Ledger`
6. Add or clean categories in `Categories`
7. Ask questions in `Ask AI`

### Correction-learning path

1. Open `Ledger`
2. Edit merchant name or category on a row
3. App stores new merchant rule and example on save
4. Future imports reuse that learned mapping automatically

## Limits

- Supported banks: HDFC, ICICI
- Statement source: PDF only
- AI Q&A needs local Ollama
- Semantic embedding boost needs optional `.[ai]` install
- Password-protected PDFs need usable secure keyring backend for stored password reuse

## Methodology Diagram

![Paisa overview](./methodology.png)

Categorization decision for one transaction:

![Categorization decision flow](./methodology-categorization.png)

Re-render both from [methodology.puml](./methodology.puml) with `java -Djava.awt.headless=true -jar plantuml.jar -charset UTF-8 methodology/methodology.puml` (needs a PlantUML jar and Graphviz for the overview).
