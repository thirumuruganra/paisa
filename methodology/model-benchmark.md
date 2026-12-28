# Local model benchmark

Which Ollama model Paisa should use. Run on 2026-12-28.

**Result: `gemma4:e4b-it-qat`.** Best or tied on all three tasks, and the fastest.

## Machine

| | |
|---|---|
| GPU | NVIDIA RTX 4060 Laptop, 8 GB VRAM |
| CPU / RAM | Intel i7-14650HX, 32 GB |
| OS | Windows 11; Paisa runs in WSL2 and calls Ollama on the Windows host |
| Ollama | 0.40.26, installed on Windows with `winget install Ollama.Ollama` |

## Candidates

The limit is 8 GB of VRAM. Qwen 4 was newer, but the Ollama library had it only as a 35B model (37 GB).

| Model | Download | Quantization |
|---|---|---|
| `gemma4:e4b-it-qat` | 6.1 GB | Q4_0 |
| `qwen3.5:9b` | 6.6 GB | Q4_K_M |
| `qwen3.5:4b` | 3.3 GB | Q4_K_M |

All three ran fully on the GPU.

## Tasks

All data was made up. No bank statements or real database were used. Thinking was turned off for every model.

| Task | Code under test | Cases | A case passes when |
|---|---|---|---|
| Ask AI | `ChatService` SQL generation | 12 questions over 17 transactions | the query runs and returns the values a hand-written query returns |
| Ledger categorization | `CategorizationGraph.ollama_evaluator` | 12 transactions, 3 candidate categories each | the model picks the right category, or asks for review on the 2 ambiguous ones |
| `paisa learn` | `guess_categories` | 24 payees, 4 already sorted as examples | the guess is an accepted category, or `Unsure` on the 2 ambiguous ones |

Each case ran twice, so scores are out of twice the case count.

## Results

| Model | Ask AI | Ledger categorization | `paisa learn` |
|---|---|---|---|
| **`gemma4:e4b-it-qat`** | **22/24**, 1.3 s | **20/24**, 1.1 s | **39/48**, 2.0 s per 12 payees |
| `qwen3.5:9b` | 22/24, 2.2 s | 18/24, 4.1 s | 38/48, 4.1 s per 12 payees |
| `qwen3.5:4b` | 20/24, 1.2 s | 20/24, 1.5 s | 36/48, 2.2 s per 12 payees |

Times are averages per question or transaction, except where noted.

The Ask AI and categorization scores used temperature 0, and categorization also forced JSON output. Paisa sets neither. The `paisa learn` scores used Paisa's own settings.

### Earlier run

The first run used Ollama's default settings and gave every candidate category the same score, which pushed models to ask for review. Its categorization numbers are not a fair comparison.

| Model | Ask AI | Ledger categorization |
|---|---|---|
| `gemma4:e4b-it-qat` | 22/24 | 14/24 |
| `qwen3.5:9b` | 19/24 | 14/24 |
| `qwen3.5:4b` | 18/24 | 18/24 |

## What Gemma still gets wrong

In `paisa learn`, check these before pressing `enter`:

- UPI notes: an "auto" payment and a "milk" payment were both guessed as `Food`.
- Cabs and fuel: Uber and a petrol pump were guessed as `Auto rides`.
- Restaurants: one (`A2B`) was guessed as `Groceries`.

## Changes that came out of the testing

- Gemma sometimes wraps its JSON in a markdown code fence, which the categorizer could not parse (4 of 24 replies). `categorization/graph.py` now strips the fence: 0 of 24.
- `ai/ollama_client.py` sends `think: false`, because these models otherwise think before every reply.

## Setup

```bash
echo 'OLLAMA_MODEL=gemma4:e4b-it-qat' >> .env
```

The two Qwen models were deleted after the test.

## Limits

- The sample is small. A one or two case gap between models is not meaningful.
- At temperature 0 the two repeats are not independent samples.
- The benchmark scripts were temporary and are not in the repository.
