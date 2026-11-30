CREATE TABLE support_tickets (
    id BIGSERIAL PRIMARY KEY,
    spa_id BIGINT NOT NULL REFERENCES spas(id) ON DELETE CASCADE,
    created_by BIGINT NOT NULL REFERENCES users(id),
    subject TEXT NOT NULL CHECK (length(trim(subject)) BETWEEN 4 AND 160),
    category TEXT NOT NULL CHECK (category IN ('technical','billing','account','feature_request','other')),
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low','normal','high','urgent')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','in_progress','waiting_on_user','resolved','closed')),
    assigned_to BIGINT REFERENCES users(id),
    resolution TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);
CREATE INDEX support_tickets_spa_updated_idx ON support_tickets(spa_id, updated_at DESC);
CREATE INDEX support_tickets_status_updated_idx ON support_tickets(status, updated_at DESC);

CREATE TABLE support_ticket_messages (
    id BIGSERIAL PRIMARY KEY,
    ticket_id BIGINT NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
    sender_id BIGINT NOT NULL REFERENCES users(id),
    sender_role TEXT NOT NULL CHECK (sender_role IN ('superadmin','admin','staff')),
    message TEXT NOT NULL CHECK (length(trim(message)) BETWEEN 1 AND 5000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX support_ticket_messages_ticket_idx ON support_ticket_messages(ticket_id, created_at, id);
