JLPT vocabulary levels, for the Japanese pack's `jlpt` level scale (langs/ja.py).

`vocab.tsv`: one word per line, `level<TAB>word<TAB>reading` (N5 first; `word` is the
usual spelling, the kana when a word is normally written in kana). 8,289 entries:
N5 684, N4 640, N3 1,730, N2 1,812, N1 3,423.

Source: Jonathan Waller's JLPT Resources (http://www.tanos.co.uk/jlpt/), Creative
Commons BY. Taken from the `original_data/n5.csv` ... `n1.csv` of
github.com/stephenmk/yomitan-jlpt-vocab (2026-11-06), which keeps Waller's lists and
replaces a few rare spellings with their common JMdict forms (歯磨 -> 歯磨き). The JLPT
has published no official vocabulary lists since 2010, so these levels are a
well-informed approximation (the same lists jisho.org uses).
