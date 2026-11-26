# Blind set 2

Ten worlds (3 778 cases: 3 051 auto, 314 ask, 413 open) by another author, written from `FORMAT.md` alone, after the fixes
of the first round: he had not seen the engine, the generator, the first set, an audit or a result. `NOTES.md` is his, with
the judgement calls he names himself; `worlds/` is as he wrote it.

| | What it is |
|---|---|
| `first_run/` | The official command on the frozen code of 25 Nov 2026 (sha256 3010a334...). **It crashed on every world**, in the lookup baseline, which compared a time with a day. Untouched. |
| `score_wrapper.py`, `first_run_engine/` | **Blind, with a repaired baseline.** The same frozen code, scored once through a wrapper that changed this one sort key of the baseline in memory and nothing of the engine. Untouched (`FIRST_RUN.sha256`). |
| `../results/blind-2-first-run.json` | Those ten files added up, with both baselines, by leg, kind and type. |
| `../results/blind-2-after-fixes.json` | **No longer blind.** The same worlds after the failures had been read and the rules changed; listed charges asked, as the settings have it. `...-listed-charges-booked.json`: booked. |

```bash
python -m totalsmatch.evals --blind evals/blind-2/worlds
python -m totalsmatch.evals --blind evals/blind-2/worlds --listed-charges booked
```

The set is training data now. No third one is planned.
