CREATE INDEX company_symbol IF NOT EXISTS FOR (c:Company) ON (c.symbol);
