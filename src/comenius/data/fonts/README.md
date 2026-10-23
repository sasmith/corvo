Noto Sans SC (Regular, Bold), for Chinese text in lesson PDFs.

Subset of the Noto CJK SubsetOTF/SC fonts (github.com/notofonts/noto-cjk), cut down to
GB2312 (the 6,763 common simplified characters) plus ASCII and CJK punctuation, so the
two files are ~2 MB each instead of ~8 MB. Characters outside the subset fall back to
system fonts. SIL Open Font License 1.1 (OFL.txt).

Made with:

    # chars.txt: every GB2312 character, ASCII, and ，。？！、；：“”‘’（）《》…—·「」〈〉【】～
    pyftsubset NotoSansSC-Regular.otf --text-file=chars.txt \
        --output-file=NotoSansSC-Regular.otf --layout-features='*' --name-IDs='*'

(and the same for Bold). The GB2312 set is every two-byte sequence 0xA1A1-0xF7FE
that decodes as gb2312.
