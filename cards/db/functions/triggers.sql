-- Append-only guards and other triggers (ADR-0002). Applied at every setup.

CREATE OR REPLACE TRIGGER append_only BEFORE DELETE OR UPDATE ON cards.briefs FOR EACH ROW EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER append_only BEFORE DELETE OR UPDATE ON cards.events FOR EACH ROW EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER append_only BEFORE DELETE OR UPDATE ON cards.inference FOR EACH ROW EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER append_only BEFORE DELETE OR UPDATE ON cards.punches FOR EACH ROW EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER append_only BEFORE DELETE OR UPDATE ON cards.reversals FOR EACH ROW EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON cards.briefs FOR EACH STATEMENT EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON cards.events FOR EACH STATEMENT EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON cards.inference FOR EACH STATEMENT EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON cards.punches FOR EACH STATEMENT EXECUTE FUNCTION cards.forbid_change();

CREATE OR REPLACE TRIGGER no_truncate BEFORE TRUNCATE ON cards.reversals FOR EACH STATEMENT EXECUTE FUNCTION cards.forbid_change();
