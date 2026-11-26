"""Scores the FROZEN engine. The only change, in memory: the baseline lookup.py sort key compares text,
because it crashes when one charge has a time and another only a day. No engine code is touched."""
import sys
from pathlib import Path

import totalsmatch.lookup as lk

src = Path(lk.__file__).read_text(encoding="utf-8")
old = "key=lambda t: (t.at or t.day, t.id)"
assert src.count(old) == 1
exec(compile(src.replace(old, "key=lambda t: (str(t.at or t.day), t.id)"), lk.__file__, "exec"), lk.__dict__)
import totalsmatch.evals as ev  # noqa: E402

ev.lookup_matches = lk.lookup_matches
sys.argv = ["evals", *sys.argv[1:]]
ev.main()
