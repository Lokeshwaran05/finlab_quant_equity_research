CREATE INDEX plan_option IF NOT EXISTS FOR (p:Plan) ON (p.plan, p.option);
CREATE INDEX scheme_name IF NOT EXISTS FOR (s:Scheme) ON (s.name);
