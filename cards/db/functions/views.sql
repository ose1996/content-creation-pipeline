-- Views. Applied at every setup, after the functions (ADR-0012).

-- The Critic's verdict beside the admin's, for every version they decided on.
CREATE OR REPLACE VIEW cards.verdicts AS
 SELECT p.card_id,
    p.version,
    p.result AS critic,
    p.reason AS critic_reason,
    d.result AS admin,
    d.reason AS admin_reason,
    ((p.result = 'pass'::text) = (d.result = 'pass'::text)) AS agree,
    d.created_at AS decided_at
   FROM (cards.punches p
     JOIN LATERAL ( SELECT x.result,
            x.reason,
            x.created_at
           FROM cards.punches x
          WHERE ((x.card_id = p.card_id) AND (x.version = p.version) AND (x.step = 6) AND (x.actor = 'admin'::text) AND (NOT (x.proof ? 'rules'::text)) AND (x.result = ANY (ARRAY['pass'::text, 'redo'::text, 'drop'::text])) AND (NOT (EXISTS ( SELECT 1
                   FROM cards.reversals v
                  WHERE (v.punch_id = x.id)))))
          ORDER BY x.id DESC
         LIMIT 1) d ON (true))
  WHERE ((p.step = 5) AND (p.actor = 'critic'::text) AND (p.result = ANY (ARRAY['pass'::text, 'would_send_back'::text])));
