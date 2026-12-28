# Five-minute tour

Start it (synthetic data, no account, no key):

```bash
pip install -c requirements.lock -e .
TM_DEMO=1 TM_COOKIE_SECURE=0 python -m totalsmatch.web      # http://127.0.0.1:8164
```

**0:00 Overview.** One sentence answers "does it add up?": of everything that went through the bank, how much is
explained by a document, how much waits for your answer and how much has no document yet. Under it, how many questions
wait (the same number as in the menu and in the list) and how that number splits into bank lines and the rest, the
largest one as a statement line with its sum written out (document, less the bank charge, equals the line) and why the
program asks, and one button: *Start with the 10 largest questions*; you can stop after any answer. The button and the
line above each question count the same ten (*Question 4 of 10 · 7 left of these 10, 149 in all*, then *Go on: 7 of
these 10 left*, then *Next 10 questions, 142 left*); on a question that adds up after a known bank charge the heading
says so, as the sentence under the line does. Beside it, what the
program explained by itself, in bank lines. The table on the right splits the bank total into the same three parts and
says first how much is not explained yet; in the explained part documents and bank agree to the cent. Rows of a file
that could not be read are counted in one line; what is wrong with them and what to do opens under it.

**1:00 Questions for you.** Filter by *Short, not said why* and open one that is a few euro short. The statement line on
top, why it is a question, and the answers that add up: part payment, bank charge, written off. When the shortfall is
exactly a charge your bank is known to deduct, the bank charge stands first. Each shows its sum and its own button,
*This is it*: one press records it. The next question of the same filter opens, with *Take it back* right there; the
filter stays, also after a match you picked yourself.

**1:45 When the offer is wrong.** Search the questions for `B90318`: 72.83 EUR from Tarn Supply, and the rules offer the
invoice named in the bank text. Press *Find the document yourself*, search for another invoice of the same customer by
number, amount, date or name, press *Pick*, say what the difference is (*Part of it*), and *Record my match*. It is your
decision: it carries your name in the history, has to add up like every match, and can be taken back. When the document
belongs to another customer than the line names, the page says so before you record, with both names. Another legal
form is another customer (the demo has a Quill Trading BV, Ltd and Srl): all of that name are listed with what each has
open, to check against the payment. The files carry no customer number, so the name is all the program has. A bank
charge or discount that would be unusually large gets a remark. Nothing is forbidden.
A document that is already matched in full is found by search too, with a link to the match that holds it.

**2:30 A match.** *Explained*, kind *Payout of its lines*: a T account, what the payment processor took on the left, the
payout and the fees on the right, and the facts under *Why*. Take it apart with a reason: it becomes a question again.

**3:00 A late file.** *Files*, *Add a file*, download the sample, choose it and press *Show what it would add*. Nothing is
written yet: three rows are new, one is already there, one cannot be read and says why. *Write 3 rows to the books*: three
payouts that had not arrived close. Show the same file again: nothing in it is new. On *Files* the written file has
*Take … back*: its rows leave the books and the books are as before it.

**3:45 Money to follow up.** A processor that charged more than its contract for two weeks, to the cent; payouts that
never arrived; customers charged twice. Four meanings of cost that are never added up. Nothing here waits for an answer.

**4:15 Check the sums, History.** The proof per source, counted again each time the page opens. The history with your
answer, your own match and your file, each hashed over the one before; take one back.

**4:40 Excel file and how often it is right.** On the overview, *Excel file*: the summary is formulas only; change a cent
on the *Matches* sheet and the verdict turns. *How often it is right* shows the two blind runs, what a careful lookup join
does better, and why the rest is circular.

A form that cannot be recorded stays on its page, keeps what you typed and says what to correct. After you changed
something, *Start over* (in the margin, or in *Menu* on a narrow window) gives you fresh books. Another visitor never
sees yours.
