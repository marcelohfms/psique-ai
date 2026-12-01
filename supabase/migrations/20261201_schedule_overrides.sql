CREATE TABLE IF NOT EXISTS schedule_overrides (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  doctor_key text NOT NULL,
  date date NOT NULL,
  windows jsonb NOT NULL DEFAULT '[]'::jsonb,
  source text NOT NULL,
  note text,
  calendar_event_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_by text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS schedule_overrides_doctor_date_idx
  ON schedule_overrides (doctor_key, date);
