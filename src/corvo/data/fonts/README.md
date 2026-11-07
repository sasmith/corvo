Noto Sans SC (Regular, Bold), for Chinese text in lesson PDFs, and Noto Sans JP
(Regular, Bold), for Japanese.

Subsets of the Noto CJK SubsetOTF fonts (github.com/notofonts/noto-cjk), so each file is
~2 MB instead of ~4-8 MB. Characters outside a subset fall back to system fonts. SIL
Open Font License 1.1 (OFL.txt).

- SC: GB2312 (the 6,763 common simplified characters) plus ASCII and CJK punctuation.
- JP: JIS X 0208 (kana, kanji levels 1-2 and symbols) plus ASCII and a few marks
  outside it (ゔ ヴ 〜, the macron vowels of romaji): 6,986 characters.

Made with:

    # chars.txt: every GB2312 character, ASCII, and ，。？！、；：“”‘’（）《》…—·「」〈〉【】～
    pyftsubset NotoSansSC-Regular.otf --text-file=chars.txt \
        --output-file=NotoSansSC-Regular.otf --layout-features='*' --name-IDs='*'

(and the same for Bold). The GB2312 set is every two-byte sequence 0xA1A1-0xF7FE
that decodes as gb2312. The JIS X 0208 set (from Sans/SubsetOTF/JP, 2026-11-06) is
every two-byte sequence 0xA1A1-0xFEFE that decodes as euc_jp.
