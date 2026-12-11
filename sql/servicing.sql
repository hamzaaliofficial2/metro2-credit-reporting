-- Loan servicing system of record (simplified). Times are business time from the simulator.

CREATE TABLE IF NOT EXISTS sim_clock (
    id           int  PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    business_day date NOT NULL
);

CREATE TABLE IF NOT EXISTS borrowers (
    borrower_id  bigint PRIMARY KEY,
    first_name   text NOT NULL,
    last_name    text NOT NULL,
    ssn          char(9) NOT NULL,
    dob          date NOT NULL,
    address      text NOT NULL,
    city         text NOT NULL,
    state        char(2) NOT NULL,
    zip          char(5) NOT NULL,
    bankruptcy_chapter smallint,            -- 7 / 13 when filed
    updated_at   date NOT NULL
);

CREATE TABLE IF NOT EXISTS loans (
    loan_id            bigint PRIMARY KEY,
    borrower_id        bigint NOT NULL REFERENCES borrowers,
    product            text NOT NULL CHECK (product IN ('installment', 'auto', 'card')),
    opened_date        date NOT NULL,
    original_amount    numeric(12,2) NOT NULL,
    credit_limit       numeric(12,2),
    term_months        smallint,
    scheduled_payment  numeric(12,2) NOT NULL,
    balance            numeric(12,2) NOT NULL,
    past_due           numeric(12,2) NOT NULL DEFAULT 0,
    days_past_due      smallint NOT NULL DEFAULT 0,
    status             text NOT NULL CHECK (status IN ('current', 'delinquent', 'charged_off', 'paid_off', 'closed')),
    dofd               date,                -- date of first delinquency (FCRA 7-year clock)
    chargeoff_amount   numeric(12,2),
    chargeoff_date     date,
    closed_date        date,
    forbearance        boolean NOT NULL DEFAULT false,
    updated_at         date NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    payment_id   bigint PRIMARY KEY,
    loan_id      bigint NOT NULL REFERENCES loans,
    paid_date    date NOT NULL,
    amount       numeric(12,2) NOT NULL,
    updated_at   date NOT NULL
);
CREATE INDEX IF NOT EXISTS payments_loan ON payments (loan_id, paid_date);

CREATE TABLE IF NOT EXISTS disputes (
    dispute_id     bigint PRIMARY KEY,
    loan_id        bigint NOT NULL REFERENCES loans,
    received_date  date NOT NULL,
    due_date       date NOT NULL,           -- 30 days to investigate (FCRA 611)
    disputed_field text NOT NULL,
    status         text NOT NULL CHECK (status IN ('open', 'verified', 'corrected', 'deleted')),
    resolved_date  date,
    updated_at     date NOT NULL
);

-- updated_at follows the business clock on every update, unless triggers are bypassed
-- (bulk data fixes run with triggers disabled: the case query-based CDC cannot see).
CREATE OR REPLACE FUNCTION touch() RETURNS trigger AS $$
BEGIN
    NEW.updated_at := (SELECT business_day FROM sim_clock);
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE TRIGGER borrowers_touch BEFORE UPDATE ON borrowers FOR EACH ROW EXECUTE FUNCTION touch();
CREATE OR REPLACE TRIGGER loans_touch BEFORE UPDATE ON loans FOR EACH ROW EXECUTE FUNCTION touch();
CREATE OR REPLACE TRIGGER payments_touch BEFORE UPDATE ON payments FOR EACH ROW EXECUTE FUNCTION touch();
CREATE OR REPLACE TRIGGER disputes_touch BEFORE UPDATE ON disputes FOR EACH ROW EXECUTE FUNCTION touch();

ALTER TABLE borrowers REPLICA IDENTITY FULL;
ALTER TABLE loans REPLICA IDENTITY FULL;
ALTER TABLE payments REPLICA IDENTITY FULL;
ALTER TABLE disputes REPLICA IDENTITY FULL;

CREATE PUBLICATION metro2_pub FOR TABLE sim_clock, borrowers, loans, payments, disputes;
