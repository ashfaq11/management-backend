-- Financial ledger audit rows are written in the same PostgreSQL transaction as the ledger mutation.
-- This makes the audit trail durable even if the API process exits after commit.
CREATE OR REPLACE FUNCTION write_financial_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  v_row JSONB;
  v_spa_id BIGINT;
  v_user_id BIGINT;
  v_record_id BIGINT;
  v_username TEXT;
  v_role TEXT;
  v_amount NUMERIC;
  v_action TEXT;
BEGIN
  v_row := CASE WHEN TG_OP = 'DELETE' THEN to_jsonb(OLD) ELSE to_jsonb(NEW) END;
  v_spa_id := NULLIF(v_row->>'spa_id','')::BIGINT;
  v_user_id := COALESCE(
    NULLIF(v_row->>'received_by','')::BIGINT,
    NULLIF(v_row->>'refunded_by','')::BIGINT,
    NULLIF(v_row->>'created_by','')::BIGINT
  );
  v_record_id := NULLIF(v_row->>'id','')::BIGINT;
  v_amount := COALESCE(
    NULLIF(v_row->>'total','')::NUMERIC,
    NULLIF(v_row->>'price_paid','')::NUMERIC,
    NULLIF(v_row->>'amount','')::NUMERIC
  );
  v_action := CASE TG_TABLE_NAME
    WHEN 'payments' THEN 'Payment'
    WHEN 'payment_refunds' THEN 'Payment refund'
    WHEN 'pos_sales' THEN 'POS invoice'
    WHEN 'plan_topups' THEN 'Membership top-up'
    WHEN 'expenses' THEN 'Expense'
    ELSE TG_TABLE_NAME
  END;
  IF v_user_id IS NOT NULL THEN
    SELECT username, role INTO v_username, v_role FROM users WHERE id=v_user_id;
  END IF;
  INSERT INTO audit_log(spa_id,user_id,username,role,action,method,path,status,details)
  VALUES (
    v_spa_id, v_user_id, v_username, v_role,
    TG_OP || ' ' || v_action, TG_OP,
    '/db/' || TG_TABLE_NAME || '/' || COALESCE(v_record_id::TEXT,'unknown'),
    200,
    jsonb_build_object(
      'source','postgres_transactional_trigger',
      'table',TG_TABLE_NAME,
      'record_id',v_record_id,
      'operation',TG_OP,
      'amount',v_amount,
      'payment_method',v_row->>'method'
    )
  );
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;

CREATE TRIGGER payments_financial_audit
AFTER INSERT OR UPDATE OR DELETE ON payments
FOR EACH ROW EXECUTE FUNCTION write_financial_audit();

CREATE TRIGGER payment_refunds_financial_audit
AFTER INSERT OR UPDATE OR DELETE ON payment_refunds
FOR EACH ROW EXECUTE FUNCTION write_financial_audit();

CREATE TRIGGER pos_sales_financial_audit
AFTER INSERT OR UPDATE OR DELETE ON pos_sales
FOR EACH ROW EXECUTE FUNCTION write_financial_audit();

CREATE TRIGGER plan_topups_financial_audit
AFTER INSERT OR UPDATE OR DELETE ON plan_topups
FOR EACH ROW EXECUTE FUNCTION write_financial_audit();

CREATE TRIGGER expenses_financial_audit
AFTER INSERT OR UPDATE OR DELETE ON expenses
FOR EACH ROW EXECUTE FUNCTION write_financial_audit();

COMMENT ON FUNCTION write_financial_audit() IS
'Writes minimal, append-only audit metadata for financial ledger mutations inside the same database transaction.';
