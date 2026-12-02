-- Migration: colunas de endereço do paciente para emissão de receita.
-- Texto cru que o paciente mandou + sete partes separadas (preenchidas pela
-- Eva via consulta de CEP ou separação automática, editáveis pela atendente).

ALTER TABLE patients
  ADD COLUMN IF NOT EXISTS address_raw          TEXT NULL,
  ADD COLUMN IF NOT EXISTS address_zip          TEXT NULL,
  ADD COLUMN IF NOT EXISTS address_street       TEXT NULL,
  ADD COLUMN IF NOT EXISTS address_number       TEXT NULL,
  ADD COLUMN IF NOT EXISTS address_complement   TEXT NULL,
  ADD COLUMN IF NOT EXISTS address_neighborhood TEXT NULL,
  ADD COLUMN IF NOT EXISTS address_city         TEXT NULL,
  ADD COLUMN IF NOT EXISTS address_state        TEXT NULL;
