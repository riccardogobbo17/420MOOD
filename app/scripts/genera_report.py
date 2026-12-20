"""Genera il report PDF della partita da un CSV, senza Streamlit ne' database.

Uso:
    .venv/bin/python app/scripts/genera_report.py <csv> [avversario] [output.pdf] [--trasferta] [--solo-copertina]

Esempio:
    .venv/bin/python app/scripts/genera_report.py ~/Downloads/montegrappa-fmp.csv Montegrappa report.pdf
    .venv/bin/python app/scripts/genera_report.py eventi.csv Manzano report.pdf --trasferta
    .venv/bin/python app/scripts/genera_report.py eventi.csv Manzano report.pdf --solo-copertina
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from futsal_analysis.report_partita import MetaPartita, genera_report_partita  # noqa: E402
from verifica_csv import carica  # noqa: E402


def main() -> None:
    argv = [a for a in sys.argv[1:] if a not in ("--casa",)]
    in_casa = "--trasferta" not in argv
    solo_copertina = "--solo-copertina" in argv
    argv = [a for a in argv if a not in ("--trasferta", "--solo-copertina")]
    if len(argv) < 1:
        print(__doc__)
        raise SystemExit(1)

    percorso = Path(argv[0])
    avversario = argv[1] if len(argv) > 1 else percorso.stem.replace("-", " ").title()
    output = Path(argv[2]) if len(argv) > 2 else Path("report_partita.pdf")

    df = carica(percorso)
    data = str(df["data"].iloc[0]) if "data" in df.columns and len(df) else ""

    pdf = genera_report_partita(df, MetaPartita(
        avversario=avversario,
        competizione="Campionato",
        data=data,
        in_casa=in_casa,
    ), solo_copertina=solo_copertina)
    output.write_bytes(pdf)
    print(f"PDF scritto: {output} ({len(pdf) / 1024:.0f} KB) — {'casa' if in_casa else 'trasferta'}")


if __name__ == "__main__":
    main()
