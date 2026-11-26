# Five-minute tour

Start it (synthetic data, no account, no key):

```bash
pip install -c requirements.lock -e .
TM_DEMO=1 TM_COOKIE_SECURE=0 python -m totalsmatch.web      # http://127.0.0.1:8164
```

**0:00 Overview.** *Every match ties to the cent.* The sum on the right is everything that moved at the bank, split into
explained, in question and open; the double rule marks a proved total. Below, the bridge from orders to the bank:
the bold rows are summed on their own, the rows between come from the matches, and they meet.

**1:00 Questions.** Filter by *Short, not said why* and open one that is a few euro short. The bank line, why it is a question, and the answers that tie:
part payment, bank charge, written off. Each shows its sum. Choose one, give a name, record it. The next question
opens; nothing stopped tying.

**2:00 A match.** Matches, kind *Payout of its lines*: a T account, processor lines on the left, the payout and the fees on
the right, both sides closed by the double rule, and the facts under *Why*. Undo it with a reason: it becomes a question.

**3:00 A late file.** Loads, *Add a file*, download the sample, upload it: three payouts that had not arrived close, one
line was already there, one cannot be read and says why. Upload it again: nothing is new.

**3:45 Alerts.** A processor that charged more than its contract for two weeks, to the cent; payouts that never arrived;
customers charged twice. Four meanings of cost that are never added up.

**4:15 Proof, audit log.** The proof per leg and source. The log with your answer, your undo and your upload, each hashed
over the one before; take one back.

**4:40 Workbook and quality.** Download the workbook: the summary is formulas only; change a cent on the *Matches* sheet and the
verdict turns. *Quality* shows the two blind runs, what a careful lookup join does better, and why the rest is circular.

*Start over* in the margin gives you fresh books. Another visitor never sees yours.
