-- Sede della partita (FMP in casa / in trasferta) su partite2627.
-- Esegui nel SQL editor di Supabase, poi ricarica lo schema API se serve.

alter table public.partite2627
  add column if not exists in_casa boolean not null default true;

comment on column public.partite2627.in_casa is
  'true = FMP in casa (a sinistra nel report), false = trasferta (FMP a destra)';
