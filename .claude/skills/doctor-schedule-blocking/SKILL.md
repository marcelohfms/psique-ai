---
name: doctor-schedule-blocking
description: Use whenever asked to bloquear/liberar a agenda de um médico (Dr. Júlio / Dra. Bruna) em uma data específica, ou to block/unblock a doctor's calendar for a given day. Covers both the Google Calendar side (creating "🔒 Bloqueado" events) and the code side (exceções na tabela schedule_overrides, editada pelo painel /agenda) so the Eva bot stops offering those slots.
---

# Bloqueio de agenda de médico (data específica)

Bloquear a agenda de um médico num dia tem duas partes independentes — **fazer as duas**, não só uma:

1. **Google Calendar** (efeito imediato, visual) — criar eventos "🔒 Bloqueado" nos horários da grade.
2. **Exceção no banco** — a tabela Supabase `schedule_overrides` guarda as exceções (o código não tem mais o dict `SCHEDULE_EXCEPTIONS`). A atendente edita pelo calendário do painel em `/agenda`, e a Eva lê do cache (refresh a cada 60s, sem deploy).

## Regra mais importante: NÃO sobrescrever horários já agendados

Antes de criar qualquer evento de bloqueio, **sempre liste os eventos existentes no calendário do médico naquele dia** e pule os horários que já têm consulta marcada. Não criar bloqueio em cima de agendamento existente — isso é ruído desnecessário no calendário (o horário já está ocupado) e não é o objetivo do bloqueio.

```python
# listar eventos do dia antes de bloquear
events = service.events().list(
    calendarId=calendar_id, timeMin=start_of_day, timeMax=end_of_day,
    singleEvents=True, orderBy="startTime"
).execute().get("items", [])
```

Reporte ao usuário quais horários já tinham consulta marcada (e não foram bloqueados), para que ele decida se quer cancelar essas consultas separadamente.

## IDs dos calendários

- Dr. Júlio: `dr.juliogouveia@gmail.com`
- Dra. Bruna: `brunalima.psiquiatra@gmail.com`

## Grade de horários (para saber quais slots bloquear por dia da semana)

Ver `DOCTOR_SCHEDULES` em [app/google_calendar.py](../../../app/google_calendar.py) — cada médico tem janelas por `weekday` (0=Segunda). Gerar a lista de horas cheias dentro dessas janelas (ex.: janela `(9,0,12,0,...)` → horas 9, 10, 11).

## Passo 1 — criar eventos de bloqueio no Calendar

Um script one-off (não precisa reutilizar os antigos, criar um novo por bloqueio):

```python
from datetime import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
load_dotenv()
from app.google_calendar import _credentials, TIMEZONE
from googleapiclient.discovery import build

TZ = ZoneInfo(TIMEZONE)

def main():
    creds = _credentials()
    service = build("calendar", "v3", credentials=creds)
    for calendar_id, y, m, d, hours in BLOCKS:  # hours = só as que NÃO têm consulta
        for hour in hours:
            start = datetime(y, m, d, hour, 0, tzinfo=TZ)
            end   = datetime(y, m, d, hour + 1, 0, tzinfo=TZ)
            event = {
                "summary": "🔒 Bloqueado",
                "description": "Horário bloqueado — não disponível para agendamento.",
                "start": {"dateTime": start.isoformat(), "timeZone": TIMEZONE},
                "end":   {"dateTime": end.isoformat(),   "timeZone": TIMEZONE},
            }
            result = service.events().insert(calendarId=calendar_id, body=event).execute()
            print(f"  Bloqueado: {calendar_id} {d:02d}/{m:02d} {hour:02d}:00 -> {result['id']}")
```

## Passo 2 — registrar a exceção

Use o calendário do painel em `/agenda` (bloquear dia, manhã, tarde ou horários; liberar remove a linha). Não edite código: `SCHEDULE_EXCEPTIONS` foi removido. Cada linha de `schedule_overrides` tem `doctor_key` (`julio` ou `bruna`), `date`, `source` (`panel`, `holiday` ou `code`) e `windows` (lista de janelas; lista vazia = sem atendimento no dia). O painel também cria os eventos "🔒 Bloqueado" no Google Calendar.
