CREATE INDEX company_symbol IF NOT EXISTS FOR (c:Company) ON (c.symbol);
CREATE INDEX company_name IF NOT EXISTS FOR (c:Company) ON (c.name);
