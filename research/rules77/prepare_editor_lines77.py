"""Build four 7.7 editor probes from a native FIO.ERT report template."""

import argparse
from pathlib import Path

from harness77.artifacts import build
from harness77.lint77 import load_sources


def prepare(template, output):
    # The template's two formula buttons and the headless platform check use these handlers.
    control = (Path(__file__).resolve().parents[2] / "examples/full-cycle/module.1s").read_text(encoding="utf-8")
    output.mkdir(parents=True, exist_ok=False)
    for length in (479, 500, 501, 590):
        prefix, suffix = '    Знач77 = "', '";'
        line = prefix + "а" * (length - len(prefix) - len(suffix)) + suffix
        source = output / f"line-{length}.1s"
        processing = source.with_suffix(".ert")
        source.write_text(f"Процедура Проба77()\n{line}\nКонецПроцедуры\n\n{control}", encoding="utf-8")
        build(template, source, processing, encoding="utf-8")
        module, = load_sources(processing)
        if module.text.splitlines()[1] != line:
            raise ValueError(f"physical line changed in {processing}")
        print(f"{length}  {processing}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.template, args.output)
