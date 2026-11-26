# Blind set 1

Eight worlds (2 137 cases, 945 KB) by another author, written from `evals/HOLDOUT_FORMAT.md` alone: he had not seen
the engine, the generator or a result. `reasons/` says for every case to be asked why a person must be asked.
`worlds/` and `reasons/` are as he wrote them.

| | What it is |
|---|---|
| `first_run/` | **Blind.** The output of the frozen code of 24 Nov 2026, scored once, untouched (`FIRST_RUN.sha256`). |
| `../results/blind-1-first-run.json` | The eight files added up, by leg and kind, under both ways of counting an invoice paid in parts. Computed with the frozen code. |
| `../results/blind-1-after-fixes.json` | **No longer blind.** The same worlds with the code as it is now, after every failure of both blind runs had been read; listed charges asked. `...-listed-charges-booked.json`: booked. It measures that the fixes work, and what they cost, nothing else. |

```bash
python -m totalsmatch.evals --blind evals/blind-1/worlds
```
