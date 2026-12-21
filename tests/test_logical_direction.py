import pathlib
import re

TEMPLATES = pathlib.Path(__file__).resolve().parent.parent / "templates"
# Physical direction utilities (not rounded-lg etc.). Absolute centering
# (left-1/2) is intentional and not matched.
PHYSICAL = re.compile(
    r"(?<![\w-])-?(text-left|text-right|float-left|float-right"
    r"|m[lr]-\S+|p[lr]-\d\S*|(left|right)-\d+(?!/)\S*)(?=[\s\"'`;}]|$)"
)


def test_no_physical_direction_utilities():
    offenders = []
    for p in TEMPLATES.rglob("*.html"):
        if "emails" in p.parts:
            continue
        for n, line in enumerate(p.read_text().splitlines(), 1):
            for m in PHYSICAL.finditer(line):
                offenders.append(f"{p.relative_to(TEMPLATES)}:{n}:{m.group(0)}")
    assert not offenders, offenders
