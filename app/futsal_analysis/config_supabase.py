from supabase import create_client, Client

SUPABASE_URL = "https://jinmmonxjovoccejgwhk.supabase.co"
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Imppbm1tb254am92b2NjZWpnd2hrIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NDk1NTk3NzksImV4cCI6MjA2NTEzNTc3OX0.kapMvgvW-6fng-RhxZV_YFcLnxcXo9Bg2wpDWu_H-5g"

# === TABELLE ===
# Ogni stagione i dati vanno su tabelle nuove: qui si cambia il nome una volta
# sola e tutte le pagine seguono. Le tabelle 'partite' e 'eventi' (fino al
# 2025/26) restano a DB come archivio storico.
TABELLA_PARTITE = "partite2627"
TABELLA_EVENTI = "eventi2627"


def get_supabase_client() -> Client:
    return create_client(SUPABASE_URL, SUPABASE_KEY)


def parse_in_casa(value, default: bool = True) -> bool:
    """True = FMP in casa, False = trasferta. Valori assenti → default (casa)."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    testo = str(value).strip().lower()
    if testo in {"0", "false", "no", "n", "trasferta", "away", "ospite"}:
        return False
    if testo in {"1", "true", "yes", "si", "sì", "casa", "home"}:
        return True
    return default


def etichetta_sede(value, default: bool = True) -> str:
    return "Casa" if parse_in_casa(value, default) else "Trasferta"