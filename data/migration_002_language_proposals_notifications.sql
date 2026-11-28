-- Migration 002: tables/columns the agent and the coordinator console need.
-- Applied once by app/migrations.py (tracked in schema_migrations), so the
-- non-idempotent ALTER TABLE statements are safe.

-- Deterministically detected language of the driver, sticky per thread
-- (e.g. 'en', 'hi', 'hi-Latn', 'ta'). See app/lang.py.
ALTER TABLE chat_threads ADD COLUMN preferred_language TEXT;

-- Unloads longer than one slot (e.g. 75 min in 60-min slots) take the next
-- back-to-back slot on the same dock as an extension. The extension slot is
-- marked BLOCKED with this appointment recorded here so it is released again
-- when the appointment is cancelled or rescheduled.
ALTER TABLE appointments ADD COLUMN continuation_slot_id TEXT REFERENCES appointment_slots(slot_id);

-- Coordinator-approved reschedules. A SWAP moves our own lower-priority
-- truck off a slot so a higher-priority one can take it. The agent may only
-- PROPOSE; a human coordinator approves or rejects (human in the loop).
CREATE TABLE IF NOT EXISTS reschedule_proposals (
    proposal_id TEXT PRIMARY KEY,
    proposal_type TEXT NOT NULL CHECK (proposal_type IN ('SWAP')),
    requesting_shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    requested_slot_id TEXT NOT NULL REFERENCES appointment_slots(slot_id),
    displaced_shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    displaced_appointment_id TEXT NOT NULL REFERENCES appointments(appointment_id),
    alternative_slot_id TEXT NOT NULL REFERENCES appointment_slots(slot_id),
    wait_saved_min INTEGER NOT NULL,
    displaced_extra_wait_min INTEGER NOT NULL,
    reason TEXT NOT NULL,
    source_thread_id TEXT REFERENCES chat_threads(thread_id),
    proposal_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (proposal_status IN ('PENDING','APPROVED','REJECTED','EXPIRED','FAILED')),
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    decision_note TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_pending_proposal_per_shipment
ON reschedule_proposals(requesting_shipment_id) WHERE proposal_status = 'PENDING';

-- Proactive "you are going to miss your slot" messages, one per appointment,
-- so the coordinator console never spams a driver twice for the same slot.
CREATE TABLE IF NOT EXISTS proactive_notifications (
    notification_id TEXT PRIMARY KEY,
    appointment_id TEXT NOT NULL UNIQUE REFERENCES appointments(appointment_id),
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    thread_id TEXT NOT NULL REFERENCES chat_threads(thread_id),
    risk_reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
);
